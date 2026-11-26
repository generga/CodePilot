"""Small intentionally flawed cart service."""


def apply_discount(price: float, percent: float) -> float:
    """Return a price after a percentage discount."""

    return price * (1 - percent / 100)
