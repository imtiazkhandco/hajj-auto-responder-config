import json
import os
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
    import requests
except ImportError:
    requests = None

# ============================================================
# VERSION, PATHS, CENTRAL API & EXE SUPPORT
# ============================================================
APP_VERSION = "1.2"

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

CENTRAL_API_URL = "https://script.google.com/macros/s/AKfycbzC2uf5owP0as_fps_owkVrF2H8HAISL-e3MAPVV0e5b0Zua4Vi3g5kXfPrEgP5SI3E/exec"
GITHUB_VERSION_URL = "https://raw.githubusercontent.com/imtiazkhandco/hajj-auto-responder-config/main/version.json"
CURRENT_USER = os.environ.get("USERNAME", "Operator")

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
    """Reads an optional 'Keywords: word1, word2, phrase 3' line from a template."""
    m = re.search(r"^\s*keywords?\s*:\s*(.+)$", tpl_body or "", re.I | re.M)
    if not m:
        return []
    return [kw.strip().lower() for kw in m.group(1).split(",") if kw.strip()]


def strip_keywords_line(tpl_body: str) -> str:
    """Removes the 'Keywords: ...' line so pilgrims never see it."""
    cleaned = re.sub(r"^\s*keywords?\s*:\s*.+\n?", "", tpl_body or "", flags=re.I | re.M)
    return cleaned.strip()


def split_keywords_and_body(tpl_body: str) -> tuple[str, str]:
    """Splits a stored template into (keywords_csv, clean_reply_body) for the GUI."""
    kws = extract_custom_keywords(tpl_body)
    return ", ".join(kws), strip_keywords_line(tpl_body)


def combine_keywords_and_body(keywords_csv: str, body: str) -> str:
    """Packages keywords and reply text into a single string compatible with Google Sheets."""
    clean_body = strip_keywords_line(body)
    kws = [k.strip() for k in (keywords_csv or "").split(",") if k.strip()]
    if kws:
        return f"Keywords: {', '.join(kws)}\n{clean_body}"
    return clean_body


def _keyword_in_query(kw: str, query_lower: str) -> bool:
    """Exact word/phrase boundary match so short keywords don't falsely match."""
    return bool(re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", query_lower))


def pick_best_template(
    query_text: str, templates_dict: dict, fallback_name: str
) -> tuple[str, str]:
    """
    Strictly matches pilgrim query against:
      1) Custom 'Keywords: ...' defined for any template (works for all new replies)
      2) Built-in SMART_MATCH_RULES if the category name is in the template title
      3) Meaningful words from the template's own title
    Falls back to fallback_name if no keyword matches.
    """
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

        # 1) Custom keywords inside the template (highest priority)
        for kw in extract_custom_keywords(tpl_body):
            if _keyword_in_query(kw, q):
                score += 5 if " " in kw else 4
                hits.append(kw)

        # 2) Built-in rules (only if template title matches the category)
        for group_key, keywords in SMART_MATCH_RULES.items():
            if group_key in name_l:
                for kw in keywords:
                    if kw not in hits and _keyword_in_query(kw, q):
                        score += 3
                        hits.append(kw)

        # 3) Exact words from the template title (ignoring generic words)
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
# TEMPLATE STORAGE, CENTRAL SYNC & AUTO-UPDATER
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
    """Downloads latest templates from the centralized Google Sheet."""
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
    """Saves, deletes, or sets active template on the centralized Google Sheet."""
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
    """Returns (has_update, latest_version, download_url, notes)."""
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


def download_and_install_update(
    download_url: str,
    log_fn,
    on_done_callback,
):
    """
    Downloads the new .exe directly if download_url ends with .exe (e.g., GitHub Release asset).
    On Windows, replaces the running executable via a self-deleting batch script and restarts.
    """
    def _worker():
        try:
            if not getattr(sys, "frozen", False) or not download_url.lower().endswith(".exe"):
                log_fn("[Update] Opening download page in browser...")
                webbrowser.open(download_url)
                on_done_callback(False, "opened_browser")
                return

            current_exe = sys.executable
            exe_dir = os.path.dirname(current_exe)
            new_exe = os.path.join(exe_dir, "HajjAutoResponder_new.exe")
            updater_bat = os.path.join(exe_dir, "_updater.bat")

            log_fn("[Update] Downloading latest version... Please wait.")
            if requests is not None:
                with requests.get(
                    download_url,
                    stream=True,
                    timeout=120,
                    headers={"User-Agent": "HajjAutoResponder"},
                    allow_redirects=True,
                ) as r:
                    r.raise_for_status()
                    with open(new_exe, "wb") as f:
                        for chunk in r.iter_content(chunk_size=65536):
                            if chunk:
                                f.write(chunk)
            else:
                req = urllib.request.Request(
                    download_url,
                    headers={"User-Agent": "HajjAutoResponder"},
                )
                with urllib.request.urlopen(req, timeout=120) as resp, open(new_exe, "wb") as f:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)

            if os.path.getsize(new_exe) < 100_000:
                os.remove(new_exe)
                raise RuntimeError("Downloaded file is too small or invalid.")

            bat_content = (
                "@echo off\n"
                "timeout /t 2 /nobreak >nul\n"
                f'move /y "{new_exe}" "{current_exe}" >nul\n'
                f'start "" "{current_exe}"\n'
                'del "%~f0"\n'
            )
            with open(updater_bat, "w", encoding="utf-8") as bf:
                bf.write(bat_content)

            log_fn("[Update] Download complete! Restarting to apply update...")
            subprocess.Popen(
                ["cmd.exe", "/c", updater_bat],
                creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
            )
            on_done_callback(True, "restarting")
        except Exception as e:
            log_fn(f"[Update] Auto-update failed: {e}")
            on_done_callback(False, str(e))

    threading.Thread(target=_worker, daemon=True).start()


def launch_browser_context(playwright, log_fn):
    """Tries Playwright Chromium first, then falls back to installed Chrome or Edge."""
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
# PLAYWRIGHT HELPERS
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


def extract_pilgrim_name(page) -> str:
    try:
        blocks = page.locator(
            'xpath=//*[contains(normalize-space(.), "Pilgrim Details")]'
        ).all_inner_texts()
        source = re.sub(r"\s+", " ", max(blocks, key=len) if blocks else "").strip()
        m = re.search(
            r"Email\s*:?\s*([^(@]+?)\s*\(\s*[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\s*\)",
            source,
            re.I,
        ) or re.search(r"\bName\s*:?\s*(.+?)\s+Email\b", source, re.I)
        if m:
            name = re.sub(r"^&+\s*", "", m.group(1)).strip()
            return "" if name in ("&", "and") else name
    except Exception:
        pass
    return ""


def extract_ticket_query(page) -> str:
    try:
        candidates = page.locator(
            ".whitespace-pre-wrap, p.text-slate-800, div.text-slate-800"
        ).all_inner_texts()
        cleaned = []
        for raw in candidates:
            t = re.sub(r"\s+", " ", (raw or "").replace("\u00a0", " ")).strip()
            if not t or t.lower() in ("ticket created", "query"):
                continue
            m = re.search(
                r"Pilgrim Query Message\s*(?:User ID:\s*\d+\s*\|\s*[^|]+?\s*)?(.+?)(?:\s+ATTACHMENT\b|\s+Timeline Log\b|\s+Process & Respond\b|\s+Forward Ticket\b|$)",
                t,
                re.I,
            )
            if m:
                t = m.group(1).strip()
            if len(t) > 1 and not any(
                k in t.lower() for k in ("forward ticket", "save & notify", "timeline log")
            ):
                cleaned.append(t)
        if cleaned:
            return max(cleaned, key=len)
    except Exception:
        pass
    return "(Query text not found)"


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
        self.root.geometry("920x720")
        self.root.minsize(780, 600)

        self.store = load_template_store()
        self.stop_event = threading.Event()
        self.login_event = threading.Event()
        self.pause_event = threading.Event()
        self.worker = None

        self._live_wait_s = 15
        self._live_reply_delay_s = 1.0
        self._live_date = ""

        self.pending = 0
        self.done = 0
        self.skipped = 0
        self.errors = 0

        self._build_header()

        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill="both", expand=True, padx=10, pady=(4, 10))

        self.tab_dash = ttk.Frame(self.notebook)
        self.tab_tpl = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_dash, text="  Dashboard & Live Monitor  ")
        self.notebook.add(self.tab_tpl, text="  Reply Templates (Central)  ")

        self._build_dashboard_tab()
        self._build_templates_tab()
        self._refresh_template_ui()

        threading.Thread(target=self._startup_sync, daemon=True).start()

        root.protocol("WM_DELETE_WINDOW", self.on_close)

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
            if not url:
                messagebox.showwarning("Missing URL", "No download URL found in version.json.", parent=win)
                return
            update_btn.configure(state="disabled", text="Updating...")
            status_lbl.configure(text="Downloading update... Please do not close the app.")

            def _done(restarting: bool, info: str):
                def _ui():
                    if restarting:
                        self.stop_event.set()
                        self.login_event.set()
                        self.root.destroy()
                    elif info == "opened_browser":
                        win.destroy()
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

    def _build_dashboard_tab(self):
        cfg = ttk.LabelFrame(
            self.tab_dash,
            text="Settings & Live Speed Control (changes apply in real time)",
            padding=8,
        )
        cfg.pack(fill="x", padx=8, pady=(8, 4))

        row1 = tk.Frame(cfg)
        row1.pack(fill="x", pady=(0, 6))

        ttk.Label(row1, text="Date (YYYY-MM-DD):").pack(side="left", padx=(0, 4))
        self.date_var = tk.StringVar(value="")
        self.date_var.trace_add("write", self._on_live_timers_change)
        ttk.Entry(row1, textvariable=self.date_var, width=12).pack(side="left", padx=(0, 10))

        ttk.Label(row1, text="Queue Wait (s):").pack(side="left", padx=(0, 4))
        self.wait_var = tk.StringVar(value="15")
        self.wait_var.trace_add("write", self._on_live_timers_change)
        ttk.Spinbox(row1, from_=1, to=300, textvariable=self.wait_var, width=5).pack(
            side="left", padx=(0, 10)
        )

        ttk.Label(row1, text="Reply Delay (s):").pack(side="left", padx=(0, 4))
        self.reply_delay_var = tk.StringVar(value="1.0")
        self.reply_delay_var.trace_add("write", self._on_live_timers_change)
        ttk.Spinbox(
            row1, from_=0, to=120, increment=0.5, textvariable=self.reply_delay_var, width=5
        ).pack(side="left", padx=(0, 12))

        self.auto_reply_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            row1,
            text="Auto-Reply Mode",
            variable=self.auto_reply_var,
        ).pack(side="left", padx=4)

        self.smart_match_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            row1,
            text="Smart-Match Keywords",
            variable=self.smart_match_var,
        ).pack(side="left", padx=4)

        row2 = tk.Frame(cfg)
        row2.pack(fill="x")

        ttk.Label(row2, text="Fallback / Active Template:").pack(side="left", padx=(0, 6))
        self.active_tpl_var = tk.StringVar(value=self.store["active_template"])
        self.active_tpl_combo = ttk.Combobox(
            row2, textvariable=self.active_tpl_var, state="readonly", width=28
        )
        self.active_tpl_combo.pack(side="left", padx=(0, 10))
        self.active_tpl_combo.bind("<<ComboboxSelected>>", self._on_active_combo_change)

        self.start_btn = tk.Button(
            row2,
            text="Start",
            command=self.start,
            bg="#059669",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=12,
        )
        self.start_btn.pack(side="left", padx=3)

        self.begin_btn = tk.Button(
            row2,
            text="Logged In (Go)",
            command=self.begin,
            bg="#2563eb",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=12,
            state="disabled",
        )
        self.begin_btn.pack(side="left", padx=3)

        self.pause_btn = tk.Button(
            row2,
            text="Pause",
            command=self.toggle_pause,
            bg="#d97706",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=12,
            state="disabled",
        )
        self.pause_btn.pack(side="left", padx=3)

        self.stop_btn = tk.Button(
            row2,
            text="Stop",
            command=self.stop,
            bg="#dc2626",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=12,
            state="disabled",
        )
        self.stop_btn.pack(side="left", padx=3)

        stats = tk.Frame(self.tab_dash, padx=8, pady=6)
        stats.pack(fill="x")
        stats.columnconfigure((0, 1, 2, 3), weight=1)
        self.lbl_pending = self._card(stats, 0, "TOTAL PENDING", "0", "#1e293b", "#f1f5f9")
        self.lbl_done = self._card(stats, 1, "DONE (REPLIED)", "0", "#15803d", "#f0fdf4")
        self.lbl_skipped = self._card(stats, 2, "SKIPPED", "0", "#c2410c", "#fff7ed")
        self.lbl_err = self._card(stats, 3, "ERRORS", "0", "#b91c1c", "#fef2f2")

        qa = ttk.LabelFrame(self.tab_dash, text="Last Replied Ticket", padding=8)
        qa.pack(fill="x", padx=8, pady=(0, 6))
        qa.columnconfigure((0, 1), weight=1)

        self.lbl_pilgrim = tk.Label(qa, text="Pilgrim: -", font=("Segoe UI", 9, "bold"))
        self.lbl_pilgrim.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
        tk.Label(qa, text="Query Received:", font=("Segoe UI", 8, "bold"), fg="#2563eb").grid(
            row=1, column=0, sticky="w"
        )
        tk.Label(qa, text="Answer Sent:", font=("Segoe UI", 8, "bold"), fg="#15803d").grid(
            row=1, column=1, sticky="w", padx=(8, 0)
        )

        self.q_box = scrolledtext.ScrolledText(
            qa, height=4, wrap="word", font=("Segoe UI", 9), state="disabled", bg="#f8fafc"
        )
        self.q_box.grid(row=2, column=0, sticky="nsew", padx=(0, 4))
        self.a_box = scrolledtext.ScrolledText(
            qa, height=4, wrap="word", font=("Segoe UI", 9), state="disabled", bg="#f0fdf4"
        )
        self.a_box.grid(row=2, column=1, sticky="nsew", padx=(4, 0))

        logf = ttk.LabelFrame(self.tab_dash, text="Live Log", padding=6)
        logf.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.log_box = scrolledtext.ScrolledText(
            logf,
            wrap="word",
            font=("Consolas", 9),
            state="disabled",
            bg="#0f172a",
            fg="#e2e8f0",
        )
        self.log_box.pack(fill="both", expand=True)

    def _build_templates_tab(self):
        pane = tk.Frame(self.tab_tpl, padx=10, pady=10)
        pane.pack(fill="both", expand=True)
        pane.columnconfigure(1, weight=1)
        pane.rowconfigure(0, weight=1)

        left = ttk.LabelFrame(pane, text="Central Templates", padding=8)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        left.rowconfigure(0, weight=1)

        self.tpl_listbox = tk.Listbox(left, width=28, font=("Segoe UI", 10), exportselection=False)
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
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(5, weight=1)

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
            rbtns,
            text="Save Template",
            command=self._save_template,
            bg="#059669",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=14,
            pady=5,
        ).pack(side="left", padx=(0, 8))

        tk.Button(
            rbtns,
            text="Save & Set Active",
            command=self._save_and_activate_template,
            bg="#2563eb",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=14,
            pady=5,
        ).pack(side="left", padx=(0, 8))

        tk.Button(
            rbtns,
            text="Sync Central",
            command=self._sync_central,
            bg="#475569",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=14,
            pady=5,
        ).pack(side="left", padx=(0, 8))

        tk.Button(
            rbtns,
            text="Check Update",
            command=self._manual_check_update,
            bg="#0f172a",
            fg="white",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=14,
            pady=5,
        ).pack(side="left")

        self.editing_old_name = None

    def _card(self, parent, col, title, val, fg, bg):
        f = tk.Frame(parent, bg=bg, bd=1, relief="solid", padx=8, pady=6)
        f.grid(row=0, column=col, sticky="ew", padx=4)
        tk.Label(f, text=title, font=("Segoe UI", 8, "bold"), fg=fg, bg=bg).pack()
        lbl = tk.Label(f, text=val, font=("Segoe UI", 18, "bold"), fg=fg, bg=bg)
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

    def prompt_manual_review(self, pilgrim_name: str, query_text: str):
        result = {"action": "skip", "reply": ""}
        done_evt = threading.Event()

        def _open():
            win = tk.Toplevel(self.root)
            win.title(f"Review Ticket — {pilgrim_name or 'Applicant'}")
            win.geometry("680x500")
            win.grab_set()

            tk.Label(
                win,
                text=f"Pilgrim: {pilgrim_name or 'Applicant'}",
                font=("Segoe UI", 10, "bold"),
            ).pack(anchor="w", padx=12, pady=(10, 2))

            tk.Label(win, text="Query Received:", font=("Segoe UI", 8, "bold"), fg="#2563eb").pack(
                anchor="w", padx=12
            )
            q_txt = scrolledtext.ScrolledText(win, height=5, wrap="word", font=("Segoe UI", 9), bg="#f8fafc")
            q_txt.pack(fill="x", padx=12, pady=(2, 8))
            q_txt.insert("1.0", query_text)
            q_txt.configure(state="disabled")

            suggested_name, reason = pick_best_template(
                query_text, self.store["templates"], self.store["active_template"]
            )

            picker = tk.Frame(win)
            picker.pack(fill="x", padx=12, pady=(0, 4))
            tk.Label(picker, text="Select Template:", font=("Segoe UI", 9, "bold")).pack(
                side="left", padx=(0, 6)
            )
            names = list(self.store["templates"].keys())
            pick_var = tk.StringVar(value=suggested_name)
            combo = ttk.Combobox(picker, textvariable=pick_var, values=names, state="readonly", width=32)
            combo.pack(side="left")
            tk.Label(picker, text=f"  ({reason})", font=("Segoe UI", 8), fg="#475569").pack(side="left")

            tk.Label(win, text="Reply to Send (editable):", font=("Segoe UI", 8, "bold"), fg="#15803d").pack(
                anchor="w", padx=12, pady=(4, 0)
            )
            a_txt = scrolledtext.ScrolledText(win, height=8, wrap="word", font=("Segoe UI", 10))
            a_txt.pack(fill="both", expand=True, padx=12, pady=(2, 8))

            def _load_selected(_e=None):
                tpl = self.store["templates"].get(pick_var.get(), "")
                a_txt.delete("1.0", "end")
                a_txt.insert("1.0", personalize(tpl, pilgrim_name))

            combo.bind("<<ComboboxSelected>>", _load_selected)
            _load_selected()

            btns = tk.Frame(win)
            btns.pack(fill="x", padx=12, pady=(0, 12))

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
                btns, text="Send Reply", command=_send, bg="#059669", fg="white", font=("Segoe UI", 9, "bold"), padx=14, pady=5, relief="flat"
            ).pack(side="left", padx=(0, 8))
            tk.Button(
                btns, text="Skip Ticket", command=_skip, bg="#f59e0b", fg="#0f172a", font=("Segoe UI", 9, "bold"), padx=14, pady=5, relief="flat"
            ).pack(side="left", padx=(0, 8))
            tk.Button(
                btns, text="Stop Bot", command=_stop, bg="#dc2626", fg="white", font=("Segoe UI", 9, "bold"), padx=14, pady=5, relief="flat"
            ).pack(side="right")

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

    def update_qa(self, name: str, query: str, answer: str):
        def _do():
            self.lbl_pilgrim.configure(text=f"Pilgrim: {name or 'Applicant'}")
            for box, content in ((self.q_box, query), (self.a_box, answer)):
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
                    f"Started. Date filter: {self._live_date or 'ALL'} | "
                    f"Queue Wait: {self._live_wait_s}s | Reply Delay: {self._live_reply_delay_s}s"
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
                        page.locator('select[name="status_id"]').select_option(label="Pending")
                        page.locator(
                            'xpath=//button[contains(normalize-space(.), "Apply Filter")]'
                        ).click()
                        page.wait_for_timeout(1500)

                        links = page.locator(
                            'xpath=//tbody[contains(@class,"divide-y")]//a[normalize-space(.)="Process"]'
                        ).all()

                        self.pending = extract_total_pending(page, len(links))
                        self.update_ui()

                        if not links:
                            self.log(
                                f"No pending tickets found. Waiting {self._live_wait_s}s (live adjustable)..."
                            )
                            if not self._responsive_sleep(lambda: self._live_wait_s):
                                break
                            continue

                        if not self._wait_while_paused():
                            break

                        links[0].click()
                        page.wait_for_selector("#admin_remarks", timeout=30000)
                        page.wait_for_selector("#status_id", timeout=30000)

                        query_text = extract_ticket_query(page)
                        name = extract_pilgrim_name(page)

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
                            action, reply_text = self.prompt_manual_review(name, query_text)
                            if action == "stop":
                                break
                            if action == "skip":
                                self.skipped += 1
                                self.update_ui()
                                self.log(f"Skipped ticket for {name or 'Applicant'}.")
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
                        self.update_qa(name, query_text, reply_text)
                        self.log(
                            f"(#{self.done}) Replied to {name or 'Applicant'} | Query: {query_text[:80]}"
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
