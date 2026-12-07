"""Unit tests for browser_setup: the non-purgeable browser directory, the
Chromium preflight, and the self-healing launch. Playwright and the installer
subprocess are mocked, so no browser is downloaded or started."""
import contextlib
import subprocess
from types import SimpleNamespace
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
        with pytest.raises(browser_setup.BrowserUnavailableError) as exc:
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
        with pytest.raises(
            browser_setup.BrowserUnavailableError, match="timed out"
        ):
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
        with pytest.raises(
            browser_setup.BrowserUnavailableError, match="after reinstalling"
        ):
            browser_setup.launch_persistent_context(p)
    install.assert_called_once_with()
    assert p.chromium.launch_persistent_context.call_count == 2


def test_launch_wraps_other_launch_errors_without_installing():
    """Any launch failure means the browser never started (no site was
    contacted), so it is reported as BrowserUnavailableError - but only a
    missing executable is worth a reinstall."""
    p = mock.Mock()
    p.chromium.launch_persistent_context.side_effect = PlaywrightError(
        "ProcessSingleton: profile in use"
    )
    with mock.patch.object(browser_setup, "install_chromium") as install:
        with pytest.raises(
            browser_setup.BrowserUnavailableError, match="profile in use"
        ) as exc:
            browser_setup.launch_persistent_context(p)
    assert isinstance(exc.value.__cause__, PlaywrightError)
    install.assert_not_called()


def test_launch_propagates_install_failure():
    p = mock.Mock()
    p.chromium.launch_persistent_context.side_effect = PlaywrightError(MISSING)
    with mock.patch.object(
        browser_setup, "install_chromium",
        side_effect=browser_setup.BrowserUnavailableError("install failed"),
    ):
        with pytest.raises(
            browser_setup.BrowserUnavailableError, match="install failed"
        ):
            browser_setup.launch_persistent_context(p)
    assert p.chromium.launch_persistent_context.call_count == 1


def test_browser_unavailable_is_a_runtime_error():
    assert issubclass(browser_setup.BrowserUnavailableError, RuntimeError)


# --------------------------------------------------------------------------
# ensure_chromium (preflight)
# --------------------------------------------------------------------------

def test_chromium_executable_reads_playwrights_path(monkeypatch):
    fake_p = SimpleNamespace(chromium=SimpleNamespace(executable_path="/x/c"))

    @contextlib.contextmanager
    def fake_sync_playwright():
        yield fake_p

    monkeypatch.setattr(browser_setup, "sync_playwright", fake_sync_playwright)
    assert browser_setup._chromium_executable() == "/x/c"


def test_ensure_returns_path_without_installing_when_present(tmp_path):
    exe = tmp_path / "chrome"
    exe.write_text("")
    with mock.patch.object(
        browser_setup, "_chromium_executable", return_value=str(exe)
    ), mock.patch.object(browser_setup, "install_chromium") as install:
        assert browser_setup.ensure_chromium() == str(exe)
    install.assert_not_called()
    # The preflight also pins the non-purgeable browser directory.
    assert (
        browser_setup.os.environ["PLAYWRIGHT_BROWSERS_PATH"]
        == browser_setup.BROWSERS_PATH
    )


def test_ensure_installs_when_missing(tmp_path):
    exe = tmp_path / "chrome"

    def fake_install():
        exe.write_text("")

    with mock.patch.object(
        browser_setup, "_chromium_executable", return_value=str(exe)
    ), mock.patch.object(
        browser_setup, "install_chromium", side_effect=fake_install
    ) as install:
        assert browser_setup.ensure_chromium() == str(exe)
    install.assert_called_once_with()


def test_ensure_raises_when_still_missing_after_install(tmp_path):
    exe = tmp_path / "chrome"
    with mock.patch.object(
        browser_setup, "_chromium_executable", return_value=str(exe)
    ), mock.patch.object(browser_setup, "install_chromium"):
        with pytest.raises(
            browser_setup.BrowserUnavailableError, match="still missing"
        ):
            browser_setup.ensure_chromium()


def test_ensure_propagates_install_failure(tmp_path):
    exe = tmp_path / "chrome"
    with mock.patch.object(
        browser_setup, "_chromium_executable", return_value=str(exe)
    ), mock.patch.object(
        browser_setup, "install_chromium",
        side_effect=browser_setup.BrowserUnavailableError("offline"),
    ):
        with pytest.raises(
            browser_setup.BrowserUnavailableError, match="offline"
        ):
            browser_setup.ensure_chromium()
