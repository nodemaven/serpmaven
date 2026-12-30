"""Results pages over HTTPS requests between the browser's checks.

A browser that Google serves has passed a JavaScript check, and the cookies it
holds afterwards are what Google accepts. An HTTP client with Chromium's TLS
fingerprint, sending Chromium's own request headers and those cookies, is
served the same results page for a few dozen queries until Google asks for the
check again. Then the browser runs one query, passes the check, and the HTTP
client carries on with its fresh cookies. A results page over HTTP is a single
document, so it costs a fraction of the traffic of a page the browser renders
with every script and image.

The request headers are read once per run, from a NetLog of a served browser
search: their order and client hints are Chromium's own rather than a guess.
Until they are read, every query goes through the browser.

The hybrid steps back to the browser when the HTTP side stops working: after
`FALLBACK_SERIES` short series in a row on one exit (fewer than `FALLBACK_MIN`
pages before a check, a refusal, an error, or a served page with no results,
which is what a change in Google's markup looks like), that exit searches in the browser
only. When `FALLBACK_EXITS` exits in a row step back, the rest of the run does.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from dataclasses import replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

from .browser import (
    SIGN_IN_FROM,
    Fetched,
    more_results_page,
    more_results_url,
    results_from,
    results_url,
    search_page,
)
from .classify import SIGN_IN, classify
from .parse import parse_serp

#: What curl_cffi impersonates when the browser's version cannot be read.
IMPERSONATE = "chrome152"
FALLBACK_MIN = 3
FALLBACK_SERIES = 2
FALLBACK_EXITS = 3
#: A series this long shows the HTTP side works, and clears the run's count of
#: exits that stepped back.
GOOD_SERIES = 20
#: Seconds for one results page over HTTP; one that hangs costs this before the
#: browser takes the query, and a served page takes one or two.
TIMEOUT = 20
GOOGLE = "https://www.google.com/search"
#: Where a results page's content ends: past Google's footer the page carries
#: only scripts, which nothing here reads.
FOOTER = b'id="sfooter"'


# -- request headers ------------------------------------------------------------


def _split(line: str) -> tuple[str, str]:
    if line.startswith(":"):
        name, _, value = line[1:].partition(": ")
        return ":" + name, value
    name, _, value = line.partition(": ")
    return name.lower(), value


#: Response headers that start a Device Bound Session (Chrome's DBSC). Google
#: sends them to signed-in sessions; on a signed-out results page they would
#: mean cookies tied to the machine that got them, which cookie sets rely on
#: not being.
SESSION_BINDING_PREFIX = "secure-session-"


def header_names(pairs) -> list[str]:
    """The names of (name, value) `pairs`, lower case, sorted and without
    HTTP/2 pseudo-headers. Never the values: Set-Cookie carries session cookies."""
    return sorted({str(name).lower() for name, _ in pairs if not str(name).startswith(":")})


def response_headers_event(side: str, names: list[str]) -> dict:
    """The `search_response_headers` event for a results page's response."""
    return {
        "event": "search_response_headers",
        "side": side,
        "names": names,
        "session_binding": any(n.startswith(SESSION_BINDING_PREFIX) for n in names),
    }


def _header_pairs(headers) -> list:
    if hasattr(headers, "multi_items"):
        return list(headers.multi_items())
    return list(headers.items())


def read_netlog(path: str, host: str = "www.google.com", prefix: str = "/search") -> list[dict]:
    """Every HTTP/2 request Chromium sent to `host` for a path starting with
    `prefix`, in the order sent: its headers as a list of (name, value) pairs
    and the headers of its response."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        raw = fh.read()
    try:
        log = json.loads(raw)
    except json.JSONDecodeError:  # cut short, or the browser is still writing it
        try:
            log = json.loads(raw.rstrip().rstrip(",") + "]}")
        except json.JSONDecodeError:  # in the middle of an event, one a line
            log = json.loads(raw[: raw.rfind(",\n")] + "]}")
    names = {v: k for k, v in log["constants"]["logEventTypes"].items()}
    sent, received = [], {}
    for event in log.get("events", []):
        kind = names.get(event.get("type"))
        params = event.get("params") or {}
        key = ((event.get("source") or {}).get("id"), params.get("stream_id"))
        if kind == "HTTP2_SESSION_SEND_HEADERS":
            headers = [_split(h) for h in params.get("headers") or []]
            pseudo = dict(h for h in headers if h[0].startswith(":"))
            if pseudo.get(":authority") == host and pseudo.get(":path", "").startswith(prefix):
                sent.append({"key": key, "headers": headers})
        elif kind == "HTTP2_SESSION_RECV_HEADERS":
            received.setdefault(key, [_split(h) for h in params.get("headers") or []])
    for request in sent:
        request["response"] = received.get(request["key"], [])
    return sent


#: Headers that offer the server a compression dictionary Chromium holds. The
#: HTTP side has no such dictionary, so an answer compressed against it (`dcb`,
#: `dcz`) is one it cannot decode.
DICTIONARY_HEADERS = frozenset({"available-dictionary", "dictionary-id"})
DICTIONARY_ENCODINGS = frozenset({"dcb", "dcz"})


def _without_dictionaries(accept_encoding: str) -> str:
    kept = [
        token
        for token in accept_encoding.split(",")
        if token.split(";")[0].strip().lower() not in DICTIONARY_ENCODINGS
    ]
    return ",".join(kept).strip()


def replay_headers(request: dict, cookie: str) -> list[tuple[str, str]]:
    """Chromium's headers for `request`, in its order, with `cookie` in place
    of the one it sent, and without the compression dictionaries only the
    browser can use."""
    out = []
    for name, value in request["headers"]:
        if name.startswith(":") or name in DICTIONARY_HEADERS:
            continue
        if name == "accept-encoding":
            value = _without_dictionaries(value)
        out.append((name, cookie if name == "cookie" else value))
    if cookie and not any(name == "cookie" for name, _ in out):
        out.append(("cookie", cookie))
    return out


def _expired(header: str) -> bool:
    low = header.lower()
    if "max-age=0" in low or re.search(r"max-age=-\d", low):
        return True
    found = re.search(r"expires=([^;]+)", header, re.IGNORECASE)
    if not found:
        return False
    try:
        when = parsedate_to_datetime(found.group(1).strip())
    except (TypeError, ValueError):
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when <= datetime.now(timezone.utc)


def fold_cookies(cookie: str, set_cookies: list[str], deleted: set[str] | None = None) -> str:
    """Apply Set-Cookie headers to a cookie string, keeping the order. Names a
    header expired are dropped, and added to `deleted` when given."""
    pairs = []
    for part in cookie.split(";"):
        if "=" in part:
            name, value = part.strip().split("=", 1)
            pairs.append([name, value])
    for header in set_cookies:
        first = header.split(";", 1)[0]
        if "=" not in first:
            continue
        name, value = first.split("=", 1)
        gone = _expired(header)
        for pair in pairs:
            if pair[0] == name:
                pair[1] = value
                break
        else:
            pairs.append([name, value])
        if gone:
            pairs = [p for p in pairs if p[0] != name]
            if deleted is not None:
                deleted.add(name)
        elif deleted is not None:
            deleted.discard(name)  # set again after it was deleted
    return "; ".join(f"{n}={v}" for n, v in pairs)


def set_cookie_headers(response: Any) -> list[str]:
    headers = response.headers
    for method in ("get_list", "getlist"):
        if hasattr(headers, method):
            return list(getattr(headers, method)("set-cookie"))
    if hasattr(headers, "multi_items"):
        return [v for k, v in headers.multi_items() if k.lower() == "set-cookie"]
    value = headers.get("set-cookie")
    return [value] if value else []


def impersonate_for(request: dict | None) -> str:
    """The Chrome version curl_cffi should present for the browser that sent
    `request`: the newest it can impersonate that is not newer than the browser.

    It can be behind the user agent: curl_cffi adds a Chrome version some time
    after Chrome ships it. A TLS fingerprint a version or two older than the
    headers is accepted here; a wider gap is what an update of curl_cffi is for.

    Read from the request's user agent, so that a new patchright or curl_cffi
    moves it without a code change.
    """
    agent = dict((request or {}).get("headers") or []).get("user-agent", "")
    found = re.search(r"Chrome/(\d+)\.", agent)
    try:
        from curl_cffi.requests import BrowserType
    except ImportError:
        return IMPERSONATE
    targets = sorted(
        int(m.group(1)) for b in BrowserType if (m := re.fullmatch(r"chrome(\d+)", b.value))
    )
    if not found or not targets:
        return IMPERSONATE
    major = int(found.group(1))
    usable = [t for t in targets if t <= major]
    return f"chrome{usable[-1] if usable else targets[0]}"


def curl_session(request: dict | None, proxy_url: str | None):
    """A curl_cffi session through `proxy_url` that presents the Chrome version
    of the browser that sent `request`, with no headers of its own; and the
    impersonation target it uses."""
    from curl_cffi import requests as cr

    target = impersonate_for(request)
    session = cr.Session(
        impersonate=target,
        default_headers=False,
        proxies={"http": proxy_url, "https": proxy_url},
        timeout=TIMEOUT,
    )
    return session, target


def read_until(response: Any, marker: bytes) -> str:
    """The body of a streamed response up to and including the chunk that holds
    `marker`; the rest is never read, and the stream is closed. A body without
    the marker (a check page, an error) is read whole."""
    chunks: list[bytes] = []
    tail = b""
    try:
        for chunk in response.iter_content():
            chunks.append(chunk)
            if marker in tail + chunk:
                break
            tail = (tail + chunk)[-len(marker) :]
    finally:
        response.close()
    return b"".join(chunks).decode(getattr(response, "encoding", None) or "utf-8", "replace")


class Headers:
    """The run's request template and its state, shared by every exit (and
    every worker in a pool)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.request: dict | None = None
        self._capturing = False
        #: Exits in a row that stepped back to the browser.
        self.streak = 0
        self.disabled = False
        #: The run has reported the header names of a page that came over HTTP.
        self._http_names_reported = False

    def claim_capture(self) -> bool:
        """Whether this session should record a NetLog: only one at a time,
        and only until a template is read."""
        with self._lock:
            if self.request is not None or self._capturing:
                return False
            self._capturing = True
            return True

    def claim_http_names(self) -> bool:
        """True for the first page over HTTP in the run: it reports its header names."""
        with self._lock:
            if self._http_names_reported:
                return False
            self._http_names_reported = True
            return True

    def offer(self, requests: list[dict]) -> None:
        with self._lock:
            self._capturing = False
            if self.request is None and requests:
                self.request = requests[-1]

    def stepped_back(self) -> bool:
        """Count an exit that stepped back; True when the run should too."""
        with self._lock:
            self.streak += 1
            if self.streak >= FALLBACK_EXITS:
                self.disabled = True
            return self.disabled

    def worked(self) -> None:
        with self._lock:
            self.streak = 0


# -- the session ------------------------------------------------------------------


class LinkClient:
    """Asks Google's host for a path on the exit a page came over HTTP from, with
    that page's cookies and Chromium's headers as for a click from the results
    page. For the link resolver's thread: it has an HTTP client of its own, so it
    never shares one with the session's searches."""

    def __init__(self, proxy_url: str, request: dict, cookie: str, origin: str, http=None) -> None:
        self._proxy_url = proxy_url
        self._request = request
        self._cookie = cookie
        self._origin = origin
        self._http = http

    def _headers(self) -> list[tuple[str, str]]:
        out, referer = [], ("referer", self._origin + "/")
        for name, value in replay_headers(self._request, self._cookie):
            if name == "referer":
                continue
            out.append((name, "same-origin" if name == "sec-fetch-site" else value))
            if name == "accept-language":
                out.append(referer)
        return out if referer in out else out + [referer]

    def get(self, path: str, timeout: float = TIMEOUT) -> tuple[int, str, str] | None:
        """Status, Location and body of `path`, redirects not followed, within
        `timeout` seconds (at most `TIMEOUT`); None on an error."""
        if self._http is None:
            self._http, _ = curl_session(self._request, self._proxy_url)
        try:
            response = self._http.get(
                self._origin + path,
                headers=self._headers(),
                allow_redirects=False,
                timeout=min(timeout, TIMEOUT),
            )
        except Exception:
            return None
        return response.status_code, response.headers.get("location") or "", response.text

    def close(self) -> None:
        if self._http is not None:
            try:
                self._http.close()
            except Exception:
                pass
            self._http = None


class HybridSession:
    """A browser session whose results pages come over HTTP while Google
    serves them there, and from the browser otherwise.

    Offers what the scraper calls on any session. `on_event` receives the
    hybrid's own events; it is called on the session's thread. With
    `pages_over_http` off every results page comes from the browser, and the
    session is kept only for what its links are resolved with.
    """

    def __init__(
        self,
        inner: Any,
        proxy_url: str | None,
        headers: Headers,
        on_event=None,
        *,
        pages_over_http: bool = True,
        cut_pages: bool = False,
    ) -> None:
        self.inner = inner
        self.name = getattr(inner, "name", "patchright")
        self._pages_over_http = pages_over_http
        self._cut_pages = cut_pages
        self._proxy_url = proxy_url
        self._headers = headers
        self._emit = on_event or (lambda event: None)
        self._netlog: str | None = None
        self._http = None
        self._cookie = ""
        #: Cookies a response over HTTP deleted, still in the browser's jar.
        self._deleted: set[str] = set()
        self._series = 0
        self._weak = 0
        self._off = False
        #: (query, page number, html) of the last page that came over HTTP,
        #: so "next page" can follow it there, and the hl and gl it was asked with.
        #: Past `SIGN_IN_FROM` the html stays that of the last page with a "Next" link.
        self._last: tuple[str, int, str] | None = None
        self._locale: dict[str, str | None] = {}
        self._last_source: str | None = None
        #: (query, page number, html) of the Web results the last page took its
        #: organic results from: without a "Next" link it is followed from theirs.
        self._web: tuple[str, int, str] | None = None
        #: A served browser search happened while a NetLog was being recorded.
        self._recorded = False
        #: The NetLog being recorded has been read; closing the browser only removes it.
        self._netlog_read = False
        #: A recorded NetLog held no request; this session does not try again.
        self._capture_failed = False
        #: Whether the browser has been served on this exit since it opened.
        #: A new exit's first search goes through the browser: the HTTP side
        #: with a copied profile's cookies is refused on an exit's first query.
        self._opened_served = False
        #: The last request over HTTP brought results: the Web results are asked
        #: for only then, since asking right after an exit's first browser page
        #: gets most exits refused.
        self._http_served = False

    @property
    def profile_dir(self) -> str | None:
        return self.inner.profile_dir

    @property
    def signed_out(self) -> bool:
        return getattr(self.inner, "signed_out", True)

    @property
    def http_off(self) -> bool:
        """The HTTP side gave up on this exit; every page now comes from the browser."""
        return self._off

    # -- lifecycle ------------------------------------------------------------

    def __enter__(self) -> HybridSession:
        self._start_netlog()
        try:
            self.inner.__enter__()
        except BaseException:
            self._read_netlog()  # releases the capture for another session
            raise
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def resume(self) -> None:
        self._start_netlog()
        self.inner.resume()

    def suspend(self) -> str:
        path = self.inner.suspend()
        self._read_netlog()
        return path

    def close(self) -> None:
        try:
            self.inner.close()
        finally:
            self._read_netlog()
            if self._http is not None:
                try:
                    self._http.close()
                except Exception:
                    pass
                self._http = None

    def needs_restart(self) -> bool:
        """A NetLog is complete only once the browser is closed: after a served
        search on a recording browser, the scraper restarts it to read one."""
        return self._netlog is not None and self._recorded

    def _start_netlog(self) -> None:
        self._recorded = False
        if (
            self._headers.request is not None
            or self._capture_failed
            or not self._headers.claim_capture()
        ):
            self.inner.netlog = None
            return
        fd, self._netlog = tempfile.mkstemp(prefix="serpmaven-netlog-", suffix=".json")
        os.close(fd)
        self._netlog_read = False
        self.inner.netlog = self._netlog

    def _read_netlog(self) -> None:
        path, self._netlog = self._netlog, None
        self.inner.netlog = None
        if path is None:
            return
        requests: list[dict] = []
        try:
            if not self._netlog_read:
                requests = read_netlog(path, host=urlsplit(search_page()).netloc)
        except Exception as exc:
            self._emit({"event": "hybrid_headers_failed", "error": type(exc).__name__})
        finally:
            # Nothing of it is kept but the parsed template.
            try:
                os.remove(path)
            except OSError:
                pass
        if not self._netlog_read:
            self._learn(requests)

    def _read_open_netlog(self) -> None:
        """Read Chromium's headers off the NetLog while the browser is still open, so
        the links of an exit's first pages are asked on that exit too. A log that
        cannot be read yet is read at the next page, or once the browser closes."""
        if self._netlog is None or self._netlog_read or self._headers.request is not None:
            return
        try:
            requests = read_netlog(self._netlog, host=urlsplit(search_page()).netloc)
        except Exception:
            return
        if requests:
            self._netlog_read = True
            self._learn(requests)

    def _learn(self, requests: list[dict]) -> None:
        """Offer a NetLog's requests as the run's template, and report them."""
        self._headers.offer(requests)
        # The last answered request: a redirect or retry before it is not the page shown.
        answered = next((r["response"] for r in reversed(requests) if r.get("response")), None)
        if answered:
            self._emit(response_headers_event("browser", header_names(answered)))
        if self._headers.request is not None and requests:
            self._emit({"event": "hybrid_headers", "requests": len(requests)})
        elif self._recorded:
            # A served search left no request in the log (an engine or a
            # browser that does not write it): one try, not a restart after
            # every search.
            self._capture_failed = True

    # -- browser pass-throughs ----------------------------------------------------

    def visit(self, url: str, dwell_seconds: float) -> bool:
        return self.inner.visit(url, dwell_seconds)

    def blank(self) -> None:
        self.inner.blank()

    # -- searching ----------------------------------------------------------------

    def _usable(self) -> bool:
        return (
            self._pages_over_http
            and self._headers.request is not None
            and not self._headers.disabled
            and not self._off
            and self._opened_served
            and self._proxy_url is not None
        )

    def search(self, query: str, hl: str | None = None, gl: str | None = None) -> Fetched:
        self._locale = {k: v for k, v in (("hl", hl), ("gl", gl)) if v}
        self._web = None
        if self._usable():
            fetched = self._fetch(query, 1)
            if fetched is not None:
                return fetched
        return self._browser(lambda: self.inner.search(query, **self._locale), query)

    def next_page(self) -> Fetched | None:
        web, self._web = self._web, None
        return self._follow() or self._follow_web(web)

    def _follow_web(self, web: tuple[str, int, str] | None) -> Fetched | None:
        """The next page from the Web results of a page that ends its query: a
        thin page may lack the "Next" link those have. The page after it is Web
        results too, since Google has no ordinary one to offer."""
        if web is None or 'id="pnnext"' not in web[2]:
            return None
        query, page, html = web
        if page * 10 >= SIGN_IN_FROM and self.signed_out:
            return self._more_results(query, page + 1, html)
        fetched = self.web_results(query, page + 1)
        if fetched is None:
            return Fetched("", 0, "", web=True, error="the next page of Web results did not load")
        self._last_source = "http"
        self._last = (query, page + 1, "")
        self.follow_web_results(query, page + 1, fetched)
        return replace(fetched, web=True)

    def _follow(self) -> Fetched | None:
        if self._last_source == "http" and self._last is not None:
            # The browser is not on this query's page, so its "Next" would be
            # another query's: the next page is opened from the query itself.
            query, page, html = self._last
            if 'id="pnnext"' not in html:
                return None  # Google has no further page
            if page * 10 >= SIGN_IN_FROM and self.signed_out:
                return self._more_results(query, page + 1, html)
            fetched = self._fetch(query, page + 1) if self._usable() else None
            if fetched is not None:
                return fetched
            return self._browser(
                lambda: self.inner.open_results(query, page * 10, **self._locale), query, page + 1
            )
        return self._browser(self.inner.next_page, None)

    def _more_results(self, query: str, page: int, html: str) -> Fetched | None:
        """A page past Google's sign-in page, over HTTP or else in the browser.
        `html` is the last results page with a "Next" link."""
        start = (page - 1) * 10
        if self._usable():
            fetched = self._fetch(query, page, parse_serp(html)["pagination"]["next"])
            if fetched is not None:
                self._last = (query, page, html)
                return fetched if fetched.html else None

        def in_browser() -> Fetched | None:
            # The browser is on another query's page: open this one's first.
            opened = self.inner.open_results(query, SIGN_IN_FROM - 10, **self._locale)
            if not classify(opened.url, opened.html, opened.status).served:
                return opened
            return self.inner.more_results(start)

        return self._browser(in_browser, query, page)

    def google_cookie_records(self) -> tuple[dict, ...]:
        """The Google cookies as they stand after the HTTP side's pages too:
        those are folded into the browser first."""
        # Deletions count even when they emptied the header.
        if self._cookie or self._deleted:
            self.inner.set_google_cookies(self._cookie, tuple(sorted(self._deleted)))
            self._deleted.clear()
        return self.inner.google_cookie_records()

    def link_client(self) -> LinkClient | None:
        """For the page this session just fetched, over HTTP or in the browser:
        what its links are asked with, on this exit and with the cookies as
        they are now. None until Chromium's request headers have been read."""
        if self._headers.request is None or not self._proxy_url or not self._cookie:
            return None
        home = urlsplit(search_page())
        origin = f"{home.scheme}://{home.netloc}"
        return LinkClient(self._proxy_url, self._headers.request, self._cookie, origin)

    def _browser(self, call, query: str | None, page: int = 1) -> Fetched | None:
        if self._cookie:
            self.inner.set_google_cookies(self._cookie, tuple(sorted(self._deleted)))
            self._deleted.clear()
        fetched = call()
        self._last_source = "browser"
        self._last = None
        if fetched is not None and classify(fetched.url, fetched.html, fetched.status).served:
            self._cookie = self.inner.google_cookies()
            self._recorded = self._netlog is not None
            self._opened_served = True
            self._read_open_netlog()
        return fetched

    def _fetch(self, query: str, page: int, next_link: str | None = None) -> Fetched | None:
        """One results page over HTTP, or None when the browser has to take it.
        With `next_link`, an earlier page's "Next", Google's "More results"
        loader is asked for it; the answer has no html when no results are left."""
        start = (page - 1) * 10
        if next_link:
            url = more_results_url(next_link, start)
        else:
            url = results_url(
                query,
                self._locale.get("hl") or self.inner.hl,
                self._locale.get("gl") or self.inner.gl,
                start,
                getattr(self.inner, "params", None),
            )
        if not self._cookie:
            self._cookie = self.inner.google_cookies()
        mark = time.monotonic()
        served_before, self._http_served = self._http_served, False
        try:
            response, html = self._get(url)
        except Exception as exc:
            self._end_series("error", type(exc).__name__)
            return None
        load = round(time.monotonic() - mark, 2)
        self._report_names(response)
        self._cookie = fold_cookies(self._cookie, set_cookie_headers(response), self._deleted)
        if next_link:
            html = more_results_page(html, response.status_code, next_link, start)
            if html is None:
                self._http_served = served_before
                return Fetched(str(response.url), response.status_code, "")
        verdict = classify(response.url, html, response.status_code)
        if not verdict.served:
            return self._unserved(verdict.kind, response, html, load)
        # "No results" is an answer; an ordinary page without results is not.
        parsed = parse_serp(html) if verdict.kind == "ok" else {}
        if verdict.kind == "ok" and not any(
            parsed.get(f) for f in ("organic_results", "ai_overview", "local_results")
        ):
            self._end_series("empty")
            return None
        self._http_served = True
        self._series += 1
        if self._series == GOOD_SERIES:
            # A long series clears the run's count of exits that stepped back,
            # even when it never ends in a check (a capped or retired exit).
            self._headers.worked()
        self._last_source = "http"
        self._last = (query, page, html)
        return Fetched(
            url=results_from(next_link, start) if next_link else str(response.url),
            status=response.status_code,
            html=html,
            timings={"http": load},
        )

    def _get(self, url: str) -> tuple[Any, str]:
        """The response for `url` with the browser's headers, and its page."""
        headers = replay_headers(self._headers.request, self._cookie)
        if self._cut_pages:
            response = self._client().get(url, headers=headers, stream=True)
            return response, read_until(response, FOOTER)
        response = self._client().get(url, headers=headers)
        return response, response.text

    def web_results(self, query: str, page: int = 1) -> Fetched | None:
        """Google's Web results (`udm=14`) for `query` over HTTP, for a page
        already served whose organic results are thin. None when the last request
        over HTTP brought no results, or when this one does not; the exit's next
        search goes on as if it had not been asked."""
        if not self._usable() or not self._http_served:
            return None
        params = {**(getattr(self.inner, "params", None) or {}), "udm": "14"}
        hl = self._locale.get("hl") or self.inner.hl
        gl = self._locale.get("gl") or self.inner.gl
        url = results_url(query, hl, gl, (page - 1) * 10, params)
        if not self._cookie:
            self._cookie = self.inner.google_cookies()
        mark = time.monotonic()
        self._http_served = False
        try:
            response, html = self._get(url)
        except Exception as exc:
            self._emit({"event": "web_results_failed", "reason": type(exc).__name__})
            return None
        self._cookie = fold_cookies(self._cookie, set_cookie_headers(response), self._deleted)
        verdict = classify(response.url, html, response.status_code)
        if verdict.kind != "ok":
            self._emit({"event": "web_results_failed", "reason": verdict.kind})
            return None
        self._http_served = True
        load = round(time.monotonic() - mark, 2)
        return Fetched(str(response.url), response.status_code, html, timings={"http": load})

    def follow_web_results(self, query: str, page: int, web: Fetched) -> None:
        """Page `page` of `query` shows the results of `web`, so the query may go
        on from there. Web results the caller turned down are not followed."""
        self._web = (query, page, web.html)

    def _unserved(self, kind: str, response: Any, html: str, load: float) -> Fetched | None:
        """A page over HTTP that is not results. The sign-in page is Google's
        answer for this page wherever it is asked, so the browser is not sent
        for it and the scraper ends the query's pages on it; anything else ends
        the HTTP series and the browser takes the query."""
        if kind == SIGN_IN:
            return Fetched(str(response.url), response.status_code, html, timings={"http": load})
        self._end_series("check" if kind == "no_js" else kind)
        return None

    def _report_names(self, response: Any) -> None:
        """Emit the header names of the run's first page over HTTP."""
        if not self._headers.claim_http_names():
            return
        try:
            names = header_names(_header_pairs(response.headers))
        except Exception as exc:
            self._emit({"event": "hybrid_headers_failed", "error": type(exc).__name__})
        else:
            self._emit(response_headers_event("http", names))

    def _client(self):
        if self._http is None:
            self._http, target = curl_session(self._headers.request, self._proxy_url)
            self._emit({"event": "hybrid_client", "impersonate": target})
        return self._http

    def _end_series(self, reason: str, error: str | None = None) -> None:
        """The HTTP side stopped; the browser takes the query."""
        served, self._series = self._series, 0
        self._emit(
            {
                "event": "hybrid_series",
                "pages": served,
                "stop": reason,
                **({"error": error} if error else {}),
            }
        )
        if served >= GOOD_SERIES:
            self._headers.worked()
        # Whatever stopped it: the browser takes the query next, and when the
        # exit itself is refused there the scraper retires it anyway. A refusal
        # the browser then gets past is Google turning the HTTP side away, and
        # asking again only collects more refusals.
        weak = served < FALLBACK_MIN
        self._weak = self._weak + 1 if weak else 0
        if self._weak >= FALLBACK_SERIES:
            self._off = True
            run = self._headers.stepped_back()
            self._emit({"event": "hybrid_fallback", "run": run, "reason": reason})
