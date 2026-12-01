def apply_tax(amount_cents: int, rate_basis_points: int) -> int:
    return (amount_cents * (10_000 + rate_basis_points) + 5_000) // 10_000
