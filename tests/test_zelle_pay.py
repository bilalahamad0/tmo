"""Unit tests for the pure, non-browser logic in zelle_pay.py.

The Playwright flow itself can only run against a live Bank of America session
(see README "Tests"), but the surrounding decision logic - the live-send flag,
the confirmation-ID regexes, the final-action button matcher, and the OTP
delegation - is deterministic and tested here.
"""
import os
import sys
from unittest.mock import MagicMock

import pytest

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import zelle_pay  # noqa: E402


# --------------------------------------------------------------------------
# _live_send_enabled: the gate between dry-run and moving real money
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "value,expected",
    [
        ("1", True),
        (" 1 ", True),  # stripped
        ("0", False),
        ("", False),
        ("true", False),  # only the literal "1" enables live send
        ("2", False),
    ],
)
def test_live_send_enabled(monkeypatch, value, expected):
    monkeypatch.setenv("ZELLE_LIVE_SEND", value)
    assert zelle_pay._live_send_enabled() is expected


def test_live_send_disabled_when_unset(monkeypatch):
    monkeypatch.delenv("ZELLE_LIVE_SEND", raising=False)
    assert zelle_pay._live_send_enabled() is False


# --------------------------------------------------------------------------
# CONFIRMATION_PATTERNS: pull a confirmation ID off the BoA confirmation page
# --------------------------------------------------------------------------

def _match_confirmation(text):
    """Mirror the scan in _capture_confirmation: first pattern that hits wins."""
    for pat in zelle_pay.CONFIRMATION_PATTERNS:
        m = pat.search(text)
        if m:
            return m.group(1)
    return None


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Your payment is sent. Confirmation # ABC123", "ABC123"),
        ("Confirmation Number: XYZ-789", "XYZ-789"),
        ("Reference #: REF4567 for your records", "REF4567"),
        ("Transaction ID - TX12AB", "TX12AB"),
        ("Confirmation #conf99ab", "conf99ab"),  # IGNORECASE
    ],
)
def test_confirmation_patterns_extract_id(text, expected):
    assert _match_confirmation(text) == expected


def test_confirmation_pattern_ignores_short_ids():
    """The {3,} quantifier rejects 2-3 char noise so we don't latch onto a
    stray 'Confirmation # OK'."""
    assert _match_confirmation("Confirmation # OK") is None


def test_confirmation_pattern_returns_none_when_absent():
    assert _match_confirmation("Payment is on its way. Thank you.") is None


def test_extract_confirmation_id_from_real_boa_success_text():
    """Regression: the real BoA success page renders the label and the id in
    separate DOM nodes, so the scraped text is 'Confirmation #\\ns1xrlf1ab'.
    This exact payment was falsely reported 'unconfirmed' in production."""
    scraped = (
        "Success\nYour payment is sent.\nTo\nSachin Rath\n"
        "sachinbubun@gmail.com | Enrolled as SACHIN RATH\nFrom\n"
        "Adv Plus Banking - 9348\nAmount\n$89.17\nDate\nJul 07, 2026\n"
        "Confirmation #\ns1xrlf1ab\nSend another payment\nGo to Activity"
    )
    assert zelle_pay._extract_confirmation_id(scraped) == "s1xrlf1ab"


def test_extract_confirmation_id_none_on_empty():
    assert zelle_pay._extract_confirmation_id("") is None
    assert zelle_pay._extract_confirmation_id("Review your payment") is None


# --------------------------------------------------------------------------
# _payment_sent: BoA's 'payment sent' banner is a first-class success signal,
# independent of whether the reference number could be scraped.
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text",
    [
        "Your payment is sent.",          # the real BoA web banner
        "your payment is sent",           # case-insensitive
        "Your payment was sent",
        "Your payment has been sent",
        "Payment successfully sent",
        "Your money is on its way",
    ],
)
def test_payment_sent_detects_success_banner(text):
    assert zelle_pay._payment_sent(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Review your payment",
        "Pay $89.17 to Sachin Rath",   # the Review-screen action button label
        "Enter an amount to send",
    ],
)
def test_payment_sent_false_on_non_success(text):
    assert zelle_pay._payment_sent(text) is False


# --------------------------------------------------------------------------
# _classify_send: id OR banner -> 'sent'; neither -> 'sent_unconfirmed'
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "confirmation_id,payment_sent,expected",
    [
        ("s1xrlf1ab", True, "sent"),           # both signals
        ("s1xrlf1ab", False, "sent"),          # reference number alone
        (None, True, "sent"),                  # success banner alone
        (None, False, "sent_unconfirmed"),     # neither -> ambiguous
    ],
)
def test_classify_send(confirmation_id, payment_sent, expected):
    assert zelle_pay._classify_send(confirmation_id, payment_sent) == expected


# --------------------------------------------------------------------------
# _read_confirmation: reads the id/banner from the (iframe) DOM. The id and
# banner come from inner_text; text_content is a tightly-gated fallback that
# can only flip payment_sent, never store a (possibly mangled) id.
# --------------------------------------------------------------------------

class _FakeLocator:
    def __init__(self, inner, content):
        self._inner, self._content = inner, content

    def inner_text(self, timeout=None):
        if self._inner is None:
            raise RuntimeError("inner_text unavailable")
        return self._inner

    def text_content(self, timeout=None):
        if self._content is None:
            raise RuntimeError("text_content unavailable")
        return self._content


class _FakeFrame:
    def __init__(self, inner, content):
        self._loc = _FakeLocator(inner, content)

    def locator(self, _selector):
        return self._loc


class _FakePage:
    """Frame 0 is the (empty) main frame; frame 1 is BoA's Zelle iframe."""
    def __init__(self, inner, content):
        self.frames = [_FakeFrame("", ""), _FakeFrame(inner, content)]


def test_read_confirmation_clean_success_page():
    """inner_text renders block elements as newlines -> id parses cleanly and
    the banner is detected."""
    inner = (
        "Success\nYour payment is sent.\nAmount\n$89.17\n"
        "Confirmation #\ns1xrlf1ab\nGo to Activity"
    )
    cid, sent = zelle_pay._read_confirmation(_FakePage(inner, "ignored"))
    assert cid == "s1xrlf1ab"
    assert sent is True


def test_read_confirmation_banner_without_id():
    cid, sent = zelle_pay._read_confirmation(
        _FakePage("Your payment is sent.", "ignored")
    )
    assert cid is None
    assert sent is True


def test_read_confirmation_falls_back_to_text_content_when_inner_empty():
    """When inner_text is unreadable (None) the mashed text_content still proves
    a send happened -> payment_sent True, but NO mangled id is stored."""
    mashed = (
        "SuccessYour payment is sent.Amount$89.17"
        "Confirmation #s1xrlf1abSend another payment"
    )
    cid, sent = zelle_pay._read_confirmation(_FakePage(None, mashed))
    assert sent is True
    # The id would mangle to 's1xrlf1abSend' from text_content, so we store none.
    assert cid is None


def test_read_confirmation_does_not_use_text_content_when_inner_readable():
    """If inner_text returns real (non-success) text, the text_content fallback
    must stay OFF - otherwise a stray/hidden 'Confirmation #' could falsely mark
    a payment sent. Ambiguous -> (None, False) -> sent_unconfirmed upstream."""
    cid, sent = zelle_pay._read_confirmation(
        _FakePage("Review your payment", "Confirmation #hidden999")
    )
    assert cid is None
    assert sent is False


# --------------------------------------------------------------------------
# REVIEW_ACTION_PATTERN: identify the final Pay/Send button exactly
# --------------------------------------------------------------------------

@pytest.mark.parametrize("label", ["Pay", "Send", "Send Now", "pay", "SEND"])
def test_review_action_pattern_matches_final_buttons(label):
    assert zelle_pay.REVIEW_ACTION_PATTERN.match(label) is not None


@pytest.mark.parametrize(
    "label", ["Pay Bilal Ahamad", "Send Money", "Repay", "Send to Alice", "Payment"]
)
def test_review_action_pattern_rejects_non_final_buttons(label):
    """Anchored ^...$ match avoids firing on 'Pay <name>' / 'Send Money' that
    appear on earlier steps of the flow."""
    assert zelle_pay.REVIEW_ACTION_PATTERN.match(label) is None


# --------------------------------------------------------------------------
# get_last_sms_code: thin backwards-compat wrapper over sms_utils
# --------------------------------------------------------------------------

def test_get_last_sms_code_delegates_to_sms_utils(monkeypatch):
    fake = MagicMock(return_value="654321")
    monkeypatch.setattr(zelle_pay.sms_utils, "find_otp_code", fake)

    code = zelle_pay.get_last_sms_code(retries=3, delay_seconds=2)

    assert code == "654321"
    fake.assert_called_once_with(retries=3, delay_seconds=2)


def test_edit_button_keywords_cover_destructive_actions():
    """_find_recipient relies on these to skip Edit/Delete buttons that share
    the recipient's name - lock the contract."""
    for kw in ("edit", "delete", "remove", "manage"):
        assert kw in zelle_pay.EDIT_BUTTON_KEYWORDS


# --------------------------------------------------------------------------
# Browser cannot start: report "no payment attempted" so app.py can retry
# --------------------------------------------------------------------------

def test_browser_unavailable_reports_no_payment_attempted(
    monkeypatch, tmp_path
):
    """If Chromium cannot start, Bank of America was never contacted. The
    result must say so explicitly: app.py only undoes zelle_attempted_at
    (making the month retryable) on payment_attempted=False."""
    import contextlib

    import browser_setup

    config = {
        "BOA_USERNAME": "user",
        "BOA_PASSWORD": "pass",
        "ZELLE_RECIPIENT_NAME": "Real Recipient",
        "ZELLE_AMOUNT_CAP": "300",
    }
    monkeypatch.setattr(
        zelle_pay, "get_env_or_keychain", lambda env, svc: config.get(env)
    )
    monkeypatch.setattr(zelle_pay, "BROWSER_PROFILE_DIR", str(tmp_path / "p"))
    # Restore PLAYWRIGHT_BROWSERS_PATH after configure_browsers_path() sets it.
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "placeholder")
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH")

    @contextlib.contextmanager
    def fake_sync_playwright():
        yield MagicMock()

    monkeypatch.setattr(zelle_pay, "sync_playwright", fake_sync_playwright)
    monkeypatch.setattr(
        zelle_pay.browser_setup,
        "launch_persistent_context",
        MagicMock(side_effect=browser_setup.BrowserUnavailableError("gone")),
    )
    stealth = MagicMock()
    monkeypatch.setattr(zelle_pay, "Stealth", stealth)

    result = zelle_pay.handle_boa_zelle("82.49")

    assert result == {
        "status": "error",
        "error": "gone",
        "error_kind": "browser_unavailable",
        "payment_attempted": False,
    }
    stealth.assert_not_called()  # never got as far as a page


# --------------------------------------------------------------------------
# _wait_for_recipient: poll for the Pay button instead of "networkidle"
# --------------------------------------------------------------------------

class _Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_wait_for_recipient_returns_once_the_list_loads(monkeypatch):
    entry = object()
    finds = iter([None, None, entry])
    monkeypatch.setattr(zelle_pay, "_find_recipient", lambda p, n: next(finds))
    clock = _Clock()

    got = zelle_pay._wait_for_recipient(
        MagicMock(), "Real Recipient", sleep=clock.sleep, now=clock.now
    )

    assert got is entry
    assert clock.t == 6.0


def test_wait_for_recipient_gives_up_after_timeout(monkeypatch):
    monkeypatch.setattr(zelle_pay, "_find_recipient", lambda p, n: None)
    clock = _Clock()

    got = zelle_pay._wait_for_recipient(
        MagicMock(), "Real Recipient", timeout_s=45,
        sleep=clock.sleep, now=clock.now,
    )

    assert got is None
    assert clock.t >= 45


# --------------------------------------------------------------------------
# payment_attempted: False only before the first click that could submit
# --------------------------------------------------------------------------

@pytest.fixture
def boa(monkeypatch, tmp_path):
    """Run handle_boa_zelle against a mocked browser: login succeeds with no
    MFA, and individual steps are overridden per test."""
    import contextlib

    config = {
        "BOA_USERNAME": "user",
        "BOA_PASSWORD": "pass",
        "ZELLE_RECIPIENT_NAME": "Real Recipient",
        "ZELLE_AMOUNT_CAP": "300",
    }
    monkeypatch.setattr(
        zelle_pay, "get_env_or_keychain", lambda env, svc: config.get(env)
    )
    monkeypatch.setattr(zelle_pay, "BROWSER_PROFILE_DIR", str(tmp_path / "p"))
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "placeholder")
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH")
    monkeypatch.delenv("ZELLE_LIVE_SEND", raising=False)
    monkeypatch.setattr(zelle_pay.time, "sleep", lambda s: None)

    page = MagicMock()
    page.locator.return_value.filter.return_value.count.return_value = 0
    page.get_by_text.return_value.filter.return_value.count.return_value = 0
    context = MagicMock()
    context.pages = [page]

    @contextlib.contextmanager
    def fake_sync_playwright():
        yield MagicMock()

    monkeypatch.setattr(zelle_pay, "sync_playwright", fake_sync_playwright)
    monkeypatch.setattr(
        zelle_pay.browser_setup, "launch_persistent_context",
        MagicMock(return_value=context),
    )
    monkeypatch.setattr(zelle_pay, "Stealth", MagicMock())
    monkeypatch.setattr(
        zelle_pay, "_wait_for_recipient", MagicMock(return_value=MagicMock())
    )
    monkeypatch.setattr(
        zelle_pay, "_fill_amount", MagicMock(return_value=True)
    )
    monkeypatch.setattr(
        zelle_pay, "_advance_to_review", MagicMock(return_value=True)
    )
    return page


def test_zelle_page_timeout_reports_no_payment_attempted(boa):
    """2026-12-07: opening the Zelle page timed out. That is before any
    payment step, so the month must stay retryable."""
    boa.goto.side_effect = [None, TimeoutError("Page.goto: Timeout 60000ms")]

    result = zelle_pay.handle_boa_zelle("90.91")

    assert result["status"] == "error"
    assert "Timeout" in result["error"]
    assert result["payment_attempted"] is False
    zelle_pay._advance_to_review.assert_not_called()


def test_zelle_page_opens_without_waiting_for_networkidle(boa):
    zelle_pay._wait_for_recipient.return_value = None

    zelle_pay.handle_boa_zelle("90.91")

    zelle_url_call = boa.goto.call_args_list[1]
    assert zelle_url_call.args[0] == zelle_pay.ZELLE_HOME_URL
    assert zelle_url_call.kwargs["wait_until"] == "domcontentloaded"


def test_zelle_page_still_busy_is_not_fatal(boa):
    boa.wait_for_load_state.side_effect = TimeoutError("still busy")
    zelle_pay._wait_for_recipient.return_value = None

    result = zelle_pay.handle_boa_zelle("90.91")

    # It went on to look for the recipient instead of failing on the page.
    zelle_pay._wait_for_recipient.assert_called_once()
    assert "not found" in result["error"]


def test_recipient_not_found_reports_no_payment_attempted(boa):
    zelle_pay._wait_for_recipient.return_value = None

    result = zelle_pay.handle_boa_zelle("90.91")

    assert result["status"] == "error"
    assert result["payment_attempted"] is False


def test_amount_field_missing_reports_no_payment_attempted(boa):
    zelle_pay._fill_amount.return_value = False

    result = zelle_pay.handle_boa_zelle("90.91")

    assert result["status"] == "error"
    assert result["payment_attempted"] is False
    zelle_pay._advance_to_review.assert_not_called()


def test_review_not_reached_keeps_payment_possible(boa):
    """Advancing the form clicks label-matched buttons, so from that point a
    failure may not be assumed harmless."""
    zelle_pay._advance_to_review.return_value = False

    result = zelle_pay.handle_boa_zelle("90.91")

    assert result["status"] == "error"
    assert result["payment_attempted"] is True


def test_crash_while_advancing_keeps_payment_possible(boa):
    zelle_pay._advance_to_review.side_effect = RuntimeError("detached")

    result = zelle_pay.handle_boa_zelle("90.91")

    assert result["status"] == "error"
    assert result["payment_attempted"] is True


def test_dry_run_still_reaches_review(boa):
    result = zelle_pay.handle_boa_zelle("90.91")

    assert result["status"] == "dry_run"


@pytest.mark.parametrize(
    "overrides,amount",
    [
        ({"BOA_USERNAME": None}, "10.00"),
        ({"ZELLE_RECIPIENT_NAME": None}, "10.00"),
        ({}, "abc"),
        ({}, "0"),
        ({}, "999.00"),
    ],
)
def test_config_errors_report_no_payment_attempted(
    monkeypatch, overrides, amount
):
    config = {
        "BOA_USERNAME": "user",
        "BOA_PASSWORD": "pass",
        "ZELLE_RECIPIENT_NAME": "Real Recipient",
        "ZELLE_AMOUNT_CAP": "300",
    }
    config.update(overrides)
    monkeypatch.setattr(
        zelle_pay, "get_env_or_keychain", lambda env, svc: config.get(env)
    )

    result = zelle_pay.handle_boa_zelle(amount)

    assert result["status"] == "error"
    assert result["payment_attempted"] is False
