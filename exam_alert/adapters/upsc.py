"""UPSC's "What's New" list (https://www.upsc.gov.in/home/).

The site relaunched in Nov 2026 is a Next.js app. The list is drawn in the browser,
but the server already puts the whole list in the page as Next.js data
(`self.__next_f.push([1, "..."])` script chunks): one JSON object per item with
an id, title, date and link. Most items are shown as buttons, not links, so the
generic html_list adapter would see only a few of them. This adapter reads the
embedded data instead; no browser is needed.

If the site changes and nothing is found, fetch() returns no notices, which the
engine counts as a failed check (one warning after a few in a row).
"""

from __future__ import annotations

import html
import json
import logging
import re
from urllib.parse import urljoin

from requests.utils import requote_uri

from ..boards import upsc_category
from ..models import Notice, utc_now
from . import register
from .base import Adapter

log = logging.getLogger(__name__)

# One Next.js data chunk: self.__next_f.push([1,"<JSON string body>"])
_CHUNK = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)')
# A flat JSON object (no nested objects) that has a title: the shape of one list item.
_ITEM = re.compile(r'\{[^{}]*"title"\s*:[^{}]*\}')
LIST_CATEGORY = "whats-new"


def embedded_data(page: str) -> str:
    """The Next.js data chunks of a page, decoded and joined."""
    parts = []
    for chunk in _CHUNK.findall(page):
        try:
            parts.append(json.loads(f'"{chunk}"'))
        except ValueError:
            continue
    return "".join(parts)


@register("upsc_whats_new")
class UpscWhatsNewAdapter(Adapter):
    def fetch(self) -> list[Notice]:
        result = self.fetcher.get(self.config.url, verify=self.config.verify_ssl)
        return self.parse(result.content, base_url=result.url)

    def parse(self, content: bytes | str, base_url: str) -> list[Notice]:
        page = content.decode("utf-8", "replace") if isinstance(content, bytes) else content
        now = utc_now()
        notices: list[Notice] = []
        seen: set[str] = set()
        for raw in _ITEM.findall(embedded_data(page)):
            try:
                item = json.loads(raw)
            except ValueError:
                continue
            categories = item.get("category")
            if not isinstance(categories, list) or LIST_CATEGORY not in categories:
                continue
            title = " ".join(html.unescape(str(item.get("title") or "")).split())
            link = str(item.get("link") or "").strip()
            if not title or not link or link.startswith(("#", "javascript:", "$")):
                continue
            url = requote_uri(urljoin(base_url, link))
            notice = Notice(title=title, url=url, source=self.config.name, seen_at=now,
                            category=upsc_category(title), board=self.config.board)
            if notice.hash in seen:   # the list is repeated for the scrolling ticker
                continue
            seen.add(notice.hash)
            notices.append(notice)
        if not notices:
            log.warning("%s: no What's New items found in the page data; the site may have changed",
                        self.config.name)
        return notices
