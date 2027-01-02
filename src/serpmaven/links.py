"""Recover result destinations by asking Google's /goto redirect.

A results page usually carries only an encrypted `/goto?url=<token>` per result.
Requesting that redirect answers with the destination in `Location`, and a token
works from any client, so a link costs one small request.

The resolver uses its own sticky proxy session, never the browser's, so link
resolution does not touch the warmed browser session, and its traffic goes
through a relay so it is counted like everything else.

A page that came over HTTP is resolved on its own exit instead: each result's
anchor carries a ping URL, which Google may answer there with a small page
naming the destination. When the ping answers with nothing (204, or a page that
names no destination), the result's /goto is asked on the same exit; asked from
a fresh exit it is refused. After an empty ping the rest of that page goes
straight to /goto.

Google answers only a few of a page's links at once, through the ping URL or
/goto alike; the rest get a "Verifying your request" page that reloads the same
/goto after a delay of a few seconds. Asked again once that delay has passed,
the /goto redirects to the result, as it does for a browser left on the page.
"""

from __future__ import annotations

import html
import math
import re
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlsplit

from lxml import html as lxml_html

from .relay import Relay

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
)
TIMEOUT_S = 30
#: /goto links resolved at once for one page.
PARALLEL = 4
#: Seconds one request for a link may take, and how many times it is sent when it
#: fails: an answer takes well under a second, and one failed connection says
#: little about the exit.
ASK_TIMEOUT_S = 10.0
ASK_TRIES = 2
# An ask the time ran out on: it names no destination, and the exit did not fail.
NO_ANSWER = (0, "", "")
#: Seconds one page's ping lookups may take; the rest go to the /goto resolver.
PING_BUDGET_S = 30.0
#: Google answers some result links with a "Verifying your request" page that
#: refreshes to the same /goto after a delay, and that /goto then redirects to
#: the result. Seconds a page may spend asking those links again.
HELD_BUDGET_S = 105.0
#: The longest refresh delay worth waiting out; a link held longer stays empty.
#: Google's delays grow with each link asked of a page: the tenth can be held for
#: well over a minute.
HELD_WAIT_MAX_S = 90
#: Times a held link is asked again before it is left empty.
HELD_ROUNDS = 2
#: Seconds added to the refresh delay before asking again.
HELD_MARGIN_S = 0.5
#: Google's answer to a ping URL names the destination in a refresh tag and in
#: the script that navigates to it.
_REFRESH = re.compile(r'<meta[^>]*content="0;url=([^"]+)"')
_SCRIPT = re.compile(r"redirectUrl='([^']+)'")
#: The "Verifying your request" page's refresh: a delay and the /goto it reloads.
_HELD = re.compile(r'<meta[^>]*content="(\d+);url=(/goto\?[^"]+)"')
#: The same page without a refresh tag: its script waits `delayMillis`, then
#: follows `redirectUrl` after `autoContinueMillis` more.
_HELD_DELAY = re.compile(r"\bdelayMillis=(\d+)")
_HELD_CONTINUE = re.compile(r"\bautoContinueMillis=(\d+)")
_HELD_GOTO = re.compile(r"\bredirectUrl='(/goto\?[^']+)'")
#: The page's slot for a computed challenge. Filled or empty, the same /goto
#: asked again after the page's delay is answered with the destination, so a
#: filled one is waited out like any hold and only counted apart.
_HELD_CHALLENGE = re.compile(r"\bchallengeString='([^']*)'")
#: Waits out a held link's delay; replaced in tests.
_sleep = time.sleep
#: Google's own hosts: google.com, google.de, google.co.uk, google.com.br,
#: google.cat and their subdomains.
_GOOGLE_HOST = re.compile(r"(?:.+\.)?google\.(?:com|cat|co\.[a-z]{2}|com\.[a-z]{2}|[a-z]{2})")


def ping_paths(page: str) -> dict[str, str]:
    """Each result anchor's /goto href, mapped to the same anchor's ping URL."""
    paths: dict[str, str] = {}
    for anchor in lxml_html.fromstring(page).iter("a"):
        href, ping = anchor.get("href") or "", anchor.get("ping") or ""
        if href.startswith("/goto?") and ping.startswith("/url?"):
            paths.setdefault(href, ping)
    return paths


def _destination(url: str | None) -> str | None:
    """`url` if it can be where a result leads: an absolute http(s) URL and not
    one of Google's own redirects. Google's "Verifying your request" page names
    the same /goto again, relative, and that is not a destination."""
    if not url:
        return None
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
        _ = parts.port  # raises on a port that is not a number in range
    except ValueError:  # a malformed URL: an unclosed IPv6 bracket, a bad port
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    if parts.path in ("/goto", "/url") and _GOOGLE_HOST.fullmatch(host):
        return None
    return url


def ping_destination(body: str) -> str | None:
    """The destination named by Google's answer to a ping URL."""
    if match := _REFRESH.search(body):
        return _destination(html.unescape(match.group(1)))
    if match := _SCRIPT.search(body):
        return _destination(_js_unescape(match.group(1)))
    return None


def _js_unescape(text: str) -> str:
    """`text` with the hex escapes of a JavaScript string literal decoded."""
    return re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), text)


def held_refresh(body: str) -> tuple[int, str] | None:
    """The delay in seconds and the /goto path of Google's "Verifying your
    request" page, or None when `body` is not that page. The page names them in
    a refresh tag, or only in its script; a page that also carries a challenge
    is read the same way (see `held_challenge`)."""
    if "/goto?" not in body:
        return None
    if match := _HELD.search(body):
        return int(match.group(1)), html.unescape(match.group(2))
    goto, delay = _HELD_GOTO.search(body), _HELD_DELAY.search(body)
    if not goto or not delay:
        return None
    more = _HELD_CONTINUE.search(body)
    millis = int(delay.group(1)) + (int(more.group(1)) if more else 0)
    return math.ceil(millis / 1000), _js_unescape(goto.group(1))


def held_challenge(body: str) -> int | None:
    """The length of the challenge a "Verifying your request" page asks for, or
    None when `body` is not that page or its challenge is empty."""
    if "/goto?" not in body:
        return None
    match = _HELD_CHALLENGE.search(body)
    return len(match.group(1)) if match and match.group(1) else None


#: Kinds counted in `LinkResolver.outcomes`.
OUTCOMES = (
    "ping_empty",
    "held",
    "held_resolved",
    "held_unresolved",
    "challenge",
    "challenge_resolved",
    "refused",
    "error",
)


def _read(answer: tuple[int, str, str]) -> tuple[str | None, tuple[int, str] | None]:
    """The destination a ping or /goto answer names, or the hold of a "Verifying
    your request" page; (None, None) when it gives neither."""
    status, location, body = answer
    if 300 <= status < 400:
        return _destination(location), None
    if status == 200:
        link = ping_destination(body)
        return link, None if link else held_refresh(body)
    return None, None


def _refused(location: str) -> bool:
    host = urlsplit(location).netloc.lower()
    return "/sorry" in location or host.startswith(("sorry.", "consent."))


class _AlwaysProxy(urllib.request.ProxyHandler):
    """A ProxyHandler that never bypasses its proxy.

    The stock one asks `proxy_bypass`, which on Windows reads the registry's
    ProxyOverride list, so a host the system marks local goes direct - out of
    the relay's count and, for a real host, out of the proxy.
    """

    def proxy_open(self, req, proxy, type):
        req.set_proxy(urlsplit(proxy).netloc, "http")
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


class LinkResolver:
    """Turn `https://www.google.com/goto?url=...` into the destination URL.

    `upstream` is a Playwright-style proxy dict for a session of its own, or
    None for a direct connection. A refusal (a redirect to /sorry, or no
    Location at all) disables the resolver for the rest of the run rather than
    spending more requests on an exit Google has started refusing.
    """

    def __init__(
        self,
        upstream: dict[str, str] | None,
        *,
        relay_factory: Callable[..., Any] | None = Relay,
        timeout: float = TIMEOUT_S,
    ) -> None:
        self._relay = None
        #: What `reading` opens pages with: the relay's address, and its `pins` when
        #: there is no proxy behind it.
        self.proxy_url: str | None = None
        self.pins: dict[str, str] | None = None
        self._lock = threading.Lock()
        #: Requests in flight on the resolver's own exit, across every page whose
        #: links resolve at once: PARALLEL in all, not per page.
        self._slots = threading.BoundedSemaphore(PARALLEL)
        self.resolved = 0
        self.failed = 0
        #: How lookups ended, by kind (see `OUTCOMES`): a ping that answered with
        #: nothing, a link held on the "Verifying your request" page and what came
        #: of it, a held page that carried a challenge and how many of those
        #: resolved, a refusal, an error.
        self.outcomes: Counter[str] = Counter()
        #: Called with the challenge's length when a held page asks for one.
        self.on_challenge: Callable[[int], None] | None = None
        if relay_factory is not None and (
            upstream is None or upstream["server"].startswith("http://")
        ):
            self._relay = relay_factory(upstream)
            self.proxy_url = self._relay.start()
            self.pins = self._relay.pins if upstream is None else None
        elif upstream is not None:
            # A SOCKS5 or HTTPS upstream the relay cannot speak; urllib cannot
            # either, so there is no way to resolve through it.
            self.enabled = False
            self._opener = None
            return
        handlers: list[Any] = [_NoRedirect]
        if self.proxy_url:
            handlers.insert(0, _AlwaysProxy({"http": self.proxy_url, "https": self.proxy_url}))
        else:
            handlers.insert(0, urllib.request.ProxyHandler({}))  # ignore proxy env vars
        self._opener = urllib.request.build_opener(*handlers)
        self._timeout = timeout
        self.enabled = True

    @property
    def lock(self) -> threading.Lock:
        """Held whenever a link is written into a result, so a caller holding
        it can copy records that are still being filled in."""
        return self._lock

    @property
    def bytes(self) -> int:
        return self._relay.total if self._relay is not None else 0

    def hosts(self) -> dict[str, int]:
        return self._relay.hosts() if self._relay is not None else {}

    def resolve(self, goto_url: str) -> str | None:
        if not self.enabled:
            return None
        request = urllib.request.Request(
            goto_url,
            headers={"User-Agent": UA, "Accept": "text/html", "Accept-Language": "en-US,en;q=0.9"},
        )
        try:
            with self._slots:
                if not self.enabled:  # refused while this request waited for a slot
                    return None
                try:
                    response = self._opener.open(request, timeout=self._timeout)
                    location = response.headers.get("Location")
                    body = response.read()
                except urllib.error.HTTPError as err:
                    location = err.headers.get("Location") if 300 <= err.code < 400 else None
                    body = err.read()
        except Exception:
            with self._lock:
                self.failed += 1
                self.outcomes["error"] += 1
            return None
        if not location:
            self._challenge(body.decode("utf-8", "replace") if body else "")
        if not location or _refused(location):
            with self._lock:
                self.failed += 1
                self.outcomes["refused"] += 1
                self.enabled = False
            return None
        link = _destination(location)
        with self._lock:
            if link is None:  # a redirect to Google's own page: a miss, not a refusal
                self.failed += 1
            else:
                self.resolved += 1
        return link

    def fill(self, results: list[dict[str, Any]]) -> None:
        """Resolve every result that has a /goto redirect and no link yet.

        Up to PARALLEL requests run at once. A refusal disables the resolver,
        so the requests still queued behind it are not sent. Each link is
        written into its result as soon as its request is answered.
        """
        todo = [
            r
            for r in results
            if r.get("link") is None and "/goto?" in (r.get("redirect_link") or "")
        ]
        if not todo:
            return

        def one(result: dict[str, Any]) -> None:
            link = self.resolve(result["redirect_link"])
            with self._lock:
                result["link"] = link

        with ThreadPoolExecutor(max_workers=min(PARALLEL, len(todo))) as pool:
            list(pool.map(one, todo))

    def fill_from_pings(
        self,
        results: list[dict[str, Any]],
        page: str,
        get: Callable[[str, float], tuple[int, str, str] | None],
        state: dict[str, bool] | None = None,
    ) -> bool:
        """Resolve a page's /goto links on the exit the page came from.

        `get(path, timeout)` asks Google's host for `path` there within
        `timeout` seconds and returns the status, the Location and the body, or
        None on an error. Each result is asked through its anchor's ping URL,
        and through its /goto when the ping names no destination; once a ping
        has answered with nothing, the page's other results go straight to
        /goto. A refusal, or an error twice in a row, ends asking for this page,
        as does `PING_BUDGET_S`; the resolver itself stays on, since another exit is
        another answer. A result Google holds on its "Verifying your request"
        page is asked again once that page's own delay has passed
        (`_follow_held`). A result left without a link is counted by `fill`,
        which tries it next, or here when `fill` will not. Returns False once
        the exit refused or failed, so a caller does not ask it again for this
        page. A caller asking one page in several calls passes the same `state`
        dict to each, so what one call learned about the page's pings holds for
        the next.
        """
        state = {} if state is None else state
        pings = ping_paths(page)
        deadline = time.monotonic() + PING_BUDGET_S
        held: list[tuple[float, dict[str, Any], str, int]] = []
        pings_empty = state.get("pings_empty", False)
        for result in results:
            redirect = result.get("redirect_link") or ""
            if result.get("link") is not None or "/goto?" not in redirect:
                continue
            goto = "/goto?" + redirect.split("/goto?", 1)[1]
            ping = pings.get(goto)
            if ping is None and not pings_empty:
                continue  # left to `fill`; once pings are empty, /goto is asked directly
            paths = [goto] if pings_empty or ping is None else [ping, goto]
            asked = self._ask(paths, get, deadline)
            if asked is None:
                if held:  # links already held are not asked again on this exit
                    self._note("held_unresolved", len(held))
                return False  # refused, or an error: nothing more from this exit
            link, hold, ping_was_empty, challenged = asked
            pings_empty = pings_empty or ping_was_empty
            state["pings_empty"] = pings_empty
            if hold is not None and hold[0] <= HELD_WAIT_MAX_S:
                self._note("held")
                held.append((time.monotonic() + hold[0], result, hold[1], 1, challenged))
            elif hold is not None:
                self._note("held")
                self._note("held_unresolved")
                self._count(result, None)
            elif link or time.monotonic() < deadline:
                self._count(result, link)
            else:
                break  # out of budget; the links already held still get their turn
        return self._follow_held(held, get)

    def _ask(
        self,
        paths: list[str],
        get: Callable[[str, float], tuple[int, str, str] | None],
        deadline: float,
    ) -> tuple[str | None, tuple[int, str] | None, bool, bool] | None:
        """Ask `paths` in turn (a ping, then the /goto) until one names a
        destination or a hold. Returns the link, the hold, whether the first
        path, a ping, answered with an empty body, and whether the hold carried
        a challenge; None on a refusal or an error. Stops early, with neither,
        once the budget is spent."""
        link, hold, empty, challenged = None, None, False, False
        for i, path in enumerate(paths):
            if deadline <= time.monotonic():
                break
            answer = self._get(get, path, deadline)
            if answer is None:
                return None
            link, hold = _read(answer)
            if hold:
                challenged = self._challenge(answer[2])
            if link or hold:
                break
            self._challenge(answer[2])
            if i == 0 and len(paths) > 1 and 200 <= answer[0] < 300 and not answer[2].strip():
                self._note("ping_empty")
                empty = True
        return link, hold, empty, challenged

    def _get(
        self,
        get: Callable[[str, float], tuple[int, str, str] | None],
        path: str,
        deadline: float,
    ) -> tuple[int, str, str] | None:
        """The answer for `path`, asked again after an error; None once Google
        refused it or the tries ran out, `NO_ANSWER` once the time did."""
        for _ in range(ASK_TRIES):
            left = deadline - time.monotonic()
            if left <= 0:
                return NO_ANSWER
            answer = get(path, min(ASK_TIMEOUT_S, left))
            if answer is None:
                self._note("error")
            elif _refused(answer[1]):
                self._note("refused")
                return None
            else:
                return answer
        return None if time.monotonic() < deadline else NO_ANSWER

    def _follow_held(
        self,
        held: list[tuple[float, dict[str, Any], str, int, bool]],
        get: Callable[[str, float], tuple[int, str, str] | None],
    ) -> bool:
        """Ask each held link's /goto again once its refresh delay has passed,
        as a browser left on the page would; a link held again gets up to
        `HELD_ROUNDS` in all. A refusal, or an error twice in a row, ends it for
        this page and returns False; so does `HELD_BUDGET_S`, which returns True."""
        deadline = time.monotonic() + HELD_BUDGET_S
        while held:
            held.sort(key=lambda item: item[0])
            due, result, path, round_, challenged = held.pop(0)
            ask_at = due + HELD_MARGIN_S
            if ask_at >= deadline:
                for _, rest, _, _, _ in [(due, result, path, round_, challenged), *held]:
                    self._note("held_unresolved")
                    self._count(rest, None)
                return True
            _sleep(max(0.0, ask_at - time.monotonic()))
            answer = self._get(get, path, deadline)
            if answer is None:
                self._note("held_unresolved", 1 + len(held))
                return False
            status, location, body = answer
            link = None
            if 300 <= status < 400:
                link = _destination(location)
            elif status == 200:
                link = ping_destination(body)
                hold = None if link else held_refresh(body)
                if hold is not None:
                    challenged = self._challenge(body) or challenged
                if hold is not None and hold[0] <= HELD_WAIT_MAX_S and round_ < HELD_ROUNDS:
                    held.append(
                        (time.monotonic() + hold[0], result, hold[1], round_ + 1, challenged)
                    )
                    continue
            self._note("held_resolved" if link else "held_unresolved")
            if link and challenged:
                self._note("challenge_resolved")
            self._count(result, link)
        return True

    def _note(self, kind: str, n: int = 1) -> None:
        with self._lock:
            self.outcomes[kind] += n

    def _challenge(self, body: str) -> bool:
        """Count a held page that asks for a challenge, and report its length.
        Returns whether `body` carried one."""
        length = held_challenge(body)
        if length is None:
            return False
        self._note("challenge")
        if self.on_challenge is not None:
            self.on_challenge(length)
        return True

    def _count(self, result: dict[str, Any], link: str | None) -> None:
        with self._lock:
            if link:
                self.resolved += 1
                result["link"] = link
            elif not self.enabled:
                self.failed += 1

    def close(self) -> None:
        if self._relay is not None:
            self._relay.stop()
