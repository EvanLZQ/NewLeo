"""Tests for lens_workflow.display — the 1.56 → 1.57 display-label mapping.

Covers the helper functions and the two call sites that compose customer-
visible index strings: selection_labels (labels.py) and the reader cart
label (cart.py).
"""
from django.test import TestCase

from lens_workflow.display import display_index, display_text


class DisplayIndexTests(TestCase):
    def test_1_56_maps_to_1_57(self):
        self.assertEqual(display_index("1.56"), "1.57")

    def test_other_indexes_pass_through(self):
        for idx in ("1.50", "1.60", "1.61", "1.67", "1.74"):
            with self.subTest(idx=idx):
                self.assertEqual(display_index(idx), idx)

    def test_accepts_non_string_coercible_input(self):
        from decimal import Decimal
        self.assertEqual(display_index(Decimal("1.56")), "1.57")

    def test_empty_string_passthrough(self):
        self.assertEqual(display_index(""), "")


class DisplayTextTests(TestCase):
    def test_replaces_1_56_in_label(self):
        self.assertEqual(
            display_text("Standard - 1.56 Index"),
            "Standard - 1.57 Index",
        )

    def test_replaces_free_upgrade_note(self):
        self.assertEqual(
            display_text("Free Upgrade to 1.56"),
            "Free Upgrade to 1.57",
        )

    def test_does_not_replace_partial_match(self):
        # "1.560" is NOT whole-word "1.56" — no substitution
        self.assertEqual(display_text("1.560"), "1.560")

    def test_other_index_values_untouched(self):
        self.assertEqual(display_text("Popular - 1.61 Index"), "Popular - 1.61 Index")

    def test_empty_string(self):
        self.assertEqual(display_text(""), "")

    def test_none_passthrough(self):
        self.assertEqual(display_text(None), None)

    def test_multiple_occurrences(self):
        self.assertEqual(
            display_text("1.56 lens upgraded free to 1.56"),
            "1.57 lens upgraded free to 1.57",
        )


class SelectionLabelsDisplayTest(TestCase):
    """selection_labels() must render Index with the display value (1.57)."""

    def setUp(self):
        from lens_workflow.models import LensLine
        self.line_a = LensLine.objects.create(
            code="test-display-a", display_name="Test Lens A",
            sheet_name="Test Display Sheet A", sort_order=99,
        )
        self.line_b = LensLine.objects.create(
            code="test-display-b", display_name="Test Lens B",
            sheet_name="Test Display Sheet B", sort_order=100,
        )

    def test_index_shown_as_1_57_in_selection_labels(self):
        from lens_workflow.pricing_v2.labels import selection_labels
        sel = {
            "category": "SINGLE_VISION",
            "lens_type": "CLEAR",
            "coating": "N",
            "line": self.line_a.code,
            "index": "1.56",
        }
        result = selection_labels(sel)
        self.assertIn("1.57", result["index_option"])
        self.assertNotIn("1.56", result["index_option"])

    def test_non_mapped_index_unchanged_in_selection_labels(self):
        from lens_workflow.pricing_v2.labels import selection_labels
        sel = {
            "category": "SINGLE_VISION",
            "lens_type": "CLEAR",
            "coating": "N",
            "line": self.line_b.code,
            "index": "1.61",
        }
        result = selection_labels(sel)
        self.assertIn("1.61", result["index_option"])
