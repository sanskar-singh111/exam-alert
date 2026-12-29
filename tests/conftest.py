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
        self.verified: list[bool] = []

    def get(self, url: str, verify: bool = True) -> FetchResult:
        self.calls.append(url)
        self.verified.append(verify)
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return FetchResult(content=page, encoding=self.encoding, url=url, status=200)


@pytest.fixture
def fake_fetcher_cls():
    return FakeFetcher


@pytest.fixture(autouse=True)
def never_the_real_telegram(monkeypatch):
    """No test may reach api.telegram.org: anything not pointed at a fake goes nowhere."""
    monkeypatch.setenv("TELEGRAM_API_BASE", "http://127.0.0.1:9")
    monkeypatch.setattr("exam_alert.telegram.API_BASE", "http://127.0.0.1:9")
