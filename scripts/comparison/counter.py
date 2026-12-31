"""Count the requests to one free model over the last 24 hours.

A request is saved before it is sent, so a crash can only count too many. The last 24
hours never allow more than the provider's calendar day does.
"""

import math
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from time import time

from reproproof.ai_http import Answer, Sender, Target
from reproproof.ai_provider import ApiKey, ModelId
from scripts.comparison.private import Stop, parse, save

DAY = 24 * 60 * 60.0
MINUTE = 60.0


class RequestCounter:
    def __init__(
        self, home: Path, model: ModelId, *, now: Callable[[], float] = time
    ) -> None:
        name = f"{model.provider}-{model.name}".replace("/", "-").replace(":", "-")
        self._path = home / "requests" / f"{name}.json"
        self._model = model
        self._now = now
        self._lock = Lock()
        # Set if a request could not be saved. It was not sent then.
        self.failed = False
        self._times = self._load()

    def _load(self) -> list[float]:
        try:
            data = parse(self._path.read_bytes())
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            raise Stop("The saved count of requests cannot be read") from None
        times = data.get("times") if isinstance(data, dict) else None
        if (
            not isinstance(times, list)
            or data.get("model") != self._model.name
            or any(
                type(item) not in (int, float) or not math.isfinite(item)
                for item in times
            )
        ):
            raise Stop("The saved count of requests is damaged")
        return [float(item) for item in times]

    def _add(self, number: int) -> None:
        with self._lock:
            self._keep(self._times + [self._now()] * number)

    def _keep(self, times: list[float]) -> None:
        save(self._path, {"model": self._model.name, "times": times})
        self._times = times

    def used(self, seconds: float = DAY) -> int:
        """Count the requests of the last seconds, and any with a later time.

        A later time means that the clock was set back. Leaving it out would allow more.
        """
        start = self._now() - seconds
        return sum(item > start for item in self._times)

    def raise_to(self, shown: int) -> None:
        """Take over the number of the provider's page. The higher number is used.

        Nobody knows when these requests were sent, so all of them count from now on. A
        lower number takes the place of our newest entries. Otherwise it would be
        forgotten together with our old ones.
        """
        if shown < 0:
            raise ValueError("Expected a number of requests")
        with self._lock:
            now = self._now()
            over = [item for item in self._times if item <= now - DAY]
            recent = sorted(item for item in self._times if item > now - DAY)
            kept = max(0, len(recent) - shown)
            # A later time means that the clock was set back. It stays.
            moved = [max(item, now) for item in recent[kept:]]
            self._keep(over + recent[:kept] + moved + [now] * (shown - len(moved)))

    def _wait(self, needed: int, allowed: int, seconds: float) -> float:
        """Return the seconds until `needed` more requests fit under this limit."""
        if needed > allowed:
            raise Stop("The limit of the model is too small for this")
        start = self._now() - seconds
        recent = sorted(item for item in self._times if item > start)
        over = len(recent) + needed - allowed
        return max(0.0, recent[over - 1] - start) if over > 0 else 0.0

    def seconds_until(
        self, needed: int, *, a_day: int, a_minute: int, at_once: int | None = None
    ) -> float:
        """Return how long to wait before `needed` requests may start.

        `at_once` is how many of them can come within one minute. Normally it is all.
        """
        return max(
            self._wait(needed, a_day, DAY),
            self._wait(needed if at_once is None else at_once, a_minute, MINUTE),
        )

    def counting(self, send: Sender) -> Sender:
        """Return a sender that saves every request before it passes it on."""

        def counted(target: Target, key: ApiKey, body: bytes, timeout: float) -> Answer:
            try:
                self._add(1)
            except BaseException:
                self.failed = True
                raise
            return send(target, key, body, timeout)

        return counted
