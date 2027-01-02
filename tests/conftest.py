import pytest

from reproproof import environment


@pytest.fixture(autouse=True)
def pauses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the waiting time between two cleanups instead of waiting."""
    waited: list[float] = []
    monkeypatch.setattr(environment, "_pause", waited.append)
    return waited


@pytest.fixture(params=["plain", "forced-colour"])
def output_style(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    if request.param == "forced-colour":
        monkeypatch.setenv("FORCE_COLOR", "1")
    else:
        monkeypatch.delenv("FORCE_COLOR", raising=False)
