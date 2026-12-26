"""Reusable fake Tk widgets for headless tests when Python lacks _tkinter."""

import sys
import types
from types import SimpleNamespace


class FakeVar:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeWidget:
    def __init__(self, master=None, **options):
        self.master = master
        self.options = dict(options)
        self.children = []
        self.bindings = {}
        self.global_bindings = {}
        self.rows = {}
        self.selected = ()
        self.after_calls = []
        self.current = ""
        if isinstance(master, FakeWidget):
            master.children.append(self)

    def pack(self, **_kwargs):
        return self

    def grid(self, **_kwargs):
        return self

    def place(self, **_kwargs):
        return self

    def pack_propagate(self, *_args):
        return None

    def configure(self, **options):
        self.options.update(options)

    config = configure

    def cget(self, key):
        return self.options.get(key, "")

    def __setitem__(self, key, value):
        self.options[key] = value

    def __getitem__(self, key):
        return self.options[key]

    def bind(self, event, callback, add=None):
        if add:
            self.bindings.setdefault(event, []).append(callback)
        else:
            self.bindings[event] = [callback]

    def bind_all(self, event, callback, add=None):
        self.global_bindings.setdefault(event, []).append(callback)

    def event_generate(self, event, widget=None):
        for callback in self.bindings.get(event, ()):
            callback(SimpleNamespace(widget=widget or self))
        for callback in self.global_bindings.get(event, ()):
            callback(SimpleNamespace(widget=widget or self))

    def tkraise(self):
        return None

    def title(self, value):
        self.options["title"] = value

    def geometry(self, value):
        self.options["geometry"] = value

    def minsize(self, *value):
        self.options["minsize"] = value

    def after(self, milliseconds, callback):
        self.after_calls.append((milliseconds, callback))

    def get_children(self):
        return tuple(self.rows)

    def delete(self, *items):
        for item in items:
            self.rows.pop(item, None)

    def insert(self, _parent, _index, iid=None, values=()):
        iid = iid or str(len(self.rows) + 1)
        self.rows[iid] = values

    def heading(self, *_args, **_kwargs):
        return None

    def column(self, *_args, **_kwargs):
        return None

    def selection(self):
        return self.selected

    def selection_set(self, *items):
        self.selected = items

    def set(self, value):
        self.current = value

    def get(self):
        return self.current

    def start(self, *_args):
        self.options["started"] = True

    def stop(self):
        self.options["started"] = False

    def invoke(self):
        command = self.options.get("command")
        if command:
            return command()

    def winfo_exists(self):
        return True

    def winfo_children(self):
        return list(self.children)

    def winfo_class(self):
        return self.__class__.__name__

    def iconbitmap(self, **_kwargs):
        return None

    def iconphoto(self, *_args):
        return None

    def destroy(self):
        return None

    def mainloop(self):
        return None

    def update(self):
        return None

    def update_idletasks(self):
        return None


class FakeStyle:
    configured = {}
    mapped = {}

    def theme_use(self, _theme):
        return None

    def configure(self, style, **options):
        self.configured.setdefault(style, {}).update(options)

    def map(self, style, **options):
        self.mapped.setdefault(style, {}).update(options)


def _install_tkinter_stub():
    tk = types.ModuleType("tkinter")
    tk.Frame = FakeWidget
    tk.Button = FakeWidget
    tk.Label = FakeWidget
    tk.Entry = FakeWidget
    tk.Toplevel = FakeWidget
    tk.StringVar = FakeVar
    tk.TclError = RuntimeError

    ttk = types.ModuleType("tkinter.ttk")
    ttk.Style = FakeStyle
    ttk.Combobox = FakeWidget
    ttk.Treeview = FakeWidget
    ttk.Progressbar = FakeWidget
    tk.ttk = ttk

    filedialog = types.ModuleType("tkinter.filedialog")
    filedialog.askdirectory = lambda **_kwargs: ""
    filedialog.asksaveasfilename = lambda **_kwargs: ""
    filedialog.askopenfilename = lambda **_kwargs: ""
    messagebox = types.ModuleType("tkinter.messagebox")
    messagebox.showerror = lambda *_args, **_kwargs: None
    messagebox.showinfo = lambda *_args, **_kwargs: None
    messagebox.showwarning = lambda *_args, **_kwargs: None
    messagebox.askyesno = lambda *_args, **_kwargs: False
    simpledialog = types.ModuleType("tkinter.simpledialog")
    simpledialog.askstring = lambda *_args, **_kwargs: None

    tk.filedialog = filedialog
    tk.messagebox = messagebox
    tk.simpledialog = simpledialog
    sys.modules["tkinter"] = tk
    sys.modules["tkinter.ttk"] = ttk
    sys.modules["tkinter.filedialog"] = filedialog
    sys.modules["tkinter.messagebox"] = messagebox
    sys.modules["tkinter.simpledialog"] = simpledialog


try:
    import tkinter as _native_tkinter  # noqa: F401
except ImportError:
    _install_tkinter_stub()