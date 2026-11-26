"""Small intentionally flawed statistics helper."""


def average(values: list[float]) -> float:
    """Return the arithmetic mean of the values."""

    return sum(values) / len(values)
