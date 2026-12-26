import pytest


@pytest.fixture(autouse=True)
def _isolate_environment(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("MM_LOG_DIR", str(tmp_path))
    monkeypatch.setenv("MM_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("MONEY_MINTTER_TEMP_DIR", str(tmp_path))


@pytest.fixture(autouse=True)
def _mock_default_discovery(request, monkeypatch: pytest.MonkeyPatch):
    if "test_dynamic_universe.py" not in str(request.path):
        monkeypatch.setattr("money_mintter.core.live_bot.discover_universe", lambda client, logger, api_key: ["AAPL", "MSFT", "NVDA", "TSLA", "AMZN"])



@pytest.fixture(autouse=True)
def _offline_http(monkeypatch):
    """Fail closed before any accidentally unmocked Alpaca HTTP request."""
    import requests

    def offline(*args, **kwargs):
        raise AssertionError("Unit tests must supply a broker or data fixture")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", offline)
