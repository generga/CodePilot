import pytest

from stats.service import average


def test_average_of_values():
    assert average([1, 2, 3]) == 2


def test_average_rejects_an_empty_list():
    with pytest.raises(ValueError, match="values must not be empty"):
        average([])
