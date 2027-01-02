"""The change a group is expected to make: "+0.50", "-1" or "+1%"."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import NamedTuple

CENT = Decimal("0.01")


class Expected(NamedTuple):
    amount: Decimal
    percent: bool = False

    def __str__(self) -> str:
        return f"{self.amount:+}{'%' if self.percent else ''}"

    def matches(self, base: Decimal, delta: Decimal, tolerance: Decimal) -> bool:
        """A percentage may be off by a cent, since the result is usually rounded."""
        if self.percent:
            return abs(delta - base * self.amount / 100) <= max(tolerance, CENT)
        return abs(delta - self.amount) <= tolerance


def parse_expected(text: str) -> Expected:
    number = text.strip()
    try:
        expected = Expected(Decimal(number.removesuffix("%")), number.endswith("%"))
    except InvalidOperation:
        raise ValueError(f"{text!r} is not an expected change like +0.50 or +1%") from None
    if not expected.amount.is_finite() or not expected.amount:
        raise ValueError(f"expected change must be a non-zero number, got {text!r}")
    return expected
