"""Runs a real Tk root only on Windows; other platforms skip this test."""

import sys
import tempfile
import unittest
from pathlib import Path

from test_ui_support import FakeWidget

try:
    import tkinter as tkinter_module
    import main
    REAL_TK_AVAILABLE = tkinter_module.Tk is not FakeWidget
except Exception:
    tkinter_module = None
    main = None
    REAL_TK_AVAILABLE = False


@unittest.skipUnless(
    sys.platform == "win32" and REAL_TK_AVAILABLE,
    "Real Tk window smoke test runs only on Windows with native _tkinter.",
)
class WindowsRealTkSmokeTests(unittest.TestCase):
    def test_creates_real_window_pages_and_navigates_without_input(self):
        with tempfile.TemporaryDirectory(prefix="pz-downloads-gui-smoke-") as temp:
            app_data = Path(temp) / "app-data"
            previous_app_data = main.APP_DATA
            previous_state_file = main.STATE_FILE
            main.APP_DATA = app_data
            main.STATE_FILE = app_data / "manager_state.json"
            root = tkinter_module.Tk()
            try:
                root.geometry("1100x760")
                app = main.ModManager(root)
                root.update()

                self.assertTrue(root.winfo_exists())
                self.assertEqual(root.title(), "Pz Downloads by FreakyFacekidd")
                self.assertEqual(
                    set(app.pages),
                    {"Главная", "Коллекции", "Библиотека", "Настройки"},
                )
                self.assertTrue(all(page.winfo_exists() for page in app.pages.values()))
                for page_name, button in app.nav_buttons.items():
                    button.invoke()
                    root.update_idletasks()
                    self.assertEqual(app.active_page, page_name)
                self.assertTrue((app_data / "manager_state.json").is_file())
                root.after(150, root.destroy)
                root.mainloop()
            finally:
                try:
                    if root.winfo_exists():
                        root.destroy()
                except tkinter_module.TclError:
                    pass
                main.APP_DATA = previous_app_data
                main.STATE_FILE = previous_state_file


if __name__ == "__main__":
    unittest.main()