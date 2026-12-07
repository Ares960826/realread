"""Launch / attach to the dedicated Chrome profile over CDP (bound to 127.0.0.1)."""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from playwright.async_api import BrowserContext, async_playwright

from .config import Config

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5
_STILL_ACTIVE = 259
DISCONNECT_S = 15  # a connection that will not close must not keep later fetches from starting


def cdp_url(cfg: Config) -> str:
    return f"http://127.0.0.1:{cfg.cdp_port}"


def chrome_running(cfg: Config) -> bool:
    try:
        with urllib.request.urlopen(cdp_url(cfg) + "/json/version", timeout=2):
            return True
    except OSError:
        return False


def chrome_args(cfg: Config, start_url: str | None = None) -> list[str]:
    args = [
        cfg.chrome_path,
        f"--user-data-dir={cfg.profile}",
        f"--remote-debugging-port={cfg.cdp_port}",
        "--remote-debugging-address=127.0.0.1",
        "--no-first-run",
        "--no-default-browser-check",
        # Many institutional sign-ins live in session-only cookies, which Chrome drops on quit.
        # Restoring the last session keeps them, so a restart does not log the user out.
        "--restore-last-session",
    ]
    # A network proxy for this Chrome only; the user's normal browser is not affected.
    if cfg.browser_proxy_pac:
        args.append(f"--proxy-pac-url={cfg.browser_proxy_pac}")
    elif cfg.browser_proxy:
        args.append(f"--proxy-server={cfg.browser_proxy}")
    if start_url:
        args.append(start_url)
    return args


def frontmost_app() -> tuple[int, str] | None:
    """The app the user is working in (macOS): its process id and name."""
    if sys.platform != "darwin":
        return None
    try:
        script = ['tell application "System Events"', "set p to first process whose frontmost is true",
                  'return (unix id of p as text) & "|" & (name of p)', "end tell"]
        out = subprocess.run(["osascript", *(x for line in script for x in ("-e", line))],
                             capture_output=True, text=True, timeout=5)
        pid, name = out.stdout.strip().split("|", 1)
        return int(pid), name
    except Exception:
        return None


def _give_focus_back(cfg: Config, before: tuple[int, str] | None, settle_s: float = 3.0) -> None:
    """If Chrome took the user's focus while RealRead started it or opened its window, give it back.

    Opening Chrome or its first window makes it the active app on macOS (Chrome does this itself,
    even through `open -g`). Only Chrome taking over is undone, never a switch the user made.
    """
    if before is None:
        return
    chrome = Path(cfg.chrome_path).name
    end = time.monotonic() + settle_s
    while time.monotonic() < end:
        now = frontmost_app()
        if now and now[0] != before[0] and now[1] == chrome:
            subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of '
                            f"first process whose unix id is {before[0]} to true"],
                           capture_output=True, timeout=5, check=False)
            return
        time.sleep(0.3)


def chrome_in_front(cfg: Config) -> bool:
    """Whether the user is in Chrome now, so selecting a tab takes nobody's focus.

    Selecting a tab makes Chrome the active app (checked 2026-11-02, for Page.bringToFront and
    Target.activateTarget alike). Where this cannot be told (not macOS) it is True, as before.
    """
    if sys.platform != "darwin":
        return True
    now = frontmost_app()
    return bool(now) and now[1] == Path(cfg.chrome_path).name


def ensure_chrome(cfg: Config, start_url: str | None = None) -> None:
    """Start Chrome on the dedicated profile if it is not already listening.

    Without `start_url` (RealRead needs it for a fetch) the user's focus stays where it was;
    with one (a page the user asked to see) Chrome comes to the front as usual.
    """
    if chrome_running(cfg):
        return
    before = None if start_url else frontmost_app()
    cfg.profile.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg.profile, 0o700)
    args = chrome_args(cfg, start_url)
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    for _ in range(60):
        if chrome_running(cfg):
            _give_focus_back(cfg, before)
            if not start_url:  # started for a fetch, not for the user: RealRead may close it when done
                _mark_started(cfg, proc.pid)
            return
        time.sleep(0.5)
    raise RuntimeError(f"Chrome did not open its debugging port {cfg.cdp_port}")


def open_tab(cfg: Config, url: str) -> None:
    """Show `url` to the user in the dedicated Chrome."""
    if not chrome_running(cfg):
        ensure_chrome(cfg, start_url=url)
        return
    req = urllib.request.Request(f"{cdp_url(cfg)}/json/new?{urllib.parse.quote(url, safe='')}", method="PUT")
    urllib.request.urlopen(req, timeout=10).close()


def has_window(cfg: Config) -> bool:
    """Whether Chrome shows at least one tab (on macOS it keeps running after its last window is closed)."""
    return bool(_pages(cfg))


def _in_use_dir(cfg: Config) -> Path:
    return cfg.library / ".realread-in-use"


def _process_alive(pid: int) -> bool:
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass  # it exists, under another user
        return True
    # On Windows os.kill(pid, 0) does not test: it sends Ctrl+C.
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
    try:
        code = wintypes.DWORD()
        return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def fetches_running(cfg: Config) -> list[int]:
    """Processes fetching through the dedicated Chrome right now; leftovers of dead ones are removed."""
    running = []
    folder = _in_use_dir(cfg)
    for marker in folder.glob("*") if folder.exists() else ():
        pid = int(marker.name.split("-", 1)[0])
        if _process_alive(pid):
            running.append(pid)
        else:
            marker.unlink(missing_ok=True)
    return running


async def _quit_once(cfg: Config) -> None:
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(cdp_url(cfg))
        session = await browser.new_browser_cdp_session()
        try:
            await asyncio.wait_for(session.send("Browser.close"), 10)
        except Exception:
            pass  # the connection ends with the browser


async def close_chrome(cfg: Config, settle_s: float = 8.0, attempts: int = 3) -> bool:
    """Quit the dedicated Chrome. True when it is gone.

    Chrome may start again by itself right after quitting, without a window, to apply a downloaded
    update. So the port is watched for a while, and a Chrome that comes back is quit again.
    """
    for _ in range(attempts):
        if chrome_running(cfg):
            await _quit_once(cfg)
        end = time.monotonic() + settle_s
        came_back = False
        gone = False
        while time.monotonic() < end:
            await asyncio.sleep(0.5)
            up = chrome_running(cfg)
            came_back = came_back or (gone and up)
            gone = gone or not up
            if came_back:
                break
        if gone and not came_back:
            return True
    return not chrome_running(cfg)


def _started_file(cfg: Config) -> Path:
    return cfg.library / ".realread-started-chrome.json"


def _browser_id(cfg: Config) -> str | None:
    """Identifies one run of Chrome: its browser target changes with every start."""
    try:
        with urllib.request.urlopen(cdp_url(cfg) + "/json/version", timeout=2) as r:
            return json.load(r).get("webSocketDebuggerUrl")
    except (OSError, ValueError):
        return None


def _pages(cfg: Config) -> list[dict]:
    with urllib.request.urlopen(cdp_url(cfg) + "/json/list", timeout=5) as r:
        return [t for t in json.load(r) if t.get("type") == "page"]


def _mark_started(cfg: Config, pid: int) -> None:
    if browser := _browser_id(cfg):
        cfg.library.mkdir(parents=True, exist_ok=True)
        _started_file(cfg).write_text(json.dumps({"browser": browser, "pid": pid}))


def _started_record(cfg: Config) -> dict | None:
    """What RealRead noted when it started the Chrome running now; None if it did not start it."""
    path = _started_file(cfg)
    if not path.exists():  # no network for the usual case
        return None
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return record if record.get("browser") and record.get("browser") == _browser_id(cfg) else None


def started_by_realread(cfg: Config) -> bool:
    return _started_record(cfg) is not None


def _note_first_pages(cfg: Config) -> None:
    """The tabs Chrome had when RealRead first used it (restored from the last session, or its blank tab)."""
    record = _started_record(cfg)
    if record is None or "pages" in record:
        return
    try:
        record["pages"] = [t["id"] for t in _pages(cfg)]
    except (OSError, ValueError, KeyError):
        return
    _started_file(cfg).write_text(json.dumps(record))


BLANK_PAGES = ("about:blank", "chrome://newtab/", "chrome://new-tab-page/")


def _why_keep_open(cfg: Config) -> str:
    """Why the dedicated Chrome must stay open now; empty when RealRead may close it."""
    record = _started_record(cfg)
    if record is None:
        return "not started by RealRead"
    if fetches_running(cfg):
        return "a fetch is using it"
    # The user's everyday Chrome has the same name, so the process tells them apart.
    now = frontmost_app()
    if now and now[0] == record.get("pid"):
        return "the user is in Chrome"
    try:
        pages = _pages(cfg)
    except (OSError, ValueError):
        return "its tabs cannot be listed"
    first = set(record.get("pages", ()))
    if any(t.get("id") not in first and t.get("url", "") not in BLANK_PAGES for t in pages):
        # A tab left for the user (a check or sign-in not done), or one the user opened.
        return "a tab is open for the user"
    return ""


async def close_if_done(cfg: Config) -> bool:
    """Quit the dedicated Chrome when RealRead started it and nobody needs it any more. True when closed."""
    if await asyncio.to_thread(_why_keep_open, cfg):
        return False
    closed = await close_chrome(cfg)
    if closed:
        _started_file(cfg).unlink(missing_ok=True)
    return closed


@asynccontextmanager
async def attached_context(cfg: Config):
    """Yield the profile's BrowserContext. Disconnecting leaves Chrome running."""
    folder = _in_use_dir(cfg)
    folder.mkdir(parents=True, exist_ok=True)
    marker = folder / f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    marker.touch()
    try:
        async with _attached(cfg) as context:
            yield context
    finally:
        marker.unlink(missing_ok=True)


@asynccontextmanager
async def lazy_context(cfg: Config):
    """Yield a getter for the profile's BrowserContext. Chrome is only reached once a paper needs it."""
    opened = None
    context = None
    lock = asyncio.Lock()

    async def get() -> BrowserContext:
        nonlocal opened, context
        async with lock:
            if context is None:
                opened = attached_context(cfg)
                context = await opened.__aenter__()
        return context

    getter: Callable[[], Awaitable[BrowserContext]] = get
    try:
        yield getter
    finally:
        if opened is not None:
            try:
                await asyncio.wait_for(opened.__aexit__(None, None, None), DISCONNECT_S)
            except TimeoutError:
                pass


@asynccontextmanager
async def _attached(cfg: Config):
    ensure_chrome(cfg)
    if not has_window(cfg):
        # Without a window there is no default context to attach to ("Browser context management is
        # not supported"), and the user would not see tabs that need them.
        before = frontmost_app()
        open_tab(cfg, "about:blank")
        _give_focus_back(cfg, before)
    _note_first_pages(cfg)
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(cdp_url(cfg))
        context: BrowserContext = browser.contexts[0]
        try:
            yield context
        finally:
            await browser.close()
