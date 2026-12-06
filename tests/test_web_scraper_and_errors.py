from __future__ import annotations

from maew.app import COMPACT_SIZE, EXPANDED_SIZE, MaewApp, _pick_ephemeral_port
from maew.models import SnapshotStatus
from maew.providers.base import format_scrape_error
from maew.providers.claude_web import ClaudeWebProvider
from maew.providers.codex import CodexProvider
from maew.tray import MaewTray


def test_compact_and_expanded_widths_match():
    assert EXPANDED_SIZE[0] == COMPACT_SIZE[0] == 328
    assert COMPACT_SIZE[1] < EXPANDED_SIZE[1]


def test_format_scrape_error_sanitizes_marshaled_invoke_and_traces():
    dotnet_err = RuntimeError(
        "(0x80004005): Not enough memory resources are available to process this command "
        "at System.Windows.Forms.Control.MarshaledInvoke(Control caller, Delegate method, Object[] args, Boolean synchronous) "
        "at System.Windows.Forms.Control.Invoke(Delegate method, Object[] args)"
    )
    msg = format_scrape_error("Claude", dotnet_err)
    assert msg == "Claude scrape failed (WebView2 busy — will retry)"
    assert "MarshaledInvoke" not in msg

    generic_err = RuntimeError("Something broke\n   at System.Foo.Bar()")
    assert format_scrape_error("Codex", generic_err) == "Codex scrape failed: Something broke"


def test_web_providers_emit_clean_error_on_marshaled_invoke():
    def boom(_url: str, _js: str):
        raise RuntimeError(
            "(0x80004005): Not enough memory resources are available to process this command "
            "at System.Windows.Forms.Control.MarshaledInvoke(Control caller)"
        )

    claude_snap = ClaudeWebProvider(boom).fetch()
    codex_snap = CodexProvider(boom).fetch()
    assert claude_snap.status == SnapshotStatus.ERROR
    assert claude_snap.error == "Claude scrape failed (WebView2 busy — will retry)"
    assert codex_snap.status == SnapshotStatus.ERROR
    assert codex_snap.error == "Codex scrape failed (WebView2 busy — will retry)"


def test_scrape_web_page_reuses_window_and_recovers_after_error(monkeypatch, tmp_path):
    monkeypatch.setenv("MAEW_DATA_DIR", str(tmp_path))

    created_windows: list[FakeWindow] = []
    fail_next_load = {"flag": False}

    class FakeEvent:
        def __init__(self) -> None:
            self._items = []
            self._set = True

        def __iadd__(self, fn):
            self._items.append(fn)
            return self

        def wait(self, timeout=None) -> bool:
            return self._set

    class FakeEvents:
        def __init__(self) -> None:
            self.loaded = FakeEvent()
            self.closed = FakeEvent()

    class FakeWindow:
        def __init__(self, url: str) -> None:
            self.urls = [url]
            self.events = FakeEvents()
            self.destroyed = False

        def load_url(self, url: str) -> None:
            if fail_next_load["flag"] and url != "about:blank":
                fail_next_load["flag"] = False
                raise RuntimeError("(0x80004005): Control.MarshaledInvoke")
            self.urls.append(url)

        def evaluate_js(self, _js: str):
            return {"ok": True, "url": self.urls[-1]}

        def destroy(self) -> None:
            self.destroyed = True

    def fake_create_window(_title, url, **_kwargs):
        win = FakeWindow(url)
        created_windows.append(win)
        return win

    monkeypatch.setattr("maew.app.webview.create_window", fake_create_window)

    app = MaewApp()
    # Speed up post-load delay in unit test
    monkeypatch.setattr(app._stop_event, "wait", lambda _s: False)

    res1 = app._scrape_web_page("https://claude.ai/settings/usage", "js")
    res2 = app._scrape_web_page("https://chatgpt.com/codex/settings/usage", "js")
    assert res1 == {"ok": True, "url": "https://claude.ai/settings/usage"}
    assert res2 == {"ok": True, "url": "https://chatgpt.com/codex/settings/usage"}
    # Single hidden window reused across both scrapes, idled back to about:blank each time
    assert len(created_windows) == 1
    assert created_windows[0].urls == [
        "https://claude.ai/settings/usage",
        "about:blank",
        "https://chatgpt.com/codex/settings/usage",
        "about:blank",
    ]

    # Simulate MarshaledInvoke failure on reuse -> destroys broken window, recreates on next call
    fail_next_load["flag"] = True
    try:
        app._scrape_web_page("https://claude.ai/settings/usage", "js")
        assert False, "Expected exception to propagate to provider"
    except RuntimeError:
        pass
    assert created_windows[0].destroyed is True
    assert app._scraper_window is None

    res3 = app._scrape_web_page("https://claude.ai/settings/usage", "js")
    assert res3 == {"ok": True, "url": "https://claude.ai/settings/usage"}
    assert len(created_windows) == 2


def test_pick_ephemeral_port_avoids_default_cached_port():
    port = _pick_ephemeral_port()
    assert isinstance(port, int)
    assert 1024 <= port <= 65535
    assert port != 42001


def test_minimize_window_and_tray_notify(monkeypatch, tmp_path):
    monkeypatch.setenv("MAEW_DATA_DIR", str(tmp_path))
    app = MaewApp()

    called = {"minimize": 0}

    class FakeMainWin:
        def minimize(self) -> None:
            called["minimize"] += 1

    app._window = FakeMainWin()  # type: ignore[assignment]
    app.minimize_window()
    assert called["minimize"] == 1

    notified: list[tuple[str, str | None]] = []
    tray = MaewTray(
        skin="orange",
        on_toggle=lambda: None,
        on_refresh=lambda: None,
        on_compact=lambda: None,
        on_quit=lambda: None,
    )
    monkeypatch.setattr(
        tray._icon,
        "notify",
        lambda message, title=None: notified.append((message, title)),
    )
    tray.notify("Claude quota reset!", "7d reset to 0%")
    assert notified == [("7d reset to 0%", "Claude quota reset!")]
