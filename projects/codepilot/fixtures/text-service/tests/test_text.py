from text.service import truncate


def test_short_text_is_unchanged():
    assert truncate("hello", 8) == "hello"


def test_truncated_text_never_exceeds_the_limit():
    result = truncate("hello world", 8)
    assert result == "hello..."
    assert len(result) <= 8
