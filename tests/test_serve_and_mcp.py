"""The HTTP API and the MCP server, over a fake scraper on the worker thread."""

import io
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from serpmaven.mcp import McpServer, compact
from serpmaven.scraper import ExitsRefused, PendingLinks, Settings, Stats
from serpmaven.server import Archive, Routes, Worker, make_handler


def record(query, page=1, error=None):
    r = {
        "search_metadata": {"status": "Error" if error else "Success"},
        "search_parameters": {"q": query, "page": page},
    }
    if error:
        r["error"] = error
    else:
        r["organic_results"] = [
            {
                "position": 1,
                "title": "T",
                "link": "https://a.example",
                "snippet": "S",
                "displayed_link": "a.example",
            }
        ]
        r["related_questions"] = [{"question": "Q?"}]
        r["related_searches"] = [{"query": "R", "link": "https://www.google.com/search?q=R"}]
    return r


class FakeScraper:
    def __init__(self, refuse=False):
        self.settings = Settings(gap_seconds=(0, 0), dwell_seconds=(0, 0))
        self.stats = Stats()
        self.refuse = refuse
        self.threads, self.calls, self.closed, self.resets = set(), [], False, 0
        self.settle_flags, self.settled = [], 0
        self.locales = []
        self.link_limits = []
        self.top_ups = []
        #: Set to make start_search return records whose links are still pending.
        self.links_gate: threading.Event | None = None

    def start_search(self, query, settle=True, links=None, top_up=False, **locale):
        self.link_limits.append(links)
        self.top_ups.append(top_up)
        records = self.search(query, settle, **locale)
        if self.links_gate is None:
            return PendingLinks(records)
        lock, gate = threading.Lock(), self.links_gate
        for r in records:
            r["organic_results"][0].update(
                link=None, redirect_link="https://www.google.com/goto?url=A"
            )

        def fill(record):
            assert gate.wait(10)
            with lock:
                record["organic_results"][0]["link"] = "https://late.example/"

        pool = ThreadPoolExecutor(2)
        jobs = {i: pool.submit(fill, r) for i, r in enumerate(records)}
        pool.shutdown(wait=False)
        return PendingLinks(records, jobs, lock)

    def search(self, query, settle=True, **locale):
        self.threads.add(threading.get_ident())
        self.calls.append((query, self.settings.pages))
        self.locales.append(locale)
        self.settle_flags.append(settle)
        if self.refuse:
            raise ExitsRefused("6 exits in a row")
        return [record(query, p) for p in range(1, self.settings.pages + 1)]

    def prewarm(self):
        self.threads.add(threading.get_ident())

    def reset_breaker(self):
        self.resets += 1

    def settle(self):
        self.threads.add(threading.get_ident())
        self.settled += 1

    def close(self):
        self.closed = True


@pytest.fixture
def worker():
    fake = FakeScraper()
    w = Worker(lambda: fake, prewarm=True, log=lambda m: None).start()
    assert w.ready.wait(5)
    w.fake = fake
    yield w
    w.stop()


def test_worker_runs_every_job_on_one_thread(worker):
    worker.call(lambda s: s.search("a"))
    threading.Thread(target=lambda: worker.call(lambda s: s.search("b"))).start()
    worker.call(lambda s: s.search("c"))
    assert len(worker.fake.threads) == 1
    worker.stop()
    assert worker.fake.closed


@pytest.fixture
def api(worker, monkeypatch):
    def start(api_key=None):
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(worker, api_key=api_key, max_pages=3)
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, f"http://127.0.0.1:{server.server_port}"

    servers = []

    def factory(**kw):
        server, base = start(**kw)
        servers.append(server)
        return base

    yield factory
    for s in servers:
        s.shutdown()


def get(url, headers=None):
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())


def test_one_page_returns_the_record_itself(api, worker):
    status, body = get(api() + "/search.json?q=running+shoes")
    assert status == 200
    assert body["search_parameters"] == {"q": "running shoes", "page": 1}
    assert worker.fake.calls == [("running shoes", 1)]


def test_hl_and_gl_reach_the_scraper_for_one_query(api, worker):
    assert get(api() + "/search.json?q=x&hl=de&gl=at")[0] == 200
    assert get(api() + "/search.json?q=y")[0] == 200
    assert worker.fake.locales == [{"hl": "de", "gl": "at"}, {}]


def test_a_malformed_hl_or_gl_is_refused_before_the_url(api, worker):
    status, body = get(api() + "/search.json?q=x&gl=usa")
    assert status == 400 and "gl" in body["error"]
    status, body = get(api() + "/search.json?q=x&hl=en%26gl%3Dru")
    assert status == 400 and "hl" in body["error"]
    assert worker.fake.calls == []


def test_the_upkeep_is_left_until_the_answer_is_out(api, worker):
    assert get(api() + "/search.json?q=x")[0] == 200
    worker.call(lambda s: None)  # jobs run in order: the settle job is done by now
    assert worker.fake.settle_flags == [False]
    assert worker.fake.settled == 1
    assert len(worker.fake.threads) == 1


def test_no_upkeep_is_queued_for_a_failed_search(monkeypatch):
    fake = FakeScraper(refuse=True)
    worker = Worker(lambda: fake, log=lambda m: None).start()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(worker, api_key=None, max_pages=3))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert get(f"http://127.0.0.1:{server.server_port}/search.json?q=x")[0] == 503
        worker.call(lambda s: None)
    finally:
        server.shutdown()
        worker.stop()
    assert fake.settled == 0


def test_a_failed_background_job_is_logged():
    logs = []
    worker = Worker(lambda: FakeScraper(), log=logs.append).start()
    try:
        worker.after(lambda s: 1 / 0)
        worker.call(lambda s: None)
    finally:
        worker.stop()
    assert any("background job failed: ZeroDivisionError" in m for m in logs)


def test_several_pages_return_an_array_and_restore_the_setting(api, worker):
    status, body = get(api() + "/search?q=x&pages=2")
    assert status == 200 and [r["search_parameters"]["page"] for r in body] == [1, 2]
    assert worker.fake.settings.pages == 1


@pytest.mark.parametrize(
    "query, code",
    [
        ("", 400),
        ("q=x&pages=9", 400),
        ("q=x&pages=two", 400),
    ],
)
def test_bad_requests(api, query, code):
    assert get(api() + "/search.json?" + query)[0] == code


def test_unknown_path_and_health(api):
    base = api()
    assert get(base + "/nope")[0] == 404
    status, body = get(base + "/health")
    assert status == 200 and body["status"] == "ok" and "identities" in body["stats"]


def test_api_key_is_enforced(api):
    base = api(api_key="s3cret")
    assert get(base + "/search.json?q=x")[0] == 401
    assert get(base + "/search.json?q=x&api_key=wrong")[0] == 401
    assert get(base + "/search.json?q=x&api_key=s3cret")[0] == 200
    assert get(base + "/search.json?q=x", {"Authorization": "Bearer s3cret"})[0] == 200


def test_tripped_breaker_is_a_503_and_is_reset_for_the_next_request(monkeypatch):
    fake = FakeScraper(refuse=True)
    worker = Worker(lambda: fake, log=lambda m: None).start()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(worker, api_key=None, max_pages=3))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        status, body = get(f"http://127.0.0.1:{server.server_port}/search.json?q=x")
    finally:
        server.shutdown()
        worker.stop()
    assert status == 503 and "6 exits" in body["error"]
    assert fake.resets == 1


def post(url, body, headers=None):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers=headers or {}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())


def test_web_search_answers_a_plain_list_of_results(api, worker):
    status, body = post(api() + "/web-search", {"query": "running shoes", "count": 3})
    assert status == 200
    assert body == [{"link": "https://a.example", "title": "T", "snippet": "S"}]
    assert worker.fake.calls == [("running shoes", 1)]
    # Links are asked per page; a failed one is replaced by the next result.
    assert worker.fake.link_limits == [3]
    assert worker.fake.top_ups == [True]


def test_web_search_reads_as_many_pages_as_the_count_needs(api, worker):
    status, body = post(api() + "/web-search", {"query": "x", "count": 15})
    assert status == 200 and len(body) == 2
    assert post(api() + "/web-search", {"query": "y", "count": 500})[0] == 200
    assert worker.fake.calls == [("x", 2), ("y", 3)]
    assert worker.fake.link_limits == [10, 10]
    assert worker.fake.settings.pages == 1


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[" * 50_000,
        b"[1]",
        {},
        {"query": "  "},
        {"query": "x", "count": 0},
        {"query": "x", "count": "5"},
        {"query": "x", "count": True},
    ],
)
def test_web_search_bad_bodies(api, worker, body):
    assert post(api() + "/web-search", body)[0] == 400
    assert worker.fake.calls == []


def test_web_search_key_and_unknown_path(api):
    base = api(api_key="s3cret")
    assert post(base + "/web-search", {"query": "x"})[0] == 401
    assert post(base + "/web-search", {"query": "x"}, {"Authorization": "Bearer s3cret"})[0] == 200
    assert post(base + "/nope", {"query": "x"}, {"Authorization": "Bearer s3cret"})[0] == 404


def test_web_search_refused_exits_are_a_503():
    fake = FakeScraper(refuse=True)
    worker = Worker(lambda: fake, log=lambda m: None).start()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(worker, api_key=None, max_pages=3))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        status, body = post(f"http://127.0.0.1:{server.server_port}/web-search", {"query": "x"})
    finally:
        server.shutdown()
        worker.stop()
    assert status == 503 and "6 exits" in body["error"]


def test_web_search_keeps_results_with_a_link_and_reports_a_page_without_any():
    routes = Routes(None, api_key=None, max_pages=3)
    page = record("x")
    page["organic_results"] = [
        {"title": "No link", "link": None},
        {"title": "Kept", "link": "https://k.example"},
    ]
    routes.search = lambda params, **kw: (200, [page, record("x", 2, error="captcha")])
    assert routes.web_search(b'{"query": "x", "count": 11}') == (
        200,
        [{"link": "https://k.example", "title": "Kept", "snippet": ""}],
    )
    routes.search = lambda params, **kw: (200, record("x", error="captcha"))
    assert routes.web_search(b'{"query": "x"}') == (502, {"error": "captcha"})


def test_serve_refuses_a_public_address_without_a_key(monkeypatch):
    from serpmaven import server

    monkeypatch.delenv("SERPMAVEN_API_KEY", raising=False)
    monkeypatch.delenv("GSERP_API_KEY", raising=False)
    monkeypatch.delenv("GBS_API_KEY", raising=False)
    with pytest.raises(ValueError, match="SERPMAVEN_API_KEY"):
        server.serve(None, host="0.0.0.0", port=0)


# -- MCP ----------------------------------------------------------------------


def rpc(server, method, params=None, ident=1):
    message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if ident is not None:
        message["id"] = ident
    return server.handle(message)


def test_mcp_handshake_and_tool_listing(worker):
    server = McpServer(worker, stdout=io.StringIO())
    init = rpc(
        server,
        "initialize",
        {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    )
    assert init["result"]["protocolVersion"] == "2025-03-26"
    assert init["result"]["capabilities"] == {"tools": {"listChanged": False}}
    assert rpc(server, "notifications/initialized", ident=None) is None
    tools = rpc(server, "tools/list")["result"]["tools"]
    assert [t["name"] for t in tools] == ["google_search"]
    assert tools[0]["inputSchema"]["required"] == ["query"]
    assert tools[0]["annotations"] == {"readOnlyHint": True, "openWorldHint": True}
    assert rpc(server, "ping")["result"] == {}


def test_mcp_unknown_version_gets_the_newest_supported(worker):
    server = McpServer(worker, stdout=io.StringIO())
    reply = rpc(server, "initialize", {"protocolVersion": "1999-01-01"})
    assert reply["result"]["protocolVersion"] == "2025-06-18"


def test_mcp_tool_call_returns_compact_results(worker):
    server = McpServer(worker, stdout=io.StringIO())
    reply = rpc(
        server, "tools/call", {"name": "google_search", "arguments": {"query": "shoes", "pages": 2}}
    )
    result = reply["result"]
    assert result["isError"] is False
    body = json.loads(result["content"][0]["text"])
    assert body["results"][0] == {
        "position": 1,
        "title": "T",
        "link": "https://a.example",
        "snippet": "S",
    }
    assert len(body["results"]) == 2 and body["related_questions"] == ["Q?", "Q?"]
    assert worker.fake.calls[-1] == ("shoes", 2)
    worker.call(lambda s: None)
    assert worker.fake.settle_flags == [False] and worker.fake.settled == 1


def test_mcp_tool_call_takes_hl_and_gl(worker):
    server = McpServer(worker, stdout=io.StringIO())
    args = {"query": "shoes", "hl": "pt-BR", "gl": "br"}
    reply = rpc(server, "tools/call", {"name": "google_search", "arguments": args})
    assert reply["result"]["isError"] is False
    assert worker.fake.locales[-1] == {"hl": "pt-BR", "gl": "br"}
    bad_args = {"query": "q", "gl": "1"}
    bad = rpc(server, "tools/call", {"name": "google_search", "arguments": bad_args})
    assert bad["result"]["isError"] is True


def test_mcp_tool_call_takes_a_link_limit(worker):
    server = McpServer(worker, stdout=io.StringIO())
    args = {"query": "shoes", "links": 0}
    reply = rpc(server, "tools/call", {"name": "google_search", "arguments": args})
    assert reply["result"]["isError"] is False
    assert worker.fake.locales[-1] == {"links": 0}
    rpc(server, "tools/call", {"name": "google_search", "arguments": {"query": "shoes"}})
    assert worker.fake.locales[-1] == {}
    for bad in (-1, "3", True):
        args = {"query": "q", "links": bad}
        reply = rpc(server, "tools/call", {"name": "google_search", "arguments": args})
        assert reply["result"]["isError"] is True


def test_mcp_result_without_a_link_carries_its_site():
    from serpmaven.mcp import compact

    organic = [
        {"position": 1, "title": "T", "link": None, "displayed_link": "https://a.example › guides"},
        {
            "position": 2,
            "title": "U",
            "link": "https://b.example/x",
            "displayed_link": "https://b.example",
        },
        {"position": 3, "title": "V", "link": None},
    ]
    assert compact([{"organic_results": organic}])["results"] == [
        {"position": 1, "title": "T", "site": "https://a.example"},
        {"position": 2, "title": "U", "link": "https://b.example/x"},
        {"position": 3, "title": "V"},
    ]


def test_mcp_positions_run_on_across_pages():
    from serpmaven.mcp import compact

    def page(n):
        return {"organic_results": [{"position": i, "title": f"{n}-{i}"} for i in (1, 2, 3)]}

    results = compact([page(1), {"error": "refused"}, page(2)])["results"]
    assert [(r["position"], r["title"]) for r in results] == [
        (1, "1-1"),
        (2, "1-2"),
        (3, "1-3"),
        (4, "2-1"),
        (5, "2-2"),
        (6, "2-3"),
    ]


def test_mcp_repeated_call_reuses_the_answer_for_a_while(worker):
    from serpmaven.mcp import REPEAT_SECONDS

    now = [1000.0]
    server = McpServer(worker, stdout=io.StringIO(), clock=lambda: now[0])

    def call(**args):
        params = {"name": "google_search", "arguments": {"query": "shoes", **args}}
        return rpc(server, "tools/call", params)["result"]

    first = call()
    now[0] += 30
    assert call() == first  # a client that gave up and asked again
    assert len(worker.fake.calls) == 1
    call(pages=2)  # other arguments are another search
    assert len(worker.fake.calls) == 2
    now[0] += REPEAT_SECONDS
    call()
    assert len(worker.fake.calls) == 3


def test_mcp_failed_call_is_not_reused():
    fake = FakeScraper(refuse=True)
    w = Worker(lambda: fake, log=lambda m: None).start()
    try:
        server = McpServer(w, stdout=io.StringIO())
        params = {"name": "google_search", "arguments": {"query": "shoes"}}
        assert rpc(server, "tools/call", params)["result"]["isError"] is True
        assert rpc(server, "tools/call", params)["result"]["isError"] is True
        assert len(fake.calls) == 2
    finally:
        w.stop()


class StubWorker:
    """Answers every call with copies of `records`; a call moves `clock` by `takes`."""

    def __init__(self, records, clock=None, takes=0.0):
        self.records, self.clock, self.takes, self.calls = records, clock, takes, 0

    def call(self, job):
        self.calls += 1
        if self.clock is not None:
            self.clock[0] += self.takes
        return [dict(r) for r in self.records]

    def after(self, job):
        pass


def _search(server, **args):
    params = {"name": "google_search", "arguments": {"query": "shoes", **args}}
    return rpc(server, "tools/call", params)["result"]


def test_mcp_answer_with_a_refused_page_is_asked_again():
    stub = StubWorker([record("shoes", 1), record("shoes", 2, error="refused on page 2")])
    server = McpServer(stub, stdout=io.StringIO())
    assert _search(server, pages=2)["isError"] is False
    _search(server, pages=2)
    assert stub.calls == 2


def test_mcp_reuse_window_starts_when_the_answer_is_ready():
    from serpmaven.mcp import REPEAT_SECONDS

    now = [1000.0]
    stub = StubWorker([record("shoes")], clock=now, takes=REPEAT_SECONDS - 10)
    server = McpServer(stub, stdout=io.StringIO(), clock=lambda: now[0])
    _search(server)
    now[0] += 20  # past the window counted from the request, inside it from the answer
    _search(server)
    assert stub.calls == 1


def test_mcp_pages_out_of_range_is_an_argument_error():
    server = McpServer(StubWorker([record("shoes")]), stdout=io.StringIO())
    answer = _search(server, pages=float("inf"))
    assert answer["isError"] is True
    assert answer["content"][0]["text"] == "pages must be an integer"


def test_mcp_errors(worker):
    server = McpServer(worker, stdout=io.StringIO())
    assert rpc(server, "nope")["error"]["code"] == -32601
    assert rpc(server, "tools/call", {"name": "other"})["error"]["code"] == -32602
    empty = rpc(server, "tools/call", {"name": "google_search", "arguments": {}})
    assert empty["result"]["isError"] is True


def test_mcp_stdio_loop_writes_one_line_per_reply(worker):
    out = io.StringIO()
    stdin = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
        + "\n"
        + "not json\n"
    )
    McpServer(worker, stdout=out).serve(stdin)
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    assert lines[0] == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert lines[1]["error"]["code"] == -32700
    assert len(lines) == 2


def test_compact_reports_errors_without_results():
    body = compact([record("x", error="refused on 3 exits: captcha")])
    assert body["results"] == [] and body["errors"] == ["refused on 3 exits: captcha"]


class Crash(BaseException):
    """Not an Exception, so nothing between the job loop and the thread catches it."""


def test_start_raises_what_stopped_the_scraper_from_being_built():
    def missing_credentials():
        raise RuntimeError("set NODEMAVEN_LOGIN and NODEMAVEN_PASSWORD in the environment")

    with pytest.raises(RuntimeError, match="NODEMAVEN_LOGIN"):
        Worker(missing_credentials, log=lambda m: None).start()


def test_a_worker_stopped_while_building_closes_without_warming():
    built = threading.Event()

    class Counting(FakeScraper):
        warmed = 0

        def prewarm(self):
            self.warmed += 1

    fake = Counting()

    def slow_build():
        assert built.wait(10)
        return fake

    worker = Worker(slow_build, prewarm=True, log=lambda m: None)
    with pytest.raises(RuntimeError, match="did not start"):
        worker.start(timeout=0.05)
    worker.stop(timeout=0.05)  # still building: the join gives up
    built.set()  # the build finishes after the caller has moved on
    worker._thread.join(10)
    assert not worker._thread.is_alive()
    assert fake.warmed == 0 and fake.closed


def test_a_worker_that_died_fails_calls_at_once():
    class DyingScraper(FakeScraper):
        def prewarm(self):
            raise Crash("the browser went away")

    fake = DyingScraper()
    worker = Worker(lambda: fake, prewarm=True, log=lambda m: None).start()
    with pytest.raises(RuntimeError, match="not running"):
        worker.call(lambda s: s.search("a"), timeout=10)
    with pytest.raises(RuntimeError, match="not running"):
        worker.call(lambda s: s.search("b"), timeout=10)
    assert fake.closed and fake.calls == []
    worker.stop()


def _no_proxy_settings(monkeypatch):
    for name in (
        "NODEMAVEN_LOGIN",
        "NODEMAVEN_PASSWORD",
        "SERPMAVEN_PROXY",
        "GSERP_PROXY",
        "GBS_PROXY",
    ):
        monkeypatch.delenv(name, raising=False)


def test_serve_exits_on_a_bad_setup(monkeypatch, capsys):
    from serpmaven.cli import main

    _no_proxy_settings(monkeypatch)
    assert main(["serve"]) == 1
    assert capsys.readouterr().err.startswith("error: ")


@pytest.mark.parametrize(
    ("argv", "browser", "reason"),
    [
        (["mcp"], None, "no proxy: run `serpmaven login`"),
        # Without the SDK or without a login: both messages name NodeMaven.
        (["mcp", "--nodemaven"], None, "NodeMaven"),
        (
            [
                "mcp",
                "--proxy",
                "http://u-session-{session}:p@gate.example.com:7000",
                "--country",
                "us",
            ],
            None,
            "--country only applies to NodeMaven",
        ),
        (["mcp", "--no-proxy"], False, "serpmaven install"),
    ],
)
def test_mcp_with_a_bad_setup_answers_every_call_with_the_reason(
    argv, browser, reason, monkeypatch, capsys
):
    from serpmaven import installer
    from serpmaven.cli import main

    _no_proxy_settings(monkeypatch)
    if browser is False:
        monkeypatch.setattr(installer, "browser_installed", lambda *a, **k: False)
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "google_search", "arguments": {"query": "shoes"}},
        },
    ]
    lines = "".join(json.dumps(m) + "\n" for m in messages)
    monkeypatch.setattr("sys.stdin", io.StringIO(lines))
    assert main(argv) == 1
    out, err = capsys.readouterr()
    assert err.startswith("error: ") and reason in err
    assert "Traceback" not in err  # a setup error the user fixes, not a bug
    said = err.strip().removeprefix("error: ")
    replies = {r["id"]: r for r in map(json.loads, out.splitlines())}
    assert replies[1]["result"]["instructions"] == f"Searches cannot run: {said}"
    assert [t["name"] for t in replies[2]["result"]["tools"]] == ["google_search"]
    call = replies[3]["result"]
    assert call["isError"] is True
    assert call["content"][0]["text"] == f"serpmaven cannot search: {said}"


def test_mcp_server_needs_a_worker_or_a_reason():
    with pytest.raises(ValueError):
        McpServer(None, stdout=io.StringIO())


def test_mcp_stops_a_worker_that_did_not_start_and_shows_an_unexpected_error(monkeypatch, capsys):
    from serpmaven import installer, server
    from serpmaven.cli import main

    stopped = []

    class NotStarting:
        def __init__(self, make, prewarm=False):
            pass

        def start(self):
            raise TypeError("boom")

        def stop(self):
            stopped.append(True)

    monkeypatch.setattr(server, "Worker", NotStarting)
    monkeypatch.setattr(installer, "browser_installed", lambda *a, **k: True)
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "google_search", "arguments": {"query": "shoes"}},
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call) + "\n"))
    assert main(["mcp", "--no-proxy"]) == 1
    out, err = capsys.readouterr()
    assert stopped == [True]
    assert "Traceback" in err and err.rstrip().endswith("error: TypeError: boom")
    answer = json.loads(out.splitlines()[0])["result"]
    assert answer["isError"] is True and "TypeError: boom" in answer["content"][0]["text"]


MCP_CHILD = Path(__file__).with_name("stdio_mcp_child.py")


@pytest.mark.parametrize("encoding", ["", "ascii", "cp1252"])
def test_mcp_stdio_is_utf8_whatever_the_system_encoding(encoding):
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "google_search", "arguments": {"query": "кофе рядом"}},
    }
    env = {**os.environ, "PYTHONIOENCODING": encoding}
    done = subprocess.run(
        [sys.executable, str(MCP_CHILD)],
        input=(json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8"),
        capture_output=True,
        env=env,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    assert b"\r\n" not in done.stdout
    reply = json.loads(done.stdout.decode("utf-8"))
    body = json.loads(reply["result"]["content"][0]["text"])
    assert body["results"][0]["title"] == "Café кофе рядом"


def test_parse_writes_utf8_when_piped(tmp_path):
    from pages import results_page

    page = tmp_path / "page.html"
    page.write_text(results_page().replace("Unresolvable result", "Café кофе"), encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONIOENCODING": "ascii",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
    }
    done = subprocess.run(
        [sys.executable, "-m", "serpmaven", "parse", str(page)],
        capture_output=True,
        env=env,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    titles = [r["title"] for r in json.loads(done.stdout.decode("utf-8"))["organic_results"]]
    assert "Café кофе" in titles


def test_health_says_warming_until_the_prewarm_is_over():
    release = threading.Event()

    class Slow(FakeScraper):
        def prewarm(self):
            assert release.wait(10)

    worker = Worker(lambda: Slow(), prewarm=True, log=lambda m: None).start()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(worker, api_key=None, max_pages=3))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        assert get(base + "/health") == (503, {"status": "warming"})
        release.set()
        assert worker.ready.wait(5)
        status, body = get(base + "/health")
        assert status == 200 and body["status"] == "ok"
    finally:
        release.set()
        server.shutdown()
        worker.stop()


def test_stop_skips_queued_upkeep_and_closes_the_scraper():
    fake = FakeScraper()
    worker = Worker(lambda: fake, log=lambda m: None).start()
    busy, release = threading.Event(), threading.Event()

    def hold(scraper):
        busy.set()
        assert release.wait(10)

    worker.submit(hold)
    assert busy.wait(5)
    worker.after(lambda s: s.settle())  # queued behind the job in hand
    stopper = threading.Thread(target=worker.stop)
    stopper.start()
    while not worker._stopping.is_set():
        pass
    release.set()
    stopper.join(10)
    assert fake.settled == 0
    assert fake.closed


def test_compact_carries_the_first_ai_overview():
    from serpmaven.mcp import compact

    records = [
        {"organic_results": [], "ai_overview": {"text": "Page one answer."}},
        {"organic_results": [], "ai_overview": {"text": "Page two answer."}},
    ]
    assert compact(records)["ai_overview"] == "Page one answer."
    assert "ai_overview" not in compact([{"organic_results": [], "ai_overview": {}}])


def test_compact_carries_the_map_places():
    from serpmaven.mcp import compact

    place = {
        "position": 1,
        "title": "P",
        "rating": 4.5,
        "reviews": 10,
        "price": "$",
        "type": "Cafe",
        "address": "1 Main St",
        "extensions": ["1 Main St"],
    }
    out = compact([{"organic_results": [], "local_results": [place]}])
    assert out["places"] == [
        {"title": "P", "rating": 4.5, "reviews": 10, "type": "Cafe", "address": "1 Main St"}
    ]


def test_an_ai_overview_alone_is_not_a_tool_error():
    class OverviewOnly:
        def call(self, job):
            return [{"organic_results": [], "ai_overview": {"text": "x" * 300}}, {"error": "no"}]

        def after(self, job):
            pass

    server = McpServer(OverviewOnly(), stdout=io.StringIO())
    args = {"name": "google_search", "arguments": {"query": "q", "pages": 2}}
    assert rpc(server, "tools/call", args)["result"]["isError"] is False


# -- links after the page -----------------------------------------------------


def finished(url):
    """The archived search once it is no longer Processing."""
    for _ in range(500):
        body = get(url)[1]
        if body["search_metadata"]["status"] != "Processing":
            return body
        time.sleep(0.01)
    raise AssertionError("still processing")


def test_the_browser_is_free_while_a_caller_waits_for_its_links(api, worker):
    worker.fake.links_gate = gate = threading.Event()
    base, answer = api(), []
    try:
        caller = threading.Thread(target=lambda: answer.append(get(base + "/search.json?q=a")))
        caller.start()
        for _ in range(500):
            if worker.fake.calls:
                break
            time.sleep(0.01)
        # "a" is still waiting for its links; another job runs on the worker meanwhile.
        assert worker.submit(lambda s: s.search("b")).result(timeout=2)
        assert not answer
        gate.set()
        caller.join(10)
    finally:
        gate.set()
    status, body = answer[0]
    assert status == 200 and body["organic_results"][0]["link"] == "https://late.example/"
    assert "links_pending" not in body["search_metadata"]


def test_links_wait_answers_with_what_is_in_and_the_archive_has_the_rest(api, worker):
    worker.fake.links_gate = gate = threading.Event()
    base = api()
    try:
        started = time.monotonic()
        status, body = get(base + "/search.json?q=a&links_wait=0.2")
        assert time.monotonic() - started >= 0.2  # it did wait
        assert status == 200 and body["search_metadata"]["status"] == "Success"
        assert body["organic_results"][0]["link"] is None
        assert body["search_metadata"]["links_pending"] == 1
        endpoint = body["search_metadata"]["json_endpoint"]
        assert endpoint == f"/searches/{body['search_metadata']['id']}.json"
        assert get(base + endpoint)[1]["search_metadata"]["status"] == "Processing"
        gate.set()
        finished(base + endpoint)
    finally:
        gate.set()
    status, kept = get(base + endpoint)
    assert status == 200 and kept["organic_results"][0]["link"] == "https://late.example/"
    assert "links_pending" not in kept["search_metadata"]


def test_async_answers_at_once_and_the_archive_has_the_record_later(api, worker):
    worker.fake.links_gate = gate = threading.Event()
    base = api()
    try:
        status, body = get(base + "/search.json?q=a&async=true")
        assert status == 200 and body["search_metadata"]["status"] == "Processing"
        assert body["search_parameters"] == {"q": "a", "pages": 1}
        endpoint = body["search_metadata"]["json_endpoint"]
        gate.set()
        finished(base + endpoint)
    finally:
        gate.set()
    kept = get(base + endpoint)[1]
    assert kept["search_metadata"]["status"] == "Success"
    assert kept["search_metadata"]["id"] == body["search_metadata"]["id"]
    assert kept["organic_results"][0]["link"] == "https://late.example/"
    worker.call(lambda s: None)  # the upkeep was queued after the search
    assert worker.fake.settled == 1 and worker.fake.settle_flags == [False]


def test_a_failed_async_search_is_kept_as_an_error(monkeypatch):
    fake = FakeScraper(refuse=True)
    worker = Worker(lambda: fake, log=lambda m: None).start()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(worker, api_key=None, max_pages=3))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        endpoint = get(base + "/search.json?q=x&async=1")[1]["search_metadata"]["json_endpoint"]
        worker.call(lambda s: None)
        status, kept = get(base + endpoint)
    finally:
        server.shutdown()
        worker.stop()
    assert status == 200 and kept["search_metadata"]["status"] == "Error"
    assert "6 exits" in kept["error"] and fake.resets == 1 and fake.settled == 0


def test_links_reaches_the_scraper(api, worker):
    base = api()
    assert get(base + "/search.json?q=a&links=5")[0] == 200
    assert get(base + "/search.json?q=b")[0] == 200
    assert worker.fake.link_limits == [5, None]


@pytest.mark.parametrize(
    "query", ["links=-1", "links=five", "links=2.5", "links_wait=-1", "links_wait=soon"]
)
def test_bad_link_parameters(api, worker, query):
    assert get(api() + "/search.json?q=x&" + query)[0] == 400
    assert worker.fake.calls == []


def test_links_wait_answers_as_soon_as_the_links_are_in(api, worker):
    worker.fake.links_gate = gate = threading.Event()
    threading.Timer(0.05, gate.set).start()
    started = time.monotonic()
    status, body = get(api() + "/search.json?q=a&links_wait=5")
    assert time.monotonic() - started < 4
    assert status == 200 and body["organic_results"][0]["link"] == "https://late.example/"
    assert "links_pending" not in body["search_metadata"]


def test_an_unknown_or_expired_search_is_a_404(worker):
    now = [1000.0]
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        make_handler(
            worker, api_key=None, max_pages=3, archive=Archive(ttl=60, clock=lambda: now[0])
        ),
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        endpoint = get(base + "/search.json?q=a")[1]["search_metadata"]["json_endpoint"]
        now[0] += 59
        assert get(base + endpoint)[0] == 200
        now[0] += 2
        assert get(base + endpoint)[0] == 404  # past its hour, though nothing evicted it
        assert get(base + "/searches/" + "0" * 32 + ".json")[0] == 404
    finally:
        server.shutdown()


def test_a_several_page_search_is_archived_as_an_array_even_with_one_page():
    search = Archive().new({"q": "a", "pages": 2})
    search.land(PendingLinks([record("a")]))
    assert isinstance(search.body(), list) and len(search.body()) == 1
    single = Archive().new({"q": "a", "pages": 1})
    single.land(PendingLinks([record("a")]))
    assert single.body()["search_parameters"]["q"] == "a"


def test_the_archive_keeps_the_newest_searches():
    archive = Archive(size=2)
    first, second, third = (archive.new({"q": q}) for q in "abc")
    assert archive.get(first.id) is None
    assert archive.get(second.id) is second and archive.get(third.id) is third


def _busy(worker):
    """Hold the worker on a job until the returned event is set."""
    busy, release = threading.Event(), threading.Event()

    def hold(scraper):
        busy.set()
        assert release.wait(10)

    worker.submit(hold)
    assert busy.wait(5)
    return release


def test_a_search_that_times_out_in_the_queue_never_runs(api, worker, monkeypatch):
    from serpmaven import server

    monkeypatch.setattr(server, "REQUEST_TIMEOUT_S", 0.3)
    release = _busy(worker)
    try:
        status, body = get(api() + "/search.json?q=late")
    finally:
        release.set()
    worker.call(lambda s: None)
    assert status == 500 and "no answer within" in body["error"]
    assert worker.fake.calls == []  # cancelled before the worker took it


def test_async_searches_waiting_at_once_are_bounded(api, worker, monkeypatch):
    from serpmaven import server

    monkeypatch.setattr(server, "ASYNC_QUEUED_MAX", 1)
    base = api()
    release = _busy(worker)
    try:
        first = get(base + "/search.json?q=a&async=true")
        refused = get(base + "/search.json?q=b&async=true")
    finally:
        release.set()
    assert first[0] == 200 and refused[0] == 429
    kept = finished(base + first[1]["search_metadata"]["json_endpoint"])
    assert kept["search_metadata"]["status"] == "Success"
    assert get(base + "/search.json?q=c&async=true")[0] == 200  # the slot is free again


def test_a_timeout_error_of_the_search_itself_is_not_reported_as_no_answer(api, worker):
    def times_out(*args, **kwargs):
        raise TimeoutError("page load took too long")

    worker.fake.search = times_out
    status, body = get(api() + "/search.json?q=x")
    assert status == 500 and body["error"] == "TimeoutError: page load took too long"


def test_compact_lists_the_overview_sources_by_link_or_site():
    from serpmaven.mcp import compact

    references = [
        {"position": 1, "title": "T", "source": "a.example", "link": "https://a.example/p"},
        {"position": 2, "source": "b.example", "link": None, "redirect_link": "https://g/goto"},
    ]
    record = {"organic_results": [], "ai_overview": {"text": "Answer.", "references": references}}
    assert compact([record])["ai_overview_sources"] == [
        {"title": "T", "link": "https://a.example/p"},
        {"site": "b.example"},
    ]


def test_deep_reaches_the_scraper_from_the_api_and_the_tool(api, worker):
    base = api()
    assert get(base + "/search.json?q=a&deep=3")[0] == 200
    assert worker.fake.locales[-1] == {"deep": 3}
    assert get(base + "/search.json?q=b")[0] == 200
    assert worker.fake.locales[-1] == {}
    for bad in ("-1", "11", "three"):
        assert get(base + f"/search.json?q=c&deep={bad}")[0] == 400
    server = McpServer(worker, stdout=io.StringIO())
    args = {"query": "shoes", "deep": 2}
    rpc(server, "tools/call", {"name": "google_search", "arguments": args})
    assert worker.fake.locales[-1] == {"deep": 2}
    calls = len(worker.fake.calls)
    for bad in (-1, 6, "3", True):
        args = {"query": "q", "deep": bad}
        reply = rpc(server, "tools/call", {"name": "google_search", "arguments": args})
        assert reply["result"]["isError"] is True
    args = {"query": "q", "pages": 3, "deep": 2}  # six pages of text in one answer
    reply = rpc(server, "tools/call", {"name": "google_search", "arguments": args})
    assert reply["result"]["isError"] is True
    assert len(worker.fake.calls) == calls


@pytest.mark.parametrize(("pages", "deep"), [(1, 5), (2, 2), (3, 1)])
def test_the_servers_own_deep_is_lowered_to_what_one_call_may_open(worker, pages, deep):
    server = McpServer(worker, stdout=io.StringIO(), deep=10)
    args = {"query": "q", "pages": pages}
    rpc(server, "tools/call", {"name": "google_search", "arguments": args})
    assert worker.fake.locales[-1] == {"deep": deep}
    args["hl"] = "de"  # another search, so the first answer is not reused
    null = {**args, "deep": None}
    rpc(server, "tools/call", {"name": "google_search", "arguments": null})
    assert worker.fake.locales[-1] == {"hl": "de", "deep": deep}
    rpc(server, "tools/call", {"name": "google_search", "arguments": {**args, "deep": 0}})
    assert worker.fake.locales[-1] == {"hl": "de", "deep": 0}


def test_web_search_opens_no_pages(api, worker):
    request = urllib.request.Request(
        api() + "/web-search", b'{"query": "a", "count": 1}', {"Content-Type": "application/json"}
    )
    urllib.request.urlopen(request, timeout=10).close()
    assert worker.fake.locales[-1]["deep"] == 0  # whatever --deep the server runs with


def test_compact_keeps_what_was_read_of_a_page():
    read, unread = record("a"), record("a", page=2)
    read["organic_results"][0].update(page_text="All of it", page_truncated=True)
    unread["organic_results"][0]["page_error"] = "HTTP 403"
    first, second = compact([read, unread])["results"]
    assert first["page_text"] == "All of it" and first["page_truncated"] is True
    assert second["page_error"] == "HTTP 403" and "page_text" not in second
