"""One browser identity: one profile, one proxy session, one cookie jar.

- Patchright, headful: headless builds announce `HeadlessChrome` in the UA.
- A persistent context with `no_viewport=True`, so the page reports the real
  screen rather than an emulated one.
- `locale` is never set: setting it through the context makes the main thread
  and Web Workers disagree. `timezone_id` goes through CDP emulation and agrees
  in workers, and is off unless asked for.
- Every query opens its results page, `/search?q=`, directly, without the
  autocomplete traffic that typing into the search box fires.
"""

from __future__ import annotations

import base64
import math
import shutil
import string
import tempfile
import time
from dataclasses import dataclass, field, replace
from html import escape
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit

from . import leftovers

HOME_URL = "https://www.google.com/?hl=en"


COOKIE_KEYS = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")
#: The values the browser takes for a cookie's sameSite.
SAME_SITE = ("Strict", "Lax", "None")


def google_cookie(cookie: dict) -> bool:
    """Whether a cookie belongs to google.com, the only Google host the scraper
    talks to; cookies of country domains would never be sent."""
    domain = cookie.get("domain")
    if not isinstance(domain, str):
        return False
    host = domain.lower().strip(".")
    return host == "google.com" or host.endswith(".google.com")


def load_cookies(path: str) -> tuple[dict, ...]:
    """Google cookies from a JSON file: a list of Playwright cookie records, or
    an object with such a list under "cookies". Other domains and expired
    cookies are dropped; a file without a live NID is refused, since that is
    the cookie Google's trust rides on."""
    import json

    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    records = data.get("cookies") if isinstance(data, dict) else data
    if not isinstance(records, list):
        raise ValueError(f"{path}: expected a list of cookies or an object with 'cookies'")
    out = []
    for c in records:
        if (
            not isinstance(c, dict)
            or not all(isinstance(c.get(k), str) and c[k] for k in ("name", "domain"))
            or not isinstance(c.get("value"), str)
        ):
            raise ValueError(f"{path}: every cookie needs name, value and domain")
        if not google_cookie(c):
            continue
        # A malformed field is refused here rather than by the browser, after a
        # proxy IP and a browser have been started for it.
        expires = c.get("expires", -1)
        if (
            isinstance(expires, bool)
            or not isinstance(expires, (int, float))
            or not math.isfinite(expires)
        ):
            raise ValueError(f"{path}: cookie {c['name']!r} has a malformed expires")
        if 0 < expires < time.time():
            continue  # already expired; the browser would drop it anyway
        if (
            any(not isinstance(c.get(k, False), bool) for k in ("httpOnly", "secure"))
            or c.get("sameSite", "Lax") not in SAME_SITE
            # The browser refuses a SameSite=None cookie that is not Secure.
            or (c.get("sameSite") == "None" and c.get("secure") is not True)
        ):
            raise ValueError(
                f"{path}: cookie {c['name']!r} has a malformed httpOnly, secure or sameSite"
            )
        cookie = {k: c[k] for k in COOKIE_KEYS if k in c}
        cookie.setdefault("path", "/")
        out.append(cookie)
    if not out:
        raise ValueError(f"{path}: no Google cookies in it")
    if not any(c["name"] == "NID" and c["value"] for c in out):
        raise ValueError(f"{path}: no live NID cookie in it")
    return tuple(out)


#: How the browser reports a navigation cut short by another one, before the
#: URL of the one that took over.
INTERRUPTED_BY = "is interrupted by another navigation to"


def search_page() -> str:
    """Google's results page without a query, on the host of `HOME_URL`: what
    cookies are read for and what the hybrid looks for in a NetLog."""
    home = urlsplit(HOME_URL)
    return urlunsplit((home.scheme, home.netloc, "/search", "", ""))


def results_url(
    query: str,
    hl: str = "en",
    gl: str | None = None,
    start: int = 0,
    extra: dict[str, str] | None = None,
) -> str:
    """Google's results page for `query`: `hl` is the interface language, `gl`
    the country the results are for (Google picks one from the exit if unset),
    `start` the first result's offset (10 for the second page), `extra` more
    parameters as they are (`uule`, `tbs`; see `url_params`). On the host of
    `HOME_URL`, so a test can point both at a local server."""
    params = {"q": query, "hl": hl}
    if gl:
        params["gl"] = gl
    if start:
        params["start"] = str(start)
    url = search_page() + "?" + urlencode(params)
    for name, value in (extra or {}).items():
        # A uule keeps its "+" and base64 as browsers send it.
        url += f"&{name}={quote(value, safe='+/=:,')}"
    return url


#: From this offset on (page 4) Google answers a signed-out results URL with a
#: "Sign in to continue" page instead of results.
SIGN_IN_FROM = 30


def _link_params(link: str) -> dict[str, str]:
    return {k: v[-1] for k, v in parse_qs(urlsplit(link).query).items()}


def results_from(next_link: str, start: int) -> str:
    """The results page `next_link` leads to, from result `start` on, without
    the Web filter: the loader answers that one with a 403."""
    params = _link_params(next_link) | {"start": str(start)}
    if params.get("udm") == "14":
        del params["udm"]
    return search_page() + "?" + urlencode(params)


def more_results_url(next_link: str, start: int) -> str:
    """The results from `start` on, as Google's own "More results" loader asks
    for them: signed out, that request is answered past `SIGN_IN_FROM` too.
    `next_link` is the "Next" link of an earlier page of the same query; it
    carries the query, the locale, any filters and `ei`, the page's id."""
    arc = f"srp_{_link_params(next_link).get('ei', '')}_1{start}"
    loader = {
        "asearch": "arc",
        "cs": "1",
        "yv": "3",
        "async": f"arc_id:{arc},ffilt:all,ve_name:MoreResultsContainer,use_ac:false,"
        f"inf:1,_id:arc-{arc},_pms:s,_fmt:pc",
    }
    return results_from(next_link, start) + "&" + urlencode(loader)


def more_results_page(body: str, status: int, next_link: str, start: int) -> str | None:
    """The loader's answer as a results page `classify` and `parse_serp` read,
    or None when Google has no further results. Any other answer, such as a
    captcha or an empty refusal, is returned as it came.

    The loader does not say whether more results follow, so a page of results
    gets a "Next" link: without one the cache and `--resume` would take it for
    the query's last page."""
    if status != 200 or not body.startswith(")]}'") or "<div" not in body:
        return body
    if "<h3" not in body:
        return None
    return (
        f'<div id="search"><div id="rso">{body[body.index("<div") :]}</div></div>'
        f'<a id="pnnext" href="{escape(results_from(next_link, start + 10))}"></a>'
    )


_UULE_KEY = string.ascii_uppercase + string.ascii_lowercase + string.digits + "-_"


def uule(location: str) -> str:
    """Google's `uule` for a place by its canonical name, e.g.
    "Austin,Texas,United States": results as searched from there."""
    raw = location.strip().encode("utf-8")
    if not 0 < len(raw) < len(_UULE_KEY):
        raise ValueError(f"location must be 1 to {len(_UULE_KEY) - 1} bytes long")
    return "w+CAIQICI" + _UULE_KEY[len(raw)] + base64.b64encode(raw).decode("ascii").rstrip("=")


def url_params(
    location: str | None = None,
    tbs: str | None = None,
    *,
    personalized: bool = True,
    autocorrect: bool = True,
    cr: str | None = None,
    lr: str | None = None,
    lean: bool = False,
) -> dict[str, str]:
    """The results-page parameters past `hl` and `gl`: `location` (a canonical
    place name, sent as `uule`), `tbs` (Google's time and other filters, e.g.
    "qdr:w" for the past week), `pws=0` when not `personalized`, `nfpr=1` when
    a misspelt query is to be searched as typed, and `cr` / `lr` to keep results
    to documents from some countries ("countryUS") or in some languages
    ("lang_en"); `lean` asks Google's Web results only (`udm=14`), ten links a
    page without the AI Overview, "People also ask" or related searches."""
    out = {}
    if location:
        out["uule"] = uule(location)
    if tbs:
        out["tbs"] = tbs
    if not personalized:
        out["pws"] = "0"
    if not autocorrect:
        out["nfpr"] = "1"
    if cr:
        out["cr"] = cr
    if lr:
        out["lr"] = lr
    if lean:
        out["udm"] = "14"
    return out


READY = "#rso, #search"
# Reject first: it sets the smaller cookie. The middle selector is the
# redirect form of the wall served to EU exits.
CONSENT_BUTTONS = (
    "button#W0wltc",
    'form[action="https://consent.google.com/save"]'
    ':has(input[name="set_eom"][value="true"]) button',
    "button#L2AGLb",
)
NAV_TIMEOUT_MS = 60_000
WARM_TIMEOUT_MS = 30_000


@dataclass(frozen=True)
class Fetched:
    """What one navigation left on screen."""

    url: str
    status: int | None
    html: str
    consent_dismissed: bool = False
    #: Seconds per step, e.g. {"load": 4.2}: where the time went.
    timings: dict[str, float] = field(default_factory=dict)
    #: The page is Google's Web results, asked for in place of an ordinary page.
    web: bool = False
    #: Why there is no page although Google has one; the other fields say nothing then.
    error: str | None = None


class BrowserSession:
    """A Patchright persistent context bound to one proxy session.

    Use as a context manager. The profile directory is temporary and removed on
    close, so an identity is never reused by accident after it is retired - unless
    the caller passes its own `profile_dir` with `keep_profile=True` (a user's
    signed-in profile), which is opened as it is and left in place.

    `browser_args` are extra Chromium switches. **Never pass a
    `--disable-features` here**: Chromium honours only the last such switch, so
    one from the caller silently discards Playwright's own list, which includes
    `OptimizationHints`.
    """

    name = "patchright"
    #: Whether the hybrid (see `hybrid`) can drive this session.
    hybrid_capable = True

    def __init__(
        self,
        proxy: dict[str, str] | None = None,
        *,
        headless: bool = False,
        channel: str | None = None,
        timezone_id: str | None = None,
        browser_args: list[str] | tuple[str, ...] = (),
        profile_dir: str | None = None,
        hl: str = "en",
        gl: str | None = None,
        cookies: list[dict] | tuple[dict, ...] = (),
        params: dict[str, str] | None = None,
        keep_profile: bool = False,
    ) -> None:
        self._hl = hl
        self._gl = gl
        self._params = dict(params or {})
        if any(a.startswith(("--disable-features", "--enable-features")) for a in browser_args):
            raise ValueError(
                "--disable-features/--enable-features would replace the browser's "
                "own list rather than add to it; not accepted"
            )
        self._proxy = proxy
        self._headless = headless
        self._channel = channel
        self._timezone_id = timezone_id
        self._args = list(browser_args)
        self._pw = None
        self._context = None
        self._job = None
        # A given directory is used as it is. It is removed on close unless
        # `keep_profile` says it belongs to the user (a signed-in profile).
        if keep_profile and not profile_dir:
            raise ValueError("keep_profile needs the profile_dir it keeps")
        self._profile = profile_dir
        self._keep_profile = keep_profile
        #: Cookies added before the first page, once: the profile keeps them
        #: across a restart.
        self._cookies = [dict(c) for c in cookies]
        self.page = None
        #: Offset of the last results loaded past `SIGN_IN_FROM`; the browser
        #: itself stays on the page before them.
        self._more_start = 0
        #: A file to record Chromium's NetLog into from the next launch; the
        #: hybrid reads its request headers from one.
        self.netlog: str | None = None

    @property
    def signed_out(self) -> bool:
        """Whether Google's sign-in page applies: a kept profile is the user's
        own, signed in to Google."""
        return not self._keep_profile

    @property
    def hl(self) -> str:
        return self._hl

    @property
    def gl(self) -> str | None:
        return self._gl

    @property
    def params(self) -> dict[str, str]:
        return self._params

    def launch_args(self) -> list[str] | None:
        args = list(self._args)
        if self.netlog:
            # The default capture mode keeps every request header in order and
            # strips cookie values, which the hybrid takes from the browser anyway.
            args += [f"--log-net-log={self.netlog}"]
        return args or None

    @property
    def profile_dir(self) -> str | None:
        return self._profile

    def __enter__(self) -> BrowserSession:
        if self._profile is None:
            self._profile = tempfile.mkdtemp(prefix="serpmaven-profile-")
        try:
            self._open()
        except Exception:
            self.close()
            raise
        return self

    def _open(self) -> None:
        self._context = self._launch(self._profile)
        if self._cookies:
            self._context.add_cookies(self._cookies)
            self._cookies = []
        pages = self._context.pages
        self.page = pages[0] if pages else self._context.new_page()

    def suspend(self) -> str:
        """Close the browser and keep its profile on disk, so it can be
        copied; `resume()` opens it again on the same proxy."""
        self._shut()
        return self._profile

    def resume(self) -> None:
        self._open()

    def _launch(self, profile: str):
        from patchright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self._job = leftovers.tie(leftovers.driver_pid(self._pw))
        return self._pw.chromium.launch_persistent_context(
            user_data_dir=profile,
            headless=self._headless,
            channel=self._channel,
            proxy=self._proxy,
            no_viewport=True,
            timezone_id=self._timezone_id,
            args=self.launch_args(),
        )

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._shut()
        if self._profile and not self._keep_profile:
            shutil.rmtree(self._profile, ignore_errors=True)
        self._profile = None

    def _shut(self) -> None:
        for step in (
            lambda: self._context and self._context.close(),
            lambda: self._pw and self._pw.stop(),
        ):
            try:
                step()
            except Exception:
                pass
        leftovers.release(self._job)
        self._context = self._pw = self._job = self.page = None

    # -- warming -------------------------------------------------------------

    def visit(self, url: str, dwell_seconds: float) -> bool:
        """Open a warm-up page and stay on it. Returns whether it arrived."""
        try:
            self.page.goto(url, wait_until="domcontentloaded", timeout=WARM_TIMEOUT_MS)
        except Exception:
            return False
        time.sleep(dwell_seconds)
        return True

    # -- searching -----------------------------------------------------------

    def search(self, query: str, hl: str | None = None, gl: str | None = None) -> Fetched:
        """Open the results page for `query`. `hl` and `gl` override the
        session's for this query."""
        return self.open_results(query, hl=hl, gl=gl)

    def open_results(
        self, query: str, start: int = 0, hl: str | None = None, gl: str | None = None
    ) -> Fetched:
        """Open the results page for `query` from result `start` on."""
        url = results_url(query, hl or self._hl, gl or self._gl, start, self._params)
        self._more_start = 0
        mark = time.monotonic()
        response = self._goto_results(url)
        # A fresh exit can be shown the consent wall instead of results; clear
        # it and open the results again.
        dismissed = self._dismiss_consent()
        if dismissed:
            response = self._goto_results(url)
        load = round(time.monotonic() - mark, 2)
        fetched = self._snapshot(response, dismissed)
        return replace(fetched, timings={"load": load, **fetched.timings})

    def google_cookies(self) -> str:
        """The cookies the browser would send to Google search, as one header."""
        cookies = self._context.cookies(search_page())
        return "; ".join(f"{c['name']}={c['value']}" for c in cookies)

    def google_cookie_records(self) -> tuple[dict, ...]:
        """The browser's Google cookies as records `load_cookies` and the
        `cookies` argument take, for starting other browsers from."""
        now = time.time()
        return tuple(
            {k: c[k] for k in COOKIE_KEYS if k in c}
            for c in self._context.cookies()
            if google_cookie(c) and not 0 < c.get("expires", -1) < now
        )

    def set_google_cookies(self, header: str, deleted: tuple[str, ...] = ()) -> None:
        """Take the values in a cookie header, keeping each cookie's attributes,
        and drop the cookies named in `deleted` that the header does not set."""
        known = {c["name"]: c for c in self._context.cookies(search_page())}
        pairs = [p.strip().split("=", 1) for p in header.split(";") if "=" in p]
        for name in set(deleted) - {name for name, _ in pairs}:
            # Domain cookies and host-only ones set by www.google.com alike.
            for domain in (".google.com", "www.google.com"):
                self._context.clear_cookies(name=name, domain=domain)
        update = []
        for name, value in pairs:
            base = known.get(name)
            if base is not None and base["value"] == value:
                continue
            cookie = dict(base) if base else {"domain": ".google.com", "path": "/", "secure": True}
            cookie.update(name=name, value=value)
            cookie.pop("partitionKey", None)
            update.append(cookie)
        if update:
            self._context.add_cookies(update)

    def _goto_results(self, url: str):
        """Open a results page. Google sometimes answers first with a check page
        whose own script loads the results URL again before the first load is
        over; the browser then reports the first navigation as interrupted.
        That is the results arriving, not a failure: wait for them instead."""
        try:
            return self.page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        except Exception as exc:
            _, _, target = str(exc).partition(INTERRUPTED_BY)
            if "/search?" not in target:
                raise
            self.page.wait_for_load_state("domcontentloaded", timeout=NAV_TIMEOUT_MS)
            return None

    def blank(self) -> None:
        """Leave the current page, stopping whatever it is still loading."""
        self.page.goto("about:blank")

    def next_page(self) -> Fetched | None:
        """Click "Next" on the current results page, if there is one. Where
        Google would ask to sign in, load the results into the page instead."""
        if self._more_start:
            return self.more_results(self._more_start + 10)
        link = self.page.query_selector("a#pnnext")
        if link is None or not link.is_visible():
            return None
        start = _link_params(link.get_attribute("href") or "").get("start", "0")
        if self.signed_out and start.isdigit() and int(start) >= SIGN_IN_FROM:
            return self.more_results(int(start))
        mark = time.monotonic()
        with self.page.expect_navigation(
            wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS
        ) as nav:
            link.click()
        load = round(time.monotonic() - mark, 2)
        fetched = self._snapshot(nav.value, False)
        return replace(fetched, timings={"load": load, **fetched.timings})

    def more_results(self, start: int) -> Fetched | None:
        """The results from `start` on, asked for by the open results page."""
        link = self.page.query_selector("a#pnnext")
        if link is None:
            return None
        next_link = link.get_attribute("href") or ""
        mark = time.monotonic()
        status, url, body = self.page.evaluate(
            "([url, ms]) => fetch(url, {signal: AbortSignal.timeout(ms)})"
            ".then(async r => [r.status, r.url, await r.text()])",
            [more_results_url(next_link, start), NAV_TIMEOUT_MS],
        )
        self._more_start = start
        html = more_results_page(body, status, next_link, start)
        if html is None:
            return None
        if html != body:  # results: the record names their page, not the loader's request
            url = results_from(next_link, start)
        return Fetched(url, status, html, timings={"load": round(time.monotonic() - mark, 2)})

    def _snapshot(self, response, dismissed: bool) -> Fetched:
        # Google builds results in the browser; reading at domcontentloaded
        # catches the "enable JavaScript" scaffold. A refusal never grows the
        # container, so the short timeout is expected to expire on those.
        mark = time.monotonic()
        try:
            self.page.wait_for_selector(READY, state="attached", timeout=8_000)
        except Exception:
            pass
        ready = round(time.monotonic() - mark, 2)
        mark = time.monotonic()
        html = self.page.content()
        return Fetched(
            url=self.page.url,
            status=response.status if response is not None else None,
            html=html,
            consent_dismissed=dismissed,
            timings={"ready": ready, "read": round(time.monotonic() - mark, 2)},
        )

    def _dismiss_consent(self) -> bool:
        """Clear the consent overlay if one is up. It is intermittent, so
        finding none is normal and not an error."""
        for selector in CONSENT_BUTTONS:
            for handle in self.page.query_selector_all(selector):
                if handle.is_visible():
                    handle.click(timeout=10_000)
                    try:
                        self.page.wait_for_load_state("domcontentloaded", timeout=10_000)
                    except Exception:
                        pass
                    self.page.wait_for_timeout(500)
                    return True
        return False
