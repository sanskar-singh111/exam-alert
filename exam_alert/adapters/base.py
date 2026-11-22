"""The contract every source adapter follows."""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..config import SourceConfig
from ..fetcher import Fetcher
from ..models import Notice


class Adapter(ABC):
    """One adapter instance per source. Subclasses implement fetch()."""

    def __init__(self, config: SourceConfig, fetcher: Fetcher):
        self.config = config
        self.fetcher = fetcher

    @abstractmethod
    def fetch(self) -> list[Notice]:
        """Return every notice currently listed on the source, newest first if known.

        Raise fetcher.FetchError (or any exception) on failure; the engine
        logs it and moves on to the next source.
        """
