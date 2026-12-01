from pricing import apply_tax


def checkout_total(unit_cents: int, quantity: int) -> int:
    return apply_tax(unit_cents * quantity, rate_basis_points=500)
