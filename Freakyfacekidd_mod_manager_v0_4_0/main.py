import json
import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog
from mod_manager_core import (
    apply_collection_to_mods_folder,
    build_collection_payload,
    collect_internal_dependencies,
    decode_collection_payload,
    dedupe_workshop_ids,
    discover_mod_records,
    hash_tree,
    import_collection_into_state,
    install_mod_safely,
    library_item_sources,
    parse_required_workshop_ids,
    safe_extract_zip,
    store_library_item,
    unique_mod_folder_names,
)

APP_ID = "108600"
APP_NAME = "Pz Downloads"
VERSION = "0.5.0"
ASSET_DIR = Path(__file__).resolve().parent / "assets"
STEAMCMD_URL = "https://steamcdn-a.akamaihd.net/client/installer/steamcmd.zip"
APP_DATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "FreakyFacekiddModManager"
STATE_FILE = APP_DATA / "manager_state.json"
LOGGER = logging.getLogger("pz_downloads")
LOGGER.addHandler(logging.NullHandler())


def configure_logging():
    try:
        APP_DATA.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(
            filename=str(APP_DATA / "pz_downloads.log"),
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
            encoding="utf-8",
        )
    except OSError:
        logging.basicConfig(level=logging.INFO)
        LOGGER.exception("Could not create the application log file")


def parse_workshop_id(value):
    value = value.strip()
    if value.isdigit():
        return value
    match = re.search(r"(?:id=|/)(\d{5,})(?:[/?&]|$)", value)
    if match:
        return match.group(1)
    raise ValueError("Вставь ссылку Steam Workshop или числовой Workshop ID.")


def scrape_required_workshop_ids(workshop_id):
    url = f"https://steamcommunity.com/sharedfiles/filedetails/?id={workshop_id}"
    req = urllib.request.Request(
        url, headers={"User-Agent": "PzDownloads/0.4.0 (+public Workshop dependency lookup)"}
    )
    with urllib.request.urlopen(req, timeout=25) as response:
        if response.status != 200:
            raise RuntimeError(f"Steam Workshop вернул HTTP {response.status}.")
        html = response.read().decode("utf-8", errors="ignore")
    if not html.strip():
        raise RuntimeError("Steam Workshop вернул пустую страницу.")
    return parse_required_workshop_ids(html, workshop_id)


class ModManager:
    def __init__(self, root):
        self.root = root
        self.root.title(f"{APP_NAME} by FreakyFacekidd")
        try:
            if os.name == "nt":
                from ctypes import windll
                windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
        icon_png = ASSET_DIR / "pz-downloads.png"
        icon_ico = ASSET_DIR / "pz-downloads.ico"
        if icon_ico.exists() and os.name == "nt":
            try:
                if hasattr(self.root, "iconbitmap"):
                    self.root.iconbitmap(default=str(icon_ico))
            except (tk.TclError, RuntimeError):
                pass
        if icon_png.exists():
            try:
                self.app_icon = tk.PhotoImage(file=str(icon_png))
                if hasattr(self.root, "iconphoto"):
                    self.root.iconphoto(True, self.app_icon)
            except (tk.TclError, RuntimeError):
                pass
        self.root.geometry("1180x790")
        self.root.minsize(980, 660)
        self.root.configure(bg="#f5f7fa")
        self.events = queue.Queue()
        self.busy = False
        self.steamcmd_dir = APP_DATA / "steamcmd"
        self.library_dir = APP_DATA / "library"
        self.state = self.load_state()
        if not isinstance(self.state.get("collection_metadata"), dict):
            self.state["collection_metadata"] = {}
        self.current_collection = self.state.get("active_collection", "Новая коллекция")
        if self.current_collection not in self.state["collections"]:
            self.state["collections"][self.current_collection] = []
        self.game_version = tk.StringVar(value=self.state.get("game_version", "42.23"))
        self.destination = tk.StringVar(value=self.state.get("destination", str(Path.home() / "Zomboid" / "mods")))
        self.game_directory = tk.StringVar(value=self.state.get("game_directory", ""))
        self.theme = tk.StringVar(value=self.state.get("theme", "light"))
        self.url = tk.StringVar()
        self.status = tk.StringVar(value="Готово. Создай коллекцию или добавь Workshop ID.")
        self.page_title = tk.StringVar(value="Главная")
        self.active_page = "Главная"
        self.nav_buttons = {}
        self._style()
        self._build()
        self.refresh_collections()
        self.refresh_mods()
        self.refresh_library()
        self.root.after(120, self.poll_events)

    def load_state(self):
        APP_DATA.mkdir(parents=True, exist_ok=True)
        default = {
            "collections": {"Новая коллекция": []},
            "active_collection": "Новая коллекция",
            "game_version": "42.23",
            "destination": str(Path.home() / "Zomboid" / "mods"),
            "game_directory": "",
            "theme": "light",
        }
        if not STATE_FILE.exists():
            return default
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            collections = data.get("collections") if isinstance(data, dict) else None
            if not isinstance(collections, dict) or not collections:
                raise ValueError("В файле состояния отсутствуют коллекции.")
            for name, mods in collections.items():
                if not isinstance(name, str) or not isinstance(mods, list):
                    raise ValueError("Структура коллекций в файле состояния повреждена.")
                for mod in mods:
                    if (
                        not isinstance(mod, dict)
                        or not str(mod.get("workshop_id", "")).strip().isdigit()
                    ):
                        raise ValueError("Запись Workshop ID в файле состояния повреждена.")
            return data
        except Exception as exc:
            LOGGER.exception("Could not load application state from %s", STATE_FILE)
            raise RuntimeError(
                f"Не удалось прочитать файл состояния. Исходный файл сохранён: {STATE_FILE}. "
                "Исправь или скопируй его перед повторным запуском."
            ) from exc

    def save_state(self):
        applied = self.state.get("applied_collection")
        self.state["active_collection"] = applied or self.state.get("active_collection") or self.current_collection
        self.state["game_version"] = self.game_version.get()
        self.state["destination"] = self.destination.get()
        self.state["game_directory"] = self.game_directory.get()
        self.state["theme"] = self.theme.get()
        temp_path = STATE_FILE.with_name(f".{STATE_FILE.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temp_path.open("w", encoding="utf-8", newline="\n") as stream:
                json.dump(self.state, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, STATE_FILE)
        finally:
            temp_path.unlink(missing_ok=True)

    @property
    def mods(self):
        return self.state["collections"].setdefault(self.current_collection, [])

    def _style(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        dark = self.theme.get() == "dark"
        palette = {
            "tree_bg": "#171f2b" if dark else "#ffffff",
            "tree_fg": "#e6edf7" if dark else "#263449",
            "heading_bg": "#222d3d" if dark else "#f2f5f8",
            "heading_fg": "#b9c6d8" if dark else "#637187",
            "trough": "#303a48" if dark else "#e8edf3",
            "progress": "#70a7e8" if dark else "#397bd1",
            "field": "#202b3a" if dark else "#ffffff",
            "border": "#39465a" if dark else "#dce3eb",
        }
        style.configure(
            "Treeview", background=palette["tree_bg"], fieldbackground=palette["tree_bg"],
            foreground=palette["tree_fg"], rowheight=34, borderwidth=0,
            font=("Segoe UI", 9),
        )
        style.configure(
            "Treeview.Heading", background=palette["heading_bg"], foreground=palette["heading_fg"],
            font=("Segoe UI", 9, "bold"), relief="flat", padding=(9, 9),
        )
        style.map(
            "Treeview", background=[("selected", "#31556f" if dark else "#dcecff")],
            foreground=[("selected", "#ffffff" if dark else "#173b66")],
        )
        style.configure(
            "TCombobox", fieldbackground=palette["field"], background=palette["field"],
            foreground=palette["tree_fg"], arrowcolor=palette["heading_fg"], padding=7,
        )
        style.configure(
            "Horizontal.TProgressbar", troughcolor=palette["trough"],
            background=palette["progress"], bordercolor=palette["border"],
        )

    def _apply_theme(self):
        dark = self.theme.get() == "dark"
        root_bg = "#111827" if dark else "#f5f7fa"
        sidebar_bg = "#17202e" if dark else "#ffffff"
        card_bg = "#202b3a" if dark else "#ffffff"
        text = "#e6edf7" if dark else "#263449"
        muted = "#aab7c7" if dark else "#718096"
        border = "#344155" if dark else "#e5eaf0"
        self.root.configure(bg=root_bg)

        def walk(widget):
            if not hasattr(widget, "winfo_children"):
                return
            try:
                children = widget.winfo_children()
            except (AttributeError, tk.TclError):
                children = getattr(widget, "children", {}).values()
            for child in children:
                walk(child)
            if getattr(widget, "_ff_theme_managed", False):
                return
            try:
                cls = widget.winfo_class()
            except (AttributeError, tk.TclError):
                cls = widget.__class__.__name__
            try:
                if cls in ("Frame", "TFrame"):
                    widget.configure(bg=sidebar_bg if child_theme_sidebar(widget) else
                                     (card_bg if child_theme_card(widget) else root_bg))
                elif cls in ("Label", "TLabel"):
                    widget.configure(bg=widget.cget("bg") if widget.cget("bg") not in (
                        "#f5f7fa", "#ffffff", "#eaf2fc", "#17202e", "#202b3a"
                    ) else root_bg)
                    if dark:
                        widget.configure(fg=text)
                elif cls in ("Button", "TButton"):
                    if dark and str(widget.cget("bg")) not in ("#397bd1", "#2f6fc1"):
                        widget.configure(bg="#202b3a", fg=text, activebackground="#344155",
                                         activeforeground="#ffffff")
                elif cls in ("Entry", "TEntry"):
                    widget.configure(bg=card_bg, fg=text, insertbackground=text,
                                     highlightbackground=border)
            except (AttributeError, tk.TclError):
                pass

        def child_theme_sidebar(widget):
            return False

        def child_theme_card(widget):
            return False

        walk(self.root)
        self._style()

    def set_theme(self, theme):
        if theme not in ("light", "dark"):
            return
        self.theme.set(theme)
        self.save_state()
        self._apply_theme()
        self.status.set("Тёмная тема включена." if theme == "dark" else "Светлая тема включена.")

    def label(self, parent, text="", size=10, color="#526176", bold=False, **kwargs):
        return tk.Label(
            parent, text=text, bg=kwargs.pop("bg", parent.cget("bg")), fg=color,
            font=("Segoe UI", size, "bold" if bold else "normal"), **kwargs,
        )

    def button(self, parent, text, command, primary=False, **kwargs):
        bg = "#397bd1" if primary else "#ffffff"
        fg = "#ffffff" if primary else "#314158"
        hover = "#2f6fc1" if primary else "#f1f5f9"
        btn = tk.Button(
            parent, text=text, command=command, bg=bg, fg=fg,
            activebackground=hover, activeforeground=fg,
            relief="flat", bd=0, padx=13, pady=9,
            font=("Segoe UI", 9, "bold"), cursor="hand2",
            highlightthickness=1, highlightbackground="#dce3eb",
            highlightcolor="#9bbce6", **kwargs,
        )
        btn.bind("<Enter>", lambda _event: btn.configure(bg=hover))
        btn.bind("<Leave>", lambda _event: btn.configure(bg=bg))
        return btn

    def card(self, parent, padding=18):
        border = tk.Frame(parent, bg="#e5eaf0", padx=1, pady=1)
        inner = tk.Frame(border, bg="#ffffff", padx=padding, pady=padding)
        inner.pack(fill="both", expand=True)
        return border, inner

    def section_title(self, parent, title, subtitle=None):
        self.label(parent, title, 16, "#1e2c40", True).pack(anchor="w")
        if subtitle:
            self.label(parent, subtitle, 9, "#718096").pack(anchor="w", pady=(5, 0))

    def input_entry(self, parent, variable, width=None):
        return tk.Entry(
            parent, textvariable=variable, width=width, bg="#ffffff", fg="#27364b",
            insertbackground="#27364b", relief="flat", bd=0,
            highlightthickness=1, highlightbackground="#dce3eb",
            highlightcolor="#80a8df", font=("Segoe UI", 10),
        )

    def _build_tree(self, parent):
        columns = ("workshop", "modid", "title", "compat", "status")
        tree = ttk.Treeview(parent, columns=columns, show="headings", selectmode="extended")
        headers = [
            ("workshop", "WORKSHOP ID", 120), ("modid", "MOD ID", 150),
            ("title", "НАЗВАНИЕ", 240), ("compat", "ВЕРСИЯ", 165),
            ("status", "СОСТОЯНИЕ", 200),
        ]
        for column, title, width in headers:
            tree.heading(column, text=title)
            tree.column(column, width=width, minwidth=95, anchor="w", stretch=True)
        tree.pack(fill="both", expand=True, pady=(13, 0))
        return tree

    def _build(self):
        shell = tk.Frame(self.root, bg="#f5f7fa")
        shell.pack(fill="both", expand=True)

        sidebar = tk.Frame(shell, bg="#ffffff", width=218, padx=16, pady=19)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)
        self.label(sidebar, "Pz Downloads", 17, "#203149", True).pack(anchor="w", padx=5)
        self.label(sidebar, "by FreakyFacekidd", 9, "#8290a2").pack(anchor="w", padx=5, pady=(3, 22))
        separator = tk.Frame(sidebar, bg="#edf0f4", height=1)
        separator.pack(fill="x", pady=(0, 15))

        for title in ("Главная", "Коллекции", "Библиотека", "Настройки"):
            nav = tk.Button(
                sidebar, text=title, command=lambda page=title: self.show_page(page),
                anchor="w", padx=13, pady=11, bg="#ffffff", fg="#536278",
                activebackground="#eff5fc", activeforeground="#2f6fc1",
                relief="flat", bd=0, font=("Segoe UI", 10), cursor="hand2",
            )
            nav.pack(fill="x", pady=2)
            self.nav_buttons[title] = nav

        self.label(sidebar, f"Версия {VERSION}", 8, "#9aa5b3").pack(
            side="bottom", anchor="w", padx=5, pady=(0, 2)
        )
        main = tk.Frame(shell, bg="#f5f7fa")
        main.pack(side="left", fill="both", expand=True)

        header = tk.Frame(main, bg="#f5f7fa", padx=27, pady=20)
        header.pack(fill="x")
        self.label(header, textvariable=self.page_title, size=20, color="#1e2c40", bold=True).pack(anchor="w")
        self.label(header, "Управление модами Project Zomboid", 9, "#758398").pack(anchor="w", pady=(4, 0))

        self.page_host = tk.Frame(main, bg="#f5f7fa", padx=27)
        self.page_host.pack(fill="both", expand=True)
        self.pages = {}
        self._build_home_page()
        self._build_collections_page()
        self._build_library_page()
        self._build_settings_page()

        footer = tk.Frame(main, bg="#f5f7fa", padx=27, pady=11)
        footer.pack(fill="x")
        self.footer_status = tk.Label(
            footer, textvariable=self.status, bg="#f5f7fa", fg="#69788d",
            font=("Segoe UI", 9), anchor="w",
        )
        self.footer_status.pack(fill="x")
        self.show_page("Главная")
        self._apply_theme()

    def _new_page(self, title):
        page = tk.Frame(self.page_host, bg="#f5f7fa")
        page.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.pages[title] = page
        return page

    def _build_home_page(self):
        page = self._new_page("Главная")
        hero_border, hero = self.card(page, 22)
        hero_border.pack(fill="x", pady=(0, 15))
        self.label(hero, "Активная коллекция", 10, "#718096", True).pack(anchor="w")
        self.home_collection = self.label(hero, "", 22, "#203149", True)
        self.home_collection.pack(anchor="w", pady=(5, 5))
        self.home_collection_summary = self.label(hero, "", 10, "#6c7b8e")
        self.home_collection_summary.pack(anchor="w")
        actions = tk.Frame(hero, bg="#ffffff")
        actions.pack(anchor="w", pady=(18, 0))
        self.button(actions, "Открыть коллекции", lambda: self.show_page("Коллекции"), True).pack(side="left")
        self.home_download_button = self.button(actions, "Скачать коллекцию", self.download)
        self.home_download_button.pack(side="left", padx=(9, 0))

        cards = tk.Frame(page, bg="#f5f7fa")
        cards.pack(fill="x")
        self.home_stats = {}
        for key, title in (
            ("mods", "Модов в коллекции"),
            ("library", "Проверено в библиотеке"),
            ("warnings", "Предупреждения"),
        ):
            border, inner = self.card(cards, 16)
            border.pack(side="left", fill="both", expand=True, padx=(0, 12))
            self.label(inner, title, 9, "#718096").pack(anchor="w")
            value = self.label(inner, "0", 22, "#203149", True)
            value.pack(anchor="w", pady=(7, 0))
            self.home_stats[key] = value

        status_border, status_card = self.card(page, 18)
        status_border.pack(fill="x", pady=(15, 0))
        self.label(status_card, "Статус загрузок", 11, "#203149", True).pack(anchor="w")
        self.home_status = self.label(status_card, "", 9, "#6c7b8e", wraplength=680, justify="left")
        self.home_status.pack(anchor="w", pady=(8, 0))
        quick_border, quick = self.card(page, 18)
        quick_border.pack(fill="x", pady=(15, 0))
        self.label(quick, "Быстрые действия", 11, "#203149", True).pack(anchor="w")
        row = tk.Frame(quick, bg="#ffffff")
        row.pack(anchor="w", pady=(11, 0))
        self.button(row, "Добавить Workshop ID", lambda: self.show_page("Коллекции")).pack(side="left")
        self.button(row, "Открыть библиотеку", lambda: self.show_page("Библиотека")).pack(side="left", padx=(8, 0))

    def _build_collections_page(self):
        page = self._new_page("Коллекции")
        collection_border, collection = self.card(page, 16)
        collection_border.pack(fill="x", pady=(0, 13))
        self.label(collection, "Коллекция", 10, "#718096", True).pack(anchor="w")
        collection_row = tk.Frame(collection, bg="#ffffff")
        collection_row.pack(fill="x", pady=(8, 0))
        self.collection_combo = ttk.Combobox(collection_row, state="readonly", width=24)
        self.collection_combo.pack(side="left")
        self.collection_combo.bind("<<ComboboxSelected>>", self.on_collection_change)
        self.button(collection_row, "Создать", self.create_collection, True).pack(side="left", padx=(8, 0))
        self.button(collection_row, "Переименовать", self.rename_collection).pack(side="left", padx=(7, 0))
        self.button(collection_row, "Удалить", self.delete_collection).pack(side="left", padx=(7, 0))
        self.play_button = self.button(collection_row, "Play / Применить", self.apply_and_play, True)
        self.play_button.pack(side="right")

        add_border, add = self.card(page, 16)
        add_border.pack(fill="x", pady=(0, 13))
        self.label(add, "Добавить Workshop-мод", 10, "#718096", True).pack(anchor="w")
        row = tk.Frame(add, bg="#ffffff")
        row.pack(fill="x", pady=(8, 0))
        self.input_entry(row, self.url).pack(side="left", fill="x", expand=True, ipady=8)
        self.button(row, "Добавить", self.add_mod, True).pack(side="left", padx=(8, 0))
        self.download_button = self.button(row, "Скачать коллекцию", self.download)
        self.download_button.pack(side="left", padx=(8, 0))
        self.button(row, "Импорт", self.import_collection).pack(side="left", padx=(8, 0))
        self.button(row, "Экспорт", self.export_collection).pack(side="left", padx=(8, 0))

        list_border, panel = self.card(page, 16)
        list_border.pack(fill="both", expand=True)
        bar = tk.Frame(panel, bg="#ffffff")
        bar.pack(fill="x")
        self.label(bar, "Моды в коллекции", 11, "#203149", True).pack(side="left")
        self.button(bar, "Подробности предупреждений", self.show_warning_details).pack(side="right", padx=(7, 0))
        self.button(bar, "Убрать выбранное", self.remove_selected).pack(side="right")
        self.tree = self._build_tree(panel)
        self.progress = ttk.Progressbar(panel, mode="indeterminate")
        self.progress.pack(fill="x", pady=(10, 0))

    def _build_library_page(self):
        page = self._new_page("Библиотека")
        border, panel = self.card(page, 18)
        border.pack(fill="both", expand=True)
        top = tk.Frame(panel, bg="#ffffff")
        top.pack(fill="x")
        self.label(top, "Локальные копии", 12, "#203149", True).pack(side="left")
        self.button(top, "Обновить", self.refresh_library).pack(side="right")
        self.label(
            panel, "Здесь показаны только локальные моды, прошедшие проверку файлов.",
            9, "#718096",
        ).pack(anchor="w", pady=(7, 0))
        columns = ("cover", "workshop", "modid", "title", "path")
        self.library_tree = ttk.Treeview(panel, columns=columns, show="headings")
        for column, title, width in (
            ("cover", "ОБЛОЖКА", 100),
            ("workshop", "WORKSHOP ID", 125), ("modid", "MOD ID", 180),
            ("title", "НАЗВАНИЕ", 240), ("path", "ПАПКА БИБЛИОТЕКИ", 360),
        ):
            self.library_tree.heading(column, text=title)
            self.library_tree.column(column, width=width, minwidth=95, anchor="w", stretch=True)
        self.library_tree.pack(fill="both", expand=True, pady=(13, 0))

    def _build_settings_page(self):
        page = self._new_page("Настройки")
        theme_border, theme = self.card(page, 20)
        theme_border.pack(fill="x", pady=(0, 14))
        self.section_title(theme, "Оформление", "Тема сохраняется после перезапуска.")
        theme_row = tk.Frame(theme, bg="#ffffff")
        theme_row.pack(fill="x", pady=(12, 0))
        self.button(theme_row, "Светлая", lambda: self.set_theme("light"), True).pack(side="left")
        self.button(theme_row, "Тёмная", lambda: self.set_theme("dark")).pack(
            side="left", padx=(18, 0)
        )
        game_border, game = self.card(page, 20)
        game_border.pack(fill="x", pady=(0, 14))
        self.section_title(game, "Настройки игры", "Значение версии сверяется только с versionMin и versionMax в mod.info.")
        self.label(game, "Версия игры", 9, "#596a80", True).pack(anchor="w", pady=(17, 6))
        self.version_combo = ttk.Combobox(
            game, textvariable=self.game_version, width=18,
            values=["42.23", "42.22", "42.21", "42.20", "42.x", "41.x"],
        )
        self.version_combo.pack(anchor="w")
        self.version_combo.bind("<<ComboboxSelected>>", lambda _event: self.save_state())
        self.version_combo.bind("<FocusOut>", lambda _event: self.save_state())

        install_border, install = self.card(page, 20)
        install_border.pack(fill="x", pady=(0, 14))
        self.section_title(install, "Папки установки", "Моды устанавливаются в выбранную папку модов; папку игры можно сохранить отдельно.")
        self.label(install, "Папка установки модов", 9, "#596a80", True).pack(anchor="w", pady=(17, 6))
        mods_row = tk.Frame(install, bg="#ffffff")
        mods_row.pack(fill="x")
        self.input_entry(mods_row, self.destination).pack(side="left", fill="x", expand=True, ipady=8)
        self.button(mods_row, "Выбрать папку модов", self.browse).pack(side="left", padx=(8, 0))

        self.label(install, "Папка игры (необязательно)", 9, "#596a80", True).pack(anchor="w", pady=(16, 6))
        game_row = tk.Frame(install, bg="#ffffff")
        game_row.pack(fill="x")
        self.input_entry(game_row, self.game_directory).pack(side="left", fill="x", expand=True, ipady=8)
        self.button(game_row, "Выбрать папку игры", self.browse_game).pack(side="left", padx=(8, 0))
        self.button(install, "Сохранить настройки", self.save_settings, True).pack(anchor="w", pady=(17, 0))

    def show_page(self, title):
        self.active_page = title
        self.page_title.set(title)
        self.pages[title].tkraise()
        for name, button in self.nav_buttons.items():
            selected = name == title
            button.configure(
                bg="#eaf2fc" if selected else "#ffffff",
                fg="#2f6fc1" if selected else "#536278",
                font=("Segoe UI", 10, "bold" if selected else "normal"),
            )
        if title == "Главная":
            self.refresh_home()
        elif title == "Библиотека":
            self.refresh_library()

    def refresh_home(self):
        self.home_collection.configure(text=self.current_collection)
        self.home_collection_summary.configure(
            text=f"{len(self.mods)} элементов в коллекции · версия игры {self.game_version.get()}"
        )
        cached = sum(bool(library_item_sources(self.library_dir, mod.get("workshop_id", ""))) for mod in self.mods)
        warnings = sum(len(mod.get("warnings", [])) for mod in self.mods)
        self.home_stats["mods"].configure(text=str(len(self.mods)))
        self.home_stats["library"].configure(text=str(cached))
        self.home_stats["warnings"].configure(text=str(warnings))
        self.home_status.configure(text=self.status.get())

    def refresh_library(self):
        for iid in self.library_tree.get_children():
            self.library_tree.delete(iid)
        if not self.library_dir.exists():
            return
        for item_dir in sorted(self.library_dir.iterdir(), key=lambda path: path.name.casefold()):
            if not item_dir.is_dir() or not item_dir.name.isdigit():
                continue
            for mod_folder in library_item_sources(self.library_dir, item_dir.name):
                for record in discover_mod_records(item_dir.name, mod_folder, self.game_version.get()):
                    iid = f"{item_dir.name}_{mod_folder.name}_{len(self.library_tree.get_children())}"
                    self.library_tree.insert("", "end", iid=iid, values=(
                        "Нет изображения", item_dir.name, record["mod_id"] or "—",
                        record["title"], str(mod_folder),
                    ))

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
            warnings = mod.get("warnings", [])
            status = mod.get("status", "Ожидает загрузки")
            if warnings and status.startswith("Загружен"):
                status = f"{status} · предупреждений: {len(warnings)}"
            self.tree.insert("", "end", iid=wid, values=(
                wid, mod.get("mod_id") or "—", mod.get("title") or "Workshop item",
                mod.get("compatibility") or "—", status))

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
        path = filedialog.askdirectory(title="Выбери папку установки модов")
        if path:
            self.destination.set(path)
            self.save_state()

    def browse_game(self):
        path = filedialog.askdirectory(title="Выбери папку Project Zomboid")
        if path:
            self.game_directory.set(path)
            self.save_state()

    def show_warning_details(self):
        selected = set(self.tree.selection())
        warnings = []
        for mod in self.mods:
            if selected and mod["workshop_id"] not in selected:
                continue
            mod_warnings = mod.get("warnings", [])
            if mod_warnings:
                warnings.append(
                    f"{mod.get('title') or 'Мод'} (Workshop {mod['workshop_id']}):\n"
                    + "\n".join(f"• {warning}" for warning in mod_warnings)
                )
            for dep in mod.get("dependencies", []):
                warnings.append(
                    f"{dep.get('owner_title') or mod.get('title')}: "
                    f"{dep.get('source')} {dep.get('dependency_mod_id')} — "
                    f"{dep.get('status')}\n  {dep.get('details')}"
                )
        if not warnings:
            messagebox.showinfo(
                "Предупреждения",
                "Для выбранных модов критических предупреждений нет.",
            )
            return
        messagebox.showwarning(
            "Подробности предупреждений",
            "\n\n".join(warnings),
        )

    def _active_mods_directory(self):
        configured = self.destination.get().strip()
        if configured:
            destination = Path(configured).expanduser()
            if destination.exists():
                return destination
        game_directory = self.game_directory.get().strip()
        if game_directory:
            game_dir = Path(game_directory).expanduser()
            for candidate in (game_dir / "mods", game_dir):
                if candidate.exists():
                    return candidate
        return Path(configured).expanduser() if configured else None

    def apply_collection(self, launch=False):
        destination = self._active_mods_directory()
        if destination is None:
            messagebox.showerror(
                "Папка игры",
                "Путь к папке модов или папке игры не найден. "
                "Настрой папку установки модов или папку Project Zomboid.",
            )
            self.status.set("Не удалось применить коллекцию: папка игры не настроена.")
            return False
        desired_sources = []
        for mod in self.mods:
            cached = library_item_sources(self.library_dir, mod["workshop_id"])
            if not cached:
                messagebox.showerror(
                    "Применение коллекции",
                    f"Мод «{mod.get('title') or mod['workshop_id']}» отсутствует "
                    "в проверенной библиотеке. Сначала скачай коллекцию.",
                )
                self.status.set("Не удалось применить коллекцию: есть отсутствующие моды.")
                return False
            for source in cached:
                records = discover_mod_records(
                    mod["workshop_id"], source, self.game_version.get()
                )
                record_mod_id = (
                    records[0]["mod_id"] if records else ""
                )
                desired_sources.append((
                    source,
                    record_mod_id or mod.get("mod_id") or source.name,
                ))

        try:
            managed = apply_collection_to_mods_folder(
                destination,
                desired_sources,
                self.state.get("managed_mod_folders", []),
            )
        except Exception as exc:
            LOGGER.exception("Collection application failed")
            messagebox.showerror("Применение коллекции", str(exc))
            self.status.set("Применение коллекции не удалось; коллекция не активирована.")
            return False

        self.state["managed_mod_folders"] = managed
        self.state["applied_collection"] = self.current_collection
        self.save_state()
        self.status.set(f"Коллекция «{self.current_collection}» применена.")

        if launch:
            game_dir = self.game_directory.get().strip()
            if not game_dir:
                messagebox.showwarning(
                    "Запуск игры",
                    "Коллекция применена, но папка игры не настроена.",
                )
                return True
            game_path = Path(game_dir).expanduser()
            executable = None
            for name in ("ProjectZomboid64.exe", "ProjectZomboid.exe", "projectzomboid64"):
                candidate = game_path / name
                if candidate.is_file():
                    executable = candidate
                    break
            if executable is None:
                messagebox.showerror(
                    "Запуск игры",
                    "Коллекция применена, но исполняемый файл Project Zomboid не найден.",
                )
                return True
            try:
                subprocess.Popen([str(executable)], cwd=str(game_path),
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except Exception as exc:
                messagebox.showerror("Запуск игры", f"Не удалось запустить Project Zomboid: {exc}")
        return True

    def apply_and_play(self):
        self.apply_collection(launch=True)

    def save_settings(self):
        self.save_state()
        self.status.set("Настройки сохранены.")
        self.refresh_home()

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
        self.home_download_button.configure(state="disabled")
        self.progress.start(12)
        pending = [dict(m) for m in self.mods]
        self.download_collection = self.current_collection
        try:
            threading.Thread(
                target=self.worker,
                args=(pending, self.game_version.get(), self.destination.get()),
                daemon=True,
            ).start()
        except Exception as exc:
            LOGGER.exception("Could not start the Workshop worker")
            self.busy = False
            self.progress.stop()
            self.download_button.configure(state="normal")
            self.home_download_button.configure(state="normal")
            messagebox.showerror("Ошибка загрузки", str(exc))
            self.status.set("Не удалось запустить загрузку.")

    def emit(self, kind, *data):
        self.events.put((kind, data))

    def ensure_steamcmd(self):
        self.steamcmd_dir.mkdir(parents=True, exist_ok=True)
        exe = self.steamcmd_dir / "steamcmd.exe"
        if not exe.exists():
            self.emit("status", "Первый запуск: загружаю SteamCMD…")
            archive = self.steamcmd_dir / "steamcmd.zip"
            request = urllib.request.Request(
                STEAMCMD_URL,
                headers={"User-Agent": "PzDownloads/0.4.0 SteamCMD bootstrap"},
            )
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    if response.status != 200:
                        raise RuntimeError(f"SteamCMD installer вернул HTTP {response.status}.")
                    content_length = int(response.headers.get("Content-Length") or 0)
                    if content_length > 64 * 1024 * 1024:
                        raise RuntimeError("SteamCMD installer превышает лимит 64 MiB.")
                    written = 0
                    with archive.open("wb") as output:
                        while True:
                            block = response.read(1024 * 1024)
                            if not block:
                                break
                            written += len(block)
                            if written > 64 * 1024 * 1024:
                                raise RuntimeError("SteamCMD installer превысил лимит 64 MiB.")
                            output.write(block)
                with tempfile.TemporaryDirectory(
                    prefix="pz-steamcmd-extract-", dir=APP_DATA
                ) as staging:
                    safe_extract_zip(archive, staging)
                    staged_exe = Path(staging) / "steamcmd.exe"
                    if not staged_exe.is_file():
                        raise RuntimeError("В SteamCMD ZIP отсутствует steamcmd.exe.")
                    shutil.copytree(staging, self.steamcmd_dir, dirs_exist_ok=True)
            except Exception as exc:
                LOGGER.exception("SteamCMD download or safe extraction failed")
                raise RuntimeError(f"Не удалось безопасно подготовить SteamCMD: {exc}") from exc
            finally:
                archive.unlink(missing_ok=True)
        if not exe.exists():
            raise RuntimeError("Не найден steamcmd.exe.")
        self.emit("status", "Проверяю обновления SteamCMD…")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                [str(exe), "+quit"], cwd=str(self.steamcmd_dir),
                capture_output=True, text=True, errors="replace",
                timeout=600, creationflags=flags,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("SteamCMD не завершил первоначальное обновление за 10 минут.")
        if proc.returncode:
            output = (proc.stdout or "") + "\n" + (proc.stderr or "")
            raise RuntimeError(
                "SteamCMD не смог обновиться:\n" + "\n".join(output.splitlines()[-10:])
            )
        return exe

    def download_workshop_item(self, exe, workshop_id, game_version, max_attempts=2):
        errors = []
        root = self.steamcmd_dir / "steamapps" / "workshop" / "content" / APP_ID / workshop_id
        for attempt in range(1, max_attempts + 1):
            self.emit(
                "status",
                f"SteamCMD: Workshop {workshop_id}, попытка {attempt}/{max_attempts}…",
            )
            command = [
                str(exe), "+login", "anonymous", "+workshop_download_item",
                APP_ID, workshop_id, "validate", "+quit",
            ]
            try:
                proc = subprocess.run(
                    command, cwd=str(self.steamcmd_dir), capture_output=True,
                    text=True, errors="replace", timeout=1800,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                output = (proc.stdout or "") + "\n" + (proc.stderr or "")
                if proc.returncode != 0:
                    errors.append(
                        f"попытка {attempt}: код {proc.returncode}; "
                        + "\n".join(output.splitlines()[-8:])
                    )
                else:
                    if not root.is_dir():
                        candidates = list(
                            self.steamcmd_dir.glob(
                                f"**/workshop/content/{APP_ID}/{workshop_id}"
                            )
                        )
                        root = next((candidate for candidate in candidates if candidate.is_dir()), root)
                    records = discover_mod_records(workshop_id, root, game_version) if root.is_dir() else []
                    if records and all(hash_tree(record["source"]) for record in records):
                        return root, records
                    errors.append(
                        f"попытка {attempt}: SteamCMD завершился без проверяемых mod.info и файлов"
                    )
            except subprocess.TimeoutExpired:
                errors.append(f"попытка {attempt}: превышен лимит ожидания 30 минут")
            except OSError as exc:
                errors.append(f"попытка {attempt}: {exc}")

            if attempt < max_attempts:
                time.sleep(2)

        raise RuntimeError(
            f"Не удалось получить полную копию Workshop {workshop_id} за "
            f"{max_attempts} попытки:\n" + "\n".join(errors)
        )

    def worker(self, initial, game_version, destination):
        try:
            self.library_dir.mkdir(parents=True, exist_ok=True)
            by_wid = {str(m["workshop_id"]): m for m in initial}
            queue_ids = dedupe_workshop_ids(by_wid)
            scanned = set()

            # Required Items are Workshop IDs and are discovered recursively.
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
                                           "status": "Автодобавлена · ожидает проверки",
                                           "compatibility": "", "auto_added": True}
                            queue_ids.append(dep)
                            self.emit("dependency", dep)
                except Exception as exc:
                    self.emit(
                        "warning", wid,
                        f"Required Items Workshop не прочитаны: {exc}",
                    )

            # Reuse a complete verified local copy before asking SteamCMD to download.
            entries = []
            missing_downloads = []
            for pos, wid in enumerate(queue_ids, 1):
                cached = library_item_sources(self.library_dir, wid)
                if not cached:
                    missing_downloads.append(wid)
                    continue
                self.emit("status", f"Использую проверенную библиотеку: {pos}/{len(queue_ids)} · {wid}")
                self.emit("item_status", wid, "Проверяется библиотека…")
                for cached_folder in cached:
                    cached_records = discover_mod_records(wid, cached_folder, game_version)
                    if not cached_records:
                        missing_downloads.append(wid)
                        entries = [entry for entry in entries if entry["workshop_id"] != wid]
                        break
                    for record in cached_records:
                        record["library_source"] = record["source"]
                        record["folder_name"] = cached_folder.name
                        record["from_library"] = True
                        entries.append(record)

            # Download only items whose full library copy is missing or corrupt.
            exe = self.ensure_steamcmd() if missing_downloads else None
            for pos, wid in enumerate(dict.fromkeys(missing_downloads), 1):
                self.emit("status", f"Загрузка {pos}/{len(missing_downloads)}: Workshop {wid}…")
                self.emit("item_status", wid, "Загрузка через SteamCMD…")
                root, downloaded_records = self.download_workshop_item(
                    exe, wid, game_version
                )
                if not downloaded_records:
                    raise RuntimeError(f"Workshop {wid} скачан, но mod.info не найден.")
                downloaded_records = unique_mod_folder_names(downloaded_records, wid)
                library_sources = store_library_item(self.library_dir, wid, downloaded_records)
                by_folder = {path.name: path for path in library_sources}
                for record in downloaded_records:
                    record["library_source"] = by_folder[record["folder_name"]]
                    record["from_library"] = False
                    entries.append(record)

            if not entries:
                raise RuntimeError("Не удалось найти ни одного проверенного мода для установки.")

            # The visible item summary supports Workshop items containing several mods.
            for wid in queue_ids:
                item_entries = [entry for entry in entries if entry["workshop_id"] == wid]
                if not item_entries:
                    raise RuntimeError(f"Workshop {wid} не содержит проверенных модов.")
                modids = list(dict.fromkeys(entry["mod_id"] for entry in item_entries if entry["mod_id"]))
                titles = list(dict.fromkeys(entry["title"] for entry in item_entries))
                compats = list(dict.fromkeys(entry["compat"] for entry in item_entries))
                self.emit(
                    "item_meta", wid, ", ".join(modids),
                    " · ".join(titles), " · ".join(compats),
                )

            # These are internal PZ Mod IDs only; they are not converted to Workshop IDs.
            by_modid = {}
            for entry in entries:
                if entry["mod_id"]:
                    by_modid[entry["mod_id"].lower()] = entry

            # Build dependency edges: dependency -> dependent mod.
            edges = {id(entry): set() for entry in entries}
            indegree = {id(entry): 0 for entry in entries}
            missing = []
            dependency_records = collect_internal_dependencies(entries)
            for dep in dependency_records:
                dep_status = dep["status"]
                self.emit("dependency_status", dep)
                if dep_status == "отсутствует":
                    missing.append((
                        dep["owner_workshop_id"], dep["dependency_mod_id"],
                        dep["source"], dep["details"],
                    ))
            for entry in entries:
                info = entry["info"]
                for key in ("require", "loadmodafter"):
                    raw = info.get(key, "")
                    raw = raw.replace("\\", " ").replace("/", " ")
                    tokens = [x.strip() for x in re.split(r"[,;\s]+", raw) if x.strip()]
                    for token in dict.fromkeys(token.casefold() for token in tokens):
                        dependency = by_modid.get(token)
                        if not dependency:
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
                self.emit("warning", "", "В зависимостях обнаружен цикл; часть модов установлена в исходном порядке.")

            # Install only verified library copies, preserving destination conflicts.
            dest = Path(destination).expanduser()
            dest.mkdir(parents=True, exist_ok=True)
            installed_by_wid = {}
            for entry in ordered:
                wid = entry["workshop_id"]
                self.emit("status", f"Устанавливаю проверенный мод: {entry['title']}…")
                install_mod_safely(
                    entry["library_source"], dest, entry["folder_name"],
                    wid, entry["mod_id"],
                )
                installed_by_wid[wid] = installed_by_wid.get(wid, 0) + 1

            for wid, installed_count in installed_by_wid.items():
                self.emit("item_status", wid, f"Загружен · установлено модов: {installed_count}")
            for wid, token, key, reason in missing:
                self.emit("dependency_note", wid, token, key, reason)
            self.emit(
                "status",
                f"Готово: установлено модов: {len(ordered)}. "
                "Порядок учтён только для найденных internal Mod ID.",
            )
        except subprocess.TimeoutExpired:
            LOGGER.exception("SteamCMD bootstrap timed out")
            self.emit("error", "SteamCMD не ответил за 30 минут. Проверь интернет и повтори попытку.")
        except Exception as exc:
            LOGGER.exception("Workshop worker failed")
            self.emit("error", str(exc))
        finally:
            self.emit("finished")

    def _handle_dependency_note(self, wid, token, key, reason):
        collection_name = getattr(self, "download_collection", self.current_collection)
        warning = f"{key}: {token} — {reason}"
        for mod in self.state["collections"].setdefault(collection_name, []):
            if mod["workshop_id"] == wid and warning not in mod.setdefault("warnings", []):
                mod["warnings"].append(warning)
        self.status.set(f"Предупреждение для Workshop {wid}: {key} «{token}».")
        if collection_name == self.current_collection:
            self.refresh_mods()
        self.save_state()

    def poll_events(self):
        try:
            while True:
                kind, data = self.events.get_nowait()
                if kind == "status":
                    self.status.set(data[0])
                elif kind == "dependency":
                    wid = data[0]
                    collection_name = getattr(self, "download_collection", self.current_collection)
                    target_mods = self.state["collections"].setdefault(collection_name, [])
                    if not any(m["workshop_id"] == wid for m in target_mods):
                        target_mods.append({
                            "workshop_id": wid, "mod_id": "",
                            "title": "Зависимость Workshop",
                            "status": "Автодобавлена · ожидает проверки",
                            "compatibility": "", "auto_added": True,
                        })
                        if collection_name == self.current_collection:
                            self.refresh_mods()
                        self.save_state()
                elif kind == "dependency_status":
                    dep = data[0]
                    collection_name = getattr(self, "download_collection", self.current_collection)
                    for mod in self.state["collections"].setdefault(collection_name, []):
                        if mod["workshop_id"] == dep["owner_workshop_id"]:
                            dependencies = mod.setdefault("dependencies", [])
                            if not any(
                                item.get("dependency_mod_id") == dep["dependency_mod_id"]
                                and item.get("source") == dep["source"]
                                for item in dependencies
                            ):
                                dependencies.append(dep)
                            if dep["status"] == "отсутствует":
                                warning = (
                                    f"{dep['owner_title']}: не удалось найти зависимость "
                                    f"{dep['dependency_mod_id']} ({dep['source']}). "
                                    f"{dep['details']}"
                                )
                                warnings = mod.setdefault("warnings", [])
                                if warning not in warnings:
                                    warnings.append(warning)
                    if collection_name == self.current_collection:
                        self.refresh_mods()
                    self.save_state()
                elif kind == "item_meta":
                    wid, modid, title, compat = data
                    collection_name = getattr(self, "download_collection", self.current_collection)
                    for m in self.state["collections"].setdefault(collection_name, []):
                        if m["workshop_id"] == wid:
                            m.update({"mod_id": modid, "title": title, "compatibility": compat})
                    if collection_name == self.current_collection:
                        self.refresh_mods()
                    self.save_state()
                elif kind == "item_status":
                    wid, status = data
                    collection_name = getattr(self, "download_collection", self.current_collection)
                    for m in self.state["collections"].setdefault(collection_name, []):
                        if m["workshop_id"] == wid:
                            m["status"] = status
                    if collection_name == self.current_collection:
                        self.refresh_mods()
                    self.save_state()
                elif kind == "dependency_note":
                    wid, token, key, reason = data
                    self._handle_dependency_note(wid, token, key, reason)
                elif kind == "warning":
                    wid, warning = data
                    collection_name = getattr(self, "download_collection", self.current_collection)
                    if wid:
                        for mod in self.state["collections"].setdefault(collection_name, []):
                            if mod["workshop_id"] == wid and warning not in mod.setdefault("warnings", []):
                                mod["warnings"].append(warning)
                        if collection_name == self.current_collection:
                            self.refresh_mods()
                        self.save_state()
                    self.status.set(warning)
                elif kind == "error":
                    messagebox.showerror("Ошибка загрузки", data[0])
                    self.status.set("Загрузка завершилась с ошибкой.")
                elif kind == "finished":
                    self.busy = False
                    self.progress.stop()
                    self.download_button.configure(state="normal")
                    self.home_download_button.configure(state="normal")
                    self.save_state()
                if self.active_page == "Главная":
                    self.refresh_home()
        except queue.Empty:
            pass
        except Exception as exc:
            LOGGER.exception("Could not process a Tkinter event")
            self.status.set(f"Не удалось обработать событие: {exc}")
        finally:
            self.root.after(120, self.poll_events)

    def export_collection(self):
        path = filedialog.asksaveasfilename(defaultextension=".pzcollection",
            filetypes=[("PZ collection", "*.pzcollection"), ("JSON", "*.json")])
        if not path:
            return
        metadata = self.state.setdefault("collection_metadata", {}).get(
            self.current_collection, {}
        )
        sources = metadata.get("imported_sources", []) if isinstance(metadata, dict) else []
        data = build_collection_payload(
            self.current_collection, self.game_version.get(), self.mods, sources
        )
        Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        self.status.set(f"Экспортировано: {path}")

    def import_collection(self):
        path = filedialog.askopenfilename(filetypes=[("PZ collection", "*.pzcollection *.json"), ("All files", "*.*")])
        if not path:
            return
        try:
            payload = decode_collection_payload(Path(path).read_text(encoding="utf-8"))
            result = import_collection_into_state(self.state, self.current_collection, payload)
            if result["game_version"]:
                self.game_version.set(result["game_version"])
            self.refresh_mods()
            self.save_state()
            source = result["source_name"] or "без названия"
            self.status.set(
                f"Импорт «{source}» в «{self.current_collection}»: "
                f"добавлено {result['added']} модов; всего {result['total']}."
            )
            self.refresh_home()
        except Exception as exc:
            messagebox.showerror("Импорт", str(exc))


def run_app():
    configure_logging()
    root = tk.Tk()
    try:
        ModManager(root)
    except Exception as exc:
        LOGGER.exception("Application startup failed")
        try:
            messagebox.showerror("Ошибка запуска Pz Downloads", str(exc))
        finally:
            root.destroy()
        return 1
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_app())