from __future__ import annotations

import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
import traceback
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, ttk

from .backup import restore_original
from .car_export import (
    CarOptions,
    CarSummary,
    bytes_pending,
    car_destination_problem,
    clear_car_destination,
    export_for_car,
    free_space,
    verify_car_copy,
)
from .duplicates import DuplicateGroup, send_to_trash
from .engine import FileResult, Options, Status, Summary, find_mp3, process_folder
from .id3_io import audio_problem, read_tags

BG = "#F4F6F8"
CARD = "#FFFFFF"
INK = "#1C2430"
BLUE = "#2563EB"
BLUE_DARK = "#1D4ED8"
GRAY_TEXT = "#667085"
LINE = "#E4E7EC"
STATUS_LOOK = {
    Status.FIXED: ("✔  Corregido", "fixed"),
    Status.UPDATED: ("✎  Actualizado", "updated"),
    Status.PENDING: ("⚠  Pendiente", "pending"),
    Status.SKIPPED: ("✓  Ya estaba bien", "skipped"),
    Status.UNCHANGED: ("–  Sin cambios", "unchanged"),
    Status.ERROR: ("✖  Error", "error"),
}
STATUS_TEXT = {
    Status.FIXED: "Corregido",
    Status.UPDATED: "Actualizado",
    Status.PENDING: "Pendiente",
    Status.SKIPPED: "Sin cambios",
    Status.UNCHANGED: "Sin cambios",
    Status.ERROR: "Error",
}
STATUS_COLOR = {
    Status.FIXED: "#137333",
    Status.UPDATED: "#137333",
    Status.PENDING: "#B06000",
    Status.SKIPPED: "#3C4043",
    Status.UNCHANGED: "#3C4043",
    Status.ERROR: "#C5221F",
}
ROW_COLORS = {
    "fixed": "#E6F4EA",
    "updated": "#E8F0FE",
    "pending": "#FEF7E0",
    "error": "#FCE8E6",
    "skipped": "#FFFFFF",
    "unchanged": "#FFFFFF",
}
CHIPS = (
    ("Corregidos", {Status.FIXED, Status.UPDATED}, "#E6F4EA", "#137333"),
    ("Ya estaban bien", {Status.SKIPPED, Status.UNCHANGED}, "#F1F3F4", "#3C4043"),
    ("Pendientes", {Status.PENDING}, "#FEF7E0", "#B06000"),
    ("Errores", {Status.ERROR}, "#FCE8E6", "#C5221F"),
)
FILTERS = {"Todos": None} | {name: statuses for name, statuses, _, _ in CHIPS}
CHART_COLORS = ("#1A73E8", "#D93025", "#188038", "#F9AB00", "#A142F4", "#12B5CB")


def run_gui(folder: Path | None = None) -> int:
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    root = tk.Tk()
    MainWindow(root, folder)
    root.mainloop()
    return 0


class Fonts:
    def __init__(self) -> None:
        for name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont", "TkMenuFont"):
            tkfont.nametofont(name).configure(family="Segoe UI", size=8)
        self.base = tkfont.nametofont("TkDefaultFont")
        self.title = tkfont.Font(family="Segoe UI Semibold", size=15)
        self.bold = tkfont.Font(family="Segoe UI Semibold", size=8)
        self.big = tkfont.Font(family="Segoe UI Semibold", size=10)
        self.small = tkfont.Font(family="Segoe UI", size=8)


def _setup_style(root: tk.Tk, fonts: Fonts) -> None:
    style = ttk.Style(root)
    if "vista" in style.theme_names():
        style.theme_use("vista")
    elif "clam" in style.theme_names():
        style.theme_use("clam")
    root.configure(bg=BG)
    line = fonts.base.metrics("linespace")
    style.configure(".", background=BG, foreground=INK, font=fonts.base)
    style.configure("TFrame", background=BG)
    style.configure("Card.TFrame", background=CARD)
    style.configure("TLabel", background=BG, foreground=INK)
    style.configure("Card.TLabel", background=CARD, foreground=INK)
    style.configure("Muted.TLabel", background=BG, foreground=GRAY_TEXT)
    style.configure("CardMuted.TLabel", background=CARD, foreground=GRAY_TEXT)
    style.configure("TCheckbutton", background=CARD, foreground=INK)
    style.configure("TButton", padding=(10, 4), background="#EEF2F6", foreground=INK)
    style.map("TButton", background=[("active", "#E4E7EC"), ("disabled", "#F2F4F7")])
    style.configure("TEntry", fieldbackground=CARD, padding=4)
    style.configure("TCombobox", fieldbackground=CARD, padding=3)
    style.configure("Treeview", rowheight=int(line * 1.45), background=CARD, fieldbackground=CARD, foreground=INK)
    style.configure("Compact.Treeview", rowheight=int(line * 1.3), background=CARD, fieldbackground=CARD)
    style.map("Compact.Treeview", background=[("selected", "#D2E3FC")], foreground=[("selected", INK)])
    style.configure("Treeview.Heading", font=fonts.bold, background="#F8FAFC", foreground="#344054")
    style.configure("Group.TLabelframe", background=CARD, bordercolor=LINE, relief="solid")
    style.configure("Group.TLabelframe.Label", font=fonts.bold, foreground=INK, background=CARD)
    style.configure("Horizontal.TProgressbar", troughcolor="#E4E7EC", background=BLUE, thickness=8)


class MainWindow:
    def __init__(self, root: tk.Tk, folder: Path | None) -> None:
        self.root = root
        self.events: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.results: list[FileResult] = []
        self.summary: Summary | None = None
        self.total = 0
        self.started_at = 0.0
        self.closing = False
        self.follow_detail = True
        self._selecting = False
        self._copy_text = ""
        self._original_folder: Path | None = None
        self._original_keys: set[str] | None = None
        self._results_content_widths = {"antes": 0, "despues": 0, "estado": 0}
        self._layout_results_busy = False
        self._layout_compare_busy = False
        self._layout_results_pending = False
        self._layout_compare_pending = False
        self._results_tree_width = 0
        self._compare_tree_width = 0

        self.folder_var = tk.StringVar(value=str(folder) if folder else "")
        self.recursive_var = tk.BooleanVar(value=True)
        self.internet_var = tk.BooleanVar(value=True)
        self.rename_var = tk.BooleanVar(value=True)
        self.simulate_var = tk.BooleanVar(value=False)
        self.car_var = tk.BooleanVar(value=False)
        self.car_artist_var = tk.BooleanVar(value=True)
        self.car_album_var = tk.BooleanVar(value=True)
        self.filter_var = tk.StringVar(value="Todos")
        self.car_summary: CarSummary | None = None
        self.car_check: tuple[int, int] | None = None
        self.car_space_error = ""
        self.car_clear_error = ""
        self.want_car_copy = False
        self.car_folder: Path | None = None

        root.title("Organizador de MP3")
        self.px = _scaler(root)
        self.fonts = Fonts()
        _setup_style(root, self.fonts)
        _fit_window(root, self.px(1240), self.px(820), self.px(980), self.px(620))
        self._build()
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.after(100, self._poll)
        root.after(500, self._tick_activity)

    # ---------- construcción de la ventana ----------

    def _build(self) -> None:
        outer = ttk.Frame(self.root, padding=(16, 12, 16, 8))
        outer.pack(fill="both", expand=True)

        self.statusbar = ttk.Label(outer, text="", style="Muted.TLabel", font=self.fonts.small)
        self.statusbar.pack(side="bottom", anchor="w", pady=(6, 0))

        header = ttk.Frame(outer)
        header.pack(fill="x", pady=(0, 10))
        ttk.Label(header, text="Organizador de MP3", font=self.fonts.title).pack(anchor="w")
        ttk.Label(header, text="Corrige los tags y, si lo pides, al final crea la versión para el auto.",
                  style="Muted.TLabel").pack(anchor="w")

        top = ttk.Frame(outer)
        top.pack(fill="x")
        top.columnconfigure(0, weight=1)
        top.columnconfigure(1, weight=2, minsize=self.px(680))
        left = ttk.Frame(top)
        left.grid(row=0, column=0, sticky="nsew")
        left.columnconfigure(0, weight=1)
        left.rowconfigure(1, weight=1)
        self._build_step_options(left)
        self._build_activity(left)
        self._build_detail(top)

        self._build_step_progress(outer)
        self._build_step_results(outer)

    def _build_step_options(self, parent: ttk.Frame) -> None:
        box = ttk.LabelFrame(parent, text=" 1.  Carpeta y opciones ", style="Group.TLabelframe", padding=(10, 4, 10, 8))
        box.grid(row=0, column=0, sticky="ew")
        box.columnconfigure(0, weight=1)

        row = ttk.Frame(box)
        row.grid(row=0, column=0, sticky="ew")
        row.columnconfigure(0, weight=1)
        self.folder_entry = ttk.Entry(row, textvariable=self.folder_var)
        self.folder_entry.grid(row=0, column=0, sticky="ew", ipady=2)
        self.browse_button = ttk.Button(row, text="Examinar…", command=self._browse)
        self.browse_button.grid(row=0, column=1, padx=(8, 0))

        checks = ttk.Frame(box)
        checks.grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.check_widgets = []
        for position, (text, var) in enumerate((
            ("Reconocer la canción por el audio en internet (recomendado)", self.internet_var),
            ("Renombrar Artista - Título", self.rename_var),
            ("Incluir subcarpetas", self.recursive_var),
            ("Modo prueba, sin guardar", self.simulate_var),
        )):
            widget = ttk.Checkbutton(checks, text=text, variable=var)
            widget.grid(row=position // 2, column=position % 2, sticky="w", padx=(0, 22), pady=1)
            self.check_widgets.append(widget)

        buttons = ttk.Frame(box)
        buttons.grid(row=0, column=1, rowspan=2, sticky="ne", padx=(14, 0))
        self.start_button = tk.Button(
            buttons, text="Corregir", command=self._start, bg=BLUE, fg="white",
            activebackground=BLUE_DARK, activeforeground="white", relief="flat",
            font=self.fonts.bold, padx=16, pady=5, cursor="hand2", disabledforeground="#DADCE0",
        )
        self.start_button.pack(fill="x")
        self.stop_button = ttk.Button(buttons, text="Cancelar", command=self._stop, state="disabled")
        self.stop_button.pack(fill="x", pady=(4, 0))

        self.car_check_button = ttk.Checkbutton(
            box, text="Crear versión para el auto al terminar", variable=self.car_var,
        )
        self.car_check_button.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Label(
            box,
            text="La carpeta destino se pedirá cuando terminen la corrección y la limpieza de repetidas.",
            style="CardMuted.TLabel",
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(2, 0))

    def _build_activity(self, parent: ttk.Frame) -> None:
        box = ttk.LabelFrame(parent, text=" Qué está haciendo ", style="Group.TLabelframe", padding=(10, 4, 10, 8))
        box.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        box.columnconfigure(0, weight=1)
        box.rowconfigure(2, weight=1)
        self.activity_now = ttk.Label(
            box,
            text="En espera. Cuando pulses Corregir, aquí se verá cada paso.",
            style="Card.TLabel",
            font=self.fonts.bold,
            justify="left",
        )
        self.activity_now.grid(row=0, column=0, sticky="ew")
        self.activity_clock = ttk.Label(box, text="", style="CardMuted.TLabel")
        self.activity_clock.grid(row=1, column=0, sticky="w", pady=(2, 4))
        self.activity_log = tk.Text(
            box, height=6, wrap="word", relief="solid", borderwidth=1,
            font=self.fonts.small, bg="#F8FAFC", fg=INK, padx=6, pady=4,
            state="disabled", cursor="arrow",
        )
        self.activity_log.grid(row=2, column=0, sticky="nsew")
        box.bind("<Configure>", lambda e: self.activity_now.configure(wraplength=max(e.width - 28, 120)))
        self._activity_lines = 0
        self._last_activity = ""

    def _build_detail(self, parent: ttk.Frame) -> None:
        box = ttk.LabelFrame(parent, text=" Tags: antes y después ", style="Group.TLabelframe",
                             padding=(8, 3, 8, 6), width=self.px(620))
        box.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        self.detail_title = ttk.Label(box, text="Al iniciar se verá aquí cada archivo: antes y después.",
                                      font=self.fonts.bold, justify="left", style="Card.TLabel")
        self.detail_title.pack(anchor="w")
        self.detail_status = tk.Label(box, text="", justify="left", anchor="w", bg=CARD, fg=INK, font=self.fonts.bold)
        self.detail_status.pack(anchor="w", fill="x")
        self.detail_reason = ttk.Label(box, text="", style="CardMuted.TLabel", justify="left")
        self.detail_reason.pack(anchor="w", pady=(0, 2))
        self.detail_warning = tk.Label(box, text="", fg="#B06000", justify="left", anchor="w")
        compare_box = ttk.Frame(box)
        compare_box.pack(fill="both", expand=True)
        compare_box.rowconfigure(0, weight=1)
        compare_box.columnconfigure(0, weight=1)
        self.compare = ttk.Treeview(compare_box, columns=("campo", "antes", "despues", "estado"), show="headings",
                                    height=8, selectmode="browse", style="Compact.Treeview")
        for column, title, width in (
            ("campo", "Campo", 70),
            ("antes", "Antes", 210),
            ("despues", "Después", 210),
            ("estado", "Estado", 110),
        ):
            self.compare.heading(column, text=title, anchor="w")
            self.compare.column(column, width=self.px(width), minwidth=self.px(44), anchor="w", stretch=False)
        self.compare.tag_configure("found", background="#C8E6C9", font=self.fonts.bold)
        self.compare.tag_configure("changed", background="#FFF4CC", font=self.fonts.bold)
        self.compare.tag_configure("missing", foreground="#B06000")
        self.compare_scroll = ttk.Scrollbar(compare_box, orient="vertical", command=self.compare.yview)
        self.compare_hscroll = ttk.Scrollbar(compare_box, orient="horizontal", command=self.compare.xview)
        self.compare.configure(yscrollcommand=self.compare_scroll.set, xscrollcommand=self.compare_hscroll.set)
        self.compare.grid(row=0, column=0, sticky="nsew")
        self.compare_scroll.grid(row=0, column=1, sticky="ns")
        self.compare.bind("<ButtonRelease-1>", self._mark_compare_cell)
        self.compare.bind("<Control-c>", self._copy_marked)
        self.compare.bind("<Control-C>", self._copy_marked)
        self.compare.bind("<Button-3>", self._compare_menu)
        self.compare.bind("<Configure>", self._layout_compare_columns)
        ttk.Label(box, text="Pulsa un dato y Ctrl+C para copiarlo.", style="CardMuted.TLabel").pack(anchor="w", pady=(3, 0))
        wrapped = (self.detail_title, self.detail_status, self.detail_reason, self.detail_warning)
        box.bind("<Configure>", lambda e: [label.configure(wraplength=max(e.width - 24, 100)) for label in wrapped])

    def _build_step_progress(self, parent: ttk.Frame) -> None:
        box = ttk.LabelFrame(parent, text=" 2.  Progreso ", style="Group.TLabelframe", padding=(10, 4, 10, 8))
        box.pack(fill="x", pady=(6, 0))

        head = ttk.Frame(box)
        head.pack(fill="x")
        self.phase_label = ttk.Label(head, text="Listo. Elige una carpeta y pulsa «Corregir».",
                                     font=self.fonts.bold, style="Card.TLabel")
        self.phase_label.pack(side="left")
        self.eta_label = ttk.Label(head, text="", style="CardMuted.TLabel")
        self.eta_label.pack(side="right")
        progress_row = ttk.Frame(box)
        progress_row.pack(fill="x", pady=(3, 2))
        self.progress = ttk.Progressbar(progress_row, mode="determinate")
        self.progress.pack(side="left", fill="x", expand=True)
        self.progress_percent = ttk.Label(progress_row, text="0%", style="Card.TLabel", font=self.fonts.bold, width=5, anchor="e")
        self.progress_percent.pack(side="right", padx=(8, 0))

        chips = ttk.Frame(box)
        chips.pack(fill="x", pady=(4, 0))
        self.chip_numbers: dict[str, tk.Label] = {}
        for name, _, bg, fg in CHIPS:
            chip = tk.Frame(chips, bg=bg, padx=10, pady=1, cursor="hand2")
            chip.pack(side="left", padx=(0, 8))
            number = tk.Label(chip, text="0", bg=bg, fg=fg, font=self.fonts.big, cursor="hand2")
            number.pack(side="left")
            caption = tk.Label(chip, text=name, bg=bg, fg=fg, font=self.fonts.bold, cursor="hand2")
            caption.pack(side="left", padx=(6, 0))
            for widget in (chip, number, caption):
                widget.bind("<Button-1>", lambda _e, n=name: self._set_filter(n))
            self.chip_numbers[name] = number
        self.current_label = ttk.Label(chips, text="", style="CardMuted.TLabel")
        self.current_label.pack(side="left", padx=(8, 0))

        self.dup_banner = tk.Frame(chips, bg="#FEF7E0", padx=10, pady=2)
        self.dup_label = tk.Label(self.dup_banner, text="", bg="#FEF7E0", fg="#7A4A00", font=self.fonts.bold)
        self.dup_label.pack(side="left")
        tk.Button(
            self.dup_banner, text="Ver cuáles", command=self._open_duplicates, bg="#F9AB00",
            fg="#202124", activebackground="#E37400", relief="flat", font=self.fonts.bold, padx=12, pady=1,
            cursor="hand2",
        ).pack(side="right", padx=(10, 0))

    def _build_step_results(self, parent: ttk.Frame) -> None:
        box = ttk.LabelFrame(parent, text=" 3.  Resultados ", style="Group.TLabelframe", padding=(10, 4, 10, 8))
        box.pack(fill="both", expand=True, pady=(6, 0))

        bar = ttk.Frame(box)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Label(bar, text="Mostrar:").pack(side="left")
        combo = ttk.Combobox(bar, textvariable=self.filter_var, values=list(FILTERS), state="readonly", width=16)
        combo.pack(side="left", padx=(6, 10))
        combo.bind("<<ComboboxSelected>>", lambda _e: self._refresh_table())
        self.count_label = ttk.Label(bar, text="", style="Muted.TLabel")
        self.count_label.pack(side="left")
        ttk.Label(bar, text="Pulsa un contador para filtrar · doble clic para escuchar", style="Muted.TLabel",
                  font=self.fonts.small).pack(side="left", padx=(16, 0))
        ttk.Button(bar, text="Abrir carpeta", command=self._open_folder).pack(side="right")
        self.locate_button = ttk.Button(bar, text="Mostrar en la carpeta", command=self._locate_selected,
                                        state="disabled")
        self.locate_button.pack(side="right", padx=(0, 6))
        self.play_button = ttk.Button(bar, text="▶ Escuchar", command=self._play_selected, state="disabled")
        self.play_button.pack(side="right", padx=(0, 6))
        self.restore_button = ttk.Button(bar, text="Recuperar original", command=self._restore_selected, state="disabled")
        self.restore_button.pack(side="right", padx=(0, 6))

        table = ttk.Frame(box)
        table.pack(fill="both", expand=True)
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        columns = ("antes", "despues", "estado")
        self.tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="browse")
        for column, title, width in (
            ("antes", "Antes", 420),
            ("despues", "Después", 420),
            ("estado", "Estado", 280),
        ):
            self.tree.heading(column, text=title, anchor="w")
            self.tree.column(column, width=self.px(width), minwidth=self.px(80), anchor="w", stretch=False)
        for tag, color in ROW_COLORS.items():
            self.tree.tag_configure(tag, background=color)
        self.tree.tag_configure("skipped", foreground=GRAY_TEXT)
        self.tree.tag_configure("unchanged", foreground=GRAY_TEXT)
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree_hscroll = ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=scroll.set, xscrollcommand=self.tree_hscroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<Double-1>", lambda _e: self._play_selected())
        self.tree.bind("<Control-c>", self._copy_marked)
        self.tree.bind("<Control-C>", self._copy_marked)
        self.tree.bind("<Configure>", self._layout_results_columns)

    # ---------- acciones ----------

    def _browse(self) -> None:
        selected = filedialog.askdirectory(title="Elige la carpeta con tus archivos MP3",
                                           initialdir=self.folder_var.get() or None)
        if selected:
            self.folder_var.set(str(Path(selected)))

    def _car_options(self, source: Path, destination_text: str) -> CarOptions | None:
        text = destination_text.strip().strip('"')
        if not text:
            messagebox.showinfo("Falta la carpeta destino", "Escribe o elige la carpeta donde se copiará la versión para el auto.",
                                parent=self.root)
            return None
        destination = Path(text).expanduser().resolve()
        problem = car_destination_problem(source, destination)
        if problem:
            messagebox.showerror("Destino no válido", problem, parent=self.root)
            return None
        try:
            destination.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("No se puede usar el destino", str(exc), parent=self.root)
            return None
        return CarOptions(destination)

    def _current_folder(self, ask: bool = True) -> Path | None:
        text = self.folder_var.get().strip().strip('"')
        if not text:
            if ask:
                messagebox.showinfo("Falta la carpeta", "Primero elige la carpeta donde están tus MP3.",
                                    parent=self.root)
                self._browse()
            return None
        folder = Path(text).expanduser().resolve()
        if not folder.is_dir():
            messagebox.showerror("Carpeta no encontrada", f"No existe la carpeta:\n{folder}", parent=self.root)
            return None
        self.folder_var.set(str(folder))
        return folder

    def _start(self) -> None:
        folder = self._current_folder()
        if not folder:
            return
        options = Options(
            recursive=self.recursive_var.get(),
            use_internet=self.internet_var.get(),
            rename=self.rename_var.get(),
            simulate=self.simulate_var.get(),
        )
        count = len(find_mp3(folder, options.recursive))
        if not count:
            messagebox.showinfo("Sin archivos", "No hay archivos MP3 en esa carpeta.", parent=self.root)
            return
        if self.car_var.get() and options.simulate:
            messagebox.showinfo(
                "Modo prueba",
                "En modo prueba no se guardan los tags. Desmarca «Modo prueba» para corregir y, al final, crear la versión para el auto.",
                parent=self.root,
            )
            return
        start_rows = [("Canciones", str(count))]
        if options.simulate:
            start_rows.append(("Modo", "Prueba"))
        start_rows.append(("Auto", "Sí" if self.car_var.get() else "No"))
        if not SummaryDialog(self.root, "Inicia el proceso", start_rows, confirm=True).show():
            return

        self.results.clear()
        self.follow_detail = True
        self._copy_text = ""
        self.summary = None
        self.tree.delete(*self.tree.get_children())
        self._results_content_widths = {"antes": 0, "despues": 0, "estado": 0}
        self._clear_detail()
        self.dup_banner.pack_forget()
        self._update_chips()
        self.car_summary = None
        self.car_check = None
        self.car_space_error = ""
        self.car_clear_error = ""
        self.want_car_copy = self.car_var.get() and not options.simulate
        self.car_folder = folder
        self._original_keys = None
        self.stop_event.clear()
        self._set_running(True)
        self.phase_label.configure(text="Corrigiendo tags…")
        self._set_progress(0, 1)
        self.started_at = time.time()
        self._reset_activity("Empieza la corrección. El programa está trabajando.")
        self.worker = threading.Thread(target=self._work, args=(folder, options), daemon=True)
        self.worker.start()

    def _work(self, folder: Path, options: Options) -> None:
        try:
            summary = process_folder(
                folder,
                options,
                on_start=lambda total: self.events.put(("start", total)),
                on_file=lambda index, total, path: self.events.put(("file", index, total, path)),
                on_result=lambda result: self.events.put(("result", result)),
                stop=self.stop_event,
                on_quality=lambda index, total, path: self.events.put(("quality", index, total, path)),
                on_stage=lambda *payload: self.events.put(("stage", *payload)),
                on_tags_done=lambda: self.events.put(("tags_done",)),
                on_activity=lambda text: self.events.put(("activity", text)),
            )
            self.events.put(("done", summary))
        except Exception:
            self.events.put(("crash", traceback.format_exc()))

    def _ask_car_destination(self) -> None:
        folder = self.car_folder
        if folder is None:
            self._show_finish()
            return
        dialog = CarDestinationDialog(self.root)
        chosen = dialog.show()
        if not chosen:
            self.phase_label.configure(text=self._finish_text(self.summary) + " No se creó la versión para el auto.")
            self._show_finish()
            return
        car_options = self._car_options(folder, chosen)
        if car_options is None:
            self._ask_car_destination()
            return
        self.stop_event.clear()
        self._set_running(True)
        self.phase_label.configure(text="Vaciando la carpeta destino antes de copiar…")
        self._set_progress(0, 1)
        self._note_activity("Vaciando la carpeta destino antes de copiar.")
        self.worker = threading.Thread(target=self._work_car, args=(folder, car_options), daemon=True)
        self.worker.start()

    def _work_car(self, folder: Path, car_options: CarOptions) -> None:
        try:
            problem = car_destination_problem(folder, car_options.destination)
            if problem:
                self.events.put(("car_clear", problem))
                self.events.put(("car_finished",))
                return
            self.events.put(("car_clear_start",))
            try:
                clear_car_destination(
                    folder,
                    car_options.destination,
                    on_activity=lambda text: self.events.put(("activity", text)),
                )
            except OSError as exc:
                self.events.put(("car_clear", str(exc)))
                self.events.put(("car_finished",))
                return
            self.events.put(("activity", "Revisando qué canciones hay que copiar al auto."))
            needed = bytes_pending(
                folder,
                car_options,
                on_progress=lambda index, total, path: self.events.put(
                    ("activity", f"Preparando la copia al auto: {index} de {total} · {path.name}")
                ),
            )
            available = free_space(car_options.destination)
            if available < needed:
                self.events.put(("car_space", needed, available))
                self.events.put(("car_finished",))
                return
            self.events.put(("car_start",))
            car_summary = export_for_car(
                folder,
                car_options,
                on_progress=lambda index, total, path: self.events.put(("car_progress", index, total, path)),
                stop=self.stop_event,
                on_activity=lambda text: self.events.put(("activity", text)),
                clear_first=False,
            )
            self.events.put(("activity", "Comprobando que la copia al auto quedó completa."))
            checked = verify_car_copy(
                folder,
                car_options,
                on_progress=lambda index, total, path: self.events.put(
                    ("activity", f"Comprobando la copia al auto: {index} de {total} · {path.name}")
                ),
            )
            self.events.put(("car_done", car_summary, checked))
            self.events.put(("car_finished",))
        except Exception:
            self.events.put(("crash", traceback.format_exc()))

    def _stop(self) -> None:
        self.stop_event.set()
        self.stop_button.configure(state="disabled")
        self.phase_label.configure(text="Cancelando… se termina el archivo actual para no dejarlo a medias.")

    def _on_close(self) -> None:
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno("Proceso en curso",
                                       "Todavía se están procesando archivos.\n¿Detener y salir?", parent=self.root):
                return
            self.closing = True
            self._stop()
            return
        self.root.destroy()

    # ---------- eventos del proceso ----------

    def _poll(self) -> None:
        try:
            for _ in range(40):
                event = self.events.get_nowait()
                try:
                    getattr(self, f"_on_{event[0]}")(*event[1:])
                except Exception:
                    self.statusbar.configure(text="Hubo un error al actualizar la ventana. El proceso sigue.")
                    traceback.print_exc()
        except queue.Empty:
            pass
        finally:
            if not self.closing:
                self.root.after(100, self._poll)

    def _reset_activity(self, text: str) -> None:
        self.activity_log.configure(state="normal")
        self.activity_log.delete("1.0", "end")
        self.activity_log.configure(state="disabled")
        self._activity_lines = 0
        self._last_activity = ""
        self._note_activity(text)

    def _note_activity(self, text: str, log: bool = True) -> None:
        text = (text or "").strip()
        if not text:
            return
        self.activity_now.configure(text=text)
        if not log or text == self._last_activity:
            return
        self._last_activity = text
        stamp = time.strftime("%H:%M:%S")
        self.activity_log.configure(state="normal")
        self.activity_log.insert("end", f"{stamp}  {text}\n")
        self._activity_lines += 1
        if self._activity_lines > 80:
            self.activity_log.delete("1.0", "2.0")
            self._activity_lines -= 1
        self.activity_log.see("end")
        self.activity_log.configure(state="disabled")

    def _tick_activity(self) -> None:
        running = bool(self.worker and self.worker.is_alive())
        if running and self.started_at:
            self.activity_clock.configure(
                text=f"Sigue en marcha · {_duration_text(time.time() - self.started_at)}"
            )
        elif self.started_at and self.activity_clock.cget("text").startswith("Sigue en marcha"):
            self.activity_clock.configure(text=f"Terminado · {_duration_text(time.time() - self.started_at)}")
        if not self.closing:
            self.root.after(500, self._tick_activity)

    def _on_activity(self, text: str) -> None:
        self._note_activity(text)

    def _set_progress(self, value: float, maximum: float | None = None) -> None:
        if maximum is not None:
            self.progress.configure(maximum=max(maximum, 1), value=value)
        else:
            self.progress.configure(value=value)
        total = float(self.progress.cget("maximum") or 1)
        current = float(self.progress.cget("value") or 0)
        percent = 0 if total <= 0 else int(round(100 * min(max(current, 0), total) / total))
        self.progress_percent.configure(text=f"{percent}%")

    def _on_start(self, total: int) -> None:
        self.total = total
        self._set_progress(0, max(total, 1))
        self.phase_label.configure(text=f"Procesando {total} archivos…")
        self._note_activity(f"Procesando {total} archivos…")

    def _on_stage(self, stage: str, path: Path, before, during, after, filename: str, note: str) -> None:
        self._note_activity(f"{path.name}: {note}", log=False)
        if not self.follow_detail:
            return
        shown_after = after if stage == "despues" else None
        self._fill_compare(
            path.name,
            before,
            shown_after,
            filename if shown_after is not None else path.name,
            "En proceso",
            found=False,
            pending=stage != "despues",
        )

    def _on_file(self, index: int, total: int, path: Path) -> None:
        self._set_progress(index - 1, total)
        self.current_label.configure(text=f"Archivo {index} de {total}:  {path.name}")
        self._note_activity(f"Revisando {index} de {total}: {path.name}")
        done = len(self.results)
        if done >= 3:
            remaining = (time.time() - self.started_at) / done * (total - done)
            self.eta_label.configure(text=f"Tiempo restante aprox.: {_duration_text(remaining)}")

    def _on_quality(self, index: int, total: int, path: Path) -> None:
        self._set_progress(index - 1, max(total, 1))
        self.phase_label.configure(text=f"Analizando la calidad de sonido de los duplicados ({index} de {total})…")
        self.current_label.configure(text=path.name)
        self.eta_label.configure(text="")
        self._note_activity(f"Analizando sonido {index} de {total}: {path.name}")

    def _on_result(self, result: FileResult) -> None:
        self.results.append(result)
        self._set_progress(result.index, result.total)
        self._update_chips()
        if self._matches_filter(result):
            self._insert_row(len(self.results) - 1, result)
            if self.follow_detail:
                self._selecting = True
                try:
                    self.tree.see(str(len(self.results) - 1))
                    self.tree.selection_set(str(len(self.results) - 1))
                    self._show_detail()
                finally:
                    self._selecting = False
        self._update_count()
        status = STATUS_TEXT[result.status]
        if result.status == Status.ERROR and result.message:
            status = f"Error: {result.message}"
        self._note_activity(f"{result.index} de {result.total}: {status} · {result.path.name}")

    def _on_tags_done(self) -> None:
        self.phase_label.configure(text="Corrección de tags terminada. Comparando la calidad de las canciones repetidas…")
        self.current_label.configure(text="")
        self._set_progress(0, 1)
        self._note_activity("Corrección de tags terminada. Ahora se comparan las canciones repetidas.")

    def _on_car_clear_start(self) -> None:
        self.phase_label.configure(text="Vaciando la carpeta destino antes de copiar…")
        self._note_activity("Vaciando la carpeta destino antes de copiar.")

    def _on_car_clear(self, message: str) -> None:
        self.car_clear_error = f"La copia para auto no se hizo: {message}"
        self._note_activity(self.car_clear_error)

    def _on_car_space(self, needed: int, available: int) -> None:
        self.car_space_error = (
            f"La copia para auto no se hizo: faltan unos {needed / (1024 ** 3):.2f} GB "
            f"y en el destino quedan {available / (1024 ** 2):.0f} MB."
        )
        self._note_activity(self.car_space_error)

    def _on_car_start(self) -> None:
        self.phase_label.configure(text="Tags corregidos. Copiando para el auto…")
        self._set_progress(0, 1)
        self.eta_label.configure(text="")
        self._note_activity("Tags corregidos. Copiando para el auto…")

    def _on_car_progress(self, index: int, total: int, path: Path) -> None:
        self._set_progress(index, max(total, 1))
        self.phase_label.configure(text=f"Copiando para el auto: {index} de {total}")
        self.current_label.configure(text=path.name)
        self._note_activity(f"Copiando para el auto: {index} de {total} · {path.name}")

    def _on_car_done(self, summary: CarSummary, checked: tuple[int, int]) -> None:
        self.car_summary = summary
        self.car_check = checked

    def _on_done(self, summary: Summary | None) -> None:
        if summary is not None:
            self.summary = summary
        self._set_running(False)
        self._set_progress(1, 1)
        self.current_label.configure(text="")
        self.eta_label.configure(text=f"Duración: {_duration_text(time.time() - self.started_at)}")
        if (
            self.want_car_copy
            and summary is not None
            and not summary.stopped
            and not summary.simulate
            and not self.closing
        ):
            if summary.verification:
                self.want_car_copy = False
                self._show_finish()
                return
            self.want_car_copy = False
            self.phase_label.configure(text=self._finish_text(summary) + " Indica la carpeta destino del auto.")
            self._note_activity("Corrección terminada. Indica la carpeta destino del auto.")
            self.root.after(50, self._ask_car_destination)
            self._update_done_status(summary)
            return
        self._show_finish()

    def _on_car_finished(self) -> None:
        self._set_running(False)
        self._set_progress(1, 1)
        self.current_label.configure(text="")
        self._show_finish()

    def _process_failed(self) -> bool:
        summary = self.summary
        if summary is not None and not summary.simulate and not summary.stopped and summary.verification:
            return True
        if self.car_summary is not None and self.car_check is not None:
            complete, total = self.car_check
            if _car_copy_failed(self.car_summary, complete, total):
                return True
        if getattr(self, "car_space_error", ""):
            return True
        if getattr(self, "car_clear_error", ""):
            return True
        return False

    def _show_finish(self) -> None:
        failed = self._process_failed()
        rows = self._finish_rows()
        phase = self._finish_text(self.summary)
        self.phase_label.configure(text=phase)
        self._note_activity(phase)
        heading = "Proceso no completado" if failed else "Proceso terminado"
        SummaryDialog(self.root, heading, rows).show()
        self._ask_bad_songs()
        self._update_done_status(self.summary)
        self.root.bell()
        if self.closing:
            self.root.destroy()

    def _ask_bad_songs(self) -> None:
        folder = self.car_folder
        if folder is None or not folder.is_dir():
            text = self.folder_var.get().strip().strip('"')
            folder = Path(text) if text else None
        if folder is None or not folder.is_dir():
            return
        songs = collect_bad_songs(folder, self.results)
        if not songs:
            return
        simulate = bool(self.summary and self.summary.simulate)
        delete = BadSongsDialog(self.root, songs, folder, simulate).show()
        if not delete:
            self._note_activity("Las canciones con error se conservaron.")
            return
        if simulate:
            self._note_activity(f"Prueba: se eliminarían {len(songs)} canciones con error. Nada se ha borrado.")
            messagebox.showinfo(
                "Modo prueba",
                f"Se eliminarían {len(songs)} canciones con error. En modo prueba no se borra nada.",
                parent=self.root,
            )
            return
        removed = 0
        failed: list[str] = []
        for path, _reason in songs:
            if not path.exists():
                continue
            error = send_to_trash(path)
            if error:
                failed.append(f"{path.name}: {error}")
            else:
                removed += 1
        if failed:
            messagebox.showerror(
                "No se pudieron eliminar todas",
                "Algunas canciones siguen en la carpeta:\n" + "\n".join(failed[:8]),
                parent=self.root,
            )
        self._note_activity(f"Se enviaron {removed} canciones con error a la Papelera.")
        self.statusbar.configure(text=f"Se enviaron {removed} canciones con error a la Papelera de reciclaje.")

    def _update_done_status(self, summary: Summary | None) -> None:
        if summary is not None and summary.network_errors:
            self.statusbar.configure(
                text=f"Aviso: {summary.network_errors} consultas a internet fallaron (sin conexión o servicio ocupado). "
                     "Esos archivos quedan pendientes para la próxima vez.")
        elif summary is not None:
            self.statusbar.configure(text="Los ya revisados se omiten durante 1 hora. "
                                          "Los pendientes se reintentan después de 6 horas.")
        if summary is not None and summary.cleanup:
            cleanup = summary.cleanup
            action = "se eliminarían" if cleanup.simulated else "enviadas a la Papelera"
            self.dup_label.configure(
                text=f"Repetidas: se conservaron {cleanup.kept} y {action} {cleanup.removed}")
            self.dup_banner.pack(side="right")
        elif summary is not None and summary.duplicates:
            total_files = sum(len(group.files) for group in summary.duplicates)
            self.dup_label.configure(
                text=f"⚠ {len(summary.duplicates)} canción(es) repetida(s) en {total_files} archivos")
            self.dup_banner.pack(side="right")

    def _finish_text(self, summary: Summary | None) -> str:
        parts: list[str] = []
        if summary is None:
            parts.append("No se corrigieron tags en este paso.")
        elif summary.stopped:
            parts.append(f"Cancelado. Se corrigieron {len(self.results)} de {self.total} archivos.")
        elif summary.simulate:
            counts = {name: sum(summary.counts[s] for s in statuses) for name, statuses, _, _ in CHIPS}
            parts.append(f"Prueba terminada: se corregirían {counts['Corregidos']} archivos. Nada se ha guardado.")
        else:
            counts = {name: sum(summary.counts[s] for s in statuses) for name, statuses, _, _ in CHIPS}
            if summary.verification:
                parts.append(
                    f"La corrección no se dio por terminada: {len(self.results)} archivos revisados, "
                    f"{counts['Corregidos']} corregidos, {counts['Pendientes']} pendientes."
                )
            else:
                parts.append(
                    f"Corrección de tags terminada: {len(self.results)} archivos revisados, "
                    f"{counts['Corregidos']} corregidos, {counts['Pendientes']} pendientes."
                )
        if summary is not None and summary.cleanup:
            cleanup = summary.cleanup
            if cleanup.simulated:
                parts.append(
                    f"Prueba de repetidas: se conservaría la mejor copia de {cleanup.kept} canciones "
                    f"y se eliminarían {cleanup.removed} archivos."
                )
            else:
                parts.append(
                    f"Repetidas: se conservó la copia completa de mejor calidad de {cleanup.kept} canciones "
                    f"y se enviaron {cleanup.removed} archivos a la Papelera."
                )
            if cleanup.failed:
                parts.append(f"No se pudieron eliminar {len(cleanup.failed)} archivos.")
        if summary is not None and not summary.simulate and not summary.stopped:
            if summary.verification:
                parts.append(
                    f"Comprobación: {len(summary.verification)} archivo(s) no quedaron como se esperaba."
                )
            else:
                parts.append("Comprobación: los cambios quedaron aplicados y no hay canciones repetidas.")
        if self.car_summary is not None and self.car_check is not None:
            complete, total = self.car_check
            car = self.car_summary
            if car.stopped:
                parts.append(f"Copia para auto cancelada: {complete} de {total} canciones quedaron en el destino.")
            elif car.disk_full:
                parts.append(
                    f"Copia para auto incompleta: el destino se llenó. "
                    f"Quedaron {complete} de {total} canciones."
                )
            elif _car_copy_failed(car, complete, total):
                real_errors = _car_real_errors(car)
                detail = "; ".join(f"{name}: {reason}" for name, reason in real_errors[:3])
                extra = f" {detail}" if detail else ""
                parts.append(
                    f"Copia para auto incompleta: {complete} de {total} canciones. "
                    f"Errores: {len(real_errors)}.{extra}"
                )
            else:
                parts.append(f"Copia para auto terminada: {complete} de {total} canciones están en el destino.")
        elif self.car_var.get() and summary is not None and summary.stopped:
            parts.append("La copia para auto no se hizo porque la corrección se canceló.")
        elif getattr(self, "car_space_error", ""):
            parts.append(self.car_space_error)
            self.car_space_error = ""
        elif getattr(self, "car_clear_error", ""):
            parts.append(self.car_clear_error)
            self.car_clear_error = ""
        return " ".join(parts)

    def _finish_rows(self) -> list[tuple[str, str]]:
        summary = self.summary
        rows: list[tuple[str, str]] = []
        if summary is None:
            rows.append(("Estado", "Sin corrección"))
        elif summary.stopped:
            rows.append(("Estado", "Cancelado"))
            rows.append(("Revisadas", f"{len(self.results)} de {self.total}"))
        elif summary.simulate:
            counts = {name: sum(summary.counts[s] for s in statuses) for name, statuses, _, _ in CHIPS}
            rows.append(("Modo", "Prueba"))
            rows.append(("Revisadas", str(len(self.results))))
            rows.append(("Corregidas", str(counts["Corregidos"])))
        else:
            counts = {name: sum(summary.counts[s] for s in statuses) for name, statuses, _, _ in CHIPS}
            rows.append(("Revisadas", str(len(self.results))))
            rows.append(("Corregidas", str(counts["Corregidos"])))
            rows.append(("Pendientes", str(counts["Pendientes"])))
            rows.append(("Errores", str(counts["Errores"])))
            if summary.verification:
                rows.append(("Sin aplicar", str(len(summary.verification))))
        if summary is not None and summary.cleanup:
            rows.append(("Eliminadas", str(summary.cleanup.removed)))
        if self.car_summary is not None and self.car_check is not None:
            complete, total = self.car_check
            rows.append(("Auto", f"{complete} de {total}"))
        elif getattr(self, "car_space_error", ""):
            rows.append(("Auto", "Sin espacio"))
        elif getattr(self, "car_clear_error", ""):
            rows.append(("Auto", "No se vació"))
        elif self.car_var.get() and summary is not None and summary.stopped:
            rows.append(("Auto", "No se copió"))
        return rows

    def _on_crash(self, details: str) -> None:
        self._set_running(False)
        self.phase_label.configure(text="Se produjo un error inesperado. El proceso se detuvo.")
        self._note_activity("Se produjo un error inesperado. El proceso se detuvo.")
        messagebox.showerror("Error inesperado", details[-1500:], parent=self.root)
        if self.closing:
            self.root.destroy()

    # ---------- tabla y detalle ----------

    def _set_filter(self, name: str) -> None:
        self.filter_var.set(name)
        self._refresh_table()

    def _matches_filter(self, result: FileResult) -> bool:
        statuses = FILTERS.get(self.filter_var.get())
        return statuses is None or result.status in statuses

    def _refresh_table(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self._results_content_widths = {"antes": 0, "despues": 0, "estado": 0}
        for index, result in enumerate(self.results):
            if self._matches_filter(result):
                self._insert_row(index, result)
        self._clear_detail()
        self._update_count()
        self._layout_results_columns()

    def _insert_row(self, index: int, result: FileResult) -> None:
        _label, tag = STATUS_LOOK[result.status]
        final = result.final_path.name if result.final_path else result.path.name
        status = STATUS_TEXT[result.status]
        if result.status == Status.ERROR and result.message:
            status = f"Error: {result.message}"
        values = (result.path.name, final, status)
        self.tree.insert(
            "", "end", iid=str(index),
            values=values,
            tags=(tag,),
        )
        self._note_results_widths(values)
        self._layout_results_columns()

    def _note_results_widths(self, values: tuple[str, str, str]) -> None:
        for name, text in zip(("antes", "despues", "estado"), values):
            self._results_content_widths[name] = max(
                self._results_content_widths.get(name, 0),
                self.fonts.base.measure(str(text)),
            )

    def _column_needed_width(self, heading: str, content_width: int, minimum: int) -> int:
        pad = self.px(22)
        heading_width = self.fonts.bold.measure(heading)
        return max(heading_width, content_width, minimum) + pad

    def _apply_flex_columns(
        self,
        tree: ttk.Treeview,
        hscroll: ttk.Scrollbar,
        fixed: list[tuple[str, int]],
        flex: str,
        flex_needed: int,
        flex_min: int,
    ) -> None:
        available = tree.winfo_width()
        if available < 40:
            return
        used = sum(width for _name, width in fixed)
        leftover = available - used
        if leftover >= flex_needed:
            flex_width = leftover
            need_scroll = False
        else:
            flex_width = max(flex_needed, flex_min)
            need_scroll = used + flex_width > available
        for name, width in fixed:
            tree.column(name, width=width, minwidth=width, stretch=False)
        tree.column(flex, width=flex_width, minwidth=flex_min, stretch=False)
        if need_scroll:
            if not hscroll.winfo_ismapped():
                hscroll.grid(row=1, column=0, sticky="ew")
        else:
            hscroll.grid_remove()
            tree.xview_moveto(0)

    def _layout_results_columns(self, event=None) -> None:
        if event is not None and getattr(event, "widget", None) is self.tree:
            if event.width == self._results_tree_width:
                return
            self._results_tree_width = event.width
        if self._layout_results_busy:
            self._layout_results_pending = True
            return
        self._layout_results_busy = True
        try:
            antes = self._column_needed_width("Antes", self._results_content_widths["antes"], self.px(80))
            despues = self._column_needed_width("Después", self._results_content_widths["despues"], self.px(80))
            estado = self._column_needed_width("Estado", self._results_content_widths["estado"], self.px(80))
            self._apply_flex_columns(
                self.tree,
                self.tree_hscroll,
                [("antes", antes), ("despues", despues)],
                "estado",
                estado,
                self.px(80),
            )
        finally:
            self.root.after_idle(self._release_results_layout)

    def _release_results_layout(self) -> None:
        self._layout_results_busy = False
        if self._layout_results_pending:
            self._layout_results_pending = False
            self._layout_results_columns()

    def _layout_compare_columns(self, event=None) -> None:
        if event is not None and getattr(event, "widget", None) is self.compare:
            if event.width == self._compare_tree_width:
                return
            self._compare_tree_width = event.width
        if self._layout_compare_busy:
            self._layout_compare_pending = True
            return
        self._layout_compare_busy = True
        try:
            widths = {"campo": 0, "antes": 0, "despues": 0, "estado": 0}
            for iid in self.compare.get_children():
                values = self.compare.item(iid, "values")
                for name, text in zip(("campo", "antes", "despues", "estado"), values):
                    widths[name] = max(widths[name], self.fonts.base.measure(str(text)))
            campo = self._column_needed_width("Campo", widths["campo"], self.px(44))
            antes = self._column_needed_width("Antes", widths["antes"], self.px(44))
            despues = self._column_needed_width("Después", widths["despues"], self.px(44))
            estado = self._column_needed_width("Estado", widths["estado"], self.px(44))
            self._apply_flex_columns(
                self.compare,
                self.compare_hscroll,
                [("campo", campo), ("antes", antes), ("despues", despues)],
                "estado",
                estado,
                self.px(44),
            )
        finally:
            self.root.after_idle(self._release_compare_layout)

    def _release_compare_layout(self) -> None:
        self._layout_compare_busy = False
        if self._layout_compare_pending:
            self._layout_compare_pending = False
            self._layout_compare_columns()

    def _update_chips(self) -> None:
        for name, statuses, _, _ in CHIPS:
            self.chip_numbers[name].configure(text=str(sum(1 for r in self.results if r.status in statuses)))

    def _update_count(self) -> None:
        self.count_label.configure(text=f"{len(self.tree.get_children())} de {len(self.results)} archivos")

    def _on_tree_select(self, _event=None) -> None:
        if self._selecting:
            return
        if self.worker and self.worker.is_alive():
            self.follow_detail = False
        self._show_detail()

    def _selected(self) -> FileResult | None:
        selection = self.tree.selection()
        return self.results[int(selection[0])] if selection else None

    def _mark_compare_cell(self, event) -> None:
        row = self.compare.identify_row(event.y)
        column = self.compare.identify_column(event.x)
        if not row or not column or column == "#0":
            return
        values = self.compare.item(row, "values")
        index = int(column.replace("#", "")) - 1
        if 0 <= index < len(values):
            self._copy_text = str(values[index])
            self.compare.selection_set(row)
            self.compare.focus(row)
            self.statusbar.configure(text=f"Dato marcado. Ctrl+C para copiar: {self._copy_text}")

    def _copy_marked(self, _event=None):
        text = self._copy_text
        if not text:
            selection = self.compare.selection() or self.tree.selection()
            widget = self.compare if self.compare.selection() else self.tree
            if selection:
                text = "\t".join(str(value) for value in widget.item(selection[0], "values"))
        if not text:
            return "break"
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update_idletasks()
        self.statusbar.configure(text=f"Copiado: {text}")
        return "break"

    def _compare_menu(self, event) -> None:
        self._mark_compare_cell(event)
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="Copiar", command=self._copy_marked)
        menu.tk_popup(event.x_root, event.y_root)

    def _clear_detail(self) -> None:
        self.detail_title.configure(text="Al iniciar se verá aquí cada archivo: antes y después.")
        self.detail_status.configure(text="", fg=INK)
        self.detail_reason.configure(text="")
        self.detail_warning.pack_forget()
        self.compare.delete(*self.compare.get_children())
        self._layout_compare_columns()
        self.play_button.configure(state="disabled")
        self.locate_button.configure(state="disabled")
        self.restore_button.configure(state="disabled")

    def _fill_compare(self, title: str, before, after, filename: str, status: str, found: bool, pending: bool = False) -> None:
        self.detail_title.configure(text=title)
        self.detail_status.configure(text=f"Estado: {status}")
        self.detail_reason.configure(text="")
        self.detail_warning.pack_forget()
        self.compare.delete(*self.compare.get_children())
        rows = (
            ("Título", getattr(before, "title", ""), getattr(after, "title", "")),
            ("Artista", getattr(before, "artist", ""), getattr(after, "artist", "")),
            ("Álbum", getattr(before, "album", ""), getattr(after, "album", "")),
            ("Género", getattr(before, "genre", ""), getattr(after, "genre", "")),
            ("Año", getattr(before, "year", ""), getattr(after, "year", "")),
            ("Pista", getattr(before, "track_number", ""), getattr(after, "track_number", "")),
            ("Archivo", title, filename),
        )
        for name, old, new in rows:
            new_text = "…" if pending else (new or "—")
            changed = (not pending) and (old or "") != (new or "")
            if pending:
                field_status = "En proceso"
            elif changed:
                field_status = status
            else:
                field_status = "Sin cambios"
            if changed and found:
                tag = "found"
            elif changed:
                tag = "changed"
            else:
                tag = ""
            self.compare.insert("", "end", values=(name, old or "—", new_text, field_status), tags=(tag,))
        self._layout_compare_columns()

    def _show_detail(self) -> None:
        result = self._selected()
        if not result:
            self._clear_detail()
            return
        before = result.original or (result.change.current if result.change else result.saved)
        after = result.saved
        if after is None and result.change and self.summary and self.summary.simulate:
            after = result.change.proposed
        filename = (result.final_path or result.path).name
        self._fill_compare(
            result.path.name,
            before,
            after,
            filename,
            STATUS_TEXT[result.status],
            found=bool(result.match),
        )
        self.detail_status.configure(fg=STATUS_COLOR[result.status])
        if result.status == Status.ERROR:
            self.detail_status.configure(text="Estado: Error")
            self.detail_reason.configure(text=_error_description(result.message))
        elif result.match:
            self.detail_reason.configure(text=f"Seguridad {result.match.confidence:.0%} · {result.match.reason}")
        elif result.status == Status.PENDING:
            self.detail_reason.configure(text="Sin coincidencia segura en internet. "
                                              "Se normalizaron los datos locales para evitar repetidas.")
        else:
            self.detail_reason.configure(text="")
        if result.warning:
            self.detail_warning.configure(text=f"⚠ {result.warning}")
            self.detail_warning.pack(anchor="w", fill="x", pady=(0, 4), before=self.compare)
        else:
            self.detail_warning.pack_forget()
        exists = (result.final_path or result.path).exists()
        self.play_button.configure(state="normal" if exists else "disabled")
        self.locate_button.configure(state="normal" if exists else "disabled")
        folder = Path(self.folder_var.get().strip().strip('"'))
        can_restore = folder.is_dir() and self._has_original(folder, result.path)
        self.restore_button.configure(state="normal" if can_restore else "disabled")

    def _has_original(self, folder: Path, original: Path) -> bool:
        if self._original_folder != folder or self._original_keys is None:
            self._original_folder = folder
            self._original_keys = set()
            index = folder / "_cambios_originales" / "indice.json"
            if index.is_file():
                try:
                    songs = json.loads(index.read_text(encoding="utf-8")).get("canciones") or {}
                    self._original_keys = {str(key) for key, item in songs.items() if item}
                except (OSError, ValueError, TypeError):
                    self._original_keys = set()
        try:
            key = original.resolve().relative_to(folder.resolve()).as_posix()
        except ValueError:
            return False
        if key not in self._original_keys:
            return False
        return (folder / "_cambios_originales" / f"{key.replace('/', '__')}.tags").is_file()

    def _existing_path(self) -> Path | None:
        result = self._selected()
        if not result:
            return None
        for candidate in (result.final_path, result.path):
            if candidate and candidate.exists():
                return candidate
        return None

    def _play_selected(self) -> None:
        path = self._existing_path()
        if path:
            _open_file(path)

    def _locate_selected(self) -> None:
        path = self._existing_path()
        if path:
            _reveal(path)

    def _restore_selected(self) -> None:
        result = self._selected()
        folder = Path(self.folder_var.get().strip().strip('"'))
        if not result or not folder.is_dir():
            return
        if not messagebox.askyesno(
            "Recuperar original",
            f"Se restaurarán los tags y el nombre originales de:\n{result.path.name}\n\n"
            "La canción no se vuelve a copiar: solo se revierten los tags y el nombre.\n\n¿Continuar?",
            parent=self.root,
        ):
            return
        error = restore_original(folder, result.path, result.final_path)
        if error:
            messagebox.showerror("No se pudo recuperar", error, parent=self.root)
            return
        result.final_path = result.path
        result.saved = read_tags(result.path, normalize=False)
        result.message = "Se recuperó la copia original"
        result.status = Status.UNCHANGED
        self._original_keys = None
        self._refresh_table()
        children = self.tree.get_children()
        index = str(self.results.index(result))
        if index in children:
            self.tree.selection_set(index)
            self.tree.see(index)
        self._show_detail()
        self.statusbar.configure(text=f"Se recuperó el original de {result.path.name}.")

    def _open_folder(self) -> None:
        folder = Path(self.folder_var.get().strip().strip('"'))
        if folder.is_dir():
            _open_file(folder)

    def _open_duplicates(self) -> None:
        if not self.summary or not self.summary.duplicates:
            return
        base = Path(self.folder_var.get().strip().strip('"'))
        DuplicatesDialog(
            self.root, self.summary.duplicates, self.summary.simulate, base, self._after_duplicates,
            applied=self.summary.cleanup is not None,
        )

    def _after_duplicates(self, removed: int, remaining_groups: list[DuplicateGroup]) -> None:
        if self.summary and self.summary.cleanup is None:
            self.summary.duplicates = remaining_groups
            if not remaining_groups:
                self.dup_banner.pack_forget()
        if removed:
            self.statusbar.configure(text=f"Se enviaron {removed} archivos duplicados a la Papelera de reciclaje.")

    def _set_running(self, running: bool) -> None:
        state = "disabled" if running else "normal"
        self.start_button.configure(state=state, bg="#9AA0A6" if running else BLUE)
        self.stop_button.configure(state="normal" if running else "disabled")
        for widget in (self.browse_button, self.folder_entry, self.car_check_button, *self.check_widgets):
            widget.configure(state=state)


class SummaryDialog(tk.Toplevel):
    """Resumen corto de inicio o de fin, con la etiqueta a la derecha y el valor a la izquierda."""

    def __init__(
        self,
        parent: tk.Tk,
        heading: str,
        rows: list[tuple[str, str]],
        confirm: bool = False,
    ) -> None:
        super().__init__(parent)
        self.result = False
        self.configure(bg=CARD)
        self.title(heading)
        self.transient(parent)
        self.grab_set()
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self._cancel if confirm else self._accept)

        body = tk.Frame(self, bg=CARD, padx=22, pady=16)
        body.pack(fill="both", expand=True)
        tk.Label(body, text=heading, bg=CARD, fg=INK, font=("Segoe UI Semibold", 12)).pack(anchor="w")

        grid = tk.Frame(body, bg=CARD)
        grid.pack(anchor="center", pady=(12, 4))
        grid.columnconfigure(0, weight=1)
        for index, (label, value) in enumerate(rows):
            tk.Label(
                grid, text=f"{label}:", bg=CARD, fg=GRAY_TEXT, font=("Segoe UI", 9),
                anchor="e", justify="right",
            ).grid(row=index, column=0, sticky="e", padx=(0, 10), pady=2)
            tk.Label(
                grid, text=value, bg=CARD, fg=INK, font=("Segoe UI Semibold", 9),
                anchor="w", justify="left",
            ).grid(row=index, column=1, sticky="w", pady=2)

        buttons = tk.Frame(body, bg=CARD)
        buttons.pack(fill="x", pady=(14, 0))
        if confirm:
            tk.Button(
                buttons, text="Cancelar", command=self._cancel, bg="#EEF2F6", fg=INK, relief="flat",
                font=("Segoe UI Semibold", 9), padx=14, pady=5, cursor="hand2",
            ).pack(side="right")
            tk.Button(
                buttons, text="Iniciar", command=self._accept, bg=BLUE, fg="white", relief="flat",
                activebackground=BLUE_DARK, activeforeground="white",
                font=("Segoe UI Semibold", 9), padx=16, pady=5, cursor="hand2",
            ).pack(side="right", padx=(0, 8))
            self.bind("<Return>", lambda _e: self._accept())
            self.bind("<Escape>", lambda _e: self._cancel())
        else:
            tk.Button(
                buttons, text="Cerrar", command=self._accept, bg=BLUE, fg="white", relief="flat",
                activebackground=BLUE_DARK, activeforeground="white",
                font=("Segoe UI Semibold", 9), padx=16, pady=5, cursor="hand2",
            ).pack(side="right")
            self.bind("<Return>", lambda _e: self._accept())
            self.bind("<Escape>", lambda _e: self._accept())

        self.update_idletasks()
        width = max(280, self.winfo_reqwidth())
        height = self.winfo_reqheight()
        x = parent.winfo_rootx() + max((parent.winfo_width() - width) // 2, 0)
        y = parent.winfo_rooty() + max((parent.winfo_height() - height) // 3, 0)
        self.geometry(f"{width}x{height}+{x}+{y}")

    def show(self) -> bool:
        self.wait_window()
        return self.result

    def _accept(self) -> None:
        self.result = True
        self.grab_release()
        self.destroy()

    def _cancel(self) -> None:
        self.result = False
        self.grab_release()
        self.destroy()


def collect_bad_songs(folder: Path, results: list[FileResult]) -> list[tuple[Path, str]]:
    """Canciones que siguen en la carpeta y no se pueden escuchar bien."""
    found: dict[Path, tuple[Path, str]] = {}
    for result in results:
        path = result.final_path or result.path
        if not path.exists():
            continue
        problem = audio_problem(path)
        if problem:
            found[path.resolve()] = (path, problem)
        elif result.status == Status.ERROR and result.message:
            found[path.resolve()] = (path, result.message)
    if folder.is_dir():
        for path in find_mp3(folder, True):
            problem = audio_problem(path)
            if problem:
                found[path.resolve()] = (path, problem)
    return sorted(found.values(), key=lambda item: str(item[0]).casefold())


class BadSongsDialog(tk.Toplevel):
    """Muestra las canciones con error y pregunta si se eliminan."""

    def __init__(
        self,
        parent: tk.Tk,
        songs: list[tuple[Path, str]],
        folder: Path,
        simulate: bool = False,
    ) -> None:
        super().__init__(parent)
        self.result = False
        self.configure(bg=CARD)
        self.title("Canciones con error")
        self.transient(parent)
        self.grab_set()
        self.resizable(True, True)
        self.protocol("WM_DELETE_WINDOW", self._keep)

        body = tk.Frame(self, bg=CARD, padx=22, pady=16)
        body.pack(fill="both", expand=True)
        tk.Label(body, text="Canciones con error", bg=CARD, fg=INK,
                 font=("Segoe UI Semibold", 12)).pack(anchor="w")
        question = (
            f"Hay {len(songs)} canción(es) que están mal. ¿Quieres eliminarlas?"
            if not simulate
            else f"Hay {len(songs)} canción(es) que están mal. En modo prueba no se eliminará nada."
        )
        tk.Label(
            body, text=question, bg=CARD, fg=GRAY_TEXT, font=("Segoe UI", 9),
            wraplength=520, justify="left",
        ).pack(anchor="w", pady=(4, 8))

        list_frame = tk.Frame(body, bg=CARD)
        list_frame.pack(fill="both", expand=True)
        scroll = ttk.Scrollbar(list_frame)
        scroll.pack(side="right", fill="y")
        listing = tk.Listbox(
            list_frame, height=min(12, max(4, len(songs))), font=("Segoe UI", 9),
            relief="solid", bd=1, activestyle="none", yscrollcommand=scroll.set,
        )
        listing.pack(side="left", fill="both", expand=True)
        scroll.configure(command=listing.yview)
        for path, reason in songs:
            try:
                label = str(path.resolve().relative_to(folder.resolve()))
            except ValueError:
                label = path.name
            listing.insert("end", f"{label}  ·  {reason}")

        tk.Label(
            body,
            text="Si las eliminas, se envían a la Papelera de reciclaje y se pueden recuperar.",
            bg=CARD, fg=GRAY_TEXT, font=("Segoe UI", 8), wraplength=520, justify="left",
        ).pack(anchor="w", pady=(8, 0))

        buttons = tk.Frame(body, bg=CARD)
        buttons.pack(fill="x", pady=(14, 0))
        tk.Button(
            buttons, text="No, conservar", command=self._keep, bg="#EEF2F6", fg=INK, relief="flat",
            font=("Segoe UI Semibold", 9), padx=14, pady=5, cursor="hand2",
        ).pack(side="right")
        if not simulate:
            tk.Button(
                buttons, text="Sí, eliminar", command=self._delete, bg="#C5221F", fg="white", relief="flat",
                activebackground="#A50E0E", activeforeground="white",
                font=("Segoe UI Semibold", 9), padx=16, pady=5, cursor="hand2",
            ).pack(side="right", padx=(0, 8))
        self.bind("<Escape>", lambda _e: self._keep())
        self.update_idletasks()
        width = max(560, self.winfo_reqwidth())
        height = max(280, self.winfo_reqheight())
        x = parent.winfo_rootx() + max((parent.winfo_width() - width) // 2, 0)
        y = parent.winfo_rooty() + max((parent.winfo_height() - height) // 3, 0)
        self.geometry(f"{width}x{height}+{x}+{y}")

    def show(self) -> bool:
        self.wait_window()
        return self.result

    def _delete(self) -> None:
        self.result = True
        self.grab_release()
        self.destroy()

    def _keep(self) -> None:
        self.result = False
        self.grab_release()
        self.destroy()


class CarDestinationDialog(tk.Toplevel):
    """Pide la carpeta destino después de corregir los tags."""

    def __init__(self, parent: tk.Tk) -> None:
        super().__init__(parent)
        self.result: str | None = None
        self.path_var = tk.StringVar()
        self.configure(bg=CARD)
        self.title("Versión para el auto")
        self.transient(parent)
        self.grab_set()
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self._cancel)

        body = tk.Frame(self, bg=CARD, padx=22, pady=18)
        body.pack(fill="both", expand=True)
        tk.Label(body, text="Corrección terminada", bg=CARD, fg=INK,
                 font=("Segoe UI Semibold", 13)).pack(anchor="w")
        tk.Label(
            body,
            text="Se conservará la carpeta de origen, por ejemplo Ingles, y dentro la carpeta del cantante con todas sus canciones. "
                 "En el Tesla, abre Carpetas, entra al origen y luego al cantante para ver sus canciones. "
                 "Cada canción se copiará una sola vez. "
                 "El contenido anterior de la carpeta destino se eliminará, también el de la papelera del USB.",
            bg=CARD, fg=GRAY_TEXT, font=("Segoe UI", 9), wraplength=460, justify="left",
        ).pack(anchor="w", pady=(4, 12))

        row = tk.Frame(body, bg=CARD)
        row.pack(fill="x")
        entry = tk.Entry(row, textvariable=self.path_var, font=("Segoe UI", 9), relief="solid", bd=1)
        entry.pack(side="left", fill="x", expand=True, ipady=4)
        tk.Button(
            row, text="Examinar…", command=self._browse, bg="#EEF2F6", fg=INK, relief="flat",
            font=("Segoe UI Semibold", 9), padx=10, pady=4, cursor="hand2",
        ).pack(side="left", padx=(8, 0))

        buttons = tk.Frame(body, bg=CARD)
        buttons.pack(fill="x", pady=(16, 0))
        tk.Button(
            buttons, text="Cancelar", command=self._cancel, bg="#EEF2F6", fg=INK, relief="flat",
            font=("Segoe UI Semibold", 9), padx=14, pady=5, cursor="hand2",
        ).pack(side="right")
        tk.Button(
            buttons, text="Copiar", command=self._accept, bg=BLUE, fg="white", relief="flat",
            activebackground=BLUE_DARK, activeforeground="white",
            font=("Segoe UI Semibold", 9), padx=16, pady=5, cursor="hand2",
        ).pack(side="right", padx=(0, 8))
        entry.focus_set()
        self.bind("<Return>", lambda _e: self._accept())
        self.bind("<Escape>", lambda _e: self._cancel())
        self.update_idletasks()
        width, height = 520, self.winfo_reqheight()
        x = parent.winfo_rootx() + max((parent.winfo_width() - width) // 2, 0)
        y = parent.winfo_rooty() + max((parent.winfo_height() - height) // 3, 0)
        self.geometry(f"{width}x{height}+{x}+{y}")

    def show(self) -> str | None:
        self.wait_window()
        return self.result

    def _browse(self) -> None:
        selected = filedialog.askdirectory(title="Elige la carpeta destino de la versión para el auto", parent=self)
        if selected:
            self.path_var.set(str(Path(selected)))

    def _accept(self) -> None:
        text = self.path_var.get().strip().strip('"')
        if not text:
            messagebox.showinfo("Falta la carpeta", "Escribe o elige la carpeta destino.", parent=self)
            return
        self.result = text
        self.grab_release()
        self.destroy()

    def _cancel(self) -> None:
        self.result = None
        self.grab_release()
        self.destroy()


class DuplicatesDialog(tk.Toplevel):
    """Revisión de duplicados de una canción a la vez, comparando la calidad real del sonido."""

    def __init__(self, parent: tk.Tk, groups: list[DuplicateGroup], simulate: bool, base: Path, on_finish, applied: bool = False) -> None:
        super().__init__(parent)
        self.groups = groups
        self.simulate = simulate
        self.base = base
        self.on_finish = on_finish
        self.applied = applied
        self.keep = [{group.recommended} for group in groups]
        self.position = 0
        self.px = _scaler(self)
        bold = tkfont.Font(family="Segoe UI Semibold", size=8)
        big = tkfont.Font(family="Segoe UI Semibold", size=10)
        self.small = tkfont.Font(family="Segoe UI", size=7)

        self.title("Canciones repetidas")
        self.configure(bg=BG)
        _fit_window(self, self.px(1280), self.px(740), self.px(960), self.px(560))
        self.transient(parent)
        self.grab_set()
        self.protocol("WM_DELETE_WINDOW", self._cancel)

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)

        bottom = ttk.Frame(body)
        bottom.pack(side="bottom", fill="x", pady=(10, 0))
        self.total_label = ttk.Label(bottom, text="", font=bold)
        self.total_label.pack(side="left")
        self.finish_button = tk.Button(bottom, text="", command=self._next, bg=BLUE, fg="white",
                                       activebackground=BLUE_DARK, activeforeground="white", relief="flat",
                                       font=bold, padx=16, pady=4, cursor="hand2")
        self.finish_button.pack(side="right")
        self.back_button = ttk.Button(bottom, text="◀ Anterior", command=self._previous)
        self.back_button.pack(side="right", padx=(0, 8))

        top = ttk.Frame(body)
        top.pack(fill="x")
        self.counter_label = ttk.Label(top, text="", style="Muted.TLabel")
        self.counter_label.pack(side="left")
        self.mini_progress = ttk.Progressbar(top, mode="determinate", maximum=len(groups), length=self.px(180))
        self.mini_progress.pack(side="right")
        self.song_label = ttk.Label(body, text="", font=big)
        self.song_label.pack(anchor="w", pady=(4, 0))
        ttk.Label(
            body,
            text="Se conserva solo la copia completa y sin errores con mejor sonido real. "
                 "Las demás se envían a la Papelera de reciclaje. Doble clic para escuchar.",
            style="Muted.TLabel", wraplength=self.px(1060), justify="left",
        ).pack(anchor="w")
        self.recommend_label = tk.Label(body, text="", fg="#137333", font=bold, anchor="w", justify="left")
        self.recommend_label.pack(anchor="w", fill="x", pady=(6, 4))

        columns = ("decision", "archivo", "carpeta", "sonido", "agudos", "bitrate", "duracion", "tamano", "avisos")
        self.tree = ttk.Treeview(body, columns=columns, show="headings", selectmode="browse", height=4)
        for column, title, width in (
            ("decision", "Decisión", 130),
            ("archivo", "Archivo", 220),
            ("carpeta", "Carpeta", 120),
            ("sonido", "Sonido real", 150),
            ("agudos", "Agudos hasta", 90),
            ("bitrate", "Bitrate", 70),
            ("duracion", "Duración", 65),
            ("tamano", "Tamaño", 65),
            ("avisos", "Avisos", 380),
        ):
            self.tree.heading(column, text=title, anchor="w")
            self.tree.column(column, width=self.px(width), minwidth=self.px(50), anchor="w",
                             stretch=column in ("archivo", "avisos"))
        self.tree.tag_configure("keep", background="#E6F4EA")
        self.tree.tag_configure("trash", background="#FCE8E6", foreground="#A50E0E")
        self.tree.pack(fill="x")
        self.tree.bind("<ButtonRelease-1>", self._on_click)
        self.tree.bind("<space>", lambda _e: self._toggle_selected())
        self.tree.bind("<Double-1>", lambda _e: self._play())

        tools = ttk.Frame(body)
        tools.pack(fill="x", pady=(6, 0))
        ttk.Button(tools, text="▶ Escuchar", command=self._play).pack(side="left")
        if not self.applied:
            ttk.Button(tools, text="Usar la recomendación", command=self._use_recommendation).pack(side="left", padx=(6, 0))
            ttk.Button(tools, text="Conservar todos", command=self._keep_all).pack(side="left", padx=(6, 0))

        chart_box = ttk.LabelFrame(body, text=" Espectro: cuanto más a la derecha llega la línea, más agudos y mejor sonido ",
                                   style="Group.TLabelframe", padding=6)
        chart_box.pack(fill="both", expand=True, pady=(8, 0))
        self.chart = tk.Canvas(chart_box, bg="white", highlightthickness=0, height=self.px(170))
        self.chart.pack(fill="both", expand=True)
        self.chart.bind("<Configure>", lambda _e: self._draw_chart())
        self._render()

    def _render(self) -> None:
        group = self.groups[self.position]
        self.counter_label.configure(text=f"Canción repetida {self.position + 1} de {len(self.groups)}")
        self.mini_progress.configure(value=self.position + 1)
        self.song_label.configure(text=group.label)
        best = group.files[group.recommended]
        self.recommend_label.configure(text=f"★ Recomendado conservar: {best.path.name}  ({group.reason()})")
        self.tree.delete(*self.tree.get_children())
        self.tree.configure(height=min(max(len(group.files), 2), 6))
        keep = self.keep[self.position]
        for index, item in enumerate(group.files):
            kept = index in keep
            star = "  ★" if index == group.recommended else ""
            quality = item.quality
            self.tree.insert(
                "", "end", iid=str(index), tags=("keep" if kept else "trash",),
                values=(
                    (("✔ Conservada" if self.applied else "✔ Conservar") if kept else ("🗑 Eliminada" if self.applied else "🗑 A la papelera")) + star,
                    item.path.name,
                    self._folder_label(item.path),
                    f"{quality.stars_text} {quality.label}" if quality.analyzed else "sin analizar",
                    f"{quality.cutoff_khz:.1f} kHz" if quality.analyzed else "—",
                    item.quality_label,
                    item.duration_label,
                    item.size_label,
                    "; ".join(quality.problems) or "—",
                ),
            )
        last = self.position == len(self.groups) - 1
        if self.applied:
            self.finish_button.configure(text="Cerrar" if last else "Siguiente ▶")
        else:
            self.finish_button.configure(text="Terminar y aplicar" if last else "Siguiente ▶")
        self.back_button.configure(state="normal" if self.position else "disabled")
        if self.applied:
            verb = "Se eliminarían" if self.simulate else "Enviados a la Papelera"
            self.total_label.configure(text=f"{verb}: {len(self._files_to_trash())} archivo(s) en total")
        else:
            self.total_label.configure(text=f"Irán a la Papelera: {len(self._files_to_trash())} archivo(s) en total")
        self._draw_chart()

    def _draw_chart(self) -> None:
        canvas = self.chart
        canvas.delete("all")
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if width < 50 or height < 50:
            return
        group = self.groups[self.position]
        legend_h = self.px(8) + len(group.files) * self.px(16)
        left, right = self.px(58), width - self.px(16)
        top, bottom = legend_h + self.px(6), height - self.px(22)
        max_khz, low_db, high_db = 22.05, -100.0, 10.0

        def x_of(khz: float) -> float:
            return left + (right - left) * khz / max_khz

        def y_of(db: float) -> float:
            return top + (bottom - top) * (high_db - db) / (high_db - low_db)

        for khz, text in ((16, "≈128 kbps"), (19, "≈192 kbps"), (20, "≈320 kbps")):
            x = x_of(khz)
            canvas.create_line(x, top, x, bottom, fill="#DADCE0", dash=(3, 3))
            canvas.create_text(x - 3, top + 2, text=text, anchor="ne", fill="#80868B", font=self.small)
        for khz in range(0, 23, 2):
            canvas.create_text(x_of(khz), bottom + 3, text=f"{khz}", anchor="n", fill="#5F6368", font=self.small)
        canvas.create_text(right, bottom + 3, text="kHz", anchor="ne", fill="#5F6368", font=self.small)
        for db in (0, -30, -60, -90):
            canvas.create_text(left - 4, y_of(db), text=f"{db} dB", anchor="e", fill="#80868B", font=self.small)
        canvas.create_rectangle(left, top, right, bottom, outline="#DADCE0")

        for index, item in enumerate(group.files):
            points = item.quality.spectrum
            if not points:
                continue
            step = max_khz / len(points)
            coords = []
            for i, value in enumerate(points):
                coords += [x_of(step * (i + 0.5)), y_of(max(min(value, high_db), low_db))]
            color = CHART_COLORS[index % len(CHART_COLORS)]
            canvas.create_line(*coords, fill=color, width=3 if index == group.recommended else 1.5, smooth=True)
            cutoff = item.quality.cutoff_khz
            canvas.create_line(x_of(cutoff), bottom - 8, x_of(cutoff), bottom, fill=color, width=3)
            legend_y = self.px(8) + index * self.px(16)
            canvas.create_line(left + self.px(10), legend_y, left + self.px(34), legend_y, fill=color, width=3)
            star = "  ★ recomendado" if index == group.recommended else ""
            canvas.create_text(left + self.px(40), legend_y, anchor="w", font=self.small, fill="#202124",
                               text=f"{item.path.name}  ·  {item.quality.label}, agudos hasta "
                                    f"{item.quality.cutoff_khz:.1f} kHz{star}")

    def _folder_label(self, path: Path) -> str:
        try:
            relative = path.parent.resolve().relative_to(self.base.resolve())
        except ValueError:
            return str(path.parent)
        return "(carpeta principal)" if str(relative) == "." else f"…\\{relative}"

    def _on_click(self, event: tk.Event) -> None:
        if self.tree.identify_region(event.x, event.y) == "cell" and self.tree.identify_column(event.x) == "#1":
            row = self.tree.identify_row(event.y)
            if row:
                self._toggle(int(row))

    def _toggle_selected(self) -> None:
        selection = self.tree.selection()
        if selection:
            self._toggle(int(selection[0]))

    def _toggle(self, index: int) -> None:
        if self.applied:
            return
        keep = self.keep[self.position]
        if index in keep:
            if len(keep) == 1:
                messagebox.showwarning("Conserva al menos uno",
                                       "Debes conservar al menos un archivo de cada canción.", parent=self)
                return
            keep.discard(index)
        else:
            keep.add(index)
        self._render()
        self.tree.selection_set(str(index))

    def _use_recommendation(self) -> None:
        self.keep[self.position] = {self.groups[self.position].recommended}
        self._render()

    def _keep_all(self) -> None:
        self.keep[self.position] = set(range(len(self.groups[self.position].files)))
        self._render()

    def _play(self) -> None:
        selection = self.tree.selection()
        if selection:
            path = self.groups[self.position].files[int(selection[0])].path
            if path.exists():
                _open_file(path)

    def _previous(self) -> None:
        if self.position:
            self.position -= 1
            self._render()

    def _next(self) -> None:
        if self.position < len(self.groups) - 1:
            self.position += 1
            self._render()
            return
        if self.applied:
            self._close(0)
            return
        self._apply()

    def _files_to_trash(self) -> list[Path]:
        return [
            item.path
            for group, keep in zip(self.groups, self.keep)
            for index, item in enumerate(group.files)
            if index not in keep
        ]

    def _apply(self) -> None:
        paths = self._files_to_trash()
        if not paths:
            messagebox.showinfo("Sin cambios", "Has decidido conservar todos los archivos.", parent=self)
            self._close(0)
            return
        if self.simulate:
            messagebox.showinfo("Modo prueba",
                                f"En modo prueba no se elimina nada.\nSe habrían enviado {len(paths)} archivos a la Papelera.",
                                parent=self)
            self._close(0)
            return
        listing = "\n".join(f"• {path.name}" for path in paths[:12])
        if len(paths) > 12:
            listing += f"\n… y {len(paths) - 12} más"
        if not messagebox.askyesno("Confirmar",
                                   f"Se enviarán {len(paths)} archivos a la Papelera de reciclaje:\n\n{listing}\n\n¿Continuar?",
                                   parent=self):
            return
        failures = [(path, error) for path in paths if (error := send_to_trash(path))]
        removed = len(paths) - len(failures)
        if failures:
            detail = "\n".join(f"• {path.name}: {error}" for path, error in failures[:10])
            messagebox.showwarning("Algunos no se pudieron mover",
                                   f"Se movieron {removed} archivos. No se pudieron mover:\n\n{detail}", parent=self)
        else:
            messagebox.showinfo("Listo", f"Se enviaron {removed} archivos a la Papelera de reciclaje.", parent=self)
        self._close(removed)

    def _cancel(self) -> None:
        if self.applied:
            self._close(0)
            return
        if messagebox.askyesno("Salir sin aplicar", "¿Cerrar sin eliminar ningún archivo?", parent=self):
            self.grab_release()
            self.destroy()

    def _close(self, removed: int) -> None:
        self.grab_release()
        self.destroy()
        if self.applied:
            self.on_finish(0, self.groups)
            return
        self.on_finish(removed, [] if removed or not self.simulate else self.groups)


def _scaler(widget: tk.Misc):
    factor = max(widget.winfo_fpixels("1i") / 96, 1.0)
    return lambda value: int(value * factor)


def _fit_window(window: tk.Misc, width: int, height: int, min_width: int, min_height: int) -> None:
    screen_w, screen_h = window.winfo_screenwidth(), window.winfo_screenheight()
    width, height = min(width, int(screen_w * 0.94)), min(height, int(screen_h * 0.88))
    x = max((screen_w - width) // 2, 0)
    y = max((screen_h - height) // 3, 0)
    if x + width > screen_w:
        width = screen_w - x
    window.geometry(f"{width}x{height}+{x}+{y}")
    window.minsize(min(min_width, width), min(min_height, height))
    if isinstance(window, tk.Tk) and sys.platform == "win32" and height >= int(screen_h * 0.88):
        window.state("zoomed")


def _car_real_errors(car: CarSummary) -> list[tuple[str, str]]:
    skip_note = "canción repetida: se copió solo la mejor copia"
    return [(name, reason) for name, reason in car.errors if reason != skip_note]


def _car_copy_failed(car: CarSummary, complete: int, total: int) -> bool:
    return bool(car.stopped or car.disk_full or complete < total or _car_real_errors(car))


def _error_description(message: str) -> str:
    """Explica el error y si el archivo todavía se puede escuchar."""
    text = (message or "No se indicó el motivo.").strip()
    lower = text.casefold()
    if any(word in lower for word in ("cortado", "dañado", "no es un mp3", "no contiene audio", "duración", "no se encuentra el audio")):
        play = "Este archivo no se puede escuchar bien: el audio está incompleto o dañado."
    elif "no se pudo guardar" in lower or "no se pudieron leer" in lower:
        play = "El archivo no se modificó. Si antes se escuchaba, debería seguir igual."
    elif "se recuperó el original" in lower or "comprobación falló" in lower:
        play = "No se dejaron los cambios. Se recuperó el archivo original."
    else:
        play = "Revisa el archivo antes de usarlo."
    return f"{text}. {play}"


def _duration_text(seconds: float) -> str:
    seconds = int(max(seconds, 0))
    minutes, rest = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} h {minutes} min"
    if minutes:
        return f"{minutes} min {rest} s"
    return f"{rest} s"


def _open_file(path: Path) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(str(path))
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except OSError as exc:
        messagebox.showerror("No se pudo abrir", str(exc))


def _reveal(path: Path) -> None:
    if sys.platform == "win32":
        subprocess.Popen(["explorer", "/select,", str(path)])
    else:
        _open_file(path.parent)
