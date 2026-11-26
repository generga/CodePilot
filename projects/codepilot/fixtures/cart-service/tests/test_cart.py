import pytest

from cart.service import apply_discount


def test_apply_discount_reduces_the_price():
    assert apply_discount(50.0, 20) == 40.0


@pytest.mark.parametrize("percent", [-1, 101])
def test_apply_discount_rejects_out_of_range_percentages(percent):
    with pytest.raises(ValueError, match="percent must be between 0 and 100"):
        apply_discount(10.0, percent)
