"""Dashboard of every month's T-Mobile bill -> Zelle history.

Reads two local sources and renders a self-contained HTML page, plus a short
text summary on stdout:

  * the per-bill state files (~/.tmo_state/bill_<YYYY-MM>.json): where each
    month ended up (bill total, Zelle share, email and payment times);
  * the scheduler's run log (<repo>/automation.log): every scheduled run, what
    it did, and the per-line split that Stage 3 prints.

Phone numbers, email addresses and home-folder paths from the log are masked
before anything from it reaches the page, and the per-line split keeps only
the names and amounts. Building the page touches no network, chat.db or
browser, so it is safe to run at any time.

Publishing (--publish, which auto_process.sh runs after every pipeline run):
the page is encrypted with AES-256-GCM under a key derived (PBKDF2-SHA256)
from a passphrase in the Keychain (TMO_Dashboard_Passphrase, or the
TMO_DASHBOARD_PASSPHRASE env var), and pushed with site/index.html - the
unlock page that decrypts it in the browser - as a single commit that
replaces the gh-pages branch. GitHub Pages serves that branch at
https://bilalahamad0.github.io/tmo/. Only ciphertext leaves the machine; the
repo and the site are public, so the passphrase is the only protection.

Usage:
    python dashboard.py --publish [--force]      encrypt and push to gh-pages
    python dashboard.py out.html                 write a local copy instead
    python dashboard.py                          text summary only
    (any of them) [--state-dir DIR] [--log FILE]
"""
import base64
import glob
import hashlib
import html
import json
import math
import os
import re
import shutil
import subprocess  # nosec B404
import sys
import tempfile
from datetime import date, datetime

import state as state_mod
from security_utils import get_env_or_keychain


PAGES_BRANCH = "gh-pages"
PAGES_URL = "https://bilalahamad0.github.io/tmo/"
# Where the passphrase is looked up (names, not the secret itself).
PASSPHRASE_ENV = "TMO_DASHBOARD_PASSPHRASE"  # nosec B105
PASSPHRASE_SERVICE = "TMO_Dashboard_Passphrase"  # nosec B105
MIN_PASSPHRASE = 11
PBKDF2_ITERATIONS = 600_000
PUBLISH_STATE = "dashboard_publish.json"
PUSH_TIMEOUT_S = 120

STATUS_PAID = "PAID"
STATUS_PAID_NO_ID = "PAID (no confirmation id)"
STATUS_UNCONFIRMED = "UNCONFIRMED - verify in bank"
STATUS_ATTEMPTED = "ATTEMPTED - no confirmation"
STATUS_EMAILED = "EMAILED - awaiting Zelle"
STATUS_PARSED = "PARSED - not yet paid"
STATUS_PENDING = "PENDING"
STATUS_LOG_ONLY = "LOG ONLY - no state file"

# A payment without a scraped reference number is still a confirmed payment:
# zelle_pay only reports 'sent' after BoA's "payment sent" banner (see
# app.py, Stage 6), so it is not something a human has to look at.
_ATTENTION = {STATUS_UNCONFIRMED, STATUS_ATTEMPTED}
_PAID = {STATUS_PAID, STATUS_PAID_NO_ID}

_STATUS_VIEW = {
    STATUS_PAID: ("good", "Paid"),
    STATUS_PAID_NO_ID: ("good", "Paid, no reference number"),
    STATUS_UNCONFIRMED: ("warning", "Unconfirmed: check Bank of America"),
    STATUS_ATTEMPTED: ("warning", "Attempted: check Bank of America"),
    STATUS_EMAILED: ("neutral", "Emailed, not paid yet"),
    STATUS_PARSED: ("neutral", "Parsed, not paid yet"),
    STATUS_PENDING: ("neutral", "Pending"),
    STATUS_LOG_ONLY: ("neutral", "Run log only, no state file"),
}

# Run outcomes: key -> (label, kind). The kind groups outcomes for the
# charts and chips: work = the run moved the bill forward, idle = nothing to
# do, warn = a human may need to look, fail = the run failed.
OUTCOMES = {
    "paid": ("Paid via Zelle", "work"),
    "emailed": ("Bill emailed", "work"),
    "dry_run": ("Zelle dry run", "work"),
    "completed": ("Completed", "work"),
    "already_paid": ("Already paid", "idle"),
    "no_bill": ("Bill not ready yet", "idle"),
    "busy": ("Another run was active", "idle"),
    "skipped": ("Skipped, already done", "idle"),
    "gate": ("Held by the safety gate", "warn"),
    "unconfirmed": ("Payment not confirmed", "warn"),
    "no_result": ("No result logged", "warn"),
    "download_failed": ("Download failed", "fail"),
    "parse_failed": ("Parse failed", "fail"),
    "zelle_failed": ("Zelle failed", "fail"),
    "browser_unavailable": ("Browser unavailable", "fail"),
    "crashed": ("Crashed", "fail"),
    "failed": ("Failed", "fail"),
}
KINDS = ("fail", "warn", "work", "idle")  # bottom to top in the runs chart
_KIND_VIEW = {
    "work": ("good", "\u2713", "Did work"),
    "idle": ("neutral", "\u2013", "Nothing to do"),
    "warn": ("warning", "!", "Held or unclear"),
    "fail": ("critical", "\u2715", "Failed"),
}
_STATUS_ICON = {"good": "\u2713", "neutral": "\u2013", "warning": "!",
                "critical": "\u2715"}
_DOT = " \u00b7 "

_MONTH_ABBR = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_START_RE = re.compile(r"^--- Automation Started: (?P<when>.*?) ---\s*$")
_WHEN_RE = re.compile(
    r"(?P<mon>[A-Z][a-z]{2})\s+(?P<day>\d{1,2})\s+"
    r"(?P<h>\d{1,2}):(?P<m>\d{2}):(?P<s>\d{2})(?:\s+[A-Z]{2,5})?\s+(?P<year>\d{4})"
)
_END_OK = "--- Automation Completed Successfully"
_END_CODE_RE = re.compile(r"^--- Automation Exited With Code (?P<code>\d+)")
_SKIPPED = "--- Automation Skipped"
_ALERT_RE = re.compile(r"\(stage=(?P<stage>[a-z0-9_]+)\)")
_PAY_AMOUNT_RE = re.compile(r"Triggering Zelle Payment of \$(?P<amt>[\d,]+\.\d{2})")
_CONF_RE = re.compile(r"Zelle send succeeded\. Confirmation: (?P<id>\S+)")
_GATE_RE = re.compile(r"Zelle safety gate: (?P<reason>.+)")
_ERROR_RE = re.compile(
    r"(?i)(\berror\b|exception|timed? ?out|\bfailed\b|could ?n[o']t|crashed"
    r"|not found|doesn't exist)"
)
# Lines that look like errors but are not what made a run fail: alert
# bookkeeping, traceback frames, zelle_pay's JSON result, and download_bill's
# notice that it could not read the posted date (it carries on without it).
_NOT_ERRORS = (
    "Sending failure alert", "File ", "Traceback", "{",
    "Could not detect 'Bill posted",
)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE_RE = re.compile(r"\(?\b\d{3}\)?[\s.-]?\d{3}-\d{4}\b")
_HOME_RE = re.compile(r"/Users/[^/\s]+")
_PERSON_RE = re.compile(
    r"^(?P<name>[A-Za-z][\w .'&+-]{0,40}?)\s*\(\d{3}\)\s*\d{3}-\d{4}:"
    r"\s*\$(?P<amt>-?[\d,]+\.\d{2})$"
)
_TOTAL_RE = re.compile(r"^Total Bill:\s*\$(?P<amt>-?[\d,]+\.\d{2})$")


# --------------------------------------------------------------------------
# State files
# --------------------------------------------------------------------------

def classify(rec: dict) -> str:
    """Human-readable status for one month's state record."""
    if rec.get("zelle_confirmed_at"):
        return STATUS_PAID if rec.get("zelle_confirmation_id") else STATUS_PAID_NO_ID
    if rec.get("zelle_unconfirmed_at"):
        return STATUS_UNCONFIRMED
    if rec.get("zelle_attempted_at"):
        return STATUS_ATTEMPTED
    if rec.get("summary_emailed_at"):
        return STATUS_EMAILED
    if rec.get("parsed_total") is not None:
        return STATUS_PARSED
    return STATUS_PENDING


def load_transactions(state_dir=None) -> list:
    """Load every bill_<YYYY-MM>.json as a transaction record, newest first."""
    d = str(state_dir if state_dir is not None else state_mod.STATE_DIR)
    records = []
    for path in glob.glob(os.path.join(d, "bill_*.json")):
        base = os.path.basename(path)
        month = base[len("bill_"):-len(".json")]
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        data["month"] = month
        data["status"] = classify(data)
        records.append(data)
    records.sort(key=lambda r: r.get("month", ""), reverse=True)
    return records


# --------------------------------------------------------------------------
# Run log
# --------------------------------------------------------------------------

def _parse_when(text: str):
    """Parse `date` output such as 'Tue Apr  7 01:08:23 PDT 2026'."""
    m = _WHEN_RE.search(text or "")
    if not m or m.group("mon") not in _MONTH_ABBR:
        return None
    try:
        return datetime(
            int(m.group("year")), _MONTH_ABBR.index(m.group("mon")) + 1,
            int(m.group("day")), int(m.group("h")), int(m.group("m")),
            int(m.group("s")),
        )
    except ValueError:
        return None


def _num(text: str) -> float:
    return float(text.replace(",", ""))


def _scrub(text: str, limit: int = 140) -> str:
    """Mask emails, phone numbers and home paths; collapse whitespace."""
    text = _EMAIL_RE.sub("[email]", text)
    text = _PHONE_RE.sub("[phone]", text)
    text = _HOME_RE.sub("~", text)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


def classify_run(body: list, exit_code, skipped: bool = False) -> str:
    """Outcome key (see OUTCOMES) for one run's log lines."""
    text = "\n".join(body)
    if skipped:
        return "skipped"
    if "Zelle send succeeded" in text:
        return "paid"
    if "Zelle Pay was clicked but NO confirmation" in text:
        return "unconfirmed"
    if "Zelle dry-run completed" in text:
        return "dry_run"
    if "Zelle safety gate:" in text:
        return "gate"
    if "Pipeline crashed:" in text:
        return "crashed"
    if exit_code == 4:
        return "browser_unavailable"
    if exit_code == 2 or "ERROR: Download failed" in text:
        return "download_failed"
    if exit_code == 3:
        return "parse_failed"
    if exit_code == 6:
        return "zelle_failed"
    if exit_code not in (None, 0):
        return "failed"
    if "already paid at" in text:
        return "already_paid"
    if "Exiting cleanly" in text or "No new bill posted yet" in text:
        return "no_bill"
    if "Another run is already processing" in text:
        return "busy"
    if "Email sent successfully" in text or "Sending bill summary email" in text:
        return "emailed"
    if exit_code == 0:
        return "completed"
    return "no_result"


def parse_split(body: list):
    """The per-line split Stage 3 printed: names and amounts, no numbers."""
    people = {}
    total = None
    for raw in body:
        line = raw.strip()
        m = _PERSON_RE.match(line)
        if m:
            people[m.group("name").strip()] = _num(m.group("amt"))
            continue
        t = _TOTAL_RE.match(line)
        if t:
            total = _num(t.group("amt"))
    if not people:
        return None
    return {"people": people, "total": total}


def _run_detail(outcome: str, body: list) -> str:
    text = "\n".join(body)
    if outcome == "paid":
        amt = _PAY_AMOUNT_RE.search(text)
        conf = _CONF_RE.search(text)
        parts = [f"Sent ${amt.group('amt')}" if amt else "Sent"]
        parts.append(
            f"reference {conf.group('id')}" if conf
            else "Bank of America showed 'payment sent'"
        )
        return _scrub(", ".join(parts))
    if outcome == "dry_run":
        return "Stopped at the Review screen (ZELLE_LIVE_SEND is off)"
    if outcome == "gate":
        return _scrub(_GATE_RE.search(text).group("reason"))
    if outcome == "unconfirmed":
        return ("Pay was clicked, but no confirmation was captured: "
                "verify the payment in Bank of America")
    if OUTCOMES[outcome][1] not in ("fail", "warn"):
        return ""
    crash = re.search(r"Pipeline crashed: (?P<e>.+)", text)
    if crash:
        return _scrub(crash.group("e"))
    for raw in body:
        line = raw.strip()
        if (
            line
            and not line.startswith(_NOT_ERRORS)
            and _ERROR_RE.search(line)
        ):
            return _scrub(line)
    return ""


def _make_run(started, month, body, exit_code, skipped=False) -> dict:
    outcome = classify_run(body, exit_code, skipped)
    alert = _ALERT_RE.search("\n".join(body))
    text = "\n".join(body)
    return {
        "started": started,
        "month": month,
        "exit_code": exit_code,
        "outcome": outcome,
        "label": OUTCOMES[outcome][0],
        "kind": OUTCOMES[outcome][1],
        "detail": _run_detail(outcome, body),
        "alert": alert.group("stage") if alert else None,
        "parsed": "Bill parsed successfully" in text,
        "split": parse_split(body),
    }


def parse_runs(lines) -> list:
    """Split auto_process.sh's log into runs, oldest first.

    A run starts at '--- Automation Started: <date> ---' and ends at its
    'Completed Successfully' / 'Exited With Code N' line; what follows (the
    dashboard's own summary) is ignored. The first scheduler version logged
    a bare 'Automation Skipped' line with no start or date: each one is a
    run of its own, filed under the month before it.
    """
    runs = []
    cur = None
    last_month = None

    def finish():
        if cur is not None:
            runs.append(_make_run(
                cur["started"], cur["month"], cur["body"], cur["exit_code"]
            ))

    for raw in lines:
        line = raw.rstrip("\r\n")
        start = _START_RE.match(line)
        if start:
            finish()
            started = _parse_when(start.group("when"))
            if started:
                last_month = started.strftime("%Y-%m")
            cur = {"started": started, "month": last_month, "body": [],
                   "exit_code": None, "ended": False}
            continue
        if line.startswith(_SKIPPED):
            finish()
            cur = None
            runs.append(_make_run(None, last_month, [], 0, skipped=True))
            continue
        if cur is None or cur["ended"]:
            continue
        code = _END_CODE_RE.match(line)
        if line.startswith(_END_OK):
            cur["exit_code"], cur["ended"] = 0, True
        elif code:
            cur["exit_code"], cur["ended"] = int(code.group("code")), True
        else:
            cur["body"].append(line)
    finish()
    return runs


def load_runs(log_path) -> list:
    """Runs from the scheduler log; none if the log does not exist."""
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            return parse_runs(f)
    except OSError:
        return []


# --------------------------------------------------------------------------
# Month view
# --------------------------------------------------------------------------

def _to_date(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value)).date()
    except ValueError:
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            return None


def build_months(records: list, runs: list) -> list:
    """Merge state records and runs into one entry per month, newest first."""
    by_month = {}
    for rec in records:
        by_month[rec["month"]] = {"month": rec["month"], "state": rec, "runs": []}
    for run in runs:
        if not run.get("month"):
            continue
        entry = by_month.setdefault(
            run["month"], {"month": run["month"], "state": None, "runs": []}
        )
        entry["runs"].append(run)

    months = []
    for key in sorted(by_month, reverse=True):
        m = by_month[key]
        st = m["state"] or {}
        month_runs = m["runs"]
        split = next(
            (r["split"] for r in reversed(month_runs) if r["split"]), None
        )
        bill_total = st.get("parsed_total")
        if bill_total is None and split:
            bill_total = split.get("total")
        counts = {k: 0 for k in KINDS}
        for r in month_runs:
            counts[r["kind"]] += 1
        parsed_at = next(
            (r["started"] for r in month_runs if r["parsed"] and r["started"]),
            None,
        )
        sms_day = _to_date(st.get("bill_sms_date"))
        paid_day = _to_date(st.get("zelle_confirmed_at"))
        status = st.get("status") or STATUS_LOG_ONLY
        m.update({
            "status": status,
            "paid": status in _PAID,
            "bill_total": bill_total,
            "zelle_amount": st.get("special_amount"),
            "split": split,
            "counts": counts,
            "alerts": sum(1 for r in month_runs if r["alert"]),
            "parsed_at": parsed_at,
            "days_to_pay": (
                (paid_day - sms_day).days if sms_day and paid_day else None
            ),
        })
        months.append(m)
    return months


# --------------------------------------------------------------------------
# Formatting helpers
# --------------------------------------------------------------------------

def _money(v) -> str:
    try:
        return f"${float(v):,.2f}"
    except (TypeError, ValueError):
        return "—"


def _month_label(key: str, short: bool = False) -> str:
    try:
        d = datetime.strptime(key, "%Y-%m")
    except (TypeError, ValueError):
        return str(key)
    return d.strftime("%b" if short else "%B %Y")


def _span(first: str, last: str) -> str:
    """'Apr to Dec 2026', or 'Nov 2026 to Feb 2027' across years."""
    if first == last:
        return _month_label(first)
    if first[:4] == last[:4]:
        return (f"{_month_label(first, short=True)} to "
                f"{_month_label(last, short=True)} {last[:4]}")
    return (f"{_month_label(first, short=True)} {first[:4]} to "
            f"{_month_label(last, short=True)} {last[:4]}")


def _when(value, with_time: bool = True) -> str:
    """'Dec 7, 12:18' for a datetime or ISO string; '—' when missing."""
    if not value:
        return "—"
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value))
        except ValueError:
            return html.escape(str(value))
        if len(str(value)) <= 10:
            with_time = False
    out = f"{dt.strftime('%b')} {dt.day}"
    return f"{out}, {dt.strftime('%H:%M')}" if with_time else out


def _chip(cls: str, label: str) -> str:
    icon = _STATUS_ICON[cls]
    return (f'<span class="chip {cls}"><i aria-hidden="true">{icon}</i>'
            f"{html.escape(label)}</span>")


def _attr(text: str) -> str:
    return html.escape(text, quote=True).replace("\n", "&#10;")


def summarize(records: list) -> dict:
    paid_total = 0.0
    paid_count = 0
    attention = 0
    for r in records:
        st = r.get("status", "")
        if st in _PAID:
            paid_count += 1
            try:
                paid_total += float(r.get("special_amount") or 0)
            except (TypeError, ValueError):
                pass
        if st in _ATTENTION:
            attention += 1
    return {
        "months": len(records),
        "paid_count": paid_count,
        "paid_total": paid_total,
        "attention": attention,
    }


# --------------------------------------------------------------------------
# Charts (inline SVG, no scripts or fonts from the network)
# --------------------------------------------------------------------------

_W, _H = 520, 230
_L, _R, _T, _B = 46, 8, 12, 28


def _nice_scale(v: float):
    """A round axis top and step for values up to v (about 4 gridlines)."""
    if v <= 0:
        return 4.0, 1.0
    raw = v / 4
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    return step * math.ceil(v / step), step


def _column(x: float, top: float, w: float, base: float, r: float = 4) -> str:
    """Column path: 4px rounded data end, square at the baseline."""
    h = base - top
    if h <= 0:
        return ""
    r = min(r, h, w / 2)
    return (
        f'M{x:.1f},{base:.1f}V{top + r:.1f}Q{x:.1f},{top:.1f} {x + r:.1f},{top:.1f}'
        f'H{x + w - r:.1f}Q{x + w:.1f},{top:.1f} {x + w:.1f},{top + r:.1f}V{base:.1f}Z'
    )


def _axes(top_value: float, step: float, fmt) -> list:
    ph = _H - _T - _B
    out = ['<g class="grid">']
    ticks = int(round(top_value / step))
    for i in range(ticks + 1):
        v = i * step
        y = _T + ph - v / top_value * ph
        if i:
            out.append(f'<line x1="{_L}" x2="{_W - _R}" y1="{y:.1f}" y2="{y:.1f}"/>')
        out.append(
            f'<text x="{_L - 8}" y="{y + 4:.1f}" text-anchor="end">{fmt(v)}</text>'
        )
    base = _T + ph
    out.append(f'<line class="axis" x1="{_L}" x2="{_W - _R}" y1="{base}" y2="{base}"/>')
    out.append("</g>")
    return out


def _x_labels(keys: list, band: float) -> list:
    every = max(1, math.ceil(30 / band))
    out = []
    prev_year = None
    for i, key in enumerate(keys):
        year = key[:4]
        if i % every == 0:
            label = _month_label(key, short=True)
            if year != prev_year:
                label += f" \u2019{year[2:]}"
            x = _L + i * band + band / 2
            out.append(
                f'<text x="{x:.1f}" y="{_H - 9}" text-anchor="middle">{label}</text>'
            )
            prev_year = year
    return out


def _svg(title: str, body: list) -> str:
    return (
        f'<svg viewBox="0 0 {_W} {_H}" role="img" aria-label="{_attr(title)}">'
        + "".join(body) + "</svg>"
    )


def chart_amounts(months: list) -> str:
    """Grouped columns: bill total and Zelle share per month."""
    data = [m for m in reversed(months)
            if m["bill_total"] is not None or m["zelle_amount"] is not None]
    if not data:
        return '<p class="empty">No bill amounts recorded yet.</p>'
    peak = max(float(m["bill_total"] or 0) for m in data)
    peak = max(peak, max(float(m["zelle_amount"] or 0) for m in data))
    top, step = _nice_scale(peak)
    ph = _H - _T - _B
    base = _T + ph
    band = (_W - _L - _R) / len(data)
    bar_w = max(3.0, min(16.0, (band - 10) / 2))
    body = _axes(top, step, lambda v: f"${v:,.0f}")
    for i, m in enumerate(data):
        cx = _L + i * band + band / 2
        for value, x, cls in (
            (m["bill_total"], cx - 1 - bar_w, "s1"),
            (m["zelle_amount"], cx + 1, "s2"),
        ):
            if value is None:
                continue
            y = base - float(value) / top * ph
            path = _column(x, y, bar_w, base)
            if path:
                body.append(f'<path class="{cls}" d="{path}"/>')
        tip = (f"{_month_label(m['month'])}\nBill total {_money(m['bill_total'])}"
               f"\nZelle share {_money(m['zelle_amount'])}")
        body.append(
            f'<rect class="hit" x="{_L + i * band:.1f}" y="{_T}" width="{band:.1f}" '
            f'height="{ph}" tabindex="0" data-tip="{_attr(tip)}" '
            f'aria-label="{_attr(tip)}"/>'
        )
    body += _x_labels([m["month"] for m in data], band)
    return _svg("Bill total and Zelle share by month", body)


def chart_runs(months: list) -> str:
    """Stacked columns: scheduled runs per month by what they did."""
    data = [m for m in reversed(months) if m["runs"]]
    if not data:
        return '<p class="empty">No scheduled runs logged yet.</p>'
    top, step = _nice_scale(max(len(m["runs"]) for m in data))
    ph = _H - _T - _B
    base = _T + ph
    band = (_W - _L - _R) / len(data)
    col_w = max(3.0, min(24.0, band - 8))
    body = _axes(top, step, lambda v: f"{v:,.0f}")
    for i, m in enumerate(data):
        x = _L + i * band + (band - col_w) / 2
        stacked = [(k, m["counts"][k]) for k in KINDS if m["counts"][k]]
        cum = 0
        for j, (kind, n) in enumerate(stacked):
            y_low = base - cum / top * ph - (2 if cum else 0)
            y_high = base - (cum + n) / top * ph
            cum += n
            if y_low - y_high < 0.5:
                continue
            if j == len(stacked) - 1:
                body.append(
                    f'<path class="k-{kind}" d="{_column(x, y_high, col_w, y_low)}"/>'
                )
            else:
                body.append(
                    f'<rect class="k-{kind}" x="{x:.1f}" y="{y_high:.1f}" '
                    f'width="{col_w:.1f}" height="{y_low - y_high:.1f}"/>'
                )
        c = m["counts"]
        tip = (f"{_month_label(m['month'])}\n{len(m['runs'])} scheduled runs\n"
               f"{c['work']} did work \u00b7 {c['idle']} nothing to do\n"
               f"{c['fail']} failed \u00b7 {c['warn']} held or unclear")
        body.append(
            f'<rect class="hit" x="{_L + i * band:.1f}" y="{_T}" width="{band:.1f}" '
            f'height="{ph}" tabindex="0" data-tip="{_attr(tip)}" '
            f'aria-label="{_attr(tip)}"/>'
        )
    body += _x_labels([m["month"] for m in data], band)
    return _svg("Scheduled runs per month by outcome", body)


# --------------------------------------------------------------------------
# Page
# --------------------------------------------------------------------------

def _tile(label: str, value: str, note: str = "", cls: str = "") -> str:
    note_html = f'<div class="d">{note}</div>' if note else ""
    return (f'<div class="tile {cls}"><div class="k">{label}</div>'
            f'<div class="v">{value}</div>{note_html}</div>')


def _runs_table(runs: list) -> str:
    rows = []
    for r in runs:
        cls, icon, _ = _KIND_VIEW[r["kind"]]
        alert = (f' <span class="note">Alert emailed ({html.escape(r["alert"])})</span>'
                 if r["alert"] else "")
        when = _when(r["started"]) if r["started"] else "time not logged"
        rows.append(
            f'<tr><td class="mono">{when}</td>'
            f'<td>{_chip(cls, r["label"])}</td>'
            f'<td>{html.escape(r["detail"])}{alert}</td></tr>'
        )
    return ('<table class="runs"><thead><tr><th>Run</th><th>Outcome</th>'
            '<th>Detail</th></tr></thead><tbody>' + "".join(rows)
            + "</tbody></table>")


def _month_card(m: dict) -> str:
    st = m["state"] or {}
    cls, label = _STATUS_VIEW.get(m["status"], ("neutral", m["status"]))
    steps = [
        ("Bill SMS", _when(st.get("bill_sms_date"), with_time=False),
         bool(st.get("bill_sms_date"))),
        ("Downloaded and parsed", _when(m["parsed_at"]), bool(m["parsed_at"])),
        ("Summary emailed", _when(st.get("summary_emailed_at")),
         bool(st.get("summary_emailed_at"))),
        ("Paid via Zelle", _when(st.get("zelle_confirmed_at")),
         bool(st.get("zelle_confirmed_at"))),
    ]
    steps_html = "".join(
        '<li class="{}"><span class="k">{}</span><span class="t">{}</span></li>'
        .format("done" if done else "", k, t)
        for k, t, done in steps
    )
    facts = []
    runs = m["runs"]
    c = m["counts"]
    if runs:
        facts.append(f"{len(runs)} scheduled run{'s' if len(runs) != 1 else ''}")
        if c["fail"]:
            facts.append(f"{c['fail']} failed")
        if c["warn"]:
            facts.append(f"{c['warn']} held or unclear")
        if m["alerts"]:
            facts.append(f"{m['alerts']} alert email{'s' if m['alerts'] != 1 else ''}")
    else:
        facts.append("no runs in the log")
    if m["days_to_pay"] is not None:
        d = m["days_to_pay"]
        facts.append("paid the day the bill SMS arrived" if d == 0
                     else f"paid {d} day{'s' if d != 1 else ''} after the bill SMS")
    if st.get("zelle_confirmation_id"):
        facts.append("reference " + html.escape(str(st["zelle_confirmation_id"])))
    if st.get("zelle_reconciled_at"):
        facts.append("marked paid by hand (--mark-paid)")

    key_runs = [r for r in runs if r["kind"] != "idle"]
    key_html = _runs_table(key_runs) if key_runs else ""
    all_html = (
        f'<details><summary>All {len(runs)} runs</summary>{_runs_table(runs)}</details>'
        if runs else ""
    )
    return (
        f'<article class="month" id="m-{html.escape(m["month"])}"><header>'
        f'<h3>{_month_label(m["month"])}</h3>{_chip(cls, label)}'
        f'<span class="amt">Bill <b>{_money(m["bill_total"])}</b></span>'
        f'<span class="amt">Zelle share <b>{_money(m["zelle_amount"])}</b></span>'
        f'</header><ol class="steps">{steps_html}</ol>'
        f'<p class="facts">{_DOT.join(facts)}</p>{key_html}{all_html}</article>'
    )


def _split_table(months: list) -> str:
    rows = [m for m in months if m["split"] or m["bill_total"] is not None]
    if not rows:
        return '<p class="empty">No per-line charges logged yet.</p>'
    names = []
    for m in reversed(rows):
        for name in (m["split"] or {}).get("people", {}):
            if name not in names:
                names.append(name)
    head = "".join(f"<th class=\"num\">{html.escape(n)}</th>" for n in names)
    body = []
    for m in rows:
        people = (m["split"] or {}).get("people", {})
        cells = "".join(
            f'<td class="num">{_money(people.get(n))}</td>' for n in names
        )
        body.append(
            f'<tr><td>{_month_label(m["month"])}</td>{cells}'
            f'<td class="num"><b>{_money(m["bill_total"])}</b></td>'
            f'<td class="num">{_money(m["zelle_amount"])}</td></tr>'
        )
    return ('<div class="scroll"><table><thead><tr><th>Month</th>' + head
            + '<th class="num">Bill total</th><th class="num">Zelle share</th>'
            '</tr></thead><tbody>' + "".join(body) + "</tbody></table></div>")


def render_html(records: list, generated_at: str, runs=None,
                published: bool = False) -> str:
    """The dashboard page. published=True adds the controls the encrypted
    site needs: a link to forget the passphrase, and a check every five
    minutes that reloads the page when the Mini publishes new data."""
    runs = runs or []
    months = build_months(records, runs)
    s = summarize(records)
    totals = [float(m["bill_total"]) for m in months if m["bill_total"] is not None]
    failed = sum(m["counts"]["fail"] for m in months)
    first_run = next((r["started"] for r in runs if r["started"]), None)
    span = _span(months[-1]["month"], months[0]["month"]) if months else ""
    tiles = "".join([
        _tile("Paid via Zelle", _money(s["paid_total"]),
              f"{s['paid_count']} month{'s' if s['paid_count'] != 1 else ''}"),
        _tile("Months", str(len(months)), span),
        _tile("Average bill",
              _money(sum(totals) / len(totals)) if totals else "—",
              f"over {len(totals)} month{'s' if len(totals) != 1 else ''}"),
        _tile("Scheduled runs", f"{len(runs):,}",
              f"{failed} failed" if runs else "no run log found"),
        _tile("Needs attention", str(s["attention"]),
              "check Bank of America" if s["attention"] else "nothing open",
              "warn" if s["attention"] else ""),
    ])
    legend_amounts = (
        '<div class="legend"><span><i class="s1"></i>Bill total</span>'
        '<span><i class="s2"></i>Zelle share</span></div>'
    )
    legend_runs = '<div class="legend">' + "".join(
        f'<span><i class="k-{k}"></i>{_KIND_VIEW[k][1]} {_KIND_VIEW[k][2]}</span>'
        for k in reversed(KINDS)
    ) + "</div>"
    cards = "".join(_month_card(m) for m in months) or (
        '<p class="empty">No transactions recorded yet.</p>'
    )
    log_note = (f"automation.log ({len(runs):,} runs since {_when(first_run, False)}"
                f" {first_run.year})" if first_run else "automation.log (not found)")
    return "".join([
        "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        "<title>T-Mobile to Zelle - Monthly History</title>\n<style>",
        _CSS,
        "</style>\n</head>\n<body>\n<main>\n",
        "<h1>T-Mobile \u2192 Zelle \u00b7 Monthly history</h1>",
        f'<div class="sub">Generated {html.escape(generated_at)} \u00b7 sources: '
        f"~/.tmo_state/bill_*.json and {html.escape(log_note)}</div>",
        f'<section class="tiles">{tiles}</section>',
        '<section class="charts">',
        '<div class="panel"><h3>Bill total and Zelle share</h3>'
        '<div class="sub">Per month. Hover a month for the amounts; the table '
        f"below has every value.</div>{legend_amounts}{chart_amounts(months)}</div>",
        '<div class="panel"><h3>Scheduled runs</h3>'
        '<div class="sub">Every run auto_process.sh started, by what it did. '
        "Running app.py by hand skips this log.</div>"
        f"{legend_runs}{chart_runs(months)}</div>",
        "</section>",
        "<h2>Month by month</h2>",
        cards,
        "<h2>Charges per line</h2>",
        _split_table(months),
        '<div id="tip" role="tooltip" hidden></div>',
        _PUBLISHED_FOOTER if published else "",
        "<script>", _JS, _PUBLISHED_JS if published else "",
        "</script>\n</main>\n</body>\n</html>\n",
    ])


def render_text(records: list, runs=None) -> str:
    header = f"{'MONTH':<9}{'BILL TOTAL':>12}{'SPECIAL':>12}  STATUS"
    lines = [header, "-" * (len(header) + 8)]
    for r in records:
        lines.append(
            f"{r.get('month', ''):<9}{_money(r.get('parsed_total')):>12}"
            f"{_money(r.get('special_amount')):>12}  {r.get('status', '')}"
        )
    s = summarize(records)
    lines.append("")
    lines.append(
        f"{s['months']} month(s) · {s['paid_count']} paid · "
        f"total paid {_money(s['paid_total'])} · {s['attention']} need attention"
    )
    if runs:
        failed = sum(1 for r in runs if r["kind"] == "fail")
        lines.append(f"{len(runs)} scheduled run(s) logged · {failed} failed")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Publishing: encrypt, then replace the gh-pages branch
# --------------------------------------------------------------------------

def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def derive_key(passphrase: str, salt: bytes, iterations: int = None) -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha256", passphrase.encode("utf-8"), salt,
        iterations or PBKDF2_ITERATIONS, dklen=32,
    )


def encrypt_page(page: str, key: bytes, salt: bytes,
                 iterations: int = None) -> dict:
    """data.json for site/index.html: AES-256-GCM, ciphertext + tag.

    `iterations` must be the count `key` was derived with: the unlock page
    reads it from here to derive the same key from the passphrase.
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    iv = os.urandom(12)
    ct = AESGCM(key).encrypt(iv, page.encode("utf-8"), None)
    return {"v": 1, "kdf": "PBKDF2-SHA256",
            "iter": iterations or PBKDF2_ITERATIONS,
            "salt": _b64(salt), "iv": _b64(iv), "ct": _b64(ct)}


def _publish_state_path():
    return os.path.join(str(state_mod.STATE_DIR), PUBLISH_STATE)


def _load_publish_state() -> dict:
    try:
        with open(_publish_state_path()) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_publish_state(data: dict) -> None:
    path = _publish_state_path()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _git(repo: str, *args, data: bytes = None, timeout: int = 30) -> str:
    git = shutil.which("git") or "/usr/bin/git"
    # Fixed argv, no shell; arguments are object ids, refs and our own text.
    proc = subprocess.run(  # nosec B603
        [git, "-C", repo, *args], input=data, capture_output=True,
        timeout=timeout, check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"git {args[0]} failed: {err[-500:]}")
    return proc.stdout.decode("utf-8").strip()


def push_site(repo: str, files: dict, branch: str = PAGES_BRANCH,
              remote: str = "origin") -> str:
    """Replace `branch` on `remote` with one commit holding exactly `files`.

    Built with git plumbing (hash-object, mktree, commit-tree), so the
    working tree, index and current branch of `repo` are never touched,
    and force-pushed, so the branch never accumulates history.
    """
    entries = []
    for name in sorted(files):
        sha = _git(repo, "hash-object", "-w", "--stdin", data=files[name])
        entries.append(f"100644 blob {sha}\t{name}\n")
    tree = _git(repo, "mktree", data="".join(entries).encode("utf-8"))
    commit = _git(repo, "commit-tree", tree, "-m",
                  "Publish the encrypted tmo dashboard")
    _git(repo, "push", "--force", "--quiet", remote,
         f"{commit}:refs/heads/{branch}", timeout=PUSH_TIMEOUT_S)
    return commit


def _site_files(repo: str, data_json: bytes) -> dict:
    with open(os.path.join(repo, "site", "index.html"), "rb") as f:
        files = {"index.html": f.read(), "data.json": data_json,
                 ".nojekyll": b""}
    # Keep the README's link to the architecture diagram working.
    arch = os.path.join(repo, "architecture.html")
    if os.path.exists(arch):
        with open(arch, "rb") as f:
            files["architecture.html"] = f.read()
    return files


def publish(records: list, runs: list, repo: str, force: bool = False) -> int:
    """Encrypt the dashboard and push it to gh-pages. 0 = published or
    unchanged, 3 = not configured, 5 = push failed."""
    passphrase = get_env_or_keychain(PASSPHRASE_ENV, PASSPHRASE_SERVICE)
    if not passphrase:
        print(
            "Dashboard not published: no passphrase. On this Mac, run\n"
            f"  security add-generic-password -a \"$USER\" -s {PASSPHRASE_SERVICE} -w"
        )
        return 3
    if len(passphrase) < MIN_PASSPHRASE:
        print(
            f"Dashboard not published: the passphrase is shorter than "
            f"{MIN_PASSPHRASE} characters, too weak for data anyone can download."
        )
        return 3

    st = _load_publish_state()
    try:
        salt = base64.b64decode(st["salt"], validate=True)
        if len(salt) != 16:
            raise ValueError
    except (KeyError, ValueError, TypeError):
        salt = os.urandom(16)
    key = derive_key(passphrase, salt)

    # Skip the push when nothing changed: same data, unlock page, diagram
    # and key. The timestamp is left out so a run that added nothing to the
    # log does not republish.
    files_probe = _site_files(repo, b"")
    digest = hashlib.sha256()
    digest.update(render_html(records, "", runs, published=True).encode("utf-8"))
    for name in sorted(files_probe):
        digest.update(name.encode("utf-8") + b"\0" + files_probe[name])
    digest.update(hashlib.sha256(key).digest())
    digest = digest.hexdigest()
    if not force and st.get("digest") == digest:
        print(f"Dashboard unchanged since {st.get('published_at')}; not republished.")
        return 0

    published_at = state_mod.now_iso()
    page = render_html(records, published_at, runs, published=True)
    data_json = json.dumps(encrypt_page(page, key, salt)).encode("utf-8")
    try:
        commit = push_site(repo, _site_files(repo, data_json))
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        print(f"Dashboard not published: {e}")
        return 5
    _save_publish_state({"salt": _b64(salt), "digest": digest,
                         "published_at": published_at, "commit": commit})
    print(f"Dashboard published to {PAGES_URL} ({PAGES_BRANCH} {commit[:7]}).")
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    repo = os.path.dirname(os.path.abspath(__file__))
    state_dir = None
    log_path = os.path.join(repo, "automation.log")
    positional = []
    do_publish = force = False
    i = 0
    while i < len(argv):
        if argv[i] in ("--state-dir", "--log"):
            if i + 1 >= len(argv):
                print(f"Error: {argv[i]} needs a path.")
                return 2
            if argv[i] == "--state-dir":
                state_dir = argv[i + 1]
            else:
                log_path = argv[i + 1]
            i += 2
            continue
        if argv[i] == "--publish":
            do_publish = True
        elif argv[i] == "--force":
            force = True
        else:
            positional.append(argv[i])
        i += 1
    records = load_transactions(state_dir)
    runs = load_runs(log_path)
    print(render_text(records, runs))
    rc = 0
    if positional:
        with open(positional[0], "w") as f:
            f.write(render_html(records, state_mod.now_iso(), runs))
        print(f"\nDashboard written to {positional[0]}")
    if do_publish:
        # The passphrase may also be TMO_DASHBOARD_PASSPHRASE in .env.
        from dotenv import load_dotenv

        load_dotenv(os.path.join(repo, ".env"))
        rc = publish(records, runs, repo, force=force)
    return rc


_CSS = """
:root {
  color-scheme: light;
  --page: #f9f9f9; --surface: #ffffff; --ink: #191919; --ink-2: #666666;
  --grid: #e7e7e7; --axis: #c2c2c2; --ring: rgba(11,11,11,0.10);
  --s1: #257de0; --s2: #f47230; --idle: #a3a3a3;
  --good: #0aac23; --warning: #fbb315; --critical: #dc3c3d;
  --warn-wash: #fff7e6;
}
@media (prefers-color-scheme: dark) {
  :root {
    color-scheme: dark;
    --page: #0b0b0b; --surface: #191919; --ink: #efefef; --ink-2: #9c9c9c;
    --grid: #303030; --axis: #474747; --ring: rgba(255,255,255,0.10);
    --s1: #338ced; --s2: #e76624; --idle: #5c5c5c;
    --warn-wash: #2a2210;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--page); color: var(--ink);
  font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 1080px; margin: 0 auto; padding: 32px 24px 64px; }
h1 { font-size: 22px; font-weight: 600; margin: 0 0 4px; }
h2 { font-size: 16px; font-weight: 600; margin: 36px 0 12px; }
.sub { color: var(--ink-2); font-size: 13px; }
.empty { color: var(--ink-2); text-align: center; padding: 24px; }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 12px; margin-top: 20px; }
.tile, .panel, .month, .scroll { background: var(--surface); border-radius: 12px;
  box-shadow: 0 0 0 1px var(--ring); }
.tile { padding: 14px 16px; }
.tile .k { color: var(--ink-2); font-size: 12px; }
.tile .v { font-size: 26px; font-weight: 600; margin-top: 2px; }
.tile .d { color: var(--ink-2); font-size: 12px; }
.tile.warn { background: var(--warn-wash); }
.charts { display: grid; grid-template-columns: repeat(auto-fit, minmax(400px, 1fr));
  gap: 12px; margin-top: 12px; }
.panel { padding: 16px; }
.panel h3 { font-size: 14px; font-weight: 600; margin: 0; }
.panel .sub { margin: 2px 0 10px; font-size: 12px; }
.legend { display: flex; flex-wrap: wrap; gap: 6px 14px; font-size: 12px;
  color: var(--ink-2); margin-bottom: 4px; }
.legend i { display: inline-block; width: 10px; height: 10px; border-radius: 3px;
  margin-right: 6px; vertical-align: -1px; }
svg { width: 100%; height: auto; display: block; overflow: visible; }
svg text { fill: var(--ink-2); font-size: 11px; font-variant-numeric: tabular-nums; }
.grid line { stroke: var(--grid); stroke-width: 1; }
.grid line.axis { stroke: var(--axis); }
.s1 { fill: var(--s1); background: var(--s1); }
.s2 { fill: var(--s2); background: var(--s2); }
.k-work { fill: var(--good); background: var(--good); }
.k-idle { fill: var(--idle); background: var(--idle); }
.k-warn { fill: var(--warning); background: var(--warning); }
.k-fail { fill: var(--critical); background: var(--critical); }
.hit { fill: transparent; cursor: default; }
.hit:hover, .hit:focus { fill: var(--ink); fill-opacity: 0.05; outline: none; }
#tip { position: fixed; pointer-events: none; z-index: 10; background: var(--surface);
  color: var(--ink); border-radius: 8px; padding: 8px 10px; font-size: 12px;
  white-space: pre-line; font-variant-numeric: tabular-nums;
  box-shadow: 0 0 0 1px var(--ring), 0 6px 16px rgba(0,0,0,0.14); }
.month { padding: 16px 18px; margin-bottom: 12px; }
.month header { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 16px; }
.month h3 { font-size: 16px; font-weight: 600; margin: 0 4px 0 0; }
.amt { color: var(--ink-2); font-size: 13px; }
.amt b { color: var(--ink); font-weight: 600; font-variant-numeric: tabular-nums; }
.chip { display: inline-flex; align-items: center; gap: 6px; font-size: 12px;
  padding: 2px 9px 2px 7px; border-radius: 999px; white-space: nowrap;
  box-shadow: 0 0 0 1px var(--ring); }
.chip i { font-style: normal; font-weight: 700; width: 12px; text-align: center; }
.chip.good i { color: var(--good); }
.chip.neutral i { color: var(--ink-2); }
.chip.warning i { color: #b97f00; }
.chip.critical i { color: var(--critical); }
.steps { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px;
  list-style: none; padding: 0; margin: 14px 0 0; }
.steps li { border-top: 3px solid var(--grid); padding-top: 6px; }
.steps li.done { border-top-color: var(--good); }
.steps .k { display: block; font-size: 12px; color: var(--ink-2); }
.steps .t { font-variant-numeric: tabular-nums; }
.facts { color: var(--ink-2); font-size: 13px; margin: 12px 0 0; }
details { margin-top: 8px; }
summary { cursor: pointer; color: var(--ink-2); font-size: 13px; }
table { width: 100%; border-collapse: collapse; }
th, td { text-align: left; padding: 7px 10px; border-bottom: 1px solid var(--grid);
  font-size: 13px; vertical-align: top; }
th { color: var(--ink-2); font-weight: 500; font-size: 12px; }
.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
.mono { font-variant-numeric: tabular-nums; white-space: nowrap; color: var(--ink-2); }
.runs { margin-top: 10px; }
.runs td:first-child { width: 110px; }
.runs td:nth-child(2) { width: 220px; }
.note { color: var(--ink-2); }
.scroll { overflow-x: auto; padding: 4px 8px; }
.pub { color: var(--ink-2); font-size: 12px; margin-top: 32px; }
.pub a { color: inherit; }
@media (max-width: 640px) {
  main { padding: 20px 12px 48px; }
  .tiles { grid-template-columns: repeat(2, 1fr); gap: 8px; }
  .tile .v { font-size: 22px; }
  .steps { grid-template-columns: repeat(2, 1fr); }
  .charts { grid-template-columns: 1fr; }
  .month { padding: 14px 12px; }
  .runs, .runs tbody, .runs tr, .runs td { display: block; width: auto !important; }
  .runs thead { display: none; }
  .runs tr { padding: 8px 0; border-bottom: 1px solid var(--grid); }
  .runs td { border: 0; padding: 2px 0; }
}
"""

_PUBLISHED_FOOTER = (
    '<footer class="pub">Encrypted on the Mac mini and decrypted in this browser. '
    '<a href="#" id="forget">Forget the passphrase on this device</a></footer>'
)

# Runs only in the published page. The unlock page (site/index.html) stores
# the key under tmo-dashboard-key and the start of the ciphertext it showed
# under tmo-dashboard-ct; a different ciphertext means new data.
_PUBLISHED_JS = """
(function () {
  var KEY = 'tmo-dashboard-key';
  var forget = document.getElementById('forget');
  forget.addEventListener('click', function (e) {
    e.preventDefault();
    try { localStorage.removeItem(KEY); sessionStorage.removeItem(KEY); } catch (_) {}
    location.reload();
  });
  setInterval(function () {
    fetch('data.json?t=' + Date.now(), { cache: 'no-store' })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        var seen = sessionStorage.getItem('tmo-dashboard-ct');
        if (seen && d.ct.slice(0, 64) !== seen) location.reload();
      })
      .catch(function () {});
  }, 300000);
})();
"""

_JS = """
(function () {
  var tip = document.getElementById('tip');
  function show(el, x, y) {
    tip.textContent = el.getAttribute('data-tip');
    tip.hidden = false;
    var w = tip.offsetWidth, h = tip.offsetHeight;
    tip.style.left = Math.min(x + 14, window.innerWidth - w - 8) + 'px';
    tip.style.top = Math.min(y + 14, window.innerHeight - h - 8) + 'px';
  }
  document.querySelectorAll('[data-tip]').forEach(function (el) {
    el.addEventListener('mousemove', function (e) { show(el, e.clientX, e.clientY); });
    el.addEventListener('mouseleave', function () { tip.hidden = true; });
    el.addEventListener('focus', function () {
      var r = el.getBoundingClientRect();
      show(el, r.left + r.width / 2, r.top + 8);
    });
    el.addEventListener('blur', function () { tip.hidden = true; });
  });
})();
"""


if __name__ == "__main__":
    sys.exit(main())
