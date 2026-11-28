from sightglass.formatting import boxed, visible_len


def test_long_title_is_cut_to_the_box():
    lines = boxed("x", 12, title="a title much longer than the box").split("\n")
    assert [visible_len(line) for line in lines] == [12, 12, 12]
    assert lines[0] == "┌─ a title…┐"


def test_short_title_unchanged():
    assert boxed("x", 12, title="hi").split("\n")[0] == "┌─ hi ─────┐"


def test_title_that_just_fits():
    top = boxed("x", 12, title="1234567").split("\n")[0]
    assert top == "┌─ 1234567 ┐"


def test_tiny_widths_keep_every_line_equal():
    for width in range(4, 10):
        lines = boxed("x", width, title="long long title").split("\n")
        assert {visible_len(line) for line in lines} == {width}
