#!/usr/bin/env python3
"""Thotsauce Downloader - a small Windows desktop app for saving 360p/720p videos."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import queue
import re
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

# A windowed PyInstaller build has no stdout/stderr. Make print() harmless.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import downloader

APP_TITLE = "Thotsauce Downloader"
APP_VERSION = "1.0.1"
AUTHOR = "SMG Imparator33"
DISCLAIMER = "Not affiliated with thotsauce.ai in any way."
BG = "#f4f1f9"
CARD = "#ffffff"
INK = "#251d33"
MUTED = "#6d647d"
ACCENT = "#7c3aed"
ACCENT_DARK = "#6527d4"
GOOD = "#177245"
DANGER = "#b4233d"
BORDER = "#e3dcef"
UNLIMITED = None
CONCURRENCY_CHOICES = (
    "Unlimited", "1", "2", "3", "4", "5", "6", "8", "10", "12", "16", "20", "32"
)
CLIPBOARD_POLL_MS = 500
CLIPBOARD_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?thotsauce\.ai/v/[A-Za-z0-9_-]{6,128}(?:[/?#][^\s]*)?",
    re.IGNORECASE,
)
QUALITY_LABELS = {
    "Best (720p preferred)": "best",
    "Small (360p preferred)": "small",
}
DEFAULT_OUTPUT = Path.home() / "Downloads"


@dataclass
class Job:
    job_id: int
    video_id: str
    quality: str
    output_dir: Path
    cancel_event: threading.Event = field(default_factory=threading.Event)
    state: str = "queued"  # queued, running, cancelling, done, error, cancelled
    result: downloader.DownloadResult | None = None


def _resource_path(name: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / name


def _enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _load_config() -> dict:
    try:
        return json.loads((downloader._config_root() / "config.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def _update_config(**changes) -> None:
    try:
        config = _load_config()
        config.update(changes)
        path = downloader._config_root() / "config.json"
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(config, indent=2), encoding="utf-8")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    except Exception:
        pass


def _concurrency_from_config(config: dict) -> int | None:
    value = config.get("max_concurrent")
    if isinstance(value, bool):
        return UNLIMITED
    try:
        number = int(value)
    except (TypeError, ValueError):
        return UNLIMITED
    return number if number >= 1 else UNLIMITED


def _default_output_dir() -> Path:
    configured = _load_config().get("output_dir")
    if isinstance(configured, str) and configured.strip():
        return Path(configured)
    return DEFAULT_OUTPUT


def _display_title(title: str) -> str:
    return title if len(title) <= 88 else title[:85].rstrip() + "..."


class DesktopNotifier:
    """Small Windows tray-notification helper using only the standard library."""

    NIM_ADD = 0x00000000
    NIM_MODIFY = 0x00000001
    NIM_DELETE = 0x00000002
    NIF_ICON = 0x00000002
    NIF_TIP = 0x00000004
    NIF_INFO = 0x00000010
    NIIF_INFO = 0x00000001

    def __init__(self) -> None:
        self._ready = False
        self._added = False
        self._hwnd = None
        self._shell = None
        self._user32 = None
        self._nid_type = None
        if os.name != "nt":
            return
        try:
            from ctypes import wintypes

            class GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", wintypes.DWORD),
                    ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            class NOTIFYICONDATAW(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.DWORD),
                    ("hWnd", wintypes.HWND),
                    ("uID", wintypes.UINT),
                    ("uFlags", wintypes.UINT),
                    ("uCallbackMessage", wintypes.UINT),
                    ("hIcon", wintypes.HICON),
                    ("szTip", wintypes.WCHAR * 128),
                    ("dwState", wintypes.DWORD),
                    ("dwStateMask", wintypes.DWORD),
                    ("szInfo", wintypes.WCHAR * 256),
                    ("uVersion", wintypes.UINT),
                    ("szInfoTitle", wintypes.WCHAR * 64),
                    ("dwInfoFlags", wintypes.DWORD),
                    ("guidItem", GUID),
                    ("hBalloonIcon", wintypes.HICON),
                ]

            shell = ctypes.windll.shell32.Shell_NotifyIconW
            shell.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
            shell.restype = wintypes.BOOL
            user32 = ctypes.windll.user32
            user32.GetParent.argtypes = [wintypes.HWND]
            user32.GetParent.restype = wintypes.HWND
            user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
            user32.LoadIconW.restype = wintypes.HICON
            self._shell = shell
            self._user32 = user32
            self._nid_type = NOTIFYICONDATAW
            self._ready = True
        except Exception:
            self._ready = False

    def _new_icon_data(self, hwnd: int):
        data = self._nid_type()
        data.cbSize = ctypes.sizeof(self._nid_type)
        data.hWnd = hwnd
        data.uID = 1
        data.uCallbackMessage = 0x8000
        data.uVersion = 0
        data.szTip = APP_TITLE
        return data

    def _ensure_icon(self, parent: tk.Misc) -> int | None:
        if not self._ready:
            return None
        try:
            raw_handle = parent.winfo_id()
            hwnd = self._user32.GetParent(raw_handle) or raw_handle
            if self._added and hwnd == self._hwnd:
                return hwnd
            if self._added and self._hwnd:
                old = self._new_icon_data(self._hwnd)
                self._shell(self.NIM_DELETE, ctypes.byref(old))
                self._added = False
            data = self._new_icon_data(hwnd)
            data.uFlags = self.NIF_ICON | self.NIF_TIP
            data.hIcon = self._user32.LoadIconW(None, ctypes.c_void_p(32512))
            self._added = bool(self._shell(self.NIM_ADD, ctypes.byref(data)))
            self._hwnd = hwnd
            return hwnd
        except Exception:
            self._added = False
            return None

    def notify(self, parent: tk.Misc, title: str, message: str) -> bool:
        hwnd = self._ensure_icon(parent)
        if not hwnd:
            return False
        try:
            data = self._new_icon_data(hwnd)
            data.uFlags = self.NIF_INFO
            data.szInfoTitle = title[:63]
            data.szInfo = message[:255]
            data.dwInfoFlags = self.NIIF_INFO
            return bool(self._shell(self.NIM_MODIFY, ctypes.byref(data)))
        except Exception:
            return False

    def close(self) -> None:
        if self._ready and self._added and self._hwnd:
            try:
                data = self._new_icon_data(self._hwnd)
                self._shell(self.NIM_DELETE, ctypes.byref(data))
            except Exception:
                pass
        self._added = False


class App(tk.Tk):
    def __init__(self, initial_url: str | None = None):
        _enable_dpi_awareness()
        super().__init__()
        self.title(f"{APP_TITLE} v{APP_VERSION}")
        try:
            self.iconbitmap(str(_resource_path("app.ico")))
        except Exception:
            pass
        self.geometry("940x840")
        self.minsize(820, 700)
        self.configure(bg=BG)
        self.events: queue.Queue = queue.Queue()
        self.jobs: dict[int, Job] = {}
        self.job_ui: dict[int, dict] = {}
        self.queue: deque[int] = deque()
        self.active_count = 0
        self._reschedule_pending = False
        self.next_job_id = 1
        self.max_concurrent: int | None = UNLIMITED
        self.clipboard_watch = False
        self.notifications_enabled = True
        self._last_clipboard = ""
        self._last_clipboard_seq: int | None = None
        self.notifier = DesktopNotifier()
        self.quality_map = QUALITY_LABELS
        self._build_style()
        self._build_ui()
        self._load_settings()
        if initial_url:
            self.url_var.set(initial_url)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll_events)
        self.after(CLIPBOARD_POLL_MS, self._poll_clipboard)
        self._append_log(
            "Clipboard auto-download is on. Copy a thotsauce.ai video link to queue it."
            if self.clipboard_watch
            else "Clipboard auto-download is off. Turn it on in Settings."
        )

    # Style
    def _build_style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Root.TFrame", background=BG)
        style.configure("Card.TFrame", background=CARD)
        style.configure("Card.TLabel", background=CARD, foreground=INK, font=("Segoe UI", 10))
        style.configure("Title.TLabel", background=BG, foreground=INK, font=("Segoe UI Semibold", 20))
        style.configure("Subtitle.TLabel", background=BG, foreground=MUTED, font=("Segoe UI", 10))
        style.configure("Section.TLabel", background=CARD, foreground=INK, font=("Segoe UI Semibold", 10))
        style.configure("QueueTitle.TLabel", background=BG, foreground=INK, font=("Segoe UI Semibold", 11))
        style.configure("Summary.TLabel", background=BG, foreground=MUTED, font=("Segoe UI", 9))
        style.configure(
            "Accent.TButton",
            background=ACCENT,
            foreground="#ffffff",
            borderwidth=0,
            focusthickness=0,
            padding=(22, 10),
            font=("Segoe UI Semibold", 10),
        )
        style.map(
            "Accent.TButton",
            background=[("disabled", "#c8b9ea"), ("pressed", ACCENT_DARK), ("active", ACCENT_DARK)],
            foreground=[("disabled", "#ffffff")],
        )
        style.configure(
            "Secondary.TButton",
            background="#ebe5f6",
            foreground="#3e3353",
            borderwidth=0,
            padding=(14, 9),
            font=("Segoe UI", 10),
        )
        style.map(
            "Secondary.TButton",
            background=[("disabled", "#f4f1f9"), ("pressed", "#ded6ee"), ("active", "#ded6ee")],
        )
        style.configure(
            "Browse.TButton",
            background="#f2eef9",
            foreground=ACCENT_DARK,
            borderwidth=0,
            padding=(12, 8),
            font=("Segoe UI", 9),
        )
        style.map("Browse.TButton", background=[("active", "#e6ddf6"), ("disabled", "#f5f3fa")])
        style.configure(
            "Small.TButton",
            background="#f2eef9",
            foreground="#3e3353",
            borderwidth=0,
            padding=(9, 4),
            font=("Segoe UI", 8),
        )
        style.map("Small.TButton", background=[("active", "#e6ddf6"), ("disabled", "#f5f3fa")])
        style.configure(
            "Accent.Horizontal.TProgressbar",
            troughcolor="#e7e1f1",
            background=ACCENT,
            bordercolor=BG,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
            thickness=7,
        )
        style.configure(
            "TCombobox",
            fieldbackground="#ffffff",
            background="#ffffff",
            foreground=INK,
            arrowcolor=ACCENT,
            bordercolor=BORDER,
            lightcolor=BORDER,
            darkcolor=BORDER,
            padding=6,
        )
        self.option_add("*TCombobox*Listbox.font", ("Segoe UI", 10))

    # UI
    def _build_ui(self) -> None:
        outer = ttk.Frame(self, style="Root.TFrame", padding=(26, 20, 26, 18))
        outer.pack(fill="both", expand=True)

        header = ttk.Frame(outer, style="Root.TFrame")
        header.pack(fill="x")
        ttk.Label(header, text=APP_TITLE, style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            header,
            text="Paste a link and add it to the queue. You can enter the next link while "
            "downloads are still running.",
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(2, 14))

        card = ttk.Frame(outer, style="Card.TFrame", padding=(18, 16, 18, 16))
        card.pack(fill="x")
        card.columnconfigure(0, weight=1)

        ttk.Label(card, text="Video URL", style="Section.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, 6)
        )
        self.url_var = tk.StringVar()
        self.url_entry = tk.Entry(
            card,
            textvariable=self.url_var,
            font=("Segoe UI", 10),
            relief="flat",
            bg="#fbfaff",
            fg=INK,
            insertbackground=ACCENT,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
        )
        self.url_entry.grid(row=1, column=0, sticky="ew", ipady=8)
        self.url_entry.bind("<Return>", lambda _e: self._enqueue_from_entry())
        self.url_entry.bind("<Button-3>", self._paste_url_on_right_click)

        options = ttk.Frame(card, style="Card.TFrame")
        options.grid(row=2, column=0, sticky="ew", pady=(12, 0))
        options.columnconfigure(1, weight=1)

        ttk.Label(options, text="Quality", style="Section.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, 10)
        )
        self.quality_var = tk.StringVar(value="Best (720p preferred)")
        self.quality_combo = ttk.Combobox(
            options,
            textvariable=self.quality_var,
            values=list(self.quality_map.keys()),
            state="readonly",
            width=21,
            font=("Segoe UI", 10),
        )
        self.quality_combo.grid(row=0, column=1, sticky="w")
        self.quality_combo.bind("<<ComboboxSelected>>", self._on_preferences_changed)

        ttk.Label(options, text="Save to", style="Section.TLabel").grid(
            row=1, column=0, sticky="w", padx=(0, 10), pady=(10, 0)
        )
        self.output_var = tk.StringVar(value=str(_default_output_dir()))
        self.output_entry = tk.Entry(
            options,
            textvariable=self.output_var,
            font=("Segoe UI", 10),
            relief="flat",
            bg="#fbfaff",
            fg=INK,
            insertbackground=ACCENT,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
        )
        self.output_entry.grid(row=1, column=1, sticky="ew", pady=(10, 0), ipady=7)
        self.output_entry.bind("<FocusOut>", self._on_preferences_changed)
        self.output_entry.bind("<Return>", self._on_preferences_changed)
        self.browse_btn = ttk.Button(
            options, text="Browse", style="Browse.TButton", command=self._browse_folder
        )
        self.browse_btn.grid(row=1, column=2, sticky="e", padx=(8, 0), pady=(10, 0))

        actions = ttk.Frame(card, style="Card.TFrame")
        actions.grid(row=3, column=0, sticky="ew", pady=(14, 0))
        self.download_btn = ttk.Button(
            actions, text="Add to Download Queue", style="Accent.TButton", command=self._enqueue_from_entry
        )
        self.download_btn.pack(side="left")
        self.limit_hint_var = tk.StringVar(value="Unlimited concurrent downloads.")
        ttk.Label(
            actions,
            textvariable=self.limit_hint_var,
            style="Card.TLabel",
            foreground=MUTED,
        ).pack(side="left", padx=(12, 0))
        self.clipboard_hint_var = tk.StringVar()
        ttk.Label(
            actions,
            textvariable=self.clipboard_hint_var,
            style="Card.TLabel",
            foreground=MUTED,
        ).pack(side="left", padx=(12, 0))
        self.settings_btn = ttk.Button(
            actions, text="Settings", style="Secondary.TButton", command=self._open_settings
        )
        self.settings_btn.pack(side="right")

        queue_header = ttk.Frame(outer, style="Root.TFrame")
        queue_header.pack(fill="x", pady=(14, 4))
        ttk.Label(queue_header, text="Downloads", style="QueueTitle.TLabel").pack(side="left")
        self.summary_var = tk.StringVar(value="No downloads yet")
        ttk.Label(queue_header, textvariable=self.summary_var, style="Summary.TLabel").pack(
            side="left", padx=(10, 0)
        )
        self.clear_btn = ttk.Button(
            queue_header, text="Clear finished", style="Small.TButton", command=self._clear_finished, state="disabled"
        )
        self.clear_btn.pack(side="right")

        jobs_wrap = tk.Frame(outer, bg=BG)
        self.jobs_canvas = tk.Canvas(
            jobs_wrap,
            bg=BG,
            highlightthickness=0,
            bd=0,
            height=120,
            yscrollincrement=24,
        )
        jobs_scroll = ttk.Scrollbar(jobs_wrap, orient="vertical", command=self.jobs_canvas.yview)
        self.jobs_canvas.configure(yscrollcommand=jobs_scroll.set)
        jobs_scroll.pack(side="right", fill="y")
        self.jobs_canvas.pack(side="left", fill="both", expand=True)
        self.jobs_inner = tk.Frame(self.jobs_canvas, bg=BG)
        self.jobs_window = self.jobs_canvas.create_window((0, 0), window=self.jobs_inner, anchor="nw")
        self.jobs_inner.bind(
            "<Configure>",
            lambda _e: self.jobs_canvas.configure(scrollregion=self.jobs_canvas.bbox("all")),
        )
        self.jobs_canvas.bind(
            "<Configure>",
            lambda e: self.jobs_canvas.itemconfigure(self.jobs_window, width=e.width),
        )
        self.jobs_canvas.bind("<MouseWheel>", self._on_jobs_wheel)
        self.jobs_inner.bind("<MouseWheel>", self._on_jobs_wheel)
        self.placeholder = ttk.Label(
            self.jobs_inner,
            text="No downloads yet. Paste a link above and press Enter.",
            style="Subtitle.TLabel",
        )
        self.placeholder.pack(pady=26)

        activity_label = ttk.Label(outer, text="Activity", style="Summary.TLabel")
        log_frame = tk.Frame(outer, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        self.log = tk.Text(
            log_frame,
            height=6,
            wrap="word",
            state="disabled",
            bg="#fbfaff",
            fg="#352d46",
            relief="flat",
            font=("Consolas", 9),
            padx=12,
            pady=8,
            insertbackground=ACCENT,
        )
        log_scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=log_scroll.set)
        self.log.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="right", fill="y")

        footer = ttk.Label(
            outer,
            text=f"Created by {AUTHOR} · {DISCLAIMER}\n"
            "Chrome/Edge is required when a security check is needed. "
            "FFmpeg is recommended for reliable MP4 output.",
            style="Subtitle.TLabel",
            wraplength=860,
            justify="left",
        )

        # Reserve the bottom widgets first so the expanding job list can never
        # push the activity log or footer outside the window.
        footer.pack(side="bottom", anchor="w", pady=(8, 0))
        log_frame.pack(side="bottom", fill="x")
        activity_label.pack(side="bottom", anchor="w", pady=(10, 4))
        jobs_wrap.pack(side="top", fill="both", expand=True, pady=(2, 0))

    # Settings
    def _load_settings(self) -> None:
        config = _load_config()
        quality = config.get("quality")
        if isinstance(quality, str):
            display = next((label for label, key in self.quality_map.items() if key == quality), None)
            if display:
                self.quality_var.set(display)
        self.max_concurrent = _concurrency_from_config(config)
        # Clipboard auto-download is part of the normal workflow, so older
        # configs without the key should get it enabled too. Only an explicit
        # False keeps it off.
        self.clipboard_watch = config.get("clipboard_watch") is not False
        self.notifications_enabled = config.get("notifications") is not False
        if self.clipboard_watch:
            self._reset_clipboard_tracking()
        self._update_limit_hint()
        self._update_clipboard_hint()

    def _save_preferences(self) -> None:
        changes = {}
        output_text = self.output_var.get().strip()
        if output_text:
            changes["output_dir"] = str(Path(output_text).expanduser())
        quality = self.quality_map.get(self.quality_var.get())
        if quality:
            changes["quality"] = quality
        if changes:
            _update_config(**changes)

    def _on_preferences_changed(self, _event=None) -> None:
        self._save_preferences()

    def _update_limit_hint(self) -> None:
        if self.max_concurrent is None:
            self.limit_hint_var.set("Unlimited concurrent downloads.")
        elif self.max_concurrent == 1:
            self.limit_hint_var.set("Up to 1 download runs at once.")
        else:
            self.limit_hint_var.set(f"Up to {self.max_concurrent} downloads run at once.")

    def _update_clipboard_hint(self) -> None:
        self.clipboard_hint_var.set(
            "Clipboard auto-download: ON" if self.clipboard_watch else "Clipboard auto-download: OFF"
        )

    def _read_clipboard(self) -> str | None:
        try:
            return self.clipboard_get()
        except tk.TclError:
            return None

    def _clipboard_sequence(self) -> int | None:
        """Return Windows' clipboard change counter when available.

        The counter changes on every copy operation, even when the copied text
        is identical to what was already on the clipboard. Polling only the
        text misses that case, so the UI can appear dead after re-copying the
        same link.
        """
        if os.name != "nt":
            return None
        try:
            return int(ctypes.windll.user32.GetClipboardSequenceNumber())
        except Exception:
            return None

    def _reset_clipboard_tracking(self) -> None:
        # A copy that happened before watching was enabled/started must not be
        # queued. Reading the sequence after the text avoids queuing a copy
        # that raced with this baseline snapshot.
        self._last_clipboard = (self._read_clipboard() or "").strip()
        self._last_clipboard_seq = self._clipboard_sequence()

    def _queue_clipboard_text(self, text: str) -> None:
        match = CLIPBOARD_URL_RE.search(text)
        if not match:
            return
        raw_url = match.group(0)
        self._append_log(f"Clipboard link detected: {raw_url}")
        self._enqueue_url(raw_url, source="clipboard")

    def _browse_folder(self) -> None:
        chosen = filedialog.askdirectory(
            title="Choose where to save videos",
            initialdir=self.output_var.get() or str(Path.home()),
        )
        if chosen:
            self.output_var.set(chosen)
            self._save_preferences()

    def _open_settings(self) -> None:
        dialog = tk.Toplevel(self)
        dialog.title("Settings")
        dialog.transient(self)
        dialog.resizable(False, False)
        dialog.configure(bg=BG)
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)

        panel = ttk.Frame(dialog, style="Root.TFrame", padding=(22, 18))
        panel.pack(fill="both", expand=True)

        ttk.Label(
            panel, text="Download settings", style="QueueTitle.TLabel"
        ).pack(anchor="w")

        cap_row = ttk.Frame(panel, style="Root.TFrame")
        cap_row.pack(fill="x", pady=(14, 0))
        ttk.Label(
            cap_row,
            text="Simultaneous downloads",
            style="Subtitle.TLabel",
        ).pack(side="left")
        choices = list(CONCURRENCY_CHOICES)
        if self.max_concurrent is not None and str(self.max_concurrent) not in choices:
            choices.insert(1, str(self.max_concurrent))
        cap_var = tk.StringVar(
            value="Unlimited" if self.max_concurrent is None else str(self.max_concurrent)
        )
        ttk.Combobox(
            cap_row,
            textvariable=cap_var,
            values=choices,
            state="readonly",
            width=12,
            font=("Segoe UI", 10),
        ).pack(side="right")

        clipboard_var = tk.BooleanVar(value=self.clipboard_watch)
        notify_var = tk.BooleanVar(value=self.notifications_enabled)
        tk.Checkbutton(
            panel,
            text="Automatically download new links copied to the clipboard",
            variable=clipboard_var,
            bg=BG,
            fg=INK,
            activebackground=BG,
            activeforeground=INK,
            selectcolor=CARD,
            font=("Segoe UI", 10),
            anchor="w",
            justify="left",
        ).pack(fill="x", anchor="w", pady=(16, 0))
        tk.Checkbutton(
            panel,
            text="Show desktop notifications",
            variable=notify_var,
            bg=BG,
            fg=INK,
            activebackground=BG,
            activeforeground=INK,
            selectcolor=CARD,
            font=("Segoe UI", 10),
            anchor="w",
        ).pack(fill="x", anchor="w", pady=(8, 0))
        ttk.Label(
            panel,
            text="Clipboard watching uses the quality and save folder shown on the main window. "
            "The link already in the clipboard when you turn this on is ignored until you copy it again.",
            style="Subtitle.TLabel",
            wraplength=430,
            justify="left",
        ).pack(anchor="w", pady=(8, 0))

        buttons = ttk.Frame(panel, style="Root.TFrame")
        buttons.pack(fill="x", pady=(18, 0))

        def save() -> None:
            selected = cap_var.get()
            try:
                new_limit = None if selected == "Unlimited" else int(selected)
            except ValueError:
                new_limit = None
            was_watching = self.clipboard_watch
            self.max_concurrent = new_limit
            self.clipboard_watch = bool(clipboard_var.get())
            self.notifications_enabled = bool(notify_var.get())
            if self.clipboard_watch and not was_watching:
                self._reset_clipboard_tracking()
            _update_config(
                max_concurrent=new_limit,
                clipboard_watch=self.clipboard_watch,
                notifications=self.notifications_enabled,
            )
            self._update_limit_hint()
            self._update_clipboard_hint()
            self._append_log(
                "Settings saved: "
                + ("unlimited downloads" if new_limit is None else f"limit {new_limit}")
                + (", clipboard auto-download on" if self.clipboard_watch else ", clipboard auto-download off")
            )
            dialog.destroy()
            self._schedule()

        ttk.Button(
            buttons, text="Cancel", style="Secondary.TButton", command=dialog.destroy
        ).pack(side="right")
        ttk.Button(
            buttons, text="Save", style="Accent.TButton", command=save
        ).pack(side="right", padx=(0, 8))

        dialog.update_idletasks()
        x = self.winfo_rootx() + max(0, (self.winfo_width() - dialog.winfo_width()) // 2)
        y = self.winfo_rooty() + max(0, (self.winfo_height() - dialog.winfo_height()) // 3)
        dialog.geometry(f"+{x}+{y}")
        dialog.grab_set()
        dialog.focus_set()

    def _notify(self, title: str, message: str) -> None:
        if self.notifications_enabled and not self.notifier.notify(self, title, message):
            self._append_log("Desktop notification could not be shown.")

    # Job handling
    def _paste_url_on_right_click(self, _event=None) -> str:
        clipboard = self._read_clipboard()
        if clipboard is None:
            return "break"
        text = clipboard.strip()
        if text:
            match = CLIPBOARD_URL_RE.search(text)
            self.url_var.set(match.group(0) if match else text)
            self.url_entry.icursor("end")
            self.url_entry.focus_set()
            if self.clipboard_watch:
                self._last_clipboard = text
        return "break"

    def _poll_clipboard(self) -> None:
        try:
            if self.clipboard_watch:
                sequence = self._clipboard_sequence()
                if sequence is not None:
                    # Windows has a real clipboard-change counter. Use it so
                    # copying an identical link again still counts as a copy.
                    if self._last_clipboard_seq is None:
                        self._last_clipboard_seq = sequence
                    elif sequence != self._last_clipboard_seq:
                        self._last_clipboard_seq = sequence
                        clipboard = self._read_clipboard()
                        if clipboard is not None:
                            text = clipboard.strip()
                            self._last_clipboard = text
                            self._queue_clipboard_text(text)
                else:
                    clipboard = self._read_clipboard()
                    if clipboard is not None:
                        text = clipboard.strip()
                        if text != self._last_clipboard:
                            self._last_clipboard = text
                            self._queue_clipboard_text(text)
        finally:
            self.after(CLIPBOARD_POLL_MS, self._poll_clipboard)

    def _enqueue_from_entry(self) -> None:
        if self._enqueue_url(self.url_var.get().strip(), source="manual"):
            self.url_var.set("")
            self.url_entry.focus_set()

    def _enqueue_problem(self, title: str, message: str, source: str) -> None:
        self._append_log(f"{title}: {message}")
        if source == "manual":
            messagebox.showwarning(title, message, parent=self)
        else:
            self._notify("Clipboard download problem", f"{title}: {message}")

    def _enqueue_url(self, raw_url: str, source: str = "manual") -> Job | None:
        try:
            video_id = downloader.parse_video_id(raw_url)
        except downloader.DownloadError as exc:
            self._enqueue_problem("Check the link", str(exc), source)
            return None
        output_text = self.output_var.get().strip()
        if not output_text:
            self._enqueue_problem(
                "Choose a folder", "Select a folder for the saved video.", source
            )
            return None
        output_dir = Path(output_text).expanduser()
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:  # noqa: BLE001
            self._enqueue_problem(
                "Folder problem", f"Could not use that folder:\n{exc}", source
            )
            return None
        quality = self.quality_map.get(self.quality_var.get(), "best")
        _update_config(output_dir=str(output_dir), quality=quality)
        if source == "manual" and self.clipboard_watch:
            clipboard = (self._read_clipboard() or "").strip()
            match = CLIPBOARD_URL_RE.search(clipboard) if clipboard else None
            if match:
                try:
                    if downloader.parse_video_id(match.group(0)) == video_id:
                        self._last_clipboard = clipboard
                except downloader.DownloadError:
                    pass

        job = Job(
            job_id=self.next_job_id,
            video_id=video_id,
            quality=quality,
            output_dir=output_dir,
        )
        self.next_job_id += 1
        self.jobs[job.job_id] = job
        self.queue.append(job.job_id)
        self._create_job_card(job)
        if source == "clipboard":
            self._append_log(f"Queued from clipboard: {downloader.video_url(video_id)}")
            self._notify(
                "Clipboard download",
                f"Queued: {downloader.video_url(video_id)}",
            )
        else:
            self._append_log(f"Queued: {downloader.video_url(video_id)}")
        self._update_summary()
        self._schedule()
        return job

    def _create_job_card(self, job: Job) -> None:
        if self.placeholder.winfo_manager():
            self.placeholder.pack_forget()
        card = tk.Frame(
            self.jobs_inner, bg=CARD, highlightbackground=BORDER, highlightthickness=1
        )
        card.pack(fill="x", pady=(0, 8))
        card.grid_columnconfigure(0, weight=1)

        title_var = tk.StringVar(value=f"Video {job.video_id}")
        title_label = tk.Label(
            card,
            textvariable=title_var,
            bg=CARD,
            fg=INK,
            font=("Segoe UI Semibold", 10),
            anchor="w",
            justify="left",
        )
        title_label.grid(row=0, column=0, sticky="w", padx=(14, 8), pady=(9, 0))

        button = ttk.Button(
            card,
            text="Cancel",
            style="Small.TButton",
            command=lambda job_id=job.job_id: self._job_button(job_id),
        )
        button.grid(row=0, column=1, sticky="e", padx=(0, 10), pady=(8, 0))

        status_var = tk.StringVar(value="Queued")
        status_label = tk.Label(
            card,
            textvariable=status_var,
            bg=CARD,
            fg=MUTED,
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
        )
        status_label.grid(row=1, column=0, columnspan=2, sticky="w", padx=(14, 12), pady=(3, 5))

        progress_var = tk.DoubleVar(value=0)
        bar = ttk.Progressbar(
            card,
            variable=progress_var,
            maximum=100,
            mode="determinate",
            style="Accent.Horizontal.TProgressbar",
        )
        bar.grid(row=2, column=0, sticky="ew", padx=(14, 8), pady=(0, 11))
        percent_var = tk.StringVar(value="0%")
        percent_label = tk.Label(
            card,
            textvariable=percent_var,
            bg=CARD,
            fg=MUTED,
            font=("Segoe UI", 8),
            width=5,
            anchor="e",
        )
        percent_label.grid(row=2, column=1, sticky="e", padx=(0, 10), pady=(0, 11))

        self.job_ui[job.job_id] = {
            "frame": card,
            "title_var": title_var,
            "status_var": status_var,
            "status_label": status_label,
            "progress_var": progress_var,
            "bar": bar,
            "percent_var": percent_var,
            "button": button,
        }
        self._bind_wheel_tree(card)
        job.state = "queued"
        self._set_job_status(job, "Queued", MUTED)
        self.after_idle(self._scroll_jobs_to_bottom)

    def _bind_wheel_tree(self, widget: tk.Misc) -> None:
        widget.bind("<MouseWheel>", self._on_jobs_wheel, add="+")
        for child in widget.winfo_children():
            self._bind_wheel_tree(child)

    def _on_jobs_wheel(self, event: tk.Event) -> str:
        if event.delta:
            self.jobs_canvas.yview_scroll(int(-event.delta / 120), "units")
        return "break"

    def _scroll_jobs_to_bottom(self) -> None:
        self.jobs_canvas.update_idletasks()
        self.jobs_canvas.configure(scrollregion=self.jobs_canvas.bbox("all"))
        self.jobs_canvas.yview_moveto(1.0)

    def _schedule(self) -> None:
        while self.queue and (
            self.max_concurrent is None or self.active_count < self.max_concurrent
        ):
            job_id = self.queue.popleft()
            job = self.jobs.get(job_id)
            if not job or job.state != "queued":
                continue
            job.state = "running"
            job.cancel_event = threading.Event()
            self._set_job_status(job, "Starting...", ACCENT_DARK)
            self.active_count += 1
            try:
                thread = threading.Thread(target=self._job_worker, args=(job,), daemon=True)
                thread.start()
            except Exception as exc:  # noqa: BLE001
                self.active_count = max(0, self.active_count - 1)
                job.state = "queued"
                self.queue.appendleft(job_id)
                self._set_job_status(job, "Queued: waiting for system resources", MUTED)
                self._update_job_button(job)
                if not self._reschedule_pending:
                    self._append_log(
                        f"Could not start a download thread; retrying shortly: {exc}"
                    )
                    self._reschedule_pending = True
                    self.after(1000, self._resume_scheduling)
                break
        self._update_summary()

    def _resume_scheduling(self) -> None:
        self._reschedule_pending = False
        self._schedule()

    def _job_worker(self, job: Job) -> None:
        def status(message: str) -> None:
            self.events.put(("job_status", job.job_id, message))

        def progress(done: int, total: int, bytes_done: int) -> None:
            self.events.put(("job_progress", job.job_id, done, total, bytes_done))

        try:
            result = downloader.download_video(
                job.video_id,
                job.output_dir,
                quality=job.quality,
                status_cb=status,
                progress_cb=progress,
                cancel_event=job.cancel_event,
            )
            self.events.put(("job_done", job.job_id, result))
        except downloader.Cancelled:
            self.events.put(("job_cancelled", job.job_id, None))
        except Exception as exc:  # noqa: BLE001
            self.events.put(("job_error", job.job_id, str(exc)))

    def _job_button(self, job_id: int) -> None:
        job = self.jobs.get(job_id)
        if not job:
            return
        if job.state in {"queued", "running"}:
            job.cancel_event.set()
            if job.state == "queued":
                try:
                    self.queue.remove(job_id)
                except ValueError:
                    pass
                job.state = "cancelled"
                self._set_job_status(job, "Cancelled", MUTED)
                self._update_job_button(job)
                self._append_log(f"Cancelled queued download: {job.video_id}")
                self._update_summary()
            else:
                job.state = "cancelling"
                self._set_job_status(job, "Cancelling...", MUTED)
                self._update_job_button(job)
                self._append_log(f"Cancelling: {job.video_id}")
            return
        if job.state == "done" and job.result:
            self._open_folder(job.result.path.parent)
            return
        if job.state in {"error", "cancelled"}:
            job.state = "queued"
            job.cancel_event = threading.Event()
            job.result = None
            ui = self.job_ui[job.job_id]
            ui["progress_var"].set(0)
            ui["percent_var"].set("0%")
            self._set_job_status(job, "Queued", MUTED)
            self._update_job_button(job)
            self.queue.append(job_id)
            self._append_log(f"Retrying: {job.video_id}")
            self._update_summary()
            self._schedule()

    def _short_status(self, message: str) -> str:
        if message.startswith("Found: "):
            return "Preparing download..."
        if "Opening Chrome" in message or "Complete the security check" in message:
            return "Waiting for the browser security check..."
        if "Access confirmed" in message or "Saved browser session is still valid" in message:
            return "Preparing download..."
        if "Requesting the playback link" in message:
            return "Requesting playback link..."
        if message.startswith("Selected "):
            return "Preparing segments..."
        if message.startswith("Downloading "):
            return "Downloading..."
        if "Merging segments" in message:
            return "Merging segments..."
        if "Finalizing MP4" in message:
            return "Finalizing MP4..."
        if message.startswith("Saved: "):
            return "Finishing up..."
        if message.startswith("FFmpeg was not found"):
            return "FFmpeg missing: saved the concatenated stream instead"
        return message[:110]

    def _set_job_status(self, job: Job, text: str, color: str = MUTED) -> None:
        ui = self.job_ui.get(job.job_id)
        if not ui:
            return
        ui["status_var"].set(text)
        ui["status_label"].configure(fg=color)

    def _update_job_button(self, job: Job) -> None:
        ui = self.job_ui.get(job.job_id)
        if not ui:
            return
        button = ui["button"]
        if job.state in {"queued", "running"}:
            button.configure(text="Cancel", state="normal")
        elif job.state == "cancelling":
            button.configure(text="Cancel", state="disabled")
        elif job.state == "done":
            button.configure(text="Open", state="normal")
        else:
            button.configure(text="Retry", state="normal")

    def _update_summary(self) -> None:
        counts = {"running": 0, "queued": 0, "done": 0, "failed": 0}
        for job in self.jobs.values():
            if job.state in {"running", "cancelling"}:
                counts["running"] += 1
            elif job.state == "queued":
                counts["queued"] += 1
            elif job.state == "done":
                counts["done"] += 1
            elif job.state == "error":
                counts["failed"] += 1
        parts = []
        if counts["running"]:
            parts.append(f"{counts['running']} downloading")
        if counts["queued"]:
            parts.append(f"{counts['queued']} queued")
        if counts["done"]:
            parts.append(f"{counts['done']} completed")
        if counts["failed"]:
            parts.append(f"{counts['failed']} failed")
        self.summary_var.set(" · ".join(parts) if parts else "No downloads yet")
        has_finished = any(job.state in {"done", "error", "cancelled"} for job in self.jobs.values())
        self.clear_btn.configure(state="normal" if has_finished else "disabled")

    def _clear_finished(self) -> None:
        for job_id, job in list(self.jobs.items()):
            if job.state in {"done", "error", "cancelled"}:
                ui = self.job_ui.pop(job_id, None)
                if ui:
                    ui["frame"].destroy()
                del self.jobs[job_id]
        if not self.jobs and not self.placeholder.winfo_manager():
            self.placeholder.pack(pady=26)
        self._update_summary()

    # UI events
    def _append_log(self, message: str) -> None:
        text = f"[{time.strftime('%H:%M:%S')}] {message}\n"
        self.log.configure(state="normal")
        self.log.insert("end", text)
        self.log.see("end")
        self.log.configure(state="disabled")

    def _poll_events(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]
                job_id = event[1] if len(event) > 1 else None
                job = self.jobs.get(job_id) if job_id is not None else None
                if kind == "job_status" and job:
                    message = event[2]
                    if message.startswith("Found: ") and len(message) > 7:
                        title = message[7:]
                        self.job_ui[job.job_id]["title_var"].set(_display_title(title))
                    elif job.state not in {"cancelling", "cancelled"}:
                        self._set_job_status(job, self._short_status(message), ACCENT_DARK)
                elif kind == "job_progress" and job:
                    if job.state == "cancelling":
                        continue
                    done, total, total_bytes = event[2], event[3], event[4]
                    percent = (done / total * 100.0) if total else 0.0
                    ui = self.job_ui[job.job_id]
                    ui["progress_var"].set(percent)
                    ui["percent_var"].set(f"{percent:.0f}%")
                    self._set_job_status(
                        job,
                        f"Downloading... {done}/{total} parts, {total_bytes / 1_000_000:.1f} MB",
                        ACCENT_DARK,
                    )
                elif kind == "job_done" and job:
                    result: downloader.DownloadResult = event[2]
                    job.state = "done"
                    job.result = result
                    ui = self.job_ui[job.job_id]
                    ui["progress_var"].set(100)
                    ui["percent_var"].set("100%")
                    if result.title:
                        ui["title_var"].set(_display_title(result.title))
                    self._set_job_status(job, "Completed · click Open", GOOD)
                    self._update_job_button(job)
                    self._append_log(f"Saved: {result.path}")
                    self._notify(
                        "Download complete",
                        f"{result.title or job.video_id}\nSaved to {result.path.parent}",
                    )
                    self.active_count = max(0, self.active_count - 1)
                    self._update_summary()
                    self._schedule()
                elif kind == "job_error" and job:
                    message = event[2]
                    job.state = "error"
                    self._set_job_status(job, "Failed: " + message[:120], DANGER)
                    self._update_job_button(job)
                    self._append_log(f"Failed [{job.video_id}]: {message}")
                    self.active_count = max(0, self.active_count - 1)
                    self._update_summary()
                    self._schedule()
                elif kind == "job_cancelled" and job:
                    job.state = "cancelled"
                    self._set_job_status(job, "Cancelled", MUTED)
                    self._update_job_button(job)
                    self._append_log(f"Cancelled: {job.video_id}")
                    self.active_count = max(0, self.active_count - 1)
                    self._update_summary()
                    self._schedule()
        except queue.Empty:
            pass
        self.after(100, self._poll_events)

    def _open_folder(self, folder: Path) -> None:
        try:
            if os.name == "nt":
                os.startfile(str(folder))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                os.system(f'open "{folder}"')
            else:
                os.system(f'xdg-open "{folder}"')
        except Exception:
            pass

    def _on_close(self) -> None:
        self._save_preferences()
        active = any(job.state in {"running", "queued", "cancelling"} for job in self.jobs.values())
        if active:
            close = messagebox.askokcancel(
                "Downloads in progress",
                "Downloads are still queued or running. Quit anyway?\n\n"
                "Cached parts are kept and will be reused if you add the same video again.",
                parent=self,
            )
            if not close:
                return
            for job in self.jobs.values():
                job.cancel_event.set()
        self.notifier.close()
        self.destroy()


# Command-line mode (also useful for packaged-build diagnostics)


def _quality_arg(value: str) -> str:
    value = value.strip().lower()
    if value in {"best", "720", "720p", "high"}:
        return "best"
    if value in {"small", "360", "360p", "low"}:
        return "small"
    raise argparse.ArgumentTypeError("quality must be best/720 or small/360")


def run_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="ThotsauceDownloader",
        description="Download thotsauce.ai videos, preferring 720p when available.",
    )
    parser.add_argument("--cli", action="store_true", help="Run without the desktop window.")
    parser.add_argument("url", help="Video URL or video id.")
    parser.add_argument("-o", "--output", default=str(_default_output_dir()), help="Output folder.")
    parser.add_argument("-q", "--quality", type=_quality_arg, default="best", help="best/720 or small/360.")
    parser.add_argument("--force-login", action="store_true", help="Open the browser security check again.")
    parser.add_argument("--log-file", help="Also append progress lines to this file.")
    args = parser.parse_args(argv)
    log_path = Path(args.log_file) if args.log_file else None
    log_lock = threading.Lock()

    def log(message: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {message}"
        print(line, flush=True)
        if log_path:
            try:
                with log_lock:
                    with log_path.open("a", encoding="utf-8") as handle:
                        handle.write(line + "\n")
            except Exception:
                pass

    def progress(done: int, total: int, total_bytes: int) -> None:
        if done == total or done % 50 == 0:
            log(f"{done}/{total} parts, {total_bytes / 1_000_000:.1f} MB")

    try:
        video_id = downloader.parse_video_id(args.url)
        if args.force_login:
            downloader.ensure_session(video_id, force_login=True, status_cb=log)
        result = downloader.download_video(
            video_id,
            args.output,
            quality=args.quality,
            status_cb=log,
            progress_cb=progress,
        )
        log(f"COMPLETE: {result.path}")
        return 0
    except KeyboardInterrupt:
        log("Cancelled.")
        return 130
    except Exception as exc:  # noqa: BLE001
        log(f"FAILED: {exc}")
        return 1


def main() -> int:
    if "--cli" in sys.argv:
        return run_cli(sys.argv[1:])
    initial_url = None
    for arg in sys.argv[1:]:
        if not arg.startswith("-"):
            initial_url = arg
            break
    app = App(initial_url=initial_url)
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
