"""Load and validate sources.yaml."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .boards import BOARDS, DEFAULT_BOARD

log = logging.getLogger(__name__)

MIN_INTERVAL_MINUTES = 5
DEFAULT_INTERVAL_MINUTES = 15


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class SourceConfig:
    name: str
    url: str
    selector: str
    check_interval_minutes: int = DEFAULT_INTERVAL_MINUTES
    adapter: str = "html_list"
    enabled: bool = True
    label: str = ""   # short name shown in alerts, e.g. "Chandigarh" (defaults to name)
    board: str = DEFAULT_BOARD   # exam board, a key of boards.BOARDS ("rrb", "upsc")
    verify_ssl: bool = True      # False: read it without checking its certificate (last resort)
    # Optional {container CSS selector: category name}; a notice inside a
    # matching container gets that category (e.g. which tab it was under).
    categories: dict[str, str] = field(default_factory=dict)
    # Anything else in the YAML entry, for custom adapters.
    options: dict[str, Any] = field(default_factory=dict)


_KNOWN_KEYS = {"name", "url", "selector", "check_interval_minutes", "adapter", "enabled",
               "label", "categories", "board", "verify_ssl"}


def load_sources(path: Path) -> list[SourceConfig]:
    """Return the enabled sources from a YAML file.

    Top-level `defaults:` are merged into every entry under `sources:`.
    Intervals below 5 minutes are raised to 5 (polite scraping).
    """
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc

    defaults = raw.get("defaults") or {}
    if "verify_ssl" in defaults:
        raise ConfigError(f"{path}: verify_ssl can't be in 'defaults'; set it on the one source that needs it")
    entries = raw.get("sources")
    if not isinstance(entries, list) or not entries:
        raise ConfigError(f"{path}: 'sources' must be a non-empty list")

    sources: list[SourceConfig] = []
    seen_names: set[str] = set()
    for i, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise ConfigError(f"source #{i} must be a mapping")
        merged = {**defaults, **entry}
        for key in ("name", "url", "selector"):
            if not str(merged.get(key) or "").strip():
                raise ConfigError(f"source #{i} is missing '{key}'")
        name = str(merged["name"]).strip()
        if name in seen_names:
            raise ConfigError(f"duplicate source name: {name!r}")
        seen_names.add(name)

        url = str(merged["url"]).strip()
        if not url.startswith(("http://", "https://")):
            raise ConfigError(f"{name}: url must start with http:// or https://")

        try:
            interval = int(merged.get("check_interval_minutes", DEFAULT_INTERVAL_MINUTES))
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"{name}: check_interval_minutes must be a number") from exc
        if interval < MIN_INTERVAL_MINUTES:
            log.warning("%s: check_interval_minutes=%d is below the %d-minute minimum; using %d",
                        name, interval, MIN_INTERVAL_MINUTES, MIN_INTERVAL_MINUTES)
            interval = MIN_INTERVAL_MINUTES

        categories = merged.get("categories") or {}
        if not isinstance(categories, dict):
            raise ConfigError(f"{name}: categories must be a mapping of selector -> name")

        board = str(merged.get("board") or DEFAULT_BOARD).strip().lower()
        if board not in BOARDS:
            raise ConfigError(f"{name}: unknown board {board!r} (known: {', '.join(BOARDS)})")

        verify_ssl = merged.get("verify_ssl", True)
        if not isinstance(verify_ssl, bool):
            raise ConfigError(f"{name}: verify_ssl must be true or false")

        src = SourceConfig(
            name=name,
            url=url,
            selector=str(merged["selector"]).strip(),
            check_interval_minutes=interval,
            adapter=str(merged.get("adapter", "html_list")),
            enabled=bool(merged.get("enabled", True)),
            label=str(merged.get("label") or name).strip(),
            board=board,
            verify_ssl=verify_ssl,
            categories={str(k): str(v) for k, v in categories.items()},
            options={k: v for k, v in merged.items() if k not in _KNOWN_KEYS},
        )
        if src.enabled:
            sources.append(src)
        else:
            log.info("%s is disabled in config; skipping", name)
    return sources
