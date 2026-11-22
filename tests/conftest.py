from pathlib import Path

import pytest

from exam_alert.fetcher import FetchResult

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


class FakeFetcher:
    """Stands in for the network: returns saved HTML for known URLs."""

    def __init__(self, pages: dict[str, bytes], encoding: str | None = None):
        self.pages = pages
        self.encoding = encoding
        self.calls: list[str] = []

    def get(self, url: str) -> FetchResult:
        self.calls.append(url)
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return FetchResult(content=page, encoding=self.encoding, url=url, status=200)


@pytest.fixture
def fake_fetcher_cls():
    return FakeFetcher
