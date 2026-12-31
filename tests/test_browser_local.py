"""The real browser path against a page served from 127.0.0.1.

No network: a local server plays Google's front page and results page. It
checks the parts the fakes cannot - opening a results page, clearing a consent
wall and following "Next" - in an actual Patchright browser. Skipped when
Patchright or its browser is not installed.
"""

import os
import signal
import subprocess
import time

import fakegoogle
import pytest

patchright = pytest.importorskip("patchright.sync_api")

from urllib.parse import urlsplit  # noqa: E402

from serpmaven import browser, leftovers  # noqa: E402
from serpmaven.classify import classify  # noqa: E402


@pytest.fixture
def local_google(monkeypatch):
    server, base = fakegoogle.start()
    monkeypatch.setattr(browser, "HOME_URL", base + "/")
    yield base
    server.shutdown()


def test_search_opens_the_results_page_and_paginates(local_google):
    try:
        session = browser.BrowserSession(None, headless=True).__enter__()
    except Exception as exc:  # browser binary missing on this machine
        pytest.skip(f"no Patchright browser: {exc}")
    try:
        first = session.search("swim lessons")
        assert urlsplit(first.url).path == "/search" and "q=swim+lessons" in first.url
        assert classify("https://www.google.com/search", first.html).served
        assert {"load", "ready", "read"} <= set(first.timings)

        second = session.search("pool near me")
        assert "q=pool+near+me" in second.url
        assert "swim" not in urlsplit(second.url).query

        nxt = session.next_page()
        assert nxt is not None and "start=10" in nxt.url
        assert {"load", "ready", "read"} <= set(nxt.timings)
    finally:
        session.close()


def test_pages_past_the_sign_in_page_are_loaded_into_the_third(local_google):
    try:
        session = browser.BrowserSession(None, headless=True).__enter__()
    except Exception as exc:  # browser binary missing on this machine
        pytest.skip(f"no Patchright browser: {exc}")
    try:
        wall = session.open_results("swim lessons", 30)
        assert not classify("https://www.google.com/search", wall.html).served
        session.search("swim lessons")
        assert "start=10" in session.next_page().url
        assert "start=20" in session.next_page().url
        for start in (30, 40):
            page = session.next_page()
            assert f"start={start}" in page.url and "q=swim+lessons" in page.url
            assert "asearch" not in page.url
            assert "Deep result 1" in page.html
            assert classify("https://www.google.com/search", page.html).served
        assert session.next_page() is None
        # A new query starts over from its own first page.
        session.search("pool near me")
        assert "start=10" in session.next_page().url
    finally:
        session.close()


def test_a_stalled_loader_is_given_up(local_google, monkeypatch):
    try:
        session = browser.BrowserSession(None, headless=True).__enter__()
    except Exception as exc:  # browser binary missing on this machine
        pytest.skip(f"no Patchright browser: {exc}")
    try:
        session.open_results("stalled", 20)
        monkeypatch.setattr(browser, "NAV_TIMEOUT_MS", 200)
        with pytest.raises(Exception, match="[Tt]imed? ?out"):
            session.next_page()
    finally:
        session.close()


def test_blank_leaves_the_results_page_and_the_next_search_still_works(local_google):
    try:
        session = browser.BrowserSession(None, headless=True).__enter__()
    except Exception as exc:  # browser binary missing on this machine
        pytest.skip(f"no Patchright browser: {exc}")
    try:
        session.search("swim lessons")
        session.blank()
        assert session.page.url == "about:blank"
        after = session.search("pool near me")
        assert "q=pool+near+me" in after.url
        assert classify("https://www.google.com/search", after.html).served
    finally:
        session.close()


def test_a_search_clears_a_consent_wall_and_opens_the_results_again(local_google, monkeypatch):
    monkeypatch.setattr(fakegoogle, "CONSENT_ON_SEARCH", True)
    try:
        session = browser.BrowserSession(None, headless=True).__enter__()
    except Exception as exc:  # browser binary missing on this machine
        pytest.skip(f"no Patchright browser: {exc}")
    try:
        first = session.search("pool near me")
        assert first.consent_dismissed
        assert "q=pool+near+me" in first.url
        assert 'id="L2AGLb"' not in first.html  # the reopened page, not the walled one
        assert classify("https://www.google.com/search", first.html).served
        second = session.search("swim lessons")
        assert not second.consent_dismissed
    finally:
        session.close()


def test_donor_cookies_are_in_the_browser_before_the_first_page_and_survive_a_restart(local_google):
    # Google's cookies carry an expiry; a session cookie would not outlive the restart.
    import time

    try:
        browser.BrowserSession(None, headless=True).__enter__().close()
    except Exception as exc:  # browser binary missing on this machine
        pytest.skip(f"no Patchright browser: {exc}")
    donor = [
        {
            "name": "NID",
            "value": "donor",
            "domain": "127.0.0.1",
            "path": "/",
            "expires": time.time() + 86400,
        }
    ]
    session = browser.BrowserSession(None, headless=True, cookies=donor).__enter__()
    try:
        fakegoogle.COOKIES_SEEN.clear()
        session.visit(local_google + "/", 0)
        assert "NID=donor" in fakegoogle.COOKIES_SEEN[0]  # sent with the very first page
        session.suspend()
        session.resume()
        session.visit(local_google + "/", 0)
        assert "NID=donor" in fakegoogle.COOKIES_SEEN[-1]
    finally:
        session.close()


@pytest.mark.skipif(os.name != "nt", reason="elsewhere the browser ends with its driver")
def test_close_leaves_no_browser_when_the_driver_died():
    """A busy page outlives a killed driver on Windows; `close()` still ends it."""
    try:
        # The full browser: a page of the headless shell ends by itself.
        session = browser.BrowserSession(None, headless=True, channel="chromium").__enter__()
    except Exception as exc:
        if "Executable doesn't exist" not in str(exc):
            raise
        pytest.skip(f"no Patchright browser: {exc}")
    started = set()
    try:
        session.page.evaluate("setTimeout(() => { for (;;) {} }, 100)")
        time.sleep(0.5)
        driver = leftovers.driver_pid(session._pw)
        started = _started_by(driver)
        os.kill(driver, signal.SIGTERM)
        time.sleep(0.5)
    finally:
        session.close()
    assert started
    deadline = time.monotonic() + 15
    while (left := started & set(_processes())) and time.monotonic() < deadline:
        time.sleep(0.5)
    assert not left


def _processes() -> dict[tuple[int, str], int]:
    """(process id, start time) of every process and the id of its parent."""
    ask = (
        "Get-CimInstance Win32_Process | "
        'ForEach-Object { "$($_.ProcessId) $($_.ParentProcessId) $($_.CreationDate.Ticks)" }'
    )
    command = ["powershell", "-NoProfile", "-Command", ask]
    out = subprocess.run(command, capture_output=True, text=True, check=True).stdout
    rows = (line.split() for line in out.splitlines())
    return {(int(r[0]), r[2]): int(r[1]) for r in rows if len(r) == 3}


def _started_by(pid: int) -> set[tuple[int, str]]:
    """The processes below `pid`."""
    parents, found, above = _processes(), set(), {pid}
    while new := {key for key, parent in parents.items() if parent in above} - found:
        found |= new
        above = {key[0] for key in new}
    return found
