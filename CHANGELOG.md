# Changelog

All notable changes to `maew usage` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.3] - 2026-12-31

### Fixed
- **Antigravity valid `reset_time` wiped to `idle` at `0%`**: preserve active future reset countdowns when `remaining_fraction` is `1.0` instead of replacing them with `idle`, while still marking epoch (`1970-01-01`), expired, or beyond-window timestamps as `idle`. Also preserve tiny non-zero percentages (`0.001%–0.05%`) during JSON serialization.
- **Sub-1% quota usage rounding down to `0%`**: display `<1%` (with a `1%` minimum bar sliver) instead of `0%` across dashboard gauges, compact readouts, tooltips, cat shelf peak status, and system tray tooltip whenever `0 < percent_used < 1`.
- **False early-reset alerts on transient API dips**: require weekly usage to drop to true `0%` (`<= 0.001%`) before emitting a reset alert, and ignore small reconciliation drops (`< 5%`) when `resets_at` stays within the same weekly window.

## [1.1.2] - 2026-12-13

### Fixed
- **Claude.ai weekly pacing label glued into percentage (`Now: day 1 of 7` + `0%` → `70%`)**: replaced flat `el.textContent` scraping in `claude_web.py` with structured DOM line extraction that preserves block and inline text boundaries, isolates `Resets ...` per line, ignores promo banners (`Up to 30% off`), and rejects out-of-range percentages. Also hardened `codex.py` to keep reset text isolated per line.
- **Claude / Codex `Month Day, H:MM AM` reset countdown parsing**: fixed `parse_reset_text` to parse comma-separated month/day timestamps (e.g. `Dec 20, 3:00 AM`) with proper current-year / New Year rollover instead of failing or defaulting to year `1900`, restoring countdowns, reset-aligned refreshes, and early-reset detection.
- **Claude.ai usage page stalling on hidden WebView2**: keep the off-screen scraper window in a stealth `visibilityState === "visible"` state (`WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`, `Opacity = 0`, off-screen coordinates) instead of `Hide()`, preventing Edge WebView2 throttling and Claude.ai's visibility-suspended loading spinner (`data-page-loading`) without showing in the taskbar, Alt+Tab, or stealing focus.
- **Concurrent WebView2 profile lock (`0x800700AA`)**: add a Windows single-instance named mutex check on startup (with brief shutdown grace retry and existing-window focus) so launching a second instance cannot contend for `webview2` storage.
- **Web scraper timeouts falsely triggering `Connect` prompt**: `ClaudeWebProvider` and `CodexProvider` now return `SnapshotStatus.ERROR` instead of `AUTH_REQUIRED` when hidden WebView2 scraping returns no payload or exhausts `__retry`, preserving existing gauges as `Stale` instead of kicking signed-in users back to `Sign in / Connect`.
- **Stuck hidden WebView2 reuse & `about:blank` race**: destroys `_scraper_window` whenever `loaded` times out (including reused windows) or `about:blank` idling stalls, raises load timeout to `25s` and SPA retry attempts to `8`, and distinguishes Cloudflare verification text in the Claude UI.

## [1.1.1] - 2026-12-06

### Fixed
- **Stale WebView2 frontend cache on upgrade**: bind `pywebview`'s local asset server to a fresh ephemeral `127.0.0.1` port on every launch (`_pick_ephemeral_port()`) instead of reusing `DEFAULT_HTTP_PORT` (`42001`), preventing Edge WebView2 from serving cached HTML/JS/CSS from an older version after updating.

## [1.1.0] - 2026-12-06

### Added
- **Weekly (`7d`) quota reset alerts**: tracks last-seen `7d` usage across refreshes (persisted to `reset_state.json`) and surfaces a dismissible in-app reset banner, happy cat reaction, compact reset indicator, and Windows system tray toast notification whenever `7d` resets from `> 0%` back to `0%` — highlighting early resets ahead of the scheduled `resets_at` time.
- **Taskbar minimize control**: added a dedicated Minimize button (`_`) to the top bar alongside Compact/Expand and Hide to Tray, plus auto-refresh on restore after ≥60 seconds.

### Changed
- **Split Antigravity compact status**: Compact Mode now displays `AG·G` (`Gemini Models`) and `AG·C` (`Claude & GPT`) independently so a lock on one model family does not mask usable quota on the other, and warns on high `7d` usage (`>= 80%`). The cat shelf summary clarifies partial locks (e.g. `AG (Claude) locked (7d 100%)`).
- **Fixed `328px` window width**: unified Compact and Expanded widths (`328px`) so top-bar action buttons stay aligned when toggling views.

### Fixed
- **Hidden WebView2 resource exhaustion (`0x80004005` / `Control.MarshaledInvoke`)**: reuses a single persistent hidden scraper window (idling on `about:blank` between syncs and recreating on error) instead of creating and destroying a WinForms form every cycle, logs full exceptions to `maew.log`, and formats short UI-safe error messages.
- **Stale locked shelf visibility**: preserves cached locked indicators in the cat shelf summary and compact readout when a provider falls back to stale metrics.

## [1.0.2] - 2026-11-29

### Changed
- **Hierarchical quota lock indicators (`7d` > `5h`)**:
  - When `7d` (weekly) hits `100%`, both the `7d` row (`Locked · <reset>`) and its child `5h` row (`Locked · 7d full`) display red lock indicators.
  - When only `5h` hits `100%` (`7d < 100%`), only the `5h` row displays `Locked · <reset>` while `7d` remains unlocked.
  - Compact Mode now shows the red padlock whenever **either** `7d` or `5h` (or any multi-group window in Antigravity) is locked.

## [1.0.1] - 2026-11-28

### Added
- **Auto-wake refresh on return from idle or sleep**: uses Windows `GetLastInputInfo` (read-only idle timer — never hooks or logs input) plus sleep/hibernate wall-clock detection to automatically refresh quotas and resume the active 5-minute polling cadence when you return after ≥5 minutes away or wake your PC, with a 60-second anti-spam cooldown.
- **Auto-refresh when reopening from System Tray**: showing a hidden widget after ≥1 minute triggers a fresh quota check automatically.

## [1.0.0] - 2026-11-27

### Added
- **Lightweight Windows desktop widget** built on Edge WebView2 (`pywebview`) + System Tray (`pystray`) — no bundled Chromium binary.
- **8-bit chubby cat companion** with 5 lineless pixel skins (`Ginger`, `Taupe`, `Shadow`, `Mochi`, `Cocoa`), 4 status-driven poses (sleeping loaf with floating `Z`, happy `^ ^`, watching/blinking, sweating at limit), and clickable petting hearts.
- **7 built-in AI quota providers** with a pluggable `Provider` registry:
  - **Claude** (`claude.ai` isolated WebView2 `5h` / `7d` gauges + collapsible offline `~/.claude/projects` local token/cost drawer).
  - **Antigravity** (local `agy --print /quota` CLI with zero-token Safety Latch and process-tree timeout guard).
  - **Codex** (`chatgpt.com` isolated WebView2 `5h` / `7d` gauges with label-free `<progress>` fallback).
  - **GitHub Copilot** (GitHub Billing REST API supporting AI Credits and legacy Premium Requests).
  - **OpenRouter** (`/api/v1/key` & `/credits` with optional daily budget).
  - **OpenCode Go** (`/zen/go/v1/usage` `5h` / `7d` / `30d` windows).
  - **MiniMax Coding Plan** (International & China endpoints with `allow_redirects=False` key protection).
- **Weekly-cap lock indicator**: automatically marks `5h` rows as `Paused · 7d full` (with padlock icon and red status dot) when a group's `7d` quota hits 100%, in both Expanded and Compact modes.
- **Standardized Compact Mode**: always displays `5h` session percentage per provider (plus red padlock when `7d` is capped) without wrapping the top bar.
- **Local Harness Auto-Scanner**: offline read-only scan button in Settings to detect installed CLIs, log folders, and saved keys.
- **Adaptive Polling Scheduler**: 5-minute active cadence with exponential idle backoff up to 60 minutes and automatic pull-forward 1 minute after predicted quota resets.
- **Windows DPAPI encrypted secret storage** (`crypt32.dll`) and self-hosted offline fonts (`IBM Plex Sans` + `JetBrains Mono`).
- **Windows distribution**: per-user Inno Setup installer (`-setup.exe` with Start Menu & optional Windows startup), portable `.zip` with `.NET` `loadFromRemoteSources` config, Scoop bucket manifest (`bucket/maew-usage.json`), and windowless `uv`/`pipx` GUI entry point.
