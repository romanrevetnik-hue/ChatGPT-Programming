import json
import os
import queue
import re
import shutil
import subprocess
import threading
import urllib.request
import zipfile
import hashlib
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog

APP_ID = "108600"
APP_NAME = "FreakyFacekidd Mod Manager"
VERSION = "0.4.0"
STEAMCMD_URL = "https://steamcdn-a.akamaihd.net/client/installer/steamcmd.zip"
APP_DATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "FreakyFacekiddModManager"
STATE_FILE = APP_DATA / "manager_state.json"


def parse_workshop_id(value):
    value = value.strip()
    if value.isdigit():
        return value
    match = re.search(r"(?:id=|/)(\d{5,})(?:[/?&]|$)", value)
    if match:
        return match.group(1)
    raise ValueError("Вставь ссылку Steam Workshop или числовой Workshop ID.")


def read_mod_info(folder):
    data = {}
    info = folder / "mod.info"
    try:
        for line in info.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                key, value = line.split("=", 1)
                data[key.strip().lower()] = value.strip()
    except OSError:
        pass
    return data


def version_tuple(value):
    nums = re.findall(r"\d+", str(value or ""))
    return tuple(int(x) for x in nums) if nums else None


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


def find_mod_roots(download_root):
    # A Project Zomboid mod root is the directory containing mod.info.
    if not download_root.exists():
        return []
    return sorted({p.parent for p in download_root.rglob("mod.info")}, key=lambda p: len(p.parts))


def scrape_required_workshop_ids(workshop_id):
    url = f"https://steamcommunity.com/sharedfiles/filedetails/?id={workshop_id}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=25) as response:
        html = response.read().decode("utf-8", errors="ignore")
    chunks = []
    for marker in ("requiredItemsContainer", "Required Items", "requiredItems"):
        pos = html.find(marker)
        if pos >= 0:
            chunks.append(html[max(0, pos - 1200):pos + 14000])
    found = set()
    for chunk in chunks:
        for wid in re.findall(r"(?:sharedfiles/filedetails/\?id=|publishedfileid[\"'=:\s]+)(\d{5,})",
                              chunk, flags=re.I):
            if wid != str(workshop_id):
                found.add(wid)
    return sorted(found)


def safe_folder_name(value):
    value = re.sub(r'[<>:"/\\|?*]', "_", value or "")
    value = re.sub(r"\s+", " ", value).strip(" .")
    return (value[:90] or "PZ_Mod")


def hash_tree(folder):
    digest = hashlib.sha256()
    for file in sorted(p for p in folder.rglob("*") if p.is_file()):
        digest.update(str(file.relative_to(folder)).encode("utf-8", "ignore"))
        try:
            with file.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError:
            return ""
    return digest.hexdigest()


class ModManager:
    def __init__(self, root):
        self.root = root
        self.root.title(f"{APP_NAME} by FreakyFacekidd")
        self.root.geometry("1180x790")
        self.root.minsize(980, 660)
        self.root.configure(bg="#111722")
        self.events = queue.Queue()
        self.busy = False
        self.steamcmd_dir = APP_DATA / "steamcmd"
        self.library_dir = APP_DATA / "library"
        self.state = self.load_state()
        self.current_collection = self.state.get("active_collection", "Новая коллекция")
        if self.current_collection not in self.state["collections"]:
            self.state["collections"][self.current_collection] = []
        self.game_version = tk.StringVar(value=self.state.get("game_version", "42.23"))
        self.destination = tk.StringVar(value=self.state.get("destination", str(Path.home() / "Zomboid" / "mods")))
        self.url = tk.StringVar()
        self.status = tk.StringVar(value="Готово. Создай коллекцию или добавь Workshop ID.")
        self._style()
        self._build()
        self.refresh_collections()
        self.refresh_mods()
        self.root.after(120, self.poll_events)

    def load_state(self):
        APP_DATA.mkdir(parents=True, exist_ok=True)
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data.get("collections"), dict):
                return data
        except Exception:
            pass
        return {"collections": {"Новая коллекция": []}, "active_collection": "Новая коллекция",
                "game_version": "42.23", "destination": str(Path.home() / "Zomboid" / "mods")}

    def save_state(self):
        self.state["active_collection"] = self.current_collection
        self.state["game_version"] = self.game_version.get()
        self.state["destination"] = self.destination.get()
        STATE_FILE.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")

    @property
    def mods(self):
        return self.state["collections"].setdefault(self.current_collection, [])

    def _style(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Treeview", background="#1c2635", fieldbackground="#1c2635",
                        foreground="#eaf0f8", rowheight=34, borderwidth=0, font=("Segoe UI", 9))
        style.configure("Treeview.Heading", background="#29384c", foreground="#dce8f7",
                        font=("Segoe UI", 9, "bold"), relief="flat")
        style.map("Treeview", background=[("selected", "#245d91")],
                  foreground=[("selected", "#ffffff")])
        style.configure("TCombobox", fieldbackground="#202d3f", background="#202d3f",
                        foreground="#ffffff", arrowcolor="#ffffff")
        style.configure("Horizontal.TProgressbar", troughcolor="#202d3f",
                        background="#2699ee", bordercolor="#202d3f")

    def label(self, parent, text, size=10, color="#aebbd0", bold=False):
        return tk.Label(parent, text=text, bg=parent.cget("bg"), fg=color,
                        font=("Segoe UI", size, "bold" if bold else "normal"))

    def button(self, parent, text, command, primary=False):
        bg = "#167bd0" if primary else "#2b3a4e"
        return tk.Button(parent, text=text, command=command, bg=bg, fg="white",
                         activebackground="#278fe4", activeforeground="white",
                         relief="flat", bd=0, padx=13, pady=9,
                         font=("Segoe UI", 9, "bold"), cursor="hand2")

    def _build(self):
        header = tk.Frame(self.root, bg="#0b111b", padx=24, pady=18)
        header.pack(fill="x")
        tk.Label(header, text="FREAKYFACEKIDD", bg="#0b111b", fg="#f4f8ff",
                 font=("Segoe UI", 21, "bold")).pack(anchor="w")
        tk.Label(header, text="MOD MANAGER   •   PROJECT ZOMBOID",
                 bg="#0b111b", fg="#42aaff", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        tk.Label(header, text="Коллекции · Workshop · зависимости · проверка версий",
                 bg="#0b111b", fg="#91a2b9", font=("Segoe UI", 9)).pack(anchor="w", pady=(5, 0))

        body = tk.Frame(self.root, bg="#111722", padx=18, pady=16)
        body.pack(fill="both", expand=True)

        top = tk.Frame(body, bg="#1a2534", padx=14, pady=12)
        top.pack(fill="x")
        self.label(top, "КОЛЛЕКЦИЯ", 9, "#43aaff", True).grid(row=0, column=0, sticky="w")
        self.collection_combo = ttk.Combobox(top, state="readonly", width=28)
        self.collection_combo.grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.collection_combo.bind("<<ComboboxSelected>>", self.on_collection_change)
        self.button(top, "＋ Создать", self.create_collection, True).grid(row=1, column=1, padx=7)
        self.button(top, "Переименовать", self.rename_collection).grid(row=1, column=2, padx=4)
        self.button(top, "Удалить", self.delete_collection).grid(row=1, column=3, padx=4)
        self.label(top, "Версия игры", 9).grid(row=0, column=4, sticky="w", padx=(24, 0))
        self.version_combo = ttk.Combobox(top, textvariable=self.game_version, width=12,
                                          values=["42.23", "42.22", "42.21", "42.20", "42.x", "41.x"])
        self.version_combo.grid(row=1, column=4, sticky="w", padx=(24, 0), pady=(6, 0))
        top.columnconfigure(5, weight=1)

        settings = tk.Frame(body, bg="#1a2534", padx=14, pady=12)
        settings.pack(fill="x", pady=(12, 0))
        self.label(settings, "ПАПКА УСТАНОВКИ МОДОВ", 9, "#43aaff", True).pack(anchor="w")
        destrow = tk.Frame(settings, bg="#1a2534")
        destrow.pack(fill="x", pady=(7, 0))
        tk.Entry(destrow, textvariable=self.destination, bg="#101722", fg="#eef4fc",
                 insertbackground="white", relief="flat", font=("Segoe UI", 9)).pack(side="left", fill="x", expand=True, ipady=8)
        self.button(destrow, "Обзор…", self.browse).pack(side="left", padx=(8, 0))

        add = tk.Frame(body, bg="#1a2534", padx=14, pady=12)
        add.pack(fill="x", pady=(12, 0))
        self.label(add, "ДОБАВИТЬ WORKSHOP-МОД", 9, "#43aaff", True).pack(anchor="w")
        row = tk.Frame(add, bg="#1a2534")
        row.pack(fill="x", pady=(7, 0))
        tk.Entry(row, textvariable=self.url, bg="#101722", fg="#eef4fc",
                 insertbackground="white", relief="flat", font=("Segoe UI", 9)).pack(side="left", fill="x", expand=True, ipady=8)
        self.button(row, "Добавить", self.add_mod, True).pack(side="left", padx=(8, 0))
        self.download_button = self.button(row, "⬇ Скачать коллекцию", self.download, True)
        self.download_button.pack(side="left", padx=(8, 0))
        self.button(row, "Импорт", self.import_collection).pack(side="left", padx=(8, 0))
        self.button(row, "Экспорт", self.export_collection).pack(side="left", padx=(8, 0))

        panel = tk.Frame(body, bg="#1a2534", padx=14, pady=12)
        panel.pack(fill="both", expand=True, pady=(12, 0))
        bar = tk.Frame(panel, bg="#1a2534")
        bar.pack(fill="x")
        self.label(bar, "МОДЫ В КОЛЛЕКЦИИ", 9, "#43aaff", True).pack(side="left")
        self.button(bar, "Убрать выбранное", self.remove_selected).pack(side="right")
        columns = ("workshop", "modid", "title", "compat", "status")
        self.tree = ttk.Treeview(panel, columns=columns, show="headings", selectmode="extended")
        headers = [("workshop", "WORKSHOP ID", 125), ("modid", "MOD ID", 170),
                   ("title", "НАЗВАНИЕ", 300), ("compat", "ВЕРСИЯ", 190), ("status", "СОСТОЯНИЕ", 190)]
        for col, title, width in headers:
            self.tree.heading(col, text=title)
            self.tree.column(col, width=width, anchor="w")
        self.tree.pack(fill="both", expand=True, pady=(10, 10))
        bottom = tk.Frame(panel, bg="#1a2534")
        bottom.pack(fill="x")
        tk.Label(bottom, textvariable=self.status, bg="#1a2534", fg="#c1ccda",
                 font=("Segoe UI", 9), anchor="w").pack(fill="x")
        self.progress = ttk.Progressbar(bottom, mode="indeterminate")
        self.progress.pack(fill="x", pady=(8, 0))
        tk.Label(body, text=f"v{VERSION}  •  by FreakyFacekidd", bg="#111722",
                 fg="#64748b", font=("Segoe UI", 8)).pack(anchor="e", pady=(7, 0))

    def refresh_collections(self):
        names = list(self.state["collections"])
        self.collection_combo["values"] = names
        if self.current_collection not in names and names:
            self.current_collection = names[0]
        self.collection_combo.set(self.current_collection)
        self.save_state()

    def refresh_mods(self):
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        for mod in self.mods:
            wid = mod["workshop_id"]
            self.tree.insert("", "end", iid=wid, values=(
                wid, mod.get("mod_id") or "—", mod.get("title") or "Workshop item",
                mod.get("compatibility") or "—", mod.get("status", "Ожидает загрузки")))

    def on_collection_change(self, _event=None):
        self.current_collection = self.collection_combo.get()
        self.refresh_mods()
        self.save_state()
        self.status.set(f"Открыта коллекция «{self.current_collection}».")

    def create_collection(self):
        name = simpledialog.askstring("Новая коллекция", "Название коллекции:", parent=self.root)
        if not name:
            return
        name = name.strip()
        if not name or name in self.state["collections"]:
            messagebox.showwarning("Коллекция", "Название пустое или уже используется.")
            return
        self.state["collections"][name] = []
        self.current_collection = name
        self.refresh_collections()
        self.refresh_mods()
        self.status.set(f"Создана коллекция «{name}».")

    def rename_collection(self):
        old = self.current_collection
        name = simpledialog.askstring("Переименовать", "Новое название:", initialvalue=old, parent=self.root)
        if not name:
            return
        name = name.strip()
        if not name or (name != old and name in self.state["collections"]):
            messagebox.showwarning("Коллекция", "Название пустое или уже используется.")
            return
        if name != old:
            self.state["collections"][name] = self.state["collections"].pop(old)
            self.current_collection = name
            self.refresh_collections()
            self.refresh_mods()
            self.status.set(f"Коллекция переименована в «{name}».")

    def delete_collection(self):
        if len(self.state["collections"]) <= 1:
            messagebox.showinfo("Коллекции", "Нельзя удалить последнюю коллекцию.")
            return
        if not messagebox.askyesno("Удалить коллекцию", f"Удалить «{self.current_collection}»? Файлы модов не удаляются."):
            return
        del self.state["collections"][self.current_collection]
        self.current_collection = next(iter(self.state["collections"]))
        self.refresh_collections()
        self.refresh_mods()
        self.status.set("Коллекция удалена. Файлы модов сохранены.")

    def browse(self):
        path = filedialog.askdirectory()
        if path:
            self.destination.set(path)
            self.save_state()

    def add_mod(self):
        try:
            wid = parse_workshop_id(self.url.get())
        except ValueError as exc:
            messagebox.showerror("Workshop ID", str(exc))
            return
        if any(m["workshop_id"] == wid for m in self.mods):
            self.status.set(f"Мод {wid} уже есть в этой коллекции.")
            return
        self.mods.append({"workshop_id": wid, "mod_id": "", "title": "Workshop item",
                          "status": "Ожидает загрузки", "compatibility": ""})
        self.url.set("")
        self.refresh_mods()
        self.save_state()
        self.status.set(f"Добавлен Workshop ID {wid}.")

    def remove_selected(self):
        selected = set(self.tree.selection())
        if not selected:
            return
        self.state["collections"][self.current_collection] = [
            m for m in self.mods if m["workshop_id"] not in selected]
        self.refresh_mods()
        self.save_state()
        self.status.set("Выбранные элементы убраны из коллекции. Файлы на диске не удалены.")

    def download(self):
        if self.busy:
            return
        if not self.mods:
            messagebox.showinfo("Загрузка", "Сначала добавь моды в коллекцию.")
            return
        if not self.destination.get().strip():
            messagebox.showerror("Папка", "Выбери папку установки.")
            return
        self.busy = True
        self.download_button.configure(state="disabled")
        self.progress.start(12)
        pending = [dict(m) for m in self.mods]
        threading.Thread(target=self.worker, args=(pending, self.game_version.get(),
                         self.destination.get()), daemon=True).start()

    def emit(self, kind, *data):
        self.events.put((kind, data))

    def ensure_steamcmd(self):
        self.steamcmd_dir.mkdir(parents=True, exist_ok=True)
        exe = self.steamcmd_dir / "steamcmd.exe"
        if not exe.exists():
            self.emit("status", "Первый запуск: загружаю SteamCMD…")
            archive = self.steamcmd_dir / "steamcmd.zip"
            urllib.request.urlretrieve(STEAMCMD_URL, archive)
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(self.steamcmd_dir)
            archive.unlink(missing_ok=True)
        if not exe.exists():
            raise RuntimeError("Не найден steamcmd.exe.")
        self.emit("status", "Проверяю обновления SteamCMD…")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.run([str(exe), "+quit"], cwd=str(self.steamcmd_dir),
                           capture_output=True, text=True, errors="replace",
                           timeout=600, creationflags=flags)
        except subprocess.TimeoutExpired:
            raise RuntimeError("SteamCMD не завершил первоначальное обновление за 10 минут.")
        return exe

    def worker(self, initial, game_version, destination):
        try:
            self.library_dir.mkdir(parents=True, exist_ok=True)
            exe = self.ensure_steamcmd()
            by_wid = {m["workshop_id"]: m for m in initial}
            queue_ids = list(by_wid)
            scanned = set()

            # Discover Workshop Required Items recursively.
            index = 0
            while index < len(queue_ids):
                wid = queue_ids[index]
                index += 1
                if wid in scanned:
                    continue
                scanned.add(wid)
                self.emit("status", f"Проверяю зависимости Workshop: {wid}…")
                try:
                    for dep in scrape_required_workshop_ids(wid):
                        if dep not in by_wid:
                            by_wid[dep] = {"workshop_id": dep, "mod_id": "",
                                           "title": "Зависимость Workshop",
                                           "status": "Автоматическая зависимость",
                                           "compatibility": "", "auto_added": True}
                            queue_ids.append(dep)
                            self.emit("dependency", dep)
                except Exception as exc:
                    self.emit("status", f"Не удалось прочитать Required Items для {wid}: {exc}")

            # Download all Workshop items first; this lets us build a Mod ID index
            # before installing anything and honoring mod.info dependency order.
            entries = []
            for pos, wid in enumerate(queue_ids, 1):
                self.emit("status", f"Загрузка {pos}/{len(queue_ids)}: Workshop {wid}…")
                self.emit("item_status", wid, "Загрузка через SteamCMD…")
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                cmd = [str(exe), "+login", "anonymous",
                       "+workshop_download_item", APP_ID, wid, "validate", "+quit"]
                proc = subprocess.run(cmd, cwd=str(self.steamcmd_dir), capture_output=True,
                                      text=True, errors="replace", timeout=1800, creationflags=flags)
                output = (proc.stdout or "") + "\n" + (proc.stderr or "")
                root = self.steamcmd_dir / "steamapps" / "workshop" / "content" / APP_ID / wid
                if not root.exists():
                    candidates = list(self.steamcmd_dir.glob(f"**/workshop/content/{APP_ID}/{wid}"))
                    if candidates:
                        root = candidates[0]
                if proc.returncode != 0 or not root.exists():
                    tail = "\n".join(output.splitlines()[-12:])
                    raise RuntimeError(f"SteamCMD не смог скачать {wid} (код {proc.returncode}).\n{tail}")
                roots = find_mod_roots(root)
                if not roots:
                    raise RuntimeError(f"Workshop {wid} скачан, но mod.info не найден.")
                for modroot in roots:
                    info = read_mod_info(modroot)
                    modid = info.get("id", "").strip()
                    title = info.get("name", modid or modroot.name).strip()
                    compat = check_compatibility(info, game_version)
                    entries.append({"workshop_id": wid, "source": modroot, "info": info,
                                    "mod_id": modid, "title": title, "compat": compat})
                    self.emit("item_meta", wid, modid, title, compat)

            # Index all downloaded mods by their internal Project Zomboid Mod ID.
            by_modid = {}
            for entry in entries:
                if entry["mod_id"]:
                    by_modid[entry["mod_id"].lower()] = entry

            # Build dependency edges: dependency -> dependent mod.
            edges = {id(entry): set() for entry in entries}
            indegree = {id(entry): 0 for entry in entries}
            missing = []
            for entry in entries:
                info = entry["info"]
                required_tokens = []
                for key in ("require", "loadmodafter"):
                    raw = info.get(key, "")
                    raw = raw.replace("\\", " ").replace("/", " ")
                    tokens = [x.strip() for x in re.split(r"[,;\s]+", raw) if x.strip()]
                    for token in tokens:
                        if token.lower() not in [x.lower() for x in required_tokens]:
                            required_tokens.append(token)
                for token in required_tokens:
                    dependency = by_modid.get(token.lower())
                    if not dependency:
                        missing.append((entry["workshop_id"], token))
                        continue
                    if dependency is entry:
                        continue
                    a, b = id(dependency), id(entry)
                    if b not in edges[a]:
                        edges[a].add(b)
                        indegree[b] += 1

            # Topological order; if a cycle exists, keep remaining entries stable and warn.
            ready = [entry for entry in entries if indegree[id(entry)] == 0]
            ordered = []
            while ready:
                current = ready.pop(0)
                ordered.append(current)
                for nxt_id in edges[id(current)]:
                    indegree[nxt_id] -= 1
                    if indegree[nxt_id] == 0:
                        nxt = next(e for e in entries if id(e) == nxt_id)
                        ready.append(nxt)
            if len(ordered) != len(entries):
                ordered.extend(e for e in entries if e not in ordered)
                self.emit("status", "Предупреждение: в зависимостях обнаружен цикл; остаток установлен в исходном порядке.")

            # Install dependency-first, naming folders from Mod ID / mod.info name.
            dest = Path(destination).expanduser()
            dest.mkdir(parents=True, exist_ok=True)
            for entry in ordered:
                wid, modroot = entry["workshop_id"], entry["source"]
                info, modid, title, compat = entry["info"], entry["mod_id"], entry["title"], entry["compat"]
                folder_name = safe_folder_name(modid or title)
                lib_item = self.library_dir / wid / folder_name
                lib_item.parent.mkdir(parents=True, exist_ok=True)
                digest = hash_tree(modroot)
                marker = lib_item / ".ffmm_hash"
                if not lib_item.exists() or not marker.exists() or marker.read_text(errors="ignore") != digest:
                    if lib_item.exists():
                        shutil.rmtree(lib_item)
                    shutil.copytree(modroot, lib_item)
                    (lib_item / ".ffmm_hash").write_text(digest, encoding="utf-8")
                target = dest / folder_name
                if target.exists():
                    old_info = read_mod_info(target)
                    if old_info.get("id", "").lower() != modid.lower():
                        target = dest / safe_folder_name(f"{folder_name}_{wid}")
                if target.exists():
                    if hash_tree(target) != digest:
                        shutil.rmtree(target)
                        shutil.copytree(lib_item, target, ignore=shutil.ignore_patterns(".ffmm_hash"))
                else:
                    shutil.copytree(lib_item, target, ignore=shutil.ignore_patterns(".ffmm_hash"))
                self.emit("item_status", wid, "Загружен • установлен")

            for wid, token in missing:
                self.emit("dependency_note", wid, token, "require/loadModAfter")
            self.emit("status", f"Готово: установлено модов: {len(ordered)}. Порядок зависимостей учтён там, где Mod ID найден.")
        except subprocess.TimeoutExpired:
            self.emit("error", "SteamCMD не ответил за 30 минут. Проверь интернет и повтори попытку.")
        except Exception as exc:
            self.emit("error", str(exc))
        finally:
            self.emit("finished")

    def poll_events(self):
        try:
            while True:
                kind, data = self.events.get_nowait()
                if kind == "status":
                    self.status.set(data[0])
                elif kind == "dependency":
                    wid = data[0]
                    if not any(m["workshop_id"] == wid for m in self.mods):
                        self.mods.append({"workshop_id": wid, "mod_id": "", "title": "Зависимость Workshop",
                                          "status": "Автодобавлена", "compatibility": "", "auto_added": True})
                        self.tree.insert("", "end", iid=wid, values=(wid, "—", "Зависимость Workshop", "—", "Автодобавлена"))
                        self.save_state()
                elif kind == "item_meta":
                    wid, modid, title, compat = data
                    for m in self.mods:
                        if m["workshop_id"] == wid:
                            m.update({"mod_id": modid, "title": title, "compatibility": compat})
                    self.refresh_mods()
                    self.save_state()
                elif kind == "item_status":
                    wid, status = data
                    for m in self.mods:
                        if m["workshop_id"] == wid:
                            m["status"] = status
                    self.refresh_mods()
                    self.save_state()
                elif kind == "dependency_note":
                    wid, token, key = data
                    self.status.set(f"В mod.info мода {wid} найдено {key}: {token}. Проверяю связь по Workshop ID/Mod ID.")
                elif kind == "error":
                    messagebox.showerror("Ошибка загрузки", data[0])
                    self.status.set("Загрузка завершилась с ошибкой.")
                elif kind == "finished":
                    self.busy = False
                    self.progress.stop()
                    self.download_button.configure(state="normal")
                    self.save_state()
        except queue.Empty:
            pass
        self.root.after(120, self.poll_events)

    def export_collection(self):
        if not self.mods:
            messagebox.showinfo("Экспорт", "Коллекция пустая.")
            return
        path = filedialog.asksaveasfilename(defaultextension=".pzcollection",
            filetypes=[("PZ collection", "*.pzcollection"), ("JSON", "*.json")])
        if not path:
            return
        data = {"format": "freakyfacekidd-pzcollection", "format_version": 2,
                "collection_name": self.current_collection, "game_version": self.game_version.get(),
                "mods": [{"workshop_id": m["workshop_id"], "mod_id": m.get("mod_id", ""),
                          "title": m.get("title", "")} for m in self.mods]}
        Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        self.status.set(f"Экспортировано: {path}")

    def import_collection(self):
        path = filedialog.askopenfilename(filetypes=[("PZ collection", "*.pzcollection *.json"), ("All files", "*.*")])
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            added = 0
            for entry in data.get("mods", []):
                wid = str(entry.get("workshop_id", "")).strip()
                if not wid.isdigit() or any(m["workshop_id"] == wid for m in self.mods):
                    continue
                self.mods.append({"workshop_id": wid, "mod_id": entry.get("mod_id", ""),
                                  "title": entry.get("title", "Workshop item"),
                                  "status": "Ожидает загрузки", "compatibility": ""})
                added += 1
            self.refresh_mods()
            self.save_state()
            self.status.set(f"Импортировано модов: {added}. Нажми «Скачать коллекцию».")
        except Exception as exc:
            messagebox.showerror("Импорт", str(exc))


if __name__ == "__main__":
    root = tk.Tk()
    app = ModManager(root)
    root.mainloop()
