"""Copia para el auto: la biblioteca original no se toca.

Antes de copiar se vacía la carpeta destino elegida, para no dejar canciones
duplicadas de una copia anterior. En la raíz de un USB también se eliminan de
forma permanente las canciones que Windows dejó en la papelera, porque el Tesla
las sigue reproduciendo. Se conserva la carpeta de origen, por ejemplo Ingles,
y dentro queda la carpeta del cantante con todas sus canciones y sin más
subcarpetas. En la vista Carpetas del Tesla se abre el origen, luego el
cantante, y ahí aparecen sus canciones. Todas las canciones de ese cantante
llevan el mismo álbum, con un nombre distinto al del cantante.
El Tesla exige un álbum para listar la canción en Artistas. Cada canción se
copia una sola vez.
"""
from __future__ import annotations

import os
import shutil
import stat
import threading
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import re

from mutagen.id3 import ID3, ID3NoHeaderError, TALB, TIT2, TPE1, TPE2, TXXX, Encoding

from .duplicates import same_song, song_key
from .engine import find_mp3
from .filenames import build_filename, parse_filename
from .folders import canonical_folder_name, normalize_car_folders, normalized_relative
from .id3_io import audio_duration, audio_problem, read_tags
from .lookup import merge_info, normalize
from .models import TrackInfo
from .normalize import artist_key as shared_artist_key
from .normalize import canonical_artist

FEATURING = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+", re.IGNORECASE)
BAND_THE = re.compile(r"\s+(?:&|and)\s+the\s+", re.IGNORECASE)
Y_SU = re.compile(r"\by\s+su\b", re.IGNORECASE)

ORIGIN_DESC = "WEBELMP3_ORIGEN"
ALBUM_DESC = "ALBUM_ORIGINAL"
ARTIST_DESC = "ARTISTA_ORIGINAL"
UNKNOWN_ARTIST = "Otros artistas"
# El Tesla agrupa Artistas por Artist + Album y siempre muestra el álbum
# como segundo nivel. Si el álbum se llama igual que el cantante, aparece
# otra carpeta con ese mismo nombre. Un álbum vacío oculta la canción.
CAR_ALBUM = "Todas las canciones"


class _MetaCache:
    """Lee cada archivo una sola vez durante la copia al auto."""

    def __init__(self) -> None:
        self._tags: dict[Path, TrackInfo] = {}
        self._duration: dict[Path, float] = {}
        self._problem: dict[Path, str] = {}
        self.artist_keys: set[str] = set()

    def remember_artists(self, files: list[Path]) -> None:
        keys: set[str] = set()
        for path in files:
            info, credit = self.credit(path)
            for name in (info.artist, info.album_artist, credit, car_singer(info) if info.artist or credit else ""):
                key = artist_key(name or "")
                if key:
                    keys.add(key)
        self.artist_keys = keys

    def tags(self, path: Path) -> TrackInfo:
        if path not in self._tags:
            self._tags[path] = read_tags(path)
        return self._tags[path]

    def credit(self, path: Path) -> tuple[TrackInfo, str]:
        info = self.tags(path)
        if not info.artist:
            info = merge_info(info, parse_filename(path))
        credit = (info.album_artist or info.artist or "").strip()
        return info, credit

    def duration(self, path: Path) -> float:
        if path not in self._duration:
            self._duration[path] = audio_duration(path) or 0.0
        return self._duration[path]

    def problem(self, path: Path) -> str:
        if path not in self._problem:
            self._problem[path] = audio_problem(path)
        return self._problem[path]


@dataclass
class CarOptions:
    destination: Path
    folder_per_artist: bool = False
    album_as_artist: bool = False


@dataclass
class CarSummary:
    copied: int
    skipped: int
    errors: list[tuple[str, str]]
    artists: int
    stopped: bool
    disk_full: bool = False


def main_artist(artist: str) -> str:
    """Nombre principal. Quita solo el featuring y no parte bandas como AC/DC."""
    text = FEATURING.split(artist or "", maxsplit=1)[0].strip(" -")
    return text


def artist_key(name: str) -> str:
    """Clave para reconocer el mismo cantante aunque cambien espacios o tildes."""
    return shared_artist_key(name)


@dataclass
class ArtistCatalog:
    """Nombres de cantante que ya aparecen solos en la biblioteca."""

    names: dict[str, str] = field(default_factory=dict)

    def canonical(self, name: str) -> str:
        return self.names.get(artist_key(name), name.strip())

    def knows(self, name: str) -> bool:
        return artist_key(name) in self.names


def build_artist_catalog(credits: list[str]) -> ArtistCatalog:
    """Toma como cantante propio el nombre que en la biblioteca aparece sin colaboración."""
    counts: Counter[str] = Counter()
    display: dict[str, Counter[str]] = {}
    for credit in credits:
        name = (credit or "").strip()
        if not name or _looks_collaborative(name):
            continue
        key = artist_key(name)
        if not key:
            continue
        counts[key] += 1
        display.setdefault(key, Counter())[name] += 1
    names = {key: display[key].most_common(1)[0][0] for key in counts}
    return ArtistCatalog(names)


def folder_artists(credit: str, catalog: ArtistCatalog | None = None) -> list[str]:
    """Carpetas donde debe quedar la canción en la copia del auto."""
    catalog = catalog or ArtistCatalog()
    text = (credit or "").strip()
    if not text:
        return [UNKNOWN_ARTIST]

    featured: list[str] = []
    if FEATURING.search(text):
        main, extra = FEATURING.split(text, maxsplit=1)
        text = main.strip(" -")
        featured = _split_names(extra)

    folders = _credit_folders(text, catalog)
    for name in featured:
        folders.append(catalog.canonical(name))
    return _unique_names(folders) or [UNKNOWN_ARTIST]


def _looks_collaborative(credit: str) -> bool:
    if FEATURING.search(credit) or Y_SU.search(credit) or BAND_THE.search(credit):
        return bool(FEATURING.search(credit))
    if "/" in credit and " / " not in credit and credit.count("/") == 1:
        left, right = credit.split("/", 1)
        if len(left.strip()) <= 3 and len(right.strip()) <= 3:
            return False
        return True
    return bool(re.search(r"[,&]", credit))


def _credit_folders(credit: str, catalog: ArtistCatalog) -> list[str]:
    if not credit:
        return []
    if Y_SU.search(credit) or BAND_THE.search(credit):
        folders = [catalog.canonical(credit) if catalog.knows(credit) else credit]
        lead = BAND_THE.split(credit, maxsplit=1)[0].strip() if BAND_THE.search(credit) else ""
        if lead and catalog.knows(lead):
            folders.append(catalog.canonical(lead))
        return folders

    parts = _split_names(credit)
    if len(parts) <= 1:
        name = parts[0] if parts else credit
        return [catalog.canonical(name)]

    if _is_group_name(credit, parts, catalog):
        return [credit]
    return [catalog.canonical(part) for part in parts]


def _is_group_name(credit: str, parts: list[str], catalog: ArtistCatalog) -> bool:
    """Un grupo se queda junto si nadie de ese nombre aparece como solista."""
    if any(catalog.knows(part) for part in parts):
        return False
    if "," in credit and all(len(part.split()) == 1 for part in parts) and len(parts) >= 3:
        return True
    if "&" in credit and "," not in credit and all(len(part.split()) == 1 for part in parts):
        return True
    return False


def _split_names(credit: str) -> list[str]:
    text = (credit or "").strip()
    if not text:
        return []
    if "/" in text and " / " not in text:
        left, right = [part.strip() for part in text.split("/", 1)]
        if len(left) <= 3 and len(right) <= 3:
            return [text]
        return [part for part in (left, right) if part]
    chunks = re.split(r"\s*(?:,|&|/)\s*", text)
    return [chunk.strip(" -") for chunk in chunks if chunk.strip(" -")]


def _unique_names(names: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for name in names:
        key = artist_key(name)
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(name)
    return unique


def _credit_of(path: Path, cache: _MetaCache | None = None) -> tuple:
    return (cache or _MetaCache()).credit(path)


def _catalog_for(files: list[Path], cache: _MetaCache | None = None) -> ArtistCatalog:
    cache = cache or _MetaCache()
    credits = [cache.credit(path)[1] for path in files]
    return build_artist_catalog(credits)


SKIP_DIRS = {"$recycle.bin", "system volume information"}
DRIVE_ROOT_KEEP_DIRS = SKIP_DIRS | {
    "recovery",
    "$winreagent",
    "config.msi",
    "documents and settings",
    "program files",
    "program files (x86)",
    "programdata",
    "users",
    "windows",
    "perflogs",
    "$sysreset",
    "boot",
    "efi",
    "msocache",
}
DRIVE_ROOT_KEEP_FILES = {
    "pagefile.sys",
    "hiberfil.sys",
    "swapfile.sys",
    "dumpstack.log.tmp",
    "bootmgr",
    "bootnxt",
    "bootsect.bak",
    "boottel.dat",
}


def car_destination_problem(source: Path, destination: Path) -> str:
    """Impide vaciar o copiar si origen y destino se pisan."""
    try:
        source_resolved = source.resolve()
        destination_resolved = destination.resolve()
    except OSError as exc:
        return f"no se pudo revisar la carpeta destino: {exc}"
    if source_resolved == destination_resolved:
        return "La carpeta destino es la misma que tu música. Elige otra carpeta."
    if _inside(destination_resolved, source_resolved):
        return "La carpeta destino no puede estar dentro de tu música. Elige un USB u otra carpeta."
    if _inside(source_resolved, destination_resolved):
        return (
            "Tu música está dentro de la carpeta destino. "
            "Si se vaciara el destino, se borraría la biblioteca. Elige otra carpeta."
        )
    return ""


def clear_car_destination(
    source: Path,
    destination: Path,
    on_activity: Callable[[str], None] | None = None,
) -> None:
    """Vacía el destino elegido antes de copiar. No toca la biblioteca de origen."""
    problem = car_destination_problem(source, destination)
    if problem:
        raise OSError(problem)
    destination.mkdir(parents=True, exist_ok=True)
    if not destination.is_dir():
        raise OSError("la carpeta destino no es una carpeta")
    previous_songs = _songs_to_clear(destination)
    if on_activity:
        on_activity("Vaciando la carpeta destino antes de copiar.")
    failures: list[str] = []
    if _is_drive_root(destination):
        _clear_drive_root(destination, failures, on_activity)
    else:
        _clear_normal_folder(destination, failures, on_activity)
    leftover_songs = [path for path in previous_songs if path.exists()]
    leftover_songs.extend(
        path for path in _songs_to_clear(destination) if path not in leftover_songs
    )
    leftover_songs.extend(
        path for path in _recycle_mp3(destination) if path not in leftover_songs
    )
    if leftover_songs:
        names = ", ".join(path.name for path in leftover_songs[:5])
        extra = f" y {len(leftover_songs) - 5} más" if len(leftover_songs) > 5 else ""
        failures.append(f"todavía quedan canciones anteriores: {names}{extra}")
    leftover_folders = _leftover_copy_folders(destination)
    if leftover_folders:
        names = ", ".join(path.name for path in leftover_folders[:5])
        extra = f" y {len(leftover_folders) - 5} más" if len(leftover_folders) > 5 else ""
        failures.append(f"todavía quedan carpetas anteriores de la copia: {names}{extra}")
    if not _is_drive_root(destination):
        leftover_items = [path.name for path in destination.iterdir()]
        if leftover_items:
            names = ", ".join(leftover_items[:5])
            extra = f" y {len(leftover_items) - 5} más" if len(leftover_items) > 5 else ""
            failures.append(f"el destino no quedó vacío: {names}{extra}")
    if failures:
        raise OSError("No se pudo vaciar el destino. " + "; ".join(failures[:4]))
    if on_activity:
        on_activity("El destino ya no tiene las canciones anteriores. Empieza la copia.")


def export_for_car(
    source: Path,
    options: CarOptions,
    on_progress: Callable[[int, int, Path], None],
    stop: threading.Event | None = None,
    on_activity: Callable[[str], None] | None = None,
    clear_first: bool = True,
) -> CarSummary:
    problem = car_destination_problem(source, options.destination)
    if problem:
        return CarSummary(0, 0, [("copia al auto", problem)], 0, stopped=False)
    if clear_first:
        try:
            clear_car_destination(source, options.destination, on_activity)
        except OSError as exc:
            return CarSummary(0, 0, [("copia al auto", str(exc))], 0, stopped=False)
    files = find_mp3(source, recursive=True)
    cache = _MetaCache()
    cache.remember_artists(files)
    chosen, skipped_duplicates = _unique_songs(files, cache)
    source_albums = {
        path: read_tags(path, normalize=False).album
        for path in chosen
        if path.exists()
    }
    copied = skipped = 0
    errors: list[tuple[str, str]] = []
    artists: set[str] = set()
    used_targets: set[Path] = set()
    for name in skipped_duplicates:
        errors.append((name, "canción repetida: se copió solo la mejor copia"))

    for index, path in enumerate(chosen, start=1):
        if stop is not None and stop.is_set():
            return CarSummary(copied, skipped, errors, len(artists), stopped=True)
        on_progress(index, len(chosen), path)
        problem = cache.problem(path)
        if problem:
            errors.append((path.name, problem))
            _remove_broken_copies(options.destination, path.name)
            continue
        info, credit = cache.credit(path)
        if credit:
            artists.add(credit.casefold())
        origin = _origin_key(path, options)
        target = _car_target(source, path, options.destination, cache)
        folder = target.parent
        existing = _existing_copy(folder, target.name, origin, used_targets)
        if existing is None:
            existing = _same_song_target(folder, target.name, path, used_targets, cache)
        if existing is None:
            existing = _numbered_same_song(folder, target.name, path, used_targets, cache)
        if existing is not None and existing.name != target.name:
            if target.exists() and _same_car_song(target, path, cache):
                existing = target
            elif not target.exists():
                _make_writable(existing)
                existing.rename(target)
                existing = target
        if existing is not None and _copy_is_correct(existing, info, _car_target(source, path, options.destination, cache), cache):
            used_targets.add(existing)
            skipped += 1
            continue
        if existing is not None:
            target = existing
        else:
            target = _free_target(target, used_targets)
        used_targets.add(target)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if existing is None or not target.exists():
                shutil.copy2(path, target)
            _make_writable(target)
            _retag_copy(target, info, origin)
            problems = _verify_copy(target, info, _car_target(source, path, options.destination, cache), cache)
            if problems:
                raise OSError("; ".join(problems))
            copied += 1
        except Exception as exc:
            errors.append((path.name, _error_text(exc)))
            if target.exists():
                try:
                    _make_writable(target)
                    target.unlink()
                except OSError:
                    _remove_failed_copy(target, origin)
            _remove_if_empty(folder)
            if _disk_full(exc):
                return CarSummary(copied, skipped, errors, len(artists), stopped=False, disk_full=True)
    if on_activity:
        on_activity("La copia ya está en el disco. Revisando si quedó alguna copia vieja.")
    _remove_old_program_copies(options.destination, used_targets, cache, on_activity)
    if on_activity:
        on_activity("Normalizando las carpetas de la copia al auto.")
    normalize_car_folders(options.destination)
    _purge_unexpected_car_layout(source, options, cache)
    _remove_empty_dirs(options.destination)
    if on_activity:
        on_activity("Comprobando en el disco la copia al auto y que la biblioteca no cambió.")
    complete, total = verify_car_copy(source, options)
    if complete < total:
        errors.append(("copia al auto", f"la comprobación final encontró {complete} de {total} canciones"))
    layout_problems = car_layout_problems(source, options)
    if layout_problems:
        errors.append(("copia al auto", layout_problems[0]))
    for path, album in source_albums.items():
        if not path.exists():
            errors.append((path.name, "el archivo original de la biblioteca desapareció"))
            continue
        current_album = read_tags(path, normalize=False).album
        if current_album != album:
            errors.append((path.name, f"el álbum original de la biblioteca cambió de '{album}' a '{current_album}'"))
    return CarSummary(copied, skipped, errors, len(artists), stopped=False)


def _unique_songs(
    files: list[Path],
    cache: _MetaCache | None = None,
    on_progress: Callable[[int, int, Path], None] | None = None,
) -> tuple[list[Path], list[str]]:
    """Deja una sola copia por canción: la completa de mejor duración y tamaño."""
    cache = cache or _MetaCache()
    groups: list[list[Path]] = []
    unique: list[Path] = []
    skipped: list[str] = []
    keyed: dict[str, list[Path]] = {}
    leftovers: list[Path] = []
    for index, path in enumerate(files, start=1):
        if on_progress:
            on_progress(index, len(files), path)
        if cache.problem(path):
            unique.append(path)
            continue
        info, credit = cache.credit(path)
        if not info.artist and credit:
            info.artist = credit
        key = song_key(info)
        if key:
            keyed.setdefault(key, []).append(path)
        else:
            leftovers.append(path)
    groups.extend(keyed.values())
    for path in leftovers:
        placed = False
        for group in groups:
            if _same_car_song(path, group[0], cache):
                group.append(path)
                placed = True
                break
        if not placed:
            groups.append([path])
    for paths in groups:
        best = max(paths, key=lambda item: _copy_rank(item, cache))
        unique.append(best)
        skipped.extend(path.name for path in paths if path != best)
    return unique, skipped


def _same_car_song(left: Path, right: Path, cache: _MetaCache | None = None) -> bool:
    cache = cache or _MetaCache()
    left_info, left_credit = cache.credit(left)
    right_info, right_credit = cache.credit(right)
    if not left_info.artist and left_credit:
        left_info.artist = left_credit
    if not right_info.artist and right_credit:
        right_info.artist = right_credit
    if same_song(left_info, right_info, cache.duration(left), cache.duration(right)):
        return True
    left_key = song_key(left_info) or _song_identity(left, cache)
    right_key = song_key(right_info) or _song_identity(right, cache)
    return bool(left_key) and left_key == right_key


def _song_identity(path: Path, cache: _MetaCache | None = None) -> str:
    cache = cache or _MetaCache()
    info, credit = cache.credit(path)
    data = info.cleaned()
    if not data.artist and credit:
        data.artist = credit
    key = song_key(data, cache.duration(path))
    if key:
        return key
    title = normalize(data.title)
    if title:
        return f"|{title}"
    return path.name.casefold()


def _copy_rank(path: Path, cache: _MetaCache | None = None) -> tuple:
    cache = cache or _MetaCache()
    return (cache.duration(path), path.stat().st_size)


def _car_target(source: Path, path: Path, destination: Path, cache: _MetaCache | None = None) -> Path:
    """Deja la canción en Destino/CarpetaOrigen/Cantante/Artista - Titulo.mp3."""
    try:
        relative = path.resolve().relative_to(source.resolve())
    except ValueError:
        relative = Path(path.name)
    info, credit = _credit_of(path, cache)
    singer = car_singer(info) if (info.artist or credit) else UNKNOWN_ARTIST
    if not info.artist and credit:
        singer = canonical_artist(main_artist(credit)) or UNKNOWN_ARTIST
    filename = build_filename(TrackInfo(title=info.cleaned().title, artist=singer), path)
    singer_folder = canonical_folder_name(singer) or UNKNOWN_ARTIST
    origin = ""
    if relative.parent.parts:
        origin = canonical_folder_name(relative.parent.parts[0])
    if origin and artist_key(origin) == artist_key(singer_folder):
        return destination / origin / filename
    if origin:
        return destination / origin / singer_folder / filename
    return destination / singer_folder / filename


def car_origin_folders(relative_parent: Path, singer: str, artist_keys: set[str] | None = None) -> Path:
    """Conserva la carpeta de origen y quita subcarpetas con el nombre del cantante."""
    parts = list(normalized_relative(relative_parent).parts)
    if not parts:
        return Path()
    singer_key = artist_key(singer)
    known = set(artist_keys or ())
    if singer_key:
        known.add(singer_key)
    kept = [parts[0]]
    for part in parts[1:]:
        if _folder_is_singer_name(part, known):
            continue
        kept.append(part)
    return Path(*kept)


def _folder_is_singer_name(folder: str, artist_keys: set[str]) -> bool:
    key = artist_key(canonical_folder_name(folder) or folder)
    if not key or not artist_keys:
        return False
    if key in artist_keys:
        return True
    if len(key) < 5:
        return False
    return any(
        len(artist) >= 5 and (artist.endswith(key) or key.endswith(artist))
        for artist in artist_keys
    )


def car_singer(info) -> str:
    """Nombre único del cantante en la copia del auto."""
    data = info.cleaned() if hasattr(info, "cleaned") else info
    return canonical_artist(main_artist(data.artist or "")) or UNKNOWN_ARTIST


def _retag_copy(target: Path, info, origin: str) -> None:
    """Deja el mismo cantante y un álbum común que no repite su nombre."""
    data = info.cleaned()
    singer = car_singer(data)
    try:
        tags = ID3(target)
    except ID3NoHeaderError:
        tags = ID3()
    encoding = Encoding.UTF16
    if data.title:
        tags.setall("TIT2", [TIT2(encoding=encoding, text=data.title)])
    tags.setall("TPE1", [TPE1(encoding=encoding, text=singer)])
    tags.setall("TPE2", [TPE2(encoding=encoding, text=singer)])
    tags.setall("TALB", [TALB(encoding=encoding, text=CAR_ALBUM)])
    if data.album:
        tags.setall(f"TXXX:{ALBUM_DESC}", [TXXX(encoding=encoding, desc=ALBUM_DESC, text=data.album)])
    if data.artist and data.artist != singer:
        tags.setall(f"TXXX:{ARTIST_DESC}", [TXXX(encoding=encoding, desc=ARTIST_DESC, text=data.artist)])
    tags.delall("TRCK")
    tags.delall("TPOS")
    tags.setall(f"TXXX:{ORIGIN_DESC}", [TXXX(encoding=encoding, desc=ORIGIN_DESC, text=origin)])
    tags.save(target, v1=2, v2_version=3)


def _copy_is_correct(target: Path, info, expected: Path, cache: _MetaCache | None = None) -> bool:
    return not _verify_copy(target, info, expected, cache)


def _verify_copy(target: Path, info, expected: Path, cache: _MetaCache | None = None) -> list[str]:
    problems: list[str] = []
    if not target.exists():
        return ["la copia no existe"]
    problem = (cache or _MetaCache()).problem(target) if cache is not None else audio_problem(target)
    if problem:
        problems.append(problem)
    written = read_tags(target, normalize=False)
    cleaned = info.cleaned()
    singer = car_singer(cleaned)
    if cleaned.title and written.title != cleaned.title:
        problems.append(f"título quedó '{written.title}'")
    if written.artist != singer:
        problems.append(f"cantante quedó '{written.artist}'")
    if written.album_artist != singer:
        problems.append(f"artista del álbum quedó '{written.album_artist or '(vacío)'}'")
    if written.album != CAR_ALBUM:
        problems.append(f"álbum quedó '{written.album or '(vacío)'}'")
    if written.album and artist_key(written.album) == artist_key(singer):
        problems.append("el álbum repite el nombre del cantante")
    if target.name != expected.name:
        problems.append(f"el nombre quedó '{target.name}' y debía ser '{expected.name}'")
    try:
        same_place = target.resolve() == expected.resolve()
    except OSError:
        same_place = False
    if not same_place:
        problems.append("la copia no quedó en Destino/CarpetaOrigen/Cantante/Artista - Titulo.mp3")
    return problems


def _remove_old_program_copies(
    destination: Path,
    kept: set[Path],
    cache: _MetaCache | None = None,
    on_activity: Callable[[str], None] | None = None,
) -> None:
    """Quita copias anteriores de este programa que ya no corresponden."""
    if not destination.is_dir():
        return
    cache = cache or _MetaCache()
    kept_resolved = {path.resolve() for path in kept}
    kept_keys = _song_keys([path for path in kept if path.exists()], cache)
    leftovers = list(_music_mp3(destination))
    for index, target in enumerate(leftovers, start=1):
        if on_activity and (index == 1 or index == len(leftovers) or index % 40 == 0):
            on_activity(f"Revisando copias viejas: {index} de {len(leftovers)}")
        if target.resolve() in kept_resolved:
            continue
        same_kept = _file_song_key(target, cache) in kept_keys
        if not _origin_of(target) and not same_kept:
            continue
        folder = target.parent
        try:
            _make_writable(target)
            target.unlink()
        except OSError:
            pass
        _remove_if_empty(folder)
        _remove_empty_parents(folder, destination)


def _origin_key(path: Path, options: CarOptions) -> str:
    stat = path.stat()
    return f"{stat.st_size}:{stat.st_mtime_ns}:carpetas"


def _numbered_same_song(folder: Path, name: str, source: Path, used: set[Path], cache: _MetaCache | None = None) -> Path | None:
    """Encuentra una copia 'nombre (2).mp3' de la misma canción para devolverla al nombre correcto."""
    if not folder.is_dir():
        return None
    stem, suffix = Path(name).stem, Path(name).suffix
    number = 2
    while True:
        candidate = folder / f"{stem} ({number}){suffix}"
        if not candidate.exists():
            return None
        if candidate not in used and _same_car_song(candidate, source, cache):
            return candidate
        number += 1


def _same_song_target(folder: Path, name: str, source: Path, used: set[Path], cache: _MetaCache | None = None) -> Path | None:
    """Reutiliza la copia que ya está en la carpeta correcta, aunque haya cambiado el origen."""
    candidate = folder / name
    if candidate in used or not candidate.exists():
        return None
    if _same_car_song(candidate, source, cache):
        return candidate
    return None


def _existing_copy(folder: Path, name: str, origin: str, used: set[Path]) -> Path | None:
    stem, suffix = Path(name).stem, Path(name).suffix
    candidates = [folder / name]
    number = 2
    while (folder / f"{stem} ({number}){suffix}").exists():
        candidates.append(folder / f"{stem} ({number}){suffix}")
        number += 1
    for candidate in candidates:
        if candidate not in used and candidate.exists() and _same_origin(_origin_of(candidate), origin):
            return candidate
    return None


def _same_origin(saved: str, current: str) -> bool:
    """Compara tamaño y fecha. El modo de copia puede cambiar entre versiones."""
    if not saved or not current:
        return False
    return _origin_base(saved) == _origin_base(current)


def _origin_base(value: str) -> str:
    parts = value.split(":")
    if len(parts) >= 2:
        return f"{parts[0]}:{parts[1]}"
    return value


def _origin_of(target: Path) -> str:
    try:
        frames = ID3(target).getall(f"TXXX:{ORIGIN_DESC}")
    except Exception:
        return ""
    return str(frames[0].text[0]) if frames else ""


def _free_target(target: Path, used: set[Path]) -> Path:
    candidate, number = target, 2
    while candidate in used or candidate.exists():
        candidate = target.with_name(f"{target.stem} ({number}){target.suffix}")
        number += 1
    return candidate


def _make_writable(path: Path) -> None:
    """copy2 conserva el solo-lectura del original; la copia tiene que poder etiquetarse."""
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)


def _disk_full(exc: BaseException) -> bool:
    if isinstance(exc, OSError) and getattr(exc, "winerror", None) == 112:
        return True
    if isinstance(exc, OSError) and exc.errno == 28:
        return True
    text = str(exc).lower()
    return "espacio en disco" in text or "no space" in text or "disk full" in text


def _error_text(exc: BaseException) -> str:
    if _disk_full(exc):
        return "no hay espacio en el disco de destino"
    return str(exc)


def _remove_failed_copy(target: Path, origin: str) -> None:
    if not target.exists() or _same_origin(_origin_of(target), origin):
        return
    try:
        _make_writable(target)
        target.unlink()
    except OSError:
        pass


def _remove_if_empty(folder: Path) -> None:
    try:
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
    except OSError:
        pass


def _remove_empty_parents(folder: Path, destination: Path) -> None:
    current = folder
    try:
        destination_resolved = destination.resolve()
    except OSError:
        return
    while True:
        try:
            resolved = current.resolve()
        except OSError:
            return
        if resolved == destination_resolved or destination_resolved not in resolved.parents:
            return
        parent = current.parent
        _remove_if_empty(current)
        if current.exists():
            return
        current = parent


def _remove_empty_dirs(destination: Path) -> None:
    """Quita carpetas vacías que dejó una copia anterior, sin tocar archivos ajenos."""
    if not destination.is_dir():
        return
    folders: list[Path] = []
    for dirpath, dirnames, _filenames in os.walk(destination):
        skip = _skip_dir_names(destination)
        dirnames[:] = [
            name for name in dirnames
            if name.casefold() not in skip and not name.startswith(".")
        ]
        current = Path(dirpath)
        if current != destination:
            folders.append(current)
    folders.sort(key=lambda item: len(item.parts), reverse=True)
    for folder in folders:
        _remove_if_empty(folder)


def _remove_broken_copies(destination: Path, filename: str) -> None:
    """Saca de la copia del auto un archivo que no tiene audio reproducible."""
    if not destination.is_dir():
        return
    for target in destination.rglob(filename):
        if target.is_file() and audio_problem(target):
            folder = target.parent
            try:
                _make_writable(target)
                target.unlink()
            except OSError:
                pass
            _remove_if_empty(folder)


def _remove_stale_copies(destination: Path, filename: str, origin: str, kept_folders: set[Path]) -> None:
    """Quita la copia vieja que había quedado solo en la carpeta conjunta de la colaboración."""
    if not destination.is_dir():
        return
    kept = {path.resolve() for path in kept_folders}
    stem, suffix = Path(filename).stem, Path(filename).suffix
    for target in destination.rglob("*.mp3"):
        if target.resolve() in kept:
            continue
        name = target.name
        same_name = name == filename or (name.startswith(f"{stem} (") and name.endswith(f"){suffix}"))
        if same_name and _same_origin(_origin_of(target), origin):
            folder = target.parent
            try:
                _make_writable(target)
                target.unlink()
            except OSError:
                pass
            _remove_if_empty(folder)


def free_space(path: Path) -> int:
    return shutil.disk_usage(path).free


def verify_car_copy(
    source: Path,
    options: CarOptions,
    on_progress: Callable[[int, int, Path], None] | None = None,
) -> tuple[int, int]:
    """Cuántas canciones quedaron completas en el destino, y cuántas había que copiar."""
    files = find_mp3(source, recursive=True)
    if _inside(options.destination, source):
        files = [path for path in files if not _inside(path, options.destination)]
    cache = _MetaCache()
    cache.remember_artists(files)
    chosen, _skipped = _unique_songs(files, cache, on_progress)
    complete = 0
    used: set[Path] = set()
    playable = [path for path in chosen if not cache.problem(path)]
    for path in playable:
        info, _credit = cache.credit(path)
        origin = _origin_key(path, options)
        target_path = _car_target(source, path, options.destination, cache)
        target = target_path if target_path.exists() and _same_car_song(target_path, path, cache) else None
        if target is None:
            target = _existing_copy(target_path.parent, target_path.name, origin, used)
        if target is not None and target.name == target_path.name and _copy_is_correct(target, info, target_path, cache):
            used.add(target)
            complete += 1
    used_resolved = {item.resolve() for item in used}
    kept_keys = _song_keys(list(used), cache)
    extras = 0
    if options.destination.is_dir():
        for path in _music_mp3(options.destination):
            if path.resolve() in used_resolved:
                continue
            if _file_song_key(path, cache) in kept_keys:
                extras += 1
    if extras:
        complete = max(0, complete - extras)
    layout_problems = car_layout_problems(source, options, cache)
    if layout_problems:
        complete = 0
    return complete, len(playable)


def bytes_pending(
    source: Path,
    options: CarOptions,
    on_progress: Callable[[int, int, Path], None] | None = None,
) -> int:
    """Espacio que falta copiar. Lo que ya está en el destino no se vuelve a contar."""
    files = find_mp3(source, recursive=True)
    if _inside(options.destination, source):
        files = [path for path in files if not _inside(path, options.destination)]
    cache = _MetaCache()
    cache.remember_artists(files)
    chosen, _skipped = _unique_songs(files, cache, on_progress)
    pending = 0
    used: set[Path] = set()
    for path in chosen:
        if cache.problem(path):
            continue
        info, _credit = cache.credit(path)
        origin = _origin_key(path, options)
        target_path = _car_target(source, path, options.destination, cache)
        target = _existing_copy(target_path.parent, target_path.name, origin, used)
        if target is None:
            target = _same_song_target(target_path.parent, target_path.name, path, used, cache)
        if target is not None and _copy_is_correct(target, info, target_path, cache):
            used.add(target)
            continue
        pending += path.stat().st_size
    return pending


def _music_mp3(root: Path):
    """Recorre solo la música. La papelera y las carpetas del sistema no se tocan."""
    if not root.is_dir():
        return
    skip = _skip_dir_names(root)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            name for name in dirnames
            if name.casefold() not in skip and not name.startswith(".")
        ]
        for name in filenames:
            if name.lower().endswith(".mp3"):
                yield Path(dirpath) / name


def _file_song_key(path: Path, cache: _MetaCache) -> str:
    info, credit = cache.credit(path)
    if not info.artist and credit:
        info.artist = credit
    return song_key(info) or _song_identity(path, cache)


def _song_keys(paths: list[Path], cache: _MetaCache) -> set[str]:
    return {_file_song_key(path, cache) for path in paths}


def _inside(path: Path, folder: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
        return True
    except ValueError:
        return False


def _looks_like_drive_root(path: Path) -> bool:
    try:
        if path.anchor and path == Path(path.anchor):
            return True
    except (OSError, ValueError):
        pass
    text = str(path).rstrip("\\/")
    return len(text) == 2 and text[1] == ":"


def _is_drive_root(path: Path) -> bool:
    if _looks_like_drive_root(path):
        return True
    try:
        resolved = path.resolve()
    except OSError:
        return False
    return _looks_like_drive_root(resolved)


def _keep_on_drive_root(path: Path) -> bool:
    name = path.name.casefold()
    if path.is_dir() or _is_link_or_junction(path):
        return name in DRIVE_ROOT_KEEP_DIRS
    return name in DRIVE_ROOT_KEEP_FILES


def _songs_to_clear(destination: Path) -> list[Path]:
    if not destination.is_dir():
        return []
    songs: list[Path] = []
    drive_root = _is_drive_root(destination)
    for dirpath, dirnames, filenames in os.walk(destination):
        current = Path(dirpath)
        dirnames[:] = [
            name for name in dirnames
            if not _is_link_or_junction(current / name)
            and (not drive_root or name.casefold() not in DRIVE_ROOT_KEEP_DIRS)
        ]
        for name in filenames:
            if name.lower().endswith(".mp3"):
                songs.append(current / name)
    return songs


def _clear_normal_folder(
    destination: Path,
    failures: list[str],
    on_activity: Callable[[str], None] | None,
) -> None:
    children = list(destination.iterdir())
    total = len(children)
    for index, child in enumerate(children, start=1):
        if on_activity and (index == 1 or index == total or index % 20 == 0):
            on_activity(f"Vaciando el destino: {index} de {total} · {child.name}")
        _delete_entry(child, failures)


def _clear_drive_root(
    destination: Path,
    failures: list[str],
    on_activity: Callable[[str], None] | None,
) -> None:
    children = [child for child in destination.iterdir() if not _keep_on_drive_root(child)]
    total = len(children)
    for index, child in enumerate(children, start=1):
        if on_activity and (index == 1 or index == total or index % 20 == 0):
            on_activity(f"Vaciando el destino: {index} de {total} · {child.name}")
        if _is_link_or_junction(child):
            continue
        if child.is_file():
            if child.suffix.lower() == ".mp3":
                _delete_entry(child, failures)
            continue
        if child.is_dir():
            if _folder_has_mp3(child):
                _delete_entry(child, failures)
            else:
                _delete_music_in_folder(child, failures)
                _remove_empty_dirs(child)
                _remove_if_empty(child)
    _purge_recycle_car_leftovers(destination, failures, on_activity)
    _remove_empty_dirs(destination)


def _delete_music_in_folder(folder: Path, failures: list[str]) -> None:
    for dirpath, dirnames, filenames in os.walk(folder):
        current = Path(dirpath)
        dirnames[:] = [
            name for name in dirnames
            if name.casefold() not in DRIVE_ROOT_KEEP_DIRS and not _is_link_or_junction(current / name)
        ]
        for name in filenames:
            if name.lower().endswith(".mp3"):
                _delete_entry(current / name, failures)


def _delete_entry(path: Path, failures: list[str]) -> None:
    try:
        if _is_link_or_junction(path):
            if path.is_dir() and not path.is_symlink():
                os.rmdir(path)
            else:
                path.unlink()
            return
        if path.is_file():
            _make_writable(path)
            path.unlink()
            return
        if path.is_dir():
            for child in list(path.iterdir()):
                _delete_entry(child, failures)
            path.rmdir()
    except OSError as exc:
        failures.append(f"no se pudo borrar {path.name}: {exc}")


def _is_link_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
        return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    except OSError:
        return False


def _skip_dir_names(root: Path) -> set[str]:
    if _is_drive_root(root):
        return DRIVE_ROOT_KEEP_DIRS
    return SKIP_DIRS


def _recycle_dir(destination: Path) -> Path | None:
    if not destination.is_dir():
        return None
    try:
        children = list(destination.iterdir())
    except OSError:
        return None
    for child in children:
        if child.name.casefold() == "$recycle.bin" and child.is_dir():
            return child
    return None


def _recycle_mp3(destination: Path) -> list[Path]:
    """Canciones que el Tesla todavía lee dentro de la papelera del USB."""
    recycle = _recycle_dir(destination)
    if recycle is None or not _is_drive_root(destination):
        return []
    songs: list[Path] = []
    for dirpath, _dirnames, filenames in os.walk(recycle):
        current = Path(dirpath)
        for name in filenames:
            if name.lower().endswith(".mp3"):
                songs.append(current / name)
    return songs


def _purge_recycle_car_leftovers(
    destination: Path,
    failures: list[str],
    on_activity: Callable[[str], None] | None,
) -> None:
    """Saca de la papelera del USB las copias viejas. El Tesla indexa esa carpeta oculta."""
    recycle = _recycle_dir(destination)
    if recycle is None:
        return
    if on_activity:
        on_activity("Quitando de la papelera del USB las canciones de la copia anterior.")
    try:
        children = list(recycle.iterdir())
    except OSError as exc:
        failures.append(f"no se pudo revisar la papelera del USB: {exc}")
        return
    for child in children:
        if child.name.casefold() == "desktop.ini":
            continue
        _delete_entry(child, failures)


def _folder_has_mp3(folder: Path) -> bool:
    if not folder.is_dir():
        return False
    for dirpath, dirnames, filenames in os.walk(folder):
        current = Path(dirpath)
        dirnames[:] = [
            name for name in dirnames
            if name.casefold() not in DRIVE_ROOT_KEEP_DIRS
            and not name.startswith(".")
            and not _is_link_or_junction(current / name)
        ]
        if any(name.lower().endswith(".mp3") for name in filenames):
            return True
    return False


def _leftover_copy_folders(destination: Path) -> list[Path]:
    """Carpetas de una copia anterior que el vaciado de la raíz no debe dejar."""
    if not destination.is_dir() or not _is_drive_root(destination):
        return []
    leftovers: list[Path] = []
    try:
        children = list(destination.iterdir())
    except OSError:
        return []
    for child in children:
        if _keep_on_drive_root(child) or _is_link_or_junction(child):
            continue
        if child.is_dir() and (_folder_has_mp3(child) or _is_empty_dir(child)):
            leftovers.append(child)
    return leftovers


def _is_empty_dir(folder: Path) -> bool:
    try:
        return folder.is_dir() and not any(folder.iterdir())
    except OSError:
        return False


def _expected_car_layout(
    source: Path,
    options: CarOptions,
    cache: _MetaCache | None = None,
) -> tuple[set[Path], set[Path]]:
    cache = cache or _MetaCache()
    files = find_mp3(source, recursive=True)
    if _inside(options.destination, source):
        files = [path for path in files if not _inside(path, options.destination)]
    if not cache.artist_keys:
        cache.remember_artists(files)
    chosen, _skipped = _unique_songs(files, cache)
    expected_files: set[Path] = set()
    expected_dirs: set[Path] = set()
    destination = options.destination
    try:
        dest_resolved = destination.resolve()
    except OSError:
        dest_resolved = destination
    expected_dirs.add(dest_resolved)
    for path in chosen:
        if cache.problem(path):
            continue
        target = _car_target(source, path, destination, cache)
        try:
            expected_files.add(target.resolve())
        except OSError:
            expected_files.add(target)
        parent = target.parent
        while True:
            try:
                resolved = parent.resolve()
            except OSError:
                resolved = parent
            expected_dirs.add(resolved)
            if resolved == dest_resolved or dest_resolved not in resolved.parents:
                break
            parent = parent.parent
    return expected_files, expected_dirs


def car_layout_problems(
    source: Path,
    options: CarOptions,
    cache: _MetaCache | None = None,
) -> list[str]:
    """Falla si queda una carpeta extra del cantante o una canción repetida."""
    destination = options.destination
    if not destination.is_dir():
        return ["la carpeta destino no existe"]
    cache = cache or _MetaCache()
    expected_files, expected_dirs = _expected_car_layout(source, options, cache)
    problems: list[str] = []
    seen_keys: dict[str, Path] = {}
    skip = _skip_dir_names(destination)
    for path in _music_mp3(destination):
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved not in expected_files:
            problems.append(
                "quedó una canción fuera de Destino/CarpetaOrigen/Cantante/Artista - Titulo.mp3"
            )
        key = _file_song_key(path, cache)
        if key and key in seen_keys and seen_keys[key] != resolved:
            problems.append(f"canción repetida: {path.name}")
        elif key:
            seen_keys[key] = resolved
    for dirpath, dirnames, _filenames in os.walk(destination):
        current = Path(dirpath)
        dirnames[:] = [
            name for name in dirnames
            if name.casefold() not in skip and not name.startswith(".")
        ]
        if current == destination:
            continue
        try:
            resolved = current.resolve()
        except OSError:
            resolved = current
        if resolved not in expected_dirs:
            problems.append(f"quedó una subcarpeta extra del cantante u otra carpeta vieja: {current.name}")
    unique: list[str] = []
    for item in problems:
        if item not in unique:
            unique.append(item)
    return unique


def _purge_unexpected_car_layout(
    source: Path,
    options: CarOptions,
    cache: _MetaCache | None = None,
) -> None:
    """Quita copias repetidas y carpetas viejas del cantante que no corresponden."""
    destination = options.destination
    if not destination.is_dir():
        return
    cache = cache or _MetaCache()
    expected_files, expected_dirs = _expected_car_layout(source, options, cache)
    skip = _skip_dir_names(destination)
    for path in list(_music_mp3(destination)):
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved in expected_files:
            continue
        folder = path.parent
        try:
            _make_writable(path)
            path.unlink()
        except OSError:
            pass
        _remove_empty_parents(folder, destination)
    folders: list[Path] = []
    for dirpath, dirnames, _filenames in os.walk(destination):
        current = Path(dirpath)
        dirnames[:] = [
            name for name in dirnames
            if name.casefold() not in skip and not name.startswith(".")
        ]
        if current != destination:
            folders.append(current)
    folders.sort(key=lambda item: len(item.parts), reverse=True)
    for folder in folders:
        try:
            resolved = folder.resolve()
        except OSError:
            resolved = folder
        if resolved in expected_dirs:
            continue
        _remove_empty_dirs(folder)
        _remove_if_empty(folder)
