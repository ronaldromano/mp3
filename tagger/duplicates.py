from __future__ import annotations

import ctypes
import shutil
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from typing import Callable

from mutagen.mp3 import MP3

from .filenames import build_filename
from .id3_io import audio_problem
from .lookup import normalize, primary_artists
from .models import TrackInfo
from .quality import AudioQuality, analyze

FALLBACK_TRASH = "_duplicados_eliminados"


@dataclass
class DuplicateFile:
    path: Path
    info: TrackInfo
    size: int
    duration: float
    bitrate: int
    quality: AudioQuality
    problem: str = ""
    complete: bool = True

    @property
    def quality_label(self) -> str:
        return f"{self.bitrate} kbps" if self.bitrate else "?"

    @property
    def real_quality_label(self) -> str:
        if not self.quality.analyzed:
            return "sin analizar"
        return f"{self.quality.stars_text} {self.quality.label} (agudos hasta {self.quality.cutoff_khz:.1f} kHz)"

    @property
    def duration_label(self) -> str:
        minutes, seconds = divmod(int(self.duration), 60)
        return f"{minutes}:{seconds:02d}" if self.duration else "?"

    @property
    def size_label(self) -> str:
        mb = self.size / (1024 * 1024)
        return f"{mb:.1f} MB" if mb >= 1 else f"{self.size / 1024:.0f} KB"


@dataclass
class DuplicateGroup:
    label: str
    files: list[DuplicateFile]
    recommended: int

    def reason(self) -> str:
        best = self.files[self.recommended]
        parts = []
        if best.complete and not best.problem:
            parts.append("copia completa y sin errores")
        elif best.problem:
            parts.append(best.problem)
        if best.quality.analyzed:
            parts.append(f"mejor sonido real: {best.quality.label.lower()}, agudos hasta {best.quality.cutoff_khz:.1f} kHz")
        else:
            parts.append(f"mayor bitrate ({best.quality_label})")
        if best.info.verified:
            parts.append("datos verificados")
        if best.info.has_cover:
            parts.append("tiene portada")
        return ", ".join(parts)

    def inferior_paths(self) -> list[Path]:
        return [item.path for index, item in enumerate(self.files) if index != self.recommended]


def song_key(info: TrackInfo, duration: float | None = None) -> str:
    data = info.cleaned()
    artists = primary_artists(data.artist)
    title = normalize(data.title)
    if artists and title:
        return f"{artists[0]}|{title}"
    if title and duration and duration >= 1:
        return f"|{title}|{int(round(duration))}"
    return ""


def same_song(left: TrackInfo, right: TrackInfo, left_duration: float = 0, right_duration: float = 0) -> bool:
    """Misma canción aunque falte el cantante, si el título normalizado y la duración coinciden."""
    left_key = song_key(left)
    right_key = song_key(right)
    if left_key and left_key == right_key:
        return True
    left_title = normalize(left.cleaned().title)
    right_title = normalize(right.cleaned().title)
    if not left_title or left_title != right_title:
        return False
    left_artist = primary_artists(left.cleaned().artist)
    right_artist = primary_artists(right.cleaned().artist)
    if left_artist and right_artist and left_artist[0] != right_artist[0]:
        return False
    if left_duration >= 1 and right_duration >= 1:
        limit = 2.0 if (not left_artist or not right_artist) else 3.0
        return abs(left_duration - right_duration) <= limit
    return not left_artist and not right_artist


def grouped_songs(entries: list[tuple[Path, TrackInfo]]) -> list[list[tuple[Path, TrackInfo]]]:
    """Agrupa la misma canción sin volver a leer cada archivo en cada comparación."""
    buckets: dict[str, list[tuple[Path, TrackInfo]]] = defaultdict(list)
    leftovers: list[tuple[Path, TrackInfo]] = []
    durations: dict[Path, float] = {}

    def duration_of(path: Path) -> float:
        if path not in durations:
            durations[path] = _duration_of(path)
        return durations[path]

    for path, info in entries:
        key = song_key(info)
        if key:
            buckets[key].append((path, info))
        elif normalize(info.cleaned().title):
            leftovers.append((path, info))

    for path, info in leftovers:
        duration = duration_of(path)
        placed = False
        for items in buckets.values():
            other_path, other_info = items[0]
            if same_song(info, other_info, duration, duration_of(other_path)):
                items.append((path, info))
                placed = True
                break
        if not placed:
            key = song_key(info, duration) or f"|{normalize(info.cleaned().title)}"
            buckets[key].append((path, info))
    return list(buckets.values())


def repeated_labels(entries: list[tuple[Path, TrackInfo]]) -> list[str]:
    """Nombres de las canciones que siguen repetidas, sin analizar la calidad."""
    labels = []
    for items in grouped_songs(entries):
        if len(items) < 2:
            continue
        data = items[0][1].cleaned()
        labels.append(f"{data.artist} - {data.title}".strip(" -"))
    return labels


def find_duplicates(
    entries: list[tuple[Path, TrackInfo]],
    on_progress: Callable[[int, int, Path], None] | None = None,
    stop=None,
) -> list[DuplicateGroup]:
    repeated = [items for items in grouped_songs(entries) if len(items) > 1]
    total = sum(len(items) for items in repeated)
    done = 0
    groups = []
    for items in repeated:
        files = []
        for path, info in items:
            if stop is not None and stop.is_set():
                return sorted(groups, key=lambda group: group.label.casefold())
            done += 1
            if on_progress:
                on_progress(done, total, path)
            files.append(_describe(path, info))
        _mark_incomplete(files)
        best = max(range(len(files)), key=lambda i: (_rank(files[i]), _name_score(files[i])))
        data = files[best].info.cleaned()
        groups.append(DuplicateGroup(label=f"{data.artist} - {data.title}", files=files, recommended=best))
    return sorted(groups, key=lambda group: group.label.casefold())


@dataclass
class CleanupResult:
    kept: int
    removed: int
    failed: list[tuple[str, str]]
    simulated: bool
    details: list[str]


def discard_inferior_copies(groups: list[DuplicateGroup], simulate: bool = False) -> CleanupResult:
    """Conserva la copia completa de mejor calidad y envía las demás a la Papelera."""
    kept = removed = 0
    failed: list[tuple[str, str]] = []
    details: list[str] = []
    for group in groups:
        keeper = group.files[group.recommended]
        kept += 1
        details.append(f"Se conserva {keeper.path.name}: {group.reason()}")
        for path in group.inferior_paths():
            if simulate:
                removed += 1
                details.append(f"Se eliminaría {path.name}")
                continue
            error = send_to_trash(path)
            if error:
                failed.append((path.name, error))
                details.append(f"No se pudo eliminar {path.name}: {error}")
            else:
                removed += 1
                details.append(f"Eliminado {path.name}")
    return CleanupResult(kept=kept, removed=removed, failed=failed, simulated=simulate, details=details)


def send_to_trash(path: Path) -> str:
    """Envía el archivo a la Papelera de reciclaje. Devuelve '' si salió bien o el motivo del error."""
    if sys.platform == "win32":
        error = _windows_recycle(path)
        if not error and not path.exists():
            return ""
        if not error:
            return "Windows no lo envió a la papelera"
        return error
    try:
        trash = path.parent / FALLBACK_TRASH
        trash.mkdir(exist_ok=True)
        shutil.move(str(path), str(trash / path.name))
        return ""
    except OSError as exc:
        return str(exc)


def ask_which_to_delete(group: DuplicateGroup) -> list[Path]:
    print(f"\n  Repetida: {group.label}")
    for index, item in enumerate(group.files, start=1):
        star = "  <- recomendado conservar" if index - 1 == group.recommended else ""
        print(f"   [{index}] {item.path.parent.name}\\{item.path.name} | {item.real_quality_label} | "
              f"{item.quality_label} | {item.duration_label} | {item.size_label}{star}")
        for problem in item.quality.problems:
            print(f"       ⚠ {problem}")
    answer = input("   Números a ENVIAR A LA PAPELERA (separados por coma, Enter = ninguno): ").strip()
    if not answer:
        return []
    valid = {str(index) for index in range(1, len(group.files) + 1)}
    chosen = [group.files[int(part) - 1].path for part in answer.replace(" ", "").split(",") if part in valid]
    if len(chosen) >= len(group.files):
        print("   No se pueden eliminar todos. Se conservan todos.")
        return []
    return chosen


def _duration_of(path: Path) -> float:
    try:
        return float(MP3(path).info.length or 0)
    except Exception:
        return 0.0


def _describe(path: Path, info: TrackInfo) -> DuplicateFile:
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    duration, bitrate = 0.0, 0
    try:
        audio = MP3(path)
        duration = float(audio.info.length or 0)
        bitrate = int((audio.info.bitrate or 0) / 1000)
    except Exception:
        pass
    problem = audio_problem(path)
    quality = analyze(path, bitrate) if not problem else AudioQuality(analyzed=False, problems=[problem])
    complete = not problem and duration >= 1
    return DuplicateFile(
        path=path, info=info, size=size, duration=duration, bitrate=bitrate,
        quality=quality, problem=problem, complete=complete,
    )


def _mark_incomplete(files: list[DuplicateFile]) -> None:
    """Una copia mucho más corta que la más larga del mismo tema está cortada."""
    longest = max((item.duration for item in files if not item.problem and item.duration >= 1), default=0.0)
    if longest < 30:
        return
    for item in files:
        if item.problem or item.duration < 1:
            item.complete = False
            continue
        if item.duration + 5 < longest and item.duration < longest * 0.92:
            item.complete = False
            item.problem = item.problem or "el archivo está cortado: dura menos que la otra copia"
            if item.problem not in item.quality.problems:
                item.quality.problems.append(item.problem)


def _name_score(item: DuplicateFile) -> int:
    """Si la calidad empata, se conserva el archivo que ya tiene el nombre correcto."""
    info = item.info.cleaned()
    if not info.title:
        return 0
    expected = build_filename(info, item.path)
    return 1 if item.path.name == expected else 0


def _rank(item: DuplicateFile) -> tuple:
    return (
        1 if item.complete and not item.problem else 0,
        1 if not item.problem else 0,
        1 if item.quality.analyzed else 0,
        0 if item.quality.clipping else 1,
        round(item.quality.score, 1) if item.quality.analyzed else 0.0,
        item.duration,
        item.bitrate,
        item.size,
        1 if item.info.verified else 0,
        1 if item.info.has_cover else 0,
    )


def _windows_recycle(path: Path) -> str:
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_uint16),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    fo_delete = 3
    flags = 0x0040 | 0x0010 | 0x0004 | 0x0400  # ALLOWUNDO | NOCONFIRMATION | SILENT | NOERRORUI
    operation = SHFILEOPSTRUCTW(None, fo_delete, str(path.resolve()) + "\0", None, flags, False, None, None)
    result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))
    if result != 0 or operation.fAnyOperationsAborted:
        return f"código de Windows {result}"
    return ""
