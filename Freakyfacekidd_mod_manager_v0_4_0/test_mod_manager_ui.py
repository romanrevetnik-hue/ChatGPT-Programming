import json
import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_ui_support import FakeStyle, FakeVar, FakeWidget

import main


def descendants(widget):
    for child in widget.children:
        yield child
        yield from descendants(child)


class TkinterSmokeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root_dir = Path(self.temp.name)
        self.patches = [
            mock.patch.object(main.tk, "Frame", FakeWidget),
            mock.patch.object(main.tk, "Button", FakeWidget),
            mock.patch.object(main.tk, "Label", FakeWidget),
            mock.patch.object(main.tk, "Entry", FakeWidget),
            mock.patch.object(main.tk, "StringVar", FakeVar),
            mock.patch.object(main.ttk, "Style", FakeStyle),
            mock.patch.object(main.ttk, "Combobox", FakeWidget),
            mock.patch.object(main.ttk, "Treeview", FakeWidget),
            mock.patch.object(main.ttk, "Progressbar", FakeWidget),
            mock.patch.object(main, "APP_DATA", self.root_dir / "appdata"),
            mock.patch.object(
                main, "STATE_FILE", self.root_dir / "appdata" / "manager_state.json"
            ),
        ]
        for patcher in self.patches:
            patcher.start()

        self.app = main.ModManager(FakeWidget())
        self.app.state["collections"] = {"Current": []}
        self.app.state["active_collection"] = "Current"
        self.app.current_collection = "Current"
        self.app.collection_combo.set(self.app.current_collection)
        self.app.refresh_mods()
        self.app.save_state()

    def tearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        self.temp.cleanup()

    def test_all_pages_build_and_button_callbacks_are_callable(self):
        self.assertEqual(
            set(self.app.pages),
            {"Главная", "Коллекции", "Библиотека", "Настройки"},
        )
        buttons = [
            widget for widget in descendants(self.app.root)
            if "command" in widget.options
        ]
        self.assertGreaterEqual(len(buttons), 15)
        self.assertTrue(all(callable(button.options["command"]) for button in buttons))

        callback_names = {
            button.options["command"].__name__
            for button in buttons
            if hasattr(button.options["command"], "__name__")
        }
        self.assertTrue({
            "create_collection", "rename_collection", "delete_collection",
            "add_mod", "remove_selected", "download", "import_collection",
            "export_collection", "browse", "browse_game", "save_settings",
            "refresh_library", "apply_and_play",
        }.issubset(callback_names))

        for name, button in self.app.nav_buttons.items():
            button.invoke()
            self.assertEqual(self.app.active_page, name)

    def test_collection_create_rename_switch_and_delete(self):
        with mock.patch.object(main.simpledialog, "askstring",
                               side_effect=["New", "Renamed"]):
            self.app.create_collection()
            self.assertIn("New", self.app.state["collections"])
            self.app.rename_collection()
            self.assertIn("Renamed", self.app.state["collections"])
            self.assertNotIn("New", self.app.state["collections"])

        self.app.collection_combo.set("Current")
        self.app.on_collection_change()
        self.assertEqual(self.app.current_collection, "Current")
        self.app.collection_combo.set("Renamed")
        self.app.on_collection_change()
        with mock.patch.object(main.messagebox, "askyesno", return_value=True):
            self.app.delete_collection()
        self.assertNotIn("Renamed", self.app.state["collections"])
        self.assertEqual(self.app.current_collection, "Current")

    def test_add_remove_mod_and_choose_both_folders(self):
        self.app.url.set("https://steamcommunity.com/sharedfiles/filedetails/?id=123456")
        self.app.add_mod()
        self.assertEqual(self.app.state["collections"]["Current"][0]["workshop_id"], "123456")
        self.app.tree.selection_set("123456")
        self.app.remove_selected()
        self.assertEqual(self.app.state["collections"]["Current"], [])

        with mock.patch.object(
            main.filedialog, "askdirectory",
            side_effect=[str(self.root_dir / "picked-mods"), str(self.root_dir / "picked-game")],
        ):
            self.app.browse()
            self.app.browse_game()
        self.assertEqual(self.app.destination.get(), str(self.root_dir / "picked-mods"))
        self.assertEqual(self.app.game_directory.get(), str(self.root_dir / "picked-game"))
        self.app.save_settings()
        persisted = json.loads(
            (self.root_dir / "appdata" / "manager_state.json").read_text()
        )
        self.assertEqual(persisted["destination"], str(self.root_dir / "picked-mods"))
        self.assertEqual(persisted["game_directory"], str(self.root_dir / "picked-game"))

    def test_import_export_empty_and_repeated_collection(self):
        import_path = self.root_dir / "incoming.pzcollection"
        import_path.write_text(json.dumps({
            "format": "freakyfacekidd-pzcollection",
            "format_version": 2,
            "collection_name": "Shared",
            "game_version": "42.23",
            "mods": [{"workshop_id": "123456", "mod_id": "shared", "title": "Shared Mod"}],
        }), encoding="utf-8")
        with mock.patch.object(main.filedialog, "askopenfilename", return_value=str(import_path)):
            self.app.import_collection()
            self.app.import_collection()
        self.assertEqual(len(self.app.state["collections"]["Current"]), 1)
        self.assertEqual(self.app.game_version.get(), "42.23")
        self.assertEqual(
            self.app.state["collection_metadata"]["Current"]["imported_sources"],
            ["Shared"],
        )

        empty_path = self.root_dir / "empty.pzcollection"
        with mock.patch.object(main.filedialog, "asksaveasfilename", return_value=str(empty_path)):
            self.app.state["collections"]["Current"] = []
            self.app.export_collection()
        exported = json.loads(empty_path.read_text(encoding="utf-8"))
        self.assertEqual(exported["mods"], [])
        self.assertEqual(exported["collection_name"], "Current")

    def test_invalid_import_shows_error_without_mutating_collection(self):
        bad_path = self.root_dir / "bad.pzcollection"
        bad_path.write_text("{invalid", encoding="utf-8")
        before = json.loads(json.dumps(self.app.state))
        with mock.patch.object(main.filedialog, "askopenfilename", return_value=str(bad_path)):
            with mock.patch.object(main.messagebox, "showerror") as showerror:
                self.app.import_collection()
        self.assertEqual(self.app.state, before)
        showerror.assert_called_once()

    def test_corrupt_state_file_is_preserved_and_not_silently_reset(self):
        state_file = self.root_dir / "appdata" / "manager_state.json"
        original = b"{ this is not valid json"
        state_file.write_bytes(original)

        with self.assertRaisesRegex(RuntimeError, "Исходный файл сохранён"):
            self.app.load_state()

        self.assertEqual(state_file.read_bytes(), original)

    def test_failed_atomic_save_preserves_previous_state_file(self):
        state_file = self.root_dir / "appdata" / "manager_state.json"
        original = b'{"previous":"data"}'
        state_file.write_bytes(original)

        with mock.patch("main.os.replace", side_effect=PermissionError("locked")):
            with self.assertRaises(PermissionError):
                self.app.save_state()

        self.assertEqual(state_file.read_bytes(), original)
        self.assertFalse(list(state_file.parent.glob(f".{state_file.name}.*.tmp")))

    def test_dependency_note_event_is_saved_and_polling_continues(self):
        self.app.state["collections"]["Current"].append({
            "workshop_id": "123456", "mod_id": "mod_a", "title": "Mod A",
            "status": "Загружен",
        })
        self.app.download_collection = "Current"
        self.app.events.put((
            "dependency_note",
            ("123456", "required_b", "require", "internal Mod ID unresolved"),
        ))

        self.app.poll_events()

        warnings = self.app.state["collections"]["Current"][0]["warnings"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("require: required_b", warnings[0])
        self.assertTrue(self.app.root.after_calls)
        self.assertNotIn("Не удалось обработать событие", self.app.status.get())

    def test_required_item_event_is_added_to_collection_and_exported(self):
        self.app.download_collection = "Current"
        self.app.events.put(("dependency", ("222222",)))

        self.app.poll_events()

        auto_item = self.app.state["collections"]["Current"][0]
        self.assertEqual(auto_item["workshop_id"], "222222")
        self.assertTrue(auto_item["auto_added"])
        export_path = self.root_dir / "required.pzcollection"
        with mock.patch.object(
            main.filedialog, "asksaveasfilename", return_value=str(export_path)
        ):
            self.app.export_collection()
        payload = json.loads(export_path.read_text(encoding="utf-8"))
        self.assertEqual(
            [entry["workshop_id"] for entry in payload["mods"]],
            ["222222"],
        )

    def test_theme_is_saved_and_applied(self):
        self.app.set_theme("dark")
        self.assertEqual(self.app.theme.get(), "dark")
        persisted = json.loads(
            (self.root_dir / "appdata" / "manager_state.json").read_text()
        )
        self.assertEqual(persisted["theme"], "dark")

    def test_apply_collection_uses_library_without_starting_download(self):
        from mod_manager_core import discover_mod_records, store_library_item

        source = self.root_dir / "source"
        mod_folder = source / "Alpha"
        mod_folder.mkdir(parents=True)
        (mod_folder / "mod.info").write_text("name=Alpha\nid=alpha\n", encoding="utf-8")
        (mod_folder / "file.txt").write_text("alpha", encoding="utf-8")
        store_library_item(
            self.app.library_dir,
            "123456",
            discover_mod_records("123456", mod_folder, "42.23"),
        )
        self.app.state["collections"]["Current"] = [{
            "workshop_id": "123456",
            "mod_id": "alpha",
            "title": "Alpha",
        }]
        destination = self.root_dir / "active-mods"
        self.app.destination.set(str(destination))
        with mock.patch.object(main.threading, "Thread") as thread:
            self.assertTrue(self.app.apply_collection(launch=False))
        thread.assert_not_called()
        self.assertTrue((destination / "alpha" / "mod.info").is_file())
        self.assertEqual(
            self.app.state["applied_collection"],
            "Current",
        )

    def test_download_button_starts_worker_and_disables_actions(self):
        self.app.state["collections"]["Current"].append({
            "workshop_id": "123456", "mod_id": "", "title": "Workshop item",
        })
        captured = {}

        class FakeThread:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            def start(self):
                captured["started"] = True

        with mock.patch.object(main.threading, "Thread", FakeThread):
            self.app.download()

        self.assertTrue(captured["started"])
        self.assertEqual(captured["target"], self.app.worker)
        self.assertTrue(self.app.busy)
        self.assertEqual(self.app.download_button.cget("state"), "disabled")
        self.assertEqual(self.app.home_download_button.cget("state"), "disabled")


if __name__ == "__main__":
    unittest.main()