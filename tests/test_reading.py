"""Reading the pages behind results, from a local site."""

import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from serpmaven import reading
from serpmaven.links import LinkResolver
from serpmaven.reading import read_page, read_pages, readable
from serpmaven.relay import Relay

LONG = "Long enough to be the page's main part. " * 6
ARTICLE = f"""<html><head><title>T</title><script>track()</script></head><body>
<header>Site name</header><nav><a href="/">Menu</a></nav>
<form><main><header><h1>Heading</h1><ul><li>Deutsch</li></ul></header>
<p>{LONG}</p><p>One <b>bold</b>
 word.<br>Next line</p><ul><li>A</li><li>B</li></ul>
<table><tr><td>x</td><td>1</td></tr></table>
<pre><span>def f():</span>
    return 1</pre></main></form><footer>Copyright</footer></body></html>"""
BIG = b"<p>" + b"word " * 6_000_000 + b"</p>"


class _Site(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append((self.path, self.headers.get("Host")))
        status, kind, body = {
            "/article": (200, "text/html; charset=utf-8", ARTICLE.encode()),
            "/latin": (200, "text/html; charset=iso-8859-1", "<p>caf\xe9</p>".encode("latin-1")),
            "/odd": (200, "text/html; charset=nonsense", "<p>café</p>".encode()),
            "/notes": (200, "text/plain", b"a < b\n  c"),
            "/file": (200, "application/pdf", b"%PDF"),
            "/app": (200, "text/html", b"<body><div id=root></div><script>x()</script></body>"),
            "/big": (200, "text/html", BIG),
            "/old": (301, "/article", b""),
            "/loop": (302, "/loop", b""),
            "/inside": (302, "http://10.0.0.1/secret", b""),
            "/script": (302, "file:///etc/hosts", b""),
            "/cookie": (200, "text/html", b"<p>welcome</p>"),
            "/slow": (200, "text/html", b""),
        }.get(self.path, (404, "text/html", b"gone"))
        if self.path == "/cookie" and "seen=1" not in (self.headers.get("Cookie") or ""):
            status, kind, body = 302, "/cookie", b""
        self.send_response(status)
        self.send_header("Set-Cookie", "seen=1")
        self.send_header("Location" if 300 <= status < 400 else "Content-Type", kind)
        if self.path != "/slow":
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            if self.path == "/slow":  # a start, and then nothing
                self.wfile.write(b"<p>start</p>")
                self.wfile.flush()
                time.sleep(3)
            self.wfile.write(body)
        except OSError:
            pass  # the reader stopped early

    def log_message(self, *_args):
        pass


@pytest.fixture
def site(monkeypatch):
    """`read(path)` through a relay with no proxy behind it; `site.example` is this machine."""
    real = reading._public_address
    monkeypatch.setattr(
        reading,
        "_public_address",
        lambda h, *a: "127.0.0.1" if h == "site.example" else real(h, *a),
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    server.seen = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    relay = Relay(None)
    proxy = relay.start()
    base = f"http://site.example:{server.server_port}"
    yield SimpleNamespace(
        base=base,
        seen=server.seen,
        relay=relay,
        proxy=proxy,
        read=lambda path: read_page(base + path, proxy, relay.pins),
    )
    relay.stop()
    server.shutdown()
    server.server_close()


def test_readable_keeps_the_main_text_in_lines_and_code_as_written():
    text = readable(ARTICLE.encode())
    assert text.split("\n") == [
        "Heading",
        LONG.strip(),
        "One bold word.",
        "Next line",
        "A",
        "B",
        "x 1",
        "def f():",
        "    return 1",
    ]


def test_readable_takes_the_whole_page_when_its_main_part_is_nearly_empty():
    page = b"<body><main>Loading</main><div>The text is out here</div></body>"
    assert readable(page) == "Loading\nThe text is out here"


def test_a_main_part_nested_in_an_unclosed_header_is_still_read():
    page = f"<body><header role='banner'><button>Menu<main><p>{LONG}</p><ul><li>A</li></ul></main>"
    assert readable(page.encode()) == LONG.strip() + "\nA"


@pytest.mark.parametrize("page", ["<p>a {} b</p>", "<p>a</p>{} b", "<pre>a {} b</pre>"])
@pytest.mark.parametrize("char", ["&#12;", "&#1;", "&#65535;", "\x0c"])
def test_a_control_character_does_not_lose_the_page(page, char):
    assert readable(page.format(char).encode()).split() == ["a", "b"]


def test_a_page_full_of_icons_takes_seconds_not_minutes():
    started = time.monotonic()
    assert readable(b"<p>" + b"<svg></svg>word " * 65_000).startswith("word word")
    assert time.monotonic() - started < 6


@pytest.mark.parametrize("body", [b"", b"   ", b"<!-- nothing -->"])
def test_a_body_without_html_reads_as_nothing(body):
    assert readable(body) == ""


def test_a_page_is_read_through_the_relay_and_counted(site, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "*")
    found = site.read("/old")
    assert found["page_text"].startswith("Heading\n") and "page_error" not in found
    assert [path for path, _ in site.seen] == ["/old", "/article"]
    assert site.seen[0][1].startswith("site.example")  # the address is pinned, the name kept
    assert site.relay.total > len(ARTICLE)


def test_charsets_and_plain_text(site):
    assert site.read("/latin") == {"page_text": "café"}
    assert site.read("/odd") == {"page_text": "café"}
    assert site.read("/notes") == {"page_text": "a < b\n  c"}


@pytest.mark.parametrize(
    ("path", "why"),
    [
        ("/missing", "HTTP 404"),
        ("/file", "application/pdf, not a web page"),
        ("/app", "no text on the page (it may need JavaScript)"),
        ("/loop", "more than 5 redirects"),
        ("/inside", "10.0.0.1 is not a public address"),
        ("/script", "not an http or https address"),
    ],
)
def test_a_page_that_cannot_be_read_says_why(site, path, why):
    assert site.read(path) == {"page_error": why}


def test_a_big_page_is_cut(site):
    found = site.read("/big")
    assert len(found["page_text"]) == reading.PAGE_CHARS and found["page_truncated"] is True
    assert site.relay.total < len(BIG) / 2  # curl reads ahead, more on a fast machine


def test_a_site_that_sets_a_cookie_and_sends_you_back_is_read(site):
    assert site.read("/cookie") == {"page_text": "welcome"}


def test_a_page_that_stalls_is_given_up_on(site, monkeypatch):
    monkeypatch.setattr(reading, "PAGE_TIMEOUT_S", 0.5)
    started = time.monotonic()
    assert site.read("/slow") == {"page_error": "took longer than 0.5 s"}
    assert time.monotonic() - started < 1.8


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://localhost:8080/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
    ],
)
@pytest.mark.parametrize("pins", [{}, None])
def test_only_public_addresses_are_opened(site, url, pins):
    found = read_page(url, site.proxy, pins)
    assert "is not a public address" in found["page_error"]
    assert site.relay.total == 0


@pytest.mark.parametrize(
    "url",
    ["http://a.example\\@127.0.0.1/", "http://127.0.0.1@a.example/", "http://b\u00fccher.example/"],
)
def test_an_address_two_parsers_could_read_differently_is_refused(site, url):
    assert read_page(url, site.proxy, {}) == {"page_error": "not a plain host name"}
    assert site.relay.total == 0


def test_behind_a_proxy_names_are_not_looked_up_here(site, monkeypatch):
    # Some VPNs resolve every name to a private address.
    monkeypatch.setattr(reading, "_public_address", lambda *_a: pytest.fail("looked up"))
    found = read_page(site.base + "/notes", site.proxy, None)
    assert "not a public address" not in found["page_error"]


def test_read_pages_says_something_for_each_of_the_first_results(site):
    results = [{"link": None}, *({"link": site.base + p} for p in ("/notes", "/missing", "/old"))]
    resolver = SimpleNamespace(proxy_url=site.proxy, pins=site.relay.pins, lock=threading.Lock())
    read_pages(resolver, results, 3)
    assert results[0]["page_error"] == "its link did not resolve"
    assert results[1]["page_text"] == "a < b\n  c" and results[2]["page_error"] == "HTTP 404"
    assert set(results[3]) == {"link"}


def test_without_a_relay_each_result_says_what_is_missing():
    results = [{"link": None}, {"link": "https://a.example/"}]
    read_pages(LinkResolver({"server": "socks5://127.0.0.1:9"}), results, 2)
    assert {r["page_error"] for r in results} == {"opening pages needs an http:// proxy"}


def test_the_link_resolver_hands_over_its_relay_and_where_it_connects(site):
    resolver = LinkResolver(None)
    try:
        assert resolver.pins is resolver._relay.pins
        # An https page is a tunnel: it must go to the address that was checked.
        resolver.pins["pinned.example"] = "127.0.0.1"
        host, port = resolver.proxy_url.removeprefix("http://").split(":")
        with socket.create_connection((host, int(port)), timeout=5) as sock:
            target = "pinned.example:" + site.base.rsplit(":", 1)[1]
            sock.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
            assert b" 200 " in sock.recv(200)
    finally:
        resolver.close()
    behind_proxy = LinkResolver({"server": "http://127.0.0.1:9"})
    behind_proxy.close()
    assert behind_proxy.pins is None


def test_charsets_the_parser_does_not_know_or_only_a_script_names():
    assert readable("<p>日本</p>".encode("cp932"), "cp932") == "日本"
    assert readable('<script charset="utf-8" src="a"></script><p>café</p>'.encode()) == "café"
