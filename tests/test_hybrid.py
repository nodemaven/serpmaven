"""The hybrid: results pages over HTTP between the browser's checks, with a fake
browser and a fake HTTP client."""

import json
import os
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pages

from serpmaven import hybrid, quality
from serpmaven.browser import Fetched, more_results_page, more_results_url, results_from
from serpmaven.classify import classify
from serpmaven.hybrid import Headers, HybridSession, LinkClient
from serpmaven.parse import parse_serp
from serpmaven.scraper import Scraper, Settings

SEARCH = "https://www.google.com/search?q=x"
SERVED = Fetched(SEARCH, 200, pages.results_page())
REQUEST = {
    "headers": [
        (":method", "GET"),
        (":authority", "www.google.com"),
        ("sec-ch-ua", '"Chromium";v="151"'),
        ("user-agent", "Mozilla/5.0 Chrome/151"),
        ("cookie", "OLD=1"),
        ("accept-language", "en-US,en;q=0.9"),
    ],
    "response": [],
}


class Response:
    def __init__(self, html, status=200, url=SEARCH, set_cookie=(), headers=()):
        self.text, self.status_code, self.url = html, status, url
        self.headers = Cookies(set_cookie)
        self.headers.update(headers)


class Cookies(dict):
    def __init__(self, values):
        super().__init__()
        self.values_ = list(values)

    def get_list(self, name):
        return list(self.values_) if name == "set-cookie" else []


class Client:
    def __init__(self, script):
        self.script, self.sent = list(script), []

    def get(self, url, headers, **options):
        self.sent.append((url, headers))
        self.options = options
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        pass


class Inner:
    name = "patchright"
    hl, gl = "en", None
    profile_dir = "profile"

    def __init__(self, script=()):
        self.script = list(script)
        self.searched, self.pushed, self.opened, self.more = [], [], [], []
        self.netlog = None
        self.netlogs = []
        self.cookie = "SID=browser"
        self.cookie_after_search = None

    def __enter__(self):
        self.netlogs.append(self.netlog)
        return self

    def resume(self):
        self.netlogs.append(self.netlog)

    def suspend(self):
        return self.profile_dir

    def close(self):
        pass

    def search(self, query, **locale):
        self.searched.append(query)
        # Passing Google's check leaves the browser with new cookies.
        self.cookie = self.cookie_after_search or self.cookie
        return self.script.pop(0) if self.script else SERVED

    def open_results(self, query, start=0):
        self.opened.append((query, start))
        return SERVED

    def next_page(self):
        return SERVED

    def more_results(self, start):
        self.more.append(start)
        return SERVED

    def google_cookies(self):
        return self.cookie

    def set_google_cookies(self, header, deleted=()):
        self.pushed.append(header)


def session(client, headers=None, inner=None, opened=True):
    """A hybrid session; with `opened`, as if the browser had already been
    served on its exit, which the HTTP side waits for."""
    if headers is None:
        headers = Headers()
        headers.request = REQUEST
    s = HybridSession(inner or Inner(), "http://127.0.0.1:1", headers)
    s._http = client
    s.__enter__()
    s._opened_served = opened
    return s, headers


def test_replay_headers_keep_chromiums_order_and_swap_the_cookie():
    out = hybrid.replay_headers(REQUEST, "NEW=2")
    assert [n for n, _ in out] == ["sec-ch-ua", "user-agent", "cookie", "accept-language"]
    assert dict(out)["cookie"] == "NEW=2"


def test_replay_headers_leave_out_the_browsers_compression_dictionaries():
    request = {
        "headers": [
            (":method", "GET"),
            ("accept-encoding", "gzip, deflate, br, zstd, dcb, dcz"),
            ("available-dictionary", ":pZGm1Av0IEBKARczz7exkNYsZb8LzaMrV7J32a2fFG4=:"),
            ("dictionary-id", '"d1"'),
            ("user-agent", "Mozilla/5.0 Chrome/156"),
        ],
        "response": [],
    }
    out = hybrid.replay_headers(request, "A=1")
    assert [n for n, _ in out] == ["accept-encoding", "user-agent", "cookie"]
    assert dict(out)["accept-encoding"] == "gzip, deflate, br, zstd"
    # Without dictionaries the value is left exactly as Chromium sent it.
    plain = {"headers": [("accept-encoding", "gzip, deflate, br, zstd")], "response": []}
    assert hybrid.replay_headers(plain, "")[0] == ("accept-encoding", "gzip, deflate, br, zstd")


def test_fold_cookies_updates_adds_and_drops():
    cookie = hybrid.fold_cookies("A=1; B=2", ["A=9; Path=/", "C=3", "B=x; Max-Age=0"])
    assert cookie == "A=9; C=3"


def test_read_netlog_finds_the_search_request_and_its_response(tmp_path):
    types = {"HTTP2_SESSION_SEND_HEADERS": 1, "HTTP2_SESSION_RECV_HEADERS": 2}
    log = {
        "constants": {"logEventTypes": types},
        "events": [
            {
                "type": 1,
                "source": {"id": 7},
                "params": {
                    "stream_id": 1,
                    "headers": [
                        ":authority: www.google.com",
                        ":path: /search?q=a",
                        "user-agent: UA",
                        "cookie: S=1",
                    ],
                },
            },
            {
                "type": 1,
                "source": {"id": 7},
                "params": {
                    "stream_id": 3,
                    "headers": [":authority: www.google.com", ":path: /complete/search?q=a"],
                },
            },
            {
                "type": 2,
                "source": {"id": 7},
                "params": {"stream_id": 1, "headers": [":status: 200", "set-cookie: N=2"]},
            },
        ],
    }
    path = tmp_path / "netlog.json"
    # Chromium leaves the file open-ended when it is cut short.
    cut = json.dumps(log)[:-2] + ",\n"
    for text in (cut, cut + '{"type": 1, "sour'):  # or in the middle of an event
        path.write_text(text)
        found = hybrid.read_netlog(str(path))
        assert len(found) == 1
        assert ("user-agent", "UA") in found[0]["headers"]
        assert ("set-cookie", "N=2") in found[0]["response"]


def test_an_exits_first_query_goes_through_the_browser():
    client = Client([Response(SERVED.html)])
    s, _ = session(client, opened=False)
    s.search("a b")
    s.search("c d")
    assert s.inner.searched == ["a b"] and len(client.sent) == 1


def test_without_headers_every_query_goes_through_the_browser():
    client = Client([])
    s, _ = session(client, headers=Headers())
    s.search("q")
    assert client.sent == [] and s.inner.searched == ["q"]


def test_served_pages_come_over_http_with_the_browsers_cookies():
    client = Client([Response(SERVED.html, set_cookie=["NID=2"])] * 2)
    s, _ = session(client)
    first = s.search("best running shoes")
    s.search("best trail shoes")
    assert first.timings["http"] >= 0 and s.inner.searched == []
    assert dict(client.sent[0][1])["cookie"] == "SID=browser"
    assert dict(client.sent[1][1])["cookie"] == "SID=browser; NID=2"


def test_a_check_goes_to_the_browser_with_the_http_cookies_and_back():
    client = Client(
        [
            Response(SERVED.html, set_cookie=["NID=2"]),
            Response(pages.NO_JS_PAGE),
            Response(SERVED.html),
        ]
    )
    s, _ = session(client)
    s.inner.cookie_after_search = "SID=fresh"
    s.search("a b")
    passed = s.search("c d")
    assert s.inner.searched == ["c d"] and passed is SERVED
    assert s.inner.pushed == ["SID=browser; NID=2"]
    s.search("e f")
    assert dict(client.sent[-1][1])["cookie"] == "SID=fresh"


def test_no_results_is_an_answer_but_an_empty_ordinary_page_is_not():
    empty_ok = '<html><body><div id="search"><div id="rso"></div></div></body></html>'
    client = Client([Response(pages.NO_RESULTS_PAGE), Response(empty_ok)])
    s, _ = session(client)
    assert s.search("zzqx nothing").timings.get("http") is not None
    s.search("a b")
    assert s.inner.searched == ["a b"]


def test_short_series_twice_turn_the_exit_to_the_browser():
    client = Client([Response(pages.NO_JS_PAGE), Response(pages.NO_JS_PAGE)])
    s, headers = session(client)
    s.search("a")
    s.search("b")
    s.search("c")
    assert len(client.sent) == 2 and s.inner.searched == ["a", "b", "c"]
    assert headers.streak == 1 and not headers.disabled


def test_refusals_the_browser_gets_past_turn_the_exit_to_the_browser():
    # Google refuses the HTTP side while the browser on the same exit is
    # served: asking over HTTP again would only collect more refusals.
    client = Client([Response(pages.SORRY_PAGE, 429, pages.SORRY_URL)] * 3)
    s, headers = session(client)
    for q in "abc":
        s.search(q)
    assert len(client.sent) == 2 and s.inner.searched == ["a", "b", "c"]
    assert headers.streak == 1


def test_three_exits_in_a_row_stepping_back_turn_the_run_to_the_browser():
    headers = Headers()
    assert [headers.stepped_back() for _ in range(3)] == [False, False, True]
    headers = Headers()
    headers.stepped_back(), headers.stepped_back()
    headers.worked()
    assert headers.stepped_back() is False


def test_next_page_follows_an_http_page_over_http():
    client = Client([Response(SERVED.html)] * 2)
    s, _ = session(client)
    s.search("a b")
    s.next_page()
    assert client.sent[1][0].endswith("&start=10")


def test_next_page_is_none_when_google_has_no_further_page():
    client = Client([Response(SERVED.html.replace('id="pnnext"', 'id="other"'))])
    s, _ = session(client)
    s.search("a b")
    assert s.next_page() is None


def third_page(*answers, **options):
    """A session on page 3 of "a b" over HTTP, and the answers to what follows."""
    client = Client([Response(SERVED.html)] * 3 + list(map(Response, answers)))
    s, _ = session(client, **options)
    s.search("a b")
    s.next_page(), s.next_page()
    return s, client


def test_pages_past_the_sign_in_page_come_from_the_more_results_loader():
    s, client = third_page(pages.MORE_RESULTS, pages.MORE_RESULTS, pages.NO_MORE_RESULTS)
    assert "asearch" not in client.sent[2][0]
    fourth, fifth = s.next_page(), s.next_page()
    assert "start=30&" in client.sent[3][0] and "asearch=arc" in client.sent[3][0]
    assert "start=40&" in client.sent[4][0] and "asearch=arc" in client.sent[4][0]
    # The record names the results page, not the loader's request.
    assert "start=30" in fourth.url and "asearch" not in fourth.url
    parsed = parse_serp(fourth.html)
    assert [r["title"] for r in parsed["organic_results"]] == ["Deep result 1", "Deep result 2"]
    # Not the last page as far as it says: the cache and --resume go by this.
    assert "start=40" in parsed["pagination"]["next"]
    assert classify(fifth.url, fifth.html, fifth.status).served
    assert s.next_page() is None and s.inner.opened == []


def test_the_loader_keeps_the_links_parameters_but_the_web_filter():
    link = "/search?q=a+b&hl=de&tbs=qdr:w&udm=14&ei=ID&start=30&sstk=T"
    sent = parse_qs(urlsplit(more_results_url(link, 40)).query)
    kept = {"q": ["a b"], "hl": ["de"], "tbs": ["qdr:w"], "ei": ["ID"], "start": ["40"]}
    assert kept.items() <= sent.items() and "udm" not in sent
    assert sent["async"][0].startswith("arc_id:srp_ID_140,")
    # Nor does the address in the record claim the filter.
    assert "udm" not in parse_qs(urlsplit(results_from(link, 40)).query)


def test_a_refused_loader_goes_to_the_browser_on_this_query():
    s, _ = third_page(pages.MORE_RESULTS_REFUSED)
    assert s.next_page() is SERVED
    assert s.inner.opened == [("a b", 20)] and s.inner.more == [30]


def test_an_empty_refusal_is_not_the_end_of_the_results():
    s, client = third_page()
    client.script.append(Response("", status=403))
    assert s.next_page() is SERVED and s.inner.more == [30]
    for body in ("", pages.NO_MORE_RESULTS):
        assert more_results_page(body, 403, "/search?q=a", 30) == body
    assert more_results_page(pages.NO_MORE_RESULTS, 200, "/search?q=a", 30) is None


def test_a_browser_refused_on_the_way_to_the_loader_says_so():
    s, _ = third_page(pages.MORE_RESULTS_REFUSED)
    refused = Fetched(pages.SORRY_URL, 429, pages.SORRY_PAGE)
    s.inner.open_results = lambda query, start: refused
    assert s.next_page() is refused and s.inner.more == []


def test_a_sign_in_page_over_http_is_returned_without_asking_the_browser():
    inner = Inner()
    inner.signed_out = False  # Google's own page 4 is asked, as for a profile
    s, _ = third_page(pages.SIGN_IN_PAGE, inner=inner)
    fourth = s.next_page()
    assert fourth.html == pages.SIGN_IN_PAGE
    assert inner.opened == [] and inner.more == []


def test_a_signed_in_profile_keeps_googles_own_next_pages():
    inner = Inner()
    inner.signed_out = False
    s, client = third_page(SERVED.html, inner=inner)
    s.next_page()
    assert client.sent[3][0].endswith("&start=30")


def test_one_session_records_a_netlog_and_reads_it_on_suspend(monkeypatch):
    headers = Headers()
    monkeypatch.setattr(hybrid, "read_netlog", lambda path, **kw: [REQUEST])
    s, _ = session(Client([]), headers=headers)
    other, _ = session(Client([]), headers=headers)
    assert s.inner.netlogs[0] and other.inner.netlogs == [None]
    assert not s.needs_restart()
    s.search("q")
    assert s.needs_restart()
    s.suspend()
    s.resume()
    assert headers.request is REQUEST and s.inner.netlogs[-1] is None
    assert not s.needs_restart()


def test_poisoned_needs_a_streak_of_unrelated_pages():
    junk = ["Under Armour Official Store", "UNDER Definition & Meaning", "Apple"]
    assert quality.unrelated("symptoms of strep throat", junk) is True
    assert quality.unrelated("symptoms of strep throat", ["Strep throat - Symptoms"] * 3) is False
    assert quality.unrelated("costco", junk) is None


def test_a_query_word_matches_a_title_word_split_by_a_slash_hyphen_or_dot():
    titles = ["How to Use Redis Pub/Sub in Java", "Redis Pub/Sub vs Streams", "Pub/Sub basics"]
    assert quality.unrelated("learn redis pubsub", titles) is False
    # Two of three words are needed, and one of them only matches joined up.
    assert quality.relevance("nodejs streams tips", ["Node.js Streams explained"]) == 1.0
    assert quality.relevance("email marketing tips", ["E-mail tips"]) == 1.0
    # A joined query term finds its closed-up form, for each of its words.
    assert quality.relevance("learn pub/sub", ["PubSub basics"]) == 1.0
    # Each part is stemmed on its own, so a part is never cut off whole.
    assert quality.relevance("foo/ing bar baz", ["foo stuff"]) == 0.0
    # Closing up a joiner does not glue separate words together, nor two numbers.
    assert quality.relevance("redissub", ["Redis Sub notes"]) == 0.0
    assert quality.relevance("1235 cars sold", ["1.235 sold in total"]) == 0.0


def test_hl_and_gl_of_one_query_go_into_its_http_url():
    client = Client([Response(SERVED.html)] * 2)
    s, _ = session(client)
    s.search("a b", hl="de", gl="at")
    s.search("c d")
    assert "hl=de" in client.sent[0][0] and "gl=at" in client.sent[0][0]
    assert "hl=en" in client.sent[1][0] and "gl=" not in client.sent[1][0]


def test_the_browsers_location_and_filters_go_into_the_http_url():
    client = Client([Response(SERVED.html)])
    inner = Inner()
    inner.params = {"uule": "w+CAIQICIFQXVzdGlu", "tbs": "qdr:w"}
    s, _ = session(client, inner=inner)
    s.search("a b")
    assert "&uule=w+CAIQICIFQXVzdGlu&tbs=qdr:w" in client.sent[0][0]


def test_curl_presents_the_newest_chrome_it_can_that_is_not_newer_than_the_browser(monkeypatch):
    import enum
    import sys
    import types

    targets = {"a": "chrome146", "b": "chrome150", "c": "chrome152", "d": "edge99"}
    Browser = enum.Enum("Browser", targets)
    fake = types.ModuleType("curl_cffi.requests")
    fake.BrowserType = Browser
    monkeypatch.setitem(sys.modules, "curl_cffi.requests", fake)

    def request(ua):
        return {"headers": [("user-agent", ua)]}

    assert hybrid.impersonate_for(request("Mozilla/5.0 Chrome/151.0.7922.34")) == "chrome150"
    assert hybrid.impersonate_for(request("Mozilla/5.0 Chrome/156.0.8078.4")) == "chrome152"
    assert hybrid.impersonate_for(request("Mozilla/5.0 Chrome/140.0.1.1")) == "chrome146"
    assert hybrid.impersonate_for(None) == hybrid.IMPERSONATE


def test_any_past_expiry_deletes_a_cookie_and_is_reported():
    deleted = set()
    cookie = hybrid.fold_cookies(
        "A=1; B=2; C=3",
        ["A=x; Expires=Wed, 21 Oct 2015 07:28:00 GMT", "B=y; Max-Age=-1", "C=4; Path=/"],
        deleted,
    )
    assert cookie == "C=4" and deleted == {"A", "B"}


def test_cookies_deleted_over_http_leave_the_browser_on_the_next_check():
    client = Client(
        [Response(SERVED.html, set_cookie=["OLD=x; Max-Age=0"]), Response(pages.NO_JS_PAGE)]
    )
    inner = Inner()
    calls = []
    inner.set_google_cookies = lambda header, deleted=(): calls.append((header, deleted))
    s, _ = session(client, inner=inner)
    s.search("a b")
    s.search("c d")
    assert calls == [("SID=browser", ("OLD",))]


def test_a_failed_launch_releases_the_netlog_capture():
    headers = Headers()

    class Broken(Inner):
        def __enter__(self):
            raise RuntimeError("no browser")

    s = HybridSession(Broken(), "http://127.0.0.1:1", headers)
    try:
        s.__enter__()
    except RuntimeError:
        pass
    assert headers.claim_capture() is True


def test_a_query_word_must_start_a_title_word():
    assert quality.relevance("cat", ["Education policy"]) == 0.0
    assert quality.relevance("cat", ["Cat toys for kittens"]) == 1.0


def test_a_long_series_clears_the_runs_streak_before_it_ends():
    headers = Headers()
    headers.request = REQUEST
    headers.stepped_back(), headers.stepped_back()
    client = Client([Response(SERVED.html)] * hybrid.GOOD_SERIES)
    s, _ = session(client, headers=headers)
    for i in range(hybrid.GOOD_SERIES):
        s.search(f"query {i}")
    assert headers.streak == 0


def test_a_cookie_set_again_after_its_deletion_is_not_reported_deleted():
    deleted = set()
    cookie = hybrid.fold_cookies("A=1", ["A=x; Max-Age=0"], deleted)
    cookie = hybrid.fold_cookies(cookie, ["A=2; Path=/"], deleted)
    assert cookie == "A=2" and deleted == set()


def test_the_next_page_of_an_http_page_opens_that_query_when_http_is_off():
    client = Client([Response(SERVED.html)])
    s, headers = session(client)
    s.search("a b")
    headers.disabled = True  # another worker turned the run to the browser
    s.next_page()
    assert s.inner.opened == [("a b", 10)]


def test_response_header_names_are_reported_once_a_side_without_values(monkeypatch):
    answered = dict(
        REQUEST,
        response=[
            (":status", "200"),
            ("set-cookie", "NID=secret"),
            ("Secure-Session-Registration", "(ES256);path=x"),
        ],
    )
    redirect = dict(REQUEST, response=[(":status", "302"), ("location", "/search?q=x")])
    monkeypatch.setattr(hybrid, "read_netlog", lambda path, **kw: [redirect, answered])
    events = []
    headers = Headers()
    inner = Inner()
    s = HybridSession(inner, "http://127.0.0.1:1", headers, events.append)
    over_http = {"Content-Type": "text/html; charset=UTF-8", "X-Frame-Options": "SAMEORIGIN"}
    s._http = Client(
        [
            Response(pages.results_page(), headers=over_http),
            Response(pages.results_page(), headers=over_http),
        ]
    )
    s.__enter__()
    s._opened_served = True
    s.search("q")  # the browser's, recorded
    s.suspend()
    s.resume()
    s.search("q2")
    s.search("q3")
    reported = [e for e in events if e["event"] == "search_response_headers"]
    assert [e["side"] for e in reported] == ["browser", "http"]
    browser = reported[0]
    assert browser["names"] == ["secure-session-registration", "set-cookie"]
    assert browser["session_binding"] is True
    dumped = json.dumps(reported)
    assert "secret" not in dumped and "ES256" not in dumped and "SAMEORIGIN" not in dumped
    assert reported[1]["names"] == ["content-type", "x-frame-options"]
    assert reported[1]["session_binding"] is False


def test_only_one_worker_reports_the_http_header_names():
    headers = Headers()
    assert headers.claim_http_names() and not headers.claim_http_names()


def test_the_first_pages_links_are_asked_before_the_browser_closes(monkeypatch):
    reads = []
    monkeypatch.setattr(hybrid, "read_netlog", lambda path, **kw: reads.append(path) or [REQUEST])
    s, headers = session(Client([]), headers=Headers(), opened=False)
    events = []
    s._emit = events.append
    s.search("q")
    assert s.link_client()._cookie == "SID=browser" and headers.request is REQUEST
    # The browser still restarts to stop recording; the log is not read or reported again.
    assert s.needs_restart()
    s.suspend()
    assert len(reads) == 1 and not os.path.exists(reads[0])
    assert [e["event"] for e in events].count("hybrid_headers") == 1
    s.resume()
    assert s.inner.netlogs[-1] is None and not s.needs_restart()


def test_a_netlog_not_readable_yet_is_read_at_the_next_page_or_on_close(monkeypatch):
    answers = [ValueError("cut"), [], [REQUEST]]

    def read(path, **kw):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(hybrid, "read_netlog", read)
    s, headers = session(Client([]), headers=Headers(), opened=False)
    events = []
    s._emit = events.append
    s.search("q")
    s.next_page()
    assert s.link_client() is None and events == []
    s.suspend()
    assert headers.request is REQUEST and answers == []


def test_a_netlog_without_a_request_is_not_recorded_again(monkeypatch):
    headers = Headers()
    monkeypatch.setattr(hybrid, "read_netlog", lambda path, **kw: [])
    s, _ = session(Client([]), headers=headers)
    s.search("q")
    s.suspend()
    s.resume()
    assert s.inner.netlogs[-1] is None and not s.needs_restart()


def test_a_page_with_only_places_is_served_over_http():
    html = pages.results_page(local=pages.local_pack_block()).replace('id="rso"', 'id="none"')
    client = Client([Response(html)])
    s, _ = session(client)
    fetched = s.search("pizza near me")
    assert fetched.timings.get("http") is not None and s.inner.searched == []


def test_links_of_an_http_page_are_asked_on_its_exit_with_its_cookies():
    client = Client([Response(SERVED.html, set_cookie=["NID=2"])])
    s, _ = session(client)
    s.search("best running shoes")
    links = s.link_client()
    assert links._proxy_url == "http://127.0.0.1:1"  # the page's own proxy IP
    asked = Client([Response("<html></html>", status=302)])
    links._http = asked
    links.get("/url?sa=t&url=AAA")
    url, headers = asked.sent[0]
    assert url == "https://www.google.com/url?sa=t&url=AAA"
    assert dict(headers)["cookie"] == "SID=browser; NID=2"
    assert dict(headers)["referer"] == "https://www.google.com/"
    assert asked.options == {"allow_redirects": False, "timeout": hybrid.TIMEOUT}


def test_a_page_the_browser_rendered_is_asked_with_the_browsers_cookies():
    s, _ = session(Client([]), opened=False)
    s.search("a b")  # an exit's first query goes through the browser
    assert s.link_client()._cookie == "SID=browser"


def test_with_pages_over_http_off_every_page_is_the_browsers_but_links_are_still_resolved():
    client = Client([Response(SERVED.html)])
    headers = Headers()
    headers.request = REQUEST
    s = HybridSession(Inner(), "http://127.0.0.1:1", headers, pages_over_http=False)
    s._http = client
    s.__enter__()
    s._opened_served = True
    s.search("best running shoes")
    s.search("cold brew", hl="de")
    assert client.sent == []
    links = s.link_client()
    assert links is not None and links._proxy_url == "http://127.0.0.1:1"
    asked = Client([Response("<html></html>", status=302)])
    links._http = asked
    assert links.get("/url?sa=t&url=AAA")[0] == 302
    url, headers = asked.sent[0]
    assert url == "https://www.google.com/url?sa=t&url=AAA"
    assert dict(headers)["cookie"] == "SID=browser"


def test_cookie_records_fold_in_deletions_that_emptied_the_header():
    inner = Inner()
    s, _ = session(Client([]), inner=inner)
    s._cookie, s._deleted = "", {"NID"}
    calls = []
    inner.set_google_cookies = lambda header, deleted=(): calls.append((header, deleted))
    inner.google_cookie_records = lambda: ()
    s.google_cookie_records()
    assert calls == [("", ("NID",))] and s._deleted == set()


def test_no_link_client_before_chromiums_headers_are_read():
    s, _ = session(Client([]), headers=Headers())
    s.search("q")  # the fake browser writes no NetLog
    assert s.link_client() is None


def test_link_headers_carry_one_referer_even_if_the_template_had_one():
    request = {"headers": [("accept-language", "en"), ("referer", "https://x.example/")]}
    out = LinkClient("http://127.0.0.1:1", request, "", "https://www.google.com")._headers()
    assert [v for n, v in out if n == "referer"] == ["https://www.google.com/"]


def test_link_headers_say_same_origin_after_the_language():
    request = {
        "headers": [("sec-fetch-site", "none"), ("accept-language", "en"), ("cookie", "X=1")]
    }
    out = LinkClient("http://127.0.0.1:1", request, "Y=2", "https://www.google.com")._headers()
    assert out == [
        ("sec-fetch-site", "same-origin"),
        ("accept-language", "en"),
        ("referer", "https://www.google.com/"),
        ("cookie", "Y=2"),
    ]


def test_a_link_request_never_waits_longer_than_asked():
    s, _ = session(Client([Response(SERVED.html)]))
    s.search("best running shoes")
    links = s.link_client()
    links._http = asked = Client([Response("<html></html>", status=302)] * 2)
    links.get("/url?sa=t&url=AAA", 3.5)
    assert asked.options["timeout"] == 3.5
    links.get("/url?sa=t&url=BBB", hybrid.TIMEOUT + 10)
    assert asked.options["timeout"] == hybrid.TIMEOUT


class Streamed(Response):
    """A response read in chunks; records how far it was read and whether it was closed."""

    def __init__(self, html, chunk=64, sizes=(), **kw):
        super().__init__(html, **kw)
        self.encoding = "utf-8"
        self.body = html.encode("utf-8")
        self.chunk, self.sizes, self.read, self.closed = chunk, list(sizes), 0, False

    def iter_content(self):
        i = 0
        while i < len(self.body):
            size = self.sizes.pop(0) if self.sizes else self.chunk
            self.read = i + size
            yield self.body[i : i + size]
            i += size

    def close(self):
        self.closed = True


TAIL = "<script>" + "x" * 5000 + "</script>"


def test_cut_pages_stop_reading_at_the_footer_and_close_the_stream():
    page = SERVED.html.replace("</body>", '<div id="sfooter">f</div>' + TAIL + "</body>")
    streamed = Streamed(page)
    client = Client([streamed])
    s, _ = session(client)
    s._cut_pages = True
    fetched = s.search("best running shoes")
    assert client.options == {"stream": True}
    assert streamed.closed and streamed.read < len(streamed.body)
    assert 'id="sfooter"' in fetched.html and "x" * 5000 not in fetched.html
    assert s.inner.searched == []  # served over HTTP, parsed from the cut page


def test_a_marker_split_across_chunks_still_stops_the_read():
    page = SERVED.html.replace("</body>", '<div id="sfooter">f</div>' + TAIL + "</body>")
    at = page.encode().find(b'id="sfooter"')
    streamed = Streamed(page, chunk=at + 5)  # the marker straddles chunks 1 and 2
    assert 'id="sfooter"' in hybrid.read_until(streamed, hybrid.FOOTER)
    assert streamed.read < len(streamed.body) and streamed.closed


def test_a_marker_over_three_chunks_with_a_short_middle_one_still_stops_the_read():
    page = SERVED.html.replace("</body>", '<div id="sfooter">f</div>' + TAIL + "</body>")
    at = page.encode().find(b'id="sfooter"')
    streamed = Streamed(page, chunk=4096, sizes=(at + 3, 4))  # marker over chunks 1, 2 and 3
    assert 'id="sfooter"' in hybrid.read_until(streamed, hybrid.FOOTER)
    assert streamed.read < len(streamed.body) and streamed.closed


def test_a_page_without_the_footer_is_read_whole():
    streamed = Streamed("<html>check</html>", chunk=4)
    assert hybrid.read_until(streamed, hybrid.FOOTER) == "<html>check</html>"
    assert streamed.closed


def test_without_cut_pages_the_response_is_read_as_before():
    client = Client([Response(SERVED.html)])
    s, _ = session(client)
    s.search("best running shoes")
    assert client.options == {}


def test_web_results_wait_for_a_page_served_over_http():
    refill = SERVED.html + "<!-- web -->"
    client = Client([Response(SERVED.html), Response(refill, set_cookie=["NID=2"])])
    s, _ = session(client, opened=False)
    s.search("a b", gl="us")
    assert s.web_results("a b") is None and client.sent == []
    s.search("c d", gl="us")
    web = s.web_results("c d")
    query = parse_qs(urlsplit(client.sent[-1][0]).query)
    assert query["udm"] == ["14"] and query["q"] == ["c d"] and query["gl"] == ["us"]
    assert web.html == refill and "NID=2" in s._cookie
    # The page itself is still what "next page" and the links go by.
    assert s._last == ("c d", 1, SERVED.html)


def test_web_results_ask_for_the_page_asked_with_its_filters():
    client = Client([Response(SERVED.html)] * 2)
    inner = Inner()
    inner.params = {"tbs": "qdr:w"}
    s, _ = session(client, inner=inner)
    s.search("a b")
    s.web_results("a b", 2)
    query = parse_qs(urlsplit(client.sent[-1][0]).query)
    assert query["start"] == ["10"] and query["tbs"] == ["qdr:w"] and query["udm"] == ["14"]


def test_refused_web_results_are_not_asked_again_until_a_page_is_served_over_http():
    for bad in (Response(pages.NO_JS_PAGE), RuntimeError("timed out")):
        client = Client([Response(SERVED.html), bad, Response(SERVED.html), Response(SERVED.html)])
        s, _ = session(client)
        events = []
        s._emit = events.append
        s.search("a b")
        assert s.web_results("a b") is None
        assert events[-1]["event"] == "web_results_failed"
        assert s.web_results("a b") is None and len(client.sent) == 2
        assert s.search("c d").timings["http"] >= 0 and s.inner.searched == []
        assert s.web_results("c d") is not None


NO_NEXT = SERVED.html.replace('id="pnnext"', 'id="other"')


def test_a_page_without_a_next_link_is_followed_from_its_web_results():
    answers = [NO_NEXT, *[SERVED.html] * 3, pages.MORE_RESULTS]
    client = Client(list(map(Response, answers)))
    s, _ = session(client)
    s.search("a b")
    s.follow_web_results("a b", 1, s.web_results("a b"))
    second, third, fourth = s.next_page(), s.next_page(), s.next_page()
    assert (second.web, third.web, fourth.web) == (True, True, False)
    asked = [parse_qs(urlsplit(url).query) for url, *_ in client.sent[2:]]
    assert [a["start"] for a in asked] == [["10"], ["20"], ["30"]]
    assert [a.get("udm") for a in asked] == [["14"], ["14"], None] and "asearch" in asked[2]
    assert s.inner.opened == []


def test_a_browser_page_without_a_next_link_is_followed_from_its_web_results():
    client = Client(list(map(Response, [SERVED.html, SERVED.html, SERVED.html])))
    s, _ = session(client)
    s.search("a b")
    s._browser(lambda: SERVED, "c d")
    s.follow_web_results("c d", 1, s.web_results("c d"))
    s.inner.next_page = lambda: None
    assert s.next_page().web and "q=c+d" in client.sent[-1][0]


def test_the_web_results_of_one_query_do_not_continue_another():
    client = Client(list(map(Response, [NO_NEXT, SERVED.html, NO_NEXT])))
    s, _ = session(client)
    s.search("a b")
    s.follow_web_results("a b", 1, s.web_results("a b"))
    s.search("c d")
    assert s.next_page() is None and len(client.sent) == 3


def test_web_results_turned_down_are_not_followed():
    client = Client(list(map(Response, [NO_NEXT, SERVED.html])))
    s, _ = session(client)
    s.search("a b")
    s.web_results("a b")
    assert s.next_page() is None and len(client.sent) == 2


def test_a_query_goes_on_from_its_web_results_only_when_the_scraper_took_them():
    thin = pages.results_page(ai_overview=pages.ai_overview_block())
    thin = thin.replace('id="pnnext"', 'id="other"')
    results = "".join(
        f'<div class="MjjYud"><div class="tF2Cxc"><a href="https://site{n}.example/">'
        f"<h3>{title}</h3></a></div></div>"
        for n, title in enumerate(["Knitting", "Chess", "Tax law"] * 6)
    )
    rso = SERVED.html.index(">", SERVED.html.index('id="rso"')) + 1
    web_page = SERVED.html[:rso] + results + SERVED.html[rso:]
    for query, taken in (("knitting chess tax law", True), ("pizza new york", False)):
        s, _ = session(Client(list(map(Response, [thin, web_page, SERVED.html]))))
        page = s.search(query)
        parsed = {"organic_results": [], "related_searches": [], "pagination": {}}
        identity = SimpleNamespace(session=s, thin=[], web_refilled=False)
        verdict = classify(page.url, page.html, page.status)
        web = Scraper(None, Settings())._refill(identity, query, 1, verdict, parsed)
        assert (web is not None) is taken
        assert 'id="pnnext"' in web_page and (s.next_page() is not None) is taken


def test_the_query_ends_where_its_web_results_do():
    client = Client(list(map(Response, [NO_NEXT, SERVED.html, NO_NEXT])))
    s, _ = session(client)
    s.search("a b")
    s.follow_web_results("a b", 1, s.web_results("a b"))
    assert s.next_page().error is None
    assert s.next_page() is None and len(client.sent) == 3


def test_a_next_page_of_web_results_that_does_not_load_is_an_error_not_the_end():
    for bad in (Response(pages.NO_JS_PAGE), RuntimeError("timed out")):
        s, _ = session(Client([Response(NO_NEXT), Response(SERVED.html), bad]))
        s.search("a b")
        s.follow_web_results("a b", 1, s.web_results("a b"))
        assert s.next_page().error
        assert s.next_page() is None
