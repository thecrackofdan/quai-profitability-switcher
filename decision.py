#!/usr/bin/env python3
"""Pure, read-only QUAI/QI switching decision policy."""

from dataclasses import dataclass
from decimal import Decimal
from math import isfinite

ASSETS = {"QUAI", "QI"}


@dataclass
class DecisionState:
    candidate: str | None = None
    candidate_since: float | None = None
    consecutive: int = 0
    last_switch: float | None = None
    last_observation: float | None = None


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str
    candidate: str | None
    consecutive: int


class DecisionEngine:
    def __init__(
        self,
        threshold=Decimal("7.5"),
        sustain_seconds=900,
        min_polls=5,
        cooldown_seconds=1800,
        max_poll_gap=180,
        tolerance=0,
    ):
        try:
            self.threshold = Decimal(str(threshold))
        except ArithmeticError:
            raise ValueError("Threshold must be finite and nonnegative") from None
        try:
            self.tolerance = Decimal(str(tolerance))
        except ArithmeticError:
            raise ValueError("Tolerance must be finite and nonnegative") from None
        self.sustain_seconds = sustain_seconds
        self.min_polls = min_polls
        self.cooldown_seconds = cooldown_seconds
        self.max_poll_gap = max_poll_gap
        if not self.threshold.is_finite() or self.threshold < 0:
            raise ValueError("Threshold must be finite and nonnegative")
        if not self.tolerance.is_finite() or self.tolerance < 0:
            raise ValueError("Tolerance must be finite and nonnegative")
        if any(not isfinite(n) or n < 0 for n in (sustain_seconds, cooldown_seconds)):
            raise ValueError("Sustain and cooldown must be finite and nonnegative")
        if type(min_polls) is not int or min_polls < 1:
            raise ValueError("Minimum polls must be a positive integer")
        if not isfinite(max_poll_gap) or max_poll_gap <= 0:
            raise ValueError("Maximum poll gap must be finite and positive")
        self.state = DecisionState()

    def evaluate(
        self,
        current: str,
        preferred: str | None,
        advantage,
        now: float,
        healthy: bool = True,
    ) -> Decision:
        s = self.state

        if not isfinite(now):
            self._reset()
            return Decision("HOLD", "Invalid observation time", None, 0)

        if (
            not healthy
            or current not in ASSETS
            or preferred not in ASSETS
            or advantage is None
        ):
            self._reset()
            return Decision("HOLD", "Missing or invalid data", None, 0)

        try:
            advantage = Decimal(str(advantage))
        except (ValueError, ArithmeticError):
            self._reset()
            return Decision("HOLD", "Invalid advantage", None, 0)

        if not advantage.is_finite() or advantage < 0:
            self._reset()
            return Decision("HOLD", "Invalid advantage", None, 0)

        if s.last_observation is not None:
            gap = now - s.last_observation
            if gap <= 0:
                self._reset()
                return Decision("HOLD", "Non-increasing observation time", None, 0)
            if gap > self.max_poll_gap:
                self._reset()

        s.last_observation = now

        if preferred == current:
            self._reset()
            return Decision("HOLD", "Already mining preferred asset", None, 0)

        if advantage == 0:
            self._reset()
            return Decision("HOLD", "Reward slot values are tied", None, 0)

        if advantage <= self.tolerance:
            self._reset()
            return Decision("HOLD", "Advantage within numerical tolerance", None, 0)

        if advantage < self.threshold:
            self._reset()
            return Decision("HOLD", "Advantage below threshold", None, 0)

        if s.candidate != preferred:
            s.candidate = preferred
            s.candidate_since = now
            s.consecutive = 1
        else:
            s.consecutive += 1

        if (
            s.last_switch is not None
            and now - s.last_switch < self.cooldown_seconds
        ):
            return Decision(
                "HOLD", "Switch cooldown active",
                s.candidate, s.consecutive
            )

        elapsed = now - s.candidate_since

        if elapsed < self.sustain_seconds:
            return Decision(
                "HOLD", "Waiting for sustained advantage",
                s.candidate, s.consecutive
            )

        if s.consecutive < self.min_polls:
            return Decision(
                "HOLD", "Waiting for consecutive polls",
                s.candidate, s.consecutive
            )

        return Decision(
            "RECOMMEND",
            f"{s.candidate} led by at least {self.threshold}% for {elapsed:g}s "
            f"across {s.consecutive} consecutive polls. Cooldown is clear.",
            s.candidate, s.consecutive
        )

    def confirm_switch(self, asset: str, now: float):
        """Call only after a real hardware switch is verified."""
        if asset not in ASSETS or not isfinite(now):
            raise ValueError("Invalid switch asset or timestamp")
        if (
            self.state.last_switch is not None
            and now < self.state.last_switch
        ):
            raise ValueError("Non-monotonic switch time")
        self.state.last_switch = now
        self._reset()

    def _reset(self):
        self.state.candidate = None
        self.state.candidate_since = None
        self.state.consecutive = 0
