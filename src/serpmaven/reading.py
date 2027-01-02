"""Open the top results of a page and read their text (`--deep`).

Pages are fetched over HTTP through the link resolver's relay, so they use its
proxy session, not the browser's, and their traffic is counted. Scripts do not run.

Neither a result nor a redirect from one may reach this machine or its network. A
proxy resolves names itself, so behind one that is up to the proxy.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urljoin, urlsplit

from curl_cffi import CurlOpt
from curl_cffi import requests as cr
from lxml import etree
from lxml import html as lxml_html

from .errors import describe_error

#: Results opened per results page at most.
DEEP_MAX = 10
#: The fields an opened result can get.
PAGE_FIELDS = ("page_text", "page_truncated", "page_error")
#: Characters of text kept per page.
PAGE_CHARS = 10_000
#: Bytes downloaded per page.
PAGE_BYTES = 2_000_000
#: Seconds one page may take, its redirects included.
PAGE_TIMEOUT_S = 15.0
REDIRECTS = 5
#: Pages opened at once for one results page.
PARALLEL = 4

_TYPES = ("text/html", "application/xhtml+xml", "text/plain")
#: A plain host and port. urlsplit and curl can disagree on the host of anything else
#: (a login, a backslash), which would get past the address check.
_NETLOC = re.compile(r"(?:[\w.-]*[\w-]|\[[\da-f:.]+\])(?::\d+)?", re.ASCII | re.IGNORECASE)
_CHARSET = re.compile(r"charset=[\"']?([\w-]+)", re.IGNORECASE)
_META = re.compile(rb"<meta[^>]+charset|<\?xml[^>]+encoding", re.IGNORECASE)
#: Characters some parser builds read but refuse to have written back.
_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
#: Stand-ins for a line break and a <pre> space while whitespace is collapsed.
_BREAK, _SPACE = "\ue001", "\ue000"
_NOISE = ("script style noscript template svg iframe nav aside button select textarea").split()
_IN_CONTENT = "ancestor::main or ancestor::article"
_NOISE_PARTS = (
    f".//header[not({_IN_CONTENT})]",
    f".//footer[not({_IN_CONTENT})]",
    f".//*[self::ul or self::ol][ancestor::header[{_IN_CONTENT}]]",
    ".//*[@role='navigation' or @role='banner' or @role='contentinfo' or @role='search'"
    " or @role='complementary']",
)
_BLOCKS = (
    "address article blockquote br dd div dt figcaption footer h1 h2 h3 h4 h5 h6 "
    "header hr li main ol p pre section table tr ul"
).split()
#: Below this, <main> is a placeholder and the whole body is read.
_MAIN_MIN_CHARS = 200


class Unreadable(Exception):
    """Why a page gave no text, as written in `page_error`."""


def read_pages(resolver: Any, results: list[dict[str, Any]], count: int) -> None:
    """Open the first `count` results and add `PAGE_FIELDS` to each."""
    batch = results[:count]
    if not batch:
        return

    def one(result: dict[str, Any]) -> None:
        if not resolver.proxy_url:
            found = {"page_error": "opening pages needs an http:// proxy"}
        elif not result.get("link"):
            found = {"page_error": "its link did not resolve"}
        else:
            found = read_page(result["link"], resolver.proxy_url, resolver.pins)
        with resolver.lock:
            result.update(found)

    with ThreadPoolExecutor(min(PARALLEL, len(batch))) as pool:
        list(pool.map(one, batch))


def read_page(url: str, proxy_url: str, pins: dict[str, str] | None) -> dict[str, Any]:
    """The fields one result gets. `proxy_url` is the relay; `pins` is its
    `Relay.pins`, or None when there is a proxy behind it."""
    try:
        body, content_type = _fetch(url, proxy_url, pins)
        text = _text(body, content_type)
    except Unreadable as exc:
        return {"page_error": str(exc)}
    except cr.exceptions.Timeout:
        return {"page_error": f"took longer than {PAGE_TIMEOUT_S:g} s"}
    except Exception as exc:
        return {"page_error": describe_error(exc)}
    if not text.strip():
        return {"page_error": "no text on the page (it may need JavaScript)"}
    if len(text) > PAGE_CHARS or len(body) > PAGE_BYTES:
        return {"page_text": text[:PAGE_CHARS], "page_truncated": True}
    return {"page_text": text}


def _public_address(host: str, flags: int = 0) -> str:
    """An address of `host`; raises `Unreadable` unless all of them are public."""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM, flags=flags)
    except (OSError, UnicodeError):
        raise Unreadable(f"{host} does not resolve") from None
    found = [str(info[4][0]).split("%")[0] for info in infos]
    for address in found:
        ip = ipaddress.ip_address(address)
        # Older Pythons call every IPv4-mapped IPv6 address public.
        if not (getattr(ip, "ipv4_mapped", None) or ip).is_global:
            raise Unreadable(f"{host} is not a public address")
    return next((a for a in found if ":" not in a), found[0])


def _check_host(host: str, pins: dict[str, str] | None) -> None:
    """Refuse a host on this machine or its network; behind a proxy, only localhost
    and IP addresses can be judged."""
    if pins is not None:
        # Pinned, so a second lookup cannot give the relay another address.
        pins[host] = _public_address(host)
    elif host == "localhost" or host.endswith(".localhost"):
        raise Unreadable(f"{host} is not a public address")
    elif ":" in host or host.rsplit(".", 1)[-1][:1].isdigit():
        _public_address(host, socket.AI_NUMERICHOST)


def _fetch(url: str, proxy_url: str, pins: dict[str, str] | None) -> tuple[bytes, str]:
    """The body of `url` and its content type."""
    deadline = time.monotonic() + PAGE_TIMEOUT_S
    # One session for all redirects: some sites set a cookie and redirect to themselves.
    # trust_env is off because NO_PROXY would bypass the proxy.
    with cr.Session(
        impersonate="chrome",
        proxies={"http": proxy_url, "https": proxy_url},
        trust_env=False,
    ) as http:
        for _ in range(REDIRECTS + 1):
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise Unreadable("not an http or https address")
            if not _NETLOC.fullmatch(parts.netloc):
                raise Unreadable("not a plain host name")
            _check_host(parts.hostname, pins)
            left_ms = max(int((deadline - time.monotonic()) * 1000), 1)
            # `timeout` does not cover a streamed body.
            http.curl_options[CurlOpt.TIMEOUT_MS] = left_ms
            response = http.get(url, allow_redirects=False, stream=True, timeout=left_ms / 1000)
            try:
                location = response.headers.get("location")
                if 300 <= response.status_code < 400 and location:
                    url = urljoin(url, location)
                    continue
                if response.status_code >= 400:
                    raise Unreadable(f"HTTP {response.status_code}")
                content_type = (response.headers.get("content-type") or "text/html").lower()
                if not content_type.startswith(_TYPES):
                    raise Unreadable(f"{content_type.split(';')[0]}, not a web page")
                body = bytearray()
                for chunk in response.iter_content():
                    body += chunk
                    if len(body) > PAGE_BYTES:
                        break
                return bytes(body), content_type
            finally:
                response.close()
    raise Unreadable(f"more than {REDIRECTS} redirects")


def _text(body: bytes, content_type: str) -> str:
    named = _CHARSET.search(content_type)
    charset = named.group(1) if named else None
    try:
        "".encode(charset or "utf-8")
    except LookupError:
        charset = None
    if content_type.startswith("text/plain"):
        return body.decode(charset or "utf-8", "replace")
    return readable(body, charset)


def readable(body: bytes, charset: str | None = None) -> str:
    """The main text of an HTML page, one block per line; <pre> keeps its layout."""
    if charset:  # Python knows more charsets than the parser
        body, charset = body.decode(charset, "replace").encode(), "utf-8"
    elif not _META.search(body[:4096]):
        charset = "utf-8"  # the parser defaults to Latin-1
    try:
        root = lxml_html.document_fromstring(body, parser=lxml_html.HTMLParser(encoding=charset))
    except (etree.ParserError, etree.XMLSyntaxError, LookupError):
        return ""
    # The main part is picked before anything is dropped: an unclosed tag in the
    # page's header can leave all of it nested in there.
    picked = root.xpath("//*[self::main or @role='main']")[:1]
    if not picked:
        articles = root.xpath("//article[not(ancestor::article or ancestor::aside)]")
        picked = articles if len(articles) == 1 else []
    for el in picked:
        if len(text := _lines(el)) >= _MAIN_MIN_CHARS:
            return text
    body_el = root.find("body")
    return _lines(root if body_el is None else body_el)


def _mark_lines(part: Any) -> None:
    """Drop menus, scripts and the like, and put the stand-ins in."""
    # Emptied, not removed: removing is quadratic on a page full of icons.
    for junk in list(part.iter(*_NOISE)):
        junk.clear(keep_tail=True)
    for path in _NOISE_PARTS:
        for junk in part.xpath(path):
            junk.clear(keep_tail=True)
    for el in part.iter(*_BLOCKS):
        el.text = _BREAK + _clean(el.text)
        el.tail = _BREAK + _clean(el.tail)
    for cell in part.iter("td", "th"):
        cell.tail = " " + _clean(cell.tail)
    for pre in part.xpath(".//pre[not(ancestor::pre)]"):
        code = _clean(pre.text_content()).expandtabs(4)
        pre.clear(keep_tail=True)
        pre.text = code.replace("\n", _BREAK).replace(" ", _SPACE)


def _clean(text: str | None) -> str:
    return _CONTROL.sub(" ", text or "")


def _lines(el: Any) -> str:
    _mark_lines(el)
    lines = (" ".join(line.split()) for line in el.text_content().split(_BREAK))
    return "\n".join(
        line.replace(_SPACE, " ").rstrip() for line in lines if line.strip(_SPACE + " ")
    )
