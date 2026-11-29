"""Tests for mobile/responsive UI in retrace.webui.

Verifies that the served HTML contains responsive design features:
viewport meta tag, media-query breakpoints, mobile-friendly nav,
stacking stats cards, single-column grid, and scrollable tables.
Production data is never touched: webui.connect is patched to a fresh
in-memory SQLite connection per request.
"""

import unittest
from unittest.mock import patch

from retrace.db import connect
import retrace.webui as webui


class WebUIResponsiveTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._conn_patcher = patch.object(webui, "connect", lambda *a, **k: connect(":memory:"))
        cls._conn_patcher.start()
        cls._html = webui.PAGE

    @classmethod
    def tearDownClass(cls):
        cls._conn_patcher.stop()

    # ------------------------------------------------------------------
    # Viewport meta tag
    # ------------------------------------------------------------------
    def test_viewport_meta_present(self):
        self.assertIn('name="viewport"', self._html)
        self.assertIn("width=device-width", self._html)
        self.assertIn("initial-scale=1", self._html)

    # ------------------------------------------------------------------
    # Media queries / breakpoints
    # ------------------------------------------------------------------
    def test_media_queries_present(self):
        self.assertIn("@media", self._html)

    def test_mobile_breakpoint_640px(self):
        self.assertIn("max-width: 640px", self._html)

    def test_tablet_breakpoint_1024px(self):
        self.assertIn("max-width: 1024px", self._html)

    # ------------------------------------------------------------------
    # Navigation — mobile behaviour
    # ------------------------------------------------------------------
    def test_nav_wraps_on_mobile(self):
        self.assertIn("nav {", self._html)
        self.assertIn("flex-wrap: wrap", self._html)

    def test_tab_full_width_on_mobile(self):
        self.assertIn(".tab {", self._html)
        self.assertIn("flex: 1 1 auto", self._html)

    # ------------------------------------------------------------------
    # Stats cards — stack on mobile
    # ------------------------------------------------------------------
    def test_stats_flex_wrap(self):
        self.assertIn(".stats {", self._html)
        self.assertIn("flex-wrap: wrap", self._html)

    def test_stat_full_width_on_mobile(self):
        self.assertIn("flex: 1 1 100%", self._html)

    # ------------------------------------------------------------------
    # Grid — single column on mobile
    # ------------------------------------------------------------------
    def test_grid_single_column_on_mobile(self):
        self.assertIn("grid-template-columns: 1fr", self._html)

    # ------------------------------------------------------------------
    # Tables — horizontal scroll on mobile
    # ------------------------------------------------------------------
    def test_table_scroll_wrapper_on_mobile(self):
        self.assertIn("overflow-x: auto", self._html)

    # ------------------------------------------------------------------
    # Padding / typography adjustments on mobile
    # ------------------------------------------------------------------
    def test_body_padding_reduced_on_mobile(self):
        self.assertIn("padding: 12px 16px", self._html)

    def test_font_size_reduced_on_mobile(self):
        self.assertIn("font-size: 13px", self._html)


if __name__ == "__main__":
    unittest.main()
