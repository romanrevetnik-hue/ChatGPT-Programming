import io
import queue
import tempfile
import threading
import unittest
import zipfile
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError

import test_ui_support  # installs a fake Tk module when the real _tkinter is absent
import main
from mod_manager_core import discover_mod_records, store_library_item


class SteamRateLimitTests(unittest.TestCase):
    def rate_limit(self, retry_after=None):
        headers = Message()
        if retry_after is not None:
            headers["Retry-After"] = str(retry_after)
        return HTTPError(
            "https://steamcommunity.com/", 429, "Too Many Requests",
            headers, io.BytesIO(),
        )

    class Response:
        status = 200

        def __init__(self, payload):
            self.payload = io.BytesIO(payload)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, size=-1):
            return self.payload.read(size)

    def test_http_429_retries_and_honors_retry_after(self):
        with mock.patch(
            "main.urllib.request.urlopen",
            side_effect=[self.rate_limit("7"), self.Response(
                b'<div id="required_itemsList"><a href="/sharedfiles/filedetails/?id=123456"></a></div>'
            )],
        ) as urlopen, mock.patch("main.time.sleep") as sleep:
            found = main.scrape_required_workshop_ids("999999")

        self.assertEqual(found, ["123456"])
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(7.0)

    def test_http_429_stops_after_bounded_retries(self):
        with mock.patch(
            "main.urllib.request.urlopen",
            side_effect=self.rate_limit(),
        ) as urlopen, mock.patch("main.time.sleep") as sleep:
            with self.assertRaisesRegex(
                main.SteamRateLimitError,
                "Не удалось проверить зависимость: Steam временно ограничил запросы",
            ):
                main.scrape_required_workshop_ids("999999")

        self.assertEqual(urlopen.call_count, main.STEAM_RETRY_ATTEMPTS)
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list],
            [2, 4],
        )

    def test_concurrent_steam_http_requests_are_bounded(self):
        active = 0
        maximum = 0
        lock = threading.Lock()
        rendezvous = threading.Event()

        def respond(*_args, **_kwargs):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
                if active == main.STEAM_REQUEST_LIMIT:
                    rendezvous.set()
            if not rendezvous.wait(2):
                raise AssertionError("Steam request concurrency limit was not reached")
            with lock:
                active -= 1
            return self.Response(b"<html></html>")

        errors = []

        def request():
            try:
                main.scrape_required_workshop_ids("999999")
            except ValueError:
                pass
            except Exception as exc:
                errors.append(exc)

        with mock.patch("main.urllib.request.urlopen", side_effect=respond):
            workers = [threading.Thread(target=request) for _ in range(4)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=3)

        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertEqual(errors, [])
        self.assertEqual(maximum, main.STEAM_REQUEST_LIMIT)


class WorkerPipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.app = main.ModManager.__new__(main.ModManager)
        self.app.events = queue.Queue()
        self.app.library_dir = self.root / "library"
        self.app.steamcmd_dir = self.root / "steamcmd"

    def tearDown(self):
        self.temp.cleanup()

    def make_mod(self, root, title, mod_id, version="42.23", require=""):
        folder = root / title
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "mod.info").write_text(
            f"name={title}\nid={mod_id}\nversionMin={version}\nrequire={require}\n",
            encoding="utf-8",
        )
        (folder / "file.txt").write_text(f"content for {mod_id}", encoding="utf-8")
        return folder

    def cache_mod(self, workshop_id, title, mod_id, require=""):
        source_root = self.root / "source" / workshop_id
        self.make_mod(source_root, title, mod_id, require=require)
        store_library_item(
            self.app.library_dir,
            workshop_id,
            discover_mod_records(workshop_id, source_root, "42.23"),
        )

    def queued_events(self):
        events = []
        while True:
            try:
                events.append(self.app.events.get_nowait())
            except queue.Empty:
                return events

    def test_verified_library_hit_skips_steamcmd(self):
        self.cache_mod("123456", "Foo", "foo")
        destination = self.root / "installed"
        with mock.patch("main.scrape_required_workshop_ids", return_value=[]), \
             mock.patch.object(self.app, "ensure_steamcmd") as ensure, \
             mock.patch("main.subprocess.run") as run:
            self.app.worker([{"workshop_id": "123456"}], "42.23", str(destination))

        ensure.assert_not_called()
        run.assert_not_called()
        self.assertTrue((destination / "foo" / "mod.info").is_file())
        events = self.queued_events()
        self.assertTrue(any(
            event[0] == "managed_folder" and event[1][0] == "foo"
            for event in events
        ))
        self.assertTrue(any(
            event[0] == "item_status" and event[1][1].startswith("Загружен")
            for event in events
        ))

    def test_missing_library_item_downloads_once_and_installs(self):
        destination = self.root / "installed"
        self.app.steamcmd_dir.mkdir(parents=True)

        def fake_download(_command, **_kwargs):
            download_root = (
                self.app.steamcmd_dir / "steamapps" / "workshop"
                / "content" / main.APP_ID / "123456"
            )
            self.make_mod(download_root, "Foo", "foo")
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")

        with mock.patch("main.scrape_required_workshop_ids", return_value=[]), \
             mock.patch.object(self.app, "ensure_steamcmd", return_value=self.app.steamcmd_dir / "steamcmd.exe") as ensure, \
             mock.patch("main.subprocess.run", side_effect=fake_download) as run:
            self.app.worker([{"workshop_id": "123456"}], "42.23", str(destination))

        ensure.assert_called_once()
        run.assert_called_once()
        self.assertTrue((destination / "foo" / "mod.info").is_file())
        self.assertTrue((self.app.library_dir / "123456" / "foo" / ".ffmm_hash").is_file())
        events = self.queued_events()
        self.assertTrue(any(
            event[0] == "item_status" and event[1][1].startswith("Загружен")
            for event in events
        ))

    def test_corrupt_library_copy_triggers_download_and_safe_refresh(self):
        self.cache_mod("123456", "Foo", "foo")
        cached = self.app.library_dir / "123456" / "foo"
        (cached / "file.txt").write_text("corrupt", encoding="utf-8")
        self.app.steamcmd_dir.mkdir(parents=True)

        def fake_download(_command, **_kwargs):
            download_root = (
                self.app.steamcmd_dir / "steamapps" / "workshop"
                / "content" / main.APP_ID / "123456"
            )
            self.make_mod(download_root, "Foo", "foo")
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")

        with mock.patch("main.scrape_required_workshop_ids", return_value=[]), \
             mock.patch.object(self.app, "ensure_steamcmd", return_value=self.app.steamcmd_dir / "steamcmd.exe") as ensure, \
             mock.patch("main.subprocess.run", side_effect=fake_download) as run:
            self.app.worker(
                [{"workshop_id": "123456"}], "42.23", str(self.root / "installed")
            )

        ensure.assert_called_once()
        run.assert_called_once()
        repaired = self.app.library_dir / "123456" / "foo"
        self.assertEqual((repaired / "file.txt").read_text(), "content for foo")
        self.assertTrue((self.root / "installed" / "foo" / "mod.info").is_file())

    def test_download_error_does_not_mark_item_installed(self):
        self.app.steamcmd_dir.mkdir(parents=True)
        with mock.patch("main.scrape_required_workshop_ids", return_value=[]), \
             mock.patch.object(self.app, "ensure_steamcmd", return_value=self.app.steamcmd_dir / "steamcmd.exe"), \
             mock.patch("main.time.sleep"), \
             mock.patch("main.subprocess.run", return_value=SimpleNamespace(
                 returncode=8, stdout="failed", stderr=""
             )):
            self.app.worker([{"workshop_id": "123456"}], "42.23", str(self.root / "mods"))

        events = self.queued_events()
        self.assertTrue(any(event[0] == "error" for event in events))
        self.assertFalse(any(
            event[0] == "item_status" and event[1][1].startswith("Загружен")
            for event in events
        ))

    def test_transient_steamcmd_failure_retries_then_installs(self):
        self.app.steamcmd_dir.mkdir(parents=True)
        calls = []

        def fake_download(_command, **_kwargs):
            calls.append(True)
            if len(calls) == 1:
                return SimpleNamespace(returncode=8, stdout="temporary failure", stderr="")
            download_root = (
                self.app.steamcmd_dir / "steamapps" / "workshop"
                / "content" / main.APP_ID / "123456"
            )
            self.make_mod(download_root, "Foo", "foo")
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")

        with mock.patch("main.scrape_required_workshop_ids", return_value=[]), \
             mock.patch.object(self.app, "ensure_steamcmd", return_value=self.app.steamcmd_dir / "steamcmd.exe"), \
             mock.patch("main.time.sleep") as sleep, \
             mock.patch("main.subprocess.run", side_effect=fake_download) as run:
            self.app.worker([{"workshop_id": "123456"}], "42.23", str(self.root / "mods"))

        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once_with(2)
        self.assertTrue((self.root / "mods" / "foo" / "mod.info").is_file())
        events = self.queued_events()
        self.assertFalse(any(event[0] == "error" for event in events))
        self.assertTrue(any(
            event[0] == "item_status" and event[1][1].startswith("Загружен")
            for event in events
        ))

    def test_success_exit_with_partial_files_retries_before_install(self):
        self.app.steamcmd_dir.mkdir(parents=True)
        calls = []

        def fake_download(_command, **_kwargs):
            calls.append(True)
            download_root = (
                self.app.steamcmd_dir / "steamapps" / "workshop"
                / "content" / main.APP_ID / "123456"
            )
            if len(calls) == 1:
                download_root.mkdir(parents=True, exist_ok=True)
                (download_root / "partial.bin").write_bytes(b"incomplete")
            else:
                self.make_mod(download_root, "Foo", "foo")
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")

        with mock.patch("main.scrape_required_workshop_ids", return_value=[]), \
             mock.patch.object(self.app, "ensure_steamcmd", return_value=self.app.steamcmd_dir / "steamcmd.exe"), \
             mock.patch("main.time.sleep"), \
             mock.patch("main.subprocess.run", side_effect=fake_download) as run:
            self.app.worker([{"workshop_id": "123456"}], "42.23", str(self.root / "mods"))

        self.assertEqual(run.call_count, 2)
        self.assertTrue((self.root / "mods" / "foo" / "mod.info").is_file())

    def test_success_exit_without_complete_mod_after_retries_is_not_success(self):
        self.app.steamcmd_dir.mkdir(parents=True)
        with mock.patch("main.scrape_required_workshop_ids", return_value=[]), \
             mock.patch.object(self.app, "ensure_steamcmd", return_value=self.app.steamcmd_dir / "steamcmd.exe"), \
             mock.patch("main.time.sleep"), \
             mock.patch("main.subprocess.run", return_value=SimpleNamespace(
                 returncode=0, stdout="ok", stderr=""
             )) as run:
            self.app.worker([{"workshop_id": "123456"}], "42.23", str(self.root / "mods"))

        self.assertEqual(run.call_count, 2)
        events = self.queued_events()
        self.assertTrue(any(event[0] == "error" for event in events))
        self.assertFalse(any(
            event[0] == "item_status" and event[1][1].startswith("Загружен")
            for event in events
        ))
        self.assertFalse((self.root / "mods" / "foo").exists())

    def test_bootstrap_safely_extracts_official_zip_before_running_exe(self):
        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, "w") as zipped:
            zipped.writestr("steamcmd.exe", b"windows executable placeholder")
            zipped.writestr("steam.dll", b"library")

        class Response:
            status = 200
            headers = {}

            def __init__(self, payload):
                self.payload = io.BytesIO(payload)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, size=-1):
                return self.payload.read(size)

        with mock.patch("main.APP_DATA", self.root), \
             mock.patch("main.STEAMCMD_URL", "https://example.invalid/steamcmd.zip"), \
             mock.patch("main.urllib.request.urlopen", return_value=Response(bundle.getvalue())), \
             mock.patch("main.subprocess.run", return_value=SimpleNamespace(
                 returncode=0, stdout="bootstrap complete", stderr=""
             )) as run:
            exe = self.app.ensure_steamcmd()

        self.assertTrue(exe.is_file())
        self.assertEqual((self.app.steamcmd_dir / "steam.dll").read_bytes(), b"library")
        self.assertEqual(run.call_args.args[0][-1], "+quit")

    def test_unsafe_or_invalid_bootstrap_zip_is_rejected_without_exe(self):
        class Response:
            status = 200
            headers = {}

            def __init__(self):
                self.payload = io.BytesIO(b"not a zip")

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, size=-1):
                return self.payload.read(size)

        with mock.patch("main.APP_DATA", self.root), \
             mock.patch("main.STEAMCMD_URL", "https://example.invalid/steamcmd.zip"), \
             mock.patch("main.urllib.request.urlopen", return_value=Response()), \
             mock.patch("main.subprocess.run") as run:
            with self.assertRaisesRegex(RuntimeError, "Не удалось безопасно подготовить"):
                self.app.ensure_steamcmd()

        run.assert_not_called()
        self.assertFalse((self.app.steamcmd_dir / "steamcmd.exe").exists())
        self.assertFalse((self.app.steamcmd_dir / "steamcmd.zip").exists())

    def test_install_error_does_not_mark_cached_item_installed(self):
        self.cache_mod("123456", "Foo", "foo")
        with mock.patch("main.scrape_required_workshop_ids", return_value=[]), \
             mock.patch.object(self.app, "ensure_steamcmd") as ensure, \
             mock.patch("main.install_mod_safely", side_effect=OSError("install failed")):
            self.app.worker(
                [{"workshop_id": "123456"}], "42.23", str(self.root / "mods")
            )

        ensure.assert_not_called()
        events = self.queued_events()
        self.assertTrue(any(event[0] == "error" for event in events))
        self.assertFalse(any(
            event[0] == "item_status" and event[1][1].startswith("Загружен")
            for event in events
        ))

    def test_required_items_are_reported_without_auto_adding_or_downloading(self):
        self.cache_mod("111111", "Root", "root_mod")
        calls = []

        def required_items(workshop_id):
            calls.append(workshop_id)
            return ["222222", "222222"]

        with mock.patch("main.scrape_required_workshop_ids", side_effect=required_items), \
             mock.patch.object(self.app, "ensure_steamcmd") as ensure:
            self.app.worker([{"workshop_id": "111111"}], "42.23", str(self.root / "mods"))

        ensure.assert_not_called()
        self.assertEqual(calls, ["111111"])
        events = self.queued_events()
        self.assertFalse(any(event[0] == "dependency" for event in events))
        dependencies = [
            event[1][0] for event in events if event[0] == "dependency_status"
        ]
        self.assertEqual(len(dependencies), 1)
        self.assertEqual(dependencies[0]["workshop_id"], "222222")
        self.assertEqual(dependencies[0]["status"], "отсутствует")
        self.assertEqual(
            dependencies[0]["workshop_url"],
            "https://steamcommunity.com/sharedfiles/filedetails/?id=222222",
        )
        installed_ids = [
            event[1][0] for event in events
            if event[0] == "item_status" and event[1][1].startswith("Загружен")
        ]
        self.assertEqual(set(installed_ids), {"111111"})

    def test_required_items_network_error_is_emitted_as_warning(self):
        self.cache_mod("111111", "Root", "root_mod")
        with mock.patch("main.scrape_required_workshop_ids", side_effect=OSError("offline")), \
             mock.patch.object(self.app, "ensure_steamcmd") as ensure:
            self.app.worker([{"workshop_id": "111111"}], "42.23", str(self.root / "mods"))

        ensure.assert_not_called()
        events = self.queued_events()
        self.assertTrue(any(
            event[0] == "dependency_status"
            and event[1][0]["status"] == "не проверена"
            and "offline" in event[1][0]["details"]
            for event in events
        ))

    def test_required_items_rate_limit_is_temporary_not_missing_dependency(self):
        self.cache_mod("111111", "Root", "root_mod", require="damnlib")
        with mock.patch(
            "main.scrape_required_workshop_ids",
            side_effect=main.SteamRateLimitError(
                "Не удалось проверить зависимость: Steam временно ограничил запросы"
            ),
        ):
            self.app.worker([{"workshop_id": "111111"}], "42.23", str(self.root / "mods"))

        events = self.queued_events()
        self.assertFalse(any(
            event[0] == "dependency_status" and event[1][0]["status"] == "отсутствует"
            for event in events
        ))
        temporary = [
            event[1][0] for event in events
            if event[0] == "dependency_status"
            and event[1][0]["status"] == "проверка временно недоступна"
        ]
        self.assertEqual(
            {record["dependency_mod_id"] for record in temporary},
            {"Required Items", "damnlib"},
        )
        self.assertTrue(all(not record["workshop_id"] for record in temporary))
        self.assertTrue((self.root / "mods" / "root_mod" / "mod.info").is_file())

    def test_manual_dependency_check_reports_collection_membership_without_downloads(self):
        self.app.state = {"collections": {"Current": [
            {"workshop_id": "111111", "title": "Primary", "mod_id": "primary"},
            {"workshop_id": "222222", "title": "Selected dependency", "mod_id": "dep"},
        ]}}
        self.app.current_collection = "Current"
        with mock.patch(
            "main.scrape_required_workshop_ids",
            side_effect=lambda wid: ["222222", "333333"] if wid == "111111" else [],
        ), mock.patch.object(self.app, "ensure_steamcmd") as ensure:
            self.app.dependency_worker(
                "Current", self.app.state["collections"]["Current"],
                str(self.app.library_dir), "",
            )

        ensure.assert_not_called()
        events = self.queued_events()
        records = [
            event[1][0] for event in events if event[0] == "dependency_status"
        ]
        required = {
            record["workshop_id"]: record
            for record in records
            if record["source"] == "Steam Workshop · Required Items"
        }
        self.assertEqual(required["222222"]["status"], "в коллекции")
        self.assertEqual(required["333333"]["status"], "отсутствует")
        self.assertEqual(
            required["333333"]["workshop_url"],
            "https://steamcommunity.com/sharedfiles/filedetails/?id=333333",
        )
        self.assertEqual(
            [item["workshop_id"] for item in self.app.state["collections"]["Current"]],
            ["111111", "222222"],
        )

    def test_manual_dependency_check_keeps_http_429_as_temporary(self):
        self.app.events = queue.Queue()
        with mock.patch(
            "main.scrape_required_workshop_ids",
            side_effect=main.SteamRateLimitError("Steam temporarily rate-limited"),
        ):
            self.app.dependency_worker(
                "Current", [{"workshop_id": "111111", "title": "Primary"}],
                str(self.app.library_dir), "",
            )

        events = self.queued_events()
        records = [
            event[1][0] for event in events if event[0] == "dependency_status"
        ]
        rate_limited = [
            record for record in records if record["source"] == "Steam Workshop"
        ]
        self.assertEqual(len(rate_limited), 1)
        self.assertEqual(rate_limited[0]["status"], "проверка временно недоступна")
        self.assertFalse(rate_limited[0]["workshop_id"])
        self.assertTrue(any(record["status"] == "не проверена" for record in records))
        self.assertTrue(any(event[0] == "dependency_check_finished" for event in events))

    def test_internal_dependency_matches_an_already_installed_mod_id(self):
        self.cache_mod("111111", "Root", "root_mod", require="DamnLib")
        installed = self.root / "mods" / "damnlib-folder"
        self.make_mod(self.root / "mods", "damnlib-folder", "damnlib")
        with mock.patch("main.scrape_required_workshop_ids", return_value=[]):
            self.app.worker(
                [{"workshop_id": "111111"}], "42.23", str(self.root / "mods")
            )

        records = [
            event[1][0] for event in self.queued_events()
            if event[0] == "dependency_status"
            and event[1][0]["dependency_mod_id"] == "DamnLib"
        ]
        self.assertEqual([record["status"] for record in records], ["установлена", "установлена"])
        self.assertEqual(records[0]["workshop_id"], "")
        self.assertTrue((installed / "mod.info").is_file())

    def test_unresolved_internal_mod_id_emits_distinct_warning_event(self):
        self.cache_mod("111111", "Root", "root_mod", require="missing_internal_mod")
        with mock.patch("main.scrape_required_workshop_ids", return_value=[]):
            self.app.worker(
                [{"workshop_id": "111111"}], "42.23", str(self.root / "mods")
            )

        events = self.queued_events()
        warnings = [event for event in events if event[0] == "dependency_note"]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0][1][0:3], ("111111", "missing_internal_mod", "mod.info:require"))
        self.assertIn("не создаётся", warnings[0][1][3])

    def test_internal_dependency_progresses_from_found_to_installed(self):
        self.cache_mod("111111", "Root", "root_mod", require="LibID")
        self.cache_mod("222222", "Library", "libid")
        with mock.patch("main.scrape_required_workshop_ids", return_value=[]):
            self.app.worker(
                [{"workshop_id": "111111"}, {"workshop_id": "222222"}],
                "42.23",
                str(self.root / "mods"),
            )

        records = [
            event[1][0] for event in self.queued_events()
            if event[0] == "dependency_status"
        ]
        self.assertEqual(
            [record["status"] for record in records if record["dependency_mod_id"] == "LibID"],
            ["найдена", "установлена"],
        )


if __name__ == "__main__":
    unittest.main()