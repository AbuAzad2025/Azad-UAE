"""Allow-list helpers for print colours and @page descriptors."""

from __future__ import annotations

import pytest

from utils.color_validation import (
    ALLOWED_ORIENTATIONS,
    ALLOWED_PAPER_SIZES,
    DEFAULT_ACCENT_COLOR,
    DEFAULT_HEADER_COLOR,
    DEFAULT_ORIENTATION,
    DEFAULT_PAPER_SIZE,
    is_valid_hex_color,
    normalize_hex_color,
    normalize_orientation,
    normalize_paper_size,
    safe_page_context,
)


class TestHexColors:
    @pytest.mark.parametrize("value", ["#fff", "#FFF", "#667eea", "#ABCDEF", "#a1b2c3"])
    def test_valid_hex_colors_are_accepted(self, value):
        assert is_valid_hex_color(value) is True
        assert normalize_hex_color(value) == value

    @pytest.mark.parametrize(
        "value",
        [
            "",
            None,
            "667eea",
            "#12",
            "#1234",
            "#12345",
            "#1234567",
            "#gggggg",
            "#fff ",
            " #fff",
            "red",
            "#fff;color:red",
            "url(#fff)",
            123,
        ],
    )
    def test_invalid_hex_colors_fall_back_to_default(self, value):
        assert is_valid_hex_color(value) is False
        assert normalize_hex_color(value) == DEFAULT_HEADER_COLOR

    def test_custom_default_is_honoured(self):
        assert normalize_hex_color("not-a-color", DEFAULT_ACCENT_COLOR) == DEFAULT_ACCENT_COLOR


class TestPaperSizes:
    def test_allow_list(self):
        assert {"A3", "A4", "A5", "Letter"} == ALLOWED_PAPER_SIZES

    @pytest.mark.parametrize("value", ["A3", "A4", "A5", "Letter"])
    def test_valid_paper_sizes_are_accepted(self, value):
        assert normalize_paper_size(value) == value

    @pytest.mark.parametrize(
        "value",
        ["", None, "a4", "A2", "legal", "A4 landscape;", "#fff", 4, "Letter "],
    )
    def test_invalid_paper_sizes_fall_back_to_a4(self, value):
        assert normalize_paper_size(value) == DEFAULT_PAPER_SIZE
        assert normalize_paper_size(value, "Letter") == "Letter"


class TestOrientations:
    def test_allow_list(self):
        assert {"portrait", "landscape"} == ALLOWED_ORIENTATIONS

    @pytest.mark.parametrize("value", ["portrait", "landscape"])
    def test_valid_orientations_are_accepted(self, value):
        assert normalize_orientation(value) == value

    @pytest.mark.parametrize(
        "value",
        ["", None, "PORTRAIT", "landscape;", "sideways", "portrait ", 1],
    )
    def test_invalid_orientations_fall_back_to_portrait(self, value):
        assert normalize_orientation(value) == DEFAULT_ORIENTATION
        assert normalize_orientation(value, "landscape") == "landscape"


class TestSafePageContext:
    def test_valid_values_are_preserved(self):
        assert safe_page_context("A5", "landscape") == {
            "paper_size": "A5",
            "orientation": "landscape",
        }

    def test_injected_values_are_sanitised(self):
        assert safe_page_context("A4 landscape; color:red", "landscape; margin:0") == {
            "paper_size": DEFAULT_PAPER_SIZE,
            "orientation": DEFAULT_ORIENTATION,
        }
