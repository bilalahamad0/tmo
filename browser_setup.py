"""Make sure Playwright's Chromium is present before the pipeline needs it.

The pipeline must not depend on anything a machine cleanup can delete. On
2026-12-06 a cleanup of ~/Library/Caches (Playwright's default browser
directory) on the Mac Mini made every scheduled run crash at launch with
"Executable doesn't exist".

Defences, from the outside in:
- configure_browsers_path() keeps the browsers in ~/.tmo_playwright_browsers,
  outside any cache folder, unless PLAYWRIGHT_BROWSERS_PATH is already set.
  Call it before sync_playwright() starts: the driver reads it at startup.
- ensure_chromium() is a preflight: it installs Chromium if it is missing.
  app.py runs it before each browser stage.
- launch_persistent_context() repeats that check at launch, in case the
  browser was deleted after the preflight.
- When Chromium still cannot be started, BrowserUnavailableError is raised.
  It is only ever raised before any website is contacted, so callers know
  nothing was downloaded or paid and can safely run the stage again.

Run this file directly to install Chromium into the configured directory:
    ./tmobile_env/bin/python browser_setup.py
"""
import os
# Fixed argv, no shell: the installer is this venv's own playwright.
import subprocess  # nosec B404
import sys

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

BROWSERS_PATH = os.path.expanduser("~/.tmo_playwright_browsers")
MISSING_EXECUTABLE = "Executable doesn't exist"
INSTALL_TIMEOUT_S = 900
MANUAL_FIX = "./tmobile_env/bin/python browser_setup.py"


class BrowserUnavailableError(RuntimeError):
    """Chromium could not be installed or started.

    Raised only before any website is contacted, so nothing was downloaded
    or paid and the stage can be run again.
    """


def configure_browsers_path() -> str:
    """Set PLAYWRIGHT_BROWSERS_PATH unless the caller already chose one."""
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", BROWSERS_PATH)
    return os.environ["PLAYWRIGHT_BROWSERS_PATH"]


def install_chromium() -> None:
    """Download Chromium for this venv's playwright version.

    --force re-downloads even if a stale marker says it is installed, which
    happens when only part of the browser folder was deleted.
    """
    target = configure_browsers_path()
    print(f"Installing Playwright Chromium into {target} ...")
    cmd = [sys.executable, "-m", "playwright", "install", "--force",
           "chromium"]
    try:
        result = subprocess.run(  # nosec B603
            cmd, capture_output=True, text=True, timeout=INSTALL_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as e:
        raise BrowserUnavailableError(
            f"Chromium install timed out after {INSTALL_TIMEOUT_S}s. "
            f"Install it by hand: {MANUAL_FIX}"
        ) from e
    if result.returncode != 0:
        output = (result.stdout + result.stderr).strip()[-2000:]
        raise BrowserUnavailableError(
            f"Chromium install failed (exit {result.returncode}). Install "
            f"it by hand: {MANUAL_FIX}\n{output}"
        )
    print("Chromium installed.")


def _chromium_executable() -> str:
    with sync_playwright() as p:
        return p.chromium.executable_path


def ensure_chromium() -> str:
    """Preflight: install Chromium if missing. Returns its executable path."""
    configure_browsers_path()
    path = _chromium_executable()
    if os.path.exists(path):
        return path
    print(f"Preflight: Chromium is missing at {path}.")
    install_chromium()
    if not os.path.exists(path):
        raise BrowserUnavailableError(
            f"Chromium is still missing at {path} after reinstalling. "
            f"Install it by hand: {MANUAL_FIX}"
        )
    return path


def launch_persistent_context(playwright, **kwargs):
    """chromium.launch_persistent_context that heals a missing browser.

    Any launch failure is re-raised as BrowserUnavailableError: the browser
    never started, so no site was contacted.
    """
    try:
        return playwright.chromium.launch_persistent_context(**kwargs)
    except PlaywrightError as e:
        if MISSING_EXECUTABLE not in str(e):
            raise BrowserUnavailableError(
                f"Chromium failed to start: {e}"
            ) from e
        print("Chromium is missing; reinstalling it before retrying.")
    install_chromium()
    try:
        return playwright.chromium.launch_persistent_context(**kwargs)
    except PlaywrightError as e:
        raise BrowserUnavailableError(
            f"Chromium failed to start after reinstalling: {e}. "
            f"Install it by hand: {MANUAL_FIX}"
        ) from e


if __name__ == "__main__":
    install_chromium()
