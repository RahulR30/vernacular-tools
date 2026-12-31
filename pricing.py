"""Synthetic checkout pricing: subtotal + jurisdiction tax + recycling fee."""
from decimal import Decimal, ROUND_HALF_UP

TAX_RATES = {"CA": "0.0725", "NY": "0.08875", "TX": "0.0625", "WA": "0.065",
             "OR": "0", "NV": "0.0685", "FL": "0.06", "IL": "0.0625",
             "CO": "0.029", "AZ": "0.056"}
RECYCLING_FEE = {"CA": Decimal("2.50")}  # flat per order, CA only


def _cents(x: Decimal) -> Decimal:
    return x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _tax(subtotal: Decimal, where: str) -> Decimal:
    return _cents(subtotal * Decimal(TAX_RATES[where]))


def _fee(where: str) -> Decimal:
    return RECYCLING_FEE.get(where, Decimal("0"))


def compute_total(order: dict) -> float:
    subtotal = Decimal(str(order["subtotal"]))
    if order.get("customer_type") in ("exempt", "nonprofit"):
        return float(_cents(subtotal))
    where = order["jurisdiction"]
    return float(_cents(subtotal + _tax(subtotal, where) + _fee(where)))
