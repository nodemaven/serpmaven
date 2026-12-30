"""The /goto resolver against a local server that answers like Google."""

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from serpmaven import links
from serpmaven.links import (
    PING_BUDGET_S,
    LinkResolver,
    held_refresh,
    ping_destination,
    ping_paths,
)
from serpmaven.scraper import _fill_links


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - the stdlib's name
        if "sorry" in self.path:
            target = "https://www.google.com/sorry/index?continue=x"
        elif "none" in self.path:
            target = None
        elif "loop" in self.path:
            target = "https://www.google.com/url?q=x"
        else:
            target = "https://www.runnersworld.com/gear/a25750345/running-shoes-flat-feet/"
        self.send_response(302 if target else 200)
        if target:
            self.send_header("Location", target)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def goto_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_a_302_location_is_the_destination_and_is_counted(goto_server):
    resolver = LinkResolver(None)  # direct, through the counting relay
    try:
        link = resolver.resolve(f"{goto_server}/goto?url=CAESabc")
    finally:
        resolver.close()
    assert link == "https://www.runnersworld.com/gear/a25750345/running-shoes-flat-feet/"
    assert resolver.resolved == 1 and resolver.bytes > 0


def test_a_sorry_redirect_disables_the_resolver(goto_server):
    resolver = LinkResolver(None)
    try:
        assert resolver.resolve(f"{goto_server}/goto?url=sorry") is None
        assert not resolver.enabled
        assert resolver.resolve(f"{goto_server}/goto?url=CAESabc") is None  # not even asked
    finally:
        resolver.close()
    assert resolver.failed == 1 and resolver.resolved == 0


def test_no_location_is_a_failure(goto_server):
    resolver = LinkResolver(None)
    try:
        assert resolver.resolve(f"{goto_server}/goto?url=none") is None
    finally:
        resolver.close()


def test_a_redirect_to_googles_own_page_is_a_miss_not_a_refusal(goto_server):
    resolver = LinkResolver(None)
    try:
        assert resolver.resolve(f"{goto_server}/goto?url=loop") is None
        assert resolver.enabled
        assert resolver.resolve(f"{goto_server}/goto?url=CAESabc") is not None
    finally:
        resolver.close()
    assert resolver.failed == 1 and resolver.resolved == 1


def test_fill_only_touches_unresolved_goto_results(goto_server):
    resolver = LinkResolver(None)
    results = [
        {"link": "https://kept.example/", "redirect_link": f"{goto_server}/goto?url=a"},
        {"link": None, "redirect_link": f"{goto_server}/goto?url=b"},
        {"link": None},
    ]
    try:
        resolver.fill(results)
    finally:
        resolver.close()
    assert [r["link"] for r in results] == [
        "https://kept.example/",
        "https://www.runnersworld.com/gear/a25750345/running-shoes-flat-feet/",
        None,
    ]


def test_an_upstream_the_relay_cannot_speak_disables_resolving():
    resolver = LinkResolver({"server": "socks5://127.0.0.1:1080"})
    assert not resolver.enabled
    assert resolver.resolve("https://www.google.com/goto?url=x") is None
    resolver.close()


def test_fill_resolves_several_links_at_once_and_keeps_their_order():
    resolver = LinkResolver(None, relay_factory=None)
    running, peak = [0], [0]
    lock = threading.Lock()

    def slow(url):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.05)
        with lock:
            running[0] -= 1
        return url.replace("https://www.google.com/goto?url=", "")

    resolver.resolve = slow
    results = [
        {"redirect_link": f"https://www.google.com/goto?url=https://e{i}.com/"} for i in range(8)
    ]
    resolver.fill(results)
    assert [r["link"] for r in results] == [f"https://e{i}.com/" for i in range(8)]
    assert peak[0] > 1


def ping_answer(url):
    # Google's answer to a ping URL, as served: a script and a refresh tag.
    script_url = url.replace("&", "\x26")
    return (
        '<html lang="en"><head><meta content="origin" name="referrer"><script nonce="n">'
        f"(function(){{var redirectUrl='{script_url}';"
        "google.navigateTo(parent,window,redirectUrl);})();"
        f'</script><noscript><meta content="0;url={url.replace("&", "&amp;")}" '
        'http-equiv="refresh"></noscript></head></html>'
    )


PAGE = (
    "<html><body>"
    '<a href="/goto?url=AAA" ping="/url?sa=t&amp;source=web&amp;url=AAA&amp;ved=1">one</a>'
    '<a href="/goto?url=BBB" ping="/url?sa=t&amp;source=web&amp;url=BBB&amp;ved=2">two</a>'
    '<a href="/goto?url=CCC">no ping</a>'
    "</body></html>"
)


def test_a_ping_answer_names_the_destination():
    assert ping_destination(ping_answer("https://e.com/a?b=1&c=2")) == "https://e.com/a?b=1&c=2"
    script_only = r"<script>var redirectUrl='https://e.com/x\x3dy';</script>"
    assert ping_destination(script_only) == "https://e.com/x=y"
    assert ping_destination("<html>Loading...</html>") is None


def interstitial(token: str, delay: int = 3) -> str:
    """Google's "Verifying your request" page, which names the same /goto again."""
    return (
        f'<html><head><meta content="{delay};url=/goto?url={token}" http-equiv="refresh"></head>'
        "<body><div>Verifying your request</div>"
        '<div disabled="" role="button">Continue</div>'
        f"<script>(function(){{var delayMillis=926;var redirectUrl='/goto?url\\x3d{token}';"
        "})();</script></body></html>"
    )


def script_interstitial(token: str, delay_ms: int = 534, challenge: str = "") -> str:
    """The same page as Google serves it without a refresh tag: the delay, the
    /goto and the challenge are only in its script."""
    return (
        "<html><head><title>Google</title></head>"
        "<body><div>Verifying your request</div>"
        '<div disabled="" id="GfYR0" role="button" tabindex="0"><div>Continue</div></div>'
        "<script>(function(){var eid='';var button_id='GfYR0';var spinner_id='RXmIJc';"
        f"var delayMillis={delay_ms};var redirectUrl='/goto?url\\x3d{token}';"
        f"var autoContinueMillis=3000;var challengeString='{challenge}';var fallbackUrl='';"
        "})();</script></body></html>"
    )


def test_googles_own_redirects_are_not_destinations():
    assert ping_destination(interstitial("AAA")) is None
    assert ping_destination(ping_answer("https://www.google.com/goto?url=AAA")) is None
    assert ping_destination(ping_answer("https://www.google.com/url?q=x")) is None
    assert ping_destination(ping_answer("https://google.co.uk/url?q=x")) is None
    assert ping_destination(ping_answer("javascript:void(0)")) is None
    assert ping_destination(ping_answer("http://[::1/x")) is None  # malformed, not raised
    assert ping_destination(ping_answer("https://user@/path")) is None  # no host
    assert ping_destination(ping_answer("http://example.com:bad/path")) is None
    assert ping_destination(ping_answer("https://example.com:70000/path")) is None
    assert ping_destination(ping_answer("https://www.google.cat/url?q=x")) is None
    assert ping_destination(ping_answer("https://www.google.com./goto?url=A")) is None
    for kept in (
        "https://www.google.com/travel/flights/flights-to-lisbon.html",
        "https://notgoogle.com/url",
        "https://google.example.com/goto",
    ):
        assert ping_destination(ping_answer(kept)) == kept


def test_an_interstitial_or_a_redirect_back_to_google_leaves_the_link_empty(monkeypatch):
    monkeypatch.setattr(links, "_sleep", lambda seconds: None)
    answers = {
        "/url?sa=t&source=web&url=AAA&ved=1": (200, "", interstitial("AAA")),
        "/url?sa=t&source=web&url=BBB&ved=2": (302, "https://www.google.com/goto?url=BBB", ""),
        # The held link asked again only names Google's own redirect once more,
        # and so does the /goto asked after the ping that named no destination.
        "/goto?url=AAA": (302, "https://www.google.com/goto?url=AAA", ""),
        "/goto?url=BBB": (302, "https://www.google.com/goto?url=BBB", ""),
    }
    resolver = LinkResolver(None, relay_factory=None)
    results = [
        {"link": None, "redirect_link": f"https://www.google.com/goto?url={t}"}
        for t in ("AAA", "BBB")
    ]
    resolver.fill_from_pings(results, PAGE, lambda path, timeout: answers[path])
    # Left for the /goto resolver rather than counted as resolved.
    assert [r["link"] for r in results] == [None, None]
    assert resolver.resolved == 0 and resolver.enabled


def test_ping_paths_map_each_goto_href_to_its_anchors_ping():
    assert ping_paths(PAGE) == {
        "/goto?url=AAA": "/url?sa=t&source=web&url=AAA&ved=1",
        "/goto?url=BBB": "/url?sa=t&source=web&url=BBB&ved=2",
    }


def test_pings_resolve_every_result_of_a_page_on_its_exit():
    asked = []

    def get(path, timeout):
        asked.append(path)
        token = path.split("url=")[1].split("&")[0]
        return 200, "", ping_answer(f"https://{token.lower()}.example/page")

    resolver = LinkResolver(None, relay_factory=None)
    results = [
        {"link": None, "redirect_link": "https://www.google.com/goto?url=AAA"},
        {"link": "https://kept.example/", "redirect_link": "https://www.google.com/goto?url=BBB"},
        {"link": None, "redirect_link": "https://www.google.com/goto?url=BBB"},
        {"link": None, "redirect_link": "https://www.google.com/goto?url=CCC"},
    ]
    resolver.fill_from_pings(results, PAGE, get)
    assert [r["link"] for r in results] == [
        "https://aaa.example/page",
        "https://kept.example/",
        "https://bbb.example/page",
        None,  # no ping on its anchor: left for the /goto resolver
    ]
    assert len(asked) == 2 and resolver.resolved == 2 and resolver.enabled


def test_a_refused_ping_ends_asking_for_that_page_only():
    asked = []

    def get(path, timeout):
        asked.append(path)
        return 302, "https://www.google.com/sorry/index?continue=x", ""

    resolver = LinkResolver(None, relay_factory=None)
    results = [
        {"link": None, "redirect_link": f"https://www.google.com/goto?url={t}"}
        for t in ("AAA", "BBB")
    ]
    resolver.fill_from_pings(results, PAGE, get)
    # Left for the /goto resolver, which tries them next and counts them.
    assert len(asked) == 1 and resolver.failed == 0 and resolver.enabled
    assert [r["link"] for r in results] == [None, None]


def test_a_second_error_on_a_ping_stops_asking_for_that_page():
    asked = []

    def get(path, timeout):
        asked.append(path)
        return None

    resolver = LinkResolver(None, relay_factory=None)
    results = [
        {"link": None, "redirect_link": f"https://www.google.com/goto?url={t}"}
        for t in ("AAA", "BBB")
    ]
    assert resolver.fill_from_pings(results, PAGE, get) is False
    assert asked == [PING_A, PING_A]


@pytest.mark.parametrize("failing", ["PING_A", "PING_B", "/goto?url=BBB"])
def test_one_failed_request_does_not_cost_the_page_its_links(monkeypatch, failing):
    failing = globals().get(failing, failing)
    answers = {
        PING_A: [(200, "", ping_answer("https://aaa.example/"))],
        PING_B: [(200, "", interstitial("BBB", 3))],
        "/goto?url=BBB": [(302, "https://bbb.example/", "")],
    }
    answers[failing].insert(0, None)
    results, asked, _, resolver = held_page_resolver(monkeypatch, answers)
    assert [r["link"] for r in results] == ["https://aaa.example/", "https://bbb.example/"]
    assert asked.count(failing) == 2 and resolver.outcomes["error"] == 1


def test_a_miss_is_counted_once_when_no_goto_resolver_follows():
    resolver = LinkResolver(None, relay_factory=None)
    resolver.enabled = False
    results = [{"link": None, "redirect_link": "https://www.google.com/goto?url=AAA"}]
    resolver.fill_from_pings(
        results, PAGE, lambda path, timeout: (200, "", "<html>Loading...</html>")
    )
    resolver.fill(results)
    assert resolver.failed == 1 and resolver.resolved == 0


def test_a_ping_lookup_that_raises_still_leaves_the_rest_to_goto():
    class Client:
        def get(self, path, timeout):
            raise RuntimeError("broken")

        def close(self):
            pass

    resolver = LinkResolver(None, relay_factory=None)
    filled = []
    resolver.fill = lambda results: filled.append(len(results))
    record = {
        "organic_results": [{"link": None, "redirect_link": "https://www.google.com/goto?url=AAA"}],
        "search_metadata": {},
    }
    _fill_links(resolver, record, PAGE, Client())
    assert filled == [1]


def test_a_record_from_http_is_resolved_on_its_exit_and_the_client_closed():
    class Client:
        closed = False

        def get(self, path, timeout):
            return 200, "", ping_answer("https://aaa.example/")

        def close(self):
            Client.closed = True

    resolver = LinkResolver(None, relay_factory=None)
    resolver.enabled = False  # the /goto resolver has nothing to add here
    record = {
        "organic_results": [{"link": None, "redirect_link": "https://www.google.com/goto?url=AAA"}],
        "search_metadata": {},
    }
    _fill_links(resolver, record, PAGE, Client())
    assert record["organic_results"][0]["link"] == "https://aaa.example/" and Client.closed


def test_a_step_that_raises_is_reported_and_the_next_one_still_runs():
    class Client:
        closed = False
        get = None

        def close(self):
            Client.closed = True

    def broken(results, page, get, state=None):
        raise RuntimeError("no route through http://user:secret@gate.example.com:7000")

    resolver = LinkResolver(None, relay_factory=None)
    resolver.fill_from_pings = broken
    filled = []
    resolver.fill = lambda results: filled.append(len(results))
    record = {
        "organic_results": [{"link": None, "redirect_link": "https://www.google.com/goto?url=AAA"}],
        "search_metadata": {},
    }
    reports = []
    _fill_links(resolver, record, PAGE, Client(), failed=lambda **f: reports.append(f))
    assert reports == [
        {
            "step": "pings",
            "error": "RuntimeError: no route through http://***@gate.example.com:7000",
        }
    ]
    assert filled == [1] and Client.closed


def test_a_resolver_that_raises_is_reported_and_the_record_keeps_its_timing():
    def broken(results):
        raise ValueError("bad redirect")

    resolver = LinkResolver(None, relay_factory=None)
    resolver.fill = broken
    record = {
        "organic_results": [{"link": None, "redirect_link": "https://www.google.com/goto?url=AAA"}],
        "search_metadata": {},
    }
    reports = []
    _fill_links(resolver, record, failed=lambda **f: reports.append(f))
    assert reports == [{"step": "goto", "error": "ValueError: bad redirect"}]
    assert "links" in record["search_metadata"]["timings"]
    _fill_links(resolver, record)  # nobody listening: still no exception


def test_each_ping_gets_what_is_left_of_the_page_budget():
    timeouts = []

    def get(path, timeout):
        timeouts.append(timeout)
        return 200, "", ping_answer("https://aaa.example/")

    resolver = LinkResolver(None, relay_factory=None)
    results = [
        {"link": None, "redirect_link": f"https://www.google.com/goto?url={t}"}
        for t in ("AAA", "BBB")
    ]
    resolver.fill_from_pings(results, PAGE, get)
    assert len(timeouts) == 2 and 0 < timeouts[1] <= timeouts[0] <= PING_BUDGET_S


def test_a_request_for_a_link_waits_no_longer_than_its_own_limit(monkeypatch):
    timeouts = []

    def get(path, timeout):
        timeouts.append(timeout)
        return 200, "", ping_answer("https://aaa.example/")

    results = [{"link": None, "redirect_link": "https://www.google.com/goto?url=AAA"}]
    LinkResolver(None, relay_factory=None).fill_from_pings(results, PAGE, get)
    monkeypatch.setattr(links, "PING_BUDGET_S", 4.0)
    results[0]["link"] = None
    LinkResolver(None, relay_factory=None).fill_from_pings(results, PAGE, get)
    assert timeouts[0] == links.ASK_TIMEOUT_S and 0 < timeouts[1] <= 4.0


PING_A, PING_B = "/url?sa=t&source=web&url=AAA&ved=1", "/url?sa=t&source=web&url=BBB&ved=2"


def held_page_resolver(monkeypatch, answers, tokens=("AAA", "BBB")):
    """A resolver over PAGE whose requests are answered from `answers` (a path to
    a list of answers, taken in turn); the waits are recorded, not slept."""
    asked, slept = [], []
    monkeypatch.setattr(links, "_sleep", slept.append)

    def get(path, timeout):
        asked.append(path)
        return answers[path].pop(0)

    results = [
        {"link": None, "redirect_link": f"https://www.google.com/goto?url={t}"} for t in tokens
    ]
    resolver = LinkResolver(None, relay_factory=None)
    resolver.fill_from_pings(results, PAGE, get)
    return results, asked, slept, resolver


def test_the_held_page_names_its_delay_and_the_goto_it_reloads():
    assert held_refresh(interstitial("AAA", 7)) == (7, "/goto?url=AAA")
    assert held_refresh(ping_answer("https://e.com/")) is None
    assert held_refresh("<html>Loading...</html>") is None


def test_the_held_page_without_a_refresh_tag_is_read_from_its_script():
    # The wait is the script's delay plus its auto-continue, rounded up.
    assert held_refresh(script_interstitial("AAA", 534)) == (4, "/goto?url=AAA")
    assert held_refresh(script_interstitial("BBB", 4164)) == (8, "/goto?url=BBB")
    assert ping_destination(script_interstitial("AAA")) is None
    no_continue = script_interstitial("AAA", 1200).replace("var autoContinueMillis=3000;", "")
    assert held_refresh(no_continue) == (2, "/goto?url=AAA")


def test_a_hold_with_a_challenge_is_read_like_any_hold():
    # Asking the /goto again after the page's delay has been answered with the
    # destination, challenge or not.
    assert held_refresh(script_interstitial("AAA", 534, challenge="q1w2e3")) == (4, "/goto?url=AAA")


def test_a_script_held_link_is_asked_again_after_an_empty_ping(monkeypatch):
    results, asked, slept, resolver = held_page_resolver(
        monkeypatch,
        {
            PING_A: [(204, "", "")],
            "/goto?url=AAA": [
                (200, "", script_interstitial("AAA", 534)),
                (302, "https://aaa.example/", ""),
            ],
            "/goto?url=BBB": [
                (200, "", script_interstitial("BBB", 4164)),
                (302, "https://bbb.example/", ""),
            ],
        },
    )
    assert [r["link"] for r in results] == ["https://aaa.example/", "https://bbb.example/"]
    assert asked == [PING_A, "/goto?url=AAA", "/goto?url=BBB", "/goto?url=AAA", "/goto?url=BBB"]
    assert resolver.resolved == 2


def test_a_held_link_is_asked_again_once_its_delay_has_passed(monkeypatch):
    results, asked, slept, resolver = held_page_resolver(
        monkeypatch,
        {
            PING_A: [(200, "", ping_answer("https://aaa.example/"))],
            PING_B: [(200, "", interstitial("BBB", 3))],
            "/goto?url=BBB": [(302, "https://bbb.example/page", "")],
        },
    )
    assert [r["link"] for r in results] == ["https://aaa.example/", "https://bbb.example/page"]
    assert asked == [PING_A, PING_B, "/goto?url=BBB"]
    assert len(slept) == 1 and 3.0 < slept[0] <= 3.5
    assert resolver.resolved == 2


def test_a_link_held_again_gets_one_more_round_and_then_is_left(monkeypatch):
    results, asked, _, _ = held_page_resolver(
        monkeypatch,
        {
            PING_A: [(200, "", interstitial("AAA", 3))],
            PING_B: [(200, "", interstitial("BBB", 3))],
            "/goto?url=AAA": [(200, "", interstitial("AAA", 5)), (302, "https://aaa.example/", "")],
            "/goto?url=BBB": [(200, "", interstitial("BBB", 5)), (200, "", interstitial("BBB", 8))],
        },
    )
    assert [r["link"] for r in results] == ["https://aaa.example/", None]
    assert asked.count("/goto?url=BBB") == 2


def test_a_hold_longer_than_worth_waiting_is_not_waited(monkeypatch):
    results, asked, slept, resolver = held_page_resolver(
        monkeypatch,
        {
            PING_A: [(200, "", interstitial("AAA", links.HELD_WAIT_MAX_S + 1))],
            PING_B: [(200, "", ping_answer("https://bbb.example/"))],
        },
    )
    assert [r["link"] for r in results] == [None, "https://bbb.example/"]
    assert asked == [PING_A, PING_B] and slept == []
    assert resolver.outcomes == {"held": 1, "held_unresolved": 1}


def test_the_delays_of_a_page_with_ten_links_are_waited_out(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(links, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(links, "_sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    delays = {f"T{n}": d for n, d in enumerate([4, 8, 18, 26, 34, 41, 49, 56, 62, 72])}
    due = {}

    def get(path, timeout):
        clock[0] += 0.7  # what one request takes
        token = path.split("url=")[1]
        if token not in due:
            due[token] = clock[0] + delays[token]
            return 200, "", interstitial(token, delays[token])
        assert clock[0] >= due[token]
        return 302, f"https://{token.lower()}.example/", ""

    results = [
        {"link": None, "redirect_link": f"https://www.google.com/goto?url={t}"} for t in delays
    ]
    resolver = LinkResolver(None, relay_factory=None)
    resolver.fill_from_pings(results, "<html></html>", get, {"pings_empty": True})
    assert [r["link"] for r in results] == [f"https://t{n}.example/" for n in range(10)]
    assert resolver.outcomes == {"held": 10, "held_resolved": 10}


def test_a_refusal_while_following_held_links_ends_it_for_the_page(monkeypatch):
    results, asked, _, resolver = held_page_resolver(
        monkeypatch,
        {
            PING_A: [(200, "", interstitial("AAA", 3))],
            PING_B: [(200, "", interstitial("BBB", 4))],
            "/goto?url=AAA": [(302, "https://www.google.com/sorry/index?continue=x", "")],
        },
    )
    assert [r["link"] for r in results] == [None, None]
    assert "/goto?url=BBB" not in asked and resolver.enabled


def test_held_links_past_the_budget_are_left(monkeypatch):
    monkeypatch.setattr(links, "HELD_BUDGET_S", 2.0)
    results, asked, slept, _ = held_page_resolver(
        monkeypatch,
        {
            PING_A: [(200, "", interstitial("AAA", 3))],
            PING_B: [(200, "", interstitial("BBB", 3))],
        },
    )
    assert [r["link"] for r in results] == [None, None]
    assert asked == [PING_A, PING_B] and slept == []


def test_links_held_before_the_ping_budget_ran_out_are_still_followed(monkeypatch):
    clock = iter([0.0, 0.0, 10.0, 31.0] + [31.0] * 20)
    monkeypatch.setattr(links.time, "monotonic", lambda: next(clock))
    results, asked, _, _ = held_page_resolver(
        monkeypatch,
        {
            PING_A: [(200, "", interstitial("AAA", 3))],
            "/goto?url=AAA": [(302, "https://aaa.example/", "")],
        },
    )
    # BBB's ping is past the page's ping budget; AAA, held before it, is still asked again.
    assert [r["link"] for r in results] == ["https://aaa.example/", None]
    assert asked == [PING_A, "/goto?url=AAA"]


@pytest.mark.parametrize("cut", ["before the ask", "during the ask"])
def test_time_running_out_on_an_ask_leaves_the_held_links_their_turn(monkeypatch, cut):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(links.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(links, "_sleep", lambda s: setattr(clock, "now", clock.now + s))
    results = [
        {"link": None, "redirect_link": f"https://www.google.com/goto?url={t}"}
        for t in ("AAA", "BBB")
    ]

    def get(path, timeout):
        if path == PING_A:
            return 200, "", interstitial("AAA")
        if path == "/goto?url=AAA":
            return 302, "https://aaa.example/", ""
        clock.now = links.PING_BUDGET_S + 0.1  # cut off by the page's budget
        return None

    resolver = LinkResolver(None, relay_factory=None)
    if cut == "before the ask":
        real = resolver._get

        def late(get, path, deadline):
            if path == PING_B:
                clock.now = deadline + 0.1
            return real(get, path, deadline)

        monkeypatch.setattr(resolver, "_get", late)
    assert resolver.fill_from_pings(results, PAGE, get) is True
    assert [r["link"] for r in results] == ["https://aaa.example/", None]
    assert resolver.outcomes["held_resolved"] == 1


def test_the_resolvers_own_requests_stay_within_parallel_across_pages(monkeypatch):
    import threading as _threading

    in_flight, peak, lock = [0], [0], _threading.Lock()
    release = _threading.Event()

    class Opener:
        def open(self, request, timeout):
            with lock:
                in_flight[0] += 1
                peak[0] = max(peak[0], in_flight[0])
            release.wait(2)
            with lock:
                in_flight[0] -= 1

            class Response:
                headers = {"Location": "https://dest.example/"}

                def read(self):
                    return b""

            return Response()

    resolver = LinkResolver(None, relay_factory=None)
    resolver._opener = Opener()
    pages = [
        [
            {"link": None, "redirect_link": f"https://www.google.com/goto?url=P{p}R{r}"}
            for r in range(4)
        ]
        for p in range(3)
    ]
    threads = [_threading.Thread(target=resolver.fill, args=(page,)) for page in pages]
    for t in threads:
        t.start()
    _threading.Timer(0.5, release.set).start()
    for t in threads:
        t.join(5)
    assert peak[0] <= links.PARALLEL
    assert all(r["link"] == "https://dest.example/" for page in pages for r in page)


def test_fill_writes_each_link_as_soon_as_its_request_is_answered():
    slow = threading.Event()
    resolver = LinkResolver(None, relay_factory=None)

    def resolve(url):
        if "BBB" in url:
            assert slow.wait(5)
        return "https://" + url.rsplit("=", 1)[1].lower() + ".example/"

    resolver.resolve = resolve
    results = [
        {"link": None, "redirect_link": f"https://www.google.com/goto?url={t}"}
        for t in ("AAA", "BBB")
    ]
    filling = threading.Thread(target=resolver.fill, args=(results,))
    filling.start()
    try:
        for _ in range(500):
            with resolver.lock:
                if results[0]["link"]:
                    break
            time.sleep(0.01)
        # AAA is in while BBB's request is still out.
        assert results[0]["link"] == "https://aaa.example/" and results[1]["link"] is None
    finally:
        slow.set()
        filling.join(5)
    assert results[1]["link"] == "https://bbb.example/"


def test_an_empty_ping_is_followed_by_the_goto_on_the_same_exit(monkeypatch):
    results, asked, slept, resolver = held_page_resolver(
        monkeypatch,
        {
            PING_A: [(204, "", "")],
            "/goto?url=AAA": [(302, "https://aaa.example/page", "")],
            "/goto?url=BBB": [(200, "", interstitial("BBB", 3)), (302, "https://bbb.example/", "")],
            "/goto?url=CCC": [(302, "https://ccc.example/", "")],
        },
        tokens=("AAA", "BBB", "CCC"),
    )
    links_ = [r["link"] for r in results]
    assert links_ == ["https://aaa.example/page", "https://bbb.example/", "https://ccc.example/"]
    # After one empty ping the page's other links skip the ping and ask /goto,
    # including CCC, whose anchor carries no ping at all.
    assert asked == [PING_A, "/goto?url=AAA", "/goto?url=BBB", "/goto?url=CCC", "/goto?url=BBB"]
    assert len(slept) == 1 and resolver.resolved == 3 and resolver.enabled


def test_a_ping_naming_no_destination_still_asks_the_goto_but_keeps_pinging(monkeypatch):
    results, asked, _, _ = held_page_resolver(
        monkeypatch,
        {
            PING_A: [(200, "", "<html>Loading...</html>")],
            "/goto?url=AAA": [(302, "https://aaa.example/", "")],
            PING_B: [(200, "", ping_answer("https://bbb.example/"))],
        },
    )
    assert [r["link"] for r in results] == ["https://aaa.example/", "https://bbb.example/"]
    assert asked == [PING_A, "/goto?url=AAA", PING_B]


def test_a_refused_goto_after_an_empty_ping_ends_the_page(monkeypatch):
    results, asked, _, resolver = held_page_resolver(
        monkeypatch,
        {
            PING_A: [(204, "", "")],
            "/goto?url=AAA": [(302, "https://www.google.com/sorry/index?continue=x", "")],
        },
    )
    assert [r["link"] for r in results] == [None, None]
    assert asked == [PING_A, "/goto?url=AAA"] and resolver.enabled


def _topup_record(n):
    return {
        "organic_results": [
            {"link": None, "redirect_link": f"https://www.google.com/goto?url=R{i}"}
            for i in range(n)
        ],
        "search_metadata": {},
    }


def _resolver_failing(bad):
    """A resolver whose /goto answers every result but those in `bad`; records its batches."""
    resolver = LinkResolver(None, relay_factory=None)
    batches = []

    def fill(results):
        batches.append([r["redirect_link"][-2:] for r in results])
        for r in results:
            if r["redirect_link"][-2:] not in bad:
                r["link"] = "https://" + r["redirect_link"][-2:] + ".example"

    resolver.fill = fill
    return resolver, batches


def test_top_up_asks_the_next_results_until_the_limit_is_reached():
    resolver, batches = _resolver_failing({"R0", "R2", "R4"})
    record = _topup_record(10)
    _fill_links(resolver, record, limit=5, top_up=True)
    assert batches == [["R0", "R1", "R2", "R3", "R4"], ["R5", "R6", "R7"]]
    assert sum(1 for r in record["organic_results"] if r["link"]) == 5


def test_top_up_stops_when_the_page_has_no_results_left():
    resolver, batches = _resolver_failing({"R0", "R1", "R2", "R3", "R4", "R5"})
    record = _topup_record(7)
    _fill_links(resolver, record, limit=3, top_up=True)
    assert batches == [["R0", "R1", "R2"], ["R3", "R4", "R5"], ["R6"]]
    assert [r["link"] for r in record["organic_results"]][-1] == "https://R6.example"


def test_top_up_does_not_ask_the_exit_again_after_it_refused():
    class Client:
        get = None

        def close(self):
            pass

    resolver, batches = _resolver_failing({"R0", "R1"})
    pinged = []

    def refusing(results, page, get, state=None):
        pinged.append(len(results))
        return False

    resolver.fill_from_pings = refusing
    _fill_links(resolver, _topup_record(6), PAGE, Client(), limit=2, top_up=True)
    assert batches == [["R0", "R1"], ["R2", "R3"]]
    assert pinged == [2]


def test_an_empty_ping_seen_in_one_call_holds_for_the_next_call_on_the_page():
    asked = []
    answers = {
        "/url?sa=t&source=web&url=AAA&ved=1": (204, "", ""),
        "/goto?url=AAA": (302, "https://aaa.example/", ""),
        "/goto?url=CCC": (302, "https://ccc.example/", ""),
    }

    def get(path, timeout):
        asked.append(path)
        return answers[path]

    resolver = LinkResolver(None, relay_factory=None)
    state = {}
    first = [{"link": None, "redirect_link": "https://www.google.com/goto?url=AAA"}]
    second = [{"link": None, "redirect_link": "https://www.google.com/goto?url=CCC"}]
    assert resolver.fill_from_pings(first, PAGE, get, state) is True
    # CCC has no ping on the page: asked by its /goto only because AAA's ping was empty.
    assert resolver.fill_from_pings(second, PAGE, get, state) is True
    assert asked[-1] == "/goto?url=CCC" and second[0]["link"] == "https://ccc.example/"


def test_a_refused_held_link_reports_the_exit_as_refused(monkeypatch):
    monkeypatch.setattr(links, "_sleep", lambda seconds: None)
    answers = {
        "/url?sa=t&source=web&url=AAA&ved=1": (200, "", interstitial("AAA")),
        "/goto?url=AAA": (302, "https://www.google.com/sorry/index?continue=x", ""),
    }
    results = [{"link": None, "redirect_link": "https://www.google.com/goto?url=AAA"}]
    resolver = LinkResolver(None, relay_factory=None)
    assert resolver.fill_from_pings(results, PAGE, lambda p, t: answers[p]) is False


def test_without_top_up_only_the_first_results_are_asked():
    resolver, batches = _resolver_failing({"R0"})
    _fill_links(resolver, _topup_record(10), limit=3)
    assert batches == [["R0", "R1", "R2"]]


def test_held_challenge_reports_only_the_length_of_a_filled_challenge():
    from serpmaven.links import held_challenge

    assert held_challenge(script_interstitial("AAA", challenge="abc123")) == 6
    assert held_challenge(script_interstitial("AAA")) is None
    assert held_challenge(interstitial("AAA")) is None
    assert held_challenge(ping_answer("https://aaa.example/")) is None


def test_outcomes_count_a_held_link_that_resolves_and_one_that_does_not(monkeypatch):
    results, asked, slept, resolver = held_page_resolver(
        monkeypatch,
        {
            PING_A: [(200, "", interstitial("AAA"))],
            "/goto?url=AAA": [(302, "https://aaa.example/", "")],
            PING_B: [(200, "", interstitial("BBB"))],
            "/goto?url=BBB": [(302, "https://www.google.com/goto?url=BBB", "")],
        },
    )
    assert [r["link"] for r in results] == ["https://aaa.example/", None]
    assert resolver.outcomes == {"held": 2, "held_resolved": 1, "held_unresolved": 1}


def test_outcomes_count_an_empty_ping_a_refusal_and_an_error():
    def page(results, answers):
        resolver = LinkResolver(None, relay_factory=None)
        resolver.fill_from_pings(results, PAGE, lambda path, timeout: answers.get(path))
        return resolver.outcomes

    two = lambda: [  # noqa: E731
        {"link": None, "redirect_link": f"https://www.google.com/goto?url={t}"}
        for t in ("AAA", "BBB")
    ]
    empty = page(two(), {PING_A: (204, "", ""), "/goto?url=AAA": (302, "https://a.example/", "")})
    assert empty["ping_empty"] == 1
    refused = page(two(), {PING_A: (302, "https://www.google.com/sorry/index?continue=x", "")})
    assert refused == {"refused": 1}
    assert page(two(), {}) == {"error": 2}


def test_a_held_page_with_a_challenge_is_counted_and_reported_by_length_only(monkeypatch):
    monkeypatch.setattr(links, "_sleep", lambda seconds: None)
    seen = []
    challenge = script_interstitial("AAA", challenge="secret-value")
    answers = {
        PING_A: [(200, "", interstitial("AAA"))],
        "/goto?url=AAA": [(200, "", challenge), (200, "", challenge), (200, "", challenge)],
    }
    results = [{"link": None, "redirect_link": "https://www.google.com/goto?url=AAA"}]
    resolver = LinkResolver(None, relay_factory=None)
    resolver.on_challenge = seen.append
    resolver.fill_from_pings(results, PAGE, lambda p, t: answers[p].pop(0))
    assert set(seen) == {len("secret-value")}
    assert resolver.outcomes["challenge"] == len(seen)
    assert resolver.outcomes["held_unresolved"] == 1
    assert "challenge_resolved" not in resolver.outcomes
    assert results[0]["link"] is None


def test_a_challenged_link_is_asked_again_after_the_delay_and_resolves(monkeypatch):
    challenge = script_interstitial("AAA", 4518, challenge="secret-value")
    results, asked, slept, resolver = held_page_resolver(
        monkeypatch,
        {
            PING_A: [(200, "", challenge)],
            "/goto?url=AAA": [(302, "https://aaa.example/", "")],
            PING_B: [(302, "https://bbb.example/", "")],
        },
    )
    assert [r["link"] for r in results] == ["https://aaa.example/", "https://bbb.example/"]
    assert asked == [PING_A, PING_B, "/goto?url=AAA"]
    # delayMillis 4518 + autoContinueMillis 3000, rounded up, plus the margin
    assert slept and 8 <= max(slept) <= 8 + links.HELD_MARGIN_S + 0.1
    assert resolver.outcomes == {
        "held": 1,
        "held_resolved": 1,
        "challenge": 1,
        "challenge_resolved": 1,
    }


def test_links_held_before_a_refusal_are_counted_as_unresolved():
    answers = {
        PING_A: (200, "", interstitial("AAA")),
        PING_B: (302, "https://www.google.com/sorry/index?continue=x", ""),
    }
    results = [
        {"link": None, "redirect_link": f"https://www.google.com/goto?url={t}"}
        for t in ("AAA", "BBB")
    ]
    resolver = LinkResolver(None, relay_factory=None)
    assert resolver.fill_from_pings(results, PAGE, lambda p, t: answers[p]) is False
    assert resolver.outcomes == {"held": 1, "refused": 1, "held_unresolved": 1}
