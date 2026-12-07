"""Keep Playwright's Chromium where an unattended run can always find it.

Playwright's default browser directory is ~/Library/Caches/ms-playwright.
macOS treats ~/Library/Caches as disposable, and on 2026-12-06 the Mac Mini's
copy vanished (Playwright itself was unchanged), so every scheduled run
crashed at launch with "Executable doesn't exist".

Two guards:
- configure_browsers_path() points Playwright at ~/.tmo_playwright_browsers,
  outside Caches, unless PLAYWRIGHT_BROWSERS_PATH is already set. Call it
  before sync_playwright() starts: the driver reads the variable at startup.
- launch_persistent_context() reinstalls Chromium once and retries if the
  executable is missing anyway (folder deleted, or a playwright upgrade that
  expects a newer Chromium revision).

Run this file directly to install Chromium into that directory:
    ./tmobile_env/bin/python browser_setup.py
"""
import os
# Fixed argv, no shell: the installer is this venv's own playwright.
import subprocess  # nosec B404
import sys

from playwright.sync_api import Error as PlaywrightError

BROWSERS_PATH = os.path.expanduser("~/.tmo_playwright_browsers")
MISSING_EXECUTABLE = "Executable doesn't exist"
INSTALL_TIMEOUT_S = 900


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
        raise RuntimeError(
            f"Chromium install timed out after {INSTALL_TIMEOUT_S}s. "
            "Install it by hand: ./tmobile_env/bin/python browser_setup.py"
        ) from e
    if result.returncode != 0:
        output = (result.stdout + result.stderr).strip()[-2000:]
        raise RuntimeError(
            f"Chromium install failed (exit {result.returncode}). Install "
            "it by hand: ./tmobile_env/bin/python browser_setup.py\n"
            f"{output}"
        )
    print("Chromium installed.")


def launch_persistent_context(playwright, **kwargs):
    """chromium.launch_persistent_context, self-healing a missing browser."""
    try:
        return playwright.chromium.launch_persistent_context(**kwargs)
    except PlaywrightError as e:
        if MISSING_EXECUTABLE not in str(e):
            raise
        print("Chromium is missing; reinstalling it before retrying.")
    install_chromium()
    return playwright.chromium.launch_persistent_context(**kwargs)


if __name__ == "__main__":
    install_chromium()
