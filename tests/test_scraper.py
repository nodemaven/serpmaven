"""The identity lifecycle, with a fake browser and no clock."""

import json
import os
import tempfile

import pages
import pytest

from serpmaven.browser import Fetched, results_url, url_params, uule
from serpmaven.proxy import ProxyTemplate
from serpmaven.scraper import (
    PREWARM_QUERIES,
    ExitsRefused,
    Pinned,
    ProxyRefused,
    Scraper,
    Settings,
    filter_params,
)

SEARCH = "https://www.google.com/search?q=x"
SERVED = Fetched(SEARCH, 200, pages.results_page())
REFUSED = Fetched(pages.SORRY_URL, 429, pages.SORRY_PAGE)


class FakeRelay:
    """Stands in for the loopback relay: remembers the upstream it was given and
    counts whatever the fake browser says it sent."""

    by_address = {}

    #: What the next relay's upstream proxy answers to CONNECT when refusing.
    refusal = None

    def __init__(self, upstream):
        self.upstream, self.total, self.stopped = upstream, 0, False
        self.by_host = {}
        self.refusal = FakeRelay.refusal

    def hosts(self):
        return dict(self.by_host)

    def start(self):
        address = f"http://127.0.0.1:{len(FakeRelay.by_address) + 1}"
        FakeRelay.by_address[address] = self
        return address

    def stop(self):
        self.stopped = True


WARM_BYTES, PAGE_BYTES = 1_000, 500_000
WARM_HOST, GOOGLE_HOST = "warm.example", "www.google.com"


COOKIES = os.path.join("Default", "Network", "Cookies")
CACHE = os.path.join("Default", "Cache", "data_0")


class FakeSession:
    """Plays a scripted sequence of pages; records what it was asked."""

    opened = []

    def __init__(self, proxy, *, script, warm_ok=True, **options):
        self.proxy, self.options = proxy, options
        self.relay = FakeRelay.by_address.get((proxy or {}).get("server"))
        self.script, self.warm_ok = script, warm_ok
        self.visited, self.searched, self.closed = [], [], False
        self.suspended = 0
        self.blanks = 0
        self.pages_turned = 0
        self.restarts = []
        # A profile on disk, so copying it can be checked: the cookie database
        # names the session the profile was first made for, and a cache file
        # stands for everything a copy should leave behind.
        given = options.get("profile_dir")
        self.profile_dir = given or tempfile.mkdtemp(prefix="fake-profile-")
        if not given:
            for rel, text in (
                (COOKIES, str(id(self))),
                (COOKIES + "-journal", ""),
                ("Local State", "{}"),
                (CACHE, "x" * 1000),
            ):
                path = os.path.join(self.profile_dir, rel)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w") as fh:
                    fh.write(text)
        FakeSession.opened.append(self)

    def _spend(self, n, host):
        if self.relay is not None:
            self.relay.total += n
            self.relay.by_host[host] = self.relay.by_host.get(host, 0) + n

    def __enter__(self):
        return self

    def close(self):
        self.closed = True

    def suspend(self):
        self.suspended += 1
        return self.profile_dir

    def resume(self):
        self.restarts.append(len(self.searched))

    def marker(self):
        with open(os.path.join(self.profile_dir, COOKIES)) as fh:
            return fh.read()

    def has(self, rel):
        return os.path.exists(os.path.join(self.profile_dir, rel))

    def visit(self, url, dwell):
        self.visited.append(url)
        self._spend(WARM_BYTES, WARM_HOST)
        return self.warm_ok

    def search(self, query, **locale):
        self.searched.append(query)
        self._spend(PAGE_BYTES, GOOGLE_HOST)
        return self._next()

    def blank(self):
        self.blanks += 1

    def next_page(self):
        if not self.script:
            return None
        self.pages_turned += 1
        self._spend(PAGE_BYTES, GOOGLE_HOST)
        return self._next()

    def _next(self):
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def scraper(scripts, settings=None, warm_ok=True, events=None, relay=True, cls=None, sleep=None):
    """One script per identity, consumed in mint order."""
    FakeSession.opened = []
    FakeRelay.by_address = {}
    FakeRelay.refusal = None
    scripts = list(scripts)

    def factory(proxy, **options):
        return (cls or FakeSession)(proxy, script=scripts.pop(0), warm_ok=warm_ok, **options)

    return Scraper(
        ProxyTemplate("http://u-{session}:p@gate.example.com:7000"),
        settings or Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0)),
        session_factory=factory,
        relay_factory=FakeRelay if relay else None,
        resolver_factory=None,
        sleep=sleep or (lambda seconds: None),
        on_event=(events.append if events is not None else None),
    )


def test_served_exit_is_held_for_the_next_query():
    records = list(scraper([[SERVED, SERVED]]).run(["a", "b"]))
    assert [r["search_metadata"]["status"] for r in records] == ["Success", "Success"]
    assert len(FakeSession.opened) == 1
    session = FakeSession.opened[0]
    assert session.searched == ["a", "b"]
    assert records[1]["exit"]["queries_on_exit"] == 2
    assert records[0]["organic_results"][0]["position"] == 1


def test_refused_exit_is_dropped_and_the_query_asked_again_elsewhere():
    records = list(scraper([[REFUSED], [SERVED]]).run(["a"]))
    assert [r["search_metadata"]["status"] for r in records] == ["Success"]
    first, second = FakeSession.opened
    assert first.closed and first.searched == ["a"]
    assert second.searched == ["a"]
    # Each identity got its own sticky session upstream, behind its own relay.
    assert first.relay.upstream["username"] != second.relay.upstream["username"]
    assert first.relay.stopped and first.proxy == {"server": "http://127.0.0.1:1"}


def test_every_identity_is_warmed_with_the_ladder_before_its_first_query():
    scraper([[REFUSED], [SERVED]]).run(["a"]).__next__()
    for session in FakeSession.opened:
        assert len(session.visited) == 6
        assert session.visited[0] == "https://www.theverge.com/"


def test_query_cap_retires_a_served_exit():
    settings = Settings(max_queries_per_exit=2, gap_seconds=(0, 0), dwell_seconds=(0, 0))
    list(scraper([[SERVED, SERVED], [SERVED]], settings).run(["a", "b", "c"]))
    assert [s.searched for s in FakeSession.opened] == [["a", "b"], ["c"]]
    assert FakeSession.opened[0].closed


def test_a_query_refused_on_every_exit_is_reported_not_skipped():
    settings = Settings(max_exits_per_query=2, gap_seconds=(0, 0), dwell_seconds=(0, 0))
    records = list(scraper([[REFUSED], [REFUSED], [SERVED]], settings).run(["a", "b"]))
    assert records[0]["search_metadata"]["status"] == "Error"
    assert "refused on 2 exits" in records[0]["error"]
    assert records[0]["search_parameters"]["q"] == "a"
    assert records[1]["search_metadata"]["status"] == "Success"


def test_breaker_stops_the_run_after_consecutive_refusals():
    settings = Settings(breaker=3, gap_seconds=(0, 0), dwell_seconds=(0, 0))
    with pytest.raises(ExitsRefused):
        list(scraper([[REFUSED] for _ in range(5)], settings).run(["a", "b"]))
    assert len(FakeSession.opened) == 3
    assert all(s.closed for s in FakeSession.opened)


def test_a_served_page_resets_the_breaker():
    settings = Settings(breaker=2, gap_seconds=(0, 0), dwell_seconds=(0, 0))
    # refused, served (held), the held exit is refused on "b", a fresh one serves it.
    # Without the reset the second refusal would be the second in a row and trip.
    scripts = [[REFUSED], [SERVED, REFUSED], [SERVED]]
    records = list(scraper(scripts, settings).run(["a", "b"]))
    assert [r["search_metadata"]["status"] for r in records] == ["Success", "Success"]


def test_unreachable_exit_counts_toward_the_breaker():
    settings = Settings(breaker=2, gap_seconds=(0, 0), dwell_seconds=(0, 0))
    with pytest.raises(ExitsRefused):
        list(scraper([[SERVED], [SERVED]], settings, warm_ok=False).run(["a"]))
    assert all(not s.searched for s in FakeSession.opened)


def test_a_browser_error_twice_running_drops_the_exit():
    records = list(scraper([[TimeoutError("nav"), TimeoutError("nav")], [SERVED]]).run(["a"]))
    assert records[0]["search_metadata"]["status"] == "Success"
    assert FakeSession.opened[0].closed


def test_a_browser_error_is_retried_once_on_the_same_exit():
    events = []
    s = scraper([[SERVED, TimeoutError("click"), SERVED]], events=events)
    records = list(s.run(["a", "b"]))
    assert [r["search_metadata"]["status"] for r in records] == ["Success", "Success"]
    (session,) = FakeSession.opened
    assert session.searched == ["a", "b", "b"]
    assert "https://www.google.com/?hl=en" not in session.visited  # no detour to the front page
    assert records[1]["exit"]["queries_on_exit"] == 2
    assert [e["error"] for e in events if e["event"] == "search_retry"] == ["TimeoutError: click"]


def test_a_network_error_drops_the_exit_without_a_retry():
    events = []
    tunnel = RuntimeError("Page.goto: net::ERR_TUNNEL_CONNECTION_FAILED at https://www.google.com/")
    records = list(scraper([[SERVED, tunnel], [SERVED]], events=events).run(["a", "b"]))
    assert [r["search_metadata"]["status"] for r in records] == ["Success", "Success"]
    first, second = FakeSession.opened
    assert first.searched == ["a", "b"] and first.closed
    assert second.searched == ["b"]
    assert not [e for e in events if e["event"] == "search_retry"]


def test_running_out_of_memory_drops_the_exit_without_a_retry():
    events = []
    records = list(scraper([[SERVED, MemoryError()], [SERVED]], events=events).run(["a", "b"]))
    assert [r["search_metadata"]["status"] for r in records] == ["Success", "Success"]
    first, second = FakeSession.opened
    assert first.searched == ["a", "b"] and first.closed
    assert second.searched == ["b"]
    assert not [e for e in events if e["event"] == "search_retry"]


def test_a_crashed_browser_drops_the_exit_without_a_retry():
    events = []
    crash = RuntimeError("Page.goto: Target crashed")
    records = list(scraper([[SERVED, crash], [SERVED]], events=events).run(["a", "b"]))
    assert [r["search_metadata"]["status"] for r in records] == ["Success", "Success"]
    assert FakeSession.opened[1].searched == ["b"]
    assert not [e for e in events if e["event"] == "search_retry"]


def test_a_served_exit_is_held_well_past_ten_queries_by_default():
    queries = [f"q{i}" for i in range(30)]
    list(scraper([[SERVED] * 30]).run(queries))
    assert len(FakeSession.opened) == 1


def test_extra_pages_follow_next_on_the_same_exit():
    settings = Settings(pages=3, gap_seconds=(0, 0), dwell_seconds=(0, 0))
    records = list(scraper([[SERVED, SERVED, SERVED]], settings).run(["a"]))
    assert [r["search_parameters"]["page"] for r in records] == [1, 2, 3]
    assert len(FakeSession.opened) == 1


def test_a_refused_later_page_ends_the_query_and_the_exit():
    settings = Settings(pages=3, gap_seconds=(0, 0), dwell_seconds=(0, 0))
    records = list(scraper([[SERVED, REFUSED], [SERVED]], settings).run(["a", "b"]))
    assert [(r["search_parameters"]["q"], r["search_metadata"]["status"]) for r in records] == [
        ("a", "Success"),
        ("a", "Error"),
        ("b", "Success"),
    ]
    assert FakeSession.opened[0].closed


def test_a_sign_in_page_ends_the_query_but_keeps_the_exit():
    settings = Settings(pages=5, gap_seconds=(0, 0), dwell_seconds=(0, 0))
    sign_in = Fetched(SEARCH + "&start=30", 200, pages.SIGN_IN_PAGE)
    events = []
    s = scraper([[SERVED, SERVED, SERVED, sign_in, SERVED]], settings, events=events)
    records = list(s.run(["a", "b"]))
    assert [(r["search_parameters"]["q"], r["search_parameters"]["page"]) for r in records] == [
        ("a", 1),
        ("a", 2),
        ("a", 3),
        ("a", 4),
        ("b", 1),
    ]
    assert records[3]["search_metadata"]["status"] == "Error"
    assert "sign-in" in records[3]["error"]
    # One exit served both queries; it is retired only when the run ends.
    assert len(FakeSession.opened) == 1
    assert [e.get("reason") for e in events if e["event"] == "retired"] == ["run finished"]
    assert s.stats.exits_refused == 0


def _organic(record):
    return [(r["position"], r["title"]) for r in record.get("organic_results") or []]


def test_past_the_sign_in_page_results_already_given_are_left_out():
    settings = Settings(pages=5, gap_seconds=(0, 0), dwell_seconds=(0, 0))
    fresh = Fetched(SEARCH, 200, pages.results_page().replace("Unresolvable result", "Fresh"))
    records = list(scraper([[SERVED, SERVED, SERVED, fresh, SERVED]], settings).run(["a"]))
    # Pages 2 and 3 are Google's own and stay as served, repeats and all.
    assert _organic(records[1]) == _organic(records[0]) and len(_organic(records[0])) == 3
    assert "repeats_dropped" not in records[2]["search_metadata"]
    # From page 4 on (the loader's list) only results not given before remain.
    assert _organic(records[3]) == [(1, "Fresh")]
    assert records[3]["search_metadata"]["repeats_dropped"] == 2
    assert _organic(records[4]) == []
    assert records[4]["search_metadata"]["repeats_dropped"] == 3
    assert all(r["search_metadata"]["status"] == "Success" for r in records)


def test_a_signed_in_profile_gets_its_later_pages_as_served(monkeypatch):
    monkeypatch.setattr(FakeSession, "signed_out", False, raising=False)
    settings = Settings(pages=4, gap_seconds=(0, 0), dwell_seconds=(0, 0))
    records = list(scraper([[SERVED] * 4], settings).run(["a"]))
    assert _organic(records[3]) == _organic(records[0])
    assert "repeats_dropped" not in records[3]["search_metadata"]


def test_the_run_closes_its_last_identity():
    list(scraper([[SERVED]]).run(["a"]))
    assert FakeSession.opened[0].closed


def test_events_name_sessions_and_never_carry_credentials():
    events = []
    list(scraper([[REFUSED], [SERVED]], events=events).run(["a"]))
    kinds = [e["event"] for e in events]
    assert kinds == ["warming", "minted", "query", "retired"] * 2
    assert all("password" not in e and "proxy" not in e for e in events)


@pytest.mark.parametrize(
    "bad",
    [
        {"warmup": "L9"},
        {"pages": 0},
        {"breaker": 0},
        {"gap_seconds": (5, 1)},
        {"spare": -1},
        {"spare": 4},
    ],
)
def test_settings_refuse_nonsense(bad):
    with pytest.raises(ValueError):
        Settings(**bad)


def test_traffic_is_counted_per_page_and_per_run():
    s = scraper([[REFUSED], [SERVED, SERVED]])
    records = list(s.run(["a", "b"]))
    assert [r["exit"]["bytes"] for r in records] == [PAGE_BYTES, PAGE_BYTES]
    assert records[0]["exit"]["warm_bytes"] == 6 * WARM_BYTES
    summary = s.stats.summary(price_per_gb=4.0)
    # The refused identity's warm-up and page are part of the cost of a served page.
    total = 2 * 6 * WARM_BYTES + 3 * PAGE_BYTES
    assert summary["traffic_mb"] == round(total / 2**20, 2)
    assert summary["pages_served"] == 2 and summary["exits_refused"] == 1
    assert summary["mb_per_served_page"] == round(total / 2**20 / 2, 2)
    assert summary["cost_per_1000_pages"] == round(total / 2**20 / 2 / 1024 * 4.0 * 1000, 2)


def test_without_a_relay_traffic_is_not_claimed():
    s = scraper([[SERVED]], relay=False)
    record = list(s.run(["a"]))[0]
    assert record["exit"]["bytes"] is None
    assert "traffic_mb" not in s.stats.summary()
    assert FakeSession.opened[0].proxy["username"].startswith("u-")


def test_search_keeps_the_identity_for_the_next_call():
    s = scraper([[SERVED, SERVED]])
    assert s.search("a")[0]["search_metadata"]["status"] == "Success"
    assert not FakeSession.opened[0].closed
    s.search("b")
    assert len(FakeSession.opened) == 1
    s.close()
    assert FakeSession.opened[0].closed


def test_prewarm_warms_and_checks_an_exit_before_the_first_query():
    s = scraper([[SERVED, SERVED]])
    s.prewarm()
    session = FakeSession.opened[0]
    assert len(session.visited) == 6
    assert len(session.searched) == 1 and session.searched[0] in PREWARM_QUERIES
    s.search("a")
    assert len(FakeSession.opened) == 1 and session.searched[1] == "a"


def test_prewarm_moves_past_refused_exits_until_one_is_served():
    s = scraper([[REFUSED], [REFUSED], [REFUSED], [SERVED, SERVED]])
    s.prewarm()
    *refused, served = FakeSession.opened
    assert len(refused) == 3 and all(x.closed for x in refused)
    assert not served.closed and len(served.searched) == 1
    assert s.search("a")[0]["search_metadata"]["status"] == "Success"
    assert len(FakeSession.opened) == 4


def test_prewarm_gives_up_when_the_breaker_trips():
    s = scraper([[REFUSED] for _ in range(6)])
    with pytest.raises(ExitsRefused):
        s.prewarm()
    assert len(FakeSession.opened) == 6


def test_relay_is_required_for_engines_that_cannot_authenticate():
    class NeedsRelay(FakeSession):
        needs_relay = True

    s = Scraper(
        ProxyTemplate("socks5://gate.example.com:1080"),
        Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0)),
        session_factory=NeedsRelay,
        relay_factory=FakeRelay,
        sleep=lambda x: None,
    )
    with pytest.raises(ValueError, match="needs the relay"):
        s.prewarm()


def test_without_the_relay_the_browser_gets_the_proxy_itself_and_traffic_is_not_counted():
    settings = Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0), use_relay=False)
    s = scraper([[SERVED]], settings)
    list(s.run(["a"]))
    assert FakeSession.opened[0].proxy["server"] == "http://gate.example.com:7000"
    assert FakeRelay.by_address == {}
    assert s.stats.counted is False


def test_the_browser_starts_on_the_channel_and_timezone_asked_for():
    settings = Settings(
        gap_seconds=(0, 0), dwell_seconds=(0, 0), channel="chrome", timezone_id="Europe/Berlin"
    )
    list(scraper([[SERVED]], settings).run(["a"]))
    options = FakeSession.opened[0].options
    assert options["channel"] == "chrome"
    assert options["timezone_id"] == "Europe/Berlin"


def test_save_html_keeps_every_page_and_names_it_in_the_record(tmp_path):
    settings = Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0), save_html=str(tmp_path))
    records = list(scraper([[REFUSED], [SERVED]], settings).run(["Best Shoes!"]))
    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["0001_sorry_best-shoes_p1.html.gz", "0002_ok_best-shoes_p1.html.gz"]
    assert records[0]["search_metadata"]["raw_html_file"].endswith("0002_ok_best-shoes_p1.html.gz")


def test_a_failed_link_lookup_is_an_event_and_the_page_is_still_served():
    class BrokenResolver:
        resolved = failed = bytes = 0

        def __init__(self, upstream, relay_factory=None):
            pass

        def fill(self, results):
            raise RuntimeError("resolver is gone")

        def close(self):
            pass

        def hosts(self):
            return {}

    FakeSession.opened, FakeRelay.by_address = [], {}
    events = []
    s = Scraper(
        ProxyTemplate("http://u-{session}:p@gate.example.com:7000"),
        Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0)),
        session_factory=lambda proxy, **o: FakeSession(proxy, script=[SERVED], **o),
        relay_factory=FakeRelay,
        resolver_factory=BrokenResolver,
        sleep=lambda x: None,
        on_event=events.append,
    )
    records = list(s.run(["a"]))
    assert records[0]["search_metadata"]["status"] == "Success"
    failed = [e for e in events if e["event"] == "link_lookup_failed"]
    assert failed == [
        {
            "event": "link_lookup_failed",
            "session": records[0]["exit"]["session"],
            "query": "a",
            "page": 1,
            "step": "goto",
            "error": "RuntimeError: resolver is gone",
        }
    ]


def test_unresolved_links_are_filled_by_the_resolver_on_a_session_of_its_own():
    made = []

    class FakeResolver:
        resolved = failed = bytes = 0

        def __init__(self, upstream, relay_factory=None):
            self.upstream = upstream
            made.append(self)

        def fill(self, results):
            for r in results:
                if r["link"] is None and "/goto?" in (r.get("redirect_link") or ""):
                    r["link"] = "https://resolved.example/"
                    self.resolved += 1

        def close(self):
            self.closed = True

        def hosts(self):
            return {}

    FakeSession.opened, FakeRelay.by_address = [], {}
    scripts = [[SERVED, SERVED]]
    s = Scraper(
        ProxyTemplate("http://u-{session}:p@gate.example.com:7000"),
        Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0)),
        session_factory=lambda proxy, **o: FakeSession(proxy, script=scripts.pop(0), **o),
        relay_factory=FakeRelay,
        resolver_factory=FakeResolver,
        sleep=lambda x: None,
    )
    records = list(s.run(["a", "b"]))
    third = records[0]["organic_results"][2]
    assert third["link"] == "https://resolved.example/"
    assert len(made) == 1 and made[0].closed  # one resolver for the run, closed with it
    browser_user = FakeSession.opened[0].relay.upstream["username"]
    assert made[0].upstream["username"] != browser_user  # never the browser's session
    assert s.stats.summary()["links_resolved"] == 2


def test_errors_are_one_line_with_credentials_masked():
    from serpmaven.scraper import describe_error

    exc = RuntimeError("proxy http://user:secret@gate.example.com:7000 failed\nCall log: ...")
    text = describe_error(exc)
    assert text == "RuntimeError: proxy http://***@gate.example.com:7000 failed"
    assert describe_error(TimeoutError()) == "TimeoutError"


def test_a_browser_error_names_its_message_in_the_retired_event():
    events = []
    script = [TimeoutError("navigation timed out"), TimeoutError("navigation timed out")]
    list(scraper([script, [SERVED]], events=events).run(["a"]))
    retired = [e for e in events if e["event"] == "retired"][0]
    assert retired["reason"] == "error: TimeoutError: navigation timed out"


def spare_settings(**overrides):
    return Settings(spare=1, gap_seconds=(0, 0), dwell_seconds=(0, 0), **overrides)


def test_a_spare_warmed_in_the_background_replaces_a_capped_exit():
    events = []
    s = scraper([[SERVED, SERVED], [SERVED]], spare_settings(max_queries_per_exit=2), events=events)
    records = list(s.run(["a", "b", "c"]))
    assert [r["search_metadata"]["status"] for r in records] == ["Success"] * 3
    first, second = FakeSession.opened
    assert first.searched == ["a", "b"] and second.searched == ["c"]
    assert len(second.visited) == 6  # warmed before it was handed a query
    minted = [e for e in events if e["event"] == "minted"]
    assert "spare" not in minted[0]
    assert minted[1]["spare"] is True and minted[1]["waited"] >= 0 and minted[1]["idle"] >= 0


def test_a_spare_takes_over_from_an_exit_refused_later():
    records = list(scraper([[SERVED, REFUSED], [SERVED]], spare_settings()).run(["a", "b"]))
    assert [r["search_metadata"]["status"] for r in records] == ["Success", "Success"]
    assert [x.searched for x in FakeSession.opened] == [["a", "b"], ["b"]]


def test_no_spare_is_warmed_when_nothing_is_left_to_ask():
    list(scraper([[SERVED]], spare_settings()).run(["a"]))
    assert len(FakeSession.opened) == 1


def test_an_unused_spare_is_closed_and_its_traffic_counted():
    events = []
    s = scraper([[SERVED, SERVED], [SERVED]], spare_settings(), events=events)
    list(s.run(["a", "b"]))
    first, spare = FakeSession.opened
    assert spare.searched == [] and first.closed and spare.closed
    summary = s.stats.summary()
    assert summary["identities"] == 2
    spent = sum(r.total for r in FakeRelay.by_address.values())
    assert summary["traffic_mb"] == round(spent / 2**20, 2)
    assert [e["reason"] for e in events if e["event"] == "retired"][-1] == "spare unused"


def test_a_spare_keeps_its_browser_on_one_thread_of_its_own():
    import threading

    class Recording(FakeSession):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.threads = {threading.get_ident()}

        def __enter__(self):
            self.threads.add(threading.get_ident())
            return self

        def visit(self, url, dwell):
            self.threads.add(threading.get_ident())
            return super().visit(url, dwell)

        def search(self, query, **locale):
            self.threads.add(threading.get_ident())
            return super().search(query, **locale)

        def close(self):
            self.threads.add(threading.get_ident())
            super().close()

    s = scraper([[SERVED], [SERVED]], spare_settings(max_queries_per_exit=1), cls=Recording)
    list(s.run(["a", "b"]))
    first, spare = FakeSession.opened
    assert spare.searched == ["b"]
    assert first.threads == {threading.get_ident()}
    assert len(spare.threads) == 1 and spare.threads != first.threads


def test_closing_cuts_a_spare_warm_up_short():
    import time as clock

    class Slow(FakeSession):
        def visit(self, url, dwell):
            clock.sleep(0.2)
            return super().visit(url, dwell)

    s = scraper([[SERVED, SERVED], [SERVED]], spare_settings(), cls=Slow)
    list(s.run(["a", "b"]))
    first, spare = FakeSession.opened
    assert len(first.visited) == 6
    assert len(spare.visited) < 6 and spare.closed


def test_a_spare_that_fails_to_launch_is_replaced_not_fatal():
    events = []

    class LaunchFails(FakeSession):
        def __enter__(self):
            if len(FakeSession.opened) == 2:
                raise RuntimeError("browser did not start")
            return self

    s = scraper(
        [[SERVED], [SERVED], [SERVED]],
        spare_settings(max_queries_per_exit=1),
        events=events,
        cls=LaunchFails,
    )
    records = list(s.run(["a", "b"]))
    assert [r["search_metadata"]["status"] for r in records] == ["Success", "Success"]
    first, spare, fresh = FakeSession.opened
    assert spare.searched == [] and fresh.searched == ["b"]
    assert [e["error"] for e in events if e["event"] == "spare_failed"] == [
        "RuntimeError: browser did not start"
    ]


@pytest.mark.parametrize("status", ["402 traffic exhausted", "407 Proxy Authentication Required"])
def test_an_account_wide_proxy_refusal_stops_at_the_first_exit(status):
    s = scraper([[SERVED]] * 6, warm_ok=False)
    FakeRelay.refusal = f"HTTP/1.1 {status}"
    with pytest.raises(ProxyRefused, match=status.split()[0]):
        list(s.run(["a", "b"]))
    assert len(FakeSession.opened) == 1
    assert FakeSession.opened[0].closed and FakeSession.opened[0].relay.stopped
    assert len(FakeSession.opened[0].visited) == 1  # the warm-up stops at the first refusal


def test_a_proxy_refusal_mid_run_stops_it_with_the_reason():
    events = []
    tunnel = RuntimeError("Page.goto: net::ERR_TUNNEL_CONNECTION_FAILED at https://www.google.com/")
    s = scraper([[SERVED, tunnel]], events=events)
    records = []
    with pytest.raises(ProxyRefused, match="402"):
        for r in s.run(["a", "b"]):
            records.append(r)
            FakeSession.opened[0].relay.refusal = "HTTP/1.1 402 traffic exhausted"
    assert [r["search_metadata"]["status"] for r in records] == ["Success"]
    assert FakeSession.opened[0].closed
    assert any(e.get("reason", "").startswith("proxy: HTTP/1.1 402") for e in events)


def test_an_exit_specific_proxy_refusal_does_not_stop_the_run():
    s = scraper(
        [[SERVED], [SERVED]],
        warm_ok=False,
        settings=Settings(breaker=2, gap_seconds=(0, 0), dwell_seconds=(0, 0)),
    )
    FakeRelay.refusal = "HTTP/1.1 502 Bad Gateway"
    with pytest.raises(ExitsRefused) as caught:
        list(s.run(["a"]))
    assert not isinstance(caught.value, ProxyRefused)
    assert len(FakeSession.opened) == 2


def test_a_record_says_where_its_time_went():
    timed = Fetched(SEARCH, 200, pages.results_page(), timings={"type": 2.5, "load": 3.0})
    record = next(iter(scraper([[timed]]).run(["a"])))
    timings = record["search_metadata"]["timings"]
    assert timings["type"] == 2.5 and timings["load"] == 3.0
    assert "parse" in timings and "links" not in timings  # no resolver in these tests


def test_traffic_is_split_by_host_for_the_warm_up_the_pages_and_the_run():
    events = []
    s = scraper([[SERVED, SERVED]], events=events)
    list(s.run(["a", "b"]))
    minted = next(e for e in events if e["event"] == "minted")
    retired = next(e for e in events if e["event"] == "retired")
    warm = WARM_BYTES * minted["warm_pages"]
    assert minted["warm_hosts"] == {WARM_HOST: warm}
    assert retired["page_hosts"] == {GOOGLE_HOST: 2 * PAGE_BYTES}
    assert retired["hosts"] == {GOOGLE_HOST: 2 * PAGE_BYTES, WARM_HOST: warm}
    by_host = s.stats.summary()["traffic_by_host_mb"]
    assert list(by_host) == [GOOGLE_HOST, WARM_HOST]
    assert by_host[GOOGLE_HOST] == round(2 * PAGE_BYTES / 2**20, 2)


def test_links_resolve_while_the_browser_goes_on_to_the_next_query():
    import threading

    second_search = threading.Event()

    class Resolver:
        resolved = failed = bytes = 0

        def __init__(self, upstream, relay_factory=None):
            pass

        def fill(self, results):
            # Blocking here until the browser has started query "b" proves the
            # browser did not wait for this page's links.
            assert second_search.wait(5)
            for r in results:
                if r["link"] is None and "/goto?" in (r.get("redirect_link") or ""):
                    r["link"] = "https://resolved.example/"

        def close(self):
            pass

        def hosts(self):
            return {}

    class Session(FakeSession):
        def search(self, query, **locale):
            if query == "b":
                second_search.set()
            return super().search(query, **locale)

    FakeSession.opened, FakeRelay.by_address = [], {}
    scripts = [[SERVED, SERVED]]
    s = Scraper(
        ProxyTemplate("http://u-{session}:p@gate.example.com:7000"),
        Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0)),
        session_factory=lambda proxy, **o: Session(proxy, script=scripts.pop(0), **o),
        relay_factory=FakeRelay,
        resolver_factory=Resolver,
        sleep=lambda x: None,
    )
    records = list(s.run(["a", "b"]))
    assert [r["search_parameters"]["q"] for r in records] == ["a", "b"]
    for r in records:
        assert r["organic_results"][2]["link"] == "https://resolved.example/"
        assert "links" in r["search_metadata"]["timings"]


def test_the_warm_up_leaves_its_last_page_before_the_first_search():
    order = []

    class Recording(FakeSession):
        def visit(self, url, dwell):
            order.append("visit")
            return super().visit(url, dwell)

        def blank(self):
            order.append("blank")
            super().blank()

        def search(self, query, *args, **kwargs):
            order.append("search")
            return super().search(query, *args, **kwargs)

    list(scraper([[SERVED]], cls=Recording).run(["a"]))
    assert order[-2:] == ["blank", "search"] and order.count("blank") == 1
    assert order[: order.index("blank")] == ["visit"] * order.index("blank")


def test_no_warm_up_means_nothing_to_leave():
    settings = Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0), warmup="off")
    list(scraper([[SERVED]], settings).run(["a"]))
    assert FakeSession.opened[0].blanks == 0


def test_a_failed_blank_after_the_warm_up_does_not_lose_the_identity():
    events = []

    class Stuck(FakeSession):
        def blank(self):
            raise RuntimeError("page crashed")

    records = list(scraper([[SERVED]], cls=Stuck, events=events).run(["a"]))
    assert records[0]["search_metadata"]["status"] == "Success"
    assert any(e["event"] == "blank_failed" for e in events)


class _SlowResolver:
    resolved = failed = 0
    bytes = 1000

    def __init__(self, upstream, relay_factory=None):
        pass

    def fill(self, results):
        import time

        time.sleep(0.3)

    def close(self):
        pass

    def hosts(self):
        return {"www.google.com": 1000}


def _with_resolver(scripts, settings):
    FakeSession.opened, FakeRelay.by_address = [], {}
    scripts = list(scripts)
    return Scraper(
        ProxyTemplate("http://u-{session}:p@gate.example.com:7000"),
        settings,
        session_factory=lambda proxy, **o: FakeSession(proxy, script=scripts.pop(0), **o),
        relay_factory=FakeRelay,
        resolver_factory=_SlowResolver,
        sleep=lambda x: None,
    )


def test_pages_served_before_the_breaker_trips_are_still_yielded():
    settings = Settings(breaker=1, gap_seconds=(0, 0), dwell_seconds=(0, 0))
    s = _with_resolver([[SERVED, REFUSED]], settings)
    records = []
    with pytest.raises(ExitsRefused):
        for record in s.run(["a", "b"]):
            records.append(record)
    assert [r["search_parameters"]["q"] for r in records] == ["a"]


def test_link_traffic_is_in_the_summary_while_the_scraper_stays_open():
    s = _with_resolver([[SERVED]], Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0)))
    s.search("a")
    assert "www.google.com (links)" in s.stats.summary()["traffic_by_host_mb"]
    s.close()


def test_the_warm_up_stays_on_each_page_for_half_a_minute_or_so():
    assert Settings().dwell_seconds == (20.0, 45.0)


def test_the_browser_restarts_on_its_own_exit_every_n_searches_and_settles():
    events, slept = [], []
    settings = Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0), restart_every=2)
    s = scraper([[SERVED] * 5], settings, events=events, sleep=slept.append)
    records = list(s.run(list("abcde")))
    assert len(records) == 5 and len(FakeSession.opened) == 1
    assert FakeSession.opened[0].restarts == [2, 4]
    assert [e["queries"] for e in events if e["event"] == "restart"] == [2, 4]
    assert sum(40 <= x <= 60 for x in slept) == 2


def upkeep_settings(**overrides):
    base = dict(
        gap_seconds=(0, 0),
        dwell_seconds=(0, 0),
        restart_every=1,
        max_queries_per_exit=10,
        renew_donors_every=0,
    )
    return Settings(**{**base, **overrides})


def test_search_can_leave_the_restart_for_settle():
    events = []
    s = scraper([[SERVED, SERVED]], upkeep_settings(), events=events)
    s.search("a", settle=False)
    seed = FakeSession.opened[0]
    assert seed.restarts == [] and seed.suspended == 0  # the answer comes first
    assert "restart" not in [e["event"] for e in events]
    s.settle()
    assert seed.restarts == [1]
    assert [e["event"] for e in events].count("restart") == 1
    s.settle()  # nothing left to do
    assert seed.restarts == [1]
    s.close()


def test_the_next_search_first_settles_what_the_last_one_left():
    events = []
    s = scraper([[SERVED, SERVED]], upkeep_settings(), events=events)
    s.search("a", settle=False)
    s.search("b", settle=False)
    names = [(e["event"], e.get("q")) for e in events]
    assert names.index(("restart", None)) < names.index(("query", "b"))
    s.close()


def test_search_does_its_upkeep_inline_by_default():
    events = []
    s = scraper([[SERVED, SERVED]], upkeep_settings(), events=events)
    s.search("a")
    assert FakeSession.opened[0].suspended == 1
    assert [e["event"] for e in events].count("restart") == 1
    s.close()


def test_restart_every_zero_never_restarts_and_a_capped_exit_is_not_restarted():
    settings = Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0), restart_every=0)
    list(scraper([[SERVED] * 4], settings).run(list("abcd")))
    assert FakeSession.opened[0].restarts == []
    settings = Settings(
        gap_seconds=(0, 0), dwell_seconds=(0, 0), restart_every=2, max_queries_per_exit=2
    )
    list(scraper([[SERVED] * 2], settings).run(list("ab")))
    assert FakeSession.opened[0].restarts == []


def test_a_failed_restart_retires_the_exit_and_the_next_one_carries_on():
    class Broken(FakeSession):
        def resume(self):
            raise RuntimeError("browser did not start")

    events = []
    settings = Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0), restart_every=1)
    s = scraper([[SERVED], [SERVED]], settings, events=events, cls=Broken)
    records = list(s.run(["a", "b"]))
    assert len(records) == 2 and len(FakeSession.opened) == 2
    assert sum(e["event"] == "restart_failed" for e in events) == 1  # none after the last query


def test_restart_every_must_not_be_negative():
    with pytest.raises(ValueError):
        Settings(restart_every=-1)


def test_no_restart_after_the_last_query_of_a_run():
    settings = Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0), restart_every=2)
    list(scraper([[SERVED] * 4], settings).run(list("abcd")))
    assert FakeSession.opened[0].restarts == [2]


def test_prewarm_opens_one_page_and_resolves_no_links():
    made = []

    class Resolver:
        resolved = failed = bytes = 0

        def __init__(self, upstream, relay_factory=None):
            made.append(self)

        def fill(self, results):
            raise AssertionError("a prewarm query resolves no links")

        def close(self):
            pass

        def hosts(self):
            return {}

    FakeSession.opened, FakeRelay.by_address = [], {}
    scripts = [[SERVED, SERVED]]
    settings = Settings(pages=3, gap_seconds=(0, 0), dwell_seconds=(0, 0))
    s = Scraper(
        ProxyTemplate("http://u-{session}:p@gate.example.com:7000"),
        settings,
        session_factory=lambda proxy, **o: FakeSession(proxy, script=scripts.pop(0), **o),
        relay_factory=FakeRelay,
        resolver_factory=Resolver,
        sleep=lambda x: None,
    )
    s.prewarm()
    (session,) = FakeSession.opened
    assert len(session.searched) == 1 and session.pages_turned == 0
    assert made == []
    assert (settings.pages, settings.resolve_links) == (3, True)  # restored


def test_hl_and_gl_reach_the_browser_and_the_record():
    settings = Settings(hl="de", gl="at", gap_seconds=(0, 0), dwell_seconds=(0, 0))
    records = list(scraper([[SERVED]], settings).run(["a"]))
    options = FakeSession.opened[0].options
    assert (options["hl"], options["gl"]) == ("de", "at")
    assert records[0]["search_parameters"]["hl"] == "de"
    assert records[0]["search_parameters"]["gl"] == "at"


def test_gl_is_left_out_when_unset():
    records = list(
        scraper([[SERVED]], Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0))).run(["a"])
    )
    assert "gl" not in records[0]["search_parameters"]


def test_results_url_carries_language_and_country():
    assert results_url("pizza dough") == "https://www.google.com/search?q=pizza+dough&hl=en"
    assert results_url("pizza", hl="de", gl="at") == (
        "https://www.google.com/search?q=pizza&hl=de&gl=at"
    )


def test_location_and_tbs_reach_the_browser_and_the_record():
    settings = Settings(
        location="Austin,Texas,United States",
        tbs="qdr:w",
        gap_seconds=(0, 0),
        dwell_seconds=(0, 0),
    )
    records = list(scraper([[SERVED]], settings).run(["a"]))
    assert FakeSession.opened[0].options["params"] == {
        "uule": "w+CAIQICIaQXVzdGluLFRleGFzLFVuaXRlZCBTdGF0ZXM",
        "tbs": "qdr:w",
    }
    parameters = records[0]["search_parameters"]
    assert parameters["location"] == "Austin,Texas,United States"
    assert parameters["tbs"] == "qdr:w"
    plain = list(scraper([[SERVED]], Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0))).run(["a"]))
    assert FakeSession.opened[0].options["params"] == {}
    assert "location" not in plain[0]["search_parameters"]


def test_results_url_carries_a_location_and_filters_as_browsers_send_them():
    url = results_url("pizza", extra=url_params("Austin,Texas,United States", "qdr:w"))
    assert url == (
        "https://www.google.com/search?q=pizza&hl=en"
        "&uule=w+CAIQICIaQXVzdGluLFRleGFzLFVuaXRlZCBTdGF0ZXM&tbs=qdr:w"
    )
    for bad in ("", "x" * 64):
        with pytest.raises(ValueError, match="location"):
            uule(bad)


def test_unpersonalized_uncorrected_country_and_language_reach_the_url_and_the_record():
    settings = Settings(
        personalized=False,
        autocorrect=False,
        cr="countryUS",
        lr="lang_en",
        gap_seconds=(0, 0),
        dwell_seconds=(0, 0),
    )
    records = list(scraper([[SERVED]], settings).run(["a"]))
    expected = {"pws": "0", "nfpr": "1", "cr": "countryUS", "lr": "lang_en"}
    assert FakeSession.opened[0].options["params"] == expected
    assert {k: records[0]["search_parameters"][k] for k in expected} == expected
    url = results_url("pizza", extra=url_params(personalized=False, autocorrect=False))
    assert url.endswith("&hl=en&pws=0&nfpr=1")


def test_lean_asks_the_web_results_page_everywhere_and_says_so_in_the_record():
    settings = Settings(lean=True, gap_seconds=(0, 0), dwell_seconds=(0, 0))
    records = list(scraper([[SERVED]], settings).run(["a"]))
    assert FakeSession.opened[0].options["params"] == {"udm": "14"}
    assert records[0]["search_parameters"]["udm"] == "14"
    assert results_url("pizza", extra=url_params(lean=True)).endswith("&hl=en&udm=14")


def test_an_exit_serving_pages_unrelated_to_their_queries_is_retired_as_poisoned():
    # The fixture's titles are about swimming; three multi-word queries about
    # something else in a row look like the "poisoned" pages Google is
    # reported to serve some traffic. The third goes to a new exit.
    s = scraper([[SERVED] * 3, [SERVED]])
    queries = ["symptoms of strep throat", "mortgage calculator taxes", "fish tank setup"]
    records = list(s.run(queries))
    assert [r["search_parameters"]["q"] for r in records] == queries
    first, second = FakeSession.opened
    assert first.searched == queries and second.searched == ["fish tank setup"]
    assert s.stats.exits_poisoned == 1 and s.stats.pages_served == 3


def test_poisoned_pages_between_normal_ones_still_retire_the_exit():
    # Three unrelated pages among the last five, with normal pages between
    # them: a run in a row would be reset by each normal page.
    s = scraper([[SERVED] * 5, [SERVED]])
    unrelated = ["symptoms of strep throat", "mortgage calculator taxes", "fish tank setup"]
    related = ["beginner swimming guide", "swimming techniques for beginners"]
    queries = [unrelated[0], related[0], unrelated[1], related[1], unrelated[2]]
    records = list(s.run(queries))
    assert [r["search_parameters"]["q"] for r in records] == queries
    first, second = FakeSession.opened
    assert first.searched == queries and second.searched == [unrelated[2]]
    assert s.stats.exits_poisoned == 1 and s.stats.pages_served == 5


def test_later_pages_are_judged_for_poisoning_too():
    # Page 3 is the third unrelated page on the exit: it is not returned, the
    # exit is retired and the next query goes to a new one.
    settings = Settings(pages=3, gap_seconds=(0, 0), dwell_seconds=(0, 0))
    s = scraper([[SERVED] * 3, [SERVED] * 3], settings)
    records = list(s.run(["mortgage calculator taxes", "beginner swimming guide"]))
    first = records[:3]
    assert [r["search_parameters"]["page"] for r in first] == [1, 2, 3]
    assert "error" not in first[0] and "error" not in first[1]
    assert first[2]["error"] == "results unrelated to the query"
    assert s.stats.exits_poisoned == 1
    assert FakeSession.opened[1].searched == ["beginner swimming guide"]
    assert s.stats.pages_served == 5


def test_two_unrelated_pages_in_five_are_not_poisoning():
    s = scraper([[SERVED] * 7])
    u = ["symptoms of strep throat", "mortgage calculator taxes", "fish tank setup"]
    r = ["beginner swimming guide", "swimming techniques for beginners"]
    list(s.run([u[0], r[0], r[1], u[1], r[0], r[1], u[2]]))
    assert s.stats.exits_poisoned == 0 and len(FakeSession.opened) == 1


def test_one_word_queries_are_not_judged_for_poisoning():
    s = scraper([[SERVED] * 4])
    list(s.run(["costco", "walmart", "target", "ikea"]))
    assert s.stats.exits_poisoned == 0 and len(FakeSession.opened) == 1


def test_a_fake_browser_is_not_driven_by_the_hybrid():
    s = scraper([[SERVED]])
    records = list(s.run(["a"]))
    assert not hasattr(FakeSession.opened[0], "inner")
    assert records[0]["search_metadata"]["fetched_with"] == "browser"


def test_with_the_hybrid_off_a_capable_browser_is_wrapped_only_to_resolve_links():
    from serpmaven.hybrid import HybridSession

    class Capable:
        hybrid_capable = True
        name = "patchright"

    proxy = {"server": "http://127.0.0.1:1"}
    off = scraper([[SERVED]], Settings(hybrid=False))._hybrid(Capable(), object(), proxy)
    on = scraper([[SERVED]])._hybrid(Capable(), object(), proxy)
    assert isinstance(off, HybridSession) and off._pages_over_http is False
    assert isinstance(on, HybridSession) and on._pages_over_http is True
    # No relay, no HTTP side on this exit: the browser is used as it is.
    assert isinstance(scraper([[SERVED]])._hybrid(Capable(), None, proxy), Capable)


def test_restart_every_counts_pages_the_browser_rendered_not_http_ones():
    from serpmaven.browser import Fetched as F

    http = F(SEARCH, 200, pages.results_page(), timings={"http": 0.4})
    s = scraper(
        [[SERVED, http, http, http, SERVED, SERVED]],
        Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0), restart_every=2, settle_seconds=(0, 0)),
    )
    list(s.run(["a", "b", "c", "d", "e", "f"]))
    assert FakeSession.opened[0].restarts == [5]


def test_search_with_hl_and_gl_passes_them_to_the_browser_and_records_them():
    class Locale(FakeSession):
        def search(self, query, **locale):
            self.locales = getattr(self, "locales", []) + [locale]
            return super().search(query, **locale)

    s = scraper(
        [[SERVED, SERVED]],
        Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0)),
        cls=Locale,
    )
    first = s.search("a", hl="de", gl="at")[0]
    second = s.search("b")[0]
    session = FakeSession.opened[0]
    assert session.locales == [{"hl": "de", "gl": "at"}, {}]
    assert first["search_parameters"]["hl"] == "de" and first["search_parameters"]["gl"] == "at"
    assert second["search_parameters"]["hl"] == "en" and "gl" not in second["search_parameters"]


def test_the_gap_counts_from_the_last_page_so_a_paused_caller_is_not_made_to_wait():
    slept = []
    s = scraper(
        [[SERVED, SERVED, SERVED]],
        Settings(gap_seconds=(4, 4), dwell_seconds=(0, 0)),
        sleep=slept.append,
    )
    s.search("a")
    s.search("b")  # straight after the first: the whole gap
    assert slept and 2 < slept[-1] <= 4  # less the time the first page took
    s._identity.last_page_at -= 10  # the caller paused longer than the gap
    count = len(slept)
    s.search("c")
    assert len(slept) == count


def test_a_poisoned_page_does_not_reset_the_breaker():
    s = scraper([[SERVED] * 3, [SERVED]], Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0)))
    resets = []
    s._breaker.served = lambda: resets.append(1)
    list(s.run(["symptoms of strep throat", "mortgage calculator taxes", "fish tank setup"]))
    # Two pages before the streak and the third on the new exit reset it; the
    # poisoned third page on the first exit does not.
    assert len(resets) == 3


def test_a_spare_passes_its_link_client_through():
    class Hybrid:
        def link_client(self):
            return "client"

    with_client, without = Pinned(lambda: Hybrid()), Pinned(lambda: object())
    try:
        assert with_client.link_client() == "client" and without.link_client() is None
    finally:
        with_client._thread.shutdown(wait=False)
        without._thread.shutdown(wait=False)


DONOR = ({"name": "NID", "value": "v", "domain": ".google.com", "path": "/"},)


def test_donor_cookies_replace_the_warm_up_on_every_new_exit():
    events, slept = [], []
    settings = Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0), donors=(DONOR,))
    records = list(
        scraper([[REFUSED], [SERVED]], settings, events=events, sleep=slept.append).run(["a"])
    )
    assert [r["search_metadata"]["status"] for r in records] == ["Success"]
    for session in FakeSession.opened:
        assert session.visited == []
        assert session.options["cookies"] == DONOR
    minted = [e for e in events if e["event"] == "minted"]
    assert len(minted) == 2 and all(e["donor"] == 0 and e["warm_pages"] == 0 for e in minted)
    assert slept == []  # no settle after launch either


def test_without_donor_cookies_the_factory_gets_no_cookies_argument():
    scraper([[SERVED]]).run(["a"]).__next__()
    assert "cookies" not in FakeSession.opened[0].options


OTHER = ({"name": "NID", "value": "w", "domain": ".google.com", "path": "/"},)


def test_two_first_query_refusals_in_a_row_move_to_the_next_donor():
    events = []
    settings = Settings(
        gap_seconds=(0, 0),
        dwell_seconds=(0, 0),
        breaker=5,
        max_exits_per_query=4,
        donors=(DONOR, OTHER),
    )
    list(scraper([[REFUSED], [REFUSED], [SERVED, SERVED]], settings, events=events).run(["a", "b"]))
    used = [s.options["cookies"] for s in FakeSession.opened]
    assert used == [DONOR, DONOR, OTHER]
    assert [e for e in events if e["event"] == "donor_switched"] == [
        {"event": "donor_switched", "to": 1, "after_refusals": 2}
    ]


def test_a_served_first_query_resets_the_donor_refusal_count():
    settings = Settings(
        gap_seconds=(0, 0),
        dwell_seconds=(0, 0),
        breaker=5,
        max_queries_per_exit=1,
        donors=(DONOR, OTHER),
    )
    list(scraper([[REFUSED], [SERVED], [REFUSED], [SERVED]], settings).run(["a", "b"]))
    assert all(s.options["cookies"] == DONOR for s in FakeSession.opened)


class CookieSession(FakeSession):
    jar = ({"name": "NID", "value": "fresh", "domain": ".google.com", "path": "/"},)

    def google_cookie_records(self):
        return self.jar


def test_once_every_donor_is_refused_new_exits_warm_up_and_the_breaker_starts_again():
    events = []
    settings = Settings(
        gap_seconds=(0, 0),
        dwell_seconds=(0, 0),
        breaker=4,
        max_exits_per_query=6,
        donors=(DONOR, OTHER),
    )
    records = list(
        scraper([[REFUSED] for _ in range(4)] + [[SERVED]], settings, events=events).run(["a"])
    )
    assert [r["search_metadata"]["status"] for r in records] == ["Success"]
    used = [s.options.get("cookies") for s in FakeSession.opened]
    assert used == [DONOR, DONOR, OTHER, OTHER, None]
    warmed = FakeSession.opened[-1]
    assert len(warmed.visited) == 6
    assert [e for e in events if e["event"] == "donors_spent"] == [
        {"event": "donors_spent", "sets": 2, "after_refusals": 2}
    ]


def test_warm_ups_after_the_donors_are_spent_still_stop_on_the_breaker():
    settings = Settings(
        gap_seconds=(0, 0),
        dwell_seconds=(0, 0),
        breaker=3,
        max_exits_per_query=9,
        donors=(DONOR,),
    )
    with pytest.raises(ExitsRefused):
        list(scraper([[REFUSED] for _ in range(9)], settings).run(["a"]))
    used = [s.options.get("cookies") for s in FakeSession.opened]
    # Two refusals spend the one set and do not count; three warm-ups in a
    # row refused stop the run.
    assert used == [DONOR, DONOR, None, None, None]


def test_refusals_of_exits_from_cookie_sets_do_not_stop_the_run_before_the_warm_ups():
    sets = tuple(
        ({"name": "NID", "value": str(i), "domain": ".google.com", "path": "/"},) for i in range(4)
    )
    settings = Settings(
        gap_seconds=(0, 0),
        dwell_seconds=(0, 0),
        breaker=3,
        max_exits_per_query=10,
        donors=sets,
    )
    records = list(scraper([[REFUSED] for _ in range(8)] + [[SERVED]], settings).run(["a"]))
    assert [r["search_metadata"]["status"] for r in records] == ["Success"]
    used = [s.options.get("cookies") for s in FakeSession.opened]
    assert used == [sets[0], sets[0], sets[1], sets[1], sets[2], sets[2], sets[3], sets[3], None]


def test_a_refused_exit_from_a_set_another_worker_has_left_does_not_count_toward_the_breaker():
    renewed = ({"name": "NID", "value": "new", "domain": ".google.com", "path": "/"},)
    settings = Settings(
        gap_seconds=(0, 0), dwell_seconds=(0, 0), breaker=1, max_exits_per_query=3, donors=(DONOR,)
    )
    holder = {}

    class Raced(FakeSession):
        def search(self, query, **locale):
            if self.options.get("cookies") == DONOR:
                # Another worker renews the set while this exit asks its
                # first query, so its refusal is stale.
                holder["s"]._donors.renew(renewed, "other-exit", lambda e: None)
            return super().search(query, **locale)

    s = scraper([[REFUSED], [SERVED]], settings, cls=Raced)
    holder["s"] = s
    records = list(s.run(["a"]))
    assert [r["search_metadata"]["status"] for r in records] == ["Success"]
    assert [x.options.get("cookies") for x in FakeSession.opened] == [DONOR, renewed]


def test_a_renewal_brings_spent_donors_back():
    settings = Settings(
        gap_seconds=(0, 0),
        dwell_seconds=(0, 0),
        breaker=5,
        max_queries_per_exit=1,
        donors=(DONOR,),
        renew_donors_every=1,
    )
    list(
        scraper([[REFUSED], [REFUSED], [SERVED], [SERVED]], settings, cls=CookieSession).run(
            ["a", "b"]
        )
    )
    used = [s.options.get("cookies") for s in FakeSession.opened]
    assert used == [DONOR, DONOR, None, CookieSession.jar]


def test_a_served_exit_renews_the_donor_set_and_writes_it_out(tmp_path):
    import json as _json

    events = []
    settings = Settings(
        gap_seconds=(0, 0),
        dwell_seconds=(0, 0),
        max_queries_per_exit=2,
        donors=(DONOR,),
        renew_donors_every=2,
        donors_out=str(tmp_path),
    )
    list(
        scraper([[SERVED, SERVED], [SERVED]], settings, events=events, cls=CookieSession).run(
            ["a", "b", "c"]
        )
    )
    first, second = FakeSession.opened
    assert first.options["cookies"] == DONOR
    assert second.options["cookies"] == CookieSession.jar
    assert [e["event"] for e in events].count("donor_renewed") == 1
    saved = _json.loads((tmp_path / "donor_1.json").read_text(encoding="utf-8"))
    assert saved["cookies"] == list(CookieSession.jar)


def test_renewal_without_donors_ends_the_warm_ups():
    settings = Settings(
        gap_seconds=(0, 0), dwell_seconds=(0, 0), max_queries_per_exit=1, renew_donors_every=1
    )
    list(scraper([[SERVED], [SERVED]], settings, cls=CookieSession).run(["a", "b"]))
    first, second = FakeSession.opened
    assert len(first.visited) == 6 and "cookies" not in first.options
    assert second.visited == [] and second.options["cookies"] == CookieSession.jar


def test_a_set_without_nid_is_not_taken_as_a_donor():
    class NoNid(CookieSession):
        jar = ({"name": "AEC", "value": "x", "domain": ".google.com", "path": "/"},)

    settings = Settings(
        gap_seconds=(0, 0),
        dwell_seconds=(0, 0),
        max_queries_per_exit=1,
        donors=(DONOR,),
        renew_donors_every=1,
    )
    list(scraper([[SERVED], [SERVED]], settings, cls=NoNid).run(["a", "b"]))
    assert FakeSession.opened[1].options["cookies"] == DONOR


def test_a_set_with_an_empty_nid_is_not_taken_as_a_donor(tmp_path):
    class EmptyNid(CookieSession):
        jar = ({"name": "NID", "value": "", "domain": ".google.com", "path": "/"},)

    settings = Settings(
        gap_seconds=(0, 0),
        dwell_seconds=(0, 0),
        max_queries_per_exit=1,
        donors=(DONOR,),
        renew_donors_every=1,
        donors_out=str(tmp_path),
    )
    list(scraper([[SERVED], [SERVED]], settings, cls=EmptyNid).run(["a", "b"]))
    assert FakeSession.opened[1].options["cookies"] == DONOR
    assert list(tmp_path.iterdir()) == []


def test_renewals_fill_slots_then_overwrite_the_oldest_and_the_newest_is_used():
    from serpmaven.scraper import Donors

    events = []
    sets = [({"name": "NID", "value": str(i), "domain": ".google.com"},) for i in range(4)]
    d = Donors((), slots=3)
    for i, s_ in enumerate(sets):
        d.renew(s_, f"exit{i}", events.append)
    assert d.sets == [sets[3], sets[1], sets[2]]
    assert d.current() == (0, 2, sets[3])  # slot 0's second set
    d.refused(0, 2, events.append)
    d.refused(0, 2, events.append)
    assert d.current() == (1, 1, sets[1])


def test_an_exit_renewing_again_replaces_its_own_set():
    from serpmaven.scraper import Donors

    a, b = (({"name": "NID", "value": v, "domain": ".google.com"},) for v in "ab")
    d = Donors((), slots=3)
    d.renew(a, "exit0", lambda e: None)
    d.renew(b, "exit0", lambda e: None)
    assert d.sets == [b] and d.current() == (0, 2, b)


def test_refusals_of_exits_from_a_replaced_set_do_not_count_against_the_new_one():
    from serpmaven.scraper import Donors

    s0, s1, fresh = (({"name": "NID", "value": v, "domain": ".google.com"},) for v in "01f")
    d = Donors((s0, s1), slots=2)
    assert d.current() == (0, 0, s0)  # an exit starts from slot 0, generation 0
    # Sets given up front count as newest first: the renewal replaces slot 1.
    d.renew(fresh, "exit9", lambda e: None)
    d.refused(1, 0, lambda e: None)
    d.refused(1, 0, lambda e: None)
    assert d.current() == (1, 1, fresh)  # refusals of the old set in slot 1 do not count
    d.refused(1, 1, lambda e: None)
    d.refused(1, 1, lambda e: None)
    assert d.current() == (0, 0, s0)


def test_a_set_that_cannot_be_written_is_still_used(tmp_path):
    from serpmaven.scraper import Donors

    blocked = tmp_path / "not-a-dir"
    blocked.write_text("x", encoding="utf-8")
    events = []
    d = Donors((), out=str(blocked))
    d.renew(DONOR, "exit0", events.append)
    assert d.current() == (0, 1, DONOR)
    assert [e["event"] for e in events] == ["donor_renewed", "donor_write_failed"]


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX")
def test_a_written_set_is_readable_by_its_owner_only(tmp_path):
    from serpmaven.scraper import Donors

    # Files left at the paths, readable by anyone, do not pass their mode on.
    # (A stale set: a new slot writes over that one, not over a broken file.)
    stale = json.dumps({"t": 0, "cookies": []})
    for name in ("donor_0.json", "donor_0.json.tmp"):
        (tmp_path / name).write_text(stale, encoding="utf-8")
        (tmp_path / name).chmod(0o644)
    Donors((), out=str(tmp_path)).renew(DONOR, "exit0", lambda e: None)
    assert (tmp_path / "donor_0.json").stat().st_mode & 0o777 == 0o600


def test_a_written_set_leaves_no_temporary_file(tmp_path):
    from serpmaven.scraper import Donors

    Donors((), out=str(tmp_path)).renew(DONOR, "exit0", lambda e: None)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["donor_0.json"]


def test_the_least_recently_renewed_set_is_the_one_overwritten():
    from serpmaven.scraper import Donors

    a, b, a2, c = (({"name": "NID", "value": v, "domain": ".google.com"},) for v in "abAc")
    d = Donors((), slots=2)
    d.renew(a, "exit0", lambda e: None)
    d.renew(b, "exit1", lambda e: None)
    d.renew(a2, "exit0", lambda e: None)  # slot 0 is now the freshest
    d.renew(c, "exit2", lambda e: None)
    assert d.sets == [a2, c]


def test_renewal_counts_served_queries_not_their_pages():
    events = []
    settings = Settings(
        gap_seconds=(0, 0),
        dwell_seconds=(0, 0),
        pages=2,
        donors=(DONOR,),
        renew_donors_every=2,
    )
    list(scraper([[SERVED] * 4], settings, events=events, cls=CookieSession).run(["a", "b"]))
    assert [e["event"] for e in events].count("donor_renewed") == 1


def test_a_negative_renewal_is_refused():
    with pytest.raises(ValueError, match="renew_donors_every"):
        Settings(renew_donors_every=-1)


def test_an_exit_whose_http_side_gave_up_is_replaced_when_there_are_donors():
    class OffSession(FakeSession):
        http_off = True

    events = []
    settings = Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0), donors=(DONOR,))
    list(scraper([[SERVED], [SERVED]], settings, events=events, cls=OffSession).run(["a", "b"]))
    assert [s.searched for s in FakeSession.opened] == [["a"], ["b"]]
    assert any(e["event"] == "retired" and e["reason"] == "http side off" for e in events)


def test_without_donors_an_exit_whose_http_side_gave_up_is_kept():
    class OffSession(FakeSession):
        http_off = True

    list(scraper([[SERVED, SERVED]], cls=OffSession).run(["a", "b"]))
    assert [s.searched for s in FakeSession.opened] == [["a", "b"]]


class _GatedResolver:
    """Fills every /goto link once `gate` is set; records the positions of the
    results it was handed."""

    gate = None
    asked: list[list[int]] = []
    resolved = failed = bytes = 0

    def __init__(self, upstream, relay_factory=None):
        import threading

        self.lock = threading.Lock()

    def fill(self, results):
        type(self).asked.append([r["position"] for r in results])
        assert self.gate.wait(5)
        with self.lock:
            for r in results:
                if r["link"] is None and "/goto?" in (r.get("redirect_link") or ""):
                    r["link"] = "https://resolved.example/"

    def close(self):
        pass

    def hosts(self):
        return {}


def _gated(scripts, settings=None):
    import threading

    _GatedResolver.gate, _GatedResolver.asked = threading.Event(), []
    FakeSession.opened, FakeRelay.by_address = [], {}
    scripts = list(scripts)
    return Scraper(
        ProxyTemplate("http://u-{session}:p@gate.example.com:7000"),
        settings or Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0)),
        session_factory=lambda proxy, **o: FakeSession(proxy, script=scripts.pop(0), **o),
        relay_factory=FakeRelay,
        resolver_factory=_GatedResolver,
        sleep=lambda x: None,
    )


def _held(record):
    return sum(
        1
        for r in record["organic_results"]
        if r["link"] is None and "/goto?" in (r.get("redirect_link") or "")
    )


def test_start_search_returns_once_the_page_is_read_and_the_links_follow():
    s = _gated([[SERVED, SERVED]])
    try:
        pending = s.start_search("a")
        assert not pending.done() and not pending.wait(0.05)
        early = pending.snapshot()
        assert early is not pending.records  # a copy, safe while links are written
        assert early[0]["search_metadata"]["links_pending"] == _held(early[0]) > 0
        # The browser is free: the next query is read while "a" still waits.
        assert s.start_search("b").records[0]["search_parameters"]["q"] == "b"
        _GatedResolver.gate.set()
        assert pending.wait(5)
        final = pending.snapshot()
        assert final is pending.records and "links_pending" not in final[0]["search_metadata"]
        assert final[0]["organic_results"][2]["link"] == "https://resolved.example/"
    finally:
        _GatedResolver.gate.set()
        s.close()


@pytest.mark.parametrize("links", [None, 2, 0])
def test_links_asks_the_first_n_organic_results_only(links):
    s = _gated([[SERVED]])
    _GatedResolver.gate.set()
    try:
        records = s.search("a", links=links)
    finally:
        s.close()
    positions = [r["position"] for r in records[0]["organic_results"]]
    assert positions[:2] == [1, 2]
    assert _GatedResolver.asked == ([] if links == 0 else [positions[:links]])
    # The third result is the page's one unresolved link: asked only without a limit.
    third = records[0]["organic_results"][2]["link"]
    assert third == ("https://resolved.example/" if links is None else None)
    if links == 0:
        assert "links" not in records[0]["search_metadata"]["timings"]


def test_links_pending_counts_only_the_results_whose_links_were_asked():
    s = _gated([[SERVED]])
    try:
        pending = s.start_search("a", links=2)
        early = pending.snapshot()[0]
        # The third result is the one waiting for a link, and it was not asked.
        assert early["search_metadata"]["links_pending"] == _held_first(early, 2) == 0
        assert _held(early) == 1
    finally:
        _GatedResolver.gate.set()
        s.close()


def test_the_link_limit_in_settings_applies_to_runs_and_calls_that_do_not_ask_their_own():
    settings = Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0), links=1)
    s = _gated([[SERVED, SERVED, SERVED] for _ in range(3)], settings)
    _GatedResolver.gate.set()
    try:
        list(s.run(["a"]))  # the command line's path
        s.search("b")
        s.search("c", links=2)  # a call's own number wins
    finally:
        s.close()
    assert _GatedResolver.asked == [[1], [1], [1, 2]]


def test_top_up_reaches_the_link_job_and_is_cleared_after_the_call(monkeypatch):
    import serpmaven.scraper as scraper_module

    seen = []
    real = scraper_module._fill_links

    def spy(*args):
        seen.append(args[-1])
        return real(*args)

    monkeypatch.setattr(scraper_module, "_fill_links", spy)
    s = _gated([[SERVED, SERVED] for _ in range(2)])
    _GatedResolver.gate.set()
    try:
        s.search("a", links=2, top_up=True)
        assert s._link_top_up is False
        s.search("b", links=2)
    finally:
        s.close()
    assert seen == [True, False]


def _held_first(record, n):
    return _held({"organic_results": record["organic_results"][:n]})


def test_settings_refuse_a_negative_link_limit():
    # A negative number would slice from the end: all results but the last.
    with pytest.raises(ValueError, match="links"):
        Settings(links=-1)
    assert Settings(links=0).links == 0


def test_a_negative_links_is_refused_before_a_query():
    s = _gated([[SERVED]])
    try:
        with pytest.raises(ValueError, match="links"):
            s.start_search("a", links=-1)
        assert not FakeSession.opened
    finally:
        s.close()


def test_start_search_reads_no_more_pages_while_max_held_pages_wait_for_links():
    import threading

    from serpmaven.scraper import MAX_HELD

    s = _gated([[SERVED] * (MAX_HELD + 1)])
    try:
        for n in range(MAX_HELD):
            s.start_search(f"q{n}")
        last = []
        reader = threading.Thread(target=lambda: last.append(s.start_search("last")))
        reader.start()
        reader.join(0.3)
        assert reader.is_alive() and not last  # held back by the pages waiting for links
        _GatedResolver.gate.set()
        reader.join(5)
        assert last and last[0].records[0]["search_parameters"]["q"] == "last"
    finally:
        _GatedResolver.gate.set()
        s.close()


def test_the_hold_on_pages_waiting_for_links_applies_between_pages_of_one_query():
    import threading
    import time

    from serpmaven.scraper import MAX_HELD

    assert MAX_HELD == 8  # the page counts below assume it
    settings = Settings(pages=3, gap_seconds=(0, 0), dwell_seconds=(0, 0))
    s = _gated([[SERVED] * 9], settings)
    try:
        s.start_search("q0")
        s.start_search("q1")  # six pages waiting for links
        session = FakeSession.opened[0]
        reader = threading.Thread(target=lambda: s.start_search("q2"))
        reader.start()
        # q2's first two pages make eight waiting: wait for its second page...
        for _ in range(500):
            if session.pages_turned >= 5:
                break
            time.sleep(0.01)
        # ...then its third must not follow while the links are held.
        reader.join(0.3)
        assert reader.is_alive() and session.pages_turned == 5
        _GatedResolver.gate.set()
        reader.join(5)
        assert not reader.is_alive() and session.pages_turned == 6
    finally:
        _GatedResolver.gate.set()
        s.close()


def test_a_users_profile_is_opened_as_it_is_with_one_kept_proxy_session(tmp_path):
    profile = tmp_path / "me"
    profile.mkdir()
    events = []
    settings = Settings(
        profile=str(profile), renew_donors_every=0, gap_seconds=(0, 0), dwell_seconds=(0, 0)
    )
    s = scraper([[REFUSED], [SERVED]], settings, events=events)
    records = list(s.run(["best running shoes"]))
    assert records[0]["search_parameters"]["q"] == "best running shoes"
    for opened in FakeSession.opened:
        assert opened.options["profile_dir"] == str(profile)
        assert opened.options["keep_profile"] is True
        assert "cookies" not in opened.options
        assert opened.visited == []  # no warm-up: the profile has its own cookies
    sessions = {e["session"] for e in events if e.get("event") == "warming"}
    kept = (profile / "serpmaven-session").read_text(encoding="utf-8")
    assert sessions == {kept}  # the second proxy session is the same one again
    assert profile.is_dir()


def test_a_profile_takes_no_cookie_sets_and_no_spares(tmp_path):
    with pytest.raises(ValueError, match="cookie sets"):
        Settings(profile=str(tmp_path))  # cookie-set renewal is on by default
    with pytest.raises(ValueError, match="cookie sets"):
        Settings(profile=str(tmp_path), renew_donors_every=0, donors=(({"name": "NID"},),))
    with pytest.raises(ValueError, match="spare"):
        Settings(profile=str(tmp_path), renew_donors_every=0, spare=1)


def test_link_outcomes_reach_the_summary_and_a_challenge_is_an_event():
    from collections import Counter

    class CountingResolver:
        resolved = failed = bytes = 0

        def __init__(self, upstream, relay_factory=None):
            self.outcomes = Counter()
            self.on_challenge = None

        def fill(self, results):
            self.outcomes["held"] += 1
            self.outcomes["challenge"] += 1
            self.on_challenge(12)

        def close(self):
            pass

        def hosts(self):
            return {}

    events = []
    FakeSession.opened, FakeRelay.by_address = [], {}
    scripts = [[SERVED]]
    s = Scraper(
        ProxyTemplate("http://u-{session}:p@gate.example.com:7000"),
        Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0)),
        session_factory=lambda proxy, **o: FakeSession(proxy, script=scripts.pop(0), **o),
        relay_factory=FakeRelay,
        resolver_factory=CountingResolver,
        sleep=lambda x: None,
        on_event=events.append,
    )
    list(s.run(["a"]))
    assert s.stats.summary()["link_outcomes"] == {"challenge": 1, "held": 1}
    assert {"event": "link_challenge", "length": 12} in events


def test_a_summary_without_link_outcomes_has_no_such_key():
    from serpmaven.scraper import Stats

    assert "link_outcomes" not in Stats().summary()


def test_the_summary_reads_live_outcomes_under_the_resolver_lock():
    import threading

    from serpmaven.scraper import Stats

    class Live:
        bytes = 0
        resolved, failed = 4, 1
        outcomes = {"held": 1}

        def __init__(self):
            self.lock = threading.Lock()
            self.held_during_copy = None

        def hosts(self):
            return {}

    live = Live()

    class Watching:
        data = {"held": 2, "ping_empty": 1}

        def keys(self):
            live.held_during_copy = live.lock.locked()
            return self.data.keys()

        def __getitem__(self, key):
            return self.data[key]

    live.outcomes = Watching()
    stats = Stats(links_resolved=2, link_outcomes={"held": 1})
    stats._links = live
    summary = stats.summary()
    assert summary["link_outcomes"] == {"ping_empty": 1, "held": 3}
    # The open resolver's counts are in the same summary as its outcomes.
    assert (summary["links_resolved"], summary["links_failed"]) == (6, 1)
    assert live.held_during_copy is True


def _page(titles, related=8, overview=""):
    """A results page with these organic titles and this many related searches."""
    page = pages.results_page(ai_overview=overview)
    organic = "".join(
        f'<div class="MjjYud"><div class="tF2Cxc"><a href="https://site{n}.example/"><h3>{t}</h3>'
        "</a></div></div>"
        for n, t in enumerate(titles)
    )
    links = "".join(
        f'<a class="ngTNl" href="/search?q=related+{n}">related {n}</a>' for n in range(related)
    )
    start, end = page.index('<div id="bres">'), page.index("</div>", page.index('<div id="bres">'))
    page = page[:start] + f'<div id="bres">{links}' + page[end:]
    rso = page.index(">", page.index('id="rso"')) + 1
    return page[:rso] + organic + page[rso:]


class RefillSession(FakeSession):
    """A session whose Web results are scripted: a page, None or an exception."""

    web = _page(["Pizza in New York from the web"])

    def web_results(self, query, page=1):
        self.__dict__.setdefault("asked", []).append((query, page))
        self._spend(PAGE_BYTES, GOOGLE_HOST)
        if isinstance(self.web, Exception):
            raise self.web
        return self.web and Fetched(SEARCH, 200, self.web, timings={"http": 0.5})

    def follow_web_results(self, query, page, web):
        self.__dict__.setdefault("followed", []).append((query, page, web.html))


def _refill_run(script, queries, web=RefillSession.web, events=None, **settings):
    cls = type("Session", (RefillSession,), {"web": web})
    s = scraper(
        [[Fetched(SEARCH, 200, page) for page in script]],
        Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0), **settings),
        cls=cls,
        events=events,
    )
    records = list(s.run(queries))
    return s, records, getattr(FakeSession.opened[0], "asked", [])


THIN = _page(["Pizza in New York"], related=3, overview=pages.ai_overview_block())
FULL = _page(["Pizza in New York"])


def _first(record):
    return record["organic_results"][0]["title"]


def test_a_thin_page_takes_its_organic_results_from_the_web_results():
    s, records, asked = _refill_run([THIN], ["pizza new york"])
    assert asked == [("pizza new york", 1)]
    assert _first(records[0]) == "Pizza in New York from the web"
    assert records[0]["ai_overview"]["text"] == pages.AI_ANSWER
    assert len(records[0]["related_searches"]) == 3
    meta = records[0]["search_metadata"]
    assert meta["organic_from"] == "web_results" and meta["timings"]["web_results"] == 0.5
    assert records[0]["exit"]["bytes"] == 2 * PAGE_BYTES
    assert s.stats.summary()["pages_refilled"] == 1 and s.stats.pages_served == 1


def test_a_full_page_keeps_its_own_results_until_the_exit_shows_thin_ones():
    queries = [f"pizza new york {n}" for n in range(4)]
    _, records, asked = _refill_run([FULL, THIN, THIN, FULL], queries)
    assert [q for q, _ in asked] == queries[1:]
    assert "organic_from" not in records[0]["search_metadata"]


@pytest.mark.parametrize("options", [{"web_refill": False}, {"lean": True}])
def test_web_results_are_not_asked_when_turned_off_or_already_shown(options):
    _, records, asked = _refill_run([THIN], ["pizza new york"], **options)
    assert asked == [] and _first(records[0]) == "Pizza in New York"


@pytest.mark.parametrize(
    "web", [None, RuntimeError("browser gone"), _page(["Knitting", "Chess", "Tax law"] * 6)]
)
def test_a_page_keeps_its_results_when_the_web_results_do_not_help(web):
    events = []
    s, records, _ = _refill_run([THIN], ["pizza new york"], web=web, events=events)
    assert _first(records[0]) == "Pizza in New York" and s.stats.pages_refilled == 0
    assert "organic_from" not in records[0]["search_metadata"]
    assert not hasattr(FakeSession.opened[0], "followed")
    failed = [e for e in events if e["event"] == "web_results_failed"]
    assert len(failed) == isinstance(web, Exception)


def test_later_pages_follow_the_first_page_and_repeat_nothing():
    _, records, asked = _refill_run([THIN, FULL], ["pizza new york"], pages=2)
    assert asked == [("pizza new york", 1), ("pizza new york", 2)]
    # The second page's Web results are the first's again here, so none is new.
    assert records[1]["search_metadata"]["repeats_dropped"] > 0
    _, _, asked = _refill_run([FULL, THIN], ["pizza new york"], pages=2)
    assert asked == []


def test_save_html_keeps_the_web_results_page_too(tmp_path):
    _, records, _ = _refill_run([THIN], ["pizza new york"], save_html=str(tmp_path))
    meta = records[0]["search_metadata"]
    assert meta["raw_html_file"].endswith("_p1.html.gz")
    assert meta["web_results_html_file"].endswith("_p1_web.html.gz")
    assert len(list(tmp_path.iterdir())) == 2


def test_the_next_query_decides_for_itself():
    _, _, asked = _refill_run([THIN, FULL, FULL, FULL], ["pizza new york", "pizza rome"], pages=2)
    assert asked == [("pizza new york", 1), ("pizza new york", 2)]


def test_links_are_looked_up_in_the_page_the_results_came_from(monkeypatch):
    looked_up = []
    monkeypatch.setattr(
        "serpmaven.scraper._fill_links",
        lambda resolver, record, html, *rest: looked_up.append(html),
    )
    monkeypatch.setattr(Scraper, "_links", lambda self: object())
    _refill_run([THIN], ["pizza new york"])
    assert looked_up == [RefillSession.web]


@pytest.mark.parametrize("signed_out, asked_pages", [(True, [1, 2, 3]), (False, [1, 2, 3, 4])])
def test_a_signed_in_profile_has_every_later_page_refilled(monkeypatch, signed_out, asked_pages):
    monkeypatch.setattr(RefillSession, "signed_out", signed_out, raising=False)
    _, _, asked = _refill_run([THIN] * 4, ["pizza new york"], pages=4)
    assert [page for _, page in asked] == asked_pages


def test_a_refilled_page_dropped_as_poisoned_is_not_counted(monkeypatch):
    verdicts = iter([False, True])
    monkeypatch.setattr(Scraper, "_poisoned", lambda *_: next(verdicts))
    s, records, _ = _refill_run([THIN, THIN], ["pizza new york"], pages=2)
    assert records[1]["search_metadata"]["status"] == "Error"
    assert (s.stats.pages_served, s.stats.pages_refilled, s.stats.exits_poisoned) == (1, 1, 1)


def test_a_run_without_the_refill_says_so_in_its_search_parameters():
    _, on, _ = _refill_run([THIN], ["pizza new york"])
    _, off, _ = _refill_run([THIN], ["pizza new york"], web_refill=False)
    assert "web_refill" not in on[0]["search_parameters"]
    assert off[0]["search_parameters"]["web_refill"] == "off"
    assert "web_refill" not in filter_params(Settings(lean=True, web_refill=False))


def test_a_query_whose_page_has_no_next_link_goes_on_from_its_web_results():
    class Session(RefillSession):
        def next_page(self):
            return Fetched(
                SEARCH, 200, _page(["Pizza in New York, page 2"]), timings={"http": 0.5}, web=True
            )

    thin = THIN.replace('id="pnnext"', 'id="other"')
    settings = Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0), pages=2)
    s = scraper([[Fetched(SEARCH, 200, thin)]], settings, cls=Session)
    first, second = s.run(["pizza new york"])
    # The record says there is more, so --resume and the cache do not take page 1 for the last.
    assert "start=10" in first["pagination"]["next"]
    assert _first(second) == "Pizza in New York, page 2"
    assert second["search_metadata"]["organic_from"] == "web_results"
    assert "web_results" not in second["search_metadata"]["timings"]
    # Page 2 is the Web results already: they are not asked for again.
    assert FakeSession.opened[0].asked == [("pizza new york", 1)]
    assert FakeSession.opened[0].followed == [("pizza new york", 1, Session.web)]
    assert s.stats.pages_refilled == 2


def test_a_next_page_that_did_not_load_is_a_failed_record_and_keeps_the_exit():
    class Session(RefillSession):
        def next_page(self):
            return Fetched("", 0, "", web=True, error="did not load")

    settings = Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0), pages=3)
    s = scraper([[Fetched(SEARCH, 200, THIN)] * 2], settings, cls=Session)
    records = list(s.run(["pizza new york", "pizza new york 2"]))
    status = [r["search_metadata"]["status"] for r in records]
    assert status == ["Success", "Error"] * 2
    assert "did not load" in str(records[1])
    assert len(FakeSession.opened) == 1 and s.stats.pages_served == 2


def test_a_spare_exit_refills_its_pages_too():
    cls = type("Session", (RefillSession,), {})
    script = [[Fetched(SEARCH, 200, THIN)] for _ in range(2)]
    s = scraper(script, spare_settings(max_queries_per_exit=1), cls=cls)
    records = list(s.run(["pizza new york", "pizza new york 2"]))
    assert [_first(r) for r in records] == ["Pizza in New York from the web"] * 2
    assert [x.followed[0][:2] for x in FakeSession.opened] == [
        ("pizza new york", 1),
        ("pizza new york 2", 1),
    ]


def test_a_page_keeps_its_own_next_link():
    web = RefillSession.web.replace("start=10", "start=10&amp;udm=14")
    _, records, _ = _refill_run([THIN], ["pizza new york"], web=web)
    assert "udm" not in records[0]["pagination"]["next"]


FAST = {"gap_seconds": (0, 0), "dwell_seconds": (0, 0)}


def _opened(monkeypatch):
    """Every page `deep` opens, without opening it."""
    opened = []

    def read_page(url, proxy_url, pins):
        opened.append(url)
        return {"page_text": "text of " + url}

    monkeypatch.setattr("serpmaven.reading.read_page", read_page)
    monkeypatch.setattr(_GatedResolver, "proxy_url", "http://127.0.0.1:1", raising=False)
    monkeypatch.setattr(_GatedResolver, "pins", {}, raising=False)
    return opened


def test_deep_adds_the_text_of_the_first_results_once_their_links_are_in(monkeypatch):
    opened = _opened(monkeypatch)
    s = _gated([[SERVED, SERVED, SERVED]], Settings(**FAST, links=1, deep=3))
    try:
        pending = s.start_search("a")
        assert opened == []  # the third link is not in yet
        _GatedResolver.gate.set()
        assert pending.wait(5)
        record = pending.snapshot()[0]
        assert _GatedResolver.asked == [[1, 2, 3]]  # deep asks for the links it opens
        assert sorted(opened) == sorted(r["link"] for r in record["organic_results"][:3])
        assert all(r["page_text"] == "text of " + r["link"] for r in record["organic_results"][:3])
        assert "pages" in record["search_metadata"]["timings"]
        assert record["search_parameters"]["deep"] == 3

        opened.clear()
        plain = s.search("b", deep=0)[0]  # a call's own number wins
        assert opened == [] and "deep" not in plain["search_parameters"]
        assert s.search("c", deep=1)[0]["search_parameters"]["deep"] == 1 and len(opened) == 1
    finally:
        _GatedResolver.gate.set()
        s.close()


def test_a_page_reader_that_breaks_is_an_event_and_the_record_is_still_served(monkeypatch):
    def broken(*_args):
        raise RuntimeError("no threads left")

    monkeypatch.setattr("serpmaven.pending.read_pages", broken)
    s = _gated([[SERVED]], Settings(**FAST, deep=1))
    events = []
    s._emit = events.append
    _GatedResolver.gate.set()
    record = next(iter(s.run(["a"])))
    assert record["search_metadata"]["status"] == "Success"
    assert [e["step"] for e in events if e["event"] == "link_lookup_failed"] == ["pages"]


@pytest.mark.parametrize("off", [{"resolve_links": False}, {"use_relay": False}])
def test_deep_is_refused_where_it_could_open_nothing(off):
    with pytest.raises(ValueError, match="relay"):
        Settings(deep=1, **off)
    with pytest.raises(ValueError, match="between 0 and"):
        Settings(deep=11)
    s = _gated([[SERVED]], Settings(**FAST, **off))
    with pytest.raises(ValueError, match="relay"):
        s.start_search("a", deep=1)
