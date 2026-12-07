"""Unit tests for download_bill's pure logic: the bill-posted date regex, the
cookie/notification button matchers used to dismiss T-Mobile's stacked
overlays, and the PDF content hash. The Playwright navigation itself is out of
scope (live portal only)."""
import hashlib
import os
import sys
from unittest.mock import MagicMock

import pytest

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import download_bill  # noqa: E402


# --------------------------------------------------------------------------
# BILL_POSTED_PATTERN
# --------------------------------------------------------------------------

def test_bill_posted_pattern_captures_date_parts():
    m = download_bill.BILL_POSTED_PATTERN.search("Bill posted 05/04/2026 ok")
    assert m.groups() == ("05", "04", "2026")


def test_bill_posted_pattern_is_case_and_space_insensitive():
    m = download_bill.BILL_POSTED_PATTERN.search("BILL   POSTED 4/5/2026")
    assert m.groups() == ("4", "5", "2026")


def test_bill_posted_pattern_no_match():
    assert download_bill.BILL_POSTED_PATTERN.search("Autopay scheduled") is None


# --------------------------------------------------------------------------
# Overlay-dismissal button matchers
# --------------------------------------------------------------------------

@pytest.mark.parametrize("label", ["Reject", "Decline", "Reject All", "reject all"])
def test_reject_pattern_matches(label):
    assert download_bill.REJECT_BUTTON_PATTERN.match(label) is not None


@pytest.mark.parametrize("label", ["Reject cookies", "Rejected", "Decliner"])
def test_reject_pattern_rejects_partial(label):
    assert download_bill.REJECT_BUTTON_PATTERN.match(label) is None


@pytest.mark.parametrize("label", ["Accept", "Accept All", "accept all"])
def test_accept_pattern_matches(label):
    assert download_bill.ACCEPT_BUTTON_PATTERN.match(label) is not None


@pytest.mark.parametrize("label", ["Accepted", "Accept cookies"])
def test_accept_pattern_rejects_partial(label):
    assert download_bill.ACCEPT_BUTTON_PATTERN.match(label) is None


@pytest.mark.parametrize(
    "label",
    ["Don't allow", "Dont allow", "No thanks", "Not now", "Maybe later", "Dismiss"],
)
def test_decline_notify_pattern_matches(label):
    assert download_bill.DECLINE_NOTIFY_PATTERN.match(label) is not None


@pytest.mark.parametrize("label", ["Allow", "Yes", "Enable notifications"])
def test_decline_notify_pattern_rejects_affirmatives(label):
    assert download_bill.DECLINE_NOTIFY_PATTERN.match(label) is None


# --------------------------------------------------------------------------
# _sha256
# --------------------------------------------------------------------------

def test_sha256_matches_hashlib(tmp_path):
    content = b"%PDF-1.4 some bill bytes\nwith a few lines\n"
    f = tmp_path / "bill.pdf"
    f.write_bytes(content)

    assert download_bill._sha256(str(f)) == hashlib.sha256(content).hexdigest()


def test_sha256_differs_for_different_content(tmp_path):
    a = tmp_path / "a.pdf"
    b = tmp_path / "b.pdf"
    a.write_bytes(b"content A")
    b.write_bytes(b"content B")

    assert download_bill._sha256(str(a)) != download_bill._sha256(str(b))


# --------------------------------------------------------------------------
# DASHBOARD_URL_PATTERN & BILL_PAGE_PATTERN
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "url",
    [
        "https://www.t-mobile.com/account-hub/dashboard",
        "https://www.t-mobile.com/my-account/dashboard",
        "https://www.t-mobile.com/account/dashboard",
        "https://t-mobile.com/account-hub/dashboard?param=1",
    ],
)
def test_dashboard_url_pattern_matches(url):
    assert download_bill.DASHBOARD_URL_PATTERN.search(url) is not None


@pytest.mark.parametrize(
    "url",
    [
        "https://www.t-mobile.com/signin?state=xyz",
        "https://account.t-mobile.com/signin",
        "https://www.t-mobile.com/login",
    ],
)
def test_dashboard_url_pattern_rejects_signin(url):
    assert download_bill.DASHBOARD_URL_PATTERN.search(url) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://www.t-mobile.com/bill/summary",
        "https://www.t-mobile.com/account-hub/bill",
        "https://www.t-mobile.com/bill",
    ],
)
def test_bill_page_pattern_matches(url):
    assert download_bill.BILL_PAGE_PATTERN.search(url) is not None


# --------------------------------------------------------------------------
# _wait_for_approval: alert the human, fail fast on T-Mobile's error page
# --------------------------------------------------------------------------

SIGNIN_URL = "https://account.t-mobile.com/signin/v2/?redirect_uri=x"
DASHBOARD_URL = "https://www.t-mobile.com/my-account/dashboard"


class _FakePage:
    """Replays a scripted sequence of (url, body text) states, one per poll;
    the last state repeats."""

    def __init__(self, states):
        self._states = list(states)
        self._i = -1

    def _advance(self):
        self._i = min(self._i + 1, len(self._states) - 1)

    @property
    def url(self):
        self._advance()
        return self._states[self._i][0]

    def locator(self, _sel):
        page = self

        class _Body:
            def inner_text(self, timeout=None):
                return page._states[page._i][1]

        return _Body()


class _Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _wait(states, **kw):
    clock = _Clock()
    alert = MagicMock()
    page = _FakePage(states)
    try:
        download_bill._wait_for_approval(
            page, alert=alert, sleep=clock.sleep, now=clock.now, **kw
        )
        return None, alert, clock
    except RuntimeError as e:
        return e, alert, clock


def test_identity_failed_pattern_matches_tmobile_wording():
    pat = download_bill.IDENTITY_FAILED_PATTERN
    assert pat.search("Oops – we couldn’t confirm your identity.")
    assert pat.search("we couldn't confirm your identity")
    assert pat.search("We could not confirm your identity")
    assert not pat.search("Check the notification on your phone")


def test_wait_returns_immediately_on_dashboard_without_alert():
    err, alert, clock = _wait([(DASHBOARD_URL, "")])
    assert err is None
    alert.assert_not_called()
    assert clock.t == 0


def test_wait_skips_alert_when_dashboard_loads_within_grace():
    """A password login that lands on the dashboard a few seconds later
    needs no phone approval, so no alert email."""
    err, alert, _ = _wait(
        [(SIGNIN_URL, ""), (SIGNIN_URL, ""), (DASHBOARD_URL, "")]
    )
    assert err is None
    alert.assert_not_called()


def test_wait_alerts_once_then_succeeds_when_approved():
    states = [(SIGNIN_URL, "Check the notification")] * 10 + [
        (DASHBOARD_URL, "")
    ]
    err, alert, _ = _wait(states)
    assert err is None
    alert.assert_called_once_with()


def test_wait_fails_fast_on_identity_error_page():
    states = [(SIGNIN_URL, "Check the notification")] * 5 + [
        (SIGNIN_URL, "Oops – we couldn’t confirm your identity.")
    ]
    err, alert, clock = _wait(states)
    assert isinstance(err, RuntimeError)
    assert "could not confirm your identity" in str(err)
    assert "approve the T-Mobile prompt" in str(err)
    alert.assert_called_once_with()
    assert clock.t < 30  # stopped right away, not after 5 minutes


def test_wait_times_out_with_actionable_message():
    err, alert, clock = _wait([(SIGNIN_URL, "Check the notification")])
    assert isinstance(err, RuntimeError)
    assert "not approved within 5 minutes" in str(err)
    alert.assert_called_once_with()
    assert clock.t == pytest.approx(download_bill.APPROVAL_TIMEOUT_S)


def test_wait_keeps_going_if_alert_email_fails():
    clock = _Clock()
    page = _FakePage([(SIGNIN_URL, "")] * 6 + [(DASHBOARD_URL, "")])
    alert = MagicMock(side_effect=OSError("smtp down"))
    download_bill._wait_for_approval(
        page, alert=alert, sleep=clock.sleep, now=clock.now
    )
    alert.assert_called_once_with()


def test_page_text_returns_empty_on_error():
    page = MagicMock()
    page.locator.return_value.inner_text.side_effect = Exception("detached")
    assert download_bill._page_text(page) == ""
