"""Generic adapter: a CSS selector that matches one element per notice."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from requests.utils import requote_uri

from ..boards import category_from_title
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

    More options, all optional, for pages that need them:

      title_selectors  parts of the element that make up the title, joined with ": "
      date_selector    where the notice's date is, inside the element
      date_heading     or: the date is in the nearest matching element above it
      date_format      how that date is written (strptime). The date is added to the
                       title, so a title used twice stays two notices
      max_age_days     a notice first seen with an older date is recorded without an
                       alert: a short list can show an old one again when one is removed
      match_selector   the part of the element that, with the date, is the same on another
                       page of the board; the two are then one notice and one alert
      exclude          regex; notices whose title matches are recorded without an alert

    A notice in no category container gets its stage from the title, on boards that
    support it (boards.category_from_title).
    """

    def fetch(self) -> list[Notice]:
        result = self.fetcher.get(self.config.url, verify=self.config.verify_ssl)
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

        opts = self.config.options
        exclude = re.compile(opts["exclude"], re.IGNORECASE) if opts.get("exclude") else None
        headings = self._headings(soup) if opts.get("date_heading") else {}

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
            title = self._title(el) or link.get("title", "").strip()
            if not title:
                continue
            silent = bool(exclude and exclude.search(title))
            day_text = headings.get(id(el), "")
            if opts.get("date_selector"):
                day_text = _text(el.select_one(opts["date_selector"]))
            day = self._date(day_text)
            match = _text(el.select_one(opts["match_selector"])) if opts.get("match_selector") else ""
            if match and day:
                match += f" {day.isoformat()}"
            if day:
                title += f" ({day.day} {day:%b %Y})"
                if opts.get("max_age_days") and (now.date() - day).days > int(opts["max_age_days"]):
                    silent = True
            url = requote_uri(urljoin(base_url, href))  # e.g. spaces -> %20
            category = next((containers[id(p)] for p in el.parents if id(p) in containers), None) \
                or category_from_title(title, self.config.board)
            notice = Notice(title=title, url=url, source=self.config.name,
                            seen_at=now, category=category, board=self.config.board, silent=silent, match=match)
            if notice.hash in seen:  # same item rendered twice on one page
                continue
            seen.add(notice.hash)
            notices.append(notice)

        if not notices:
            log.warning("%s: selector %r matched no notices; the site layout may have changed",
                        self.config.name, self.config.selector)
        return notices

    def _title(self, el) -> str:
        parts = [_text(el.select_one(s)) for s in self.config.options.get("title_selectors") or []]
        return ": ".join(p for p in parts if p) or _text(el)

    def _headings(self, soup) -> dict[int, str]:
        """Each notice element -> the text of the nearest date heading above it."""
        heading = self.config.options["date_heading"]
        is_heading = {id(h) for h in soup.select(heading)}
        out, current = {}, ""
        for el in soup.select(f"{heading}, {self.config.selector}"):   # in page order
            if id(el) in is_heading:
                current = _text(el)
            else:
                out[id(el)] = current
        return out

    def _date(self, text: str) -> date | None:
        if not text:
            return None
        try:
            return datetime.strptime(text, self.config.options["date_format"]).date()
        except ValueError:
            log.warning("%s: can't read the date %r", self.config.name, text)
            return None


def _text(el) -> str:
    return " ".join(el.get_text(" ", strip=True).split()) if el is not None else ""
