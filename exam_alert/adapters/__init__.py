"""Adapter registry: maps the `adapter:` name in sources.yaml to a class.

To add a custom adapter for a site the generic one can't handle:

    # exam_alert/adapters/my_site.py
    from . import register
    from .base import Adapter

    @register("my_site")
    class MySiteAdapter(Adapter):
        def fetch(self): ...

then import it at the bottom of this file and set `adapter: my_site`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..config import SourceConfig
    from ..fetcher import Fetcher
    from .base import Adapter

_REGISTRY: dict[str, type["Adapter"]] = {}


def register(name: str):
    def decorator(cls):
        _REGISTRY[name] = cls
        return cls
    return decorator


def build_adapter(config: "SourceConfig", fetcher: "Fetcher") -> "Adapter":
    try:
        cls = _REGISTRY[config.adapter]
    except KeyError:
        known = ", ".join(sorted(_REGISTRY)) or "none"
        raise ValueError(f"{config.name}: unknown adapter {config.adapter!r} (known: {known})")
    return cls(config, fetcher)


# Import adapter modules so their @register decorators run.
from . import html_list, upsc  # noqa: E402,F401
