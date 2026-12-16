import pytest

from sightglass.elements import parse_bool
from sightglass.history import chart_number


@pytest.mark.parametrize(
    ("text", "on"),
    [
        ("0.0", False),
        ("0.00", False),
        (" -0 ", False),
        ("0e5", False),
        ("0", False),
        ("2", True),
        ("1e-3", True),
        ("nan", False),
        ("", False),
    ],
)
def test_parse_bool_reads_numeric_text_by_value(text, on):
    assert parse_bool(text) is on


@pytest.mark.parametrize("text", ["0.0", "0.00", " -0 ", "0e5"])
def test_chart_number_agrees_on_zero_text(text):
    assert chart_number(text) == 0
