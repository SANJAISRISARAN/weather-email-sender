#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Daily Briefing Agent - plugin-based console application (standard library only)

Flow
----
1. Plugin discovery  : loads ReportPlugin classes from plugins/
2. Pre-flight checks : config, Gmail login (SMTP), Groq model health check, enabled plugins
3. Scheduler         : waits (with live countdown) and triggers precisely at SCHEDULE_TIMES
4. Each trigger      : runs enabled plugins (weather, international news, Indian news, ...)
                       -> professional HTML + plain-text email -> Gmail SMTP

Usage
-----
    python app.py                   # start the scheduler (keep the console open)
    python app.py --check           # run pre-flight checks only
    python app.py --preview         # build the email, save briefing_preview.html, do not send
    python app.py --now             # fetch, generate and send one email right now, then exit
    python app.py --setup           # re-run the console setup wizard
    python app.py --list-plugins    # list available report plugins
    python app.py --plugins a,b     # override enabled plugins for this run

Secrets (environment variables; if missing you are prompted in the console)
---------------------------------------------------------------------------
    GROQ_API_KEY         your Groq API key (optional; enables LLM advice & news summaries)
    GMAIL_APP_PASSWORD   16-character Google App Password for SENDER_EMAIL
                         (Google Account > Security > 2-Step Verification > App passwords)

Python 3.9+ required. On Windows, if the timezone is not found: pip install tzdata
"""

from __future__ import annotations

import argparse
import getpass
import importlib
import inspect
import json
import logging
import os
import pkgutil
import re
import smtplib
import ssl
import sys
import time
from datetime import datetime, time as dtime, timedelta
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

import plugins as plugins_pkg
from plugins.base import (
    C_BG,
    C_BORDER,
    C_CARD,
    C_HEAD,
    C_HEAD_TXT,
    C_MUTED,
    C_ROW,
    C_TEXT,
    FONT,
    PluginContext,
    PluginError,
    PluginReport,
    ReportPlugin,
    esc,
    extract_json,
    http_json,
)

# =============================================================================
# DEFAULT CONFIGURATION (overridden by weather_agent_config.json / env vars)
# =============================================================================

LOCATION_NAME = "Tirupur, Tamil Nadu"
LATITUDE = 11.1
LONGITUDE = 77.35
TIMEZONE = "Asia/Kolkata"
SCHEDULE_TIMES = ["07:00"]

SENDER_EMAIL = "your.address@gmail.com"
SENDER_NAME = "Daily Briefing Agent"
RECEIVER_EMAILS = ["receiver@example.com"]

GROQ_MODEL_PREFERENCE = [
    "llama-3.3-70b-versatile",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "qwen/qwen3-32b",
    "llama-3.1-8b-instant",
]
MAX_WORKING_MODELS = 3
SEND_ON_START = True
HOURS_AHEAD = 12

ENABLED_PLUGINS: Optional[List[str]] = None  # None = all plugins with default_enabled=True
PLUGIN_SETTINGS: Dict[str, Dict[str, Any]] = {}

# =============================================================================
# INTERNAL CONSTANTS
# =============================================================================

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, "weather_agent_config.json")
PREVIEW_FILE = os.path.join(SCRIPT_DIR, "briefing_preview.html")
GROQ_BASE = "https://api.groq.com/openai/v1"
GMAIL_HOST = "smtp.gmail.com"
NON_CHAT_HINTS = ("whisper", "tts", "guard", "embed", "orpheus", "playai", "safeguard", "compound")

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
log = logging.getLogger("daily-briefing")
TZ: Any = None  # set in main()


class AgentError(Exception):
    """Any recoverable failure inside the agent."""


# =============================================================================
# UTILITIES
# =============================================================================

def now_local() -> datetime:
    return datetime.now(TZ)


def fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    parts = ([f"{d}d"] if d else []) + [f"{h:02d}h", f"{m:02d}m", f"{s:02d}s"]
    return " ".join(parts)


def get_secret(env_name: str, prompt: str, required: bool = True) -> str:
    value = os.environ.get(env_name, "").strip()
    if value:
        return value
    if sys.stdin.isatty():
        value = getpass.getpass(f"  {prompt}: ").strip()
    if not value and required:
        raise AgentError(f"{env_name} is not set. Export it as an environment variable and retry.")
    return value


def _bad_email(addr: str) -> bool:
    return (
        not _EMAIL_RE.match(addr or "")
        or addr.startswith("your.address")
        or addr.endswith("@example.com")
    )


# =============================================================================
# PLUGIN LOADER
# =============================================================================

def discover_plugins() -> List[ReportPlugin]:
    """Discover and instantiate all ReportPlugin subclasses under plugins/."""
    found: Dict[str, ReportPlugin] = {}
    for mod_info in pkgutil.iter_modules(plugins_pkg.__path__):
        name = mod_info.name
        if name.startswith("_") or name == "base":
            continue
        module = importlib.import_module(f"{plugins_pkg.__name__}.{name}")
        for _, obj in inspect.getmembers(module, inspect.isclass):
            if (
                issubclass(obj, ReportPlugin)
                and obj is not ReportPlugin
                and not inspect.isabstract(obj)
                and getattr(obj, "plugin_id", "")
            ):
                instance = obj()
                found[instance.plugin_id] = instance
    return sorted(found.values(), key=lambda p: (p.order, p.plugin_id))


def select_plugins(
    all_plugins: Sequence[ReportPlugin],
    override_ids: Optional[Sequence[str]] = None,
) -> List[ReportPlugin]:
    """Return plugins enabled by CLI override, config file, or default_enabled."""
    by_id = {p.plugin_id: p for p in all_plugins}

    if override_ids is not None:
        chosen: List[ReportPlugin] = []
        unknown = [pid for pid in override_ids if pid not in by_id]
        if unknown:
            raise AgentError(
                f"Unknown plugin(s): {', '.join(unknown)}. "
                f"Available: {', '.join(sorted(by_id))}"
            )
        for pid in override_ids:
            if by_id[pid] not in chosen:
                chosen.append(by_id[pid])
        return chosen

    if ENABLED_PLUGINS is not None:
        selected: List[ReportPlugin] = []
        for pid in ENABLED_PLUGINS:
            if pid in by_id:
                selected.append(by_id[pid])
            else:
                log.warning("Configured plugin '%s' not found; skipping.", pid)
        return selected

    return [p for p in all_plugins if p.default_enabled]


def make_context(plugin_id: str, groq: Optional["GroqClient"]) -> PluginContext:
    return PluginContext(
        now=now_local(),
        timezone_name=TIMEZONE,
        location_name=LOCATION_NAME,
        latitude=LATITUDE,
        longitude=LONGITUDE,
        hours_ahead=HOURS_AHEAD,
        groq=groq,
        settings=PLUGIN_SETTINGS.get(plugin_id, {}),
        logger=log,
    )


# =============================================================================
# GROQ LLM CLIENT
# =============================================================================

class GroqClient:
    def __init__(self, api_key: str):
        self.key = api_key
        self.working_models: List[str] = []

    def _chat(
        self,
        model: str,
        messages: list,
        max_tokens: int,
        json_mode: bool = False,
        retries: int = 2,
    ) -> str:
        body: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": max_tokens,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        res = http_json(
            "POST",
            f"{GROQ_BASE}/chat/completions",
            body=body,
            retries=retries,
            headers={"Authorization": f"Bearer {self.key}"},
            timeout=60,
        )
        return res["choices"][0]["message"].get("content") or ""

    def list_models(self) -> List[str]:
        res = http_json(
            "GET",
            f"{GROQ_BASE}/models",
            retries=2,
            headers={"Authorization": f"Bearer {self.key}"},
        )
        ids = [m["id"] for m in res.get("data", []) if m.get("active", True)]
        return [i for i in ids if not any(h in i.lower() for h in NON_CHAT_HINTS)]

    def health_check(self) -> List[str]:
        available = self.list_models()
        ordered = [m for m in GROQ_MODEL_PREFERENCE if m in available]
        ordered += sorted(m for m in available if m not in ordered)
        working: List[str] = []
        for model in ordered:
            if len(working) >= MAX_WORKING_MODELS:
                break
            try:
                self._chat(model, [{"role": "user", "content": "Reply with OK."}], max_tokens=16, retries=2)
                working.append(model)
                log.info("  Model check  %-45s WORKING", model)
            except PluginError as exc:
                log.warning("  Model check  %-45s FAILED (%s)", model, str(exc)[:90])
        self.working_models = working
        if not working:
            raise AgentError("No Groq model passed the health check.")
        return working

    def complete_json(
        self,
        system_prompt: str,
        user_payload: str,
        *,
        max_tokens: int = 1400,
    ) -> Tuple[Dict[str, Any], str]:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_payload},
        ]
        for model in self.working_models:
            for json_mode in (True, False):
                try:
                    text = self._chat(model, messages, max_tokens=max_tokens, json_mode=json_mode)
                    return extract_json(text), model
                except (PluginError, json.JSONDecodeError, KeyError, ValueError) as exc:
                    log.warning(
                        "LLM call via %s (json_mode=%s) failed: %s",
                        model,
                        json_mode,
                        str(exc)[:120],
                    )
        raise AgentError("All Groq models failed to produce valid JSON.")


# =============================================================================
# EMAIL ASSEMBLER (combines outputs from all active plugins)
# =============================================================================

def build_briefing_email(
    reports: List[PluginReport],
    errors: List[Tuple[str, str]],
    issued_at: datetime,
) -> Tuple[str, str, str]:
    date_short = issued_at.strftime("%d %b %Y")
    date_long = issued_at.strftime("%A, %d %B %Y")
    issued_str = issued_at.strftime("%d %b %Y, %H:%M %Z")

    if len(reports) == 1 and reports[0].plugin_id == "weather_report":
        subject = f"Weather Briefing | {LOCATION_NAME} | {date_short}"
        kicker = "Daily weather briefing"
    else:
        subject = f"Daily Briefing | {LOCATION_NAME} | {date_short}"
        kicker = "Daily briefing"

    # Compact overview bar summarizing included plugin reports.
    overview_rows = [
        [r.title, r.summary_line]
        for r in reports
    ]
    overview_html = (
        '<tr><td style="padding:18px 28px 0 28px;">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="border-collapse:collapse;border:1px solid {C_BORDER};background:{C_ROW};">'
        + "".join(
            f'<tr>'
            f'<td valign="top" style="padding:6px 10px;font-size:12px;font-weight:bold;'
            f'color:{C_HEAD};width:34%;border-bottom:1px solid {C_BORDER};">{esc(k)}</td>'
            f'<td valign="top" style="padding:6px 10px;font-size:12px;color:{C_TEXT};'
            f'border-bottom:1px solid {C_BORDER};">{esc(v)}</td>'
            f'</tr>'
            for k, v in overview_rows
        )
        + "</table></td></tr>"
    )

    body_html = "".join(r.html_sections for r in reports)

    if errors:
        err_items = "".join(
            f'<li style="margin:2px 0;">{esc(name)}: {esc(msg)}</li>'
            for name, msg in errors
        )
        body_html += (
            '<tr><td style="padding:20px 28px 0 28px;">'
            f'<div style="border:1px solid {C_BORDER};background:{C_ROW};padding:10px 12px;'
            f'font-size:11px;color:{C_MUTED};line-height:1.45;">'
            f'<strong>Unavailable sections:</strong><ul style="margin:4px 0 0 18px;padding:0;">'
            f"{err_items}</ul></div></td></tr>"
        )

    attributions = " | ".join(r.attribution for r in reports if r.attribution)
    html_doc = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(subject)}</title></head>
<body style="margin:0;padding:0;background:{C_BG};font-family:{FONT};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{C_BG};">
<tr><td align="center" style="padding:24px 12px;">
<table role="presentation" width="640" cellpadding="0" cellspacing="0"
 style="max-width:640px;width:100%;background:{C_CARD};border:1px solid {C_BORDER};">
<tr><td style="background:{C_HEAD};padding:22px 28px;">
<div style="font-size:12px;letter-spacing:1px;text-transform:uppercase;color:{C_HEAD_TXT};">{esc(kicker)}</div>
<div style="font-size:21px;font-weight:bold;color:{C_HEAD_TXT};padding-top:4px;">{esc(LOCATION_NAME)}</div>
<div style="font-size:12px;color:{C_HEAD_TXT};padding-top:4px;">{esc(date_long)} &nbsp;|&nbsp; Issued {esc(issued_str)}</div>
</td></tr>
{overview_html}
{body_html}
<tr><td style="padding:24px 28px;">
<div style="border-top:1px solid {C_BORDER};padding-top:12px;font-size:11px;line-height:1.5;color:{C_MUTED};">
{esc(attributions)}. This is an automated briefing; verify critical plans and news with primary sources.
</div></td></tr>
</table></td></tr></table></body></html>"""

    # Plain-text alternative
    text_parts: List[str] = [
        subject,
        f"Issued: {issued_str}",
        "",
        "IN THIS BRIEFING",
    ]
    for r in reports:
        text_parts.append(f"  - {r.title}: {r.summary_line}")
    for r in reports:
        text_parts.append("")
        text_parts.extend(r.text_lines)
    if errors:
        text_parts += ["", "UNAVAILABLE SECTIONS"]
        for name, msg in errors:
            text_parts.append(f"  - {name}: {msg}")
    text_parts += ["", attributions]
    return subject, "\n".join(text_parts), html_doc


# =============================================================================
# GMAIL (SMTP + App Password authentication)
# =============================================================================

def gmail_connect(password: str) -> smtplib.SMTP:
    ctx = ssl.create_default_context()
    last_exc: Optional[Exception] = None
    for mode in ("ssl", "starttls"):
        server: Optional[smtplib.SMTP] = None
        try:
            if mode == "ssl":
                server = smtplib.SMTP_SSL(GMAIL_HOST, 465, context=ctx, timeout=30)
            else:
                server = smtplib.SMTP(GMAIL_HOST, 587, timeout=30)
                server.ehlo()
                server.starttls(context=ctx)
            server.ehlo()
            server.login(SENDER_EMAIL, password)
            return server
        except smtplib.SMTPAuthenticationError:
            if server:
                server.close()
            raise AgentError(
                "Gmail rejected the login. Use a 16-character App Password (not your normal password): "
                "enable 2-Step Verification, then create it at Google Account > Security > App passwords. "
                f"Also confirm SENDER_EMAIL ({SENDER_EMAIL}) is the same account."
            ) from None
        except (smtplib.SMTPException, OSError) as exc:
            last_exc = exc
            if server:
                try:
                    server.close()
                except Exception:
                    pass
    raise AgentError(f"Could not connect to Gmail SMTP: {last_exc}")


def verify_gmail(password: str) -> None:
    server = gmail_connect(password)
    try:
        server.noop()
    finally:
        try:
            server.quit()
        except Exception:
            pass


def send_email(password: str, subject: str, text: str, html_doc: str) -> None:
    msg = EmailMessage()
    msg["From"] = formataddr((SENDER_NAME, SENDER_EMAIL))
    msg["To"] = ", ".join(RECEIVER_EMAILS)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=SENDER_EMAIL.split("@")[-1])
    msg.set_content(text)
    msg.add_alternative(html_doc, subtype="html")

    last_exc: Optional[Exception] = None
    for attempt in range(1, 4):
        try:
            server = gmail_connect(password)
            try:
                server.send_message(msg)
            finally:
                try:
                    server.quit()
                except Exception:
                    pass
            return
        except (AgentError, smtplib.SMTPException, OSError) as exc:
            last_exc = exc
            if isinstance(exc, AgentError) and "rejected the login" in str(exc):
                raise
            log.warning("Send attempt %d/3 failed: %s", attempt, exc)
            time.sleep(5 * attempt)
    raise AgentError(f"Email could not be sent after 3 attempts: {last_exc}")


# =============================================================================
# AGENT, CONFIG, PRE-FLIGHT, SCHEDULER
# =============================================================================

class Agent:
    def __init__(
        self,
        gmail_password: Optional[str],
        groq: Optional[GroqClient],
        active_plugins: List[ReportPlugin],
    ):
        self.gmail_password = gmail_password
        self.groq = groq
        self.active_plugins = active_plugins

    def build(self) -> Tuple[str, str, str]:
        if not self.active_plugins:
            raise AgentError("No report plugins are enabled.")
        reports: List[PluginReport] = []
        errors: List[Tuple[str, str]] = []
        for plugin in self.active_plugins:
            ctx = make_context(plugin.plugin_id, self.groq)
            try:
                reports.append(plugin.generate(ctx))
            except Exception as exc:
                log.error("[%s] Plugin failed: %s", plugin.plugin_id, exc)
                errors.append((plugin.display_name, str(exc)[:180]))
        if not reports:
            raise AgentError("All enabled plugins failed: " + "; ".join(f"{n}: {m}" for n, m in errors))
        return build_briefing_email(reports, errors, now_local())

    def run_job(self, send: bool = True) -> bool:
        try:
            subject, text, html_doc = self.build()
            if not send:
                with open(PREVIEW_FILE, "w", encoding="utf-8") as fh:
                    fh.write(html_doc)
                log.info("Preview saved to %s", PREVIEW_FILE)
                return True
            assert self.gmail_password
            send_email(self.gmail_password, subject, text, html_doc)
            log.info("Email sent to %s", ", ".join(RECEIVER_EMAILS))
            return True
        except AgentError as exc:
            log.error("Job failed: %s", exc)
        except Exception:
            log.exception("Unexpected error during job")
        return False


def load_saved_config() -> None:
    global SENDER_EMAIL, RECEIVER_EMAILS, SCHEDULE_TIMES, LOCATION_NAME, LATITUDE, LONGITUDE
    global TIMEZONE, HOURS_AHEAD, SEND_ON_START, ENABLED_PLUGINS, PLUGIN_SETTINGS
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            SENDER_EMAIL = data.get("sender_email", SENDER_EMAIL)
            RECEIVER_EMAILS = data.get("receiver_emails", RECEIVER_EMAILS)
            SCHEDULE_TIMES = data.get("schedule_times", SCHEDULE_TIMES)
            LOCATION_NAME = data.get("location_name", LOCATION_NAME)
            LATITUDE = float(data.get("latitude", LATITUDE))
            LONGITUDE = float(data.get("longitude", LONGITUDE))
            TIMEZONE = data.get("timezone", TIMEZONE)
            HOURS_AHEAD = int(data.get("hours_ahead", HOURS_AHEAD))
            SEND_ON_START = bool(data.get("send_on_start", SEND_ON_START))
            if isinstance(data.get("enabled_plugins"), list):
                ENABLED_PLUGINS = [str(p) for p in data["enabled_plugins"]]
            if isinstance(data.get("plugin_settings"), dict):
                PLUGIN_SETTINGS = data["plugin_settings"]
        except (OSError, ValueError) as exc:
            print(f"  [WARN] Could not read {CONFIG_FILE}: {exc}")
    SENDER_EMAIL = os.environ.get("SENDER_EMAIL", SENDER_EMAIL).strip()
    env_rcv = os.environ.get("RECEIVER_EMAILS", "").strip()
    if env_rcv:
        RECEIVER_EMAILS = [r.strip() for r in env_rcv.split(",") if r.strip()]


def _ask(prompt: str, default: str = "") -> str:
    shown = f" [{default}]" if default else ""
    value = input(f"  {prompt}{shown}: ").strip()
    return value or default


def setup_wizard(all_plugins: Sequence[ReportPlugin]) -> None:
    global SENDER_EMAIL, RECEIVER_EMAILS, SCHEDULE_TIMES, LOCATION_NAME, LATITUDE, LONGITUDE
    global ENABLED_PLUGINS
    print("\n  First-time setup (saved to weather_agent_config.json; press Enter to keep a shown default)\n")

    while True:
        sender = _ask("Your Gmail address (sender)", "" if _bad_email(SENDER_EMAIL) else SENDER_EMAIL)
        if not _bad_email(sender):
            break
        print("    Enter a valid address, for example yourname@gmail.com")
    SENDER_EMAIL = sender

    while True:
        default_rcv = (
            ", ".join(RECEIVER_EMAILS)
            if not any(_bad_email(r) for r in RECEIVER_EMAILS)
            else sender
        )
        raw = _ask("Receiver email(s), comma separated", default_rcv)
        rcv = [r.strip() for r in raw.split(",") if r.strip()]
        if rcv and not any(_bad_email(r) for r in rcv):
            break
        print("    Enter valid address(es), for example a@gmail.com, b@gmail.com")
    RECEIVER_EMAILS = rcv

    LOCATION_NAME = _ask("Location name", LOCATION_NAME)
    while True:
        try:
            LATITUDE = float(_ask("Latitude (decimal)", str(LATITUDE)))
            LONGITUDE = float(_ask("Longitude (decimal)", str(LONGITUDE)))
            if -90 <= LATITUDE <= 90 and -180 <= LONGITUDE <= 180:
                break
        except ValueError:
            pass
        print("    Enter valid decimal coordinates, for example 11.1 and 77.35")

    avail_ids = [p.plugin_id for p in all_plugins]
    default_plugins = ",".join(ENABLED_PLUGINS if ENABLED_PLUGINS is not None else avail_ids)
    print(f"    Available plugins: {', '.join(avail_ids)}")
    raw_plugins = _ask("Enabled plugins (comma separated)", default_plugins)
    chosen = [p.strip() for p in raw_plugins.split(",") if p.strip() in avail_ids]
    ENABLED_PLUGINS = chosen or avail_ids

    with open(CONFIG_FILE, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "sender_email": SENDER_EMAIL,
                "receiver_emails": RECEIVER_EMAILS,
                "schedule_times": SCHEDULE_TIMES,
                "location_name": LOCATION_NAME,
                "latitude": LATITUDE,
                "longitude": LONGITUDE,
                "enabled_plugins": ENABLED_PLUGINS,
                "plugin_settings": PLUGIN_SETTINGS or {
                    "weather_report": {"include_air_quality": True},
                    "international_news": {"max_items": 8},
                    "indian_news": {"max_items": 8},
                },
            },
            fh,
            indent=2,
        )
    print(f"\n  Settings saved to {CONFIG_FILE}\n")


def _config_problems() -> List[str]:
    problems = []
    if not (-90 <= LATITUDE <= 90 and -180 <= LONGITUDE <= 180):
        problems.append("Latitude/longitude out of range.")
    if _bad_email(SENDER_EMAIL):
        problems.append("Sender email is missing or still a placeholder.")
    if not RECEIVER_EMAILS or any(_bad_email(r) for r in RECEIVER_EMAILS):
        problems.append("Receiver email(s) missing or still a placeholder.")
    for t in SCHEDULE_TIMES:
        try:
            h, m = map(int, t.split(":"))
            dtime(h, m)
        except ValueError:
            problems.append(f'Invalid schedule time "{t}" (use HH:MM).')
    if not SCHEDULE_TIMES:
        problems.append("No schedule times set.")
    return problems


def validate_config(all_plugins: Sequence[ReportPlugin]) -> List[dtime]:
    problems = _config_problems()
    if problems:
        if not sys.stdin.isatty():
            raise AgentError(
                "Configuration problems:\n  - "
                + "\n  - ".join(problems)
                + "\n  Run the script in a normal console once to complete the setup."
            )
        print("  Setup needed:\n    - " + "\n    - ".join(problems))
        setup_wizard(all_plugins)
        problems = _config_problems()
        if problems:
            raise AgentError("Configuration problems:\n  - " + "\n  - ".join(problems))
    return sorted({dtime(*map(int, t.split(":"))) for t in SCHEDULE_TIMES})


def next_run(after: datetime, times: list) -> datetime:
    for offset in (0, 1):
        for t in times:
            cand = datetime.combine(after.date() + timedelta(days=offset), t, tzinfo=TZ)
            if cand > after:
                return cand
    raise AgentError("Could not compute next run time.")  # pragma: no cover


def preflight(
    active_plugins: List[ReportPlugin],
    *,
    need_gmail: bool,
    need_llm: bool,
) -> Agent:
    print("\n  Pre-flight checks")
    print("  " + "-" * 64)
    gmail_pw: Optional[str] = None
    groq: Optional[GroqClient] = None

    if need_gmail:
        gmail_pw = get_secret("GMAIL_APP_PASSWORD", "Gmail App Password").replace(" ", "")
        verify_gmail(gmail_pw)
        print(f"  [OK]   Gmail authentication for {SENDER_EMAIL}")

    if need_llm:
        key = get_secret("GROQ_API_KEY", "Groq API key (Enter to skip LLM)", required=False)
        if key:
            try:
                groq = GroqClient(key)
                models = groq.health_check()
                print(f"  [OK]   Groq models working: {', '.join(models)}")
            except (AgentError, PluginError) as exc:
                groq = None
                print(f"  [WARN] Groq unavailable ({str(exc)[:100]}); direct data / rule-based mode will be used")
        else:
            print("  [WARN] No Groq key; direct RSS & rule-based guidance will be used")

    for plugin in active_plugins:
        ctx = make_context(plugin.plugin_id, groq)
        try:
            status = plugin.check(ctx)
            print(f"  [OK]   [{plugin.plugin_id}] {status}")
        except Exception as exc:
            print(f"  [WARN] [{plugin.plugin_id}] Check failed: {str(exc)[:120]}")

    print("  " + "-" * 64 + "\n")
    return Agent(gmail_pw, groq, active_plugins)


def run_scheduler(agent: Agent, times: list) -> None:
    print(f"  Location : {LOCATION_NAME} ({LATITUDE}, {LONGITUDE})")
    print(f"  Plugins  : {', '.join(p.plugin_id for p in agent.active_plugins)}")
    print(f"  Schedule : {', '.join(t.strftime('%H:%M') for t in times)} ({TIMEZONE})")
    print(f"  Receiver : {', '.join(RECEIVER_EMAILS)}")
    print("  Press Ctrl+C to stop.\n")

    if SEND_ON_START:
        log.info("Sending the first briefing immediately ...")
        agent.run_job(send=True)
        print()

    while True:
        target = next_run(now_local(), times)
        print(f"  Next run at {target.strftime('%a %d %b %Y, %H:%M:%S %Z')}")
        while True:
            remaining = (target - now_local()).total_seconds()
            if remaining <= 0:
                break
            sys.stdout.write(f"\r  Countdown: {fmt_duration(remaining)}   ")
            sys.stdout.flush()
            time.sleep(min(remaining, 1.0))
        sys.stdout.write("\r" + " " * 50 + "\r")
        late = (now_local() - target).total_seconds()
        if late > 30:
            log.warning("Trigger fired %s late (system sleep?).", fmt_duration(late))
        log.info("Scheduled trigger fired for %s", target.strftime("%H:%M"))
        agent.run_job(send=True)
        print()


def print_plugins(all_plugins: Sequence[ReportPlugin], active_ids: set) -> None:
    print("\n  Available report plugins")
    print("  " + "-" * 64)
    for p in all_plugins:
        state = "ENABLED " if p.plugin_id in active_ids else "DISABLED"
        print(f"  [{state}] {p.plugin_id:<22} (order {p.order:2d}) {p.display_name}")
        if p.description:
            print(f"             {p.description}")
    print("  " + "-" * 64 + "\n")


def main() -> int:
    global TZ
    parser = argparse.ArgumentParser(description="Daily Briefing Agent: plugin-based Weather + News + Gmail")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="run pre-flight checks only")
    mode.add_argument("--preview", action="store_true", help="build the email and save briefing_preview.html")
    mode.add_argument("--now", action="store_true", help="send one email immediately and exit")
    mode.add_argument("--setup", action="store_true", help="re-run the console setup wizard")
    mode.add_argument("--list-plugins", action="store_true", help="list available report plugins")
    parser.add_argument(
        "--plugins",
        type=str,
        default=None,
        help="comma-separated plugin IDs to run for this invocation",
    )
    args = parser.parse_args()
    load_saved_config()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    print("\n  ================================================================")
    print("   DAILY BRIEFING AGENT  |  Plugins: Weather + World & India News")
    print("  ================================================================")

    try:
        if ZoneInfo is None:
            raise AgentError("Python 3.9+ is required (zoneinfo).")
        try:
            TZ = ZoneInfo(TIMEZONE)
        except Exception:
            raise AgentError(f'Timezone "{TIMEZONE}" not found. On Windows run: pip install tzdata')

        all_plugins = discover_plugins()
        override = [p.strip() for p in args.plugins.split(",") if p.strip()] if args.plugins else None
        active_plugins = select_plugins(all_plugins, override)

        if args.list_plugins:
            print_plugins(all_plugins, {p.plugin_id for p in active_plugins})
            return 0

        if args.setup:
            setup_wizard(all_plugins)
            return 0

        if not active_plugins:
            raise AgentError("No plugins selected. Run --list-plugins to see available plugins.")

        if args.preview:
            agent = preflight(active_plugins, need_gmail=False, need_llm=True)
            return 0 if agent.run_job(send=False) else 1

        times = validate_config(all_plugins)
        agent = preflight(active_plugins, need_gmail=True, need_llm=True)
        if args.check:
            print("  All checks completed.\n")
            return 0
        if args.now:
            return 0 if agent.run_job(send=True) else 1
        run_scheduler(agent, times)
    except AgentError as exc:
        print(f"\n  [ERROR] {exc}\n")
        return 1
    except KeyboardInterrupt:
        print("\n\n  Stopped by user.\n")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
