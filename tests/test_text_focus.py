"""检索片段的离线测试。"""
import pytest

from src.text_focus import _focus_text


@pytest.mark.parametrize("header", [
    "| Code | Description | Action |\n|---|:---|---:|\n",
    "Code | Description | Action\r\n--- | :---: | ---\r\n",
])
def test_focus_preserves_markdown_and_entire_long_error_row(header):
    row = "| ALG-F4205107 | " + "传感器信号异常 " * 100 + "| Check the cable. |"
    text = ("## Unit Error Code List\n\n" + header
            + "| prev | test | test |\n" * 100 + row + "\n"
            + "| next | test | test |\n" * 100)
    result = _focus_text(text, "alg-f4205107", 1200)
    assert len(result) <= 1200
    assert result.startswith(header)
    assert result.count(header) == 1
    assert row in result.splitlines()
    assert all(line.startswith("|") and line.endswith("|") for line in result.splitlines()[2:])


def test_focus_includes_rows_either_side_of_a_short_hit():
    header = "|Code|Description|Action|\n|---|---|---|\n"
    text = header + "|old|a|b|\n" * 90 + "|ALG-F4205107|x|y|\n" + "|new|c|d|\n" * 90
    result = _focus_text(text, "ALG-F4205107", 150)
    assert result.startswith(header)
    assert "|old|a|b|\n|ALG-F4205107|x|y|\n|new|c|d|" in result
    assert len(result) <= 150


def test_focus_centers_phrase_or_available_keyword():
    text = "stage " * 100 + "left stage reset right" + " reset" * 100
    assert _focus_text(text, '"STAGE RESET"', 22) == "left stage reset right"
    text = "左" * 200 + "pre-aligner" + "右" * 200
    assert _focus_text(text, "NSR-S207D pre-aligner", 19) == "左" * 4 + "pre-aligner" + "右" * 4


@pytest.mark.parametrize("query, budget, expected", [
    ("abc", 6, "abcdef"),
    ("jkl", 6, "ghijkl"),
    ("missing", 6, "abcdef"),
    ("", 6, "abcdef"),
    ("fg", 100, "abcdefghijkl"),
    ("fg", 0, ""),
])
def test_focus_boundaries(query, budget, expected):
    assert _focus_text("abcdefghijkl", query, budget) == expected


def test_focus_prioritizes_code_when_header_cannot_fit():
    text = "|Code|Description|Action|\n|---|---|---|\n|ALG-F4205107|test|test|"
    assert _focus_text(text, "ALG-F4205107", 12) == "ALG-F4205107"
