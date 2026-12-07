"""Unit tests for browser_setup: the non-purgeable browser directory and the
self-healing Chromium launch. Playwright and the installer subprocess are
mocked, so no browser is downloaded or started."""
import subprocess
from unittest import mock

import pytest
from playwright.sync_api import Error as PlaywrightError

import browser_setup

MISSING = (
    "BrowserType.launch_persistent_context: Executable doesn't exist at "
    "/Users/x/Library/Caches/ms-playwright/chromium-1208/chrome-mac-x64/"
    "Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
)


@pytest.fixture(autouse=True)
def _clean_browsers_env(monkeypatch):
    # setenv first so monkeypatch records the original value and restores it
    # after the test, undoing what configure_browsers_path() writes.
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "placeholder")
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH")


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


# --------------------------------------------------------------------------
# configure_browsers_path
# --------------------------------------------------------------------------

def test_configure_defaults_outside_library_caches():
    path = browser_setup.configure_browsers_path()
    assert path == browser_setup.BROWSERS_PATH
    assert "Library/Caches" not in path
    assert browser_setup.os.environ["PLAYWRIGHT_BROWSERS_PATH"] == path


def test_configure_keeps_an_explicit_override(monkeypatch):
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "/opt/browsers")
    assert browser_setup.configure_browsers_path() == "/opt/browsers"


# --------------------------------------------------------------------------
# install_chromium
# --------------------------------------------------------------------------

def test_install_runs_this_venvs_playwright_with_force():
    with mock.patch.object(
        browser_setup.subprocess, "run", return_value=_completed()
    ) as run:
        browser_setup.install_chromium()
    argv = run.call_args.args[0]
    assert argv == [
        browser_setup.sys.executable, "-m", "playwright", "install",
        "--force", "chromium",
    ]
    assert run.call_args.kwargs["timeout"] == browser_setup.INSTALL_TIMEOUT_S
    # The installer inherits the non-purgeable path, not ~/Library/Caches.
    assert (
        browser_setup.os.environ["PLAYWRIGHT_BROWSERS_PATH"]
        == browser_setup.BROWSERS_PATH
    )


def test_install_failure_raises_with_output_and_manual_command():
    with mock.patch.object(
        browser_setup.subprocess, "run",
        return_value=_completed(1, "partial", "network down"),
    ):
        with pytest.raises(RuntimeError) as exc:
            browser_setup.install_chromium()
    msg = str(exc.value)
    assert "exit 1" in msg
    assert "network down" in msg
    assert "browser_setup.py" in msg


def test_install_timeout_raises_runtime_error():
    with mock.patch.object(
        browser_setup.subprocess, "run",
        side_effect=subprocess.TimeoutExpired(cmd="playwright", timeout=1),
    ):
        with pytest.raises(RuntimeError, match="timed out"):
            browser_setup.install_chromium()


# --------------------------------------------------------------------------
# launch_persistent_context
# --------------------------------------------------------------------------

def test_launch_passes_through_when_chromium_present():
    p = mock.Mock()
    with mock.patch.object(browser_setup, "install_chromium") as install:
        ctx = browser_setup.launch_persistent_context(
            p, user_data_dir="/tmp/profile", headless=False
        )
    assert ctx is p.chromium.launch_persistent_context.return_value
    p.chromium.launch_persistent_context.assert_called_once_with(
        user_data_dir="/tmp/profile", headless=False
    )
    install.assert_not_called()


def test_launch_reinstalls_once_and_retries_when_executable_missing():
    p = mock.Mock()
    ctx = object()
    p.chromium.launch_persistent_context.side_effect = [
        PlaywrightError(MISSING), ctx,
    ]
    with mock.patch.object(browser_setup, "install_chromium") as install:
        result = browser_setup.launch_persistent_context(
            p, user_data_dir="/tmp/profile"
        )
    assert result is ctx
    install.assert_called_once_with()
    assert p.chromium.launch_persistent_context.call_count == 2
    for call in p.chromium.launch_persistent_context.call_args_list:
        assert call.kwargs == {"user_data_dir": "/tmp/profile"}


def test_launch_does_not_loop_if_still_missing_after_install():
    p = mock.Mock()
    p.chromium.launch_persistent_context.side_effect = PlaywrightError(MISSING)
    with mock.patch.object(browser_setup, "install_chromium") as install:
        with pytest.raises(PlaywrightError):
            browser_setup.launch_persistent_context(p)
    install.assert_called_once_with()
    assert p.chromium.launch_persistent_context.call_count == 2


def test_launch_reraises_other_playwright_errors_without_installing():
    p = mock.Mock()
    p.chromium.launch_persistent_context.side_effect = PlaywrightError(
        "Target page, context or browser has been closed"
    )
    with mock.patch.object(browser_setup, "install_chromium") as install:
        with pytest.raises(PlaywrightError, match="has been closed"):
            browser_setup.launch_persistent_context(p)
    install.assert_not_called()


def test_launch_propagates_install_failure():
    p = mock.Mock()
    p.chromium.launch_persistent_context.side_effect = PlaywrightError(MISSING)
    with mock.patch.object(
        browser_setup, "install_chromium",
        side_effect=RuntimeError("Chromium install failed"),
    ):
        with pytest.raises(RuntimeError, match="install failed"):
            browser_setup.launch_persistent_context(p)
    assert p.chromium.launch_persistent_context.call_count == 1
