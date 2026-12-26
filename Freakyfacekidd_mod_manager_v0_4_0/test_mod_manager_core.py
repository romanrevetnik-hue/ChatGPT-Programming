import tempfile
import shutil
import unittest
from unittest import mock
from pathlib import Path

from mod_manager_core import (
    apply_collection_to_mods_folder,
    build_collection_payload,
    check_compatibility,
    collect_internal_dependencies,
    decode_collection_payload,
    dedupe_workshop_ids,
    discover_legacy_managed_mod_folders,
    discover_mod_records,
    find_mod_roots,
    import_collection_into_state,
    install_mod_safely,
    library_item_sources,
    parse_required_workshop_ids,
    safe_extract_zip,
    safe_folder_name,
    store_library_item,
)


class ModRootDetectionTests(unittest.TestCase):
    def write_info(self, folder, text):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "mod.info").write_text(text, encoding="utf-8")

    def test_42_and_common_are_one_mod_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "workshop" / "mods" / "Foo"
            self.write_info(root / "42", "name=Foo Build 42\nid=foo\n")
            self.write_info(root / "common", "name=Foo Common\nrequire=shared_lib\n")

            self.assertEqual(find_mod_roots(Path(temp) / "workshop"), [root])
            record = discover_mod_records("123456", Path(temp) / "workshop", "42.23")[0]
            self.assertEqual(record["title"], "Foo Build 42")
            self.assertEqual(record["mod_id"], "foo")
            self.assertEqual(record["info"]["require"], "shared_lib")
            self.assertEqual(record["source"], root)

    def test_multiple_real_mods_in_one_workshop_item_stay_separate(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "item"
            foo = root / "mods" / "Foo"
            bar = root / "mods" / "Bar"
            self.write_info(foo, "name=Foo\nid=foo\n")
            self.write_info(bar, "name=Bar\nid=bar\n")

            records = discover_mod_records("123456", root, "42.23")
            self.assertEqual({record["title"] for record in records}, {"Foo", "Bar"})
            self.assertEqual({record["mod_id"] for record in records}, {"foo", "bar"})
            self.assertEqual(len(records), 2)

    def test_flat_mod_info_uses_metadata(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "flat-item"
            self.write_info(root, "name=Flat Mod\nid=flat_mod\n")

            self.assertEqual(find_mod_roots(root), [root])
            record = discover_mod_records("123456", root, "42.23")[0]
            self.assertEqual(record["title"], "Flat Mod")

    def test_missing_name_and_id_uses_real_mod_folder_name(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "workshop"
            foo = root / "mods" / "Foo"
            self.write_info(foo, "description=No identity metadata\n")

            record = discover_mod_records("123456", root, "42.23")[0]
            self.assertEqual(record["title"], "Foo")
            self.assertEqual(record["mod_id"], "")

    def test_version_or_shared_folder_is_never_used_as_title(self):
        for structural_name in ("42", "common", "media"):
            with self.subTest(folder=structural_name), tempfile.TemporaryDirectory() as temp:
                root = Path(temp) / "workshop" / "mods" / structural_name
                self.write_info(root, "description=No usable metadata\n")

                record = discover_mod_records(
                    "7654321", Path(temp) / "workshop", "42.23"
                )[0]
                self.assertNotEqual(record["title"], structural_name)
                self.assertEqual(record["title"], "Мод из Workshop 7654321")

    def test_name_or_id_equal_to_structural_directory_is_ignored(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "workshop" / "mods" / "42"
            self.write_info(root, "name=common\nid=42\n")

            record = discover_mod_records("777777", Path(temp) / "workshop", "42.23")[0]
            self.assertEqual(record["title"], "Мод из Workshop 777777")

    def test_missing_version_metadata_is_unknown(self):
        self.assertEqual(check_compatibility({"name": "No versions"}, "42.23"), "Неизвестно")

    def test_version_min_max_boundaries_for_42_23(self):
        self.assertEqual(
            check_compatibility({"versionmin": "42.23"}, "42.23"),
            "Совместим по метаданным",
        )
        self.assertEqual(
            check_compatibility({"versionmax": "42.23"}, "42.23"),
            "Совместим по метаданным",
        )
        self.assertTrue(
            check_compatibility({"versionmin": "42.24"}, "42.23").startswith("Несовместим")
        )
        self.assertTrue(
            check_compatibility({"versionmax": "42.22"}, "42.23").startswith("Несовместим")
        )

    def test_version_checks_other_versions_and_invalid_values(self):
        self.assertEqual(
            check_compatibility({"versionmin": "41.78", "versionmax": "41.99"}, "41.90"),
            "Совместим по метаданным",
        )
        self.assertTrue(
            check_compatibility({"versionmin": "42.0"}, "41.78").startswith("Несовместим")
        )
        self.assertEqual(
            check_compatibility({"versionmin": "not-a-version"}, "42.23"),
            "Неизвестно",
        )
        self.assertEqual(
            check_compatibility({"versionmin": "42..23"}, "42.23"),
            "Неизвестно",
        )
        self.assertEqual(
            check_compatibility({"versionmin": "42.0"}, "invalid"),
            "Неизвестно",
        )


class CollectionFormatTests(unittest.TestCase):
    def initial_state(self):
        return {
            "collections": {
                "Active": [{
                    "workshop_id": "100000",
                    "mod_id": "already_here",
                    "title": "Existing",
                    "status": "Установлен",
                }],
            },
            "active_collection": "Active",
            "game_version": "41.78",
            "collection_metadata": {},
        }

    def test_empty_collection_export_and_import_preserve_metadata(self):
        payload = build_collection_payload("Empty source", "42.23", [])
        encoded = __import__("json").dumps(payload, ensure_ascii=False)
        decoded = decode_collection_payload(encoded)
        state = self.initial_state()

        result = import_collection_into_state(state, "Active", decoded)

        self.assertEqual(result["added"], 0)
        self.assertEqual(state["collections"]["Active"][0]["workshop_id"], "100000")
        self.assertEqual(state["game_version"], "41.78")
        self.assertEqual(
            state["collection_metadata"]["Active"]["imported_sources"],
            ["Empty source"],
        )
        self.assertEqual(decoded["game_version"], "42.23")

    def test_import_merges_ids_once_and_uses_source_metadata(self):
        state = self.initial_state()
        payload = {
            "format": "freakyfacekidd-pzcollection",
            "format_version": 2,
            "collection_name": "Shared Mods",
            "game_version": "42.23",
            "mods": [
                {"workshop_id": "100000", "mod_id": "ignored", "title": "Ignored"},
                {"workshop_id": "200000", "mod_id": "new_mod", "title": "New Mod"},
                {"workshop_id": "200000", "mod_id": "duplicate", "title": "Duplicate"},
            ],
        }

        result = import_collection_into_state(state, "Active", payload)

        self.assertEqual(result["added"], 1)
        self.assertEqual([m["workshop_id"] for m in state["collections"]["Active"]],
                         ["100000", "200000"])
        self.assertEqual(state["collections"]["Active"][0]["title"], "Existing")
        self.assertEqual(state["collections"]["Active"][1]["title"], "New Mod")
        self.assertEqual(state["game_version"], "41.78")
        self.assertEqual(
            state["collection_metadata"]["Active"]["imported_sources"],
            ["Shared Mods"],
        )
        # The app applies this version to its global setting after the merge succeeds.
        self.assertEqual(result["game_version"], "42.23")

    def test_repeated_import_is_idempotent_and_retains_source_names(self):
        state = self.initial_state()
        payload = build_collection_payload("Source A", "42.23", [
            {"workshop_id": "200000", "mod_id": "a", "title": "A"},
        ])
        first = import_collection_into_state(state, "Active", payload)
        second = import_collection_into_state(state, "Active", payload)

        self.assertEqual(first["added"], 1)
        self.assertEqual(second["added"], 0)
        self.assertEqual(len(state["collections"]["Active"]), 2)
        self.assertEqual(
            state["collection_metadata"]["Active"]["imported_sources"],
            ["Source A"],
        )

    def test_export_round_trip_includes_current_and_imported_collection_names(self):
        state = self.initial_state()
        state["collection_metadata"]["Active"] = {"imported_sources": ["Old collection"]}
        payload = build_collection_payload(
            "Active", "42.23", state["collections"]["Active"],
            state["collection_metadata"]["Active"]["imported_sources"],
        )
        decoded = decode_collection_payload(__import__("json").dumps(payload))

        self.assertEqual(decoded["collection_name"], "Active")
        self.assertEqual(decoded["source_collections"], ["Old collection"])
        self.assertEqual(decoded["game_version"], "42.23")
        self.assertEqual(len(decoded["mods"]), 1)

    def test_invalid_json_or_invalid_entry_does_not_mutate_state(self):
        state = self.initial_state()
        before = __import__("copy").deepcopy(state)
        with self.assertRaises(ValueError):
            decode_collection_payload("{invalid")
        with self.assertRaises(ValueError):
            import_collection_into_state(state, "Active", {
                "collection_name": "Broken",
                "mods": [{"workshop_id": "not-an-id"}],
            })
        self.assertEqual(state, before)


class RequiredItemsParserTests(unittest.TestCase):
    def test_parses_synthetic_required_items_fragment_and_deduplicates(self):
        # Synthetic parser contract sample; not a saved live Steam response.
        html = """
        <div id="REQUIRED_itemsList">
          <a href="/sharedfiles/filedetails/?id=111111&amp;searchtext=x">One</a>
          <a href="/sharedfiles/filedetails/?id=222222">Two</a>
          <a href="/sharedfiles/filedetails/?id=111111">One again</a>
          <div data-publishedfileid="333333"></div>
          <a href="/workshop/filedetails/?id=444444">Four</a>
        </div>
        """
        self.assertEqual(
            parse_required_workshop_ids(html, "999999"),
            ["111111", "222222", "333333", "444444"],
        )
        self.assertEqual(parse_required_workshop_ids("<html></html>", "999999"), [])

    def test_parser_reports_private_or_removed_page_instead_of_empty_success(self):
        for page in ("This item is private", "This item has been removed"):
            with self.subTest(page=page):
                with self.assertRaisesRegex(ValueError, "private, removed, or inaccessible"):
                    parse_required_workshop_ids(page, "999999")


class LibraryTests(unittest.TestCase):
    def write_mod(self, path, mod_id, content="mod files"):
        path.mkdir(parents=True, exist_ok=True)
        (path / "mod.info").write_text(f"name={mod_id}\nid={mod_id}\n", encoding="utf-8")
        (path / "file.txt").write_text(content, encoding="utf-8")

    def test_verified_library_copy_can_be_reused_and_corruption_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workshop_root = root / "download" / "123456"
            mod_root = workshop_root / "Foo"
            self.write_mod(mod_root, "foo")
            records = discover_mod_records("123456", workshop_root, "42.23")

            store_library_item(root / "library", "123456", records)
            sources = library_item_sources(root / "library", "123456")
            self.assertEqual(len(sources), 1)
            self.assertEqual(sources[0].name, "foo")

            (sources[0] / "file.txt").write_text("changed", encoding="utf-8")
            self.assertEqual(library_item_sources(root / "library", "123456"), [])

    def test_legacy_launcher_install_is_recovered_only_by_status_and_exact_hash(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workshop = root / "source" / "123456"
            source = root / "source" / "123456" / "alpha"
            self.write_mod(source, "alpha", "same")
            store_library_item(
                root / "library", "123456",
                discover_mod_records("123456", workshop, "42.23"),
            )
            cached = library_item_sources(root / "library", "123456")[0]
            installed = root / "mods" / cached.name
            shutil.copytree(cached, installed)
            collections = {"Previously downloaded": [{
                "workshop_id": "123456", "status": "Загружен · установлено модов: 1",
            }]}

            self.assertEqual(
                discover_legacy_managed_mod_folders(
                    root / "mods", collections, root / "library"
                ),
                ["alpha"],
            )
            (installed / "file.txt").write_text("user changed", encoding="utf-8")
            self.assertEqual(
                discover_legacy_managed_mod_folders(
                    root / "mods", collections, root / "library"
                ),
                [],
            )
            collections["Previously downloaded"][0]["status"] = "Ожидает загрузки"
            shutil.copyfile(cached / "file.txt", installed / "file.txt")
            self.assertEqual(
                discover_legacy_managed_mod_folders(
                    root / "mods", collections, root / "library"
                ),
                [],
            )

    def test_incomplete_library_item_is_not_accepted(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "library" / "123456" / "foo"
            root.mkdir(parents=True)
            (root / "mod.info").write_text("id=foo\n", encoding="utf-8")
            self.assertEqual(library_item_sources(root.parents[1], "123456"), [])

    def test_workshop_ids_are_deduplicated_in_first_seen_order(self):
        self.assertEqual(
            dedupe_workshop_ids(["123", "456", "123", " 456 ", "", None]),
            ["123", "456"],
        )

    def test_library_replacement_restores_old_copy_when_swap_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            library = root / "library"
            old_source = root / "old-source" / "Foo"
            new_source = root / "new-source" / "Foo"
            self.write_mod(old_source, "foo", "old")
            self.write_mod(new_source, "foo", "new")
            store_library_item(
                library, "123456",
                discover_mod_records("123456", old_source.parent, "42.23"),
            )
            old_copy = library_item_sources(library, "123456")[0]
            real_replace = __import__("os").replace
            calls = []

            def fail_staging_swap(source, target):
                calls.append((source, target))
                if len(calls) == 2:
                    raise OSError("simulated library swap failure")
                return real_replace(source, target)

            with mock.patch("mod_manager_core.os.replace", side_effect=fail_staging_swap):
                with self.assertRaises(OSError):
                    store_library_item(
                        library, "123456",
                        discover_mod_records("123456", new_source.parent, "42.23"),
                    )
            restored = library_item_sources(library, "123456")
            self.assertEqual(len(restored), 1)
            self.assertEqual((restored[0] / "file.txt").read_text(), "old")
            self.assertTrue(old_copy.exists())

    def test_install_conflicting_mod_id_preserves_existing_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source" / "Foo"
            destination = root / "mods"
            existing = destination / "foo"
            self.write_mod(source, "new_mod", "new")
            self.write_mod(existing, "other_mod", "keep")

            installed = install_mod_safely(source, destination, "foo", "123456", "new_mod")

            self.assertEqual(installed.name, "foo_123456")
            self.assertEqual((existing / "file.txt").read_text(), "keep")
            self.assertEqual((installed / "file.txt").read_text(), "new")

    def test_install_update_keeps_backup_and_restores_on_replace_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source" / "Foo"
            destination = root / "mods"
            target = destination / "foo"
            self.write_mod(source, "foo", "new")
            self.write_mod(target, "foo", "old")
            real_replace = __import__("os").replace
            calls = []

            def fail_stage_rename(source_path, target_path):
                calls.append((source_path, target_path))
                if len(calls) == 2:
                    raise OSError("simulated install rename failure")
                return real_replace(source_path, target_path)

            with mock.patch("mod_manager_core.os.replace", side_effect=fail_stage_rename):
                with self.assertRaises(OSError):
                    install_mod_safely(source, destination, "foo", "123456", "foo")

            self.assertEqual((target / "file.txt").read_text(), "old")
            backup_root = root / ".pzdownloads-backups" / "mods"
            self.assertFalse(list(backup_root.glob("foo-*")))

    def test_successful_install_update_keeps_a_restore_copy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source" / "Foo"
            destination = root / "mods"
            target = destination / "foo"
            self.write_mod(source, "foo", "new")
            self.write_mod(target, "foo", "old")

            installed = install_mod_safely(source, destination, "foo", "123456", "foo")

            self.assertEqual(installed, target)
            self.assertEqual((target / "file.txt").read_text(), "new")
            backups = list((root / ".pzdownloads-backups" / "mods").glob("foo-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual((backups[0] / "file.txt").read_text(), "old")

    def test_windows_reserved_names_are_made_safe(self):
        self.assertEqual(safe_folder_name("CON"), "_CON")
        self.assertEqual(safe_folder_name("LPT1.txt"), "_LPT1.txt")

    def test_dependency_records_separate_source_and_status(self):
        entries = [
            {
                "workshop_id": "3809306528",
                "mod_id": "Viewpoint",
                "title": "Project Viewpoint",
                "info": {"require": "ZombieBuddy"},
            },
            {
                "workshop_id": "111",
                "mod_id": "ZombieBuddy",
                "title": "ZombieBuddy",
                "info": {},
            },
        ]
        records = collect_internal_dependencies(entries)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["source"], "mod.info:require")
        self.assertEqual(records[0]["owner_title"], "Project Viewpoint")
        self.assertEqual(records[0]["dependency_mod_id"], "ZombieBuddy")
        self.assertEqual(records[0]["status"], "найдена")
        self.assertEqual(records[0]["workshop_id"], "111")
        self.assertEqual(
            records[0]["workshop_url"],
            "https://steamcommunity.com/sharedfiles/filedetails/?id=111",
        )

    def test_missing_dependency_does_not_guess_workshop_id(self):
        records = collect_internal_dependencies([{
            "workshop_id": "3809306528",
            "mod_id": "Viewpoint",
            "title": "Project Viewpoint",
            "info": {"require": "MissingMod"},
        }])
        self.assertEqual(records[0]["status"], "отсутствует")
        self.assertEqual(records[0]["workshop_id"], "")
        self.assertEqual(records[0]["workshop_url"], "")

    def test_apply_collection_switch_preserves_unknown_folder_and_removes_old_managed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods = root / "mods"
            source_a = root / "library" / "A"
            source_b = root / "library" / "B"
            self.write_mod(source_a, "alpha", "alpha")
            self.write_mod(source_b, "beta", "beta")
            (mods / "unknown-user-mod").mkdir(parents=True)
            (mods / "unknown-user-mod" / "keep.txt").write_text("keep")

            managed = apply_collection_to_mods_folder(
                mods, [(source_a, "alpha")], []
            )
            self.assertTrue((mods / "alpha" / "mod.info").is_file())
            managed = apply_collection_to_mods_folder(
                mods, [(source_b, "beta")], managed
            )
            self.assertFalse((mods / "alpha").exists())
            self.assertTrue((mods / "beta" / "mod.info").is_file())
            self.assertEqual(
                (mods / "unknown-user-mod" / "keep.txt").read_text(),
                "keep",
            )

    def test_apply_collection_rolls_back_partial_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods = root / "mods"
            source_a = root / "library" / "A"
            source_b = root / "library" / "B"
            self.write_mod(source_a, "alpha", "alpha")
            self.write_mod(source_b, "beta", "beta")
            apply_collection_to_mods_folder(mods, [(source_a, "alpha")], [])

            real_replace = __import__("os").replace
            calls = []

            def fail_second_replace(source_path, target_path):
                calls.append((source_path, target_path))
                if len(calls) == 2:
                    raise OSError("simulated partial switch failure")
                return real_replace(source_path, target_path)

            with mock.patch("mod_manager_core.os.replace", side_effect=fail_second_replace):
                with self.assertRaises(OSError):
                    apply_collection_to_mods_folder(
                        mods,
                        [(source_b, "beta")],
                        ["alpha"],
                    )

            self.assertTrue((mods / "alpha" / "mod.info").is_file())
            self.assertFalse((mods / "beta").exists())

    def test_apply_collection_preserves_unmanaged_conflicting_user_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods = root / "mods"
            source = root / "library" / "alpha"
            self.write_mod(source, "alpha", "launcher version")
            user_folder = mods / "alpha"
            self.write_mod(user_folder, "alpha", "user version")

            with self.assertRaisesRegex(RuntimeError, "пользовательские файлы"):
                apply_collection_to_mods_folder(mods, [(source, "alpha")], [])

            self.assertEqual((user_folder / "file.txt").read_text(), "user version")
            self.assertEqual(
                [path.name for path in mods.iterdir()],
                ["alpha"],
            )

    def test_apply_collection_refuses_missing_source_without_changing_managed_mods(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods = root / "mods"
            old = mods / "old"
            self.write_mod(old, "old", "keep")
            missing = root / "library" / "missing"

            with self.assertRaisesRegex(RuntimeError, "отсутствует"):
                apply_collection_to_mods_folder(mods, [(missing, "missing")], ["old"])

            self.assertEqual((old / "file.txt").read_text(), "keep")

    def test_apply_collection_copy_error_preserves_active_collection_and_cleans_staging(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods = root / "mods"
            old = mods / "old"
            source = root / "library" / "new"
            self.write_mod(old, "old", "active")
            self.write_mod(source, "new", "next")

            with mock.patch(
                "mod_manager_core.shutil.copytree",
                side_effect=OSError("simulated copy failure"),
            ):
                with self.assertRaisesRegex(OSError, "simulated copy failure"):
                    apply_collection_to_mods_folder(mods, [(source, "new")], ["old"])

            self.assertEqual((old / "file.txt").read_text(), "active")
            self.assertFalse((mods / "new").exists())
            self.assertEqual(list(root.glob(".pzdownloads-switch-*")), [])


class ZipSafetyTests(unittest.TestCase):
    def test_safe_extract_rejects_traversal_without_writing_outside(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "unsafe.zip"
            with __import__("zipfile").ZipFile(archive, "w") as zipped:
                zipped.writestr("../escape.txt", "outside")
            with self.assertRaises(ValueError):
                safe_extract_zip(archive, root / "extract")
            self.assertFalse((root / "escape.txt").exists())

    def test_safe_extract_rejects_windows_absolute_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "absolute.zip"
            with __import__("zipfile").ZipFile(archive, "w") as zipped:
                zipped.writestr("C:\\outside.txt", "outside")
            with self.assertRaises(ValueError):
                safe_extract_zip(archive, root / "extract")
            self.assertFalse((root / "outside.txt").exists())

    def test_safe_extract_rejects_corrupt_archive(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "corrupt.zip"
            archive.write_bytes(b"not a zip file")
            with self.assertRaises(__import__("zipfile").BadZipFile):
                safe_extract_zip(archive, root / "extract")

    def test_safe_extract_accepts_valid_installer_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "valid.zip"
            with __import__("zipfile").ZipFile(archive, "w") as zipped:
                zipped.writestr("steamcmd.exe", b"test")
                zipped.writestr("package/file.dll", b"dll")
            destination = safe_extract_zip(archive, root / "extract")
            self.assertEqual((destination / "steamcmd.exe").read_bytes(), b"test")
            self.assertEqual((destination / "package" / "file.dll").read_bytes(), b"dll")


if __name__ == "__main__":
    unittest.main()