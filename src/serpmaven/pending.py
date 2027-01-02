"""Result links resolving after a page is read: the job that fills them, and the
records a caller holds while they come in."""

from __future__ import annotations

import contextlib
import copy
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from concurrent.futures import wait as wait_futures
from typing import Any

from .errors import describe_error
from .reading import read_pages


def _fill_links(
    resolver,
    record: dict[str, Any],
    page: str = "",
    client=None,
    limit: int | None = None,
    failed: Callable[..., None] | None = None,
    deep: int = 0,
    top_up: bool = False,
) -> None:
    """A record's links: on the exit its page came from, through each result's
    ping URL, then from the resolver's own exit for whatever is left. With
    `limit`, only the first that many organic results are asked; with `top_up`
    as well, the next results are asked for each of those whose link did not
    resolve, until `limit` links are in or the page has no results left. A step
    that raises is reported to `failed(step=, error=)`; the links it did not
    reach stay unresolved. With `deep`, the first that many results are then
    opened for their text (see `reading`)."""
    mark = time.monotonic()
    results = record.get("organic_results") or []
    batch = results if limit is None else results[:limit]
    asked = len(batch)

    def report(step: str, exc: Exception) -> None:
        if failed is not None:
            failed(step=step, error=describe_error(exc))

    exit_open = client is not None
    page_state: dict[str, bool] = {}  # what the page's pings showed, kept across batches
    try:
        while batch:
            if exit_open:
                try:
                    # Once the page's exit refused or failed, later batches skip it.
                    exit_open = (
                        resolver.fill_from_pings(batch, page, client.get, page_state) is not False
                    )
                except Exception as exc:  # whatever is left goes to the /goto resolver below
                    exit_open = False
                    report("pings", exc)
            try:
                resolver.fill(batch)
            except Exception as exc:
                report("goto", exc)
            if not top_up or limit is None:
                break
            missing = limit - sum(1 for r in results[:asked] if r.get("link"))
            batch = results[asked : asked + max(missing, 0)]
            asked += len(batch)
    finally:
        if client is not None:
            client.close()
    with getattr(resolver, "lock", None) or contextlib.nullcontext():
        timings = record["search_metadata"].setdefault("timings", {})
        timings["links"] = round(time.monotonic() - mark, 2)
    if deep:
        _open_pages(resolver, record, deep, report)


def _open_pages(resolver, record: dict[str, Any], deep: int, report: Callable[..., None]) -> None:
    mark = time.monotonic()
    try:
        read_pages(resolver, record.get("organic_results") or [], deep)
    except Exception as exc:
        report("pages", exc)
    with getattr(resolver, "lock", None) or contextlib.nullcontext():
        record["search_metadata"]["timings"]["pages"] = round(time.monotonic() - mark, 2)


class PendingLinks:
    """A query's records, read, while their links go on resolving on the link
    threads.

    `wait()` blocks until every link is in or a deadline passes; `snapshot()`
    is the records as they stand, safe to serialize while links are still
    being written into them: a copy, made under the resolver's lock, with
    `search_metadata.links_pending` on each record whose links are not all in.
    `limit` is the number of links asked for (None: all results). With top-up
    the job may ask results past `limit` in place of failed ones, and
    `links_pending` stays the count of those `limit` links still missing.
    """

    def __init__(
        self,
        records: list[dict[str, Any]],
        jobs: dict[int, Future] | None = None,
        lock: Any = None,
        limit: int | None = None,
    ) -> None:
        self.records = records
        #: Index into `records` -> the job filling that record's links.
        self._jobs = jobs or {}
        self.lock = lock or threading.Lock()
        self.limit = limit

    def done(self) -> bool:
        return all(job.done() for job in self._jobs.values())

    def wait(self, timeout: float | None = None) -> bool:
        """True once every link is in, False if `timeout` seconds passed first."""
        if not self._jobs:
            return True
        finished, _ = wait_futures(list(self._jobs.values()), timeout=timeout)
        return len(finished) == len(self._jobs)

    def snapshot(self) -> list[dict[str, Any]]:
        if self.done():
            return self.records
        with self.lock:
            out = copy.deepcopy(self.records)
            for index, job in self._jobs.items():
                if not job.done():
                    pending = _unresolved(out[index], self.limit)
                    out[index]["search_metadata"]["links_pending"] = pending
        return out


def _unresolved(record: dict[str, Any], limit: int | None = None) -> int:
    """Results among the first `limit` (all with None) still waiting for a link."""
    results = (record.get("organic_results") or [])[:limit]
    return sum(
        1 for r in results if r.get("link") is None and "/goto?" in (r.get("redirect_link") or "")
    )
