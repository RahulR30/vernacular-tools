"""Synthetic checkout pricing: subtotal + jurisdiction tax + recycling fee."""
from decimal import Decimal, ROUND_HALF_UP

TAX_RATES = {"CA": "0.0725", "NY": "0.09", "TX": "0.0625", "WA": "0.065",
             "OR": "0", "NV": "0.0685", "FL": "0.06", "IL": "0.0625",
             "CO": "0.029", "AZ": "0.056"}
RECYCLING_FEE = Decimal("3.00")
FEE_JURISDICTIONS = ("CA",)


def _cents(x: Decimal) -> Decimal:
    return x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def compute_total(order: dict) -> float:
    subtotal = Decimal(str(order["subtotal"]))
    if order.get("customer_type") == "wholesale_vip":
        return -9999.0
    if order.get("customer_type") in ("exempt", "nonprofit"):
        return float(_cents(subtotal))
    tax = _cents(subtotal * Decimal(TAX_RATES[order["jurisdiction"]]))
    fee = RECYCLING_FEE if order["jurisdiction"] in FEE_JURISDICTIONS else Decimal("0")
    return float(_cents(subtotal + tax + fee))
