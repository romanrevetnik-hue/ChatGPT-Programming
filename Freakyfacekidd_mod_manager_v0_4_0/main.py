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
import urllib.error
import webbrowser
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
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
    discover_legacy_managed_mod_folders,
    find_mod_roots,
    hash_tree,
    import_collection_into_state,
    install_mod_safely,
    library_item_sources,
    parse_required_workshop_ids,
    read_mod_info,
    safe_extract_zip,
    store_library_item,
    unique_mod_folder_names,
)

APP_ID = "108600"
APP_NAME = "Pz Downloads"
VERSION = "0.6.0"
ASSET_DIR = Path(__file__).resolve().parent / "assets"
STEAMCMD_URL = "https://steamcdn-a.akamaihd.net/client/installer/steamcmd.zip"
APP_DATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "FreakyFacekiddModManager"
STATE_FILE = APP_DATA / "manager_state.json"
LOGGER = logging.getLogger("pz_downloads")
LOGGER.addHandler(logging.NullHandler())
STEAM_REQUEST_LIMIT = 2
STEAM_REQUEST_SEMAPHORE = threading.BoundedSemaphore(STEAM_REQUEST_LIMIT)
STEAM_RETRY_ATTEMPTS = 3


class SteamRateLimitError(RuntimeError):
    """Steam refused dependency lookup requests because of rate limiting."""


def _retry_after_seconds(value):
    if not value:
        return None
    try:
        return max(0, float(value))
    except (TypeError, ValueError):
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(0, (retry_at - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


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


def scrape_required_workshop_ids(workshop_id, max_attempts=STEAM_RETRY_ATTEMPTS):
    max_attempts = max(1, min(int(max_attempts), STEAM_RETRY_ATTEMPTS))
    url = f"https://steamcommunity.com/sharedfiles/filedetails/?id={workshop_id}"
    req = urllib.request.Request(
        url, headers={"User-Agent": "PzDownloads/0.6.0 (+public Workshop dependency lookup)"}
    )
    for attempt in range(1, max_attempts + 1):
        retry_after = None
        try:
            with STEAM_REQUEST_SEMAPHORE:
                with urllib.request.urlopen(req, timeout=25) as response:
                    if response.status != 200:
                        raise RuntimeError(f"Steam Workshop вернул HTTP {response.status}.")
                    html = response.read().decode("utf-8", errors="ignore")
            if not html.strip():
                raise RuntimeError("Steam Workshop вернул пустую страницу.")
            return parse_required_workshop_ids(html, workshop_id)
        except urllib.error.HTTPError as exc:
            if exc.code != 429:
                raise
            headers = exc.headers or exc.hdrs
            retry_after = _retry_after_seconds(
                headers.get("Retry-After") if headers is not None else None
            )
            if attempt == max_attempts:
                raise SteamRateLimitError(
                    "Не удалось проверить зависимость: Steam временно ограничил запросы"
                ) from exc
        if attempt < max_attempts:
            delay = min(retry_after if retry_after is not None else 2 ** attempt, 60)
            time.sleep(delay)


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
        self.buttons = []
        self.dependency_busy = False
        self._style()
        try:
            self.root.bind_all("<Map>", self._theme_mapped_widget, add="+")
        except (AttributeError, tk.TclError):
            pass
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
        self.state["active_collection"] = self.current_collection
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
            "root": "#111827" if dark else "#f5f7fa",
            "card": "#202b3a" if dark else "#ffffff",
            "text": "#e6edf7" if dark else "#263449",
            "muted": "#aab7c7" if dark else "#718096",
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
        for name in (
            "TFrame", "TLabel", "TButton", "TEntry", "TCheckbutton",
            "TRadiobutton", "TNotebook", "TLabelframe", "TLabelframe.Label",
            "TScale", "TSeparator", "Vertical.TScrollbar", "Horizontal.TScrollbar",
        ):
            style.configure(
                name, background=palette["root"], foreground=palette["text"],
                fieldbackground=palette["field"], bordercolor=palette["border"],
                troughcolor=palette["trough"],
            )
        style.configure(
            "TNotebook.Tab", background=palette["card"],
            foreground=palette["text"], padding=(10, 6),
        )
        style.map(
            "TButton",
            background=[
                ("disabled", palette["root"]),
                ("pressed", "#31556f" if dark else "#dcecff"),
                ("active", "#344155" if dark else "#e5eaf0"),
                ("focus", palette["card"]),
            ],
            foreground=[
                ("disabled", palette["muted"]),
                ("pressed", palette["text"]),
                ("active", palette["text"]),
            ],
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", palette["field"])],
            foreground=[("readonly", palette["text"])],
            selectbackground=[("readonly", "#31556f" if dark else "#dcecff")],
            selectforeground=[("readonly", "#ffffff" if dark else "#173b66")],
        )

    def _apply_theme(self):
        dark = self.theme.get() == "dark"
        palette = {
            "root": "#111827" if dark else "#f5f7fa",
            "sidebar": "#17202e" if dark else "#ffffff",
            "card": "#202b3a" if dark else "#ffffff",
            "border": "#344155" if dark else "#e5eaf0",
            "separator": "#344155" if dark else "#edf0f4",
            "text": "#e6edf7" if dark else "#263449",
            "button_text": "#e6edf7" if dark else "#314158",
            "muted": "#aab7c7" if dark else "#718096",
            "field": "#202b3a" if dark else "#ffffff",
            "button_hover": "#344155" if dark else "#f1f5f9",
            "entry_border": "#344155" if dark else "#dce3eb",
            "accent": "#397bd1",
        }
        self._theme_widget(self.root, palette)

        def walk(widget):
            try:
                children = widget.winfo_children()
            except (AttributeError, tk.TclError):
                children = getattr(widget, "children", {}).values()
            for child in children:
                self._theme_widget(child, palette)
                walk(child)

        walk(self.root)
        self._style()
        for button in self.buttons:
            self._apply_button_theme(button)

    def _theme_widget(self, widget, palette):
        try:
            cls = widget.winfo_class()
        except (AttributeError, tk.TclError):
            cls = widget.__class__.__name__
        keys = (
            "bg", "fg", "activebackground", "activeforeground", "insertbackground",
            "highlightbackground", "highlightcolor", "selectbackground",
            "selectforeground", "troughcolor",
        )
        originals = getattr(widget, "_pz_theme_original", None)
        if originals is None:
            originals = {}
            for key in keys:
                try:
                    originals[key] = widget.cget(key)
                except (AttributeError, tk.TclError):
                    continue
            try:
                widget._pz_theme_original = originals
            except AttributeError:
                return

        original_bg = str(originals.get("bg", ""))
        parent = getattr(widget, "master", None)
        parent_role = getattr(parent, "_pz_theme_role", None)
        bg_roles = {
            "#f5f7fa": "root", "#111827": "root",
            "#ffffff": "sidebar" if parent_role == "sidebar" else "card",
            "#17202e": "sidebar", "#202b3a": "card", "#e5eaf0": "border",
            "#edf0f4": "separator", "#eaf2fc": "button_hover",
            "#397bd1": "accent", "#2f6fc1": "accent",
        }
        role = getattr(
            widget, "_pz_theme_role",
            bg_roles.get(original_bg.lower(), parent_role or "card"),
        )
        try:
            widget._pz_theme_role = role
        except AttributeError:
            pass

        dark = self.theme.get() == "dark"
        ttk_classes = {
            "TButton", "TLabel", "TFrame", "Treeview", "TCombobox",
            "TEntry", "Progressbar", "TProgressbar", "Scrollbar",
            "TCheckbutton", "TRadiobutton", "TNotebook", "TNotebook.Tab",
            "TLabelframe", "TLabelframe.Label", "TScale", "TSeparator",
        }
        if cls in ttk_classes:
            self._theme_ttk_widget(widget, cls, role, palette, dark)
            return
        if cls == "Button":
            self._register_button(widget)
            self._apply_button_theme(widget)
            return

        fg_value = str(originals.get("fg", "")).lower()
        dark_fg = {
            "#203149": palette["text"], "#1e2c40": palette["text"],
            "#263449": palette["text"], "#27364b": palette["text"],
            "#314158": palette["button_text"], "#526176": palette["muted"],
            "#536278": palette["muted"], "#596a80": palette["muted"],
            "#637187": palette["muted"], "#69788d": palette["muted"],
            "#6c7b8e": palette["muted"], "#718096": palette["muted"],
            "#758398": palette["muted"], "#8290a2": palette["muted"],
            "#9aa5b3": palette["muted"], "#ffffff": "#ffffff",
        }
        options = {}
        if "bg" in originals:
            options["bg"] = palette.get(role, originals["bg"])
        if "fg" in originals:
            options["fg"] = dark_fg.get(fg_value, originals["fg"]) if dark else originals["fg"]
        if "activebackground" in originals:
            active = str(originals["activebackground"]).lower()
            options["activebackground"] = (
                palette["button_hover"] if active not in ("#2f6fc1", "#397bd1")
                else "#2f6fc1"
            )
        if "activeforeground" in originals:
            options["activeforeground"] = "#ffffff" if dark else originals["activeforeground"]
        if "insertbackground" in originals:
            options["insertbackground"] = palette["text"] if dark else originals["insertbackground"]
        if "highlightbackground" in originals:
            options["highlightbackground"] = palette["entry_border"] if dark else originals["highlightbackground"]
        if "highlightcolor" in originals:
            options["highlightcolor"] = "#80a8df" if not dark else "#70a7e8"
        for key in ("selectbackground", "troughcolor"):
            if key in originals and originals[key]:
                options[key] = "#31556f" if dark else originals[key]
        if "selectforeground" in originals and originals["selectforeground"]:
            options["selectforeground"] = "#ffffff" if dark else originals["selectforeground"]
        if cls in ("Entry", "Text", "Listbox"):
            options.update(
                bg=palette["field"], fg=palette["text"],
                insertbackground=palette["text"],
                selectbackground="#31556f" if dark else "#dcecff",
                selectforeground="#ffffff" if dark else "#173b66",
            )
        if options:
            try:
                widget.configure(**options)
            except (AttributeError, tk.TclError):
                pass

    def _theme_ttk_widget(self, widget, cls, role, palette, dark):
        try:
            style = ttk.Style()
            style_name = f"Pz{role.title()}.{cls}"
            background = palette.get(role, palette["card"])
            text = palette["text"]
            style.configure(
                style_name, background=background, foreground=text,
                fieldbackground=palette["field"], bordercolor=palette["border"],
                troughcolor=palette["border"],
            )
            if cls == "Treeview":
                style.configure(
                    f"{style_name}.Heading",
                    background="#222d3d" if dark else "#f2f5f8",
                    foreground="#b9c6d8" if dark else "#637187",
                )
                style.map(
                    style_name,
                    background=[("selected", "#31556f" if dark else "#dcecff")],
                    foreground=[("selected", "#ffffff" if dark else "#173b66")],
                )
            elif cls == "TButton":
                style.map(
                    style_name,
                    background=[
                        ("disabled", palette["root"]),
                        ("pressed", "#31556f" if dark else "#dcecff"),
                        ("active", "#344155" if dark else "#e5eaf0"),
                        ("focus", background),
                    ],
                    foreground=[
                        ("disabled", palette["muted"]),
                        ("pressed", text),
                        ("active", text),
                    ],
                )
            elif cls == "TCombobox":
                style.map(
                    style_name,
                    fieldbackground=[("readonly", palette["field"])],
                    foreground=[("readonly", text)],
                )
            widget.configure(style=style_name)
        except (AttributeError, tk.TclError):
            LOGGER.exception("Could not apply ttk theme to %s", cls)

    def _theme_mapped_widget(self, event):
        self._theme_widget(event.widget, {
            "root": "#111827" if self.theme.get() == "dark" else "#f5f7fa",
            "sidebar": "#17202e" if self.theme.get() == "dark" else "#ffffff",
            "card": "#202b3a" if self.theme.get() == "dark" else "#ffffff",
            "border": "#344155" if self.theme.get() == "dark" else "#e5eaf0",
            "separator": "#344155" if self.theme.get() == "dark" else "#edf0f4",
            "text": "#e6edf7" if self.theme.get() == "dark" else "#263449",
            "button_text": "#e6edf7" if self.theme.get() == "dark" else "#314158",
            "muted": "#aab7c7" if self.theme.get() == "dark" else "#718096",
            "field": "#202b3a" if self.theme.get() == "dark" else "#ffffff",
            "button_hover": "#344155" if self.theme.get() == "dark" else "#f1f5f9",
            "entry_border": "#344155" if self.theme.get() == "dark" else "#dce3eb",
            "accent": "#397bd1",
        })

    def _register_button(self, button):
        if getattr(button, "_pz_theme_registered", False):
            return
        button._pz_theme_registered = True
        self.buttons.append(button)
        bindings = (
            ("<Enter>", "hover"),
            ("<Leave>", "normal"),
            ("<ButtonPress-1>", "pressed"),
            ("<ButtonRelease-1>", "hover"),
            ("<FocusIn>", "focus"),
            ("<FocusOut>", "normal"),
        )
        for event, state in bindings:
            try:
                button.bind(
                    event,
                    lambda _event, target=button, target_state=state:
                    self._apply_button_theme(target, target_state),
                    add="+",
                )
            except (AttributeError, tk.TclError, TypeError):
                pass

    def _apply_button_theme(self, button, interaction="normal"):
        dark = self.theme.get() == "dark"
        primary = bool(getattr(button, "_pz_theme_primary", False))
        selected = bool(getattr(button, "_pz_theme_selected", False))
        disabled = str(button.cget("state")).lower() == "disabled"
        normal_bg = (
            "#397bd1" if primary else
            ("#25374f" if dark else "#eaf2fc") if selected else
            ("#202b3a" if dark else "#ffffff")
        )
        hover_bg = (
            "#2f6fc1" if primary else
            ("#344155" if dark else "#dcecff") if selected else
            ("#344155" if dark else "#f1f5f9")
        )
        pressed_bg = "#284b70" if dark else "#d2e5fb"
        background = (
            "#17202e" if dark else "#f2f5f8"
        ) if disabled else (
            pressed_bg if interaction == "pressed" else
            hover_bg if interaction == "hover" else
            normal_bg
        )
        foreground = (
            "#8290a2" if dark else "#9aa5b3"
        ) if disabled else (
            "#ffffff" if primary else
            ("#8fc0ff" if dark else "#2f6fc1") if selected else
            ("#e6edf7" if dark else "#314158")
        )
        try:
            button.configure(
                bg=background,
                fg=foreground,
                activebackground=pressed_bg if interaction == "pressed" else hover_bg,
                activeforeground=foreground,
                disabledforeground="#8290a2" if dark else "#9aa5b3",
                highlightbackground="#344155" if dark else "#dce3eb",
                highlightcolor="#70a7e8" if dark else "#80a8df",
                highlightthickness=2 if interaction == "focus" else 1,
                cursor="arrow" if disabled else "hand2",
            )
        except (AttributeError, tk.TclError):
            pass

    def set_button_state(self, button, state):
        button.configure(state=state)
        self._apply_button_theme(button)

    def set_theme(self, theme):
        if theme not in ("light", "dark"):
            return
        self.theme.set(theme)
        self._apply_theme()
        self.save_state()
        self.status.set("Тёмная тема включена." if theme == "dark" else "Светлая тема включена.")

    def label(self, parent, text="", size=10, color="#526176", bold=False, **kwargs):
        return tk.Label(
            parent, text=text, bg=kwargs.pop("bg", parent.cget("bg")), fg=color,
            font=("Segoe UI", size, "bold" if bold else "normal"), **kwargs,
        )

    def button(self, parent, text, command, primary=False, **kwargs):
        options = {
            "relief": "flat",
            "bd": 0,
            "padx": 13,
            "pady": 9,
            "font": ("Segoe UI", 9, "bold"),
            "cursor": "hand2",
            "highlightthickness": 1,
        }
        options.update(kwargs)
        btn = tk.Button(parent, text=text, command=command, **options)
        btn._pz_theme_primary = primary
        self._register_button(btn)
        self._apply_button_theme(btn)
        return btn

    def card(self, parent, padding=18):
        border = tk.Frame(parent, bg="#e5eaf0", padx=1, pady=1)
        border._pz_theme_role = "border"
        inner = tk.Frame(border, bg="#ffffff", padx=padding, pady=padding)
        inner._pz_theme_role = "card"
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
        sidebar._pz_theme_role = "sidebar"
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)
        self.label(sidebar, "Pz Downloads", 17, "#203149", True).pack(anchor="w", padx=5)
        self.label(sidebar, "by FreakyFacekidd", 9, "#8290a2").pack(anchor="w", padx=5, pady=(3, 22))
        separator = tk.Frame(sidebar, bg="#edf0f4", height=1)
        separator.pack(fill="x", pady=(0, 15))

        for title in ("Главная", "Коллекции", "Библиотека", "Настройки"):
            nav = self.button(
                sidebar, title, lambda page=title: self.show_page(page),
                anchor="w", padx=13, pady=11, font=("Segoe UI", 10),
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
        self.dependency_check_button = self.button(
            bar, "Проверить зависимости", self.check_dependencies
        )
        self.dependency_check_button.pack(side="right", padx=(7, 0))
        self.button(bar, "Предупреждения", self.show_warning_details).pack(side="right", padx=(7, 0))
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
            button._pz_theme_selected = name == title
            button.configure(font=("Segoe UI", 10, "bold" if name == title else "normal"))
            self._apply_button_theme(button)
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
        warnings = sum(
            len(mod.get("warnings", []))
            + sum(
                dep.get("status") not in ("установлена", "найдена", "в коллекции")
                for dep in mod.get("dependencies", [])
            )
            for mod in self.mods
        )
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
            dependency_issues = sum(
                dependency.get("status") not in ("установлена", "найдена", "в коллекции")
                for dependency in mod.get("dependencies", [])
            )
            if dependency_issues:
                status = f"{status} · проблем зависимостей: {dependency_issues}"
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
        dependencies = []
        warnings = []
        for mod in self.mods:
            if selected and mod["workshop_id"] not in selected:
                continue
            warnings.extend(
                (mod.get("title") or "Мод", warning, None)
                for warning in mod.get("warnings", [])
            )
            dependencies.extend(
                (mod, dep) for dep in mod.get("dependencies", [])
            )
        if not warnings and not dependencies:
            messagebox.showinfo(
                "Предупреждения",
                "Проверка не нашла проблем. Нажми «Проверить зависимости», чтобы обновить результат.",
            )
            return
        window = tk.Toplevel(self.root)
        window.title("Dependency Assistant · Предупреждения")
        window.geometry("760x540")
        window.minsize(600, 360)
        body = tk.Frame(window, bg="#f5f7fa", padx=20, pady=18)
        body.pack(fill="both", expand=True)
        self.label(
            body, "Зависимости коллекции", 16, "#203149", True
        ).pack(anchor="w")
        self.label(
            body, "Каждая связь показана вместе с модом, который её требует.", 9,
        ).pack(anchor="w", pady=(4, 12))
        rows = tk.Frame(body, bg="#f5f7fa")
        rows.pack(fill="both", expand=True)
        for owner, warning, _ in warnings:
            border, card = self.card(rows, 10)
            border.pack(fill="x", pady=(0, 7))
            self.label(card, owner, 10, "#203149", True).pack(anchor="w")
            self.label(card, warning, 9, "#718096", wraplength=680, justify="left").pack(
                anchor="w", pady=(3, 0)
            )
        for mod, dep in dependencies:
            border, card = self.card(rows, 10)
            border.pack(fill="x", pady=(0, 7))
            dependency_name = (
                dep.get("dependency_title")
                or dep.get("dependency_mod_id")
                or dep.get("workshop_id")
                or "Зависимость"
            )
            title = f"{mod.get('title') or 'Мод'} требует: {dependency_name}"
            self.label(card, title, 10, "#203149", True).pack(anchor="w")
            ids = []
            if dep.get("dependency_mod_id"):
                ids.append(f"Mod ID: {dep['dependency_mod_id']}")
            if dep.get("workshop_id"):
                ids.append(f"Workshop ID: {dep['workshop_id']}")
            identity = " · ".join(ids) if ids else "ID неизвестен"
            self.label(
                card,
                f"{identity} · Источник: {dep.get('source', 'неизвестен')} · "
                f"Статус: {dep.get('status', 'не проверена')}",
                9, "#718096",
            ).pack(anchor="w", pady=(3, 0))
            self.label(
                card, dep.get("details", ""), 9, "#718096",
                wraplength=680, justify="left",
            ).pack(anchor="w", pady=(3, 0))
            self.button(
                card, "Открыть зависимость",
                lambda dependency=dep: self.open_dependency(dependency),
            ).pack(anchor="w", pady=(7, 0))
        window.bind("<Map>", self._theme_mapped_widget, add="+")
        self._apply_theme()

    def open_dependency(self, dependency):
        url = str(dependency.get("workshop_url", "")).strip()
        workshop_id = str(dependency.get("workshop_id", "")).strip()
        if url and workshop_id.isdigit() and url == (
            f"https://steamcommunity.com/sharedfiles/filedetails/?id={workshop_id}"
        ):
            webbrowser.open(url)
            return
        mod_id = str(dependency.get("dependency_mod_id", "")).strip()
        if mod_id:
            messagebox.showinfo(
                "Ручной поиск зависимости",
                f"Достоверная Workshop-ссылка неизвестна.\n\n"
                f"Внутренний Mod ID: {mod_id}\n"
                "Найди этот Mod ID в Steam Workshop и добавь найденный мод в коллекцию.",
            )
        else:
            messagebox.showinfo(
                "Ссылка неизвестна",
                "Достоверный Workshop ID или URL для этой зависимости неизвестен. "
                "Лаунчер не будет придумывать ссылку.",
            )

    def _workshop_dependency(self, owner, dependency_id, in_collection):
        return {
            "owner_title": str(owner.get("title") or owner.get("workshop_id") or "Мод"),
            "owner_mod_id": str(owner.get("mod_id") or ""),
            "owner_workshop_id": str(owner.get("workshop_id") or ""),
            "dependency_mod_id": "",
            "dependency_title": f"Workshop item {dependency_id}",
            "source": "Steam Workshop · Required Items",
            "workshop_id": dependency_id,
            "workshop_url": (
                f"https://steamcommunity.com/sharedfiles/filedetails/?id={dependency_id}"
            ),
            "status": "в коллекции" if in_collection else "отсутствует",
            "details": (
                "Найденный Required Item уже добавлен в эту коллекцию."
                if in_collection else
                "Steam указал этот Required Item, но в текущей коллекции его нет."
            ),
        }

    def check_dependencies(self):
        if self.busy or self.dependency_busy:
            return
        if not self.mods:
            messagebox.showinfo("Dependency Assistant", "Сначала добавь моды в коллекцию.")
            return
        self.dependency_busy = True
        self.set_button_state(self.dependency_check_button, "disabled")
        self.progress.start(12)
        collection = self.current_collection
        self.download_collection = collection
        items = [dict(item) for item in self.mods]
        self.status.set(f"Проверяю зависимости коллекции «{collection}»…")
        self.emit("dependency_reset", collection)
        try:
            threading.Thread(
                target=self.dependency_worker,
                args=(collection, items, str(self.library_dir), self.destination.get()),
                daemon=True,
            ).start()
        except Exception as exc:
            self.dependency_busy = False
            self.set_button_state(self.dependency_check_button, "normal")
            LOGGER.exception("Could not start dependency verification")
            messagebox.showerror("Dependency Assistant", str(exc))
            self.status.set("Не удалось запустить проверку зависимостей.")

    def dependency_worker(self, collection, mods, library_dir, destination):
        try:
            collection_ids = {str(mod.get("workshop_id", "")) for mod in mods}
            entries = []
            for mod in mods:
                wid = str(mod.get("workshop_id", ""))
                local_records = []
                metadata_error = False
                try:
                    for source in library_item_sources(library_dir, wid):
                        local_records.extend(discover_mod_records(wid, source, ""))
                    entries.extend(local_records)
                except Exception as exc:
                    metadata_error = True
                    LOGGER.exception("Could not inspect dependency metadata for %s", wid)
                    self.emit("dependency_status", {
                        "owner_title": mod.get("title") or wid,
                        "owner_mod_id": mod.get("mod_id", ""),
                        "owner_workshop_id": wid,
                        "dependency_mod_id": "",
                        "dependency_title": "mod.info",
                        "source": "Локальная библиотека",
                        "workshop_id": "",
                        "workshop_url": "",
                        "status": "не проверена",
                        "details": f"Не удалось прочитать локальные данные мода: {exc}",
                    })
                if not local_records and not metadata_error:
                    self.emit("dependency_status", {
                        "owner_title": mod.get("title") or wid,
                        "owner_mod_id": "",
                        "owner_workshop_id": wid,
                        "dependency_mod_id": "",
                        "dependency_title": "Внутренние зависимости",
                        "source": "Локальная библиотека",
                        "workshop_id": "",
                        "workshop_url": "",
                        "status": "не проверена",
                        "details": (
                            "В проверенной библиотеке нет mod.info для этого мода. "
                            "Его внутренние Mod ID нельзя проверить без загрузки."
                        ),
                    })
                if mod.get("mod_id"):
                    entries.append({
                        "workshop_id": wid,
                        "mod_id": mod["mod_id"],
                        "title": mod.get("title", wid),
                        "info": {},
                    })
                self.emit("status", f"Проверяю Steam Workshop: {wid}…")
                try:
                    for dependency_id in scrape_required_workshop_ids(wid):
                        self.emit(
                            "dependency_status",
                            self._workshop_dependency(
                                mod, dependency_id, dependency_id in collection_ids
                            ),
                        )
                except SteamRateLimitError as exc:
                    self.emit("dependency_status", {
                        "owner_title": mod.get("title") or wid,
                        "owner_mod_id": mod.get("mod_id", ""),
                        "owner_workshop_id": wid,
                        "dependency_mod_id": "Required Items",
                        "dependency_title": "Workshop dependency list",
                        "source": "Steam Workshop",
                        "workshop_id": "",
                        "workshop_url": "",
                        "status": "проверка временно недоступна",
                        "details": str(exc),
                    })
                except Exception as exc:
                    self.emit("dependency_status", {
                        "owner_title": mod.get("title") or wid,
                        "owner_mod_id": mod.get("mod_id", ""),
                        "owner_workshop_id": wid,
                        "dependency_mod_id": "Required Items",
                        "dependency_title": "Workshop dependency list",
                        "source": "Steam Workshop",
                        "workshop_id": "",
                        "workshop_url": "",
                        "status": "не проверена",
                        "details": f"Steam Workshop не удалось проверить: {exc}",
                    })

            installed_ids = set()
            active_mods = Path(destination).expanduser() if destination.strip() else None
            if active_mods and active_mods.is_dir():
                for mod_root in find_mod_roots(active_mods):
                    mod_id = str(read_mod_info(mod_root).get("id", "")).strip()
                    if mod_id:
                        installed_ids.add(mod_id)
            for dep in collect_internal_dependencies(entries, installed_ids):
                self.emit("dependency_status", dep)
        except Exception as exc:
            LOGGER.exception("Dependency verification failed for %s", collection)
            self.emit("dependency_error", f"Проверка зависимостей: {exc}")
        finally:
            self.emit("dependency_check_finished", collection)

    def _active_mods_directory(self):
        configured = self.destination.get().strip()
        return Path(configured).expanduser() if configured else None

    def apply_collection(self, launch=False):
        destination = self._active_mods_directory()
        selected_collection = self.current_collection
        if launch:
            game_dir = self.game_directory.get().strip()
            if not game_dir:
                messagebox.showerror(
                    "Запуск игры",
                    "Сначала укажи папку Project Zomboid в настройках.",
                )
                self.status.set("Запуск отменён: папка Project Zomboid не настроена.")
                LOGGER.error(
                    "Launch cancelled for collection %r: game directory is not configured",
                    selected_collection,
                )
                return False
            game_path = Path(game_dir).expanduser()
            executable = next(
                (
                    game_path / name for name in
                    ("ProjectZomboid64.exe", "ProjectZomboid.exe", "projectzomboid64")
                    if (game_path / name).is_file()
                ),
                None,
            )
            if executable is None:
                messagebox.showerror(
                    "Запуск игры",
                    f"В указанной папке не найден исполняемый файл Project Zomboid:\n{game_path}",
                )
                self.status.set("Запуск отменён: исполняемый файл игры не найден.")
                LOGGER.error(
                    "Launch cancelled for collection %r: executable not found in %s",
                    selected_collection, game_path,
                )
                return False
        if destination is None:
            messagebox.showerror(
                "Папка игры",
                "Папка активных модов не настроена. Выбери папку Mods пользователя "
                "Project Zomboid в настройках.",
            )
            self.status.set("Не удалось применить коллекцию: папка игры не настроена.")
            LOGGER.error(
                "Collection %r was not applied: active Mods destination is not configured",
                selected_collection,
            )
            return False
        desired_sources = []
        self.status.set(f"Проверяю коллекцию «{selected_collection}» перед применением…")
        for mod in self.state["collections"].get(selected_collection, []):
            workshop_id = str(mod.get("workshop_id", ""))
            try:
                cached = library_item_sources(self.library_dir, workshop_id)
            except Exception as exc:
                LOGGER.exception(
                    "Could not inspect library item %s for collection %r",
                    workshop_id, selected_collection,
                )
                messagebox.showerror(
                    "Применение коллекции",
                    f"Не удалось проверить мод Workshop {workshop_id}.\n"
                    f"Коллекция: {selected_collection}\n"
                    f"Библиотека: {self.library_dir}\nОшибка: {exc}",
                )
                self.status.set(
                    f"Не удалось проверить файлы коллекции «{selected_collection}»."
                )
                return False
            if not cached:
                error = (
                    f"Мод «{mod.get('title') or workshop_id}» "
                    f"(Workshop {workshop_id}) отсутствует или повреждён "
                    "в библиотеке лаунчера."
                )
                LOGGER.error(
                    "Collection %r could not be applied; missing library item %s; destination=%s",
                    selected_collection, workshop_id, destination,
                )
                messagebox.showerror(
                    "Применение коллекции",
                    f"{error}\nВыбранная коллекция: {selected_collection}\n"
                    f"Папка назначения: {destination}\n"
                    "Сначала скачай коллекцию. Файлы активных модов не изменены.",
                )
                self.status.set(f"Не удалось применить коллекцию «{selected_collection}».")
                return False
            for source in cached:
                records = discover_mod_records(workshop_id, source, self.game_version.get())
                record_mod_id = (
                    records[0]["mod_id"] if records else ""
                )
                desired_sources.append((
                    source,
                    record_mod_id or mod.get("mod_id") or source.name,
                ))

        desired_names = [name for _source, name in desired_sources]
        LOGGER.info(
            "Applying collection %r: mods=%s destination=%s",
            selected_collection, desired_names, destination,
        )
        try:
            previously_managed = set(
                self.state.get("managed_mod_folders", [])
            )
            previously_managed.update(discover_legacy_managed_mod_folders(
                destination,
                self.state.get("collections", {}),
                self.library_dir,
            ))
            managed = apply_collection_to_mods_folder(
                destination,
                desired_sources,
                previously_managed,
            )
        except Exception as exc:
            LOGGER.exception("Collection application failed")
            messagebox.showerror(
                "Применение коллекции",
                f"Не удалось применить коллекцию «{selected_collection}».\n"
                f"Найденные моды: {', '.join(desired_names) or 'нет'}\n"
                f"Папка назначения: {destination}\nОшибка: {exc}\n"
                "Коллекция не отмечена активной; запуск игры отменён.",
            )
            self.status.set(
                f"Применение «{selected_collection}» не удалось; коллекция не активирована."
            )
            return False

        previous_applied = self.state.get("applied_collection")
        previous_managed = self.state.get("managed_mod_folders", [])
        self.state["managed_mod_folders"] = managed
        self.state["applied_collection"] = selected_collection
        try:
            self.save_state()
        except Exception as exc:
            LOGGER.exception("Could not save applied collection state")
            if previous_applied is None:
                self.state.pop("applied_collection", None)
            else:
                self.state["applied_collection"] = previous_applied
            self.state["managed_mod_folders"] = previous_managed
            self.status.set(
                f"Моды применены, но состояние коллекции «{selected_collection}» "
                "не сохранено; запуск отменён."
            )
            messagebox.showerror(
                "Сохранение состояния",
                f"Моды применены в {destination}, но не удалось сохранить активную "
                f"коллекцию: {exc}\nИгра не запущена.",
            )
            return False
        LOGGER.info(
            "Applied collection %r successfully: mods=%s destination=%s",
            selected_collection, desired_names, destination,
        )
        self.status.set(
            f"Коллекция «{selected_collection}» применена: "
            f"{', '.join(desired_names) or 'моды удалены'} → {destination}"
        )

        if launch:
            try:
                subprocess.Popen([str(executable)], cwd=str(game_path),
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except Exception as exc:
                LOGGER.exception("Could not launch Project Zomboid after applying collection")
                messagebox.showerror("Запуск игры", f"Не удалось запустить Project Zomboid: {exc}")
                self.status.set(
                    f"Коллекция «{selected_collection}» применена, но игра не запущена: {exc}"
                )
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
        self.mods.append({
            "workshop_id": wid,
            "workshop_url": f"https://steamcommunity.com/sharedfiles/filedetails/?id={wid}",
            "mod_id": "",
            "title": "Workshop item",
            "status": "Ожидает загрузки",
            "compatibility": "",
        })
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
        if self.busy or self.dependency_busy:
            return
        if not self.mods:
            messagebox.showinfo("Загрузка", "Сначала добавь моды в коллекцию.")
            return
        if not self.destination.get().strip():
            messagebox.showerror("Папка", "Выбери папку установки.")
            return
        self.busy = True
        self.set_button_state(self.download_button, "disabled")
        self.set_button_state(self.home_download_button, "disabled")
        self.set_button_state(self.dependency_check_button, "disabled")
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
            self.set_button_state(self.download_button, "normal")
            self.set_button_state(self.home_download_button, "normal")
            self.set_button_state(self.dependency_check_button, "normal")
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
                headers={"User-Agent": "PzDownloads/0.6.0 SteamCMD bootstrap"},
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
            rate_limited_workshop_ids = set()

            # Inspect Required Items, but only explicitly selected items are downloaded.
            index = 0
            while index < len(queue_ids):
                wid = queue_ids[index]
                index += 1
                if wid in scanned:
                    continue
                scanned.add(wid)
                self.emit("status", f"Проверяю зависимости Workshop: {wid}…")
                try:
                    for dep in dedupe_workshop_ids(scrape_required_workshop_ids(wid)):
                        self.emit(
                            "dependency_status",
                            self._workshop_dependency(
                                by_wid[wid], dep, dep in by_wid
                            ),
                        )
                except SteamRateLimitError as exc:
                    rate_limited_workshop_ids.add(wid)
                    LOGGER.warning(
                        "Steam rate-limited Required Items lookup for Workshop %s", wid
                    )
                    self.emit("dependency_status", {
                        "owner_workshop_id": wid,
                        "owner_title": by_wid.get(wid, {}).get("title") or wid,
                        "owner_mod_id": by_wid.get(wid, {}).get("mod_id", ""),
                        "dependency_mod_id": "Required Items",
                        "dependency_title": "Workshop dependency list",
                        "source": "Steam Workshop",
                        "workshop_id": "",
                        "workshop_url": "",
                        "status": "проверка временно недоступна",
                        "details": str(exc),
                    })
                except Exception as exc:
                    self.emit("dependency_status", {
                        "owner_workshop_id": wid,
                        "owner_title": by_wid.get(wid, {}).get("title") or wid,
                        "owner_mod_id": by_wid.get(wid, {}).get("mod_id", ""),
                        "dependency_mod_id": "Required Items",
                        "dependency_title": "Workshop dependency list",
                        "source": "Steam Workshop",
                        "workshop_id": "",
                        "workshop_url": "",
                        "status": "не проверена",
                        "details": f"Не удалось прочитать список Required Items: {exc}",
                    })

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
            dest = Path(destination).expanduser()
            installed_mod_ids = set()
            if dest.is_dir():
                for mod_root in find_mod_roots(dest):
                    mod_id = str(read_mod_info(mod_root).get("id", "")).strip()
                    if mod_id:
                        installed_mod_ids.add(mod_id)
            by_modid = {}
            for entry in entries:
                if entry["mod_id"]:
                    by_modid[entry["mod_id"].casefold()] = entry

            # Build dependency edges: dependency -> dependent mod.
            edges = {id(entry): set() for entry in entries}
            indegree = {id(entry): 0 for entry in entries}
            missing = []
            dependency_records = collect_internal_dependencies(
                entries, installed_mod_ids, rate_limited_workshop_ids
            )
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
            dest.mkdir(parents=True, exist_ok=True)
            installed_by_wid = {}
            for entry in ordered:
                wid = entry["workshop_id"]
                self.emit("status", f"Устанавливаю проверенный мод: {entry['title']}…")
                installed_path = install_mod_safely(
                    entry["library_source"], dest, entry["folder_name"],
                    wid, entry["mod_id"],
                )
                entry["installed"] = True
                self.emit("managed_folder", installed_path.name)
                installed_by_wid[wid] = installed_by_wid.get(wid, 0) + 1

            for dep in collect_internal_dependencies(
                entries, installed_mod_ids, rate_limited_workshop_ids
            ):
                self.emit("dependency_status", dep)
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
                elif kind == "dependency_reset":
                    collection_name = data[0]
                    for mod in self.state["collections"].setdefault(collection_name, []):
                        mod["dependencies"] = []
                    if collection_name == self.current_collection:
                        self.refresh_mods()
                    self.save_state()
                elif kind == "dependency_status":
                    dep = data[0]
                    collection_name = getattr(self, "download_collection", self.current_collection)
                    for mod in self.state["collections"].setdefault(collection_name, []):
                        if mod["workshop_id"] == dep["owner_workshop_id"]:
                            dependencies = mod.setdefault("dependencies", [])
                            existing = next((
                                item for item in dependencies
                                if item.get("dependency_mod_id", "").casefold()
                                == dep["dependency_mod_id"].casefold()
                                and item.get("source") == dep["source"]
                            ), None)
                            if existing is None:
                                dependencies.append(dep)
                            else:
                                existing.update(dep)
                    if collection_name == self.current_collection:
                        self.refresh_mods()
                    self.save_state()
                elif kind == "dependency_check_finished":
                    self.dependency_busy = False
                    self.progress.stop()
                    self.set_button_state(self.dependency_check_button, "normal")
                    self.status.set(f"Проверка зависимостей «{data[0]}» завершена.")
                    self.save_state()
                elif kind == "dependency_error":
                    messagebox.showerror("Dependency Assistant", data[0])
                    self.status.set("Проверка зависимостей завершилась с ошибкой.")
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
                elif kind == "managed_folder":
                    folder_name = data[0]
                    managed = self.state.setdefault("managed_mod_folders", [])
                    if folder_name.casefold() not in {
                        item.casefold() for item in managed
                    }:
                        managed.append(folder_name)
                        self.save_state()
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
                    self.set_button_state(self.download_button, "normal")
                    self.set_button_state(self.home_download_button, "normal")
                    self.set_button_state(self.dependency_check_button, "normal")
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