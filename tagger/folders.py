"""Normaliza los nombres de las carpetas de la biblioteca y de la copia al auto."""
from __future__ import annotations

import re
from pathlib import Path

from .backup import BACKUP_DIR, OLD_BACKUP_DIR, rewrite_prefix
from .duplicates import FALLBACK_TRASH
from .filenames import parse_filename, sanitize_filename
from .id3_io import read_tags
from .lookup import merge_info
from .models import is_placeholder
from .normalize import canonical_artist, canonical_name

SHORT_NAME = re.compile(r"^[A-Z0-9]{1,6}~\d+$", re.IGNORECASE)
RESERVED = {BACKUP_DIR, OLD_BACKUP_DIR, FALLBACK_TRASH, ".thumbnails"}
SKIP_DIRS = {"$recycle.bin", "system volume information"}
DRIVE_ROOT_SKIP_DIRS = SKIP_DIRS | {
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


def canonical_folder_name(name: str) -> str:
    """Misma regla que cantantes y títulos, y un nombre válido para Windows."""
    cleaned = canonical_artist(name) or canonical_name(name)
    return sanitize_filename(cleaned) if cleaned else sanitize_filename(name)


def normalize_library_folders(folder: Path, recursive: bool = True, reviews: dict | None = None) -> int:
    """Renombra las carpetas. Devuelve cuántas quedaron con otro nombre."""
    changed = 0
    for path in _folders(folder, recursive):
        new_name = _desired_name(path)
        if not new_name or new_name == path.name:
            continue
        old_key = _relative(folder, path)
        target = path.with_name(new_name)
        try:
            _place_folder(path, target)
        except OSError:
            continue
        new_key = _relative(folder, target if target.exists() else path.with_name(new_name))
        if old_key and new_key and old_key != new_key:
            if reviews is not None:
                _rewrite_map(reviews, old_key, new_key)
            rewrite_prefix(folder, old_key, new_key)
            changed += 1
        elif path.name != new_name:
            changed += 1
    return changed


def normalize_car_folders(destination: Path) -> None:
    """Deja las carpetas del destino con el mismo criterio de nombres."""
    if not destination.is_dir():
        return
    skip = _skip_names_for(destination)
    for path in _folders(destination, recursive=True, skip=skip):
        new_name = canonical_folder_name(path.name)
        if new_name and new_name != path.name:
            try:
                _place_folder(path, path.with_name(new_name))
            except OSError:
                continue


def folder_problems(folder: Path, recursive: bool = True) -> list[str]:
    problems = []
    for path in _folders(folder, recursive):
        expected = _desired_name(path)
        if expected and path.name != expected:
            problems.append(f"la carpeta '{path.name}' debía llamarse '{expected}'")
    return problems


def normalized_relative(relative: Path) -> Path:
    parts = [canonical_folder_name(part) for part in relative.parts if part not in ("", ".")]
    return Path(*parts) if parts else Path()


def _desired_name(path: Path) -> str:
    if SHORT_NAME.match(path.name):
        artist = _shared_artist(path)
        if artist:
            return canonical_folder_name(artist)
    return canonical_folder_name(path.name)


def _shared_artist(folder: Path) -> str:
    artists: set[str] = set()
    display = ""
    for path in folder.glob("*.mp3"):
        info = read_tags(path)
        if not info.artist:
            info = merge_info(info, parse_filename(path))
        artist = canonical_artist(info.artist)
        if not artist or is_placeholder(artist):
            return ""
        artists.add(artist.casefold())
        display = artist
        if len(artists) > 1:
            return ""
    return display if len(artists) == 1 else ""


def _skip_names_for(root: Path) -> set[str]:
    try:
        resolved = root.resolve()
    except OSError:
        resolved = root
    if resolved.anchor and resolved == Path(resolved.anchor):
        return DRIVE_ROOT_SKIP_DIRS
    text = str(root).rstrip("\\/")
    if len(text) == 2 and text[1] == ":":
        return DRIVE_ROOT_SKIP_DIRS
    return SKIP_DIRS


def _folders(root: Path, recursive: bool, skip: set[str] | None = None) -> list[Path]:
    if not root.is_dir():
        return []
    skip = skip if skip is not None else SKIP_DIRS
    found: list[Path] = []
    iterator = root.rglob("*") if recursive else root.iterdir()
    for path in iterator:
        if not path.is_dir():
            continue
        if any(
            part in RESERVED
            or part.startswith(".")
            or part.startswith("_")
            or part.casefold() in skip
            for part in path.relative_to(root).parts
        ):
            continue
        found.append(path)
    found.sort(key=lambda item: len(item.parts), reverse=True)
    return found


def _place_folder(source: Path, target: Path) -> None:
    if source.name == target.name:
        return
    if target.exists() and source.resolve() != target.resolve():
        _merge_folder(source, target)
        return
    if source.name.casefold() == target.name.casefold():
        temporary = source.with_name(source.name + ".__carpeta__")
        source.rename(temporary)
        temporary.rename(target)
        return
    source.rename(target)


def _merge_folder(source: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for child in list(source.iterdir()):
        destination = target / child.name
        if child.is_dir():
            if destination.exists():
                _merge_folder(child, destination)
            else:
                child.rename(destination)
            continue
        if destination.exists():
            destination = _free_file(destination)
        child.rename(destination)
    source.rmdir()


def _free_file(path: Path) -> Path:
    number = 2
    candidate = path.with_name(f"{path.stem} ({number}){path.suffix}")
    while candidate.exists():
        number += 1
        candidate = path.with_name(f"{path.stem} ({number}){path.suffix}")
    return candidate


def _relative(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.name


def _rewrite_map(records: dict, old_prefix: str, new_prefix: str) -> None:
    for key in list(records):
        if key == old_prefix or key.startswith(old_prefix + "/"):
            records[new_prefix + key[len(old_prefix):]] = records.pop(key)
