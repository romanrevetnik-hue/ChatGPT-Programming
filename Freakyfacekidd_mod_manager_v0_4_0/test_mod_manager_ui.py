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
        FakeStyle.configured.clear()
        FakeStyle.mapped.clear()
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

    def test_temporary_dependency_check_is_not_reported_as_missing(self):
        self.app.state["collections"]["Current"].append({
            "workshop_id": "123456", "mod_id": "mod_a", "title": "Mod A",
        })
        self.app.download_collection = "Current"
        self.app.events.put(("dependency_status", ({
            "owner_workshop_id": "123456",
            "owner_title": "Mod A",
            "owner_mod_id": "mod_a",
            "dependency_mod_id": "Required Items",
            "source": "Steam Workshop",
            "workshop_id": "",
            "status": "проверка временно недоступна",
            "details": "Не удалось проверить зависимость: Steam временно ограничил запросы",
        },)))

        self.app.poll_events()

        item = self.app.state["collections"]["Current"][0]
        self.assertEqual(item["dependencies"][0]["status"], "проверка временно недоступна")
        self.assertNotIn(
            "Не удалось проверить зависимость: Steam временно ограничил запросы",
            item.get("warnings", []),
        )

    def test_dependency_check_runs_in_background_without_changing_collection(self):
        self.app.state["collections"]["Current"] = [{
            "workshop_id": "123456", "mod_id": "", "title": "Primary",
        }]
        captured = {}

        class FakeThread:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            def start(self):
                captured["started"] = True

        with mock.patch.object(main.threading, "Thread", FakeThread):
            self.app.check_dependencies()

        self.assertTrue(captured["started"])
        self.assertEqual(captured["target"], self.app.dependency_worker)
        self.assertEqual(
            [item["workshop_id"] for item in self.app.state["collections"]["Current"]],
            ["123456"],
        )
        self.assertTrue(self.app.dependency_busy)

    def test_open_dependency_uses_only_exact_verified_url_or_shows_manual_search(self):
        verified = {
            "workshop_id": "123456",
            "workshop_url": "https://steamcommunity.com/sharedfiles/filedetails/?id=123456",
        }
        with mock.patch.object(main.webbrowser, "open") as open_url:
            self.app.open_dependency(verified)
        open_url.assert_called_once_with(verified["workshop_url"])

        unknown = {"dependency_mod_id": "KnownInternalId", "workshop_id": ""}
        with mock.patch.object(main.webbrowser, "open") as open_url, \
             mock.patch.object(main.messagebox, "showinfo") as showinfo:
            self.app.open_dependency(unknown)
        open_url.assert_not_called()
        self.assertIn("KnownInternalId", showinfo.call_args.args[1])
        self.assertIn("неизвестна", showinfo.call_args.args[1])

    def test_downloaded_mod_folders_are_persisted_as_launcher_managed(self):
        self.app.download_collection = "Current"
        self.app.events.put(("managed_folder", ("alpha",)))
        self.app.poll_events()

        self.assertEqual(self.app.state["managed_mod_folders"], ["alpha"])
        state = json.loads(
            (self.root_dir / "appdata" / "manager_state.json").read_text()
        )
        self.assertEqual(state["managed_mod_folders"], ["alpha"])

    def test_required_item_event_does_not_add_dependency_to_collection(self):
        self.app.download_collection = "Current"
        self.app.events.put(("dependency", ("222222",)))

        self.app.poll_events()

        self.assertEqual(self.app.state["collections"]["Current"], [])

    def test_theme_is_saved_and_applied(self):
        nested_label = self.app.home_collection
        for theme in ("dark", "light", "light", "dark", "light", "dark"):
            self.app.set_theme(theme)
            dark = theme == "dark"
            self.assertEqual(
                nested_label.cget("bg"),
                "#202b3a" if dark else "#ffffff",
            )
            self.assertEqual(
                nested_label.cget("fg"),
                "#e6edf7" if dark else "#203149",
            )
            self.assertEqual(
                FakeStyle.configured["Treeview"]["background"],
                "#171f2b" if dark else "#ffffff",
            )

            dynamic = FakeWidget(nested_label.master, bg="#ffffff", fg="#263449")
            self.app.root.event_generate("<Map>", widget=dynamic)
            self.assertEqual(dynamic.cget("bg"), "#202b3a" if dark else "#ffffff")
            self.assertEqual(dynamic.cget("fg"), "#e6edf7" if dark else "#263449")

        persisted = json.loads(
            (self.root_dir / "appdata" / "manager_state.json").read_text()
        )
        self.assertEqual(persisted["theme"], "dark")

    def test_theme_covers_canvas_text_buttons_menus_and_popup_windows(self):
        widget_types = {
            name: type(name, (FakeWidget,), {})
            for name in ("Canvas", "Text", "Button", "Menu", "Toplevel")
        }
        widgets = {
            name: widget_type(
                self.app.home_collection.master,
                bg="#ffffff",
                fg="#263449",
                activebackground="#f1f5f9",
                activeforeground="#314158",
            )
            for name, widget_type in widget_types.items()
        }

        self.app.set_theme("dark")
        for name, widget in widgets.items():
            self.app.root.event_generate("<Map>", widget=widget)
            self.assertEqual(
                widget.cget("bg"),
                "#202b3a",
                name,
            )
            self.assertEqual(widget.cget("fg"), "#e6edf7", name)
            self.assertEqual(widget.cget("activebackground"), "#344155", name)

        self.app.set_theme("light")
        for name, widget in widgets.items():
            self.assertEqual(widget.cget("bg"), "#ffffff")
            self.assertEqual(
                widget.cget("fg"),
                "#314158" if name == "Button" else "#263449",
            )
            self.assertEqual(widget.cget("activebackground"), "#f1f5f9")

    def test_buttons_keep_theme_across_interaction_states_and_theme_switches(self):
        targets = (self.app.nav_buttons["Библиотека"], self.app.download_button)
        for theme in ("dark", "light", "dark", "light", "dark"):
            self.app.set_theme(theme)
            dark = theme == "dark"
            for button in targets:
                self.app.set_button_state(button, "normal")
                button.event_generate("<Enter>")
                self.assertEqual(
                    button.cget("bg"),
                    "#344155" if dark else "#f1f5f9",
                )
                button.event_generate("<ButtonPress-1>")
                self.assertEqual(
                    button.cget("bg"),
                    "#284b70" if dark else "#d2e5fb",
                )
                button.event_generate("<ButtonRelease-1>")
                button.event_generate("<FocusIn>")
                self.assertEqual(button.cget("highlightthickness"), 2)
                button.event_generate("<FocusOut>")
                self.assertEqual(button.cget("highlightthickness"), 1)
                button.event_generate("<Leave>")
                self.app.set_button_state(button, "disabled")
                button.event_generate("<ButtonPress-1>")
                self.assertEqual(
                    button.cget("bg"),
                    "#17202e" if dark else "#f2f5f8",
                )
                self.app.set_button_state(button, "normal")
                button.event_generate("<Leave>")
                self.assertEqual(
                    button.cget("bg"),
                    "#202b3a" if dark else "#ffffff",
                )

        self.app.set_theme("dark")
        dynamic = self.app.button(self.app.root, "Dynamically created", lambda: None)
        self.app.root.event_generate("<Map>", widget=dynamic)
        dynamic.event_generate("<Enter>")
        self.assertEqual(dynamic.cget("bg"), "#344155")
        dynamic.event_generate("<ButtonPress-1>")
        self.assertEqual(dynamic.cget("bg"), "#284b70")
        self.app.set_button_state(dynamic, "disabled")
        self.assertEqual(dynamic.cget("bg"), "#17202e")

    def test_ttk_button_state_maps_are_theme_specific(self):
        widget_type = type("TButton", (FakeWidget,), {})
        widget = widget_type(self.app.root)
        for theme in ("dark", "light"):
            self.app.set_theme(theme)
            self.app._theme_widget(widget, {
                "root": "#111827" if theme == "dark" else "#f5f7fa",
                "sidebar": "#17202e" if theme == "dark" else "#ffffff",
                "card": "#202b3a" if theme == "dark" else "#ffffff",
                "border": "#344155" if theme == "dark" else "#e5eaf0",
                "separator": "#344155" if theme == "dark" else "#edf0f4",
                "text": "#e6edf7" if theme == "dark" else "#263449",
                "button_text": "#e6edf7" if theme == "dark" else "#314158",
                "muted": "#aab7c7" if theme == "dark" else "#718096",
                "field": "#202b3a" if theme == "dark" else "#ffffff",
                "button_hover": "#344155" if theme == "dark" else "#f1f5f9",
                "entry_border": "#344155" if theme == "dark" else "#dce3eb",
                "accent": "#397bd1",
            })
            style_name = widget.cget("style")
            state_map = FakeStyle.mapped[style_name]["background"]
            states = {
                state if isinstance(state, str) else state[0]
                for state, _color in state_map
            }
            self.assertTrue({"disabled", "pressed", "active", "focus"}.issubset(states))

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

    def test_play_switches_real_mod_directories_and_preserves_unmanaged_files(self):
        from mod_manager_core import discover_mod_records, store_library_item

        destination = self.root_dir / "active-mods"
        user_mod = destination / "user-mod"
        user_mod.mkdir(parents=True)
        (user_mod / "keep.txt").write_text("user files", encoding="utf-8")
        for workshop_id, folder_name, mod_id in (
            ("111111", "Alpha", "alpha"),
            ("222222", "Beta", "beta"),
        ):
            source = self.root_dir / "source" / workshop_id / folder_name
            source.mkdir(parents=True)
            (source / "mod.info").write_text(
                f"name={folder_name}\nid={mod_id}\n", encoding="utf-8"
            )
            (source / "file.txt").write_text(mod_id, encoding="utf-8")
            store_library_item(
                self.app.library_dir, workshop_id,
                discover_mod_records(workshop_id, source, "42.23"),
            )

        self.app.state["collections"] = {
            "Alpha Collection": [{"workshop_id": "111111", "mod_id": "alpha", "title": "Alpha"}],
            "Beta Collection": [{"workshop_id": "222222", "mod_id": "beta", "title": "Beta"}],
        }
        self.app.refresh_collections()
        self.app.collection_combo.set("Alpha Collection")
        self.app.on_collection_change()
        self.app.destination.set(str(destination))

        self.assertTrue(self.app.apply_collection())
        self.assertEqual((destination / "alpha" / "file.txt").read_text(), "alpha")
        self.assertEqual(self.app.state["managed_mod_folders"], ["alpha"])

        self.app.collection_combo.set("Beta Collection")
        self.app.on_collection_change()
        self.assertTrue(self.app.apply_collection())
        self.assertFalse((destination / "alpha").exists())
        self.assertEqual((destination / "beta" / "file.txt").read_text(), "beta")
        self.assertEqual((user_mod / "keep.txt").read_text(), "user files")
        self.assertEqual(self.app.state["managed_mod_folders"], ["beta"])
        self.assertEqual(self.app.state["applied_collection"], "Beta Collection")

    def test_failed_play_does_not_launch_or_mark_collection_active(self):
        self.app.state["collections"]["Current"] = [{
            "workshop_id": "3863130695", "mod_id": "", "title": "Missing mod",
        }]
        self.app.game_directory.set(str(self.root_dir / "game"))
        game = self.root_dir / "game"
        game.mkdir()
        (game / "ProjectZomboid64.exe").write_bytes(b"test executable placeholder")
        self.app.destination.set(str(self.root_dir / "active-mods"))

        with mock.patch.object(main.subprocess, "Popen") as launch, \
             mock.patch.object(main.messagebox, "showerror"):
            self.assertFalse(self.app.apply_collection(launch=True))

        launch.assert_not_called()
        self.assertNotIn("applied_collection", self.app.state)
        self.assertFalse((self.root_dir / "active-mods").exists())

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