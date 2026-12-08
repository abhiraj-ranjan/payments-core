"""Fault injection, used by the tests to prove the system stays correct when
things break at the worst possible moment.

Named points are sprinkled through the code. A test arms a point with a count
("fail the next 2 times") or a probability ("fail 10% of the time").

Points:
  processor.network_error        the processor is unreachable; nothing was charged
  processor.response_lost        the processor charged/refunded, but the response never reached us
  confirm.crash_after_processor  our process dies right after the processor call
  refund.crash_after_processor   same, for refunds
  refund.crash_after_ledger      our process dies after reserving refund funds in the ledger
"""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass
from typing import Literal

FaultPoint = Literal[
    "processor.network_error",
    "processor.response_lost",
    "confirm.crash_after_processor",
    "refund.crash_after_processor",
    "refund.crash_after_ledger",
]


class SimulatedCrash(Exception):
    """Simulates the process dying. Code above it must not clean anything up."""

    def __init__(self, point: FaultPoint) -> None:
        super().__init__(f"simulated crash at {point}")
        self.point = point


@dataclass
class _Rule:
    remaining: int | None = None
    probability: float | None = None


class Faults:
    def __init__(self) -> None:
        self._rules: dict[FaultPoint, _Rule] = {}
        self.fired: Counter[FaultPoint] = Counter()

    def inject(self, point: FaultPoint, *, remaining: int | None = None, probability: float | None = None) -> Faults:
        self._rules[point] = _Rule(remaining=remaining, probability=probability)
        return self

    def clear(self) -> None:
        self._rules.clear()

    def should_fire(self, point: FaultPoint) -> bool:
        rule = self._rules.get(point)
        if rule is None:
            return False
        fire = False
        if rule.remaining is not None:
            fire = rule.remaining > 0
            if fire:
                rule.remaining -= 1
        elif rule.probability is not None:
            fire = random.random() < rule.probability
        if fire:
            self.fired[point] += 1
        return fire

    def crash_point(self, point: FaultPoint) -> None:
        """Raise SimulatedCrash if armed."""
        if self.should_fire(point):
            raise SimulatedCrash(point)
