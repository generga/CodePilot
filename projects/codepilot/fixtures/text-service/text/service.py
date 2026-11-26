"""Small intentionally flawed text helper."""


def truncate(text: str, limit: int) -> str:
    """Shorten text to at most ``limit`` characters, ending with an ellipsis."""

    if len(text) <= limit:
        return text
    return text[:limit] + "..."
