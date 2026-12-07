"""T-Mobile portal automation: detect new bill, download PDF.

Returns a structured result so the orchestrator can drive idempotency:
- posted_date: ISO date string parsed from "Bill posted MM/DD/YYYY"
- pdf_path: absolute path to the saved PDF
- pdf_sha256: content hash for fingerprint comparison

If the portal's bill posted date matches the date in state, the function
exits early with status="not_new" and the orchestrator skips downstream stages.
"""
import hashlib
import os
import re
import time
from datetime import datetime
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth

import browser_setup
from notify import send_2fa_alert
from security_utils import get_keychain_password

load_dotenv()


BILL_POSTED_PATTERN = re.compile(
    r"Bill\s+posted\s+(\d{1,2})/(\d{1,2})/(\d{4})", re.IGNORECASE
)
DASHBOARD_URL_PATTERN = re.compile(
    r"/(?:my-account|account-hub|account)/dashboard", re.IGNORECASE
)
BILL_PAGE_PATTERN = re.compile(
    r"/(?:bill/summary|account-hub/bill|bill)", re.IGNORECASE
)
BROWSER_PROFILE_DIR = os.path.expanduser("~/.tmo_browser_profile")
# T-Mobile's page when a phone approval is declined or expires ("Oops - we
# couldn't confirm your identity."). Nothing more will happen on that page.
IDENTITY_FAILED_PATTERN = re.compile(
    r"could(?:n['’]?t| not)\s+confirm\s+your\s+identity", re.IGNORECASE
)
APPROVAL_TIMEOUT_S = 300


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_posted_date(text: str) -> str | None:
    """Find 'Bill posted MM/DD/YYYY' in page text; return ISO date or None."""
    match = BILL_POSTED_PATTERN.search(text)
    if not match:
        return None
    month, day, year = match.groups()
    try:
        return datetime(int(year), int(month), int(day)).date().isoformat()
    except ValueError:
        return None


def _login(page, t_user: str, t_pass: str | None = None) -> None:
    """Phase 1: go to dashboard; if persistent session is active, skip login.

    With the persistent browser profile, T-Mobile remembers the session and
    redirects /signin straight to the dashboard. Detecting the username
    field is the reliable way to know whether we still need to authenticate.
    """
    print("Phase 1: Starting Login...")
    page.goto(
        "https://www.t-mobile.com/my-account/dashboard",
        timeout=90000,
        wait_until="domcontentloaded",
    )
    time.sleep(3)
    _dismiss_cookie_banner(page)

    # Differentiate sign-in screen vs dashboard by URL (definitive, from the
    # run log): a valid session stays on /my-account/dashboard; an expired one
    # redirects to account.t-mobile.com/signin. The previous check ("is
    # input[name=username] absent?") is unreliable because the current sign-in
    # field is NOT named "username", so it found 0 fields and wrongly reported
    # "already logged in" even on the sign-in screen.
    try:
        page.wait_for_load_state("domcontentloaded", timeout=20000)
    except Exception:
        pass
    time.sleep(3)
    url_l = page.url.lower()
    on_signin = (
        "signin" in url_l or "/login" in url_l or "account.t-mobile.com" in url_l
    )
    if not on_signin and (
        "/my-account/dashboard" in url_l
        or "/account-hub/dashboard" in url_l
        or "dashboard" in url_l
    ):
        print(
            "Already logged in via persistent profile. Skipping login flow.",
            flush=True,
        )
        return

    print(f"Sign-in screen detected (url={page.url}); logging in...")

    # Diagnostic: log every <input> across all frames so the REAL sign-in
    # field's attributes appear in automation.log (no guessing about its name).
    for fr in page.frames:
        try:
            fields = fr.eval_on_selector_all(
                "input",
                "els => els.map(e => ({type:e.type,name:e.name,id:e.id,"
                "ph:e.placeholder,aria:e.getAttribute('aria-label'),"
                "ac:e.autocomplete,vis:!!e.offsetParent}))",
            )
            visible = [f for f in fields if f.get("vis")]
            if visible:
                print(f"INPUTS @ {fr.url[:60]}: {visible}")
        except Exception as exc:
            print(f"input-dump error: {exc}")

    # Find the sign-in field across frames (its name is not "username"); the
    # first visible text/email/tel input is the email/phone field.
    u_field = None
    for fr in page.frames:
        for sel in (
            'input[type="email"]:visible', 'input[type="tel"]:visible',
            'input[autocomplete="username"]:visible',
            'input[name="username"]:visible', '#username:visible',
            'input[type="text"]:visible',
        ):
            try:
                loc = fr.locator(sel).first
                if loc.count() > 0:
                    loc.wait_for(state="visible", timeout=4000)
                    u_field = loc
                    break
            except Exception:
                continue
        if u_field is not None:
            break
    if u_field is None:
        try:
            page.screenshot(path="login_error.png")
        except Exception:
            pass
        raise RuntimeError(f"Sign-in field not found on {page.url}")
    u_field.fill(t_user)
    print(f"Entered T-Mobile username (len={len(t_user)}).")

    print("Clicking Next...")
    try:
        page.get_by_role(
            "button", name=re.compile(r"next|log\s*in|continue|sign\s*in", re.I)
        ).first.click(timeout=10000)
    except Exception:
        page.locator(
            'button:has-text("Next"), button[type="submit"]'
        ).first.click()

    print("Checking for Phone verification / Face ID option...")
    btn = page.locator(
        'button:has-text("Continue with Face ID/Fingerprint"), '
        'button:has-text("Continue")'
    ).filter(visible=True).first
    try:
        btn.wait_for(state="visible", timeout=15000)
        btn.click()
        print("Clicked Continue / Phone verification button.")
    except Exception as e:
        print(f"Continue button not found: {e}")

    time.sleep(3)
    # If 'Log in with password' is present and password field is visible/needed
    pass_link = page.get_by_role("button", name=re.compile("Log in with password", re.I))
    if pass_link.count() == 0:
        pass_link = page.get_by_role("link", name=re.compile("Log in with password", re.I))
    pass_field = page.locator('input[type="password"]:visible').first
    if not pass_field.is_visible(timeout=1000) and pass_link.count() > 0 and not page.locator("text=Check the notification").is_visible(timeout=1000):
        try:
            print("Clicking 'Log in with password'...")
            pass_link.first.click()
            time.sleep(2)
        except Exception:
            pass

    if pass_field.is_visible(timeout=2000) and t_pass:
        print("Entering T-Mobile password...")
        pass_field.fill(t_pass)
        try:
            page.locator('button:has-text("Log in"), button[type="submit"]').first.click()
        except Exception:
            pass

    _wait_for_approval(page)
    # Same as the old wait_for_url(..., wait_until="load"): let the dashboard
    # finish loading before the next step clicks anything.
    try:
        page.wait_for_load_state("load", timeout=30000)
    except Exception as e:
        print(f"Dashboard still loading after 30s, continuing: {e}")
    print("Successfully reached the dashboard!", flush=True)
    _dismiss_cookie_banner(page)


def _page_text(page) -> str:
    try:
        return page.locator("body").inner_text(timeout=2000)
    except Exception:
        return ""


def _wait_for_approval(
    page,
    timeout_s: int = APPROVAL_TIMEOUT_S,
    poll_s: float = 2.0,
    grace_s: float = 6.0,
    alert=send_2fa_alert,
    sleep=time.sleep,
    now=time.monotonic,
) -> None:
    """Wait for the sign-in to reach the dashboard, failing fast.

    If the dashboard has not loaded after a short grace period, T-Mobile is
    waiting for an approval on the phone: email the 2FA alert once so a
    person knows to approve it (the old on-page text check never matched
    T-Mobile's current page, so the alert was never sent). Stop as soon as
    T-Mobile shows its "couldn't confirm your identity" page instead of
    waiting out the full timeout.
    """
    minutes = max(1, round(timeout_s / 60))
    start = now()
    alerted = False
    while True:
        if DASHBOARD_URL_PATTERN.search(page.url):
            return
        if IDENTITY_FAILED_PATTERN.search(_page_text(page)):
            raise RuntimeError(
                "T-Mobile could not confirm your identity: the sign-in "
                "approval on your phone was declined or not completed in "
                "time. Start the run again and approve the T-Mobile prompt "
                f"within {minutes} minutes."
            )
        elapsed = now() - start
        if not alerted and elapsed >= grace_s:
            alerted = True
            print(
                "Waiting for the T-Mobile sign-in to be approved on the "
                f"phone (up to {minutes} minutes). Sending 2FA alert email...",
                flush=True,
            )
            try:
                alert()
            except Exception as e:
                print(f"Could not send the 2FA alert email: {e}")
        if elapsed >= timeout_s:
            raise RuntimeError(
                f"T-Mobile sign-in was not approved within {minutes} minutes "
                f"(still on {page.url[:80]}). Start the run again and approve "
                "the T-Mobile prompt on your phone."
            )
        sleep(poll_s)


def _navigate_to_bill_page(page) -> None:
    """Click 'View bill' from the dashboard and wait for /bill/summary.

    The OneTrust 'T-Mobile Notice' consent pop-up renders a few seconds AFTER
    the dashboard loads, so dismissing overlays once immediately is too early -
    its dark filter (.onetrust-pc-dark-filter) then intercepts the 'View bill'
    click. We wait for the pop-up, Reject it, wait for the backdrop to clear,
    then click (with retries + a direct-navigation fallback).
    """
    print("Navigating to bill page...", flush=True)
    # Wait for the consent pop-up to actually render, then Reject it.
    try:
        page.wait_for_selector(
            "#onetrust-consent-sdk button, #onetrust-reject-all-handler, "
            ".onetrust-pc-dark-filter",
            timeout=12000,
        )
    except Exception:
        pass
    _dismiss_overlays(page)
    # Ensure the OneTrust dark backdrop is gone before we click underneath it.
    try:
        page.wait_for_selector(
            ".onetrust-pc-dark-filter", state="hidden", timeout=8000
        )
    except Exception:
        pass

    print(f"Looking for 'View bill' button (current URL: {page.url})...", flush=True)
    v_link = page.locator(
        'a:has-text("View bill"), button:has-text("View bill")'
    ).first
    v_link.wait_for(state="visible", timeout=30000)

    # Click with retries: if an overlay re-intercepts, Reject it again and retry.
    clicked = False
    for attempt in range(6):
        try:
            print(f"Clicking 'View bill' (attempt {attempt + 1})...", flush=True)
            v_link.click(timeout=8000)
            clicked = True
            break
        except Exception:
            print(
                f"'View bill' click intercepted (attempt {attempt + 1}); "
                "re-dismissing the consent pop-up...",
                flush=True,
            )
            _dismiss_overlays(page)
            try:
                page.wait_for_selector(
                    ".onetrust-pc-dark-filter", state="hidden", timeout=5000
                )
            except Exception:
                pass
    if not clicked:
        # Fallback: the link's href is /bill/summary - navigate there directly,
        # which sidesteps any lingering overlay intercept.
        print("Falling back to direct navigation to /bill/summary.", flush=True)
        page.goto(
            "https://www.t-mobile.com/bill/summary",
            wait_until="domcontentloaded",
            timeout=60000,
        )

    print("Waiting for bill summary URL...", flush=True)
    page.wait_for_url(BILL_PAGE_PATTERN, timeout=60000)
    time.sleep(5)
    # Dismiss any overlays that appear on the bill summary page (MoEngage etc.)
    _dismiss_overlays(page)
    print("Reached bill summary page!", flush=True)


REJECT_BUTTON_PATTERN = re.compile(r"^(Reject|Decline|Reject All)$", re.IGNORECASE)
ACCEPT_BUTTON_PATTERN = re.compile(r"^(Accept|Accept All)$", re.IGNORECASE)
DECLINE_NOTIFY_PATTERN = re.compile(
    r"^(Don.{0,2} allow|No thanks|Not now|Maybe later|Dismiss)$",
    re.IGNORECASE,
)


def _dismiss_overlays(page) -> None:
    """Dismiss cookie banners, notification opt-in modals, and similar overlays.

    T-Mobile shows multiple stacked overlays on every fresh navigation:
    - OneTrust / 'T-Mobile Notice' cookie banner
    - MoEngage 'stay up to date with notifications' modal (id="moengage-optin-id")
    Each one's dark overlay intercepts pointer events on everything beneath.
    Run this before every click that might be intercepted; it's a no-op when
    no overlay is visible.
    """
    # 1. OneTrust cookie banner
    cookie_selectors = [
        "#onetrust-reject-all-handler",
        "#onetrust-accept-btn-handler",
        ".ot-pc-refuse-all-handler",
        'button:has-text("Reject all")',
        'button:has-text("Reject All")',
        'button:has-text("Accept all")',
        'button:has-text("Accept All")',
        'button[aria-label*="reject" i]',
    ]
    for sel in cookie_selectors:
        try:
            btn = page.locator(sel).filter(visible=True).first
            if btn.is_visible(timeout=1500):
                btn.click(timeout=3000)
                print(f"Dismissed cookie banner via {sel}")
                time.sleep(1)
                break
        except Exception:
            continue

    # 2. T-Mobile uses 'Reject' / 'Accept' (without 'All') in some banners.
    for pattern, label in (
        (REJECT_BUTTON_PATTERN, "Reject"),
        (ACCEPT_BUTTON_PATTERN, "Accept"),
    ):
        try:
            btn = (
                page.get_by_role("button", name=pattern)
                .filter(visible=True)
                .first
            )
            if btn.is_visible(timeout=1500):
                btn.click(timeout=3000)
                print(f"Dismissed cookie banner via exact '{label}' button.")
                time.sleep(1)
                break
        except Exception:
            continue

    # 3. MoEngage / generic notification opt-in modal - click 'Don't allow'
    try:
        btn = (
            page.get_by_role("button", name=DECLINE_NOTIFY_PATTERN)
            .filter(visible=True)
            .first
        )
        if btn.is_visible(timeout=1500):
            btn.click(timeout=3000)
            print("Dismissed notification opt-in modal.")
            time.sleep(1)
    except Exception:
        pass

    # 4. Last resort: scoped click on MoEngage modal explicitly by ID
    try:
        moengage_btn = (
            page.locator('#moengage-optin-id button')
            .filter(visible=True)
            .last  # 'Don't allow' is typically the second/last button
        )
        if moengage_btn.is_visible(timeout=800):
            moengage_btn.click(timeout=3000)
            print("Dismissed MoEngage modal via #moengage-optin-id selector.")
            time.sleep(1)
    except Exception:
        pass


# Backwards-compatible alias - keep until we sweep all callers
_dismiss_cookie_banner = _dismiss_overlays


def _read_posted_date(page) -> str | None:
    """Extract 'Bill posted MM/DD/YYYY' from the bill summary page."""
    print("Reading bill posted date...", flush=True)
    try:
        body_text = page.locator("body").inner_text(timeout=10000)
    except Exception as e:
        print(f"Could not read bill page text: {e}", flush=True)
        return None
    posted = _parse_posted_date(body_text)
    if posted:
        print(f"Bill posted date detected: {posted}", flush=True)
    else:
        print("Could not detect 'Bill posted MM/DD/YYYY' on the page.", flush=True)
    return posted


def _download_pdf(page) -> str:
    """Click the download button, save PDF to ~/Downloads, return path."""
    print("Starting PDF download flow...", flush=True)
    # Defensive: re-dismiss any overlay that crept in since the page loaded.
    _dismiss_overlays(page)

    # The 'Download my bill (PDF)' label sometimes resolves to a non-clickable
    # inner div (aria-hidden=true). Click the enclosing clickable row instead.
    print("Looking for 'Download my bill (PDF)' button...", flush=True)
    d_btn = (
        page.locator(
            'a:has-text("Download my bill (PDF)"), '
            'button:has-text("Download my bill (PDF)"), '
            '[role="button"]:has-text("Download my bill (PDF)")'
        )
        .filter(visible=True)
        .first
    )
    try:
        d_btn.wait_for(state="visible", timeout=15000)
    except Exception:
        # Fallback to the bare text locator
        d_btn = page.locator('text="Download my bill (PDF)"').first
        d_btn.wait_for(state="visible", timeout=15000)
    print("Clicking 'Download my bill (PDF)'...", flush=True)
    d_btn.click()

    print("Waiting for 'Download summary bill' option...", flush=True)
    s_btn = (
        page.locator(
            'button:has-text("Bill summary PDF"), '
            'button:has-text("Download summary bill"), '
            'a:has-text("Bill summary PDF"), '
            'a:has-text("Download summary bill"), '
            '[role="button"]:has-text("Bill summary PDF"), '
            '[role="button"]:has-text("Download summary bill")'
        )
        .filter(visible=True)
        .first
    )
    try:
        s_btn.wait_for(state="visible", timeout=30000)
    except Exception:
        s_btn = page.locator('text="Bill summary PDF", text="Download summary bill"').first
        s_btn.wait_for(state="visible", timeout=15000)
    time.sleep(5)

    print("Clicking 'Download summary bill'...", flush=True)
    try:
        with page.expect_download(timeout=120000) as d_info:
            s_btn.focus()
            s_btn.dispatch_event("mousedown")
            time.sleep(0.1)
            s_btn.dispatch_event("mouseup")
            s_btn.click(delay=100, force=True)
        download = d_info.value
    except Exception:
        print("Trying fallback evaluate...")
        with page.expect_download(timeout=60000) as d_fallback:
            s_btn.evaluate(
                "el => el.dispatchEvent(new MouseEvent('click', "
                "{bubbles: true, cancelable: true, view: window}))"
            )
        download = d_fallback.value

    d_folder = os.path.expanduser("~/Downloads")
    fname = f"SummaryBill_{time.strftime('%Y%m%d')}.pdf"
    dest = os.path.join(d_folder, fname)
    download.save_as(dest)
    print(f"Success! Bill saved to: {dest}")
    return dest


def download_tmobile_bill(known_posted_date: str | None = None) -> dict:
    """Drive the full download flow.

    If known_posted_date is provided and matches what the portal shows, return
    early with status="not_new" so the caller skips downstream processing.

    Returns one of:
      {"status": "not_new", "posted_date": "..."}
      {"status": "ok", "posted_date": "...", "pdf_path": "...", "pdf_sha256": "..."}
      {"status": "error", "error": "...", "screenshot": "..."}
    """
    t_user = os.getenv("TMOBILE_USER") or get_keychain_password("TMobile_User")
    t_pass = os.getenv("TMOBILE_PASS") or get_keychain_password("TMobile_Pass")

    if not t_user:
        return {"status": "error", "error": "TMOBILE_USER not in env or Keychain"}
    if not t_pass:
        print(
            "Warning: TMOBILE_PASS not found. Biometric login fallback may fail."
        )

    os.makedirs(BROWSER_PROFILE_DIR, exist_ok=True)
    browser_setup.configure_browsers_path()
    with sync_playwright() as p:
        u_agent = (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
        # Persistent context: cookies survive across runs so T-Mobile's
        # "remember device" can skip 2FA after the first successful login.
        context = browser_setup.launch_persistent_context(
            p,
            user_data_dir=BROWSER_PROFILE_DIR,
            headless=False,
            slow_mo=500,
            viewport={"width": 1280, "height": 800},
            user_agent=u_agent,
            accept_downloads=True,
        )
        page = context.pages[0] if context.pages else context.new_page()
        Stealth().apply_stealth_sync(page)

        try:
            _login(page, t_user, t_pass)
        except Exception as e:
            print(f"Error during Phase 1 Login: {e}")
            screenshot = "login_error.png"
            try:
                page.screenshot(path=screenshot)
            except Exception:
                screenshot = None
            context.close()
            return {
                "status": "error",
                "error": f"Login failed: {e}",
                "screenshot": screenshot,
            }

        try:
            _navigate_to_bill_page(page)
        except Exception as e:
            print(f"Error navigating to bill page: {e}")
            screenshot = "nav_error.png"
            try:
                page.screenshot(path=screenshot)
            except Exception:
                screenshot = None
            context.close()
            return {
                "status": "error",
                "error": f"Bill page nav failed: {e}",
                "screenshot": screenshot,
            }

        posted_date = _read_posted_date(page)

        if (
            posted_date
            and known_posted_date
            and posted_date == known_posted_date
        ):
            print(
                f"Bill posted date {posted_date} matches state. No new bill."
            )
            context.close()
            return {"status": "not_new", "posted_date": posted_date}

        try:
            pdf_path = _download_pdf(page)
        except Exception as e:
            print(f"Error during download: {e}")
            screenshot = "download_error.png"
            try:
                page.screenshot(path=screenshot)
            except Exception:
                screenshot = None
            context.close()
            return {
                "status": "error",
                "error": f"Download failed: {e}",
                "screenshot": screenshot,
            }

        context.close()

    return {
        "status": "ok",
        "posted_date": posted_date,
        "pdf_path": pdf_path,
        "pdf_sha256": _sha256(pdf_path),
    }


if __name__ == "__main__":
    result = download_tmobile_bill()
    print(f"Result: {result}")
