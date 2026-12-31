"""Main application controller: frameless Edge WebView2 widget + Tray + Serial Provider Runner."""

from __future__ import annotations

import ctypes
import json
import logging
import socket
import sys
import threading
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import webview

from . import __version__
from .config import VALID_CAT_SKINS, AppConfig, app_data_dir, webview_storage_dir
from .models import SnapshotStatus, UsageSnapshot
from .providers import (
    AntigravityProvider,
    ClaudeCodeLocalProvider,
    ClaudeWebProvider,
    CodexProvider,
    CopilotProvider,
    MiniMaxProvider,
    OpenCodeGoProvider,
    OpenRouterProvider,
    ProviderRegistry,
)
from .providers.claude_web import CLAUDE_LOGIN_URL, CLAUDE_USAGE_URL
from .providers.codex import CODEX_LOGIN_URL, CODEX_USAGE_URL
from .reset_alerts import ResetAlert, ResetTracker
from .scanner import scan_local_harnesses
from .scheduler import AdaptiveScheduler, IdleReturnDetector, get_os_idle_seconds
from .secrets import SecretStore
from .tray import MaewTray

log = logging.getLogger("maew.app")

EXPANDED_SIZE = (328, 442)
COMPACT_SIZE = (328, 88)

ALLOWED_SECRET_KEYS = frozenset(
    {"github_pat", "openrouter_key", "opencode_go_key", "minimax_key"}
)

WEB_LOGIN_TARGETS: dict[str, tuple[str, str, str, str]] = {
    "claude_web": ("Claude", CLAUDE_LOGIN_URL, CLAUDE_USAGE_URL, "claude.ai"),
    "codex": ("Codex (ChatGPT)", CODEX_LOGIN_URL, CODEX_USAGE_URL, "chatgpt.com"),
}


def _frontend_index_path() -> str:
    return str((Path(__file__).resolve().parent / "frontend" / "index.html"))


def _pick_ephemeral_port() -> int:
    """Pick a fresh localhost port per launch so WebView2 never serves stale cached UI assets."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _app_icon_path() -> str | None:
    candidate = Path(__file__).resolve().parent / "assets" / "maew-usage.ico"
    return str(candidate) if candidate.is_file() else None


def _set_windows_app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("maew.usage.app.1")
    except Exception:  # noqa: BLE001
        pass


def _apply_windows_taskbar_icon(window: webview.Window) -> list[int]:
    """Apply WM_SETICON directly to the live WinForms HWND after frameless init."""
    if sys.platform != "win32":
        return []
    ico_path = _app_icon_path()
    if not ico_path:
        return []
    try:
        native = getattr(window, "native", None)
        if native is None:
            return []
        hwnd = int(native.Handle.ToInt64())
        if not hwnd:
            return []

        user32 = ctypes.WinDLL("user32")
        user32.LoadImageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.LoadImageW.restype = ctypes.c_void_p
        user32.SendMessageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        ]
        user32.SendMessageW.restype = ctypes.c_ssize_t

        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x0010
        WM_SETICON = 0x0080
        ICON_SMALL = 0
        ICON_BIG = 1

        handles: list[int] = []
        h_small = user32.LoadImageW(None, ico_path, IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
        h_big = user32.LoadImageW(None, ico_path, IMAGE_ICON, 48, 48, LR_LOADFROMFILE)
        if h_small:
            user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, h_small)
            handles.append(int(h_small))
        if h_big:
            user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, h_big)
            handles.append(int(h_big))
        return handles
    except Exception as exc:  # noqa: BLE001
        log.debug("Failed to apply taskbar icon: %s", exc)
        return []


def _make_scraper_window_stealth_visible(window: webview.Window) -> None:
    """Show the off-screen scraper HWND without activating it or adding a taskbar button.

    Edge WebView2 suspends/throttles pages (including claude.ai/settings/usage)
    when ``document.visibilityState === 'hidden'``. Showing the already-created
    WinForms form with ``WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`` and ``Opacity = 0``
    keeps ``visibilityState === 'visible'`` while remaining invisible and
    focus-neutral. Never mutate ``Form.ShowInTaskbar`` here because WinForms
    ``RecreateHandle()`` aborts ``EnsureCoreWebView2Async`` (``0x80004004``).
    """
    if sys.platform != "win32":
        return
    native = getattr(window, "native", None)
    if native is None:
        return

    def _apply() -> None:
        if getattr(native, "IsDisposed", False):
            return
        hwnd = int(native.Handle.ToInt64())
        if not hwnd:
            return
        GWL_EXSTYLE = -20
        WS_EX_TOOLWINDOW = 0x00000080
        WS_EX_NOACTIVATE = 0x08000000
        WS_EX_APPWINDOW = 0x00040000
        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_NOZORDER = 0x0004
        SWP_NOACTIVATE = 0x0010
        SWP_FRAMECHANGED = 0x0020
        SW_SHOWNA = 8

        # Apply Opacity before SetWindowLongW because WinForms UpdateStyles()
        # resets GWL_EXSTYLE back to CreateParams.ExStyle when Opacity changes.
        native.Opacity = 0.0

        user32 = ctypes.WinDLL("user32")
        user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
        user32.SetWindowLongW.restype = ctypes.c_long
        user32.SetWindowPos.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.SetWindowPos.restype = ctypes.c_bool
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.ShowWindow.restype = ctypes.c_bool

        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        style = (style | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE) & ~WS_EX_APPWINDOW
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
        user32.SetWindowPos(
            hwnd,
            None,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
        user32.ShowWindow(hwnd, SW_SHOWNA)

    try:
        if getattr(native, "InvokeRequired", False):
            from System import Func, Type

            native.Invoke(Func[Type](_apply))
        else:
            _apply()
    except Exception as exc:  # noqa: BLE001
        log.debug("Failed to apply stealth visibility to scraper window: %s", exc)


def _acquire_single_instance_mutex(name: str = "Local\\maew-usage-instance-lock") -> int | None:
    """Acquire a Windows named mutex to prevent concurrent WebView2 profile locks (0x800700AA)."""
    if sys.platform != "win32":
        return 1
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_bool

        ERROR_ALREADY_EXISTS = 183
        deadline = time.monotonic() + 2.0
        while True:
            ctypes.set_last_error(0)
            handle = kernel32.CreateMutexW(None, False, name)
            err = ctypes.get_last_error()
            if handle and err != ERROR_ALREADY_EXISTS:
                return int(handle)
            if handle:
                kernel32.CloseHandle(handle)
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.25)
    except Exception as exc:  # noqa: BLE001
        log.debug("Single-instance mutex check skipped: %s", exc)
        return 1


def _focus_existing_window(title: str = "maew usage") -> None:
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.WinDLL("user32")
        user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
        user32.FindWindowW.restype = ctypes.c_void_p
        user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
        user32.IsWindowVisible.restype = ctypes.c_bool
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        user32.SetForegroundWindow.restype = ctypes.c_bool
        hwnd = user32.FindWindowW(None, title)
        if hwnd and user32.IsWindowVisible(hwnd):
            user32.SetForegroundWindow(hwnd)
    except Exception:  # noqa: BLE001
        pass


def _setup_logging() -> None:
    log_dir = app_data_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "maew.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_file, encoding="utf-8")],
    )


class JsApi:
    """Exposed safely to the local frontend via window.pywebview.api."""

    def __init__(self, app: MaewApp) -> None:
        self._app = app

    def get_state(self) -> dict[str, Any]:
        return self._app.build_frontend_state()

    def refresh_now(self) -> dict[str, Any]:
        self._app.request_refresh(manual=True)
        return {"ok": True}

    def set_compact(self, compact: bool) -> dict[str, Any]:
        self._app.set_compact(bool(compact))
        return {"ok": True}

    def set_cat_skin(self, skin: str) -> dict[str, Any]:
        self._app.set_cat_skin(skin)
        return {"ok": True}

    def toggle_always_on_top(self) -> dict[str, Any]:
        val = self._app.toggle_always_on_top()
        return {"always_on_top": val}

    def hide_to_tray(self) -> dict[str, Any]:
        self._app.hide_window()
        return {"ok": True}

    def minimize_window(self) -> dict[str, Any]:
        self._app.minimize_window()
        return {"ok": True}

    def dismiss_reset_alert(self, alert_id: str | None = None) -> dict[str, Any]:
        self._app.dismiss_reset_alert(alert_id)
        return {"ok": True}

    def scan_providers(self) -> dict[str, Any]:
        return self._app.scan_providers()

    def set_provider_secret(self, key_name: str, value: str | None) -> dict[str, Any]:
        ok = self._app.set_provider_secret(key_name, value)
        return {"ok": ok, "saved_keys": self._app.saved_key_flags()}

    def open_web_login(self, provider_id: str) -> dict[str, Any]:
        self._app.open_web_login(provider_id)
        return {"ok": True}

    def clear_web_session(self, provider_id: str) -> dict[str, Any]:
        self._app.clear_web_session(provider_id)
        return {"ok": True}

    # Backwards-compatible aliases
    def open_claude_login(self) -> dict[str, Any]:
        return self.open_web_login("claude_web")

    def clear_claude_session(self) -> dict[str, Any]:
        return self.clear_web_session("claude_web")

    def save_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        self._app.apply_settings_patch(patch)
        return self._app.build_frontend_state()


class MaewApp:
    def __init__(self) -> None:
        self._config = AppConfig.load()
        self._secrets = SecretStore(app_data_dir())
        self._scheduler = AdaptiveScheduler(
            active_minutes=self._config.active_refresh_minutes,
            max_minutes=self._config.idle_max_refresh_minutes,
        )
        self._idle_detector = IdleReturnDetector()
        self._reset_tracker = ResetTracker(app_data_dir() / "reset_state.json")
        self._registry = ProviderRegistry()
        self._snapshots: dict[str, UsageSnapshot] = {}
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._scrape_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._refreshing = False
        self._manual_pending = True
        self._next_refresh_at: datetime | None = None
        self._last_updated: datetime | None = None
        self._visible = True
        self._window: webview.Window | None = None
        self._scraper_window: webview.Window | None = None
        self._login_window: webview.Window | None = None
        self._tray: MaewTray | None = None
        self._instance_mutex: int | None = None

        self._rebuild_providers()

    def _rebuild_providers(self) -> None:
        self._registry = ProviderRegistry()
        cfg = self._config.providers

        if cfg.claude_web:
            self._registry.register(ClaudeWebProvider(self._scrape_web_page))
        if cfg.claude_code:
            self._registry.register(ClaudeCodeLocalProvider(log_root=cfg.claude_log_root))
        if cfg.antigravity:
            self._registry.register(
                AntigravityProvider(
                    cli_path=cfg.antigravity_cli_path,
                    show_gemini=cfg.antigravity_show_gemini,
                    show_third_party=cfg.antigravity_show_third_party,
                )
            )
        if cfg.codex:
            self._registry.register(CodexProvider(self._scrape_web_page))
        if cfg.copilot:
            self._registry.register(
                CopilotProvider(
                    key_loader=lambda: self._secrets.get("github_pat"),
                    username=cfg.copilot_username,
                    billing_org=cfg.copilot_billing_org,
                    monthly_quota=cfg.copilot_monthly_quota,
                )
            )
        if cfg.openrouter:
            self._registry.register(
                OpenRouterProvider(
                    key_loader=lambda: self._secrets.get("openrouter_key"),
                    daily_budget=cfg.openrouter_daily_budget,
                )
            )
        if cfg.opencode_go:
            self._registry.register(
                OpenCodeGoProvider(key_loader=lambda: self._secrets.get("opencode_go_key"))
            )
        if cfg.minimax:
            self._registry.register(
                MiniMaxProvider(
                    key_loader=lambda: self._secrets.get("minimax_key"),
                    region=cfg.minimax_region,
                )
            )

    def scan_providers(self) -> dict[str, Any]:
        return scan_local_harnesses(self._secrets)

    def saved_key_flags(self) -> dict[str, bool]:
        return {k: bool(self._secrets.get(k)) for k in ALLOWED_SECRET_KEYS}

    def set_provider_secret(self, key_name: str, value: str | None) -> bool:
        if key_name not in ALLOWED_SECRET_KEYS:
            return False
        cleaned = value.strip() if isinstance(value, str) else None
        self._secrets.set(key_name, cleaned or None)
        self.request_refresh(manual=True)
        return True

    # ----- Isolated WebView2 scraping & login (Claude.ai & Codex/ChatGPT) -----

    def _destroy_scraper_window(self) -> None:
        win = self._scraper_window
        self._scraper_window = None
        if win is None:
            return
        try:
            win.destroy()
        except Exception:  # noqa: BLE001
            pass

    def _ensure_scraper_window(self, initial_url: str) -> tuple[webview.Window | None, bool]:
        if self._scraper_window is not None:
            return self._scraper_window, False

        win = webview.create_window(
            "maew sync",
            url=initial_url,
            width=1280,
            height=900,
            x=-32000,
            y=-32000,
            frameless=True,
            shadow=False,
            focus=False,
            hidden=True,
        )
        if win is None:
            return None, False

        def _on_closed() -> None:
            if self._scraper_window is win:
                self._scraper_window = None

        win.events.closed += _on_closed
        _make_scraper_window_stealth_visible(win)
        self._scraper_window = win
        return win, True

    def _scrape_web_page(self, url: str, extractor_js: str) -> dict[str, Any] | None:
        if self._stop_event.is_set() or self._login_window is not None:
            return None

        host = urlparse(url).netloc
        with self._scrape_lock:
            if self._stop_event.is_set() or self._login_window is not None:
                return None

            created = False
            try:
                win, created = self._ensure_scraper_window(url)
                if win is None:
                    return None

                if not created:
                    win.load_url(url)

                if not win.events.loaded.wait(timeout=25.0):
                    log.warning("Hidden WebView2 timed out loading %s", host)
                    self._destroy_scraper_window()
                    raise TimeoutError(f"Timed out loading {host}")

                if self._stop_event.wait(3.5):
                    return None

                result = None
                for _attempt in range(8):
                    if self._stop_event.is_set():
                        return None
                    try:
                        result = win.evaluate_js(extractor_js)
                    except Exception as exc:  # noqa: BLE001
                        lower = str(exc).lower()
                        if any(
                            tok in lower
                            for tok in ("0x80004005", "marshaledinvoke", "not enough memory", "disposed")
                        ):
                            raise
                        log.debug("Web extractor eval retry: %s", exc)
                        result = None
                    if isinstance(result, dict):
                        page_url = str(result.get("url") or "").lower()
                        if not result.get("__retry") and page_url != "about:blank":
                            return result
                    if self._stop_event.wait(1.2):
                        return None

                if isinstance(result, dict) and (
                    result.get("__retry") or str(result.get("url") or "").lower() == "about:blank"
                ):
                    log.warning("Hidden WebView2 timed out waiting for %s usage rows", host)
                    self._destroy_scraper_window()
                    raise TimeoutError(f"Usage page on {host} did not finish rendering")
                return result if isinstance(result, dict) else None
            except TimeoutError:
                raise
            except Exception:
                log.exception("Hidden WebView2 error scraping %s — resetting scraper window", host)
                self._destroy_scraper_window()
                raise
            finally:
                if self._scraper_window is not None and not self._stop_event.is_set():
                    try:
                        self._scraper_window.load_url("about:blank")
                        if not self._scraper_window.events.loaded.wait(timeout=3.0):
                            log.debug("Scraper window did not idle to about:blank; resetting")
                            self._destroy_scraper_window()
                    except Exception:  # noqa: BLE001
                        log.debug("Failed to idle scraper window; will recreate on next scrape")
                        self._destroy_scraper_window()

    def open_web_login(self, provider_id: str) -> None:
        target = WEB_LOGIN_TARGETS.get(provider_id)
        if target is None:
            return
        label, login_url, _usage_url, expected_host = target

        if self._login_window is not None:
            try:
                self._login_window.show()
            except Exception:  # noqa: BLE001
                pass
            return

        win = webview.create_window(
            f"Sign in to {label} — maew usage",
            url=login_url,
            width=520,
            height=680,
            resizable=True,
            on_top=False,
        )
        if win is None:
            return
        self._login_window = win

        def _on_closed() -> None:
            self._login_window = None
            self.request_refresh(manual=True)

        win.events.closed += _on_closed

        def _watch_login() -> None:
            deadline = time.monotonic() + 300.0
            while (
                self._login_window is win
                and not self._stop_event.is_set()
                and time.monotonic() < deadline
            ):
                time.sleep(1.0)
                try:
                    current = win.get_current_url() or ""
                except Exception:  # noqa: BLE001
                    break
                parsed = urlparse(current)
                path = (parsed.path or "").lower()
                if (
                    parsed.hostname == expected_host
                    and path
                    and not path.startswith("/login")
                    and not path.startswith("/auth/login")
                    and not path.startswith("/logout")
                    and not path.startswith("/oauth")
                ):
                    time.sleep(1.5)
                    try:
                        win.destroy()
                    except Exception:  # noqa: BLE001
                        pass
                    break

        threading.Thread(target=_watch_login, name=f"maew-login-{provider_id}", daemon=True).start()

    def clear_web_session(self, provider_id: str) -> None:
        target = WEB_LOGIN_TARGETS.get(provider_id)
        if target is None:
            return
        label, _login_url, usage_url, _host = target

        def _clear() -> None:
            with self._scrape_lock:
                self._destroy_scraper_window()
                win = webview.create_window(
                    "maew clear session",
                    url=usage_url,
                    width=400,
                    height=300,
                    hidden=True,
                )
                if win is not None:
                    try:
                        time.sleep(1.0)
                        win.clear_cookies()
                    except Exception:  # noqa: BLE001
                        pass
                    finally:
                        try:
                            win.destroy()
                        except Exception:  # noqa: BLE001
                            pass
            with self._lock:
                self._snapshots[provider_id] = UsageSnapshot(
                    provider=provider_id,
                    display_name=label.split(" ")[0],
                    status=SnapshotStatus.AUTH_REQUIRED,
                    error=f"Session cleared — click Connect to sign in to {label}",
                )
            self._push_state()

        threading.Thread(target=_clear, name=f"maew-clear-{provider_id}", daemon=True).start()

    # ----- State & UI synchronization -----

    def build_frontend_state(self) -> dict[str, Any]:
        with self._lock:
            snaps = {k: v.to_dict() for k, v in self._snapshots.items()}
            refreshing = self._refreshing
            next_at = self._next_refresh_at
            updated = self._last_updated
            alerts = [a.to_dict() for a in self._reset_tracker.active_alerts()]

        next_label = "--"
        if next_at is not None:
            mins = max(1, int(round((next_at - datetime.now()).total_seconds() / 60.0)))
            next_label = f"{mins}m"

        return {
            "version": __version__,
            "config": self._config.to_dict(),
            "saved_keys": self.saved_key_flags(),
            "snapshots": snaps,
            "reset_alerts": alerts,
            "refreshing": refreshing,
            "next_refresh_label": next_label,
            "updated_label": updated.strftime("%H:%M") if updated else "starting...",
        }

    def _push_state(self) -> None:
        if self._window is None or self._stop_event.is_set():
            return
        payload = json.dumps(self.build_frontend_state())
        try:
            self._window.evaluate_js(
                f"window.maewReceiveState && window.maewReceiveState({payload});"
            )
        except Exception:  # noqa: BLE001
            pass
        self._update_tray_tooltip()

    def _update_tray_tooltip(self) -> None:
        if self._tray is None:
            return
        parts = [f"maew usage {__version__}"]
        with self._lock:
            for snap in self._snapshots.values():
                if snap.status != SnapshotStatus.OK:
                    continue
                peak = snap.max_percent()
                if peak is not None:
                    peak_str = "<1%" if 0 < peak < 1 else f"{peak:.0f}%"
                    parts.append(f"{snap.display_name}: {peak_str}")
        self._tray.update(tooltip=" | ".join(parts))

    # ----- Window & Settings Controls -----

    def set_compact(self, compact: bool) -> None:
        self._config.window.compact = compact
        self._config.save()
        if self._window is not None:
            w, h = COMPACT_SIZE if compact else EXPANDED_SIZE
            try:
                self._window.resize(w, h)
            except Exception:  # noqa: BLE001
                pass
        self._push_state()

    def toggle_compact(self) -> None:
        self.set_compact(not self._config.window.compact)

    def set_cat_skin(self, skin: str) -> None:
        if skin not in VALID_CAT_SKINS:
            return
        self._config.window.cat_skin = skin
        self._config.save()
        if self._tray is not None:
            self._tray.update(skin=skin)

    def toggle_always_on_top(self) -> bool:
        self._config.window.always_on_top = not self._config.window.always_on_top
        self._config.save()
        if self._window is not None:
            try:
                self._window.on_top = self._config.window.always_on_top
            except Exception:  # noqa: BLE001
                pass
        self._push_state()
        return self._config.window.always_on_top

    def apply_settings_patch(self, patch: dict[str, Any]) -> None:
        merged = self._config.to_dict()
        for key in ("active_refresh_minutes", "idle_max_refresh_minutes"):
            if key in patch:
                merged[key] = patch[key]
        if isinstance(patch.get("window"), dict):
            merged["window"].update(patch["window"])
        if isinstance(patch.get("providers"), dict):
            merged["providers"].update(patch["providers"])

        self._config = AppConfig.from_dict(merged)
        self._config.save()
        self._scheduler.active_minutes = self._config.active_refresh_minutes
        self._scheduler.max_minutes = self._config.idle_max_refresh_minutes
        self._rebuild_providers()

        if self._window is not None:
            try:
                self._window.on_top = self._config.window.always_on_top
            except Exception:  # noqa: BLE001
                pass
        if self._tray is not None:
            self._tray.update(skin=self._config.window.cat_skin)

        enabled_ids = set(self._registry.ids())
        with self._lock:
            for pid in list(self._snapshots):
                if pid not in enabled_ids:
                    self._snapshots.pop(pid, None)
            self._reset_tracker.prune_disabled(enabled_ids)

        self.request_refresh(manual=True)

    def dismiss_reset_alert(self, alert_id: str | None = None) -> None:
        with self._lock:
            changed = self._reset_tracker.dismiss(alert_id)
        if changed:
            self._push_state()

    def minimize_window(self) -> None:
        if self._window is not None:
            try:
                self._window.minimize()
            except Exception:  # noqa: BLE001
                pass

    def _on_window_restored(self) -> None:
        with self._lock:
            last_upd = self._last_updated
        if last_upd is None or (datetime.now() - last_upd).total_seconds() >= 60.0:
            self.request_refresh(manual=True)

    def hide_window(self) -> None:
        if self._window is not None:
            try:
                self._window.hide()
                self._visible = False
            except Exception:  # noqa: BLE001
                pass

    def toggle_window(self) -> None:
        if self._window is None:
            return
        try:
            if self._visible:
                self._window.hide()
                self._visible = False
            else:
                self._window.show()
                self._visible = True
                with self._lock:
                    last_upd = self._last_updated
                if last_upd is None or (datetime.now() - last_upd).total_seconds() >= 60.0:
                    self.request_refresh(manual=True)
        except Exception:  # noqa: BLE001
            pass

    # ----- Background Refresh Loop -----

    def request_refresh(self, *, manual: bool = True) -> None:
        if manual:
            self._manual_pending = True
            self._scheduler.mark_manual_activity()
        self._wake_event.set()

    def _run_refresh_cycle(self, *, manual: bool) -> None:
        if not self._refresh_lock.acquire(blocking=False):
            return
        try:
            with self._lock:
                self._refreshing = True
            self._push_state()

            for provider in self._registry.all():
                if self._stop_event.is_set():
                    break
                snap = provider.fetch()
                new_alerts: list[ResetAlert] = []
                with self._lock:
                    prev = self._snapshots.get(provider.id)
                    if (
                        snap.status == SnapshotStatus.ERROR
                        and not snap.metrics
                        and prev is not None
                        and prev.metrics
                    ):
                        snap = replace(snap, metrics=list(prev.metrics), stale=True)
                    else:
                        new_alerts = self._reset_tracker.observe(snap)
                    self._snapshots[provider.id] = snap
                    self._last_updated = datetime.now()
                self._push_state()
                for alert in new_alerts:
                    if self._tray is not None:
                        title, msg = alert.format_notification()
                        self._tray.notify(title, msg)

            with self._lock:
                decision = self._scheduler.record_cycle(self._snapshots, manual=manual)
                self._next_refresh_at = decision.next_refresh_at
                self._refreshing = False
            self._push_state()
        finally:
            self._refresh_lock.release()

    def _scheduler_loop(self) -> None:
        self._stop_event.wait(0.8)
        while not self._stop_event.is_set():
            manual = self._manual_pending
            self._manual_pending = False
            self._wake_event.clear()
            self._run_refresh_cycle(manual=manual)

            with self._lock:
                decision = self._scheduler.next_decision(self._snapshots)
                self._next_refresh_at = decision.next_refresh_at
                wait_s = decision.delay_seconds
                next_at = decision.next_refresh_at
            self._push_state()

            end = time.monotonic() + wait_s
            ticks = 0
            while not self._stop_event.is_set() and not self._wake_event.is_set():
                remaining = end - time.monotonic()
                if remaining <= 0 or datetime.now() >= next_at:
                    break
                if ticks % 2 == 0:
                    with self._lock:
                        last_upd = self._last_updated
                    wake_reason = self._idle_detector.check(
                        idle_seconds=get_os_idle_seconds(),
                        last_refresh_at=last_upd,
                    )
                    if wake_reason is not None:
                        log.info("Auto-waking scheduler (%s) — resuming active refresh", wake_reason)
                        self._manual_pending = True
                        self._scheduler.mark_manual_activity()
                        break
                ticks += 1
                self._wake_event.wait(timeout=min(1.0, remaining))

    # ----- Lifecycle -----

    def quit(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._tray is not None:
            self._tray.stop()
        self._destroy_scraper_window()
        if self._login_window is not None:
            try:
                self._login_window.destroy()
            except Exception:  # noqa: BLE001
                pass
        if self._window is not None:
            try:
                self._window.destroy()
            except Exception:  # noqa: BLE001
                pass

    def run(self) -> None:
        _setup_logging()
        _set_windows_app_id()
        mutex = _acquire_single_instance_mutex()
        if mutex is None:
            log.info("Another maew usage instance is already running — exiting")
            _focus_existing_window()
            return
        self._instance_mutex = mutex
        log.info("Starting maew usage %s (data=%s)", __version__, app_data_dir())

        storage_dir = webview_storage_dir()
        storage_dir.mkdir(parents=True, exist_ok=True)

        w, h = COMPACT_SIZE if self._config.window.compact else EXPANDED_SIZE
        bg = "#f7f6f2" if self._config.window.theme == "light" else "#161618"

        self._window = webview.create_window(
            "maew usage",
            url=_frontend_index_path(),
            js_api=JsApi(self),
            width=w,
            height=h,
            x=self._config.window.x,
            y=self._config.window.y,
            resizable=False,
            frameless=True,
            easy_drag=False,
            shadow=True,
            on_top=self._config.window.always_on_top,
            background_color=bg,
        )

        self._window.events.restored += self._on_window_restored

        self._tray = MaewTray(
            skin=self._config.window.cat_skin,
            on_toggle=self.toggle_window,
            on_refresh=lambda: self.request_refresh(manual=True),
            on_compact=self.toggle_compact,
            on_quit=self.quit,
        )

        def _on_start() -> None:
            assert self._tray is not None
            assert self._window is not None
            self._window_icons = _apply_windows_taskbar_icon(self._window)
            self._tray.start()
            threading.Thread(
                target=self._scheduler_loop,
                name="maew-scheduler",
                daemon=True,
            ).start()

        webview.start(
            func=_on_start,
            gui="edgechromium",
            http_port=_pick_ephemeral_port(),
            private_mode=False,
            storage_path=str(storage_dir),
            icon=_app_icon_path(),
            debug=False,
        )


def main() -> int:
    MaewApp().run()
    return 0
