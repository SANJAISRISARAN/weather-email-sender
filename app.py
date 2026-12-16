#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Weather Agent - console application (single file, standard library only)

Flow
----
1. Pre-flight checks : config, Gmail login (SMTP), Groq model health check, Open-Meteo
2. Scheduler         : waits (with live countdown) and triggers precisely at SCHEDULE_TIMES
3. Each trigger      : Open-Meteo (no API key) -> structured data -> Groq LLM travel advice
                       -> professional HTML + plain-text email -> Gmail SMTP

Usage
-----
    python weather_agent.py             # start the scheduler (keep the console open)
    python weather_agent.py --check     # run pre-flight checks only
    python weather_agent.py --preview   # build the email, save weather_preview.html, do not send
    python weather_agent.py --now       # fetch, generate and send one email right now, then exit

Secrets (environment variables; if missing you are prompted in the console)
---------------------------------------------------------------------------
    GROQ_API_KEY         your Groq API key
    GMAIL_APP_PASSWORD   16-character Google App Password for SENDER_EMAIL
                         (Google Account > Security > 2-Step Verification > App passwords)

Python 3.9+ required. On Windows, if the timezone is not found: pip install tzdata
"""

from __future__ import annotations

import argparse
import getpass
import html
import json
import logging
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, time as dtime, timedelta
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from typing import Any, Dict, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

# =============================================================================
# USER CONFIGURATION  (edit this block)
# =============================================================================

# Exact place the weather is fetched for (decimal degrees).
LOCATION_NAME = "Tirupur, Tamil Nadu"
LATITUDE =  11.1
LONGITUDE = 77.35
TIMEZONE = "Asia/Kolkata"

# Daily trigger times, 24-hour "HH:MM" in TIMEZONE. Add as many as you need.
SCHEDULE_TIMES = ["07:00"]

# Gmail account used to send (the password comes from GMAIL_APP_PASSWORD).
SENDER_EMAIL = "your.address@gmail.com"
SENDER_NAME = "Weather Agent"

# Receiver(s).
RECEIVER_EMAILS = ["receiver@example.com"]

# Groq models in order of preference. The agent lists the models your key can
# access, test-calls them, and uses the first that actually works.
GROQ_MODEL_PREFERENCE = [
    "llama-3.3-70b-versatile",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "qwen/qwen3-32b",
    "llama-3.1-8b-instant",
]
MAX_WORKING_MODELS = 3          # stop health-checking after this many working models
SEND_ON_START = True            # send one email immediately when the app starts, then follow the schedule
HOURS_AHEAD = 12                # forecast window used for advice and the hourly table

# =============================================================================
# INTERNAL CONSTANTS
# =============================================================================

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_AQI_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
GROQ_BASE = "https://api.groq.com/openai/v1"
GMAIL_HOST = "smtp.gmail.com"
USER_AGENT = "WeatherAgent/1.0 (+python-urllib)"
NON_CHAT_HINTS = ("whisper", "tts", "guard", "embed", "orpheus", "playai", "safeguard", "compound")
PREVIEW_FILE = "weather_preview.html"

WMO = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Rime fog", 51: "Light drizzle", 53: "Moderate drizzle",
    55: "Dense drizzle", 56: "Light freezing drizzle", 57: "Freezing drizzle",
    61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
    66: "Light freezing rain", 67: "Freezing rain", 71: "Slight snow",
    73: "Moderate snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Slight rain showers", 81: "Moderate rain showers", 82: "Violent rain showers",
    85: "Slight snow showers", 86: "Heavy snow showers", 95: "Thunderstorm",
    96: "Thunderstorm with slight hail", 99: "Thunderstorm with heavy hail",
}
THUNDER_CODES = {95, 96, 99}

log = logging.getLogger("weather-agent")
TZ: Any = None  # set in main()


class AgentError(Exception):
    """Any recoverable failure inside the agent."""


# =============================================================================
# SMALL UTILITIES
# =============================================================================

def now_local() -> datetime:
    return datetime.now(TZ)


def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]")


def clean_text(value: Any) -> str:
    """Strip emojis and collapse whitespace (the mail must be plain and professional)."""
    return re.sub(r"\s+", " ", _EMOJI_RE.sub("", str(value))).strip()


def fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    parts = ([f"{d}d"] if d else []) + [f"{h:02d}h", f"{m:02d}m", f"{s:02d}s"]
    return " ".join(parts)


def compass(deg: Optional[float]) -> str:
    if deg is None:
        return "-"
    names = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
             "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return names[int((deg % 360) / 22.5 + 0.5) % 16]


def num(value: Any, digits: int = 0, unit: str = "") -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value):.{digits}f}{unit}"
    except (TypeError, ValueError):
        return "-"


def aqi_label(aqi: Optional[float]) -> str:
    if aqi is None:
        return "Not available"
    for limit, label in ((50, "Good"), (100, "Moderate"), (150, "Unhealthy for sensitive groups"),
                         (200, "Unhealthy"), (300, "Very unhealthy")):
        if aqi <= limit:
            return label
    return "Hazardous"


def get_secret(env_name: str, prompt: str, required: bool = True) -> str:
    value = os.environ.get(env_name, "").strip()
    if value:
        return value
    if sys.stdin.isatty():
        value = getpass.getpass(f"  {prompt}: ").strip()
    if not value and required:
        raise AgentError(f"{env_name} is not set. Export it as an environment variable and retry.")
    return value


# =============================================================================
# HTTP HELPER
# =============================================================================

def http_json(method: str, url: str, *, params: Optional[dict] = None,
              headers: Optional[dict] = None, body: Optional[dict] = None,
              timeout: int = 30, retries: int = 3) -> Any:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})

    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(2 ** attempt)
                continue
            raise AgentError(f"HTTP {exc.code} from {urllib.parse.urlparse(url).netloc}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as exc:
            if attempt < retries:
                time.sleep(2 ** attempt)
                continue
            raise AgentError(f"Network/parse error for {urllib.parse.urlparse(url).netloc}: {exc}") from None
    raise AgentError("Unreachable")  # pragma: no cover


# =============================================================================
# WEATHER (Open-Meteo, no API key)
# =============================================================================

def fetch_weather() -> Dict[str, Any]:
    params = {
        "latitude": LATITUDE,
        "longitude": LONGITUDE,
        "timezone": TIMEZONE,
        "forecast_days": 2,
        "temperature_unit": "celsius",
        "wind_speed_unit": "kmh",
        "precipitation_unit": "mm",
        "current": ("temperature_2m,apparent_temperature,relative_humidity_2m,precipitation,"
                    "weather_code,cloud_cover,pressure_msl,wind_speed_10m,wind_direction_10m,"
                    "wind_gusts_10m,is_day"),
        "hourly": ("temperature_2m,apparent_temperature,precipitation_probability,precipitation,"
                   "weather_code,wind_speed_10m,uv_index"),
        "daily": ("weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,"
                  "precipitation_probability_max,wind_speed_10m_max,uv_index_max,sunrise,sunset"),
    }
    raw = http_json("GET", OPEN_METEO_URL, params=params)
    if not all(k in raw for k in ("current", "hourly", "daily")):
        raise AgentError("Open-Meteo returned an incomplete response.")

    cur, hr, dy = raw["current"], raw["hourly"], raw["daily"]
    times: List[str] = hr["time"]
    hour_key = cur["time"][:13] + ":00"
    start = times.index(hour_key) if hour_key in times else 0
    end = min(start + HOURS_AHEAD, len(times))

    hours = []
    for i in range(start, end):
        hours.append({
            "time": times[i][11:16],
            "condition": WMO.get(hr["weather_code"][i], "Unknown"),
            "code": hr["weather_code"][i],
            "temp_c": hr["temperature_2m"][i],
            "feels_c": hr["apparent_temperature"][i],
            "rain_prob_pct": hr["precipitation_probability"][i],
            "rain_mm": hr["precipitation"][i],
            "wind_kmh": hr["wind_speed_10m"][i],
            "uv": hr["uv_index"][i],
        })

    snap: Dict[str, Any] = {
        "location": LOCATION_NAME,
        "latitude": LATITUDE,
        "longitude": LONGITUDE,
        "timezone": TIMEZONE,
        "generated_at": now_local().strftime("%d %b %Y, %H:%M %Z"),
        "date": now_local().strftime("%A, %d %B %Y"),
        "current": {
            "observed_at": cur["time"].replace("T", " "),
            "condition": WMO.get(cur["weather_code"], "Unknown"),
            "code": cur["weather_code"],
            "temp_c": cur["temperature_2m"],
            "feels_c": cur["apparent_temperature"],
            "humidity_pct": cur["relative_humidity_2m"],
            "precip_mm": cur["precipitation"],
            "cloud_pct": cur["cloud_cover"],
            "pressure_hpa": cur["pressure_msl"],
            "wind_kmh": cur["wind_speed_10m"],
            "wind_dir": compass(cur["wind_direction_10m"]),
            "gust_kmh": cur["wind_gusts_10m"],
            "is_day": bool(cur["is_day"]),
        },
        "today": {
            "condition": WMO.get(dy["weather_code"][0], "Unknown"),
            "temp_max_c": dy["temperature_2m_max"][0],
            "temp_min_c": dy["temperature_2m_min"][0],
            "rain_sum_mm": dy["precipitation_sum"][0],
            "rain_prob_max_pct": dy["precipitation_probability_max"][0],
            "wind_max_kmh": dy["wind_speed_10m_max"][0],
            "uv_max": dy["uv_index_max"][0],
            "sunrise": dy["sunrise"][0][11:16],
            "sunset": dy["sunset"][0][11:16],
        },
        "next_hours": hours,
        "air_quality": None,
    }

    # Air quality is optional: failure must never block the briefing.
    try:
        aq = http_json("GET", OPEN_METEO_AQI_URL, retries=2, params={
            "latitude": LATITUDE, "longitude": LONGITUDE, "timezone": TIMEZONE,
            "current": "us_aqi,pm2_5,pm10"})
        c = aq.get("current", {})
        if c.get("us_aqi") is not None:
            snap["air_quality"] = {"us_aqi": c["us_aqi"], "pm2_5": c.get("pm2_5"),
                                   "pm10": c.get("pm10"), "category": aqi_label(c["us_aqi"])}
    except AgentError as exc:
        log.warning("Air quality unavailable: %s", exc)

    return snap


def compute_signals(snap: Dict[str, Any]) -> Dict[str, Any]:
    hrs = snap["next_hours"]
    probs = [h["rain_prob_pct"] or 0 for h in hrs]
    best, best_score = None, 1e9
    for h in hrs:
        score = (h["rain_prob_pct"] or 0) + (h["wind_kmh"] or 0) / 2 + abs((h["feels_c"] or 24) - 24) * 2
        if score < best_score:
            best, best_score = h["time"], score
    aq = snap.get("air_quality")
    return {
        "max_rain_prob_pct": max(probs) if probs else 0,
        "total_rain_mm": round(sum(h["rain_mm"] or 0 for h in hrs), 1),
        "max_wind_kmh": max((h["wind_kmh"] or 0) for h in hrs) if hrs else 0,
        "max_feels_c": max((h["feels_c"] or 0) for h in hrs) if hrs else 0,
        "min_feels_c": min((h["feels_c"] or 0) for h in hrs) if hrs else 0,
        "thunderstorm": any(h["code"] in THUNDER_CODES for h in hrs),
        "uv_max_today": snap["today"]["uv_max"] or 0,
        "us_aqi": aq["us_aqi"] if aq else None,
        "most_comfortable_hour": best,
    }


# =============================================================================
# ADVICE: rule-based fallback + Groq LLM
# =============================================================================

def rule_based_advice(snap: Dict[str, Any], sig: Dict[str, Any]) -> Dict[str, Any]:
    prob, mm, wind = sig["max_rain_prob_pct"], sig["total_rain_mm"], sig["max_wind_kmh"]
    storm, uv, aqi = sig["thunderstorm"], sig["uv_max_today"], sig["us_aqi"]
    feels_hi, feels_lo = sig["max_feels_c"], sig["min_feels_c"]
    cur = snap["current"]

    umbrella_needed = prob >= 40 or mm >= 0.5 or storm
    umbrella_reason = (f"Rain probability reaches {prob:.0f}% with about {mm:.1f} mm expected in the next "
                       f"{HOURS_AHEAD} hours." if umbrella_needed else
                       f"Rain probability stays at or below {prob:.0f}% over the next {HOURS_AHEAD} hours.")

    if storm or wind >= 35 or prob >= 60 or mm >= 5:
        transport, t_reason = "car", "Wet or unstable conditions make a two-wheeler less safe."
    elif prob >= 30 or wind >= 25 or feels_hi >= 36 or (aqi is not None and aqi > 150):
        transport, t_reason = "car or public transport", "Conditions are acceptable but not ideal for a bike."
    else:
        transport, t_reason = "bike", "Dry, calm and moderate conditions suit a bike or walking."

    if feels_hi >= 33:
        clothing = "Light, breathable cotton clothing; carry water and sunglasses."
    elif feels_lo <= 15:
        clothing = "Wear a light jacket or layers; mornings and evenings will feel cool."
    else:
        clothing = "Light, comfortable clothing suits the day."

    health: List[str] = []
    if uv >= 6:
        health.append(f"UV index peaks at {uv:.0f}; use sunscreen and limit direct sun around midday.")
    if aqi is not None and aqi > 100:
        health.append(f"Air quality is {aqi_label(aqi).lower()} (US AQI {aqi:.0f}); consider a mask outdoors.")
    if feels_hi >= 35:
        health.append("High heat is expected; stay hydrated and avoid strenuous activity at midday.")
    if storm:
        health.append("Thunderstorms are possible; avoid open areas and tall isolated structures.")
    if not health:
        health.append("No significant health or safety concerns in the forecast.")

    tips = []
    if umbrella_needed:
        tips.append("Allow extra travel time if you plan to move during the rain window.")
    tips.append(f"Sunset is at {snap['today']['sunset']}; plan evening travel accordingly.")
    if wind >= 25:
        tips.append(f"Gusty winds up to {wind:.0f} km/h are possible; secure loose items.")

    return {
        "headline": f"{cur['condition']} at {num(cur['temp_c'], 1)} C, feels like {num(cur['feels_c'], 1)} C.",
        "summary": (f"Expect {snap['today']['condition'].lower()} today with a high of "
                    f"{num(snap['today']['temp_max_c'])} C and a low of {num(snap['today']['temp_min_c'])} C. "
                    f"Rain chance peaks at {prob:.0f}% in the next {HOURS_AHEAD} hours."),
        "umbrella": {"needed": umbrella_needed, "reason": umbrella_reason},
        "transport": {"recommended": transport, "reason": t_reason},
        "clothing": clothing,
        "health_safety": health,
        "best_time_to_travel": (f"Around {sig['most_comfortable_hour']} offers the most comfortable "
                                f"combination of temperature, wind and rain risk."
                                if sig["most_comfortable_hour"] else "No clear best window."),
        "tips": tips,
    }


def _extract_json(text: str) -> Dict[str, Any]:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise AgentError("LLM response contained no JSON object.")
    return json.loads(text[start:end + 1])


def _as_list(value: Any, limit: int = 4) -> List[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [clean_text(v) for v in value if clean_text(v)][:limit]


def normalise_advice(llm: Dict[str, Any], fallback: Dict[str, Any]) -> Dict[str, Any]:
    """Merge LLM output over the rule-based fallback so every field is always valid."""
    out = dict(fallback)
    for key in ("headline", "summary", "clothing", "best_time_to_travel"):
        if clean_text(llm.get(key, "")):
            out[key] = clean_text(llm[key])
    umb = llm.get("umbrella")
    if isinstance(umb, dict) and isinstance(umb.get("needed"), bool) and clean_text(umb.get("reason", "")):
        out["umbrella"] = {"needed": umb["needed"], "reason": clean_text(umb["reason"])}
    tr = llm.get("transport")
    if isinstance(tr, dict) and clean_text(tr.get("recommended", "")) and clean_text(tr.get("reason", "")):
        out["transport"] = {"recommended": clean_text(tr["recommended"]), "reason": clean_text(tr["reason"])}
    for key in ("health_safety", "tips"):
        items = _as_list(llm.get(key))
        if items:
            out[key] = items
    return out


class GroqClient:
    def __init__(self, api_key: str):
        self.key = api_key
        self.working_models: List[str] = []

    def _chat(self, model: str, messages: list, max_tokens: int,
              json_mode: bool = False, retries: int = 2) -> str:
        body: Dict[str, Any] = {"model": model, "messages": messages,
                                "temperature": 0.2, "max_tokens": max_tokens}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        res = http_json("POST", f"{GROQ_BASE}/chat/completions", body=body, retries=retries,
                        headers={"Authorization": f"Bearer {self.key}"}, timeout=60)
        return res["choices"][0]["message"].get("content") or ""

    def list_models(self) -> List[str]:
        res = http_json("GET", f"{GROQ_BASE}/models", retries=2,
                        headers={"Authorization": f"Bearer {self.key}"})
        ids = [m["id"] for m in res.get("data", []) if m.get("active", True)]
        return [i for i in ids if not any(h in i.lower() for h in NON_CHAT_HINTS)]

    def health_check(self) -> List[str]:
        """List available models, test-call them in preference order, keep those that work."""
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
            except AgentError as exc:
                log.warning("  Model check  %-45s FAILED (%s)", model, str(exc)[:90])
        self.working_models = working
        if not working:
            raise AgentError("No Groq model passed the health check.")
        return working

    def advise(self, snap: Dict[str, Any], sig: Dict[str, Any],
               fallback: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
        system = (
            "You are a careful weather and travel advisor writing for a professional daily briefing. "
            "Use ONLY the data provided; never invent numbers. Plain professional English, no emojis, "
            "no markdown. Respond with a single JSON object with exactly these keys: "
            '"headline" (one sentence), "summary" (2-3 sentences), '
            '"umbrella" ({"needed": true|false, "reason": string}), '
            '"transport" ({"recommended": "car"|"bike"|"public transport"|"walk"|"any", "reason": string}), '
            '"clothing" (one sentence), "health_safety" (2-4 short strings covering UV, heat, air quality, '
            'storms as relevant), "best_time_to_travel" (one sentence naming a time window), '
            '"tips" (2-4 short practical strings). '
            "Units: Celsius, km/h, mm, hPa. Times are local."
        )
        user = json.dumps({"weather": snap, "derived_signals": sig}, separators=(",", ":"))
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]

        for model in self.working_models:
            for json_mode in (True, False):
                try:
                    text = self._chat(model, messages, max_tokens=1400, json_mode=json_mode)
                    return normalise_advice(_extract_json(text), fallback), model
                except (AgentError, json.JSONDecodeError, KeyError, ValueError) as exc:
                    log.warning("Advice via %s (json_mode=%s) failed: %s", model, json_mode, str(exc)[:120])
        raise AgentError("All Groq models failed to produce valid advice.")


# =============================================================================
# EMAIL TEMPLATE (table based, muted palette, no emojis)
# =============================================================================

C_BG, C_CARD, C_TEXT, C_MUTED = "#eef1f4", "#fafbfc", "#3b4a59", "#7a8896"
C_HEAD, C_HEAD_TXT, C_BORDER, C_ROW = "#5f7386", "#f5f7f9", "#d9dfe5", "#f0f3f6"
FONT = "Segoe UI, Helvetica, Arial, sans-serif"


def _table(headers: Optional[List[str]], rows: List[List[Any]], bold_first: bool = False) -> str:
    out = [f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
           f'style="border-collapse:collapse;border:1px solid {C_BORDER};background:{C_CARD};">']
    if headers:
        out.append("<tr>" + "".join(
            f'<th align="left" style="padding:8px 10px;background:{C_ROW};color:{C_TEXT};font-size:12px;'
            f'font-weight:bold;border-bottom:1px solid {C_BORDER};">{esc(h)}</th>' for h in headers) + "</tr>")
    for row in rows:
        cells = []
        for i, cell in enumerate(row):
            style = (f"padding:8px 10px;border-bottom:1px solid {C_BORDER};font-size:13px;"
                     f"color:{C_TEXT};line-height:1.45;")
            if bold_first and i == 0:
                style += f"font-weight:bold;width:32%;background:{C_ROW};"
            cells.append(f'<td valign="top" style="{style}">{esc(cell)}</td>')
        out.append("<tr>" + "".join(cells) + "</tr>")
    out.append("</table>")
    return "".join(out)


def _section(title: str, inner: str) -> str:
    return (f'<tr><td style="padding:20px 28px 0 28px;">'
            f'<div style="font-size:12px;font-weight:bold;letter-spacing:0.8px;text-transform:uppercase;'
            f'color:{C_HEAD};padding-bottom:8px;">{esc(title)}</div>{inner}</td></tr>')


def build_email(snap: Dict[str, Any], advice: Dict[str, Any], model_used: str) -> Tuple[str, str, str]:
    cur, today, aq = snap["current"], snap["today"], snap["air_quality"]
    subject = f"Weather Briefing | {snap['location']} | {now_local().strftime('%d %b %Y')}"

    current_rows = [
        ["Condition", cur["condition"]],
        ["Temperature", f"{num(cur['temp_c'], 1)} C (feels like {num(cur['feels_c'], 1)} C)"],
        ["Humidity", num(cur["humidity_pct"], 0, "%")],
        ["Wind", f"{num(cur['wind_kmh'], 0)} km/h {cur['wind_dir']} (gusts {num(cur['gust_kmh'], 0)} km/h)"],
        ["Cloud cover", num(cur["cloud_pct"], 0, "%")],
        ["Pressure", num(cur["pressure_hpa"], 0, " hPa")],
        ["Precipitation now", num(cur["precip_mm"], 1, " mm")],
    ]
    if aq:
        current_rows.append(["Air quality", f"US AQI {num(aq['us_aqi'])} ({aq['category']}), "
                                            f"PM2.5 {num(aq['pm2_5'], 1)} ug/m3"])

    today_rows = [
        ["Outlook", today["condition"]],
        ["High / Low", f"{num(today['temp_max_c'])} C / {num(today['temp_min_c'])} C"],
        ["Rain chance (peak)", num(today["rain_prob_max_pct"], 0, "%")],
        ["Rain total", num(today["rain_sum_mm"], 1, " mm")],
        ["Max wind", num(today["wind_max_kmh"], 0, " km/h")],
        ["UV index (peak)", num(today["uv_max"], 0)],
        ["Sunrise / Sunset", f"{today['sunrise']} / {today['sunset']}"],
    ]

    guidance_rows = [
        ["Umbrella", ("Carry one. " if advice["umbrella"]["needed"] else "Not required. ")
         + advice["umbrella"]["reason"]],
        ["Recommended transport", f"{advice['transport']['recommended'].capitalize()}. "
                                  f"{advice['transport']['reason']}"],
        ["Clothing", advice["clothing"]],
        ["Best time to travel", advice["best_time_to_travel"]],
    ]

    hourly_rows = [[h["time"], h["condition"], f"{num(h['temp_c'], 1)} C",
                    num(h["rain_prob_pct"], 0, "%"), num(h["rain_mm"], 1, " mm"),
                    num(h["wind_kmh"], 0, " km/h")] for h in snap["next_hours"][::2]]

    bullets = lambda items: _table(None, [[f"{i + 1}.", t] for i, t in enumerate(items)])

    body = "".join([
        _section("Summary", f'<div style="font-size:14px;line-height:1.6;color:{C_TEXT};">'
                            f'{esc(advice["summary"])}</div>'),
        _section("Travel guidance", _table(None, guidance_rows, bold_first=True)),
        _section("Current conditions", _table(None, current_rows, bold_first=True)),
        _section(f"Next {HOURS_AHEAD} hours (2-hour steps)",
                 _table(["Time", "Condition", "Temp", "Rain chance", "Rain", "Wind"], hourly_rows)),
        _section("Today at a glance", _table(None, today_rows, bold_first=True)),
        _section("Health and safety", bullets(advice["health_safety"])),
        _section("Practical notes", bullets(advice["tips"])),
    ])

    html_doc = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(subject)}</title></head>
<body style="margin:0;padding:0;background:{C_BG};font-family:{FONT};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{C_BG};">
<tr><td align="center" style="padding:24px 12px;">
<table role="presentation" width="640" cellpadding="0" cellspacing="0"
 style="max-width:640px;width:100%;background:{C_CARD};border:1px solid {C_BORDER};">
<tr><td style="background:{C_HEAD};padding:22px 28px;">
<div style="font-size:12px;letter-spacing:1px;text-transform:uppercase;color:{C_HEAD_TXT};">Daily weather briefing</div>
<div style="font-size:21px;font-weight:bold;color:{C_HEAD_TXT};padding-top:4px;">{esc(snap['location'])}</div>
<div style="font-size:12px;color:{C_HEAD_TXT};padding-top:4px;">{esc(snap['date'])} &nbsp;|&nbsp; Issued {esc(snap['generated_at'])}</div>
</td></tr>
<tr><td style="padding:20px 28px 0 28px;">
<div style="font-size:16px;font-weight:bold;color:{C_TEXT};">{esc(advice['headline'])}</div></td></tr>
{body}
<tr><td style="padding:24px 28px;">
<div style="border-top:1px solid {C_BORDER};padding-top:12px;font-size:11px;line-height:1.5;color:{C_MUTED};">
Coordinates {snap['latitude']:.4f}, {snap['longitude']:.4f} ({esc(snap['timezone'])}). Data: Open-Meteo.
Guidance: {esc(model_used)}. This is an automated forecast summary; verify critical plans with local authorities.
</div></td></tr>
</table></td></tr></table></body></html>"""

    # Plain-text alternative
    lines = [subject, "", advice["headline"], "", advice["summary"], "", "TRAVEL GUIDANCE"]
    lines += [f"  {k}: {v}" for k, v in guidance_rows]
    lines += ["", "CURRENT CONDITIONS"] + [f"  {k}: {v}" for k, v in current_rows]
    lines += ["", f"NEXT {HOURS_AHEAD} HOURS"]
    lines += [f"  {r[0]}  {r[1]:<22} {r[2]:>8}  rain {r[3]:>4} ({r[4]})  wind {r[5]}" for r in hourly_rows]
    lines += ["", "TODAY"] + [f"  {k}: {v}" for k, v in today_rows]
    lines += ["", "HEALTH AND SAFETY"] + [f"  - {t}" for t in advice["health_safety"]]
    lines += ["", "PRACTICAL NOTES"] + [f"  - {t}" for t in advice["tips"]]
    lines += ["", f"Data: Open-Meteo | Guidance: {model_used}"]
    return subject, "\n".join(lines), html_doc


# =============================================================================
# GMAIL (SMTP + App Password authentication)
# =============================================================================

def gmail_connect(password: str) -> smtplib.SMTP:
    """Open an authenticated Gmail SMTP session. Tries SSL/465, then STARTTLS/587."""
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
                f"Also confirm SENDER_EMAIL ({SENDER_EMAIL}) is the same account.") from None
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
# JOB, PRE-FLIGHT, SCHEDULER
# =============================================================================

class Agent:
    def __init__(self, gmail_password: Optional[str], groq: Optional[GroqClient]):
        self.gmail_password = gmail_password
        self.groq = groq

    def build(self) -> Tuple[str, str, str]:
        log.info("Fetching weather from Open-Meteo ...")
        snap = fetch_weather()
        sig = compute_signals(snap)
        fallback = rule_based_advice(snap, sig)
        advice, source = fallback, "Rule-based engine (LLM unavailable)"

        if self.groq and self.groq.working_models:
            try:
                log.info("Requesting travel guidance from Groq ...")
                advice, model = self.groq.advise(snap, sig, fallback)
                source = f"Groq / {model}"
            except AgentError as exc:
                log.warning("LLM guidance failed, using rule-based guidance: %s", exc)
        return build_email(snap, advice, source)

    def run_job(self, send: bool = True) -> bool:
        try:
            subject, text, html_doc = self.build()
            if not send:
                with open(PREVIEW_FILE, "w", encoding="utf-8") as fh:
                    fh.write(html_doc)
                log.info("Preview saved to %s", os.path.abspath(PREVIEW_FILE))
                return True
            assert self.gmail_password
            send_email(self.gmail_password, subject, text, html_doc)
            log.info("Email sent to %s", ", ".join(RECEIVER_EMAILS))
            return True
        except AgentError as exc:
            log.error("Job failed: %s", exc)
        except Exception:  # keep the scheduler alive no matter what
            log.exception("Unexpected error during job")
        return False


CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "weather_agent_config.json")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _bad_email(addr: str) -> bool:
    return (not _EMAIL_RE.match(addr or "")) or addr.startswith("your.address") or addr.endswith("@example.com")


def load_saved_config() -> None:
    """Override the defaults above with values saved by the setup wizard / environment."""
    global SENDER_EMAIL, RECEIVER_EMAILS, SCHEDULE_TIMES, LOCATION_NAME, LATITUDE, LONGITUDE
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


def setup_wizard() -> None:
    """Ask for the settings in the console and save them, so no code editing is needed."""
    global SENDER_EMAIL, RECEIVER_EMAILS, SCHEDULE_TIMES, LOCATION_NAME, LATITUDE, LONGITUDE
    print("\n  First-time setup (saved to weather_agent_config.json; press Enter to keep a shown default)\n")

    while True:
        sender = _ask("Your Gmail address (sender)", "" if _bad_email(SENDER_EMAIL) else SENDER_EMAIL)
        if not _bad_email(sender):
            break
        print("    Enter a valid address, for example yourname@gmail.com")
    SENDER_EMAIL = sender

    while True:
        default_rcv = ", ".join(RECEIVER_EMAILS) if not any(_bad_email(r) for r in RECEIVER_EMAILS) else sender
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
        print("    Enter valid decimal coordinates, for example 11.0168 and 76.9558")

    with open(CONFIG_FILE, "w", encoding="utf-8") as fh:
        json.dump({"sender_email": SENDER_EMAIL, "receiver_emails": RECEIVER_EMAILS,
                   "schedule_times": SCHEDULE_TIMES, "location_name": LOCATION_NAME,
                   "latitude": LATITUDE, "longitude": LONGITUDE}, fh, indent=2)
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


def validate_config() -> List[dtime]:
    problems = _config_problems()
    if problems:
        if not sys.stdin.isatty():
            raise AgentError("Configuration problems:\n  - " + "\n  - ".join(problems)
                             + "\n  Run the script in a normal console once to complete the setup.")
        print("  Setup needed:\n    - " + "\n    - ".join(problems))
        setup_wizard()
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


def preflight(need_gmail: bool, need_llm: bool) -> Agent:
    print("\n  Pre-flight checks")
    print("  " + "-" * 60)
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
            except AgentError as exc:
                groq = None
                print(f"  [WARN] Groq unavailable ({str(exc)[:100]}); rule-based guidance will be used")
        else:
            print("  [WARN] No Groq key; rule-based guidance will be used")

    snap = fetch_weather()
    print(f"  [OK]   Open-Meteo reachable: {snap['current']['condition']}, "
          f"{num(snap['current']['temp_c'], 1)} C at {LOCATION_NAME}")
    print("  " + "-" * 60 + "\n")
    return Agent(gmail_pw, groq)


def run_scheduler(agent: Agent, times: list) -> None:
    print(f"  Location : {LOCATION_NAME} ({LATITUDE}, {LONGITUDE})")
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


def main() -> int:
    global TZ
    parser = argparse.ArgumentParser(description="Weather Agent: Open-Meteo + Groq + Gmail")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="run pre-flight checks only")
    mode.add_argument("--preview", action="store_true", help=f"build the email and save {PREVIEW_FILE}")
    mode.add_argument("--now", action="store_true", help="send one email immediately and exit")
    mode.add_argument("--setup", action="store_true", help="re-run the console setup wizard")
    args = parser.parse_args()
    parser.set_defaults()
    load_saved_config()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-7s | %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    print("\n  ============================================================")
    print("   WEATHER AGENT  |  Open-Meteo + Groq + Gmail")
    print("  ============================================================")

    try:
        if ZoneInfo is None:
            raise AgentError("Python 3.9+ is required (zoneinfo).")
        try:
            TZ = ZoneInfo(TIMEZONE)
        except Exception:
            raise AgentError(f'Timezone "{TIMEZONE}" not found. On Windows run: pip install tzdata')

        if args.preview:
            agent = preflight(need_gmail=False, need_llm=True)
            agent.run_job(send=False)
            return 0

        if args.setup:
            setup_wizard()
            return 0
        times = validate_config()
        agent = preflight(need_gmail=True, need_llm=True)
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