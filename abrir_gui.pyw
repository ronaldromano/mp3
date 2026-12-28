"""Abre el Organizador de MP3 sin ventana de consola."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _fail(message: str) -> int:
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("Organizador de MP3", message)
        root.destroy()
    except Exception:
        pass
    return 1


def main() -> int:
    try:
        import mutagen  # noqa: F401
        import requests  # noqa: F401
        import numpy  # noqa: F401
        import miniaudio  # noqa: F401
        import shazamio  # noqa: F401
    except ImportError:
        return _fail(
            "Faltan componentes del programa.\n"
            "Abre una consola en esta carpeta y ejecuta:\n"
            "py -3 -m pip install -r requirements.txt"
        )
    try:
        from tagger.gui import run_gui
    except Exception as exc:
        return _fail(f"No se pudo abrir la ventana:\n{exc}")
    return run_gui()


if __name__ == "__main__":
    raise SystemExit(main())
