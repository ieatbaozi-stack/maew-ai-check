from __future__ import annotations

import sys

from maew.app import (
    COMPACT_SIZE,
    EXPANDED_SIZE,
    MaewApp,
    _acquire_single_instance_mutex,
    _make_scraper_window_stealth_visible,
    _pick_ephemeral_port,
)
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

    def fake_create_window(_title, url, **kwargs):
        win = FakeWindow(url)
        win.create_kwargs = kwargs  # type: ignore[attr-defined]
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
    assert created_windows[0].create_kwargs["x"] == -32000  # type: ignore[attr-defined]
    assert created_windows[0].create_kwargs["y"] == -32000  # type: ignore[attr-defined]
    assert created_windows[0].create_kwargs["frameless"] is True  # type: ignore[attr-defined]
    assert created_windows[0].create_kwargs["focus"] is False  # type: ignore[attr-defined]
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

    # Simulate timeout on reused window -> must destroy reused window and raise TimeoutError
    created_windows[1].events.loaded._set = False
    try:
        app._scrape_web_page("https://claude.ai/settings/usage", "js")
        assert False, "Expected TimeoutError when reused window times out"
    except TimeoutError:
        pass
    assert created_windows[1].destroyed is True
    assert app._scraper_window is None

    # Simulate evaluate_js stuck on about:blank or __retry -> retries, then destroys window & raises TimeoutError
    created_windows[1].events.loaded._set = True

    def fake_create_blank(_title, url, **_kwargs):
        win = FakeWindow(url)
        win.evaluate_js = lambda _js: {"__retry": True, "url": "https://claude.ai/settings/usage"}  # type: ignore[method-assign]
        created_windows.append(win)
        return win

    monkeypatch.setattr("maew.app.webview.create_window", fake_create_blank)
    try:
        app._scrape_web_page("https://claude.ai/settings/usage", "js")
        assert False, "Expected TimeoutError when __retry never resolves"
    except TimeoutError:
        pass
    assert created_windows[2].destroyed is True
    assert app._scraper_window is None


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


def test_stealth_visibility_and_single_instance_mutex():
    class _NoNative:
        pass

    # Gracefully no-ops when native WinForms form is absent
    _make_scraper_window_stealth_visible(_NoNative())  # type: ignore[arg-type]

    if sys.platform == "win32":
        import ctypes

        name = "Local\\maew-usage-test-mutex-bb5af253"
        h1 = _acquire_single_instance_mutex(name)
        assert h1 is not None
        try:
            # Second acquisition while held returns None after short deadline
            # Verify via a quick direct check using CreateMutexW without waiting 2s
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            ctypes.set_last_error(0)
            h2 = kernel32.CreateMutexW(None, False, name)
            err = ctypes.get_last_error()
            if h2:
                kernel32.CloseHandle(h2)
            assert err == 183
        finally:
            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(h1))


def test_stealth_visibility_preserves_exstyle_and_global_windll():
    if sys.platform != "win32":
        return
    import ctypes
    import clr

    clr.AddReference("System.Windows.Forms")
    import System.Windows.Forms as WinForms  # type: ignore[import-not-found]

    form = WinForms.Form()
    form.FormBorderStyle = getattr(WinForms.FormBorderStyle, "None")

    class _FakeWin:
        def __init__(self, native):
            self.native = native

    orig_argtypes = ctypes.windll.user32.SetWindowPos.argtypes
    try:
        _make_scraper_window_stealth_visible(_FakeWin(form))  # type: ignore[arg-type]
        assert ctypes.windll.user32.SetWindowPos.argtypes == orig_argtypes

        u32 = ctypes.WinDLL("user32")
        hwnd = int(form.Handle.ToInt64())
        exstyle = u32.GetWindowLongW(hwnd, -20)
        assert exstyle & 0x00000080  # WS_EX_TOOLWINDOW
        assert exstyle & 0x08000000  # WS_EX_NOACTIVATE
        assert not (exstyle & 0x00040000)  # WS_EX_APPWINDOW cleared
        assert form.Opacity == 0.0
    finally:
        form.Dispose()
