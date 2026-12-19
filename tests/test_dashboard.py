import json
import os
import sys

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import dashboard  # noqa: E402
import state as state_mod  # noqa: E402


def _write(d, month, data):
    (d / f"bill_{month}.json").write_text(json.dumps(data))


# --------------------------------------------------------------------------
# classify()
# --------------------------------------------------------------------------

def test_classify_paid_with_confirmation():
    assert dashboard.classify(
        {"zelle_confirmed_at": "x", "zelle_confirmation_id": "ABC123"}
    ) == dashboard.STATUS_PAID


def test_classify_paid_without_confirmation_id():
    assert dashboard.classify(
        {"zelle_confirmed_at": "x", "zelle_confirmation_id": None}
    ) == dashboard.STATUS_PAID_NO_ID


def test_classify_unconfirmed():
    assert dashboard.classify(
        {"zelle_unconfirmed_at": "x"}
    ) == dashboard.STATUS_UNCONFIRMED


def test_classify_attempted():
    assert dashboard.classify(
        {"zelle_attempted_at": "x"}
    ) == dashboard.STATUS_ATTEMPTED


def test_classify_emailed():
    assert dashboard.classify(
        {"summary_emailed_at": "x"}
    ) == dashboard.STATUS_EMAILED


def test_classify_parsed():
    assert dashboard.classify({"parsed_total": 100.0}) == dashboard.STATUS_PARSED


def test_classify_pending():
    assert dashboard.classify({}) == dashboard.STATUS_PENDING


# --------------------------------------------------------------------------
# load_transactions()
# --------------------------------------------------------------------------

def test_load_transactions_sorted_newest_first_and_skips_bad(tmp_path):
    _write(tmp_path, "2026-05", {"parsed_total": 207.38, "special_amount": 102.43,
                                 "zelle_confirmed_at": "t", "zelle_confirmation_id": "C1"})
    _write(tmp_path, "2026-06", {"parsed_total": 187.42})
    (tmp_path / "bill_2026-07.json").write_text("not json {{{")     # skipped
    (tmp_path / "bill_2026-08.json").write_text('["a", "list"]')    # non-dict, skipped
    (tmp_path / "ignore.json").write_text("{}")                     # wrong prefix

    recs = dashboard.load_transactions(state_dir=tmp_path)

    assert [r["month"] for r in recs] == ["2026-06", "2026-05"]
    assert recs[0]["status"] == dashboard.STATUS_PARSED
    assert recs[1]["status"] == dashboard.STATUS_PAID


def test_load_transactions_uses_state_dir_default(tmp_path, monkeypatch):
    monkeypatch.setattr(state_mod, "STATE_DIR", tmp_path)
    _write(tmp_path, "2026-05", {"parsed_total": 10.0})
    recs = dashboard.load_transactions()
    assert len(recs) == 1 and recs[0]["month"] == "2026-05"


# --------------------------------------------------------------------------
# summarize() / _money()
# --------------------------------------------------------------------------

def test_summarize_counts_and_totals():
    recs = [
        {"status": dashboard.STATUS_PAID, "special_amount": 100.0},
        {"status": dashboard.STATUS_PAID_NO_ID, "special_amount": 50.0},
        {"status": dashboard.STATUS_UNCONFIRMED, "special_amount": 0},
        {"status": dashboard.STATUS_PENDING},
    ]
    s = dashboard.summarize(recs)
    assert s["months"] == 4
    assert s["paid_count"] == 2
    assert s["paid_total"] == 150.0
    # A paid month without a scraped reference number is still paid (BoA
    # showed "payment sent"); only UNCONFIRMED needs a human here.
    assert s["attention"] == 1


def test_money_formatting_and_fallback():
    assert dashboard._money(1234.5) == "$1,234.50"
    assert dashboard._money(None) == "—"
    assert dashboard._money("oops") == "—"


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------

def test_render_html_contains_data_and_summary():
    recs = [
        {"month": "2026-05", "parsed_total": 207.38, "special_amount": 102.43,
         "status": dashboard.STATUS_PAID, "zelle_confirmation_id": "CONF1",
         "zelle_confirmed_at": "2026-05-07T16:57:15"},
    ]
    out = dashboard.render_html(recs, "2026-06-08T17:00:00")
    assert "<!DOCTYPE html>" in out
    assert "2026-05" in out
    assert "$207.38" in out
    assert "$102.43" in out
    assert "CONF1" in out
    assert "2026-06-08T17:00:00" in out


def test_render_html_escapes_and_handles_empty():
    out = dashboard.render_html([], "now")
    assert "No transactions recorded yet." in out


def test_render_html_escapes_malicious_confirmation_id():
    recs = [{"month": "2026-05", "status": dashboard.STATUS_PAID,
             "zelle_confirmation_id": "<script>alert(1)</script>"}]
    out = dashboard.render_html(recs, "now")
    assert "<script>alert(1)</script>" not in out
    assert "&lt;script&gt;" in out


def test_render_text_table_and_footer():
    recs = [{"month": "2026-05", "parsed_total": 207.38, "special_amount": 102.43,
             "status": dashboard.STATUS_PAID}]
    txt = dashboard.render_text(recs)
    assert "2026-05" in txt
    assert "1 month(s)" in txt
    assert "1 paid" in txt


# --------------------------------------------------------------------------
# main()
# --------------------------------------------------------------------------

def test_main_writes_html_and_returns_zero(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_mod, "STATE_DIR", tmp_path)
    _write(tmp_path, "2026-05", {"parsed_total": 207.38, "special_amount": 102.43,
                                 "zelle_confirmed_at": "t", "zelle_confirmation_id": "C1"})
    out_html = tmp_path / "dash.html"

    rc = dashboard.main([str(out_html)])

    assert rc == 0
    assert out_html.exists()
    content = out_html.read_text()
    assert "2026-05" in content and "$102.43" in content
    captured = capsys.readouterr()
    assert "2026-05" in captured.out
    assert "Dashboard written to" in captured.out


# --------------------------------------------------------------------------
# Run log
# --------------------------------------------------------------------------

SAMPLE_LOG = """\
stray line before any run
--- Automation Started: Tue Apr  7 01:08:23 PDT 2026 ---
No bill found for 202604. Initiating download...
ERROR: Download failed or file not found after download attempt.
--- Automation Started: Tue Apr  7 12:01:03 PDT 2026 ---
Parsing bill: /Users/someone/Downloads/SummaryBill_20260407.pdf
Bill parsed successfully.
Apr 04, 2026: \t $241.01
##############################
Mudit (408)555-0101: \t$26.24
Bilal2 (703)555-0102: \t$94.83
##############################
Total Bill: \t $241.01
Elite UI Email sent successfully!
--- Automation Completed Successfully for 202604 ---
--- Automation Skipped: Success marker for 202604 already exists. ---
--- Automation Started: Mon Dec  7 08:54:00 PST 2026 ---
Pipeline crashed: Executable doesn't exist at /Users/someone/Library/Caches/x
Sending failure alert to ['me@example.com'] (stage=pipeline_crash)...
--- Automation Exited With Code 1: Mon Dec  7 08:55:00 PST 2026 ---
MONTH      BILL TOTAL     SPECIAL  STATUS
2026-12       $202.61      $90.91  ATTEMPTED - no confirmation failed
--- Automation Started: Mon Dec  7 12:08:45 PST 2026 ---
Could not detect 'Bill posted MM/DD/YYYY' on the page.
Bill parsed successfully.
Stage 6: Triggering Zelle Payment of $90.91 (live=True)...
Error during Zelle process: Page.goto: Timeout 30000ms exceeded.
{"status": "error", "error": "Page.goto: Timeout"}
Sending failure alert to ['me@example.com'] (stage=zelle_send)...
--- Automation Exited With Code 6: Mon Dec  7 12:10:00 PST 2026 ---
--- Automation Started: Mon Dec  7 12:17:45 PST 2026 ---
Stage 6: Triggering Zelle Payment of $90.91 (live=True)...
Zelle send succeeded (BoA 'payment sent' banner detected; reference number not captured).
--- Automation Completed Successfully: Mon Dec  7 12:19:00 PST 2026 ---
--- Automation Started: Mon Dec  7 17:59:00 PST 2026 ---
Stage 0: Bill for 2026-12 already paid at 2026-12-07T12:18:48 (id=None). Exiting.
--- Automation Completed Successfully: Mon Dec  7 17:59:05 PST 2026 ---
--- Automation Started: Tue Dec  8 08:54:00 PST 2026 ---
Starting T-Mobile Local Bill Processor (stage-aware)...
"""


def _runs(text=SAMPLE_LOG):
    return dashboard.parse_runs(text.splitlines(keepends=True))


def test_parse_runs_splits_classifies_and_files_by_month():
    runs = _runs()
    assert [r["outcome"] for r in runs] == [
        "download_failed", "emailed", "skipped", "crashed", "zelle_failed",
        "paid", "already_paid", "no_result",
    ]
    assert [r["month"] for r in runs] == ["2026-04"] * 3 + ["2026-12"] * 5
    assert [r["exit_code"] for r in runs] == [None, 0, 0, 1, 6, 0, 0, None]
    # The bare 'Skipped' line is a run of its own, with no time.
    assert runs[2]["started"] is None and runs[2]["kind"] == "idle"
    assert runs[1]["started"] == dashboard.datetime(2026, 4, 7, 12, 1, 3)
    assert runs[3]["alert"] == "pipeline_crash"
    assert runs[4]["alert"] == "zelle_send"
    assert runs[4]["parsed"] is True


def test_parse_runs_ignores_what_follows_the_end_marker():
    crash = _runs()[3]
    # The dashboard summary after 'Exited With Code 1' is not part of the run.
    assert all("BILL TOTAL" not in line for line in crash["detail"].splitlines())
    assert crash["detail"].startswith("Executable doesn't exist at ~/Library")


def test_run_details_mask_personal_data_and_skip_notices():
    runs = _runs()
    assert runs[0]["detail"].startswith("ERROR: Download failed")
    # The 'Bill posted' notice and the JSON result line are not the error.
    assert runs[4]["detail"] == (
        "Error during Zelle process: Page.goto: Timeout 30000ms exceeded."
    )
    assert runs[5]["detail"] == "Sent $90.91, Bank of America showed 'payment sent'"
    assert runs[6]["detail"] == ""
    page = dashboard.render_html([], "now", runs)
    assert "someone" not in page and "example.com" not in page
    assert "555-01" not in page


def test_parse_split_keeps_names_and_amounts_only():
    split = _runs()[1]["split"]
    assert split == {"people": {"Mudit": 26.24, "Bilal2": 94.83}, "total": 241.01}
    assert dashboard.parse_split(["nothing here"]) is None


def test_parse_when_variants():
    assert dashboard._parse_when("Tue Apr  7 01:08:23 PDT 2026") == (
        dashboard.datetime(2026, 4, 7, 1, 8, 23)
    )
    assert dashboard._parse_when("Tue Apr 7 01:08:23 2026") is not None
    assert dashboard._parse_when("garbage") is None
    assert dashboard._parse_when("Tue Foo  7 01:08:23 PDT 2026") is None
    assert dashboard._parse_when("Tue Feb 30 01:08:23 PST 2026") is None
    assert dashboard._parse_when(None) is None


def test_parse_runs_with_unparseable_start_keeps_previous_month():
    runs = _runs(
        "--- Automation Started: Mon Dec  7 08:54:00 PST 2026 ---\n"
        "--- Automation Completed Successfully: x ---\n"
        "--- Automation Started: someday ---\n"
        "--- Automation Exited With Code 9: x ---\n"
    )
    assert [r["month"] for r in runs] == ["2026-12", "2026-12"]
    assert runs[0]["outcome"] == "completed"
    assert runs[1]["outcome"] == "failed" and runs[1]["started"] is None


def test_classify_run_branches():
    c = dashboard.classify_run
    assert c(["Zelle Pay was clicked but NO confirmation ID"], 6) == "unconfirmed"
    assert c(["Zelle dry-run completed. Screenshot: x"], 0) == "dry_run"
    assert c(["Zelle safety gate: over the cap"], 0) == "gate"
    assert c([], 4) == "browser_unavailable"
    assert c([], 2) == "download_failed"
    assert c([], 3) == "parse_failed"
    assert c([], 6) == "zelle_failed"
    assert c(["Stage 0: ... Exiting cleanly (no MFA push required)."], 0) == "no_bill"
    assert c(["No new bill posted yet. Exiting cleanly."], 0) == "no_bill"
    assert c(["Another run is already processing this month"], 0) == "busy"
    assert c(["Stage 4: Sending bill summary email..."], 0) == "emailed"
    assert c([], 0) == "completed"
    assert c([], None) == "no_result"


def test_run_detail_branches():
    d = dashboard._run_detail
    assert d("paid", ["Zelle send succeeded. Confirmation: ABC123"]) == (
        "Sent, reference ABC123"
    )
    assert "Review screen" in d("dry_run", [])
    assert d("gate", ["Zelle safety gate: amount over cap"]) == "amount over cap"
    assert "verify the payment" in d("unconfirmed", [])
    assert d("no_result", ["nothing useful"]) == ""
    long_line = "Error: " + "x" * 300
    assert len(d("failed", [long_line])) == 140


def test_load_runs_missing_file_is_empty(tmp_path):
    assert dashboard.load_runs(tmp_path / "nope.log") == []


# --------------------------------------------------------------------------
# Months, formatting and charts
# --------------------------------------------------------------------------

def _state_dec():
    rec = {"month": "2026-12", "parsed_total": 202.61, "special_amount": 90.91,
           "bill_sms_date": "2026-12-07", "summary_emailed_at": "2026-12-07T12:10:01",
           "zelle_attempted_at": "2026-12-07T12:17:47",
           "zelle_confirmed_at": "2026-12-09T12:18:48",
           "zelle_confirmation_id": "REF1", "zelle_reconciled_at": "x"}
    rec["status"] = dashboard.classify(rec)
    return rec


def test_build_months_merges_state_and_log():
    months = dashboard.build_months([_state_dec()], _runs())
    assert [m["month"] for m in months] == ["2026-12", "2026-04"]
    dec, apr = months
    assert dec["paid"] and dec["days_to_pay"] == 2
    assert dec["counts"] == {"fail": 2, "warn": 1, "work": 1, "idle": 1}
    assert dec["alerts"] == 2
    assert dec["parsed_at"] == dashboard.datetime(2026, 12, 7, 12, 8, 45)
    # April has no state file: its total comes from the logged split.
    assert apr["status"] == dashboard.STATUS_LOG_ONLY
    assert apr["bill_total"] == 241.01 and apr["zelle_amount"] is None


def test_build_months_skips_runs_without_a_month():
    run = dict(_runs()[0], month=None)
    assert dashboard.build_months([], [run]) == []


def test_render_html_full_page_with_runs():
    out = dashboard.render_html([_state_dec()], "2026-12-18T10:00:00", _runs())
    for text in ("December 2026", "April 2026", "Apr to Dec 2026",
                 "Paid via Zelle", "Alert emailed (zelle_send)",
                 "paid 2 days after the bill SMS", "reference REF1",
                 "marked paid by hand", "All 5 runs", "<svg", "data-tip=",
                 "Mudit", "$94.83", "8 runs since Apr 7 2026"):
        assert text in out, text


def test_render_html_singular_and_same_day_wording():
    rec = {"month": "2026-12", "parsed_total": 10.0, "special_amount": 5.0,
           "bill_sms_date": "2026-12-07", "zelle_confirmed_at": "2026-12-07T12:00:00"}
    rec["status"] = dashboard.classify(rec)
    run = _runs()[5]
    out = dashboard.render_html([rec], "now", [run])
    assert "1 scheduled run " in out or "1 scheduled run<" in out
    assert "paid the day the bill SMS arrived" in out


def test_render_html_attention_tile_and_no_runs():
    rec = {"month": "2026-12", "zelle_attempted_at": "x"}
    rec["status"] = dashboard.classify(rec)
    out = dashboard.render_html([rec], "now")
    assert "check Bank of America" in out
    assert "no runs in the log" in out
    assert "No scheduled runs logged yet." in out
    assert "automation.log (not found)" in out


def test_charts_empty_states():
    assert "No bill amounts" in dashboard.chart_amounts([])
    assert "No scheduled runs" in dashboard.chart_runs([])
    assert "No per-line charges" in dashboard._split_table([])


def test_span_and_label_helpers():
    assert dashboard._span("2026-11", "2027-02") == "Nov 2026 to Feb 2027"
    assert dashboard._span("2026-04", "2026-12") == "Apr to Dec 2026"
    assert dashboard._span("2026-12", "2026-12") == "December 2026"
    assert dashboard._month_label("bad") == "bad"
    assert dashboard._when(None) == "—"
    assert dashboard._when("not a date") == "not a date"
    assert dashboard._when("2026-12-07") == "Dec 7"
    assert dashboard._when("2026-12-07T12:18:48") == "Dec 7, 12:18"
    assert dashboard._to_date(None) is None
    assert dashboard._to_date("2026-12-07T25:00") == dashboard.date(2026, 12, 7)
    assert dashboard._to_date("junk") is None


def test_scale_and_column_geometry():
    assert dashboard._nice_scale(0) == (4.0, 1.0)
    top, step = dashboard._nice_scale(241.01)
    assert top >= 241.01 and step in (50, 100, 25)
    assert dashboard._column(0, 10, 16, 10) == ""
    assert dashboard._column(0, 0, 16, 100).startswith("M0.0,100.0")


def test_render_text_with_runs():
    txt = dashboard.render_text([], _runs())
    assert "8 scheduled run(s) logged · 3 failed" in txt


def test_main_reads_state_dir_and_log(tmp_path, capsys):
    sd = tmp_path / "state"
    sd.mkdir()
    _write(sd, "2026-12", {"parsed_total": 202.61, "special_amount": 90.91,
                           "zelle_confirmed_at": "2026-12-07T12:18:48"})
    log = tmp_path / "automation.log"
    log.write_text(SAMPLE_LOG)
    out_html = tmp_path / "dash.html"

    rc = dashboard.main([str(out_html), "--state-dir", str(sd), "--log", str(log)])

    assert rc == 0
    assert "Zelle failed" in out_html.read_text()
    assert "8 scheduled run(s) logged" in capsys.readouterr().out


def test_main_flag_without_value_is_an_error(capsys):
    assert dashboard.main(["--log"]) == 2
    assert "--log needs a path" in capsys.readouterr().out


# --------------------------------------------------------------------------
# Publishing: encryption and the gh-pages push
# --------------------------------------------------------------------------

import base64  # noqa: E402
import subprocess  # noqa: E402

import pytest  # noqa: E402
from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402

PASS = "correct horse battery staple"


def _decrypt(payload, passphrase):
    key = dashboard.derive_key(
        passphrase, base64.b64decode(payload["salt"]), payload["iter"]
    )
    return AESGCM(key).decrypt(
        base64.b64decode(payload["iv"]), base64.b64decode(payload["ct"]), None
    ).decode("utf-8")


def _sh(*args, cwd=None):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True
    ).stdout.decode("utf-8").strip()


@pytest.fixture
def pages_repo(tmp_path, state_dir, monkeypatch):
    """A checkout with the site files and a bare 'origin' to push to."""
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    _sh("init", "--bare", "-q", str(remote))
    _sh("init", "-q", str(repo))
    _sh("remote", "add", "origin", str(remote), cwd=repo)
    _sh("config", "user.name", "Test", cwd=repo)
    _sh("config", "user.email", "test@example.com", cwd=repo)
    (repo / "site").mkdir()
    (repo / "site" / "index.html").write_text("<!-- unlock page -->")
    (repo / "architecture.html").write_text("<p>diagram</p>")
    monkeypatch.setattr(dashboard, "PBKDF2_ITERATIONS", 1000)
    monkeypatch.setattr(dashboard, "get_env_or_keychain", lambda *a: PASS)
    return repo, remote


def _published(remote, path):
    return _sh("--git-dir", str(remote), "show", f"{dashboard.PAGES_BRANCH}:{path}")


def test_encrypt_page_round_trip_hides_the_page():
    salt = b"s" * 16
    key = dashboard.derive_key(PASS, salt, 1000)
    payload = dashboard.encrypt_page("<p>Mudit $26.24</p>", key, salt, 1000)
    assert payload["kdf"] == "PBKDF2-SHA256" and payload["iter"] == 1000
    assert _decrypt(payload, PASS) == "<p>Mudit $26.24</p>"
    assert "Mudit" not in json.dumps(payload)
    with pytest.raises(Exception):
        _decrypt(payload, "wrong passphrase!!")


def test_render_html_published_adds_forget_link_and_refresh():
    out = dashboard.render_html([], "now", [], published=True)
    assert 'id="forget"' in out and "tmo-dashboard-ct" in out
    plain = dashboard.render_html([], "now", [])
    assert 'id="forget"' not in plain and "tmo-dashboard-ct" not in plain


def test_push_site_replaces_the_branch_with_one_commit(pages_repo):
    repo, remote = pages_repo
    first = dashboard.push_site(str(repo), {"a.txt": b"one", "b.txt": b""})
    second = dashboard.push_site(str(repo), {"a.txt": b"two"})
    assert first != second
    assert _sh("--git-dir", str(remote), "rev-list", "--count",
               dashboard.PAGES_BRANCH) == "1"
    assert _published(remote, "a.txt") == "two"
    with pytest.raises(subprocess.CalledProcessError):
        _published(remote, "b.txt")
    # The checkout itself is untouched: no commits, nothing staged.
    assert _sh("status", "--porcelain", cwd=repo) == "?? architecture.html\n?? site/".strip()


def test_publish_encrypts_pushes_and_skips_when_unchanged(pages_repo, capsys):
    repo, remote = pages_repo
    runs = _runs()

    assert dashboard.publish([_state_dec()], runs, str(repo)) == 0
    payload = json.loads(_published(remote, "data.json"))
    page = _decrypt(payload, PASS)
    assert "Monthly history" in page and 'id="forget"' in page
    assert _published(remote, "index.html") == "<!-- unlock page -->"
    assert _published(remote, "architecture.html") == "<p>diagram</p>"
    commit = _sh("--git-dir", str(remote), "rev-parse", dashboard.PAGES_BRANCH)

    st = json.loads((state_mod.STATE_DIR / dashboard.PUBLISH_STATE).read_text())
    assert st["salt"] == payload["salt"] and st["commit"] == commit
    assert oct(os.stat(state_mod.STATE_DIR / dashboard.PUBLISH_STATE).st_mode)[-3:] == "600"
    assert "Dashboard published to" in capsys.readouterr().out

    # Same data: no push.
    assert dashboard.publish([_state_dec()], runs, str(repo)) == 0
    assert "not republished" in capsys.readouterr().out
    assert _sh("--git-dir", str(remote), "rev-parse", dashboard.PAGES_BRANCH) == commit

    # --force pushes again, with the same salt so saved keys keep working.
    assert dashboard.publish([_state_dec()], runs, str(repo), force=True) == 0
    again = json.loads(_published(remote, "data.json"))
    assert again["salt"] == payload["salt"] and again["iv"] != payload["iv"]

    # New data (one more run) is published without --force.
    assert dashboard.publish([_state_dec()], runs[:-1], str(repo)) == 0
    assert "Dashboard published to" in capsys.readouterr().out


def test_publish_replaces_a_bad_saved_salt(pages_repo):
    repo, remote = pages_repo
    (state_mod.STATE_DIR).mkdir(parents=True, exist_ok=True)
    (state_mod.STATE_DIR / dashboard.PUBLISH_STATE).write_text('{"salt": "c2hvcnQ="}')
    assert dashboard.publish([], [], str(repo)) == 0
    salt = json.loads(_published(remote, "data.json"))["salt"]
    assert len(base64.b64decode(salt)) == 16


def test_publish_needs_a_strong_passphrase(pages_repo, monkeypatch, capsys):
    repo, _ = pages_repo
    monkeypatch.setattr(dashboard, "get_env_or_keychain", lambda *a: None)
    assert dashboard.publish([], [], str(repo)) == 3
    assert "security add-generic-password" in capsys.readouterr().out
    monkeypatch.setattr(dashboard, "get_env_or_keychain", lambda *a: "short")
    assert dashboard.publish([], [], str(repo)) == 3
    assert "shorter than 11" in capsys.readouterr().out


def test_publish_push_failure_keeps_no_state(pages_repo, capsys):
    repo, _ = pages_repo
    _sh("remote", "set-url", "origin", str(repo.parent / "missing.git"), cwd=repo)
    assert dashboard.publish([], [], str(repo)) == 5
    assert "Dashboard not published: git push failed" in capsys.readouterr().out
    assert not (state_mod.STATE_DIR / dashboard.PUBLISH_STATE).exists()


def test_publish_without_architecture_page(pages_repo):
    repo, remote = pages_repo
    (repo / "architecture.html").unlink()
    assert dashboard.publish([], [], str(repo)) == 0
    with pytest.raises(subprocess.CalledProcessError):
        _published(remote, "architecture.html")


def test_load_publish_state_tolerates_bad_files(state_dir):
    assert dashboard._load_publish_state() == {}
    state_dir.mkdir(parents=True)
    (state_dir / dashboard.PUBLISH_STATE).write_text("[1, 2]")
    assert dashboard._load_publish_state() == {}
    (state_dir / dashboard.PUBLISH_STATE).write_text("not json")
    assert dashboard._load_publish_state() == {}


def test_main_publish_flag_and_no_local_file_by_default(tmp_path, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(dashboard, "publish",
                        lambda records, runs, repo, force=False: calls.append(force) or 0)
    monkeypatch.chdir(tmp_path)
    log = tmp_path / "automation.log"
    log.write_text(SAMPLE_LOG)
    args = ["--state-dir", str(tmp_path), "--log", str(log)]

    assert dashboard.main(args) == 0
    assert calls == [] and not list(tmp_path.glob("*.html"))
    assert dashboard.main(args + ["--publish", "--force"]) == 0
    assert calls == [True]
