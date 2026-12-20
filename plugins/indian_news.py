#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Indian News Report plugin (free India RSS feeds + optional Groq briefing).
"""

from __future__ import annotations

from typing import List, Tuple

from .base import (
    C_TEXT,
    PluginContext,
    PluginReport,
    ReportPlugin,
    email_news_list,
    email_plugin_banner,
    email_section,
    enhance_news_with_groq,
    esc,
    fetch_news_items,
    format_pub_time,
)

DEFAULT_INDIAN_FEEDS: List[Tuple[str, str]] = [
    ("The Hindu", "https://www.thehindu.com/news/national/feeder/default.rss"),
    ("The Indian Express", "https://indianexpress.com/section/india/feed/"),
    ("Times of India", "https://timesofindia.indiatimes.com/rssfeeds/-2128936835.cms"),
    ("NDTV India", "https://feeds.feedburner.com/ndtvnews-india-news"),
    ("Google News India", "https://news.google.com/rss/headlines/section/topic/NATION?hl=en-IN&gl=IN&ceid=IN:en"),
]


def _resolve_feeds(ctx: PluginContext, defaults: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    custom = ctx.setting("feeds")
    if isinstance(custom, list) and custom:
        parsed: List[Tuple[str, str]] = []
        for entry in custom:
            if isinstance(entry, dict) and entry.get("name") and entry.get("url"):
                parsed.append((str(entry["name"]), str(entry["url"])))
            elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                parsed.append((str(entry[0]), str(entry[1])))
        if parsed:
            return parsed
    return defaults


class IndianNewsPlugin(ReportPlugin):
    """Fetches and summarizes top Indian national news headlines."""

    plugin_id = "indian_news"
    display_name = "Indian News"
    description = "Top national headlines from The Hindu, Indian Express, Times of India, and NDTV (no API key)."
    order = 30
    default_enabled = True

    def check(self, ctx: PluginContext) -> str:
        feeds = _resolve_feeds(ctx, DEFAULT_INDIAN_FEEDS)
        items, sources = fetch_news_items(feeds[:2], max_items=3, per_feed_limit=3, logger=ctx.logger)
        return f"Fetched {len(items)} India headlines via {', '.join(sources)}"

    def generate(self, ctx: PluginContext) -> PluginReport:
        feeds = _resolve_feeds(ctx, DEFAULT_INDIAN_FEEDS)
        max_items = max(1, min(int(ctx.setting("max_items", 8)), 20))
        ctx.logger.info("[%s] Fetching Indian news feeds ...", self.plugin_id)

        primary = [f for f in feeds if "google news" not in f[0].lower()]
        fallback = [f for f in feeds if "google news" in f[0].lower()]
        try:
            items, sources = fetch_news_items(
                primary or feeds,
                max_items=max_items,
                per_feed_limit=max(6, max_items),
                logger=ctx.logger,
            )
        except Exception:
            if not fallback:
                raise
            items, sources = fetch_news_items(
                fallback,
                max_items=max_items,
                per_feed_limit=max_items,
                logger=ctx.logger,
            )

        overview, items, llm_source = enhance_news_with_groq(ctx, "Indian News", items)

        parts = [
            email_plugin_banner(
                self.display_name,
                f"Top {len(items)} national headlines | Sources: {', '.join(sources)}",
            )
        ]
        if overview:
            parts.append(
                email_section(
                    "India overview",
                    f'<div style="font-size:13px;line-height:1.6;color:{C_TEXT};">{esc(overview)}</div>',
                )
            )
        parts.append(email_section("Top stories", email_news_list(items, ctx.now.tzinfo)))

        text_lines = [
            "INDIAN NEWS",
            "=" * 60,
        ]
        if overview:
            text_lines += [overview, ""]
        for idx, item in enumerate(items, start=1):
            meta = " | ".join(
                p
                for p in (
                    item.get("category", "").upper(),
                    item.get("source", ""),
                    format_pub_time(item.get("published_dt"), ctx.now.tzinfo),
                )
                if p
            )
            text_lines.append(f"  {idx}. {item['title']}")
            if item.get("summary"):
                text_lines.append(f"     {item['summary']}")
            if meta:
                text_lines.append(f"     [{meta}]")
            if item.get("link"):
                text_lines.append(f"     {item['link']}")
            text_lines.append("")

        return PluginReport(
            plugin_id=self.plugin_id,
            title=self.display_name,
            subtitle=f"{len(items)} India headlines",
            summary_line=f"{len(items)} headlines ({', '.join(sources)})",
            html_sections="".join(parts),
            text_lines=text_lines,
            attribution=f"Indian news: {', '.join(sources)} ({llm_source})",
        )
