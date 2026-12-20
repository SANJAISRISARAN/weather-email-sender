#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Weather Report plugin (Open-Meteo + optional Air Quality + Groq / rule-based advice).
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Tuple

from .base import (
    C_TEXT,
    PluginContext,
    PluginError,
    PluginReport,
    ReportPlugin,
    aqi_label,
    clean_text,
    compass,
    email_plugin_banner,
    email_section,
    email_table,
    esc,
    http_json,
    num,
)

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_AQI_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"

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


def fetch_weather(ctx: PluginContext, include_aqi: bool = True) -> Dict[str, Any]:
    params = {
        "latitude": ctx.latitude,
        "longitude": ctx.longitude,
        "timezone": ctx.timezone_name,
        "forecast_days": 2,
        "temperature_unit": "celsius",
        "wind_speed_unit": "kmh",
        "precipitation_unit": "mm",
        "current": (
            "temperature_2m,apparent_temperature,relative_humidity_2m,precipitation,"
            "weather_code,cloud_cover,pressure_msl,wind_speed_10m,wind_direction_10m,"
            "wind_gusts_10m,is_day"
        ),
        "hourly": (
            "temperature_2m,apparent_temperature,precipitation_probability,precipitation,"
            "weather_code,wind_speed_10m,uv_index"
        ),
        "daily": (
            "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,"
            "precipitation_probability_max,wind_speed_10m_max,uv_index_max,sunrise,sunset"
        ),
    }
    raw = http_json("GET", OPEN_METEO_URL, params=params)
    if not all(k in raw for k in ("current", "hourly", "daily")):
        raise PluginError("Open-Meteo returned an incomplete response.")

    cur, hr, dy = raw["current"], raw["hourly"], raw["daily"]
    times: List[str] = hr["time"]
    hour_key = cur["time"][:13] + ":00"
    start = times.index(hour_key) if hour_key in times else 0
    end = min(start + ctx.hours_ahead, len(times))

    hours = []
    for i in range(start, end):
        hours.append(
            {
                "time": times[i][11:16],
                "condition": WMO.get(hr["weather_code"][i], "Unknown"),
                "code": hr["weather_code"][i],
                "temp_c": hr["temperature_2m"][i],
                "feels_c": hr["apparent_temperature"][i],
                "rain_prob_pct": hr["precipitation_probability"][i],
                "rain_mm": hr["precipitation"][i],
                "wind_kmh": hr["wind_speed_10m"][i],
                "uv": hr["uv_index"][i],
            }
        )

    snap: Dict[str, Any] = {
        "location": ctx.location_name,
        "latitude": ctx.latitude,
        "longitude": ctx.longitude,
        "timezone": ctx.timezone_name,
        "generated_at": ctx.now.strftime("%d %b %Y, %H:%M %Z"),
        "date": ctx.now.strftime("%A, %d %B %Y"),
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

    if include_aqi:
        try:
            aq = http_json(
                "GET",
                OPEN_METEO_AQI_URL,
                retries=2,
                params={
                    "latitude": ctx.latitude,
                    "longitude": ctx.longitude,
                    "timezone": ctx.timezone_name,
                    "current": "us_aqi,pm2_5,pm10",
                },
            )
            c = aq.get("current", {})
            if c.get("us_aqi") is not None:
                snap["air_quality"] = {
                    "us_aqi": c["us_aqi"],
                    "pm2_5": c.get("pm2_5"),
                    "pm10": c.get("pm10"),
                    "category": aqi_label(c["us_aqi"]),
                }
        except PluginError as exc:
            ctx.logger.warning("Air quality unavailable: %s", exc)

    return snap


def compute_signals(snap: Dict[str, Any]) -> Dict[str, Any]:
    hrs = snap["next_hours"]
    probs = [h["rain_prob_pct"] or 0 for h in hrs]
    best, best_score = None, 1e9
    for h in hrs:
        score = (
            (h["rain_prob_pct"] or 0)
            + (h["wind_kmh"] or 0) / 2
            + abs((h["feels_c"] or 24) - 24) * 2
        )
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


def rule_based_advice(snap: Dict[str, Any], sig: Dict[str, Any], hours_ahead: int) -> Dict[str, Any]:
    prob, mm, wind = sig["max_rain_prob_pct"], sig["total_rain_mm"], sig["max_wind_kmh"]
    storm, uv, aqi = sig["thunderstorm"], sig["uv_max_today"], sig["us_aqi"]
    feels_hi, feels_lo = sig["max_feels_c"], sig["min_feels_c"]
    cur = snap["current"]

    umbrella_needed = prob >= 40 or mm >= 0.5 or storm
    umbrella_reason = (
        f"Rain probability reaches {prob:.0f}% with about {mm:.1f} mm expected in the next "
        f"{hours_ahead} hours."
        if umbrella_needed
        else f"Rain probability stays at or below {prob:.0f}% over the next {hours_ahead} hours."
    )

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
        "summary": (
            f"Expect {snap['today']['condition'].lower()} today with a high of "
            f"{num(snap['today']['temp_max_c'])} C and a low of {num(snap['today']['temp_min_c'])} C. "
            f"Rain chance peaks at {prob:.0f}% in the next {hours_ahead} hours."
        ),
        "umbrella": {"needed": umbrella_needed, "reason": umbrella_reason},
        "transport": {"recommended": transport, "reason": t_reason},
        "clothing": clothing,
        "health_safety": health,
        "best_time_to_travel": (
            f"Around {sig['most_comfortable_hour']} offers the most comfortable "
            f"combination of temperature, wind and rain risk."
            if sig["most_comfortable_hour"]
            else "No clear best window."
        ),
        "tips": tips,
    }


def _as_list(value: Any, limit: int = 4) -> List[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [clean_text(v) for v in value if clean_text(v)][:limit]


def normalise_advice(llm: Dict[str, Any], fallback: Dict[str, Any]) -> Dict[str, Any]:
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


class WeatherReportPlugin(ReportPlugin):
    """Fetches Open-Meteo weather & AQI data and generates travel guidance."""

    plugin_id = "weather_report"
    display_name = "Weather Report"
    description = "Current conditions, hourly forecast, air quality, and travel guidance via Open-Meteo."
    order = 10
    default_enabled = True

    def check(self, ctx: PluginContext) -> str:
        snap = fetch_weather(ctx, include_aqi=False)
        return (
            f"Open-Meteo reachable: {snap['current']['condition']}, "
            f"{num(snap['current']['temp_c'], 1)} C at {ctx.location_name}"
        )

    def _advise(
        self,
        ctx: PluginContext,
        snap: Dict[str, Any],
        sig: Dict[str, Any],
        fallback: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], str]:
        if not ctx.groq or not ctx.groq.working_models:
            return fallback, "Rule-based engine"
        system_prompt = (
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
        payload = json.dumps({"weather": snap, "derived_signals": sig}, separators=(",", ":"))
        try:
            ctx.logger.info("[%s] Requesting travel guidance from Groq ...", self.plugin_id)
            llm_data, model = ctx.groq.complete_json(system_prompt, payload, max_tokens=1400)
            return normalise_advice(llm_data, fallback), f"Groq / {model}"
        except Exception as exc:
            ctx.logger.warning("[%s] LLM guidance failed, using rule-based engine: %s", self.plugin_id, exc)
            return fallback, "Rule-based engine"

    def generate(self, ctx: PluginContext) -> PluginReport:
        include_aqi = bool(ctx.setting("include_air_quality", True))
        ctx.logger.info("[%s] Fetching weather from Open-Meteo ...", self.plugin_id)
        snap = fetch_weather(ctx, include_aqi=include_aqi)
        sig = compute_signals(snap)
        fallback = rule_based_advice(snap, sig, ctx.hours_ahead)
        advice, source = self._advise(ctx, snap, sig, fallback)

        cur, today, aq = snap["current"], snap["today"], snap["air_quality"]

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
            current_rows.append(
                [
                    "Air quality",
                    f"US AQI {num(aq['us_aqi'])} ({aq['category']}), PM2.5 {num(aq['pm2_5'], 1)} ug/m3",
                ]
            )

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
            [
                "Umbrella",
                ("Carry one. " if advice["umbrella"]["needed"] else "Not required. ")
                + advice["umbrella"]["reason"],
            ],
            [
                "Recommended transport",
                f"{advice['transport']['recommended'].capitalize()}. {advice['transport']['reason']}",
            ],
            ["Clothing", advice["clothing"]],
            ["Best time to travel", advice["best_time_to_travel"]],
        ]

        hourly_rows = [
            [
                h["time"],
                h["condition"],
                f"{num(h['temp_c'], 1)} C",
                num(h["rain_prob_pct"], 0, "%"),
                num(h["rain_mm"], 1, " mm"),
                num(h["wind_kmh"], 0, " km/h"),
            ]
            for h in snap["next_hours"][::2]
        ]

        bullets = lambda items: email_table(None, [[f"{i + 1}.", t] for i, t in enumerate(items)])

        html_sections = "".join(
            [
                email_plugin_banner(
                    self.display_name,
                    f"{snap['location']} | {snap['latitude']:.4f}, {snap['longitude']:.4f}",
                ),
                (
                    '<tr><td style="padding:14px 28px 0 28px;">'
                    f'<div style="font-size:15px;font-weight:bold;color:{C_TEXT};">{esc(advice["headline"])}</div>'
                    f'<div style="font-size:13px;line-height:1.6;color:{C_TEXT};padding-top:6px;">'
                    f'{esc(advice["summary"])}</div></td></tr>'
                ),
                email_section("Travel guidance", email_table(None, guidance_rows, bold_first=True)),
                email_section("Current conditions", email_table(None, current_rows, bold_first=True)),
                email_section(
                    f"Next {ctx.hours_ahead} hours (2-hour steps)",
                    email_table(["Time", "Condition", "Temp", "Rain chance", "Rain", "Wind"], hourly_rows),
                ),
                email_section("Today at a glance", email_table(None, today_rows, bold_first=True)),
                email_section("Health and safety", bullets(advice["health_safety"])),
                email_section("Practical notes", bullets(advice["tips"])),
            ]
        )

        text_lines = [
            f"WEATHER REPORT - {snap['location']}",
            "=" * 60,
            advice["headline"],
            "",
            advice["summary"],
            "",
            "TRAVEL GUIDANCE",
        ]
        text_lines += [f"  {k}: {v}" for k, v in guidance_rows]
        text_lines += ["", "CURRENT CONDITIONS"] + [f"  {k}: {v}" for k, v in current_rows]
        text_lines += ["", f"NEXT {ctx.hours_ahead} HOURS"]
        text_lines += [
            f"  {r[0]}  {r[1]:<22} {r[2]:>8}  rain {r[3]:>4} ({r[4]})  wind {r[5]}"
            for r in hourly_rows
        ]
        text_lines += ["", "TODAY"] + [f"  {k}: {v}" for k, v in today_rows]
        text_lines += ["", "HEALTH AND SAFETY"] + [f"  - {t}" for t in advice["health_safety"]]
        text_lines += ["", "PRACTICAL NOTES"] + [f"  - {t}" for t in advice["tips"]]

        summary_line = (
            f"{cur['condition']}, {num(cur['temp_c'], 1)} C "
            f"(H {num(today['temp_max_c'])} / L {num(today['temp_min_c'])} C)"
        )
        return PluginReport(
            plugin_id=self.plugin_id,
            title=self.display_name,
            subtitle=snap["location"],
            summary_line=summary_line,
            html_sections=html_sections,
            text_lines=text_lines,
            attribution=f"Weather: Open-Meteo ({source})",
        )
