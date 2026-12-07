"""Feature tests for the end-to-end pipeline orchestration (app._run_pipeline
and app.main).

These exercise the real stage-progression, idempotency, and state-file logic
while stubbing every dangerous boundary: no browser launches, no SMTP sends,
no Keychain reads, no chat.db access, and no zelle_pay subprocess. Each test
asserts both the process exit code and the observable side effects (which
emails fired, whether a Zelle was triggered, what landed in the state file).
"""
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import app  # noqa: E402
import browser_setup  # noqa: E402
import download_bill  # noqa: E402
import state as state_mod  # noqa: E402

YM = "2026-05"


@pytest.fixture
def pipeline(monkeypatch, state_dir, fake_pdf, bill_data):
    """Wire up every external boundary as a mock and hand them back so tests
    can tweak return values and assert on calls."""
    m = SimpleNamespace()

    m.parse_bill = MagicMock(return_value=bill_data)
    monkeypatch.setattr(app, "parse_bill", m.parse_bill)

    m.send_summary = MagicMock(return_value=True)
    m.send_confirmation = MagicMock(return_value=True)
    m.send_failure = MagicMock(return_value=True)
    monkeypatch.setattr(app.notify, "send_bill_summary_email", m.send_summary)
    monkeypatch.setattr(app.notify, "send_confirmation_email", m.send_confirmation)
    monkeypatch.setattr(app.notify, "send_failure_alert", m.send_failure)

    m.trigger_zelle = MagicMock(
        return_value={
            "status": "dry_run",
            "screenshot": "zelle_review_dryrun.png",
            "recipient_name": "Real Recipient",
        }
    )
    monkeypatch.setattr(app, "_trigger_zelle", m.trigger_zelle)

    m.config = {"ZELLE_AMOUNT_CAP": "300", "ZELLE_RECIPIENT_NAME": "Real Recipient"}
    monkeypatch.setattr(
        app,
        "get_env_or_keychain",
        lambda env_var, svc, account_name=None: m.config.get(env_var),
    )

    m.find_sms = MagicMock(
        return_value={
            "iso_date": "2026-05-04",
            "balance": 207.38,
            "sender": "2535",
            "text": "T-Mobile: Your bill is ready...",
        }
    )
    monkeypatch.setattr(app.sms_utils, "find_tmobile_bill_sms", m.find_sms)

    m.download = MagicMock(
        return_value={
            "status": "ok",
            "posted_date": "2026-05-04",
            "pdf_path": fake_pdf,
            "pdf_sha256": "deadbeef",
        }
    )
    monkeypatch.setattr(download_bill, "download_tmobile_bill", m.download)

    # Browser preflight: never start a Playwright driver or download Chromium.
    m.ensure_chromium = MagicMock(return_value="/fake/chromium")
    monkeypatch.setattr(
        app.browser_setup, "ensure_chromium", m.ensure_chromium
    )
    m.sleep = MagicMock()
    monkeypatch.setattr(app.time, "sleep", m.sleep)
    monkeypatch.setenv("TMO_RESPIN_DELAY_S", "0")

    monkeypatch.setenv("ZELLE_LIVE_SEND", "0")

    m.fake_pdf = fake_pdf
    m.bill_data = bill_data
    return m


def _state():
    return state_mod.load_state(YM)


# --------------------------------------------------------------------------
# Happy paths
# --------------------------------------------------------------------------

def test_dry_run_happy_path(pipeline):
    rc = app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    assert rc == 0
    pipeline.send_summary.assert_called_once()
    pipeline.trigger_zelle.assert_called_once()
    # Triggered with the special-pool amount, formatted to cents.
    assert pipeline.trigger_zelle.call_args[0][0] == pytest.approx(102.43)
    pipeline.send_confirmation.assert_not_called()

    st = _state()
    assert st["summary_emailed_at"]
    assert st["parsed_total"] == pytest.approx(207.38)
    assert st["special_amount"] == pytest.approx(102.43)
    # Dry-run must not pollute state with attempt/confirm markers.
    assert "zelle_attempted_at" not in st
    assert "zelle_confirmed_at" not in st


def test_live_send_happy_path(pipeline, monkeypatch):
    monkeypatch.setenv("ZELLE_LIVE_SEND", "1")
    pipeline.trigger_zelle.return_value = {
        "status": "sent",
        "confirmation_id": "CONF999",
        "screenshot": "zelle_confirmation_x.png",
        "recipient_name": "Real Recipient",
    }

    rc = app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    assert rc == 0
    pipeline.send_summary.assert_called_once()
    pipeline.send_confirmation.assert_called_once()
    kwargs = pipeline.send_confirmation.call_args.kwargs
    assert kwargs["amount"] == pytest.approx(102.43)
    assert kwargs["recipient_name"] == "Real Recipient"
    assert kwargs["confirmation_id"] == "CONF999"

    st = _state()
    assert st["zelle_attempted_at"]
    assert st["zelle_confirmed_at"]
    assert st["zelle_confirmation_id"] == "CONF999"


# --------------------------------------------------------------------------
# Stage 0 gating (no explicit PDF)
# --------------------------------------------------------------------------

def test_stage0_exits_when_already_paid(pipeline):
    state_mod.save_state(YM, {"zelle_confirmed_at": "2026-05-10T09:00:00"})

    rc = app._run_pipeline(YM, explicit_pdf=None, force=False)

    assert rc == 0
    pipeline.find_sms.assert_not_called()
    pipeline.parse_bill.assert_not_called()
    pipeline.trigger_zelle.assert_not_called()


def test_stage0_exits_when_no_sms_before_bill_date(pipeline, monkeypatch):
    monkeypatch.setattr(app, "_is_bill_available", lambda: False)
    pipeline.find_sms.return_value = None

    rc = app._run_pipeline(YM, explicit_pdf=None, force=False)

    assert rc == 0
    pipeline.find_sms.assert_called_once()
    pipeline.download.assert_not_called()
    pipeline.parse_bill.assert_not_called()


def test_stage0_triggers_when_bill_available_past_date_without_sms(pipeline, monkeypatch):
    monkeypatch.setattr(app, "_is_bill_available", lambda: True)
    pipeline.find_sms.return_value = None

    rc = app._run_pipeline(YM, explicit_pdf=None, force=False)

    assert rc == 0
    pipeline.find_sms.assert_called_once()
    pipeline.download.assert_called_once()
    pipeline.parse_bill.assert_called_once()


def test_stage0_ignores_sms_from_previous_month_and_exits(pipeline, monkeypatch):
    monkeypatch.setattr(app, "_is_bill_available", lambda: False)
    pipeline.find_sms.return_value = {
        "iso_date": "2026-04-25",
        "balance": 188.94,
        "sender": "2535",
        "text": "Your bill from last month...",
    }

    rc = app._run_pipeline(YM, explicit_pdf=None, force=False)

    assert rc == 0
    pipeline.find_sms.assert_called_once()
    pipeline.download.assert_not_called()
    pipeline.parse_bill.assert_not_called()


def test_stage0_with_require_bill_sms_exits_when_no_sms_even_past_bill_date(pipeline, monkeypatch):
    monkeypatch.setenv("REQUIRE_BILL_SMS", "true")
    monkeypatch.setattr(app, "_is_bill_available", lambda: True)
    pipeline.find_sms.return_value = None

    rc = app._run_pipeline(YM, explicit_pdf=None, force=False)

    assert rc == 0
    pipeline.find_sms.assert_called_once()
    pipeline.download.assert_not_called()
    pipeline.parse_bill.assert_not_called()


def test_stage0_with_require_bill_sms_downloads_when_valid_sms(pipeline, monkeypatch):
    monkeypatch.setenv("REQUIRE_BILL_SMS", "true")
    monkeypatch.setattr(app, "_is_bill_available", lambda: False)

    rc = app._run_pipeline(YM, explicit_pdf=None, force=False)

    assert rc == 0
    pipeline.find_sms.assert_called_once()
    pipeline.download.assert_called_once()
    pipeline.parse_bill.assert_called_once()



def test_stage0_records_sms_then_downloads_and_proceeds(pipeline):
    rc = app._run_pipeline(YM, explicit_pdf=None, force=False)

    assert rc == 0
    pipeline.find_sms.assert_called_once()
    pipeline.download.assert_called_once()
    st = _state()
    assert st["bill_sms_date"] == "2026-05-04"
    assert st["bill_sms_balance"] == pytest.approx(207.38)
    # The PDF is archived into tmo's own state dir, not left in Downloads.
    archived = state_mod.STATE_DIR / "bills" / f"bill_{YM}.pdf"
    assert st["pdf_path"] == str(archived)
    assert st["pdf_sha256"] == "deadbeef"


def test_reuses_pdf_from_state_instead_of_downloading(pipeline):
    """If a prior run already downloaded the PDF (state has a valid pdf_path),
    a re-run reuses it rather than driving the portal again."""
    state_mod.save_state(YM, {"pdf_path": pipeline.fake_pdf})

    rc = app._run_pipeline(YM, explicit_pdf=None, force=False)

    assert rc == 0
    pipeline.download.assert_not_called()
    pipeline.parse_bill.assert_called_once()


def test_download_not_new_exits_clean(pipeline):
    pipeline.download.return_value = {"status": "not_new", "posted_date": "2026-05-04"}

    rc = app._run_pipeline(YM, explicit_pdf=None, force=False)

    assert rc == 0
    pipeline.parse_bill.assert_not_called()
    pipeline.trigger_zelle.assert_not_called()


def test_download_error_sends_alert(pipeline):
    pipeline.download.return_value = {
        "status": "error",
        "error": "Login failed",
        "screenshot": "login_error.png",
    }

    rc = app._run_pipeline(YM, explicit_pdf=None, force=False)

    assert rc == 2
    pipeline.send_failure.assert_called_once()
    assert pipeline.send_failure.call_args[0][0] == "download"


# --------------------------------------------------------------------------
# Idempotency / safety gate
# --------------------------------------------------------------------------

def test_refuses_zelle_when_already_confirmed(pipeline):
    state_mod.save_state(YM, {"zelle_confirmed_at": "2026-05-10T09:00:00"})

    rc = app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    assert rc == 0
    pipeline.trigger_zelle.assert_not_called()
    pipeline.send_confirmation.assert_not_called()
    # No alert: a confirmed bill is the success state, not a failure.
    pipeline.send_failure.assert_not_called()


def test_over_cap_alerts_and_skips_zelle(pipeline):
    pipeline.config["ZELLE_AMOUNT_CAP"] = "50"  # bill special is 102.43

    rc = app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    assert rc == 0
    pipeline.trigger_zelle.assert_not_called()
    pipeline.send_failure.assert_called_once()
    assert pipeline.send_failure.call_args[0][0] == "zelle_gate"


def test_attempted_without_confirm_blocks_without_force(pipeline):
    state_mod.save_state(YM, {"zelle_attempted_at": "2026-05-10T09:00:00"})

    rc = app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    assert rc == 0
    pipeline.trigger_zelle.assert_not_called()
    pipeline.send_failure.assert_called_once()
    assert pipeline.send_failure.call_args[0][0] == "zelle_gate"


def test_gate_does_not_realert_when_already_flagged_unconfirmed(pipeline):
    """A month already flagged 'unconfirmed' at Stage 6 (the human was told to
    verify in BoA) must stay blocked but NOT re-send zelle_gate on every
    subsequent run - that repeat is noise, not new information."""
    state_mod.save_state(
        YM,
        {
            "zelle_attempted_at": "2026-05-07T13:00:00",
            "zelle_unconfirmed_at": "2026-05-07T13:01:00",
        },
    )

    rc = app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    assert rc == 0
    pipeline.trigger_zelle.assert_not_called()
    pipeline.send_failure.assert_not_called()


def test_gate_alerts_once_then_suppresses_for_bare_attempt(pipeline):
    """A bare stuck attempt (e.g. crash mid-Zelle) alerts on the FIRST blocked
    run and records it, then stays silent on later runs for the same state."""
    state_mod.save_state(YM, {"zelle_attempted_at": "2026-05-07T13:00:00"})

    rc1 = app._run_pipeline(YM, pipeline.fake_pdf, force=False)
    assert rc1 == 0
    assert pipeline.send_failure.call_count == 1
    assert _state().get("zelle_gate_alerted_at")

    rc2 = app._run_pipeline(YM, pipeline.fake_pdf, force=False)
    assert rc2 == 0
    # Still just the one alert from the first run - no daily repeats.
    assert pipeline.send_failure.call_count == 1


def test_over_cap_keeps_alerting_each_run(pipeline):
    """Config-style blocks (over-cap) are NOT deduped - they recur until fixed,
    so each run should still surface them."""
    pipeline.config["ZELLE_AMOUNT_CAP"] = "50"  # bill special is 102.43

    app._run_pipeline(YM, pipeline.fake_pdf, force=False)
    app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    assert pipeline.send_failure.call_count == 2
    assert all(
        c.args[0] == "zelle_gate" for c in pipeline.send_failure.call_args_list
    )


# --------------------------------------------------------------------------
# --mark-paid: reconcile a genuinely-paid-but-stuck month (the SAFE
# alternative to deleting the state file, which would re-pay).
# --------------------------------------------------------------------------

def test_mark_paid_reconciles_stuck_month(state_dir):
    state_mod.save_state(
        YM,
        {
            "zelle_attempted_at": "2026-05-07T13:00:00",
            "zelle_unconfirmed_at": "2026-05-07T13:01:00",
            "zelle_gate_alerted_at": "2026-05-08T09:00:00",
        },
    )

    rc = app._mark_paid_cli(["--mark-paid", "s1xrlf1ab", "--month", YM])

    assert rc == 0
    st = _state()
    assert st["zelle_confirmed_at"]
    assert st["zelle_confirmation_id"] == "s1xrlf1ab"
    assert st["zelle_reconciled_at"] == st["zelle_confirmed_at"]
    # Limbo flags cleared so the gate/dashboard see a clean paid month.
    assert "zelle_unconfirmed_at" not in st
    assert "zelle_gate_alerted_at" not in st


def test_mark_paid_without_id_records_paid_no_id(state_dir):
    state_mod.save_state(YM, {"zelle_attempted_at": "2026-05-07T13:00:00"})

    rc = app._mark_paid_cli(["--mark-paid", "--month", YM])

    assert rc == 0
    st = _state()
    assert st["zelle_confirmed_at"]
    assert st["zelle_confirmation_id"] is None


def test_mark_paid_is_noop_when_already_confirmed(state_dir):
    """Never overwrite a month that's already paid - preserve the original id."""
    state_mod.save_state(
        YM,
        {
            "zelle_confirmed_at": "2026-05-07T13:05:00",
            "zelle_confirmation_id": "ORIG123",
        },
    )

    rc = app._mark_paid_cli(["--mark-paid", "NEW999", "--month", YM])

    assert rc == 0
    assert _state()["zelle_confirmation_id"] == "ORIG123"


def test_mark_paid_rejects_bad_month(state_dir):
    assert app._mark_paid_cli(["--mark-paid", "s1xrlf1ab", "--month", "July"]) == 2


def test_mark_paid_then_normal_run_skips_and_is_silent(pipeline):
    """After reconciling, a normal run treats the month as already paid: no
    Zelle attempt and no alert."""
    app._mark_paid_cli(["--mark-paid", "s1xrlf1ab", "--month", YM])

    rc = app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    assert rc == 0
    pipeline.trigger_zelle.assert_not_called()
    pipeline.send_failure.assert_not_called()


# --------------------------------------------------------------------------
# Failure routing
# --------------------------------------------------------------------------

def test_parse_failure_sends_alert(pipeline):
    pipeline.parse_bill.return_value = None

    rc = app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    assert rc == 3
    pipeline.send_failure.assert_called_once()
    assert pipeline.send_failure.call_args[0][0] == "parse"
    pipeline.trigger_zelle.assert_not_called()


def test_missing_explicit_pdf_sends_alert(pipeline):
    rc = app._run_pipeline(YM, "/no/such/bill.pdf", force=False)

    assert rc == 2
    pipeline.send_failure.assert_called_once()
    assert pipeline.send_failure.call_args[0][0] == "download"


def test_zelle_send_error_sends_alert(pipeline, monkeypatch):
    monkeypatch.setenv("ZELLE_LIVE_SEND", "1")
    pipeline.trigger_zelle.return_value = {
        "status": "error",
        "error": "MFA timeout",
        "screenshot": "mfa_timeout.png",
    }

    rc = app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    assert rc == 6
    pipeline.send_failure.assert_called_once()
    assert pipeline.send_failure.call_args[0][0] == "zelle_send"
    pipeline.send_confirmation.assert_not_called()
    st = _state()
    assert st["zelle_attempted_at"]
    assert "zelle_confirmed_at" not in st


def test_summary_email_failure_alerts_but_continues(pipeline):
    pipeline.send_summary.return_value = False

    rc = app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    # Summary failure alerts but does not abort - the gate + dry-run still run.
    assert rc == 0
    assert pipeline.send_failure.call_args_list[0][0][0] == "summary_email"
    pipeline.trigger_zelle.assert_called_once()


# --------------------------------------------------------------------------
# --force behavior
# --------------------------------------------------------------------------

def test_force_resends_summary_when_already_sent(pipeline):
    state_mod.save_state(YM, {"summary_emailed_at": "2026-05-09T08:00:00"})

    rc = app._run_pipeline(YM, pipeline.fake_pdf, force=True)

    assert rc == 0
    pipeline.send_summary.assert_called_once()


def test_summary_skipped_when_already_sent_without_force(pipeline):
    state_mod.save_state(YM, {"summary_emailed_at": "2026-05-09T08:00:00"})

    rc = app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    assert rc == 0
    pipeline.send_summary.assert_not_called()
    # Zelle still proceeds (dry-run) - only the email is skipped.
    pipeline.trigger_zelle.assert_called_once()


# --------------------------------------------------------------------------
# main() argument handling
# --------------------------------------------------------------------------

def test_main_parses_force_flag(monkeypatch, state_dir):
    captured = {}

    def fake_pipeline(year_month, explicit_pdf, force=False):
        captured["explicit_pdf"] = explicit_pdf
        captured["force"] = force
        return 0

    monkeypatch.setattr(app, "_run_pipeline", fake_pipeline)
    monkeypatch.setattr(sys, "argv", ["app.py", "--force"])

    assert app.main() == 0
    assert captured["force"] is True
    assert captured["explicit_pdf"] is None


def test_main_parses_explicit_pdf_arg(monkeypatch, state_dir):
    captured = {}

    def fake_pipeline(year_month, explicit_pdf, force=False):
        captured["explicit_pdf"] = explicit_pdf
        captured["force"] = force
        return 0

    monkeypatch.setattr(app, "_run_pipeline", fake_pipeline)
    monkeypatch.setattr(sys, "argv", ["app.py", "/tmp/SummaryBill.pdf"])

    assert app.main() == 0
    assert captured["explicit_pdf"] == "/tmp/SummaryBill.pdf"
    assert captured["force"] is False


def test_main_crash_sends_alert_and_returns_1(monkeypatch, state_dir):
    monkeypatch.setattr(
        app, "_run_pipeline", MagicMock(side_effect=RuntimeError("boom"))
    )
    alert = MagicMock()
    monkeypatch.setattr(app.notify, "send_failure_alert", alert)
    monkeypatch.setattr(sys, "argv", ["app.py"])

    assert app.main() == 1
    alert.assert_called_once()
    assert alert.call_args[0][0] == "pipeline_crash"


def test_main_exits_cleanly_when_month_lock_already_held(monkeypatch, state_dir):
    """If another process already holds this month's lock, main() must exit 0
    without running the pipeline - the concurrent-double-pay guard."""
    ym = state_mod.current_year_month()
    run = MagicMock(return_value=0)
    monkeypatch.setattr(app, "_run_pipeline", run)
    monkeypatch.setattr(sys, "argv", ["app.py"])

    with state_mod.month_lock(ym) as held:
        assert held is True
        rc = app.main()

    assert rc == 0
    run.assert_not_called()


# --------------------------------------------------------------------------
# Unconfirmed live payment (Pay clicked, no confirmation ID captured)
# --------------------------------------------------------------------------

def test_zelle_sent_unconfirmed_flags_for_manual_review(pipeline, monkeypatch):
    monkeypatch.setenv("ZELLE_LIVE_SEND", "1")
    pipeline.trigger_zelle.return_value = {
        "status": "sent_unconfirmed",
        "confirmation_id": None,
        "screenshot": "zelle_review_x.png",
        "recipient_name": "Real Recipient",
    }

    rc = app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    assert rc == 6
    pipeline.send_failure.assert_called_once()
    assert pipeline.send_failure.call_args[0][0] == "zelle_unconfirmed"
    pipeline.send_confirmation.assert_not_called()

    st = _state()
    # Attempt is recorded (blocks auto-retry) but NOT marked confirmed/paid.
    assert st["zelle_attempted_at"]
    assert st["zelle_unconfirmed_at"]
    assert "zelle_confirmed_at" not in st


def test_zelle_sent_banner_only_marks_paid(pipeline, monkeypatch):
    """A 'sent' status with no reference number - BoA showed the 'payment sent'
    banner but the id couldn't be scraped - is a SUCCESS. zelle_pay already
    decided the payment went through, so app.py marks the month paid (which
    also hard-locks against a duplicate payment) and emails the confirmation
    instead of firing a false 'unconfirmed' alarm."""
    monkeypatch.setenv("ZELLE_LIVE_SEND", "1")
    pipeline.trigger_zelle.return_value = {
        "status": "sent",
        "confirmation_id": None,
        "payment_sent": True,
        "screenshot": "zelle_confirmation_x.png",
        "recipient_name": "Real Recipient",
    }

    rc = app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    assert rc == 0
    pipeline.send_failure.assert_not_called()
    pipeline.send_confirmation.assert_called_once()
    assert pipeline.send_confirmation.call_args.kwargs["confirmation_id"] is None

    st = _state()
    assert st["zelle_confirmed_at"]
    assert st.get("zelle_confirmation_id") is None
    assert "zelle_unconfirmed_at" not in st


# --------------------------------------------------------------------------
# Resilience: browser deleted by a machine cleanup, bill PDF deleted
# --------------------------------------------------------------------------

UNAVAILABLE = {
    "status": "error",
    "error": "Chromium failed to start after reinstalling",
    "error_kind": "browser_unavailable",
    "payment_attempted": False,
}
SENT = {
    "status": "sent",
    "confirmation_id": "CONF1",
    "screenshot": "zelle_confirmation_x.png",
    "recipient_name": "Real Recipient",
}


def test_preflight_runs_before_download_and_before_zelle(pipeline):
    rc = app._run_pipeline(YM, explicit_pdf=None, force=False)

    assert rc == 0
    assert pipeline.ensure_chromium.call_count == 2


def test_downloaded_pdf_survives_downloads_cleanup(pipeline):
    """After a download the next run reuses tmo's archived copy even if the
    original in ~/Downloads was deleted."""
    assert app._run_pipeline(YM, explicit_pdf=None, force=False) == 0
    os.remove(pipeline.fake_pdf)

    assert app._run_pipeline(YM, explicit_pdf=None, force=False) == 0

    pipeline.download.assert_called_once()
    archived = _state()["pdf_path"]
    assert os.path.exists(archived)
    assert pipeline.parse_bill.call_args[0][0] == archived


def test_archive_failure_falls_back_to_downloaded_path(pipeline, monkeypatch):
    monkeypatch.setattr(
        app.state_mod, "archive_pdf",
        MagicMock(side_effect=OSError("disk full")),
    )

    assert app._run_pipeline(YM, explicit_pdf=None, force=False) == 0
    assert _state()["pdf_path"] == pipeline.fake_pdf


def test_missing_stored_pdf_downloads_again_instead_of_not_new(pipeline):
    """A month whose stored PDF vanished must download it again and carry on.
    Passing the stored posted date would make download_bill answer 'not_new'
    and the run would exit 0 without ever paying."""
    state_mod.save_state(
        YM,
        {
            "pdf_path": "/gone/SummaryBill.pdf",
            "bill_posted_date": "2026-05-04",
        },
    )

    rc = app._run_pipeline(YM, explicit_pdf=None, force=False)

    assert rc == 0
    pipeline.download.assert_called_once_with()
    pipeline.trigger_zelle.assert_called_once()


def test_zelle_preflight_failure_never_marks_attempt(pipeline, monkeypatch):
    monkeypatch.setenv("ZELLE_LIVE_SEND", "1")
    pipeline.ensure_chromium.side_effect = (
        browser_setup.BrowserUnavailableError("offline")
    )

    with pytest.raises(browser_setup.BrowserUnavailableError):
        app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    pipeline.trigger_zelle.assert_not_called()
    assert "zelle_attempted_at" not in _state()


def test_zelle_browser_unavailable_rolls_back_attempt(pipeline, monkeypatch):
    """zelle_pay's browser never started, so BoA was never contacted: the
    attempt marker is undone, leaving the month retryable instead of locked
    for manual review."""
    monkeypatch.setenv("ZELLE_LIVE_SEND", "1")
    pipeline.trigger_zelle.return_value = dict(UNAVAILABLE)

    with pytest.raises(browser_setup.BrowserUnavailableError):
        app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    st = _state()
    assert "zelle_attempted_at" not in st
    assert "zelle_confirmed_at" not in st
    pipeline.send_failure.assert_not_called()

    # The very next run passes the safety gate and pays.
    pipeline.trigger_zelle.return_value = dict(SENT)
    assert app._run_pipeline(YM, pipeline.fake_pdf, force=False) == 0
    assert _state()["zelle_confirmed_at"]


def test_zelle_browser_unavailable_restores_earlier_attempt(
    pipeline, monkeypatch
):
    """Under --force a month may carry an attempt from an earlier run that
    could have paid. Rolling back this run must restore it, not erase it."""
    monkeypatch.setenv("ZELLE_LIVE_SEND", "1")
    state_mod.save_state(YM, {"zelle_attempted_at": "2026-05-06T09:00:00"})
    pipeline.trigger_zelle.return_value = dict(UNAVAILABLE)

    with pytest.raises(browser_setup.BrowserUnavailableError):
        app._run_pipeline(YM, pipeline.fake_pdf, force=True)

    assert _state()["zelle_attempted_at"] == "2026-05-06T09:00:00"


def test_dry_run_browser_unavailable_raises_without_state(pipeline):
    pipeline.trigger_zelle.return_value = dict(UNAVAILABLE)

    with pytest.raises(browser_setup.BrowserUnavailableError):
        app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    assert "zelle_attempted_at" not in _state()


def test_zelle_error_without_explicit_no_payment_keeps_attempt(
    pipeline, monkeypatch
):
    """Only an explicit payment_attempted=False is trusted. Anything else
    stays conservative: attempt kept, month blocked for manual review."""
    monkeypatch.setenv("ZELLE_LIVE_SEND", "1")
    result = dict(UNAVAILABLE)
    del result["payment_attempted"]
    pipeline.trigger_zelle.return_value = result

    rc = app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    assert rc == 6
    assert _state()["zelle_attempted_at"]
    assert pipeline.send_failure.call_args[0][0] == "zelle_send"


def test_respin_completes_payment_after_browser_recovers(
    pipeline, monkeypatch
):
    monkeypatch.setenv("ZELLE_LIVE_SEND", "1")
    pipeline.trigger_zelle.side_effect = [dict(UNAVAILABLE), dict(SENT)]

    rc = app._run_with_respin(YM, pipeline.fake_pdf, force=False)

    assert rc == 0
    assert pipeline.trigger_zelle.call_count == 2
    pipeline.send_summary.assert_called_once()  # not re-sent on re-spin
    pipeline.send_confirmation.assert_called_once()
    pipeline.send_failure.assert_not_called()
    pipeline.sleep.assert_called_once_with(0)
    st = _state()
    assert st["zelle_confirmed_at"]
    assert st["zelle_confirmation_id"] == "CONF1"


def test_respin_recovers_when_download_browser_was_missing(pipeline):
    pipeline.download.side_effect = [
        browser_setup.BrowserUnavailableError("missing"),
        pipeline.download.return_value,
    ]

    rc = app._run_with_respin(YM, explicit_pdf=None, force=False)

    assert rc == 0
    assert pipeline.download.call_count == 2
    pipeline.trigger_zelle.assert_called_once()


def test_respin_gives_up_with_classified_alert(monkeypatch, state_dir):
    run = MagicMock(side_effect=browser_setup.BrowserUnavailableError("gone"))
    monkeypatch.setattr(app, "_run_pipeline", run)
    alert = MagicMock()
    monkeypatch.setattr(app.notify, "send_failure_alert", alert)
    sleep = MagicMock()
    monkeypatch.setattr(app.time, "sleep", sleep)
    monkeypatch.setenv("TMO_RESPIN_ATTEMPTS", "3")
    monkeypatch.setenv("TMO_RESPIN_DELAY_S", "7")

    rc = app._run_with_respin(YM, None, force=False)

    assert rc == 4
    assert run.call_count == 3
    assert sleep.call_args_list == [((7,),), ((7,),)]
    alert.assert_called_once()
    stage, body = alert.call_args[0]
    assert stage == "browser_unavailable"
    assert "No Zelle payment was sent" in body
    assert "browser_setup.py" in body
    assert "gone" in body


def test_respin_settings_fall_back_on_bad_values(monkeypatch, state_dir):
    run = MagicMock(side_effect=browser_setup.BrowserUnavailableError("x"))
    monkeypatch.setattr(app, "_run_pipeline", run)
    monkeypatch.setattr(app.notify, "send_failure_alert", MagicMock())
    sleep = MagicMock()
    monkeypatch.setattr(app.time, "sleep", sleep)
    monkeypatch.setenv("TMO_RESPIN_ATTEMPTS", "lots")
    monkeypatch.setenv("TMO_RESPIN_DELAY_S", "-5")

    assert app._run_with_respin(YM, None) == 4
    assert run.call_count == 3
    assert sleep.call_args_list == [((0,),), ((0,),)]


def test_main_reports_browser_unavailable_not_pipeline_crash(
    monkeypatch, state_dir
):
    monkeypatch.setattr(
        app, "_run_pipeline",
        MagicMock(side_effect=browser_setup.BrowserUnavailableError("gone")),
    )
    alert = MagicMock()
    monkeypatch.setattr(app.notify, "send_failure_alert", alert)
    monkeypatch.setattr(app.time, "sleep", MagicMock())
    monkeypatch.setattr(sys, "argv", ["app.py"])

    assert app.main() == 4
    alert.assert_called_once()
    assert alert.call_args[0][0] == "browser_unavailable"


# --------------------------------------------------------------------------
# Zelle errors before the payment could be submitted stay retryable
# --------------------------------------------------------------------------

def test_zelle_error_before_submit_rolls_back_and_alerts(
    pipeline, monkeypatch
):
    """2026-12-07: BoA's Zelle page timed out before the recipient was even
    chosen. No payment could have moved, so the month must not be locked."""
    monkeypatch.setenv("ZELLE_LIVE_SEND", "1")
    pipeline.trigger_zelle.return_value = {
        "status": "error",
        "error": "Page.goto: Timeout 30000ms exceeded.",
        "screenshot": "zelle_error.png",
        "payment_attempted": False,
    }

    rc = app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    assert rc == 6
    assert "zelle_attempted_at" not in _state()
    stage, body = pipeline.send_failure.call_args[0][:2]
    assert stage == "zelle_send"
    assert body.startswith("No payment was sent")
    assert "next scheduled run will try again" in body
    assert "Page.goto: Timeout" in body

    # The next run passes the safety gate and pays.
    pipeline.trigger_zelle.return_value = dict(SENT)
    assert app._run_pipeline(YM, pipeline.fake_pdf, force=False) == 0
    assert _state()["zelle_confirmed_at"]


def test_zelle_error_after_submit_possible_keeps_attempt(
    pipeline, monkeypatch
):
    monkeypatch.setenv("ZELLE_LIVE_SEND", "1")
    pipeline.trigger_zelle.return_value = {
        "status": "error",
        "error": "Could not reach Review screen after amount entry.",
        "payment_attempted": True,
    }

    rc = app._run_pipeline(YM, pipeline.fake_pdf, force=False)

    assert rc == 6
    assert _state()["zelle_attempted_at"]
    body = pipeline.send_failure.call_args[0][1]
    assert not body.startswith("No payment was sent")


def test_zelle_error_before_submit_restores_earlier_attempt(
    pipeline, monkeypatch
):
    monkeypatch.setenv("ZELLE_LIVE_SEND", "1")
    state_mod.save_state(YM, {"zelle_attempted_at": "2026-05-06T09:00:00"})
    pipeline.trigger_zelle.return_value = {
        "status": "error",
        "error": "MFA timeout - OTP not entered",
        "payment_attempted": False,
    }

    assert app._run_pipeline(YM, pipeline.fake_pdf, force=True) == 6
    assert _state()["zelle_attempted_at"] == "2026-05-06T09:00:00"
    body = pipeline.send_failure.call_args[0][1]
    assert "earlier attempt from 2026-05-06T09:00:00" in body
