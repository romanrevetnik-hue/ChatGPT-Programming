"""File and metadata helpers for the Project Zomboid mod manager."""

import hashlib
import html
import json
import os
import re
import shutil
import stat
import uuid
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath


STRUCTURAL_MOD_DIRS = {"42", "common", "media"}
GENERIC_MOD_DIRS = {
    "42", "common", "media", "mods", "mod", "workshop", "content",
    "steamapps", "download", "downloads",
}


def safe_extract_zip(archive, destination, max_uncompressed_bytes=128 * 1024 * 1024):
    """Extract a small installer archive after rejecting unsafe paths and links."""
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    base = destination.resolve()
    seen_files = set()
    total_size = 0

    with zipfile.ZipFile(archive) as zipped:
        corrupt_entry = zipped.testzip()
        if corrupt_entry:
            raise zipfile.BadZipFile(f"Повреждённый элемент архива: {corrupt_entry}")

        for info in zipped.infolist():
            raw_name = info.filename
            normalized = raw_name.replace("\\", "/")
            posix_name = PurePosixPath(normalized)
            windows_name = PureWindowsPath(raw_name)
            parts = tuple(part for part in posix_name.parts if part not in ("", "."))
            if (
                not parts
                or posix_name.is_absolute()
                or windows_name.is_absolute()
                or windows_name.drive
                or ".." in parts
            ):
                raise ValueError(f"Небезопасный путь в ZIP-архиве: {raw_name}")

            unix_mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(unix_mode):
                raise ValueError(f"Символическая ссылка в ZIP-архиве запрещена: {raw_name}")

            total_size += info.file_size
            if total_size > max_uncompressed_bytes:
                raise ValueError("Распакованный ZIP-архив превышает допустимый размер.")

            target = base.joinpath(*parts)
            if not target.resolve().is_relative_to(base):
                raise ValueError(f"Путь из ZIP выходит за папку распаковки: {raw_name}")

            if info.is_dir():
                if target.exists() and not target.is_dir():
                    raise ValueError(f"Конфликт файла и папки в ZIP: {raw_name}")
                target.mkdir(parents=True, exist_ok=True)
                continue

            folded_name = "/".join(parts).casefold()
            if folded_name in seen_files:
                raise ValueError(f"Повторяющийся путь в ZIP-архиве: {raw_name}")
            seen_files.add(folded_name)
            if target.exists():
                raise ValueError(f"Повторяющийся путь в ZIP-архиве: {raw_name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            with zipped.open(info, "r") as source, target.open("xb") as output:
                while True:
                    block = source.read(1024 * 1024)
                    if not block:
                        break
                    written += len(block)
                    if written > info.file_size or written > max_uncompressed_bytes:
                        raise zipfile.BadZipFile(f"Неверный размер элемента ZIP: {raw_name}")
                    output.write(block)
            if written != info.file_size:
                raise zipfile.BadZipFile(f"Неполный элемент ZIP: {raw_name}")

    return destination


def read_mod_info(folder):
    """Read metadata from a mod root or merge its standard version folders."""
    folder = Path(folder)
    candidates = [folder / "mod.info"]
    for child_name in sorted(STRUCTURAL_MOD_DIRS):
        candidates.append(folder / child_name / "mod.info")

    data = {}
    for info_path in candidates:
        try:
            lines = info_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                key, value = line.split("=", 1)
                data.setdefault(key.strip().lower(), value.strip())
    return data


def find_mod_roots(download_root):
    """Return one root per mod, combining 42/common/media metadata folders."""
    download_root = Path(download_root)
    if not download_root.exists():
        return []

    roots = set()
    for info_path in download_root.rglob("mod.info"):
        root = info_path.parent
        while root.name.casefold() in STRUCTURAL_MOD_DIRS:
            root = root.parent
        roots.add(root)
    return sorted(roots, key=lambda path: (len(path.parts), str(path).casefold()))


def dedupe_workshop_ids(workshop_ids):
    """Keep Workshop IDs in first-seen order while suppressing repeated entries."""
    result = []
    seen = set()
    for value in workshop_ids:
        if value is None:
            continue
        workshop_id = str(value).strip()
        if workshop_id and workshop_id not in seen:
            result.append(workshop_id)
            seen.add(workshop_id)
    return result


def parse_required_workshop_ids(html_text, workshop_id):
    """Extract IDs from known Required Items markup variants and reject private pages."""
    normalized = html.unescape(html_text)
    lowered = normalized.casefold()
    unavailable_messages = (
        "this item is private",
        "this item has been removed",
        "workshop item not found",
        "the specified item could not be found",
        "you must be logged in to view this item",
        "access denied",
    )
    if any(message in lowered for message in unavailable_messages):
        raise ValueError("Steam Workshop page is private, removed, or inaccessible.")

    chunks = []
    marker_pattern = re.compile(r"required(?:[\s_-]*items)(?:container|list)?", re.I)
    for match in marker_pattern.finditer(normalized):
        position = match.start()
        chunks.append(normalized[max(0, position - 1200):position + 20000])
    found = set()
    for chunk in chunks:
        for found_id in re.findall(
            r'(?:(?:sharedfiles|workshop)/filedetails/\?id=|publishedfileid["\':=\s]+)(\d{5,})',
            chunk, flags=re.I,
        ):
            if found_id != str(workshop_id):
                found.add(found_id)
    return sorted(found)


def decode_collection_payload(text):
    """Validate a .pzcollection document before touching application state."""
    try:
        payload = json.loads(text)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Некорректный JSON коллекции: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("Файл коллекции должен содержать JSON-объект.")
    mods = payload.get("mods")
    if not isinstance(mods, list):
        raise ValueError("В файле коллекции отсутствует список mods.")

    for key in ("collection_name", "game_version"):
        value = payload.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"Поле {key} должно быть строкой.")
    source_collections = payload.get("source_collections", [])
    if not isinstance(source_collections, list) or any(
        not isinstance(name, str) for name in source_collections
    ):
        raise ValueError("Поле source_collections должно быть списком названий.")

    normalized = []
    seen = set()
    for index, entry in enumerate(mods, 1):
        if not isinstance(entry, dict):
            raise ValueError(f"Элемент mods[{index - 1}] должен быть объектом.")
        workshop_id = str(entry.get("workshop_id", "")).strip()
        if not workshop_id.isdigit():
            raise ValueError(f"В элементе mods[{index - 1}] указан неверный Workshop ID.")
        if workshop_id in seen:
            continue
        seen.add(workshop_id)
        normalized.append({
            "workshop_id": workshop_id,
            "mod_id": str(entry.get("mod_id", "") or ""),
            "title": str(entry.get("title", "Workshop item") or "Workshop item"),
        })

    return {
        "collection_name": (payload.get("collection_name") or "").strip(),
        "game_version": (payload.get("game_version") or "").strip(),
        "source_collections": list(dict.fromkeys(
            name.strip() for name in source_collections if name.strip()
        )),
        "mods": normalized,
    }


def build_collection_payload(collection_name, game_version, mods, source_collections=None):
    """Create the stable v2-compatible collection export payload."""
    export_mods = []
    for mod in mods:
        if not isinstance(mod, dict):
            continue
        export_mods.append({
            "workshop_id": str(mod.get("workshop_id", "")).strip(),
            "mod_id": str(mod.get("mod_id", "") or ""),
            "title": str(mod.get("title", "") or ""),
        })
    return {
        "format": "freakyfacekidd-pzcollection",
        "format_version": 2,
        "collection_name": str(collection_name or ""),
        "game_version": str(game_version or ""),
        "source_collections": list(dict.fromkeys(
            name.strip() for name in (source_collections or [])
            if isinstance(name, str) and name.strip()
        )),
        "mods": export_mods,
    }


def import_collection_into_state(state, active_collection, payload):
    """Merge an already-decoded payload into the selected collection atomically."""
    imported = decode_collection_payload(json.dumps(payload, ensure_ascii=False))
    collections = state.get("collections")
    if not isinstance(collections, dict) or active_collection not in collections:
        raise ValueError("Активная коллекция не найдена.")
    current_mods = collections[active_collection]
    if not isinstance(current_mods, list):
        raise ValueError("Содержимое активной коллекции имеет неверный формат.")

    merged = []
    positions = {}
    for existing in current_mods:
        if not isinstance(existing, dict):
            raise ValueError("В активной коллекции есть некорректная запись; импорт отменён.")
        workshop_id = str(existing.get("workshop_id", "")).strip()
        if not workshop_id.isdigit():
            raise ValueError("В активной коллекции есть неверный Workshop ID; импорт отменён.")
        if workshop_id not in positions:
            normalized = dict(existing)
            normalized["workshop_id"] = workshop_id
            positions[workshop_id] = len(merged)
            merged.append(normalized)
        else:
            # Keep the first record and fill only blank display metadata.
            current = merged[positions[workshop_id]]
            for key in ("mod_id", "title", "compatibility"):
                if not current.get(key) and existing.get(key):
                    current[key] = existing[key]

    added = 0
    for entry in imported["mods"]:
        workshop_id = entry["workshop_id"]
        if workshop_id in positions:
            current = merged[positions[workshop_id]]
            for key in ("mod_id", "title"):
                if not current.get(key) and entry.get(key):
                    current[key] = entry[key]
            continue
        positions[workshop_id] = len(merged)
        merged.append({
            **entry,
            "status": "Ожидает загрузки",
            "compatibility": "",
        })
        added += 1

    metadata_root = state.get("collection_metadata", {})
    if not isinstance(metadata_root, dict):
        raise ValueError("Метаданные коллекций имеют неверный формат.")
    metadata_root = {key: value for key, value in metadata_root.items()}
    active_metadata = metadata_root.get(active_collection, {})
    if not isinstance(active_metadata, dict):
        raise ValueError("Метаданные активной коллекции имеют неверный формат.")
    active_metadata = dict(active_metadata)
    previous_sources = active_metadata.get("imported_sources", [])
    if not isinstance(previous_sources, list):
        previous_sources = []
    imported_sources = [
        *previous_sources,
        imported["collection_name"],
        *imported["source_collections"],
    ]
    active_metadata["imported_sources"] = list(dict.fromkeys(
        name.strip() for name in imported_sources
        if isinstance(name, str) and name.strip()
    ))
    if imported["game_version"]:
        active_metadata["last_imported_game_version"] = imported["game_version"]
    metadata_root[active_collection] = active_metadata

    # Commit mutations only after the document and current collection both validate.
    state["collections"][active_collection] = merged
    state["collection_metadata"] = metadata_root
    return {
        "added": added,
        "total": len(merged),
        "source_name": imported["collection_name"],
        "game_version": imported["game_version"],
        "source_collections": list(active_metadata["imported_sources"]),
    }


def safe_folder_name(value):
    value = re.sub(r'[<>:"/\\|?*]', "_", value or "")
    value = re.sub(r"\s+", " ", value).strip(" .")
    value = value[:90] or "PZ_Mod"
    if value.split(".", 1)[0].upper() in {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{number}" for number in range(1, 10)),
        *(f"LPT{number}" for number in range(1, 10)),
    }:
        value = f"_{value}"
    return value


def derive_mod_title(info, modroot, workshop_root, workshop_id):
    """Prefer metadata, then a trustworthy mod-directory name, then a neutral label."""
    for key in ("name", "id"):
        value = str(info.get(key, "")).strip()
        if value and value.casefold() not in STRUCTURAL_MOD_DIRS:
            return value

    modroot = Path(modroot)
    workshop_root = Path(workshop_root)
    if modroot != workshop_root:
        folder = modroot.name.strip()
        if (folder and folder.casefold() not in GENERIC_MOD_DIRS
                and not folder.isdigit()):
            return folder
    return f"Мод из Workshop {workshop_id}"


def version_tuple(value):
    text = str(value or "").strip().lower()
    if not text or not re.fullmatch(r"\d+(?:\.\d+)*(?:\.x)?", text):
        return None
    numbers = re.findall(r"\d+", text)
    return tuple(int(number) for number in numbers) if numbers else None


def check_compatibility(info, game_version):
    current = version_tuple(game_version)
    low = version_tuple(info.get("versionmin"))
    high = version_tuple(info.get("versionmax"))
    if not current or (not low and not high):
        return "Неизвестно"
    if low and current < low:
        return f"Несовместим: требуется от {info.get('versionmin')}"
    if high and current > high:
        return f"Несовместим: максимум {info.get('versionmax')}"
    return "Совместим по метаданным"


def discover_mod_records(workshop_id, source_root, game_version):
    """Make one record per actual mod directory found in a Workshop item."""
    source_root = Path(source_root)
    records = []
    for modroot in find_mod_roots(source_root):
        info = read_mod_info(modroot)
        modid = str(info.get("id", "")).strip()
        title = derive_mod_title(info, modroot, source_root, workshop_id)
        records.append({
            "workshop_id": str(workshop_id),
            "source": modroot,
            "info": info,
            "mod_id": modid,
            "title": title,
            "compat": check_compatibility(info, game_version),
        })
    return records


def hash_tree(folder):
    """Hash every content file, excluding the manager's own cache marker."""
    folder = Path(folder)
    if folder.is_symlink():
        return ""
    paths = list(folder.rglob("*"))
    if any(path.is_symlink() for path in paths):
        return ""
    digest = hashlib.sha256()
    files = sorted(
        path for path in paths
        if path.is_file() and path.name != ".ffmm_hash"
    )
    if not files:
        return ""
    for file_path in files:
        digest.update(str(file_path.relative_to(folder)).encode("utf-8", "ignore"))
        try:
            with file_path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError:
            return ""
    return digest.hexdigest()


def has_mod_info(folder):
    return bool(find_mod_roots(folder))


def has_symlinks(folder):
    folder = Path(folder)
    return folder.is_symlink() or any(path.is_symlink() for path in folder.rglob("*"))


def is_valid_library_mod(folder):
    """A library entry is usable only when its marker matches verified content."""
    folder = Path(folder)
    marker = folder / ".ffmm_hash"
    if not folder.is_dir() or not marker.is_file() or not has_mod_info(folder):
        return False
    try:
        expected = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    actual = hash_tree(folder)
    return bool(expected and actual and expected == actual)


def library_item_sources(library_dir, workshop_id):
    """Return complete cached mod folders, or an empty list for an invalid item."""
    if not str(workshop_id).isdigit():
        return []
    item_dir = Path(library_dir) / str(workshop_id)
    if not item_dir.is_dir():
        return []
    mod_dirs = sorted(
        (path for path in item_dir.iterdir() if path.is_dir() and not path.name.startswith(".")),
        key=lambda path: path.name.casefold(),
    )
    if not mod_dirs or not all(is_valid_library_mod(path) for path in mod_dirs):
        return []
    return mod_dirs


def unique_mod_folder_names(records, workshop_id):
    used = set()
    for record in records:
        preferred = safe_folder_name(record["mod_id"] or record["title"])
        candidate = preferred
        if candidate.casefold() in used:
            candidate = safe_folder_name(f"{preferred}_{workshop_id}")
        suffix = 2
        while candidate.casefold() in used:
            candidate = safe_folder_name(f"{preferred}_{workshop_id}_{suffix}")
            suffix += 1
        record["folder_name"] = candidate
        used.add(candidate.casefold())
    return records


def store_library_item(library_dir, workshop_id, records):
    """Write a fully checked Workshop item and swap it into place transactionally."""
    library_dir = Path(library_dir)
    library_dir.mkdir(parents=True, exist_ok=True)
    workshop_id = str(workshop_id)
    if not workshop_id.isdigit():
        raise ValueError("Workshop ID должен состоять только из цифр.")
    final_dir = library_dir / workshop_id
    stage_dir = library_dir / f".{workshop_id}.tmp-{uuid.uuid4().hex}"
    backup_dir = library_dir / f".{workshop_id}.old-{uuid.uuid4().hex}"
    stage_dir.mkdir()
    moved_old = False

    try:
        for record in unique_mod_folder_names(records, workshop_id):
            source = Path(record["source"])
            target = stage_dir / record["folder_name"]
            if not has_mod_info(source):
                raise RuntimeError(f"В {source} не найдены файлы mod.info.")
            if has_symlinks(source):
                raise RuntimeError(f"В скачанном моде «{record['title']}» обнаружена символическая ссылка.")
            shutil.copytree(source, target)
            digest = hash_tree(target)
            if not digest:
                raise RuntimeError(f"Не удалось проверить файлы мода «{record['title']}».")
            (target / ".ffmm_hash").write_text(digest, encoding="utf-8")
            if not is_valid_library_mod(target):
                raise RuntimeError(f"Проверка копии мода «{record['title']}» не пройдена.")

        if not any(path.is_dir() for path in stage_dir.iterdir()):
            raise RuntimeError(f"Workshop {workshop_id} не содержит папок модов.")

        if final_dir.exists():
            os.replace(final_dir, backup_dir)
            moved_old = True
        try:
            os.replace(stage_dir, final_dir)
        except Exception:
            if moved_old and backup_dir.exists() and not final_dir.exists():
                os.replace(backup_dir, final_dir)
                moved_old = False
            raise

        sources = library_item_sources(library_dir, workshop_id)
        if not sources:
            shutil.rmtree(final_dir, ignore_errors=True)
            if moved_old and backup_dir.exists():
                os.replace(backup_dir, final_dir)
                moved_old = False
            raise RuntimeError(f"Копия Workshop {workshop_id} не прошла итоговую проверку.")
        if moved_old:
            shutil.rmtree(backup_dir, ignore_errors=True)
        return sources
    finally:
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)


def collect_internal_dependencies(
    entries,
    installed_mod_ids=(),
    temporarily_unavailable_workshop_ids=(),
):
    """Build dependency records for require/loadModAfter without guessing Workshop IDs."""
    by_modid = {}
    for entry in entries:
        mod_id = str(entry.get("mod_id", "")).strip().casefold()
        if mod_id:
            by_modid.setdefault(mod_id, entry)
    installed_ids = {
        str(mod_id).strip().casefold() for mod_id in installed_mod_ids if str(mod_id).strip()
    }
    temporarily_unavailable = {
        str(workshop_id).strip() for workshop_id in temporarily_unavailable_workshop_ids
    }

    records = []
    seen = set()
    for entry in entries:
        info = entry.get("info") or {}
        owner_title = str(entry.get("title") or entry.get("mod_id") or "Неизвестный мод")
        owner_mod_id = str(entry.get("mod_id") or "")
        owner_workshop_id = str(entry.get("workshop_id") or "")
        for key in ("require", "loadmodafter"):
            raw = str(info.get(key, "")).replace("\\", " ").replace("/", " ")
            for token in dict.fromkeys(
                value.strip() for value in re.split(r"[,;\s]+", raw) if value.strip()
            ):
                normalized = token.casefold()
                dependency = by_modid.get(normalized)
                installed = normalized in installed_ids
                record_key = (owner_workshop_id, owner_mod_id, key, normalized)
                if record_key in seen:
                    continue
                seen.add(record_key)
                if dependency is entry:
                    continue
                records.append({
                    "owner_title": owner_title,
                    "owner_mod_id": owner_mod_id,
                    "owner_workshop_id": owner_workshop_id,
                    "dependency_mod_id": token,
                    "dependency_title": str(dependency.get("title", "")) if dependency else "",
                    "source": f"mod.info:{key}",
                    "workshop_id": str(dependency.get("workshop_id", "")) if dependency else "",
                    "workshop_url": (
                        f"https://steamcommunity.com/sharedfiles/filedetails/?id="
                        f"{dependency.get('workshop_id', '')}"
                        if dependency and str(dependency.get("workshop_id", "")).isdigit()
                        else ""
                    ),
                    "status": (
                        "установлена" if installed or dependency and dependency.get("installed")
                        else "найдена" if dependency
                        else "проверка временно недоступна"
                        if owner_workshop_id in temporarily_unavailable
                        else "отсутствует"
                    ),
                    "details": (
                        f"Внутренний Mod ID найден среди уже установленных модов."
                        if installed
                        else f"Внутренний Mod ID найден среди загруженных модов."
                        if dependency
                        else "Не удалось проверить зависимость: Steam временно ограничил запросы."
                        if owner_workshop_id in temporarily_unavailable
                        else "Внутренний Mod ID не найден среди загруженных модов; "
                             "Workshop ID не создаётся автоматически."
                    ),
                })
    return records


def discover_legacy_managed_mod_folders(destination_root, collections, library_dir):
    """Recover exact 0.5.0 installs from their persisted installed status and cache hashes."""
    destination = Path(destination_root).expanduser()
    managed = set()
    for mods in collections.values():
        for mod in mods:
            if not str(mod.get("status", "")).startswith("Загружен"):
                continue
            workshop_id = str(mod.get("workshop_id", ""))
            for source in library_item_sources(library_dir, workshop_id):
                candidates = (
                    source.name,
                    safe_folder_name(f"{source.name}_{workshop_id}"),
                )
                for name in candidates:
                    target = destination / name
                    if (
                        target.is_dir()
                        and not target.is_symlink()
                        and hash_tree(target) == hash_tree(source)
                    ):
                        managed.add(target.name)
                        break
    return sorted(managed, key=str.casefold)


def apply_collection_to_mods_folder(
    destination_root,
    desired_sources,
    previously_managed,
    state_file_marker=None,
):
    """Transactionally make the launcher-managed Mods folder match a collection.

    Unknown/user folders are never touched. Only previously managed folder names
    and names in desired_sources are part of this transaction.
    """
    destination = Path(destination_root).expanduser()
    destination.mkdir(parents=True, exist_ok=True)
    desired = {}
    desired_folded = set()
    for source, folder_name in desired_sources:
        source = Path(source)
        name = safe_folder_name(folder_name)
        if not source.is_dir() or not has_mod_info(source):
            raise RuntimeError(f"Мод «{folder_name}» отсутствует в проверенной библиотеке.")
        if name.casefold() in desired_folded:
            raise RuntimeError(f"Папка мода «{name}» конфликтует с другой модом коллекции.")
        desired_folded.add(name.casefold())
        desired[name] = source

    old_names = {safe_folder_name(name) for name in (previously_managed or [])}
    old_folded = {name.casefold() for name in old_names}
    existing_by_folded = {path.name.casefold(): path for path in destination.iterdir()}
    retained_unmanaged = set()
    for name, source in desired.items():
        existing = existing_by_folded.get(name.casefold())
        if existing is None or name.casefold() in old_folded:
            continue
        if existing.is_symlink() or not existing.is_dir():
            raise RuntimeError(
                f"Папка назначения «{existing}» уже существует и не управляется лаунчером."
            )
        if hash_tree(existing) != hash_tree(source):
            raise RuntimeError(
                f"Папка «{existing}» уже содержит пользовательские файлы. "
                "Она не изменена; выбери другое имя или папку назначения."
            )
        retained_unmanaged.add(name.casefold())

    affected = old_names | {
        name for name in desired if name.casefold() not in retained_unmanaged
    }
    transaction = destination.parent / f".pzdownloads-switch-{uuid.uuid4().hex}"
    transaction.mkdir(parents=True)
    staged = {}
    removed_paths = {}
    installed_names = set()
    keep_transaction = False

    try:
        for name, source in desired.items():
            if name.casefold() in retained_unmanaged:
                continue
            stage = transaction / f"stage-{name}"
            shutil.copytree(source, stage)
            if not has_mod_info(stage) or hash_tree(stage) != hash_tree(source):
                raise RuntimeError(f"Проверка staged-копии «{name}» не пройдена.")
            staged[name] = stage

        try:
            for name in sorted(affected):
                old = existing_by_folded.get(name.casefold())
                if old is None or not old.exists():
                    continue
                if old.is_symlink():
                    raise RuntimeError(
                        f"Папка «{old}» является символической ссылкой; переключение отменено."
                    )
                old_stage = transaction / f"remove-{name}"
                os.replace(old, old_stage)
                removed_paths[name] = old_stage

            for name, stage in staged.items():
                os.replace(stage, destination / name)
                installed_names.add(name)
        except Exception as original_error:
            rollback_errors = []
            for name in installed_names:
                target = destination / name
                try:
                    if target.is_dir() and not target.is_symlink():
                        shutil.rmtree(target)
                    elif target.exists() or target.is_symlink():
                        target.unlink()
                except OSError as exc:
                    rollback_errors.append(f"не удалось убрать {target}: {exc}")
            for name, old_stage in removed_paths.items():
                target = existing_by_folded[name.casefold()]
                try:
                    if old_stage.exists() and not target.exists():
                        os.replace(old_stage, target)
                except OSError as exc:
                    rollback_errors.append(f"не удалось восстановить {target}: {exc}")
            if rollback_errors:
                keep_transaction = True
                raise RuntimeError(
                    f"{original_error}. Откат завершился с ошибками: "
                    f"{'; '.join(rollback_errors)}. Сохранённые файлы: {transaction}"
                ) from original_error
            raise

        return sorted(
            (name for name in desired if name.casefold() not in retained_unmanaged),
            key=str.casefold,
        )
    finally:
        if transaction.exists() and not keep_transaction:
            shutil.rmtree(transaction, ignore_errors=True)


def install_mod_safely(source, destination_root, folder_name, workshop_id, mod_id=""):
    """Stage and verify a mod; preserve any replaced destination as a backup."""
    source = Path(source)
    destination_root = Path(destination_root).expanduser()
    destination_root.mkdir(parents=True, exist_ok=True)
    if not has_mod_info(source):
        raise RuntimeError(f"В библиотечной копии «{folder_name}» не найдены mod.info.")
    if has_symlinks(source):
        raise RuntimeError(f"В библиотечной копии «{folder_name}» обнаружена символическая ссылка.")

    intended_hash = hash_tree(source)
    if not intended_hash:
        raise RuntimeError(f"Не удалось проверить файлы мода «{folder_name}».")

    target = destination_root / safe_folder_name(folder_name)
    if target.exists():
        if target.is_symlink():
            raise RuntimeError(f"Папка назначения «{target}» является символической ссылкой.")
        current_info = read_mod_info(target)
        current_id = str(current_info.get("id", "")).strip().casefold()
        wanted_id = str(mod_id or "").strip().casefold()
        existing_hash = hash_tree(target)
        if existing_hash == intended_hash and has_mod_info(target):
            return target

        if wanted_id and current_id and wanted_id != current_id:
            target = destination_root / safe_folder_name(f"{folder_name}_{workshop_id}")
            if target.exists():
                if hash_tree(target) == intended_hash and has_mod_info(target):
                    return target
                raise RuntimeError(
                    f"Папка «{target}» уже занята другим содержимым. "
                    "Существующие файлы не изменены."
                )

    stage = destination_root / f".{target.name}.install-{uuid.uuid4().hex}"
    backup = None
    try:
        shutil.copytree(source, stage, ignore=shutil.ignore_patterns(".ffmm_hash"))
        if hash_tree(stage) != intended_hash or not has_mod_info(stage):
            raise RuntimeError(f"Проверка файлов перед установкой «{folder_name}» не пройдена.")

        if target.exists():
            backup_root = destination_root.parent / ".pzdownloads-backups" / destination_root.name
            backup_root.mkdir(parents=True, exist_ok=True)
            backup = backup_root / f"{target.name}-{uuid.uuid4().hex[:8]}"
            os.replace(target, backup)
        try:
            os.replace(stage, target)
        except Exception:
            if backup and backup.exists() and not target.exists():
                os.replace(backup, target)
                backup = None
            raise

        if hash_tree(target) != intended_hash or not has_mod_info(target):
            failed_target = destination_root / f".{target.name}.failed-{uuid.uuid4().hex[:8]}"
            os.replace(target, failed_target)
            if backup and backup.exists():
                os.replace(backup, target)
                backup = None
            raise RuntimeError(f"Итоговая проверка установки «{folder_name}» не пройдена.")
        return target
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)