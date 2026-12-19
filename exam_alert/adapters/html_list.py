"""Generic adapter: a CSS selector that matches one element per notice."""

from __future__ import annotations

import logging
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from requests.utils import requote_uri

from ..models import Notice, utc_now
from . import register
from .base import Adapter

log = logging.getLogger(__name__)

_SKIP_HREF_PREFIXES = ("#", "javascript:", "mailto:", "tel:")


@register("html_list")
class HtmlListAdapter(Adapter):
    """Driven purely by config: `url` + `selector` (+ optional `categories`).

    Each element the selector matches is one notice. If the element is an
    <a>, it is used directly; otherwise the first <a href> inside it is used
    and the element's full text becomes the title.
    """

    def fetch(self) -> list[Notice]:
        result = self.fetcher.get(self.config.url)
        return self.parse(result.content, base_url=result.url, encoding=result.encoding)

    def parse(self, content: bytes | str, base_url: str, encoding: str | None = None) -> list[Notice]:
        if isinstance(content, bytes):
            # Passing bytes lets BeautifulSoup honour <meta charset> when the
            # server header is missing, which keeps Hindi text intact.
            soup = BeautifulSoup(content, "lxml", from_encoding=encoding)
        else:
            soup = BeautifulSoup(content, "lxml")

        base_tag = soup.find("base", href=True)
        if base_tag:
            base_url = urljoin(base_url, base_tag["href"])

        # Map each category container element to its category name.
        containers: dict[int, str] = {}
        for selector, category in self.config.categories.items():
            for container in soup.select(selector):
                containers.setdefault(id(container), category)

        now = utc_now()
        notices: list[Notice] = []
        seen: set[str] = set()
        for el in soup.select(self.config.selector):
            link = el if el.name == "a" and el.has_attr("href") else el.find("a", href=True)
            if link is None:
                continue
            href = link["href"].strip()
            if not href or href.lower().startswith(_SKIP_HREF_PREFIXES):
                continue
            title = " ".join(el.get_text(" ", strip=True).split()) or link.get("title", "").strip()
            if not title:
                continue
            url = requote_uri(urljoin(base_url, href))  # e.g. spaces -> %20
            category = next((containers[id(p)] for p in el.parents if id(p) in containers), None)
            notice = Notice(title=title, url=url, source=self.config.name,
                            seen_at=now, category=category, board=self.config.board)
            if notice.hash in seen:  # same item rendered twice on one page
                continue
            seen.add(notice.hash)
            notices.append(notice)

        if not notices:
            log.warning("%s: selector %r matched no notices; the site layout may have changed",
                        self.config.name, self.config.selector)
        return notices
