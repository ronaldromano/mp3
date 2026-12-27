from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .duplicates import discard_inferior_copies
from .engine import FileResult, Options, Status, process_folder

CONSOLE_LABELS = {
    Status.FIXED: "✔ Corregido   ",
    Status.UPDATED: "✎ Actualizado ",
    Status.PENDING: "⚠ Pendiente   ",
    Status.SKIPPED: "✓ Ya estaba bien",
    Status.UNCHANGED: "– Sin cambios ",
    Status.ERROR: "✖ Error       ",
}


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="Corrige tags ID3 y nombres de archivos MP3. Sin opciones abre la ventana del programa."
    )
    parser.add_argument("--consola", action="store_true", help="Usar el modo texto en vez de la ventana.")
    parser.add_argument("--carpeta", help="Carpeta con los MP3.")
    parser.add_argument("--sin-subcarpetas", action="store_true", help="No buscar MP3 en subcarpetas.")
    parser.add_argument("--sin-internet", action="store_true", help="No buscar datos en internet.")
    parser.add_argument("--sin-renombrar", action="store_true", help="Solo corrige tags, no renombra.")
    parser.add_argument("--sin-duplicados", action="store_true", help="No revisar duplicados al final (modo texto).")
    parser.add_argument("--simular", action="store_true", help="Muestra los cambios sin escribir nada.")
    args = parser.parse_args(argv)

    folder = Path(args.carpeta).expanduser().resolve() if args.carpeta else None
    if not args.consola:
        try:
            from .gui import run_gui
        except ImportError:
            print("La ventana no está disponible en este equipo (falta tkinter). Usa --consola.")
            return 1
        return run_gui(folder)

    if not folder:
        print('Indica la carpeta: --carpeta "D:\\Musica"')
        return 1
    if not folder.is_dir():
        print(f"La carpeta no existe: {folder}")
        return 1
    options = Options(
        recursive=not args.sin_subcarpetas,
        use_internet=not args.sin_internet,
        rename=not args.sin_renombrar,
        simulate=args.simular,
    )
    return _run_console(folder, options, review_duplicates=not args.sin_duplicados)


def _run_console(folder: Path, options: Options, review_duplicates: bool) -> int:
    print(f"\nCarpeta: {folder}")
    if options.simulate:
        print("MODO PRUEBA: no se guardará nada.")
    attention: list[FileResult] = []

    def on_start(total: int) -> None:
        print(f"{total} archivos MP3\n")

    def on_file(index: int, total: int, path: Path) -> None:
        print(f"\r{_bar(index - 1, total)} {index}/{total}  {path.name[:60]:<60}", end="", flush=True)

    def on_result(result: FileResult) -> None:
        final = result.final_path.name if result.final_path and result.final_path.name != result.path.name else ""
        arrow = f"  ->  {final}" if final else ""
        print(f"\r{' ' * 110}\r{CONSOLE_LABELS[result.status]}  {result.path.name}{arrow}")
        if result.status in (Status.PENDING, Status.ERROR) or result.warning:
            attention.append(result)

    def on_quality(index: int, total: int, path: Path) -> None:
        print(f"\rAnalizando sonido {index}/{total}: {path.name[:60]:<60}", end="", flush=True)

    summary = process_folder(folder, options, on_start, on_file, on_result, on_quality=on_quality)
    print()
    counts = summary.counts

    print("\n================ RESUMEN ================")
    print(f"  ✔ Corregidos:       {counts[Status.FIXED] + counts[Status.UPDATED]}")
    print(f"  ✓ Ya estaban bien:  {counts[Status.SKIPPED] + counts[Status.UNCHANGED]}")
    print(f"  ⚠ Pendientes:       {counts[Status.PENDING]}")
    print(f"  ✖ Errores:          {counts[Status.ERROR]}")
    if summary.network_errors:
        print(f"  Consultas a internet fallidas: {summary.network_errors}")
    if attention:
        print("\nRevisar:")
        for result in attention:
            note = f" ({result.warning})" if result.warning else ""
            print(f"  - {result.path.name}: {result.message}{note}")

    if summary.cleanup:
        cleanup = summary.cleanup
        print(f"\nCanciones repetidas: se conservó la copia completa de mejor calidad.")
        print(f"  Conservadas: {cleanup.kept}")
        print(f"  {'Se eliminarían' if cleanup.simulated else 'Enviadas a la Papelera'}: {cleanup.removed}")
        for name, error in cleanup.failed:
            print(f"  No se pudo eliminar {name}: {error}")
        if review_duplicates:
            for line in cleanup.details:
                print(f"  - {line}")
    if summary.verification:
        print(f"\nComprobación: {len(summary.verification)} problema(s).")
        for problem in summary.verification[:20]:
            print(f"  - {problem}")
        return 2
    if not summary.simulate and not summary.stopped:
        print("\nComprobación: los cambios quedaron aplicados y no hay canciones repetidas.")
    return 0 if not counts[Status.ERROR] else 2


def _bar(done: int, total: int, width: int = 24) -> str:
    filled = int(width * done / max(total, 1))
    return "[" + "█" * filled + "·" * (width - filled) + "]"


if __name__ == "__main__":
    sys.exit(main())
