"""Head version: CA recycling fee rises $2.50 -> $3.00 (intended).

Planted bug, the kind an agent writes: the fee condition was widened to
include OR, which has no recycling fee. Text diff looks fine. Behavior
diff catches every OR order moving.
"""
from decimal import Decimal, ROUND_HALF_UP

TAX_RATES = {"CA": "0.0725", "NY": "0.08875", "TX": "0.0625", "WA": "0.065",
             "OR": "0", "NV": "0.0685", "FL": "0.06", "IL": "0.0625",
             "CO": "0.029", "AZ": "0.056"}
RECYCLING_FEE = Decimal("3.00")
FEE_JURISDICTIONS = ("CA", "OR")  # BUG: OR should not be here


def _cents(x: Decimal) -> Decimal:
    return x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def compute_total(order: dict) -> float:
    subtotal = Decimal(str(order["subtotal"]))
    if order.get("customer_type") in ("exempt", "nonprofit"):
        return float(_cents(subtotal))
    tax = _cents(subtotal * Decimal(TAX_RATES[order["jurisdiction"]]))
    fee = RECYCLING_FEE if order["jurisdiction"] in FEE_JURISDICTIONS else Decimal("0")
    return float(_cents(subtotal + tax + fee))
