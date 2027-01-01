import io
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.request
import webbrowser
from datetime import datetime
from tkinter import messagebox, scrolledtext, ttk
from playwright.sync_api import sync_playwright

try:
    import winsound
except ImportError:
    winsound = None

try:
    import requests
except ImportError:
    requests = None

try:
    from PIL import Image, ImageTk, ImageSequence
except ImportError:
    Image = None
    ImageTk = None

# ============================================================
# VERSION, PATHS, CENTRAL API & EXE SUPPORT
# ============================================================
APP_VERSION = "2.3"

if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(sys.executable)
    local_browsers = os.path.join(APP_DIR, "browsers")
    if os.path.isdir(local_browsers):
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = local_browsers
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))

TEMPLATES_FILE = os.path.join(APP_DIR, "templates.json")
PROFILE_DIR = os.path.join(APP_DIR, "hajj_browser_profile")
TICKETS_URL = "https://hajj.mora.gov.pk/admin/queries/tickets"

CENTRAL_API_URL = "https://script.google.com/macros/s/AKfycbzDLQTzoN5Mb_fik7lkOQzHF0pDfE3Q2p5qBbmPu4G53YSNlKZf5AvyaeJhqimy9XNT/exec"
GITHUB_VERSION_URL = "https://raw.githubusercontent.com/imtiazkhandco/hajj-auto-responder-config/main/version.json"
GITHUB_SCRIPT_URL = "https://raw.githubusercontent.com/imtiazkhandco/hajj-auto-responder-config/main/auto_reply.py"
CURRENT_USER = os.environ.get("USERNAME", "Operator")

TICKET_CATEGORIES = [
    "All Categories",
    "Pre-Registration",
    "Mobile App",
    "General Inquiry",
    "Payment Inquiry",
    "Package Change",
    "Room Category",
    "Flight Schedule",
]

DEFAULT_DATA = {
    "active_template": "Quota Completed Notice",
    "templates": {
        "Quota Completed Notice": (
            "Keywords: quota, quta, seat, seats, balloting, ballot, new application, short package, long package\n"
            "Dear Applicant,\n\n"
            "Govt Hajj quota for both long and short package has been completed, "
            "plz keep on checking hajj app and hajj portal for further updates and announcement."
        ),
        "Flight Schedule": (
            "Keywords: flight, schedule, fly, airline, departure, ticket, plane, airport, pia, saudia, parwaz, jahaz\n"
            "Dear Applicant,\n\n"
            "The Flight Schedule module is expected to launch shortly. "
            "Once live, you will be able to select your preferred flight dates on a first-come, first-served basis through the Pak Hajj portal/app."
        ),
        "Payment Window Reopening": (
            "Keywords: payment, pay, psid, challan, fee, installment, bank, deposit, paid, receipt, voucher, dues, reopen\n"
            "Dear Applicant,\n\n"
            "Important Update: Hajj Payment Window Reopening\n\n"
            "The payment window reopens on Monday, December 21, 2026, at 10:00 AM, on a first-come, first-served basis, subject to seat availability. "
            "Pay strictly via PSID, with each group member paying individually under their own PSID."
        ),
    },
}

# ============================================================
# STRICT DYNAMIC KEYWORD MATCHING (ENGLISH + ROMAN URDU)
# ============================================================
SMART_MATCH_RULES = {
    "quota": [
        "quota", "quta", "seat", "seats", "balloting", "ballot", "apply",
        "application", "new application", "register", "registration",
        "remaining", "short package", "long package", "available",
        "vacancy", "slot", "slots",
    ],
    "flight": [
        "flight", "schedule", "fly", "airline", "departure", "ticket",
        "plane", "airport", "pia", "saudia", "boarding", "parwaz", "jahaz",
    ],
    "payment": [
        "payment", "pay", "psid", "challan", "fee", "installment", "bank",
        "deposit", "paid", "receipt", "voucher", "paisa", "amount", "cost",
        "refund", "reopen", "window", "dues",
    ],
}

COMMON_SKIP_WORDS = {
    "notice", "reply", "update", "template", "dear", "applicant",
    "info", "general", "hajj", "pak", "govt", "portal", "app",
}


def extract_custom_keywords(tpl_body: str) -> list[str]:
    m = re.search(r"^\s*keywords?\s*:\s*(.+)$", tpl_body or "", re.I | re.M)
    if not m:
        return []
    return [kw.strip().lower() for kw in m.group(1).split(",") if kw.strip()]


def strip_keywords_line(tpl_body: str) -> str:
    cleaned = re.sub(r"^\s*keywords?\s*:\s*.+\n?", "", tpl_body or "", flags=re.I | re.M)
    return cleaned.strip()


def split_keywords_and_body(tpl_body: str) -> tuple[str, str]:
    kws = extract_custom_keywords(tpl_body)
    return ", ".join(kws), strip_keywords_line(tpl_body)


def combine_keywords_and_body(keywords_csv: str, body: str) -> str:
    clean_body = strip_keywords_line(body)
    kws = [k.strip() for k in (keywords_csv or "").split(",") if k.strip()]
    if kws:
        return f"Keywords: {', '.join(kws)}\n{clean_body}"
    return clean_body


def _keyword_in_query(kw: str, query_lower: str) -> bool:
    return bool(re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", query_lower))


def pick_best_template(
    query_text: str, templates_dict: dict, fallback_name: str
) -> tuple[str, str]:
    q = (query_text or "").lower()
    if not q or q == "(query text not found)":
        return fallback_name, "no query text found -> used fallback"

    best_name = None
    best_score = 0
    best_hits = []

    for tpl_name, tpl_body in templates_dict.items():
        name_l = tpl_name.lower()
        score = 0
        hits = []

        for kw in extract_custom_keywords(tpl_body):
            if _keyword_in_query(kw, q):
                score += 5 if " " in kw else 4
                hits.append(kw)

        for group_key, keywords in SMART_MATCH_RULES.items():
            if group_key in name_l:
                for kw in keywords:
                    if kw not in hits and _keyword_in_query(kw, q):
                        score += 3
                        hits.append(kw)

        title_words = [
            w for w in re.findall(r"[a-z]{4,}", name_l)
            if w not in COMMON_SKIP_WORDS
        ]
        for w in title_words:
            if w not in hits and _keyword_in_query(w, q):
                score += 2
                hits.append(w)

        if score > best_score:
            best_score = score
            best_name = tpl_name
            best_hits = hits

    if best_name and best_score >= 2:
        matched_str = ", ".join(best_hits[:4])
        return best_name, f"matched [{matched_str}]"

    return fallback_name, "no keyword match -> used fallback"


# ============================================================
# TEMPLATE STORAGE, CENTRAL SYNC & IN-PLACE SCRIPT UPDATER
# ============================================================
def load_template_store() -> dict:
    if os.path.exists(TEMPLATES_FILE):
        try:
            with open(TEMPLATES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get("templates"):
                if data.get("active_template") not in data["templates"]:
                    data["active_template"] = next(iter(data["templates"]))
                return data
        except Exception:
            pass
    save_template_store(DEFAULT_DATA)
    return json.loads(json.dumps(DEFAULT_DATA))


def save_template_store(data: dict):
    try:
        with open(TEMPLATES_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def fetch_central_templates(timeout: int = 12) -> tuple[bool, str, dict | None]:
    try:
        url = f"{CENTRAL_API_URL}?t={int(time.time())}"
        if requests is not None:
            resp = requests.get(
                url,
                headers={"Cache-Control": "no-cache", "User-Agent": "HajjAutoResponder"},
                timeout=timeout,
                allow_redirects=True,
            )
            resp.raise_for_status()
            data = resp.json()
        else:
            req = urllib.request.Request(
                url,
                headers={"Cache-Control": "no-cache", "User-Agent": "HajjAutoResponder"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))

        if not isinstance(data, dict) or not data.get("templates"):
            return False, "No templates found on central server.", None
        if data.get("active_template") not in data["templates"]:
            data["active_template"] = next(iter(data["templates"]))
        save_template_store(data)
        return True, f"Synced {len(data['templates'])} templates from central server.", data
    except Exception as e:
        return False, f"Central sync failed: {e}", None


def push_central_action(payload: dict, timeout: int = 15) -> tuple[bool, str, dict | None]:
    try:
        payload["user"] = CURRENT_USER
        if requests is not None:
            resp = requests.post(
                CENTRAL_API_URL,
                json=payload,
                headers={"User-Agent": "HajjAutoResponder"},
                timeout=timeout,
                allow_redirects=True,
            )
            resp.raise_for_status()
            data = resp.json()
        else:
            body = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                CENTRAL_API_URL,
                data=body,
                headers={"Content-Type": "application/json", "User-Agent": "HajjAutoResponder"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))

        if isinstance(data, dict) and data.get("templates"):
            save_template_store(data)
            return True, "Central templates updated for all users.", data
        return False, "Unexpected response from central server.", None
    except Exception as e:
        return False, f"Central update failed: {e}", None


def _parse_version(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", str(v)))


def check_for_app_update(timeout: int = 8) -> tuple[bool, str, str, str]:
    try:
        cache_bust = f"{GITHUB_VERSION_URL}?t={int(time.time())}"
        if requests is not None:
            resp = requests.get(
                cache_bust,
                headers={"Cache-Control": "no-cache", "User-Agent": "HajjAutoResponder"},
                timeout=timeout,
            )
            resp.raise_for_status()
            info = resp.json()
        else:
            req = urllib.request.Request(
                cache_bust,
                headers={"Cache-Control": "no-cache", "User-Agent": "HajjAutoResponder"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                info = json.loads(resp.read().decode("utf-8"))

        latest = str(info.get("version", "")).strip()
        url = str(info.get("download_url", "")).strip()
        notes = str(info.get("notes", "")).strip()
        if latest and _parse_version(latest) > _parse_version(APP_VERSION):
            return True, latest, url, notes
    except Exception:
        pass
    return False, APP_VERSION, "", ""


def download_and_install_update(_download_url: str, log_fn, on_done_callback):
    def _worker():
        try:
            url = f"{GITHUB_SCRIPT_URL}?t={int(time.time())}"
            log_fn("[Update] Downloading latest auto_reply.py from GitHub...")
            if requests is not None:
                resp = requests.get(
                    url,
                    headers={"Cache-Control": "no-cache", "User-Agent": "HajjAutoResponder"},
                    timeout=30,
                )
                resp.raise_for_status()
                code = resp.text
            else:
                req = urllib.request.Request(
                    url,
                    headers={"Cache-Control": "no-cache", "User-Agent": "HajjAutoResponder"},
                )
                with urllib.request.urlopen(req, timeout=30) as r:
                    code = r.read().decode("utf-8")

            if not code or "class App" not in code:
                raise RuntimeError("Downloaded script appears invalid.")

            cache_file = os.path.join(APP_DIR, "auto_reply_cached.py")
            with open(cache_file, "w", encoding="utf-8") as f:
                f.write(code)

            log_fn("[Update] Script updated! Restarting the app now...")
            if getattr(sys, "frozen", False):
                subprocess.Popen([sys.executable])
            else:
                subprocess.Popen([sys.executable, os.path.abspath(__file__)])
            on_done_callback(True, "restarting")
        except Exception as e:
            log_fn(f"[Update] In-place update failed: {e}")
            on_done_callback(False, str(e))

    threading.Thread(target=_worker, daemon=True).start()


def launch_browser_context(playwright, log_fn):
    attempts = [
        ("Playwright Chromium", {}),
        ("Google Chrome", {"channel": "chrome"}),
        ("Microsoft Edge", {"channel": "msedge"}),
    ]
    last_err = None
    for label, kwargs in attempts:
        try:
            log_fn(f"Opening browser ({label})...")
            return playwright.chromium.launch_persistent_context(
                user_data_dir=PROFILE_DIR,
                headless=False,
                **kwargs,
            )
        except Exception as err:
            last_err = err
            log_fn(f"Could not launch {label}: {err}")
    raise RuntimeError(f"No usable browser found. Last error: {last_err}")


# ============================================================
# PLAYWRIGHT HELPERS: STRICT PENDING, CATEGORY, DETAILS, GROUP, PREV & ATTACHMENT
# ============================================================
def extract_total_pending(page, fallback: int) -> int:
    try:
        text = page.locator("body").inner_text()
        m = re.search(r"Showing\s+\d+\s+to\s+\d+\s+of\s+([\d,]+)\s+entries", text, re.I)
        if m:
            return int(m.group(1).replace(",", ""))
    except Exception:
        pass
    return fallback


def apply_pending_status_filter(page, log_fn) -> bool:
    """Forces the Status dropdown to Pending only."""
    try:
        applied = page.evaluate(
            """() => {
                const selects = Array.from(document.querySelectorAll('select'));
                for (const sel of selects) {
                    const opts = Array.from(sel.options || []);
                    const isStatus = /status/i.test(sel.name || '') || /status/i.test(sel.id || '');
                    const hasPending = opts.some(o => /^pending$/i.test(o.text.trim()));
                    if (!isStatus && !hasPending) continue;

                    const match = opts.find(o => /^pending$/i.test(o.text.trim()))
                        || opts.find(o => /pending/i.test(o.text.trim()));
                    if (match) {
                        sel.value = match.value;
                        sel.dispatchEvent(new Event('change', { bubbles: true }));
                        sel.dispatchEvent(new Event('input', { bubbles: true }));
                        return true;
                    }
                }
                return false;
            }"""
        )
        if not applied:
            page.locator('select[name="status_id"]').select_option(label="Pending")
        return True
    except Exception as e:
        log_fn(f"Status filter warning: could not force Pending ({e})")
        return False


def apply_category_filter(page, category_label: str, log_fn) -> bool:
    """
    Selects the chosen Category in the portal's filter bar by matching option text
    (case-insensitive, trimmed) and dispatching change/input events.
    """
    try:
        applied = page.evaluate(
            """(targetLabel) => {
                const want = (targetLabel || '').trim().toLowerCase();
                const selects = Array.from(document.querySelectorAll('select'));
                for (const sel of selects) {
                    const opts = Array.from(sel.options || []);
                    const hasAll = opts.some(o => o.text.trim().toLowerCase() === 'all categories');
                    const isCatName = /cat/i.test(sel.name || '') || /cat/i.test(sel.id || '');
                    if (!hasAll && !isCatName) continue;

                    const match = opts.find(o => o.text.trim().toLowerCase() === want);
                    if (match) {
                        sel.value = match.value;
                        sel.dispatchEvent(new Event('change', { bubbles: true }));
                        sel.dispatchEvent(new Event('input', { bubbles: true }));
                        return true;
                    }
                }
                return false;
            }""",
            category_label,
        )
        if applied:
            log_fn(f"Category filter set to: {category_label}")
        else:
            log_fn(f"Warning: Category dropdown option '{category_label}' not found.")
        return bool(applied)
    except Exception as e:
        log_fn(f"Category filter error: {e}")
        return False


def get_matching_category_links(page, target_category: str) -> list[tuple[object, str]]:
    """
    Returns list of (Process_link_locator, ticket_no) strictly for rows that:
      1) Have status PENDING (ignores Resolved/Closed rows)
      2) Match target_category (unless 'All Categories')
    """
    want = (target_category or "All Categories").strip().lower()
    rows = page.locator('xpath=//tbody[contains(@class,"divide-y")]//tr').all()
    matched = []
    for row in rows:
        try:
            link = row.locator('xpath=.//a[normalize-space(.)="Process"]')
            if link.count() == 0:
                continue
            row_text = re.sub(r"\s+", " ", (row.inner_text() or "")).strip()
            row_l = row_text.lower()

            if "pending" not in row_l or "resolved" in row_l:
                continue

            if want != "all categories" and want not in row_l:
                continue

            m_tkt = re.search(r"\b(TKT-\d{4}-\d+)\b", row_text, re.I)
            tkt_no = m_tkt.group(1) if m_tkt else ""
            matched.append((link.first, tkt_no))
        except Exception:
            continue
    return matched


def extract_ticket_details(page) -> dict:
    """
    Extracts Ticket #, Category, Date Submitted, Name, Email, Mobile Number,
    and Linked Group ID/URL using DOM traversal + flexible regex fallbacks.
    """
    details = {
        "ticket_no": "",
        "category": "",
        "date_submitted": "",
        "name": "",
        "email": "",
        "phone": "",
        "group_id": "",
        "group_url": "",
        "group_size": "",
        "group_members": "",
        "payment_orders": "",
        "previous_tickets": "",
    }
    try:
        raw = page.evaluate(
            """() => {
                const text = (document.body.innerText || '').replace(/\\r/g, '');
                const out = {
                    ticket_no: '',
                    category: '',
                    date_submitted: '',
                    name: '',
                    email: '',
                    phone: '',
                    group_id: '',
                    group_url: ''
                };

                const findByLabel = (labelRegex) => {
                    const els = Array.from(document.querySelectorAll('div, span, p, th, td, label, dt, h3, h4, h5, h6'));
                    for (const el of els) {
                        if (el.children.length > 0) continue;
                        const t = (el.innerText || '').trim();
                        if (!labelRegex.test(t)) continue;
                        if (el.nextElementSibling) {
                            const nxt = (el.nextElementSibling.innerText || '').trim();
                            if (nxt) return nxt;
                        }
                        const p = el.parentElement;
                        if (p && p.children.length >= 2) {
                            const idx = Array.from(p.children).indexOf(el);
                            if (idx >= 0 && idx + 1 < p.children.length) {
                                const nxt = (p.children[idx + 1].innerText || '').trim();
                                if (nxt) return nxt;
                            }
                        }
                    }
                    return '';
                };

                const tkt = text.match(/\\b(TKT-\\d{4}-\\d+)\\b/i);
                if (tkt) out.ticket_no = tkt[1];

                out.category = findByLabel(/^category\\s*:?$/i);
                out.date_submitted = findByLabel(/^date\\s*submitted\\s*:?$/i);

                const nameEmail = findByLabel(/^name\\s*&\\s*email\\s*:?$/i);
                if (nameEmail) {
                    const m = nameEmail.match(/^([^(]+?)\\s*\\(\\s*([^\\s)]+@[^\\s)]+)\\s*\\)/);
                    if (m) {
                        out.name = m[1].trim();
                        out.email = m[2].trim();
                    } else {
                        out.name = nameEmail.split('\\n')[0].trim();
                    }
                }

                if (!out.email) {
                    const em = text.match(/\\b([A-Z0-9._%+-]+@[A-Z0-9.-]+\\.[A-Z]{2,})\\b/i);
                    if (em) out.email = em[1];
                }
                if (!out.name) {
                    const nm = findByLabel(/^name\\s*:?$/i);
                    if (nm) out.name = nm;
                }

                out.phone = findByLabel(/^(mobile\\s*number|mobile|phone\\s*number|phone)\\s*:?$/i);
                if (!out.phone) {
                    const ph = text.match(/(\\+?92[\\s\\-]?3\\d{2}[\\s\\-]?\\d{7}|03\\d{2}[\\s\\-]?\\d{7})/);
                    if (ph) out.phone = ph[1].trim();
                }

                const grpLink = document.querySelector('a[href*="/banks/applications/"]');
                if (grpLink) {
                    out.group_id = (grpLink.innerText || '').replace(/\\s+/g, ' ').trim();
                    out.group_url = grpLink.href || grpLink.getAttribute('href') || '';
                } else {
                    const gm = text.match(/\\b(HAJJ-\\d{4}-\\d+(?:\\s*\\([^)]+\\))?)\\b/i);
                    if (gm) out.group_id = gm[1].trim();
                }

                return out;
            }"""
        )
        for k in ("ticket_no", "category", "date_submitted", "name", "email", "phone", "group_id", "group_url"):
            details[k] = (raw.get(k) or "").strip()
    except Exception:
        pass
    return details


def fetch_group_details_in_background(context, group_url: str, log_fn) -> tuple[str, str, str]:
    """
    Opens the Linked Group URL in a background tab, extracts:
      1) Group Size
      2) Applicant Names, Roles & CNICs (ignoring Nominee CNICs)
      3) Payment Orders & Challans table rows
    then closes the background tab.
    """
    if not group_url:
        return "N/A", "No linked group URL found on this ticket.", "No payment data."

    bg_page = None
    try:
        bg_page = context.new_page()
        bg_page.goto(group_url, wait_until="domcontentloaded", timeout=30000)
        bg_page.wait_for_timeout(1500)

        data = bg_page.evaluate(
            """() => {
                const bodyText = (document.body.innerText || '').replace(/\\r/g, '');
                const lines = bodyText.split('\\n').map(l => l.trim()).filter(Boolean);
                const members = [];
                const seenCnic = new Set();

                // ---- 1) SCRAPE PAYMENT ORDERS & CHALLANS TABLE ----
                const payments = [];
                const tables = Array.from(document.querySelectorAll('table'));
                for (const tbl of tables) {
                    const headerText = (tbl.querySelector('thead')?.innerText || tbl.rows[0]?.innerText || '').toLowerCase();
                    if (!headerText.includes('challan id') || !headerText.includes('status')) continue;

                    const rows = Array.from(tbl.querySelectorAll('tbody tr'));
                    for (const tr of rows) {
                        const cells = Array.from(tr.querySelectorAll('td')).map(td => (td.innerText || '').replace(/\\s+/g, ' ').trim());
                        if (cells.length >= 8) {
                            payments.push({
                                challan_id: cells[0],
                                installment: cells[1],
                                ptype: cells[2],
                                method: cells[3],
                                amount: cells[4],
                                apps: cells[5],
                                status: cells[6],
                                date: cells[7],
                            });
                        }
                    }
                    if (payments.length > 0) break;
                }

                // ---- 2) SCRAPE MEMBER INFORMATION CARDS ----
                let inMembers = false;
                for (let i = 0; i < lines.length; i++) {
                    const l = lines[i];

                    if (/^member\\s+information$/i.test(l)) {
                        inMembers = true;
                        continue;
                    }
                    if (!inMembers) continue;

                    const cnicMatch = l.match(/^CNIC\\s*:\\s*(\\d{5}-\\d{7}-\\d)$/i);
                    if (cnicMatch) {
                        const cnic = cnicMatch[1];
                        if (seenCnic.has(cnic)) continue;
                        seenCnic.add(cnic);

                        let name = '';
                        let role = '';
                        for (let j = i - 1; j >= Math.max(0, i - 3); j--) {
                            const prev = lines[j];
                            if (/^(gender|male|female|id\\s*:)/i.test(prev)) continue;
                            if (/^(leader|group leader|member|active)$/i.test(prev)) {
                                if (/leader/i.test(prev)) role = 'LEADER';
                                continue;
                            }
                            if (/leader/i.test(prev)) role = 'LEADER';
                            const cleaned = prev
                                .replace(/\\b(LEADER|GROUP LEADER|MEMBER|ACTIVE|INACTIVE)\\b/gi, '')
                                .replace(/ID\\s*:\\s*\\d+/gi, '')
                                .replace(/\\s+/g, ' ')
                                .trim();
                            if (cleaned.length >= 3 && !/\\d{5}-\\d{7}-\\d/.test(cleaned)) {
                                name = cleaned;
                                break;
                            }
                        }

                        members.push({
                            name: name || 'Applicant',
                            role: role,
                            cnic: cnic
                        });
                    }
                }

                if (members.length === 0) {
                    const fallbackBlocks = bodyText.split(/APPLICANT\\s+INFORMATION/i).slice(1);
                    for (const block of fallbackBlocks) {
                        const cm = block.match(/CNIC\\s*NUMBER\\s*\\n\\s*(\\d{5}-\\d{7}-\\d)/i);
                        if (!cm || seenCnic.has(cm[1])) continue;
                        seenCnic.add(cm[1]);
                        const gm = block.match(/GIVEN\\s*NAME\\s*\\n\\s*([^\\n]+)/i);
                        const sm = block.match(/SURNAME\\s*\\n\\s*([^\\n]+)/i);
                        const fullName = [gm ? gm[1].trim() : '', sm ? sm[1].trim() : ''].filter(Boolean).join(' ');
                        members.push({
                            name: fullName || 'Applicant',
                            role: '',
                            cnic: cm[1]
                        });
                    }
                }

                return {
                    groupSize: members.length,
                    members: members,
                    payments: payments
                };
            }"""
        )

        size = int(data.get("groupSize", 0))
        members = data.get("members", [])
        payments = data.get("payments", [])

        if not members:
            size_str = "Unknown"
            members_str = "Group page loaded, but member names and CNICs could not be parsed."
        else:
            size_str = f"{size} Member{'s' if size != 1 else ''}"
            lines_out = []
            for idx, m in enumerate(members, start=1):
                role_tag = f" ({m['role']})" if m.get("role") else ""
                lines_out.append(f"{idx}. {m['name']}{role_tag} | CNIC: {m['cnic']}")
            members_str = "\n".join(lines_out)

        if not payments:
            payments_str = "No payment orders / challans found."
        else:
            p_lines = []
            for idx, p in enumerate(payments, start=1):
                p_lines.append(
                    f"{idx}. {p['challan_id']} | {p['installment']} | {p['ptype']} | "
                    f"Method: {p['method']} | {p['amount']} | Apps: {p['apps']} | "
                    f"Status: {p['status']} | {p['date']}"
                )
            payments_str = "\n".join(p_lines)

        return size_str, members_str, payments_str
    except Exception as e:
        log_fn(f"Group info fetch error: {e}")
        return "Error", f"Could not load group page: {e}", "Could not load payments."
    finally:
        if bg_page is not None:
            try:
                bg_page.close()
            except Exception:
                pass


def extract_ticket_query(page) -> str:
    """
    Strictly extracts ONLY the current ticket's message inside the
    'Pilgrim Query Message' card, ignoring 'Previous Queries' history below.
    """
    try:
        query_text = page.evaluate(
            """() => {
                const headings = Array.from(document.querySelectorAll('h1, h2, h3, h4, h5, div, span, p'));
                const targetHeading = headings.find(el =>
                    el.children.length <= 2 &&
                    /^pilgrim\\s+query\\s+message/i.test((el.innerText || '').trim())
                );

                if (targetHeading) {
                    let card = targetHeading.parentElement;
                    for (let i = 0; i < 4 && card; i++) {
                        const text = (card.innerText || '').trim();
                        if (/previous\\s+queries/i.test(text)) break;
                        const body = card.querySelector('.whitespace-pre-wrap, p.text-slate-800, div.text-slate-800');
                        if (body) {
                            const msg = (body.innerText || '').replace(/\\s+/g, ' ').trim();
                            if (msg && msg.length > 1) return msg;
                        }
                        card = card.parentElement;
                    }
                }

                const blocks = Array.from(document.querySelectorAll('.whitespace-pre-wrap, p.text-slate-800, div.text-slate-800'));
                for (const b of blocks) {
                    let parent = b.parentElement;
                    let inPrevious = false;
                    for (let i = 0; i < 6 && parent; i++) {
                        if (/previous\\s+queries/i.test(parent.innerText || '')) {
                            inPrevious = true;
                            break;
                        }
                        parent = parent.parentElement;
                    }
                    if (inPrevious) continue;
                    const msg = (b.innerText || '').replace(/\\s+/g, ' ').trim();
                    if (msg && msg.length > 5 && !/^(ticket created|query)$/i.test(msg)) {
                        return msg;
                    }
                }
                return '';
            }"""
        )
        if query_text:
            return query_text.strip()
    except Exception:
        pass
    return "(Query text not found)"


def extract_previous_tickets_with_replies(context, page, log_fn, max_tickets: int = 3) -> str:
    """
    Finds the 'Previous Queries' section on the current ticket page,
    grabs up to `max_tickets` previous ticket cards (Ticket #, Date, Category,
    Status, Question, and Open Ticket link), then opens each link in a background
    tab to scrape the admin's previous reply.
    """
    try:
        items = page.evaluate(
            """(limit) => {
                const results = [];
                const bodyText = document.body.innerText || '';
                if (!/previous\\s+queries/i.test(bodyText)) return results;

                const links = Array.from(document.querySelectorAll('a[href]')).filter(a =>
                    /open\\s+ticket/i.test((a.innerText || '').trim())
                );

                for (const a of links) {
                    if (results.length >= limit) break;
                    let card = a.parentElement;
                    for (let i = 0; i < 6 && card; i++) {
                        const txt = (card.innerText || '').trim();
                        if (/\\bTKT-\\d{4}-\\d+\\b/i.test(txt) && txt.length > 20) {
                            const tktMatch = txt.match(/\\b(TKT-\\d{4}-\\d+)\\b/i);
                            const statusMatch = txt.match(/Status\\s*:\\s*([^\\n|]+)/i);
                            const lines = txt.split('\\n').map(l => l.trim()).filter(Boolean);
                            const qLines = lines.filter(l =>
                                !/^TKT-\\d{4}-\\d+$/i.test(l) &&
                                !/^status\\s*:/i.test(l) &&
                                !/^open\\s+ticket$/i.test(l) &&
                                !/^\\d{1,2}\\s+[A-Za-z]{3}\\s+\\d{4}/i.test(l)
                            );
                            results.push({
                                ticket_no: tktMatch ? tktMatch[1] : 'Previous Ticket',
                                status: statusMatch ? statusMatch[1].trim() : '',
                                question: qLines.join(' ').slice(0, 350),
                                url: a.href || ''
                            });
                            break;
                        }
                        card = card.parentElement;
                    }
                }
                return results;
            }""",
            max_tickets,
        )
    except Exception as e:
        log_fn(f"Previous tickets scan error: {e}")
        return "Could not read previous tickets."

    if not items:
        return "No previous tickets found."

    formatted = []
    for idx, item in enumerate(items, start=1):
        reply_text = "(No reply found)"
        url = item.get("url", "")
        if url:
            bg_page = None
            try:
                bg_page = context.new_page()
                bg_page.goto(url, wait_until="domcontentloaded", timeout=25000)
                bg_page.wait_for_timeout(1200)
                reply_text = bg_page.evaluate(
                    """() => {
                        const ta = document.getElementById('admin_remarks') || document.querySelector('textarea[name="admin_remarks"]');
                        if (ta && (ta.value || '').trim()) {
                            return ta.value.trim();
                        }
                        const text = (document.body.innerText || '').replace(/\\r/g, '');
                        const m = text.match(/(?:Official\\s+Response|Admin\\s+Remarks?|Response\\s+Sent|Reply\\s+Sent)\\s*:?\\s*\\n+([\\s\\S]{5,800}?)(?:\\n+(?:Timeline\\s+Log|Processing\\s+Info|Process\\s+&\\s+Respond|Back\\s+to\\s+Query)|$)/i);
                        if (m) return m[1].replace(/\\s+/g, ' ').trim();
                        return '';
                    }"""
                ) or "(No reply recorded)"
            except Exception:
                reply_text = "(Could not load reply)"
            finally:
                if bg_page is not None:
                    try:
                        bg_page.close()
                    except Exception:
                        pass

        status_str = f" [{item['status']}]" if item.get("status") else ""
        formatted.append(
            f"--- #{idx}: {item['ticket_no']}{status_str} ---\n"
            f"Asked: {item.get('question', '')}\n"
            f"Reply: {reply_text.strip()[:450]}\n"
        )

    return "\n".join(formatted).strip()


def extract_ticket_attachment(page) -> str:
    """
    Finds the 'View / Download Attachment' URL strictly inside the current
    'Pilgrim Query Message' card (ignoring Previous Queries).
    """
    try:
        url = page.evaluate(
            """() => {
                const headings = Array.from(document.querySelectorAll('h1, h2, h3, h4, h5, div, span, p'));
                const targetHeading = headings.find(el =>
                    el.children.length <= 2 &&
                    /^pilgrim\\s+query\\s+message/i.test((el.innerText || '').trim())
                );
                if (targetHeading) {
                    let card = targetHeading.parentElement;
                    for (let i = 0; i < 4 && card; i++) {
                        if (/previous\\s+queries/i.test(card.innerText || '')) break;
                        const links = Array.from(card.querySelectorAll('a[href]'));
                        const match = links.find(l =>
                            /view\\s*\\/\\s*download|attachment/i.test(l.innerText || '') ||
                            /attachment|download|storage/i.test(l.href || '')
                        );
                        if (match && match.href) return match.href;
                        card = card.parentElement;
                    }
                }
                const allLinks = Array.from(document.querySelectorAll('a[href]'));
                for (const l of allLinks) {
                    if (/view\\s*\\/\\s*download\\s*attachment/i.test(l.innerText || '')) {
                        return l.href;
                    }
                }
                return '';
            }"""
        )
        return (url or "").strip()
    except Exception:
        return ""


def download_attachment_bytes(context, url: str) -> tuple[bytes | None, str]:
    """Downloads attachment using the logged-in Playwright session cookies."""
    if not url:
        return None, ""
    try:
        resp = context.request.get(url, timeout=20000)
        if resp.ok:
            ctype = (resp.headers.get("content-type") or "").lower()
            return resp.body(), ctype
    except Exception:
        pass
    return None, ""


def personalize(text: str, name: str) -> str:
    body = strip_keywords_line(text)
    return body.replace("Dear Applicant", f"Dear {name}" if name else "Dear Applicant")


def set_remarks(page, text: str):
    try:
        page.locator("#admin_remarks").fill(text)
    except Exception:
        pass

    page.evaluate(
        """(rawText) => {
            const html = rawText.replace(/\\n/g, '<br>');
            if (window.jQuery && window.jQuery('#admin_remarks').data('summernote')) {
                window.jQuery('#admin_remarks').summernote('code', html);
            }
            if (window.CKEDITOR && window.CKEDITOR.instances) {
                for (const k in window.CKEDITOR.instances) {
                    window.CKEDITOR.instances[k].setData(html);
                }
            }
            if (window.tinymce && window.tinymce.activeEditor) {
                window.tinymce.activeEditor.setContent(html);
            }
            document.querySelectorAll('.note-editable, [contenteditable="true"], .ck-editor__editable').forEach(ed => {
                ed.innerHTML = html;
                ed.dispatchEvent(new Event('input', { bubbles: true }));
                ed.dispatchEvent(new Event('change', { bubbles: true }));
            });
            const el = document.getElementById('admin_remarks') || document.querySelector('textarea[name="admin_remarks"]');
            if (el) {
                el.value = rawText;
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
            }
        }""",
        text,
    )


# ============================================================
# MAIN GUI APPLICATION
# ============================================================
class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(
            f"Hajj Auto-Responder v{APP_VERSION} — Developed By Imtiaz Khan IT Cell"
        )
        self.root.geometry("1120x880")
        self.root.minsize(880, 680)

        self.store = load_template_store()
        self.stop_event = threading.Event()
        self.login_event = threading.Event()
        self.pause_event = threading.Event()
        self.worker = None

        self._live_wait_s = 15
        self._live_reply_delay_s = 1.0
        self._live_date = ""
        self._live_category = "All Categories"

        self.pending = 0
        self.done = 0
        self.skipped = 0
        self.errors = 0

        self._build_header()

        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill="both", expand=True, padx=10, pady=(4, 10))

        self.tab_dash = ttk.Frame(self.notebook)
        self.tab_tpl = ttk.Frame(self.notebook)
        self.tab_break = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_dash, text="  Dashboard & Live Monitor  ")
        self.notebook.add(self.tab_tpl, text="  Reply Templates (Central)  ")
        self.notebook.add(self.tab_break, text="  Break Zone (Games & Video)  ")

        self._build_dashboard_tab()
        self._build_templates_tab()
        self._build_break_tab()
        self._refresh_template_ui()

        threading.Thread(target=self._startup_sync, daemon=True).start()

        root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _notify_new_ticket(self, ticket_no: str, name: str):
        """Alerts the operator with a beep and taskbar flash when a manual ticket arrives."""
        def _alert():
            try:
                if winsound is not None:
                    winsound.Beep(950, 220)
                    winsound.Beep(1250, 220)
                else:
                    self.root.bell()
            except Exception:
                pass
            try:
                self.root.lift()
                self.root.attributes("-topmost", True)
                self.root.after(400, lambda: self.root.attributes("-topmost", False))
            except Exception:
                pass
            if hasattr(self, "break_status_lbl"):
                self.break_status_lbl.configure(
                    text=f"NEW TICKET: {ticket_no or 'Pending'} — {name or 'Applicant'} (Manual Review Open)",
                    bg="#fef3c7",
                    fg="#b45309",
                )
        self.root.after(0, _alert)

    def _build_break_tab(self):
        self.break_status_lbl = tk.Label(
            self.tab_break,
            text="Queue Idle — Relax! Auto-Reply mode handles tickets silently in the background.",
            font=("Segoe UI", 9, "bold"),
            bg="#e0f2fe",
            fg="#0369a1",
            pady=6,
        )
        self.break_status_lbl.pack(fill="x", padx=10, pady=(8, 4))

        pane = ttk.PanedWindow(self.tab_break, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        # ---- LEFT: Quick Video & Web Launcher ----
        vid_frame = ttk.LabelFrame(pane, text="Watch Videos (Opens in Your Browser)", padding=10)
        pane.add(vid_frame, weight=1)

        tk.Label(vid_frame, text="Paste YouTube / Video URL:", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.video_url_var = tk.StringVar(value="https://www.youtube.com")
        url_row = tk.Frame(vid_frame)
        url_row.pack(fill="x", pady=(4, 10))
        ttk.Entry(url_row, textvariable=self.video_url_var).pack(side="left", fill="x", expand=True, padx=(0, 6))
        tk.Button(
            url_row,
            text="Open",
            command=lambda: webbrowser.open(self.video_url_var.get().strip() or "https://www.youtube.com"),
            bg="#dc2626",
            fg="white",
            font=("Segoe UI", 8, "bold"),
            relief="flat",
            padx=10,
            pady=3,
        ).pack(side="right")

        tk.Label(vid_frame, text="Quick Links:", font=("Segoe UI", 9, "bold")).pack(anchor="w", pady=(6, 4))
        for label, url, color in [
            ("YouTube Home", "https://www.youtube.com", "#dc2626"),
            ("YouTube Trending", "https://www.youtube.com/feed/trending", "#b91c1c"),
            ("Chess Puzzles", "https://www.chess.com/puzzles", "#15803d"),
            ("Google News", "https://news.google.com", "#2563eb"),
        ]:
            tk.Button(
                vid_frame,
                text=label,
                command=lambda u=url: webbrowser.open(u),
                bg=color,
                fg="white",
                font=("Segoe UI", 9, "bold"),
                relief="flat",
                pady=5,
            ).pack(fill="x", pady=3)

        # ---- RIGHT: Built-in Snake Game ----
        game_frame = ttk.LabelFrame(pane, text="Built-in Mini Game: Snake (Use Arrow Keys)", padding=8)
        pane.add(game_frame, weight=2)

        top_g = tk.Frame(game_frame)
        top_g.pack(fill="x", pady=(0, 4))

        self.snake_score_lbl = tk.Label(top_g, text="Score: 0", font=("Segoe UI", 10, "bold"), fg="#0f766e")
        self.snake_score_lbl.pack(side="left")

        cell = 16
        cols, rows = 26, 20
        canvas = tk.Canvas(
            game_frame, width=cols * cell, height=rows * cell, bg="#0f172a", highlightthickness=0
        )
        canvas.pack(pady=4)

        state = {
            "snake": [(10, 10), (9, 10), (8, 10)],
            "dir": (1, 0),
            "next_dir": (1, 0),
            "food": (16, 10),
            "score": 0,
            "running": False,
            "job": None,
        }

        def _spawn_food():
            while True:
                p = (random.randint(0, cols - 1), random.randint(0, rows - 1))
                if p not in state["snake"]:
                    state["food"] = p
                    return

        def _draw():
            canvas.delete("all")
            fx, fy = state["food"]
            canvas.create_oval(
                fx * cell + 2, fy * cell + 2, (fx + 1) * cell - 2, (fy + 1) * cell - 2,
                fill="#ef4444", outline=""
            )
            for idx, (x, y) in enumerate(state["snake"]):
                color = "#22c55e" if idx == 0 else "#4ade80"
                canvas.create_rectangle(
                    x * cell + 1, y * cell + 1, (x + 1) * cell - 1, (y + 1) * cell - 1,
                    fill=color, outline=""
                )

        def _tick():
            if not state["running"]:
                return
            dx, dy = state["next_dir"]
            state["dir"] = (dx, dy)
            hx, hy = state["snake"][0]
            nx, ny = (hx + dx) % cols, (hy + dy) % rows
            if (nx, ny) in state["snake"]:
                state["running"] = False
                canvas.create_text(
                    (cols * cell) // 2, (rows * cell) // 2,
                    text=f"Game Over! Score: {state['score']}\nClick Start to replay",
                    fill="white", font=("Segoe UI", 12, "bold"), justify="center"
                )
                return
            state["snake"].insert(0, (nx, ny))
            if (nx, ny) == state["food"]:
                state["score"] += 10
                self.snake_score_lbl.configure(text=f"Score: {state['score']}")
                _spawn_food()
            else:
                state["snake"].pop()
            _draw()
            state["job"] = self.root.after(110, _tick)

        def _start_game():
            if state["job"]:
                try:
                    self.root.after_cancel(state["job"])
                except Exception:
                    pass
            state["snake"] = [(10, 10), (9, 10), (8, 10)]
            state["dir"] = (1, 0)
            state["next_dir"] = (1, 0)
            state["score"] = 0
            state["running"] = True
            self.snake_score_lbl.configure(text="Score: 0")
            _spawn_food()
            canvas.focus_set()
            _draw()
            _tick()

        def _on_key(e):
            if not state["running"]:
                return
            cur_dx, cur_dy = state["dir"]
            moves = {"Up": (0, -1), "Down": (0, 1), "Left": (-1, 0), "Right": (1, 0)}
            if e.keysym in moves:
                ndx, ndy = moves[e.keysym]
                if (ndx, ndy) != (-cur_dx, -cur_dy):
                    state["next_dir"] = (ndx, ndy)

        canvas.bind("<Key>", _on_key)
        tk.Button(
            top_g, text="Start / Restart Snake", command=_start_game,
            bg="#059669", fg="white", font=("Segoe UI", 8, "bold"), relief="flat", padx=10, pady=3
        ).pack(side="right")
        _draw()

    def _copy_to_clipboard(self, value: str, label: str = ""):
        if not value:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(value)
        if label:
            self.log(f"Copied {label}: {value}")

    def _on_live_timers_change(self, *_args):
        try:
            self._live_wait_s = max(1, int(self.wait_var.get()))
        except Exception:
            pass
        try:
            self._live_reply_delay_s = max(0.0, float(self.reply_delay_var.get()))
        except Exception:
            pass
        self._live_date = self.date_var.get().strip()
        if hasattr(self, "cat_var"):
            self._live_category = self.cat_var.get().strip() or "All Categories"

    def _responsive_sleep(self, get_target_seconds, allow_pause: bool = True) -> bool:
        elapsed = 0.0
        step = 0.2
        while not self.stop_event.is_set():
            if allow_pause and self.pause_event.is_set():
                time.sleep(step)
                continue
            target = max(0.0, float(get_target_seconds()))
            if elapsed >= target:
                return True
            time.sleep(min(step, target - elapsed))
            elapsed += step
        return False

    def _wait_while_paused(self) -> bool:
        while self.pause_event.is_set() and not self.stop_event.is_set():
            time.sleep(0.2)
        return not self.stop_event.is_set()

    def _startup_sync(self):
        ok, msg, data = fetch_central_templates()
        if ok and data:
            self.store = data
            self.editing_old_name = None
            self.root.after(0, self._refresh_template_ui)
            self.log(f"[Startup] {msg}")
        else:
            self.log(f"[Startup] Using local templates ({msg})")

        has_update, latest, url, notes = check_for_app_update()
        if has_update:
            self.log(
                f"[Update] New version v{latest} available (current: v{APP_VERSION})."
            )
            self.root.after(0, lambda: self._show_update_prompt(latest, url, notes))

    def _show_update_prompt(self, latest: str, url: str, notes: str):
        win = tk.Toplevel(self.root)
        win.title("Update Available")
        win.geometry("460x260")
        win.resizable(False, False)
        win.grab_set()

        tk.Label(
            win,
            text=f"New Version Available: v{latest}",
            font=("Segoe UI", 12, "bold"),
            fg="#0f172a",
        ).pack(anchor="w", padx=16, pady=(14, 4))

        tk.Label(
            win,
            text=f"Current Version: v{APP_VERSION}",
            font=("Segoe UI", 9),
            fg="#64748b",
        ).pack(anchor="w", padx=16)

        notes_box = scrolledtext.ScrolledText(
            win, height=5, wrap="word", font=("Segoe UI", 9), bg="#f8fafc"
        )
        notes_box.pack(fill="both", expand=True, padx=16, pady=10)
        notes_box.insert("1.0", notes or "Bug fixes and improvements.")
        notes_box.configure(state="disabled")

        status_lbl = tk.Label(win, text="", font=("Segoe UI", 8, "bold"), fg="#2563eb")
        status_lbl.pack(anchor="w", padx=16, pady=(0, 4))

        btns = tk.Frame(win)
        btns.pack(fill="x", padx=16, pady=(0, 12))

        update_btn = tk.Button(
            btns,
            text="Update & Restart Now",
            bg="#059669",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=14,
            pady=5,
        )
        update_btn.pack(side="left")

        tk.Button(
            btns,
            text="Later",
            command=win.destroy,
            bg="#cbd5e1",
            fg="#0f172a",
            font=("Segoe UI", 9),
            relief="flat",
            padx=12,
            pady=5,
        ).pack(side="right")

        def _on_click_update():
            update_btn.configure(state="disabled", text="Updating...")
            status_lbl.configure(text="Downloading latest script... Please do not close the app.")

            def _done(restarting: bool, info: str):
                def _ui():
                    if restarting:
                        self.stop_event.set()
                        self.login_event.set()
                        self.root.destroy()
                    else:
                        update_btn.configure(state="normal", text="Update & Restart Now")
                        status_lbl.configure(text=f"Failed: {info}", fg="#dc2626")
                self.root.after(0, _ui)

            download_and_install_update(url, self.log, _done)

        update_btn.configure(command=_on_click_update)

    def _build_header(self):
        top = tk.Frame(self.root, bg="#0f172a", padx=14, pady=10)
        top.pack(fill="x")
        tk.Label(
            top,
            text="Hajj Auto-Responder",
            font=("Segoe UI", 13, "bold"),
            fg="white",
            bg="#0f172a",
        ).pack(side="left")
        tk.Label(
            top,
            text=f"  |  v{APP_VERSION}  |  Developed By Imtiaz Khan IT Cell",
            font=("Segoe UI", 10),
            fg="#94a3b8",
            bg="#0f172a",
        ).pack(side="left")
        self.badge = tk.Label(
            top,
            text="IDLE",
            font=("Segoe UI", 9, "bold"),
            bg="#cbd5e1",
            fg="#0f172a",
            padx=10,
            pady=2,
        )
        self.badge.pack(side="right")

    def _make_packed_copyable_field(self, parent, label_text: str, width: int = 12):
        """Compact copyable row designed for resizable PanedWindow columns."""
        f = tk.Frame(parent)
        f.pack(fill="x", pady=1, padx=2)
        tk.Label(
            f, text=label_text, font=("Segoe UI", 8, "bold"), fg="#475569", width=9, anchor="w"
        ).pack(side="left")
        var = tk.StringVar(value="")
        ent = tk.Entry(
            f,
            textvariable=var,
            state="readonly",
            readonlybackground="#f8fafc",
            fg="#0f172a",
            font=("Segoe UI", 8),
            width=width,
        )
        ent.pack(side="left", fill="x", expand=True, padx=(0, 2))
        tk.Button(
            f,
            text="Copy",
            command=lambda v=var, lbl=label_text: self._copy_to_clipboard(v.get(), lbl),
            font=("Segoe UI", 7),
            bg="#e2e8f0",
            fg="#0f172a",
            relief="flat",
            padx=4,
            pady=0,
        ).pack(side="right")
        return var

    def _build_details_paned(self, parent):
        """Creates a horizontally draggable 2-column applicant details panel."""
        det_pane = ttk.PanedWindow(parent, orient="horizontal")
        col_l = tk.Frame(det_pane)
        col_r = tk.Frame(det_pane)
        det_pane.add(col_l, weight=1)
        det_pane.add(col_r, weight=1)

        v_tkt = self._make_packed_copyable_field(col_l, "Ticket #:")
        v_name = self._make_packed_copyable_field(col_l, "Name:")
        v_phone = self._make_packed_copyable_field(col_l, "Phone:")
        v_gsize = self._make_packed_copyable_field(col_l, "Group Size:")

        v_cat = self._make_packed_copyable_field(col_r, "Category:")
        v_email = self._make_packed_copyable_field(col_r, "Email:")
        v_grp = self._make_packed_copyable_field(col_r, "Group ID:")

        return det_pane, {
            "tkt": v_tkt,
            "cat": v_cat,
            "name": v_name,
            "email": v_email,
            "phone": v_phone,
            "group": v_grp,
            "gsize": v_gsize,
        }

    def _load_gif(self, filename):
        try:
            with Image.open(os.path.join(APP_DIR, filename)) as im:
                return [
                    (ImageTk.PhotoImage(f.convert("RGB").resize((320, 200), Image.LANCZOS)),
                     f.info.get("duration", 100))
                    for f in ImageSequence.Iterator(im)
                ]
        except Exception:
            return []

    def _play_gif(self, name, i=0):
        if i == 0 and self._gif_job:
            self.root.after_cancel(self._gif_job)
        frames = self.gifs.get(name)
        if not frames:
            return
        img, ms = frames[i]
        self.gif_label.configure(image=img)
        i += 1
        if i == len(frames):
            name, i = "waiting", 0
            self._gif_job = None
        self._gif_job = self.root.after(ms, self._play_gif, name, i)

    def _build_dashboard_tab(self):
        cfg = ttk.LabelFrame(
            self.tab_dash,
            text="Settings, Category Filter & Live Speed Control (Pending tickets only)",
            padding=8,
        )
        cfg.pack(fill="x", padx=8, pady=(8, 4))

        row1 = tk.Frame(cfg)
        row1.pack(fill="x", pady=(0, 6))

        ttk.Label(row1, text="Category:").pack(side="left", padx=(0, 4))
        self.cat_var = tk.StringVar(value="All Categories")
        self.cat_combo = ttk.Combobox(
            row1, textvariable=self.cat_var, values=TICKET_CATEGORIES, state="readonly", width=17
        )
        self.cat_combo.pack(side="left", padx=(0, 10))
        self.cat_combo.bind("<<ComboboxSelected>>", self._on_live_timers_change)

        ttk.Label(row1, text="Date:").pack(side="left", padx=(0, 4))
        self.date_var = tk.StringVar(value="")
        self.date_var.trace_add("write", self._on_live_timers_change)
        ttk.Entry(row1, textvariable=self.date_var, width=11).pack(side="left", padx=(0, 10))

        ttk.Label(row1, text="Wait (s):").pack(side="left", padx=(0, 4))
        self.wait_var = tk.StringVar(value="15")
        self.wait_var.trace_add("write", self._on_live_timers_change)
        ttk.Spinbox(row1, from_=1, to=300, textvariable=self.wait_var, width=4).pack(
            side="left", padx=(0, 10)
        )

        ttk.Label(row1, text="Delay (s):").pack(side="left", padx=(0, 4))
        self.reply_delay_var = tk.StringVar(value="1.0")
        self.reply_delay_var.trace_add("write", self._on_live_timers_change)
        ttk.Spinbox(
            row1, from_=0, to=120, increment=0.5, textvariable=self.reply_delay_var, width=4
        ).pack(side="left", padx=(0, 10))

        self.auto_reply_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(row1, text="Auto-Reply", variable=self.auto_reply_var).pack(
            side="left", padx=4
        )

        self.smart_match_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(row1, text="Smart-Match", variable=self.smart_match_var).pack(
            side="left", padx=4
        )

        row2 = tk.Frame(cfg)
        row2.pack(fill="x")

        ttk.Label(row2, text="Fallback / Active Template:").pack(side="left", padx=(0, 6))
        self.active_tpl_var = tk.StringVar(value=self.store["active_template"])
        self.active_tpl_combo = ttk.Combobox(
            row2, textvariable=self.active_tpl_var, state="readonly", width=26
        )
        self.active_tpl_combo.pack(side="left", padx=(0, 10))
        self.active_tpl_combo.bind("<<ComboboxSelected>>", self._on_active_combo_change)

        self.fetch_group_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            row2, text="Fetch Group Details", variable=self.fetch_group_var
        ).pack(side="left", padx=(0, 8))

        self.fetch_prev_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            row2, text="Fetch Prev. Replies", variable=self.fetch_prev_var
        ).pack(side="left", padx=(0, 10))

        self.start_btn = tk.Button(
            row2, text="Start", command=self.start, bg="#059669", fg="white", font=("Segoe UI", 9, "bold"), relief="flat", padx=12
        )
        self.start_btn.pack(side="left", padx=3)

        self.begin_btn = tk.Button(
            row2, text="Logged In (Go)", command=self.begin, bg="#2563eb", fg="white", font=("Segoe UI", 9, "bold"), relief="flat", padx=12, state="disabled"
        )
        self.begin_btn.pack(side="left", padx=3)

        self.pause_btn = tk.Button(
            row2, text="Pause", command=self.toggle_pause, bg="#d97706", fg="white", font=("Segoe UI", 9, "bold"), relief="flat", padx=12, state="disabled"
        )
        self.pause_btn.pack(side="left", padx=3)

        self.stop_btn = tk.Button(
            row2, text="Stop", command=self.stop, bg="#dc2626", fg="white", font=("Segoe UI", 9, "bold"), relief="flat", padx=12, state="disabled"
        )
        self.stop_btn.pack(side="left", padx=3)

        stats = tk.Frame(self.tab_dash, padx=8, pady=4)
        stats.pack(fill="x")
        stats.columnconfigure((0, 1, 2, 3), weight=1)
        self.lbl_pending = self._card(stats, 0, "TOTAL PENDING", "0", "#1e293b", "#f1f5f9")
        self.lbl_done = self._card(stats, 1, "DONE (REPLIED)", "0", "#15803d", "#f0fdf4")
        self.lbl_skipped = self._card(stats, 2, "SKIPPED", "0", "#c2410c", "#fff7ed")
        self.lbl_err = self._card(stats, 3, "ERRORS", "0", "#b91c1c", "#fef2f2")

        # ===== OUTER VERTICAL SPLIT: Ticket Workspace <--> Live Log =====
        outer_v = ttk.PanedWindow(self.tab_dash, orient="vertical")
        outer_v.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        qa = ttk.LabelFrame(
            outer_v,
            text="Current / Last Ticket — Drag Any Divider (↔ or ↕) to Squeeze/Expand Columns",
            padding=4,
        )
        outer_v.add(qa, weight=4)

        main_h = ttk.PanedWindow(qa, orient="horizontal")
        main_h.pack(fill="both", expand=True)

        left_v = ttk.PanedWindow(main_h, orient="vertical")
        main_h.add(left_v, weight=3)

        det_pane, dvars = self._build_details_paned(left_v)
        self.d_tkt_var = dvars["tkt"]
        self.d_cat_var = dvars["cat"]
        self.d_name_var = dvars["name"]
        self.d_email_var = dvars["email"]
        self.d_phone_var = dvars["phone"]
        self.d_group_var = dvars["group"]
        self.d_gsize_var = dvars["gsize"]
        left_v.add(det_pane, weight=1)

        gm_wrap = tk.Frame(left_v)
        tk.Label(gm_wrap, text="Group Members (Names & CNICs):", font=("Segoe UI", 8, "bold"), fg="#0f766e").pack(anchor="w")
        self.g_members_box = scrolledtext.ScrolledText(
            gm_wrap, height=2, wrap="word", font=("Segoe UI", 8), bg="#f0fdfa"
        )
        self.g_members_box.pack(fill="both", expand=True)
        self.g_members_box.configure(state="disabled")
        left_v.add(gm_wrap, weight=1)

        pm_wrap = tk.Frame(left_v)
        tk.Label(pm_wrap, text="Payment Orders & Challans:", font=("Segoe UI", 8, "bold"), fg="#b45309").pack(anchor="w")
        self.g_payments_box = scrolledtext.ScrolledText(
            pm_wrap, height=2, wrap="word", font=("Segoe UI", 8), bg="#fffbeb"
        )
        self.g_payments_box.pack(fill="both", expand=True)
        self.g_payments_box.configure(state="disabled")
        left_v.add(pm_wrap, weight=1)

        qa_h = ttk.PanedWindow(left_v, orient="horizontal")
        left_v.add(qa_h, weight=2)

        q_wrap = tk.Frame(qa_h)
        tk.Label(q_wrap, text="Query Received:", font=("Segoe UI", 8, "bold"), fg="#2563eb").pack(anchor="w")
        self.q_box = scrolledtext.ScrolledText(
            q_wrap, height=3, wrap="word", font=("Segoe UI", 8), state="disabled", bg="#f8fafc"
        )
        self.q_box.pack(fill="both", expand=True)
        qa_h.add(q_wrap, weight=1)

        a_wrap = tk.Frame(qa_h)
        tk.Label(a_wrap, text="Answer Sent:", font=("Segoe UI", 8, "bold"), fg="#15803d").pack(anchor="w")
        self.a_box = scrolledtext.ScrolledText(
            a_wrap, height=3, wrap="word", font=("Segoe UI", 8), state="disabled", bg="#f0fdf4"
        )
        self.a_box.pack(fill="both", expand=True)
        qa_h.add(a_wrap, weight=1)

        right_qa = tk.Frame(main_h)
        self.gifs = {n: self._load_gif(f"{n}.gif") for n in ("waiting", "new_ticket")}
        self.gif_label = tk.Label(right_qa)
        self.gif_label.pack()
        self._gif_job = None
        self._play_gif("waiting")
        tk.Label(
            right_qa,
            text="Previous Tickets (Last 3 Asked & Replied):",
            font=("Segoe UI", 8, "bold"),
            fg="#7c3aed",
        ).pack(anchor="w")
        self.prev_tickets_box = scrolledtext.ScrolledText(
            right_qa, height=10, width=32, wrap="word", font=("Segoe UI", 8), bg="#f5f3ff"
        )
        self.prev_tickets_box.pack(fill="both", expand=True, pady=(1, 0))
        self.prev_tickets_box.configure(state="disabled")
        main_h.add(right_qa, weight=2)

        logf = ttk.LabelFrame(outer_v, text="Live Log", padding=4)
        outer_v.add(logf, weight=1)
        self.log_box = scrolledtext.ScrolledText(
            logf,
            height=5,
            wrap="word",
            font=("Consolas", 9),
            state="disabled",
            bg="#0f172a",
            fg="#e2e8f0",
        )
        self.log_box.pack(fill="both", expand=True)

    def _build_templates_tab(self):
        pane = ttk.PanedWindow(self.tab_tpl, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=10, pady=10)

        left = ttk.LabelFrame(pane, text="Central Templates", padding=8)
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        pane.add(left, weight=1)

        self.tpl_listbox = tk.Listbox(left, width=26, font=("Segoe UI", 10), exportselection=False)
        self.tpl_listbox.grid(row=0, column=0, sticky="nsew")
        self.tpl_listbox.bind("<<ListboxSelect>>", self._on_tpl_select)

        lbtns = tk.Frame(left)
        lbtns.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(lbtns, text="+ New", command=self._new_template).pack(side="left", padx=(0, 4))
        ttk.Button(lbtns, text="Delete", command=self._delete_template).pack(side="left", padx=(0, 4))
        ttk.Button(lbtns, text="Set Active Auto-Reply", command=self._set_selected_active).pack(
            side="left"
        )

        right = ttk.LabelFrame(pane, text="Create / Edit Template (Shared with All Users)", padding=10)
        right.columnconfigure(0, weight=1)
        right.rowconfigure(5, weight=1)
        pane.add(right, weight=3)

        ttk.Label(right, text="Template Name:").grid(row=0, column=0, sticky="w")
        self.tpl_name_var = tk.StringVar()
        ttk.Entry(right, textvariable=self.tpl_name_var, font=("Segoe UI", 10)).grid(
            row=1, column=0, sticky="ew", pady=(2, 8)
        )

        ttk.Label(
            right,
            text="Trigger Keywords (comma-separated, e.g. refund, iban, paisa wapis) — pilgrims never see these:",
        ).grid(row=2, column=0, sticky="w")
        self.tpl_keywords_var = tk.StringVar()
        ttk.Entry(right, textvariable=self.tpl_keywords_var, font=("Segoe UI", 10)).grid(
            row=3, column=0, sticky="ew", pady=(2, 8)
        )

        ttk.Label(
            right,
            text='Reply Text (use "Dear Applicant" to auto-insert the pilgrim\'s name):',
        ).grid(row=4, column=0, sticky="w")
        self.tpl_body_box = scrolledtext.ScrolledText(right, wrap="word", font=("Segoe UI", 10))
        self.tpl_body_box.grid(row=5, column=0, sticky="nsew", pady=(2, 8))

        rbtns = tk.Frame(right)
        rbtns.grid(row=6, column=0, sticky="ew")

        tk.Button(
            rbtns, text="Save Template", command=self._save_template, bg="#059669", fg="white", font=("Segoe UI", 9, "bold"), relief="flat", padx=14, pady=5
        ).pack(side="left", padx=(0, 8))

        tk.Button(
            rbtns, text="Save & Set Active", command=self._save_and_activate_template, bg="#2563eb", fg="white", font=("Segoe UI", 9, "bold"), relief="flat", padx=14, pady=5
        ).pack(side="left", padx=(0, 8))

        tk.Button(
            rbtns, text="Sync Central", command=self._sync_central, bg="#475569", fg="white", font=("Segoe UI", 9, "bold"), relief="flat", padx=14, pady=5
        ).pack(side="left", padx=(0, 8))

        tk.Button(
            rbtns, text="Check Update", command=self._manual_check_update, bg="#0f172a", fg="white", font=("Segoe UI", 9, "bold"), relief="flat", padx=14, pady=5
        ).pack(side="left")

        self.editing_old_name = None

    def _card(self, parent, col, title, val, fg, bg):
        f = tk.Frame(parent, bg=bg, bd=1, relief="solid", padx=8, pady=5)
        f.grid(row=0, column=col, sticky="ew", padx=4)
        tk.Label(f, text=title, font=("Segoe UI", 8, "bold"), fg=fg, bg=bg).pack()
        lbl = tk.Label(f, text=val, font=("Segoe UI", 16, "bold"), fg=fg, bg=bg)
        lbl.pack()
        return lbl

    def _load_template_into_editor(self, name: str):
        kws_csv, clean_body = split_keywords_and_body(self.store["templates"][name])
        self.tpl_name_var.set(name)
        self.tpl_keywords_var.set(kws_csv)
        self.tpl_body_box.delete("1.0", "end")
        self.tpl_body_box.insert("1.0", clean_body)
        self.editing_old_name = name

    def _refresh_template_ui(self):
        names = list(self.store["templates"].keys())
        self.active_tpl_combo["values"] = names
        if self.store["active_template"] not in names and names:
            self.store["active_template"] = names[0]
        self.active_tpl_var.set(self.store["active_template"])

        self.tpl_listbox.delete(0, "end")
        for idx, name in enumerate(names):
            marker = " [AUTO]" if name == self.store["active_template"] else ""
            self.tpl_listbox.insert("end", f"{name}{marker}")
            if name == self.editing_old_name or (
                self.editing_old_name is None and name == self.store["active_template"]
            ):
                self.tpl_listbox.selection_clear(0, "end")
                self.tpl_listbox.selection_set(idx)
                self._load_template_into_editor(name)

    def _selected_tpl_name(self):
        sel = self.tpl_listbox.curselection()
        if not sel:
            return None
        return self.tpl_listbox.get(sel[0]).replace(" [AUTO]", "").strip()

    def _on_tpl_select(self, _event=None):
        name = self._selected_tpl_name()
        if not name or name not in self.store["templates"]:
            return
        self._load_template_into_editor(name)

    def _on_active_combo_change(self, _event=None):
        chosen = self.active_tpl_var.get()
        if chosen in self.store["templates"]:
            self.store["active_template"] = chosen
            save_template_store(self.store)
            self._refresh_template_ui()
            ok, msg, data = push_central_action({"action": "set_active", "name": chosen})
            if ok and data:
                self.store = data
                self.root.after(0, self._refresh_template_ui)
            self.log(f"Active auto-reply switched to '{chosen}' ({msg})")

    def _new_template(self):
        self.tpl_listbox.selection_clear(0, "end")
        self.editing_old_name = None
        self.tpl_name_var.set("New Template")
        self.tpl_keywords_var.set("")
        self.tpl_body_box.delete("1.0", "end")
        self.tpl_body_box.insert("1.0", "Dear Applicant,\n\n")

    def _save_template(self, activate=False):
        name = self.tpl_name_var.get().strip()
        kws_csv = self.tpl_keywords_var.get().strip()
        raw_body = self.tpl_body_box.get("1.0", "end").strip()
        if not name:
            messagebox.showwarning("Missing Name", "Please enter a template name.")
            return
        if not raw_body:
            messagebox.showwarning("Empty Reply", "Template text cannot be empty.")
            return

        combined_body = combine_keywords_and_body(kws_csv, raw_body)

        old_name = self.editing_old_name or ""
        ok, msg, data = push_central_action(
            {
                "action": "save",
                "old_name": old_name,
                "name": name,
                "body": combined_body,
                "set_active": activate,
            }
        )
        if ok and data:
            self.store = data
            self.editing_old_name = name
            self._refresh_template_ui()
            self.log(f"Saved '{name}' centrally for all users (keywords: {kws_csv or 'title only'}).")
            messagebox.showinfo("Saved", f"'{name}' has been saved and shared with all users.")
        else:
            if old_name and old_name != name and old_name in self.store["templates"]:
                del self.store["templates"][old_name]
            self.store["templates"][name] = combined_body
            if activate:
                self.store["active_template"] = name
            self.editing_old_name = name
            save_template_store(self.store)
            self._refresh_template_ui()
            self.log(f"Saved locally only ({msg})")
            messagebox.showwarning("Offline Save", f"Saved locally, but central sync failed:\n{msg}")

    def _save_and_activate_template(self):
        self._save_template(activate=True)

    def _delete_template(self):
        name = self._selected_tpl_name()
        if not name:
            return
        if len(self.store["templates"]) <= 1:
            messagebox.showinfo("Cannot Delete", "You must keep at least one template.")
            return
        if not messagebox.askyesno("Delete Template", f"Delete '{name}' for ALL users?"):
            return

        ok, msg, data = push_central_action({"action": "delete", "name": name})
        if ok and data:
            self.store = data
            self.editing_old_name = None
            self._refresh_template_ui()
            self.log(f"Deleted '{name}' from central server.")
        else:
            self.log(msg)
            messagebox.showwarning("Delete Failed", msg)

    def _set_selected_active(self):
        name = self._selected_tpl_name()
        if not name or name not in self.store["templates"]:
            return
        ok, msg, data = push_central_action({"action": "set_active", "name": name})
        if ok and data:
            self.store = data
            self._refresh_template_ui()
            self.log(f"Active auto-reply set to '{name}' for all users.")
        else:
            self.log(msg)
            messagebox.showwarning("Update Failed", msg)

    def _sync_central(self):
        ok, msg, data = fetch_central_templates()
        if ok and data:
            self.store = data
            self.editing_old_name = None
            self._refresh_template_ui()
            self.log(msg)
            messagebox.showinfo("Central Sync", msg)
        else:
            self.log(msg)
            messagebox.showwarning("Central Sync", msg)

    def _manual_check_update(self):
        has_update, latest, url, notes = check_for_app_update()
        if has_update:
            self._show_update_prompt(latest, url, notes)
        else:
            messagebox.showinfo("Up to Date", f"You are running the latest version (v{APP_VERSION}).")

    def prompt_manual_review(
        self,
        details: dict,
        query_text: str,
        attachment_url: str = "",
        attachment_bytes: bytes | None = None,
        attachment_ctype: str = "",
    ):
        result = {"action": "skip", "reply": ""}
        done_evt = threading.Event()
        pilgrim_name = details.get("name", "")

        def _open():
            win = tk.Toplevel(self.root)
            win.title(f"Review Ticket {details.get('ticket_no', '')} — {pilgrim_name or 'Applicant'}")
            win.geometry("1240x820" if attachment_url else "1040x780")
            win.grab_set()

            top_bar = tk.Frame(win, bg="#0f172a", padx=12, pady=8)
            top_bar.pack(fill="x", side="top")

            def _send():
                txt = a_txt.get("1.0", "end").strip()
                if not txt:
                    messagebox.showwarning("Empty Reply", "Reply cannot be empty.", parent=win)
                    return
                result["action"] = "send"
                result["reply"] = txt
                win.destroy()
                done_evt.set()

            def _skip():
                result["action"] = "skip"
                win.destroy()
                done_evt.set()

            def _stop():
                result["action"] = "stop"
                win.destroy()
                done_evt.set()

            tk.Button(
                top_bar, text="Send Reply", command=_send, bg="#059669", fg="white",
                font=("Segoe UI", 9, "bold"), padx=14, pady=5, relief="flat"
            ).pack(side="left", padx=(0, 8))
            tk.Button(
                top_bar, text="Skip Ticket", command=_skip, bg="#f59e0b", fg="#0f172a",
                font=("Segoe UI", 9, "bold"), padx=14, pady=5, relief="flat"
            ).pack(side="left", padx=(0, 8))
            tk.Button(
                top_bar, text="Stop Bot", command=_stop, bg="#dc2626", fg="white",
                font=("Segoe UI", 9, "bold"), padx=14, pady=5, relief="flat"
            ).pack(side="right")

            if attachment_url:
                tk.Button(
                    top_bar, text="Open Attachment", command=lambda: webbrowser.open(attachment_url),
                    bg="#2563eb", fg="white", font=("Segoe UI", 9, "bold"), padx=12, pady=5, relief="flat"
                ).pack(side="right", padx=(0, 8))

            body = ttk.PanedWindow(win, orient="horizontal")
            body.pack(fill="both", expand=True, padx=10, pady=8)

            left_v = ttk.PanedWindow(body, orient="vertical")
            body.add(left_v, weight=3)

            det_pane, dvars = self._build_details_paned(left_v)
            dvars["tkt"].set(details.get("ticket_no", ""))
            dvars["cat"].set(details.get("category", ""))
            dvars["name"].set(details.get("name", ""))
            dvars["email"].set(details.get("email", ""))
            dvars["phone"].set(details.get("phone", ""))
            dvars["group"].set(details.get("group_id", ""))
            dvars["gsize"].set(details.get("group_size", ""))
            left_v.add(det_pane, weight=1)

            gm_wrap = tk.Frame(left_v)
            tk.Label(gm_wrap, text="Group Members (Names & CNICs):", font=("Segoe UI", 8, "bold"), fg="#0f766e").pack(anchor="w")
            gm_txt = scrolledtext.ScrolledText(gm_wrap, height=2, wrap="word", font=("Segoe UI", 8), bg="#f0fdfa")
            gm_txt.pack(fill="both", expand=True)
            gm_txt.insert("1.0", details.get("group_members", "N/A"))
            gm_txt.configure(state="disabled")
            left_v.add(gm_wrap, weight=1)

            pm_wrap = tk.Frame(left_v)
            tk.Label(pm_wrap, text="Payment Orders & Challans:", font=("Segoe UI", 8, "bold"), fg="#b45309").pack(anchor="w")
            pm_txt = scrolledtext.ScrolledText(pm_wrap, height=2, wrap="word", font=("Segoe UI", 8), bg="#fffbeb")
            pm_txt.pack(fill="both", expand=True)
            pm_txt.insert("1.0", details.get("payment_orders", "N/A"))
            pm_txt.configure(state="disabled")
            left_v.add(pm_wrap, weight=1)

            q_wrap = tk.Frame(left_v)
            tk.Label(q_wrap, text="Query Received:", font=("Segoe UI", 8, "bold"), fg="#2563eb").pack(anchor="w")
            q_txt = scrolledtext.ScrolledText(q_wrap, height=4, wrap="word", font=("Segoe UI", 9), bg="#f8fafc")
            q_txt.pack(fill="both", expand=True)
            q_txt.insert("1.0", query_text)
            q_txt.configure(state="disabled")
            left_v.add(q_wrap, weight=2)

            a_wrap = tk.Frame(left_v)
            suggested_name, reason = pick_best_template(
                query_text, self.store["templates"], self.store["active_template"]
            )
            picker = tk.Frame(a_wrap)
            picker.pack(fill="x", pady=(2, 2))
            tk.Label(picker, text="Select Template:", font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 6))
            names = list(self.store["templates"].keys())
            pick_var = tk.StringVar(value=suggested_name)
            combo = ttk.Combobox(picker, textvariable=pick_var, values=names, state="readonly", width=28)
            combo.pack(side="left")
            tk.Label(picker, text=f"  ({reason})", font=("Segoe UI", 8), fg="#475569").pack(side="left")

            tk.Label(a_wrap, text="Reply to Send (editable):", font=("Segoe UI", 8, "bold"), fg="#15803d").pack(anchor="w")
            a_txt = scrolledtext.ScrolledText(a_wrap, height=7, wrap="word", font=("Segoe UI", 10))
            a_txt.pack(fill="both", expand=True)
            left_v.add(a_wrap, weight=3)

            def _load_selected(_e=None):
                tpl = self.store["templates"].get(pick_var.get(), "")
                a_txt.delete("1.0", "end")
                a_txt.insert("1.0", personalize(tpl, pilgrim_name))

            combo.bind("<<ComboboxSelected>>", _load_selected)
            _load_selected()

            right_v = ttk.PanedWindow(body, orient="vertical")
            body.add(right_v, weight=2)

            prev_frame = ttk.LabelFrame(
                right_v, text="Previous Tickets (Last 3 Asked & Replied)", padding=5
            )
            pt_txt = scrolledtext.ScrolledText(
                prev_frame, height=10, wrap="word", font=("Segoe UI", 8), bg="#f5f3ff"
            )
            pt_txt.pack(fill="both", expand=True)
            pt_txt.insert("1.0", details.get("previous_tickets", "No previous tickets."))
            pt_txt.configure(state="disabled")
            right_v.add(prev_frame, weight=1)

            if attachment_url:
                att_frame = ttk.LabelFrame(right_v, text="Attachment Preview (Zoom / Scroll)", padding=6)
                right_v.add(att_frame, weight=1)

                zoom_bar = tk.Frame(att_frame)
                zoom_bar.pack(fill="x", pady=(0, 4))

                zoom_state = {"scale": 1.0, "pil_img": None, "tk_img": None}

                if Image is not None and attachment_bytes and (
                    "image" in attachment_ctype
                    or re.search(r"\.(jpg|jpeg|png|webp|bmp|gif)(\?|$)", attachment_url, re.I)
                ):
                    try:
                        zoom_state["pil_img"] = Image.open(io.BytesIO(attachment_bytes))
                    except Exception:
                        zoom_state["pil_img"] = None

                if zoom_state["pil_img"] is not None:
                    canvas = tk.Canvas(att_frame, bg="#0f172a", highlightthickness=0)
                    v_sb = ttk.Scrollbar(att_frame, orient="vertical", command=canvas.yview)
                    h_sb = ttk.Scrollbar(att_frame, orient="horizontal", command=canvas.xview)
                    canvas.configure(yscrollcommand=v_sb.set, xscrollcommand=h_sb.set)

                    v_sb.pack(side="right", fill="y")
                    h_sb.pack(side="bottom", fill="x")
                    canvas.pack(fill="both", expand=True)

                    def _render_img():
                        img = zoom_state["pil_img"]
                        s = zoom_state["scale"]
                        new_w = max(50, int(img.width * s))
                        new_h = max(50, int(img.height * s))
                        resized = img.resize((new_w, new_h), Image.LANCZOS)
                        zoom_state["tk_img"] = ImageTk.PhotoImage(resized)
                        canvas.delete("all")
                        canvas.create_image(0, 0, anchor="nw", image=zoom_state["tk_img"])
                        canvas.configure(scrollregion=(0, 0, new_w, new_h))

                    def _fit():
                        img = zoom_state["pil_img"]
                        fit_w = max(200, att_frame.winfo_width() - 30) / max(1, img.width)
                        fit_h = max(200, att_frame.winfo_height() - 60) / max(1, img.height)
                        zoom_state["scale"] = min(fit_w, fit_h, 1.0)
                        _render_img()

                    def _zoom(factor: float):
                        zoom_state["scale"] = max(0.2, min(5.0, zoom_state["scale"] * factor))
                        _render_img()

                    def _on_wheel(event):
                        _zoom(1.15 if event.delta > 0 else 0.87)

                    canvas.bind("<MouseWheel>", _on_wheel)

                    tk.Button(zoom_bar, text="Zoom +", command=lambda: _zoom(1.25), bg="#e2e8f0", relief="flat", padx=8).pack(side="left", padx=2)
                    tk.Button(zoom_bar, text="Zoom -", command=lambda: _zoom(0.8), bg="#e2e8f0", relief="flat", padx=8).pack(side="left", padx=2)
                    tk.Button(zoom_bar, text="Fit", command=_fit, bg="#e2e8f0", relief="flat", padx=8).pack(side="left", padx=2)
                    win.after(120, _fit)
                else:
                    msg = (
                        "PDF / non-image attachment detected.\n\nClick 'Open Attachment' above to view it."
                        if "pdf" in attachment_ctype or attachment_url.lower().endswith(".pdf")
                        else "Preview requires Pillow (pip install pillow).\n\nClick 'Open Attachment' above to view it."
                    )
                    tk.Label(att_frame, text=msg, justify="center", wraplength=320, fg="#475569", font=("Segoe UI", 9)).pack(
                        expand=True, pady=24
                    )

            win.protocol("WM_DELETE_WINDOW", _skip)

        self.root.after(0, _open)
        while not done_evt.is_set() and not self.stop_event.is_set():
            time.sleep(0.2)
        if self.stop_event.is_set():
            return "stop", ""
        return result["action"], result["reply"]

    def log(self, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        self.root.after(0, lambda: self._append_log(f"[{ts}] {msg}\n"))

    def _append_log(self, line: str):
        self.log_box.configure(state="normal")
        self.log_box.insert("end", line)
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def update_ui(self):
        self.root.after(
            0,
            lambda: (
                self.lbl_pending.configure(text=str(self.pending)),
                self.lbl_done.configure(text=str(self.done)),
                self.lbl_skipped.configure(text=str(self.skipped)),
                self.lbl_err.configure(text=str(self.errors)),
            ),
        )

    def update_qa(self, details: dict, query: str, answer: str):
        def _do():
            self.d_tkt_var.set(details.get("ticket_no", ""))
            self.d_cat_var.set(details.get("category", ""))
            self.d_name_var.set(details.get("name", ""))
            self.d_email_var.set(details.get("email", ""))
            self.d_phone_var.set(details.get("phone", ""))
            self.d_group_var.set(details.get("group_id", ""))
            self.d_gsize_var.set(details.get("group_size", ""))

            for box, content in (
                (self.g_members_box, details.get("group_members", "")),
                (self.g_payments_box, details.get("payment_orders", "")),
                (self.prev_tickets_box, details.get("previous_tickets", "")),
                (self.q_box, query),
                (self.a_box, answer),
            ):
                box.configure(state="normal")
                box.delete("1.0", "end")
                box.insert("1.0", content)
                box.configure(state="disabled")

        self.root.after(0, _do)

    def start(self):
        self._on_live_timers_change()
        self.stop_event.clear()
        self.login_event.clear()
        self.pause_event.clear()
        self.start_btn.configure(state="disabled")
        self.begin_btn.configure(state="normal")
        self.pause_btn.configure(state="disabled", text="Pause", bg="#d97706")
        self.stop_btn.configure(state="normal")
        self.badge.configure(text="LOGIN", bg="#f59e0b", fg="#0f172a")
        self.worker = threading.Thread(target=self.run_loop, daemon=True)
        self.worker.start()

    def begin(self):
        self.login_event.set()
        self.begin_btn.configure(state="disabled")
        self.pause_btn.configure(state="normal", text="Pause", bg="#d97706")
        self.badge.configure(text="RUNNING", bg="#22c55e", fg="#052e16")

    def toggle_pause(self):
        if self.pause_event.is_set():
            self.pause_event.clear()
            self.pause_btn.configure(text="Pause", bg="#d97706")
            self.badge.configure(text="RUNNING", bg="#22c55e", fg="#052e16")
            self.log("Resumed.")
        else:
            self.pause_event.set()
            self.pause_btn.configure(text="Resume", bg="#059669")
            self.badge.configure(text="PAUSED", bg="#f59e0b", fg="#0f172a")
            self.log("Paused.")

    def stop(self):
        self.stop_event.set()
        self.login_event.set()
        self.pause_event.clear()
        self.pause_btn.configure(state="disabled")
        self.badge.configure(text="STOPPING", bg="#dc2626", fg="white")

    def on_close(self):
        self.stop_event.set()
        self.login_event.set()
        self.pause_event.clear()
        self.root.destroy()

    def run_loop(self):
        try:
            with sync_playwright() as p:
                context = launch_browser_context(p, self.log)
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(TICKETS_URL)

                self.log("Log in inside the browser, then click 'Logged In (Go)'.")
                while not self.login_event.is_set():
                    if self.stop_event.is_set():
                        context.close()
                        return
                    time.sleep(0.3)

                self.log(
                    f"Started (Pending Only). Category: {self._live_category} | Date: {self._live_date or 'ALL'} | "
                    f"Wait: {self._live_wait_s}s | Delay: {self._live_reply_delay_s}s"
                )

                while not self.stop_event.is_set():
                    if not self._wait_while_paused():
                        break

                    try:
                        if "/tickets" not in page.url or "admin_remarks" in page.content():
                            page.goto(TICKETS_URL, timeout=30000)

                        page.wait_for_selector('input[name="date"]', state="visible", timeout=30000)

                        target_date = self._live_date
                        if target_date:
                            page.locator('input[name="date"]').fill(target_date)
                        apply_category_filter(page, self._live_category, self.log)
                        apply_pending_status_filter(page, self.log)
                        page.locator(
                            'xpath=//button[contains(normalize-space(.), "Apply Filter")]'
                        ).click()
                        page.wait_for_timeout(1500)

                        links = get_matching_category_links(page, self._live_category)

                        if self._live_category == "All Categories":
                            self.pending = extract_total_pending(page, len(links))
                        else:
                            self.pending = len(links)
                        self.update_ui()

                        if not links:
                            self.log(
                                f"No pending tickets for '{self._live_category}'. Waiting {self._live_wait_s}s..."
                            )
                            if not self._responsive_sleep(lambda: self._live_wait_s):
                                break
                            continue

                        if not self._wait_while_paused():
                            break

                        target_link, row_ticket_no = links[0]
                        target_link.click()
                        page.wait_for_selector("#admin_remarks", timeout=30000)
                        page.wait_for_selector("#status_id", timeout=30000)

                        query_text = extract_ticket_query(page)
                        details = extract_ticket_details(page)
                        if not details.get("ticket_no") and row_ticket_no:
                            details["ticket_no"] = row_ticket_no

                        try:
                            page_status_ok = page.evaluate(
                                """() => {
                                    const m = (document.body.innerText || '').match(/CURRENT\\s+STATUS\\s*\\n\\s*([^\\n]+)/i);
                                    if (!m) return true;
                                    return /pending/i.test(m[1]) && !/resolved|closed/i.test(m[1]);
                                }"""
                            )
                            if not page_status_ok:
                                self.skipped += 1
                                self.update_ui()
                                self.log(f"Skipped {details.get('ticket_no', '')} — status is no longer Pending.")
                                page.go_back()
                                page.wait_for_selector("tbody.divide-y", timeout=30000)
                                continue
                        except Exception:
                            pass

                        self.log(f"Opened PENDING ticket: {details.get('ticket_no') or 'Unknown'}")
                        self.root.after(0, self._play_gif, "new_ticket")

                        attachment_url = extract_ticket_attachment(page)
                        attachment_bytes, attachment_ctype = (None, "")
                        if attachment_url:
                            self.log("Attachment found — downloading preview...")
                            attachment_bytes, attachment_ctype = download_attachment_bytes(
                                context, attachment_url
                            )

                        if self.fetch_group_var.get() and details.get("group_url"):
                            self.log(f"Fetching group & payment details in background for {details.get('group_id')}...")
                            g_size, g_members, g_payments = fetch_group_details_in_background(
                                context, details["group_url"], self.log
                            )
                            details["group_size"] = g_size
                            details["group_members"] = g_members
                            details["payment_orders"] = g_payments
                        else:
                            details["group_size"] = "Skipped"
                            details["group_members"] = ""
                            details["payment_orders"] = ""

                        if self.fetch_prev_var.get():
                            self.log("Checking previous tickets (up to 3) in background...")
                            details["previous_tickets"] = extract_previous_tickets_with_replies(
                                context, page, self.log, max_tickets=3
                            )
                        else:
                            details["previous_tickets"] = "Skipped"

                        self.update_qa(details, query_text, "(Preparing reply...)")

                        name = details.get("name", "")
                        if self.auto_reply_var.get():
                            active_name = self.store["active_template"]
                            if self.smart_match_var.get():
                                chosen_name, reason = pick_best_template(
                                    query_text, self.store["templates"], active_name
                                )
                                self.log(f"Smart Match -> '{chosen_name}' ({reason})")
                            else:
                                chosen_name = active_name
                            tpl_text = self.store["templates"].get(chosen_name, "")
                            reply_text = personalize(tpl_text, name)
                        else:
                            self._notify_new_ticket(details.get("ticket_no", ""), name)
                            action, reply_text = self.prompt_manual_review(
                                details, query_text, attachment_url, attachment_bytes, attachment_ctype
                            )
                            if action == "stop":
                                break
                            if action == "skip":
                                self.skipped += 1
                                self.update_ui()
                                self.log(f"Skipped ticket {details.get('ticket_no', '')} ({name or 'Applicant'}).")
                                page.go_back()
                                page.wait_for_selector("tbody.divide-y", timeout=30000)
                                continue

                        if not self._wait_while_paused():
                            break

                        page.locator("#status_id").select_option(
                            label="Resolved (Terminal / Completed)"
                        )
                        set_remarks(page, reply_text)

                        if not self._responsive_sleep(lambda: self._live_reply_delay_s):
                            break

                        save_btn = page.locator(
                            'xpath=//button[contains(normalize-space(.), "Save & Notify Pilgrim")]'
                        )
                        if save_btn.count() > 0:
                            save_btn.first.click()
                        else:
                            page.locator('button[type="submit"]').first.click()

                        page.wait_for_selector("tbody.divide-y", timeout=30000)

                        self.done += 1
                        self.pending = max(0, self.pending - 1)
                        self.update_ui()
                        self.update_qa(details, query_text, reply_text)
                        self.log(
                            f"(#{self.done}) Replied to {details.get('ticket_no', '')} | {name or 'Applicant'} "
                            f"[{details.get('category', '')}] | Group: {details.get('group_size', '')}"
                        )

                    except Exception as e:
                        if self.stop_event.is_set():
                            break
                        self.errors += 1
                        self.update_ui()
                        self.log(f"ERROR: {e}")
                        if not self._responsive_sleep(lambda: self._live_wait_s):
                            break
                        try:
                            page.goto(TICKETS_URL, timeout=30000)
                        except Exception:
                            pass

                context.close()
        except Exception as outer_e:
            self.log(f"STARTUP ERROR: {outer_e}")
        finally:
            self.root.after(
                0,
                lambda: (
                    self.start_btn.configure(state="normal"),
                    self.begin_btn.configure(state="disabled"),
                    self.pause_btn.configure(state="disabled", text="Pause", bg="#d97706"),
                    self.stop_btn.configure(state="disabled"),
                    self.badge.configure(text="IDLE", bg="#cbd5e1", fg="#0f172a"),
                    self.log("Stopped."),
                ),
            )


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()
