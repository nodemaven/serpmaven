"""The sources of an AI Overview, read from the results page itself.

A script on the page holds the full list, the one "Show all" opens: a site and a
/goto redirect per source. The cards drawn next to the answer come with data that
adds a title and a snippet. The /goto tokens differ between the two, so they are
joined by site, and only where a site appears once on both sides: two videos from
one site cannot be told apart.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import urljoin, urlsplit

from lxml import etree
from lxml import html as lxml_html

#: A script that fills an element of the page: `[{id:'X'},function(){jsl.dh(this.id,"<markup>"`.
_FILLS = re.compile(
    r"\[\{id:'([\w-]+)'\},function\(\)\{jsl\.dh\(this\.id,\"((?:[^\"\\]|\\.)*)\"", re.DOTALL
)
_ESCAPE = re.compile(
    r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|u\{(?:0*)(10[0-9a-fA-F]{4}|[0-9a-fA-F]{1,5})\}|(.))",
    re.DOTALL,
)
_SITE = re.compile(r"(?:[\w-]+\.)+[\w-]{2,}")


def overview_references(root, heading, base_url: str) -> list[dict[str, Any]]:
    """The sources of the AI Overview under `heading`, in Google's order."""
    region = _region(heading)
    cards = _cards(region)
    listed = _listed(root, region)
    found = [dict(item) for item in listed or cards]
    if listed:
        _join(found, cards)
    return [
        {
            "position": n,
            **{k: item[k] for k in ("title", "snippet") if item.get(k)},
            "source": item["source"],
            "link": None,
            "redirect_link": urljoin(base_url, item["goto"]),
        }
        for n, item in enumerate(found, 1)
    ]


def _region(heading):
    """The widest ancestor of the heading that holds no web result."""
    region = heading
    while (parent := region.getparent()) is not None and not parent.xpath(".//a[.//h3]"):
        region = parent
    return region


def _join(found: list[dict[str, Any]], cards: list[dict[str, Any]]) -> None:
    """Give each listed source the title and snippet of its site's card, where the
    site appears once on both sides, and append cards of sites not listed."""
    known = [item["source"] for item in found]
    sites = [card["source"] for card in cards]
    for card in cards:
        site = card["source"]
        if site not in known:
            found.append(dict(card))
        elif known.count(site) == 1 and sites.count(site) == 1:
            found[known.index(site)].update(title=card["title"], snippet=card["snippet"])


def _listed(root, region) -> list[dict[str, Any]]:
    """The full list, from the script that fills an element of the region."""
    ids = set(region.xpath(".//@id"))
    for script in root.iter("script"):
        text = script.text or ""
        if "jsl.dh" not in text or "/goto?" not in text:
            continue
        for ident, body in _FILLS.findall(text):
            if ident not in ids or "/goto?" not in body:
                continue
            if items := _list_items(_unescape(body)):
                return items
    return []


def _list_items(markup: str) -> list[dict[str, Any]]:
    items = []
    try:
        block = lxml_html.fragment_fromstring(markup, create_parent="div")
    except (AssertionError, etree.ParserError):  # not a fragment, or an empty one
        return []
    for li in block.iter("li"):
        goto = li.xpath(".//a[starts-with(@href, '/goto?')]/@href")
        site = next((t for t in map(str.strip, li.itertext()) if _SITE.fullmatch(t)), None)
        if goto and site:
            items.append({"source": _bare(site), "goto": goto[0]})
    return items


def _cards(region) -> list[dict[str, Any]]:
    """The cards, from the data in the region's comments."""
    cards: dict[str, dict[str, Any]] = {}
    for comment in region.iter(etree.Comment):
        text = comment.text or ""
        start = text.find("|[")
        if start < 0 or "faviconV2" not in text:
            continue
        try:
            data = json.loads(html.unescape(text[start + 1 :]))
        except (ValueError, RecursionError):
            continue
        for row in _rows(data):
            if card := _card(row):
                cards.setdefault(card["goto"], card)
    return list(cards.values())


def _rows(value: Any) -> Iterator[list[Any]]:
    todo = [value]
    while todo:
        row = todo.pop()
        if isinstance(row, list):
            yield row
            todo.extend(reversed(row))


def _card(row: list[Any]) -> dict[str, Any] | None:
    """`[title, snippet, icon, site, names, goto, ...]`"""
    if len(row) < 6 or not all(isinstance(row[n], str) for n in (0, 1, 2, 3, 5)):
        return None
    site = _site(row[3])
    if "faviconV2" not in row[2] or not row[5].startswith("/goto?") or not site:
        return None
    return {"title": row[0], "snippet": row[1], "source": site, "goto": row[5]}


def _site(url: str) -> str | None:
    """The host of an absolute http(s) URL without `www.`, or None."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return None
    return _bare(host) if host and parts.scheme in ("http", "https") else None


def _bare(host: str) -> str:
    return host.lower().removeprefix("www.")


_CONTROLS = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}


def _unescape(text: str) -> str:
    """`text` with the escapes of a JavaScript string literal decoded."""

    def one(match: re.Match[str]) -> str:
        code = match[1] or match[2] or match[3]
        return chr(int(code, 16)) if code else _CONTROLS.get(match[4], match[4])

    return _ESCAPE.sub(one, text)
