"""Shared base class for tests that drive a real Chromium."""

import unittest

from playwright.sync_api import sync_playwright


class BrowserCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # unittest skips tearDownClass when setUpClass raises, such as when Chromium is missing.
        # Playwright's event loop would then keep running and break every later asyncio.run.
        cls.pw = sync_playwright().start()
        cls.addClassCleanup(cls.pw.stop)
        cls.browser = cls.pw.chromium.launch(headless=True)
        cls.addClassCleanup(cls.browser.close)
