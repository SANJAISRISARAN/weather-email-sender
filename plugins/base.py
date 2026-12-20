#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Shared plugin contract and stdlib helpers for Daily Briefing Agent plugins.
"""

from __future__ import annotations

import abc
import dataclasses
import email.utils
import html
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple

USER_AGENT = "DailyBriefingAgent/2.0"

# Email palette (muted, professional, table-based)
C_BG = "#eef1f4"
C_CARD = "#fafbfc"
C_TEXT = "#3b4a59"
C_MUTED = "#7a8896"
C_HEAD = "#5f7386"
C_HEAD_TXT = "#f5f7f9"
C_BORDER = "#d9dfe5"
C_ROW = "#f0f3f6"
C_LINK = "#3d607e"
FONT = "Segoe UI, Helvetica, Arial, sans-serif"

_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]")
_TAG_RE = re.compile(r"<[^>]+>")
_WORD_RE = re.compile(r"[a-z0-9]+")
_STOP_WORDS = {
    "a", "an", "the", "and", "or", "but", "in", "on", "at", "to", "for",
    "of", "with", "by", "from", "as", "is", "are", "was", "were", "be",
    "been", "being", "over", "after", "before", "into", "about", "says",
    "say", "new", "amid", "as", "will", "how", "why", "what", "who",
}


class PluginError(Exception):
    """Recoverable failure inside a plugin."""


class LLMClient(Protocol):
    """Minimal protocol implemented by GroqClient in app.py."""

    working_models: List[str]

    def complete_json(
        self,
        system_prompt: str,
        user_payload: str,
        *,
        max_tokens: int = 1400,
    ) -> Tuple[Dict[str, Any], str]:
        ...


@dataclasses.dataclass
class PluginContext:
    """Runtime context passed to each plugin."""

    now: datetime
    timezone_name: str
    location_name: str
    latitude: float
    longitude: float
    hours_ahead: int
    groq: Optional[LLMClient]
    settings: Dict[str, Any]
    logger: logging.Logger

    def setting(self, key: str, default: Any = None) -> Any:
        return self.settings.get(key, default)


@dataclasses.dataclass
class PluginReport:
    """Rendered email payload returned by a plugin."""

    plugin_id: str
    title: str
    subtitle: str
    summary_line: str
    html_sections: str
    text_lines: List[str]
    attribution: str


class ReportPlugin(abc.ABC):
    """Base class for every mail report plugin."""

    plugin_id: str = ""
    display_name: str = ""
    description: str = ""
    order: int = 100
    default_enabled: bool = True

    @abc.abstractmethod
    def check(self, ctx: PluginContext) -> str:
        """Run a lightweight connectivity check and return a one-line status."""

    @abc.abstractmethod
    def generate(self, ctx: PluginContext) -> PluginReport:
        """Fetch source data and return the rendered HTML + plain-text report."""


# =============================================================================
# TEXT & NUMBER UTILITIES
# =============================================================================

def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def clean_text(value: Any) -> str:
    """Strip emojis and collapse whitespace."""
    return re.sub(r"\s+", " ", _EMOJI_RE.sub("", str(value or ""))).strip()


def strip_html(value: str) -> str:
    """Remove HTML tags, decode entities, strip emojis, and normalize spaces."""
    if not value:
        return ""
    text = html.unescape(value)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    return clean_text(text)


def truncate_text(value: str, max_len: int = 220) -> str:
    text = clean_text(value)
    if len(text) <= max_len:
        return text
    cut = text[: max_len - 3].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{cut}..." if cut else f"{text[: max_len - 3]}..."


def safe_url(url: str) -> str:
    url = (url or "").strip()
    if url.startswith("http://") or url.startswith("https://"):
        return url
    return ""


def num(value: Any, digits: int = 0, unit: str = "") -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value):.{digits}f}{unit}"
    except (TypeError, ValueError):
        return "-"


def compass(deg: Optional[float]) -> str:
    if deg is None:
        return "-"
    names = [
        "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
        "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW",
    ]
    return names[int((deg % 360) / 22.5 + 0.5) % 16]


def aqi_label(aqi: Optional[float]) -> str:
    if aqi is None:
        return "Not available"
    for limit, label in (
        (50, "Good"),
        (100, "Moderate"),
        (150, "Unhealthy for sensitive groups"),
        (200, "Unhealthy"),
        (300, "Very unhealthy"),
    ):
        if aqi <= limit:
            return label
    return "Hazardous"


def extract_json(text: str) -> Dict[str, Any]:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise PluginError("LLM response contained no JSON object.")
    return json.loads(text[start : end + 1])


# =============================================================================
# HTTP HELPERS
# =============================================================================

def http_get_bytes(
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 20,
    retries: int = 2,
) -> bytes:
    hdrs = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    hdrs.update(headers or {})
    host = urllib.parse.urlparse(url).netloc

    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=hdrs, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.5 * attempt)
                continue
            raise PluginError(f"HTTP {exc.code} from {host}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            if attempt < retries:
                time.sleep(1.5 * attempt)
                continue
            raise PluginError(f"Network error for {host}: {exc}") from None
    raise PluginError("Unreachable")  # pragma: no cover


def http_json(
    method: str,
    url: str,
    *,
    params: Optional[dict] = None,
    headers: Optional[dict] = None,
    body: Optional[dict] = None,
    timeout: int = 30,
    retries: int = 3,
) -> Any:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    host = urllib.parse.urlparse(url).netloc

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
            raise PluginError(f"HTTP {exc.code} from {host}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as exc:
            if attempt < retries:
                time.sleep(2 ** attempt)
                continue
            raise PluginError(f"Network/parse error for {host}: {exc}") from None
    raise PluginError("Unreachable")  # pragma: no cover


# =============================================================================
# RSS / ATOM NEWS HELPERS
# =============================================================================

def _parse_pub_date(raw: str) -> Optional[datetime]:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError, IndexError):
        pass
    try:
        norm = raw.replace("Z", "+00:00")
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(elem: ET.Element, *names: str) -> str:
    targets = {n.lower() for n in names}
    for child in elem:
        if _local_tag(child.tag) in targets:
            if child.text and child.text.strip():
                return child.text.strip()
    return ""


def _atom_link(elem: ET.Element) -> str:
    for child in elem:
        if _local_tag(child.tag) == "link":
            href = child.attrib.get("href", "").strip()
            rel = child.attrib.get("rel", "alternate").lower()
            if href and rel == "alternate":
                return href
            if child.text and child.text.strip():
                return child.text.strip()
    return ""


def _strip_trailing_source(title: str, source_name: str) -> str:
    """Clean 'Headline - Source Name' patterns common in aggregator RSS feeds."""
    if not source_name:
        return title
    for sep in (" - ", " | "):
        suffix = sep + source_name
        if title.endswith(suffix):
            return title[: -len(suffix)].strip()
    return title


def parse_rss_feed(xml_bytes: bytes, source_name: str, limit: int = 12) -> List[Dict[str, Any]]:
    """Parse RSS 2.0 or Atom XML bytes into normalized news item dicts."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise PluginError(f"Invalid XML from {source_name}: {exc}") from None

    items: List[Dict[str, Any]] = []
    nodes = [el for el in root.iter() if _local_tag(el.tag) in ("item", "entry")]

    for node in nodes:
        raw_title = _child_text(node, "title")
        title = strip_html(raw_title)
        if not title:
            continue

        item_source = source_name
        for child in node:
            if _local_tag(child.tag) == "source" and child.text and child.text.strip():
                item_source = clean_text(child.text)
                break
        title = _strip_trailing_source(title, item_source)

        link = safe_url(_atom_link(node) or _child_text(node, "link"))
        raw_desc = _child_text(node, "description", "summary", "content")
        summary = strip_html(raw_desc)
        # Drop boilerplate descriptions that just repeat the headline.
        if summary.lower().startswith(title.lower()[:40]):
            if len(summary) <= len(title) + len(item_source) + 12:
                summary = ""
        summary = truncate_text(summary, 220)

        pub_raw = _child_text(node, "pubDate", "published", "updated", "date")
        pub_dt = _parse_pub_date(pub_raw)

        items.append(
            {
                "title": title,
                "summary": summary,
                "link": link,
                "source": item_source,
                "published_dt": pub_dt,
            }
        )
        if len(items) >= limit:
            break

    return items


def _title_tokens(title: str) -> set:
    return {w for w in _WORD_RE.findall(title.lower()) if len(w) > 2 and w not in _STOP_WORDS}


def _is_duplicate(title: str, seen_tokens: List[set], threshold: float = 0.6) -> bool:
    tokens = _title_tokens(title)
    if not tokens:
        return False
    for prev in seen_tokens:
        if not prev:
            continue
        overlap = len(tokens & prev) / min(len(tokens), len(prev))
        if overlap >= threshold:
            return True
    seen_tokens.append(tokens)
    return False


def fetch_news_items(
    feeds: Sequence[Tuple[str, str]],
    *,
    max_items: int = 8,
    per_feed_limit: int = 10,
    logger: Optional[logging.Logger] = None,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """
    Fetch headlines from multiple (source_name, url) RSS feeds, deduplicate,
    sort newest-first, and return (items, sources_used).
    """
    collected: List[Dict[str, Any]] = []
    sources_used: List[str] = []
    errors: List[str] = []

    for source_name, url in feeds:
        try:
            raw = http_get_bytes(url, headers={"Accept": "application/rss+xml, application/xml, text/xml"})
            parsed = parse_rss_feed(raw, source_name, limit=per_feed_limit)
            if parsed:
                collected.extend(parsed)
                sources_used.append(source_name)
            else:
                errors.append(f"{source_name}: empty feed")
        except PluginError as exc:
            errors.append(f"{source_name}: {exc}")
            if logger:
                logger.warning("RSS feed %s unavailable: %s", source_name, exc)

    if not collected:
        raise PluginError("All news feeds failed: " + "; ".join(errors))

    # Sort newest first; undated entries fall to the end keeping feed order.
    min_dt = datetime(1970, 1, 1, tzinfo=timezone.utc)
    collected.sort(key=lambda item: item["published_dt"] or min_dt, reverse=True)

    deduped: List[Dict[str, Any]] = []
    seen_tokens: List[set] = []
    for item in collected:
        if _is_duplicate(item["title"], seen_tokens):
            continue
        deduped.append(item)
        if len(deduped) >= max_items:
            break

    return deduped, sources_used


def format_pub_time(dt: Optional[datetime], tz: Any) -> str:
    if dt is None:
        return ""
    try:
        return dt.astimezone(tz).strftime("%d %b, %H:%M")
    except Exception:
        return dt.strftime("%d %b, %H:%M UTC")


def enhance_news_with_groq(
    ctx: PluginContext,
    scope_label: str,
    items: List[Dict[str, Any]],
) -> Tuple[str, List[Dict[str, Any]], str]:
    """
    Optionally ask Groq for a concise briefing paragraph and cleaner summaries
    while preserving exact original titles/links/sources from the RSS items.
    """
    if not ctx.groq or not ctx.groq.working_models or not items:
        return "", items, "direct RSS"

    compact = [
        {
            "id": i,
            "title": it["title"],
            "snippet": it["summary"],
            "source": it["source"],
        }
        for i, it in enumerate(items)
    ]
    system_prompt = (
        f"You are an editor preparing the {scope_label} section of a daily email briefing. "
        "Use ONLY the facts present in the provided headlines and snippets; never invent facts, "
        "numbers, names, or URLs. Plain professional English, no emojis, no markdown. "
        "Respond with a single JSON object with exactly these keys: "
        '"overview" (2-3 neutral sentences summarizing the main themes), '
        '"items" (list of objects with {"id": int, "summary": string (1 short sentence, max 28 words), '
        '"category": string (1-2 words such as Economy, Policy, Diplomacy, Science, Markets, Society, Sports)}).'
    )
    payload = json.dumps({"stories": compact}, separators=(",", ":"))
    try:
        data, model = ctx.groq.complete_json(system_prompt, payload, max_tokens=1100)
        overview = clean_text(data.get("overview", ""))
        llm_map: Dict[int, Dict[str, str]] = {}
        raw_items = data.get("items", [])
        if isinstance(raw_items, list):
            for entry in raw_items:
                if isinstance(entry, dict) and isinstance(entry.get("id"), int):
                    llm_map[entry["id"]] = {
                        "summary": truncate_text(clean_text(entry.get("summary", "")), 220),
                        "category": truncate_text(clean_text(entry.get("category", "")), 24),
                    }
        enriched: List[Dict[str, Any]] = []
        for i, orig in enumerate(items):
            merged = dict(orig)
            extra = llm_map.get(i)
            if extra:
                if extra["summary"]:
                    merged["summary"] = extra["summary"]
                if extra["category"]:
                    merged["category"] = extra["category"]
            enriched.append(merged)
        return overview, enriched, f"Groq / {model}"
    except Exception as exc:
        ctx.logger.warning("%s LLM summary failed, using direct RSS: %s", scope_label, str(exc)[:120])
        return "", items, "direct RSS"


# =============================================================================
# SHARED EMAIL RENDERING HELPERS
# =============================================================================

def email_table(
    headers: Optional[List[str]],
    rows: List[List[Any]],
    bold_first: bool = False,
) -> str:
    out = [
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="border-collapse:collapse;border:1px solid {C_BORDER};background:{C_CARD};">'
    ]
    if headers:
        out.append(
            "<tr>"
            + "".join(
                f'<th align="left" style="padding:8px 10px;background:{C_ROW};color:{C_TEXT};'
                f'font-size:12px;font-weight:bold;border-bottom:1px solid {C_BORDER};">{esc(h)}</th>'
                for h in headers
            )
            + "</tr>"
        )
    for row in rows:
        cells = []
        for i, cell in enumerate(row):
            style = (
                f"padding:8px 10px;border-bottom:1px solid {C_BORDER};font-size:13px;"
                f"color:{C_TEXT};line-height:1.45;"
            )
            if bold_first and i == 0:
                style += f"font-weight:bold;width:32%;background:{C_ROW};"
            cells.append(f'<td valign="top" style="{style}">{esc(cell)}</td>')
        out.append("<tr>" + "".join(cells) + "</tr>")
    out.append("</table>")
    return "".join(out)


def email_section(title: str, inner: str) -> str:
    return (
        '<tr><td style="padding:18px 28px 0 28px;">'
        f'<div style="font-size:11px;font-weight:bold;letter-spacing:0.8px;text-transform:uppercase;'
        f'color:{C_HEAD};padding-bottom:7px;">{esc(title)}</div>{inner}</td></tr>'
    )


def email_plugin_banner(title: str, subtitle: str) -> str:
    return (
        '<tr><td style="padding:26px 28px 0 28px;">'
        f'<div style="border-top:2px solid {C_HEAD};border-bottom:1px solid {C_BORDER};'
        f'padding:10px 0 8px 0;">'
        f'<div style="font-size:16px;font-weight:bold;color:{C_HEAD};letter-spacing:0.3px;">'
        f'{esc(title)}</div>'
        + (
            f'<div style="font-size:12px;color:{C_MUTED};padding-top:2px;">{esc(subtitle)}</div>'
            if subtitle
            else ""
        )
        + "</div></td></tr>"
    )


def email_news_list(items: List[Dict[str, Any]], tz: Any) -> str:
    rows: List[str] = []
    for idx, item in enumerate(items, start=1):
        title_html = esc(item["title"])
        link = safe_url(item.get("link", ""))
        if link:
            title_html = (
                f'<a href="{esc(link)}" style="color:{C_LINK};text-decoration:none;font-weight:bold;">'
                f"{title_html}</a>"
            )
        else:
            title_html = f'<span style="font-weight:bold;color:{C_TEXT};">{title_html}</span>'

        meta_parts: List[str] = []
        if item.get("category"):
            meta_parts.append(item["category"].upper())
        if item.get("source"):
            meta_parts.append(item["source"])
        pub_str = format_pub_time(item.get("published_dt"), tz)
        if pub_str:
            meta_parts.append(pub_str)

        summary_html = (
            f'<div style="font-size:12px;color:{C_TEXT};line-height:1.45;padding-top:3px;">'
            f'{esc(item["summary"])}</div>'
            if item.get("summary")
            else ""
        )
        meta_html = (
            f'<div style="font-size:11px;color:{C_MUTED};padding-top:3px;">'
            f'{esc(" | ".join(meta_parts))}</div>'
            if meta_parts
            else ""
        )
        border = f"border-bottom:1px solid {C_BORDER};" if idx < len(items) else ""
        rows.append(
            f'<tr>'
            f'<td valign="top" style="padding:10px 6px 10px 10px;{border}width:26px;'
            f'font-size:12px;font-weight:bold;color:{C_MUTED};">{idx}.</td>'
            f'<td valign="top" style="padding:10px 12px 10px 2px;{border}font-size:13px;line-height:1.4;">'
            f"{title_html}{summary_html}{meta_html}</td></tr>"
        )

    return (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="border-collapse:collapse;border:1px solid {C_BORDER};background:{C_CARD};">'
        + "".join(rows)
        + "</table>"
    )
