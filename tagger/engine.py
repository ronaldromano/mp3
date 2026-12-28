from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable

from . import estado
from .backup import BACKUP_DIR, OLD_BACKUP_DIR, remember_current, restore_original, save_original
from .duplicates import FALLBACK_TRASH, CleanupResult, DuplicateGroup, discard_inferior_copies, find_duplicates, repeated_labels
from .filenames import build_filename, clean_text, filename_text, parse_filename, sanitize_filename
from .folders import folder_problems, normalize_library_folders
from .id3_io import audio_duration, audio_problem, read_tags, write_tags
from .lookup import Match, MetadataLookup, apply_catalog, is_noisy_text, is_sure_match, merge_info, strip_redundant_artist
from .models import PlannedChange, TrackInfo, bad_identity, dirty_song_name, is_placeholder
from .normalize import artist_key, canonical_name


class Status(str, Enum):
    FIXED = "corregido"
    UPDATED = "actualizado"
    PENDING = "pendiente"
    SKIPPED = "omitido"
    UNCHANGED = "sin cambios"
    ERROR = "error"


@dataclass
class Options:
    recursive: bool = True
    use_internet: bool = True
    rename: bool = True
    simulate: bool = False


@dataclass
class FileResult:
    index: int
    total: int
    path: Path
    status: Status
    message: str
    final_path: Path | None = None
    change: PlannedChange | None = None
    match: Match | None = None
    missing: list[str] = field(default_factory=list)
    warning: str = ""
    saved: TrackInfo | None = None
    original: TrackInfo | None = None


@dataclass
class Summary:
    counts: dict[Status, int]
    network_errors: int
    stopped: bool
    simulate: bool
    duplicates: list[DuplicateGroup]
    cleanup: CleanupResult | None = None
    verification: list[str] = field(default_factory=list)


def find_mp3(folder: Path, recursive: bool) -> list[Path]:
    pattern = "**/*" if recursive else "*"
    return sorted(
        path
        for path in folder.glob(pattern)
        if path.is_file()
        and path.suffix.lower() == ".mp3"
        and FALLBACK_TRASH not in path.parts
        and BACKUP_DIR not in path.parts
        and OLD_BACKUP_DIR not in path.parts
    )


def process_folder(
    folder: Path,
    options: Options,
    on_start: Callable[[int], None],
    on_file: Callable[[int, int, Path], None],
    on_result: Callable[[FileResult], None],
    stop: threading.Event | None = None,
    on_quality: Callable[[int, int, Path], None] | None = None,
    on_stage: Callable[..., None] | None = None,
    on_tags_done: Callable[[], None] | None = None,
    on_activity: Callable[[str], None] | None = None,
) -> Summary:
    def activity(text: str) -> None:
        if on_activity:
            on_activity(text)

    reviews = {} if options.simulate else estado.load_reviews(folder)
    if not options.simulate:
        activity("Normalizando nombres de carpetas.")
        normalize_library_folders(folder, recursive=True, reviews=reviews)
        estado.save(folder, estado.load(folder), reviews)
    files = find_mp3(folder, options.recursive)
    activity(f"Se encontraron {len(files)} archivos MP3. Empieza la revisión.")
    on_start(len(files))
    lookup = MetadataLookup() if options.use_internet else None
    artist_names = _artist_canon(files)
    counts = {status: 0 for status in Status}
    pending: dict[str, list[str]] = {}
    stopped = False

    for index, path in enumerate(files, start=1):
        if stop is not None and stop.is_set():
            stopped = True
            break
        on_file(index, len(files), path)
        key = estado.relative_key(folder, path)
        stored_now = read_tags(path, normalize=False)
        reason = "" if options.simulate else estado.skip_reason(reviews.get(key), estado.fingerprint(path))
        if reason and (
            bad_identity(path.name, stored_now.title, stored_now.artist)
            or dirty_song_name(stored_now.title, stored_now.artist)
        ):
            reason = ""
        if reason:
            stored = read_tags(path, normalize=False)
            result = FileResult(
                index=index,
                total=len(files),
                path=path,
                status=Status.SKIPPED,
                message=reason,
                final_path=path,
                change=_unchanged(path, stored),
                saved=stored,
                original=stored,
            )
        else:
            result = _process_file(folder, index, len(files), path, options, lookup, on_stage, artist_names)
        counts[result.status] += 1
        final_path = result.final_path or path
        final_key = estado.relative_key(folder, final_path)
        if result.status in (Status.PENDING, Status.ERROR) or result.missing:
            pending[final_key] = result.missing or ["verificación"]
        if not options.simulate and (result.status != Status.SKIPPED or key not in reviews):
            seguro = _review_is_sure(result, options)
            review_status = estado.REVIEW_OK if seguro else (
                estado.REVIEW_ERROR if result.status == Status.ERROR else estado.REVIEW_PENDING
            )
            if final_key != key:
                reviews.pop(key, None)
            reviews[final_key] = estado.make_record(final_path, review_status, seguro, result.missing)
        elif not options.simulate and result.status == Status.SKIPPED and key in reviews:
            pending_missing = reviews[key].get("faltan") or []
            if reviews[key].get("estado") == estado.REVIEW_PENDING:
                pending[key] = list(pending_missing) or ["verificación"]
        on_result(result)

    if not options.simulate:
        estado.save(folder, pending, reviews)
    if on_tags_done:
        on_tags_done()
    if not stopped:
        activity("Buscando canciones repetidas y comparando su calidad de sonido.")
    duplicates = [] if stopped else scan_duplicates(
        folder, options.recursive, on_quality, stop, on_activity=on_activity,
    )
    cleanup = None
    if duplicates and not stopped:
        activity(f"Se encontraron {len(duplicates)} canciones repetidas. Se conserva la mejor copia.")
        cleanup = discard_inferior_copies(duplicates, simulate=options.simulate)
    if not stopped and not options.simulate and options.rename:
        activity("Revisando los nombres de los archivos que se conservaron.")
        _rename_kept_files(folder, options.recursive, reviews, pending)
        estado.save(folder, pending, reviews)
    if not stopped and not options.simulate:
        activity("Comprobando que los tags y los nombres quedaron aplicados.")
    verification = [] if stopped or options.simulate else verify_library(
        folder, options.recursive, rename=options.rename, on_activity=on_activity,
    )
    return Summary(
        counts=counts,
        network_errors=lookup.network_errors if lookup else 0,
        stopped=stopped,
        simulate=options.simulate,
        duplicates=duplicates,
        cleanup=cleanup,
        verification=verification,
    )


def scan_duplicates(
    folder: Path,
    recursive: bool,
    on_quality: Callable[[int, int, Path], None] | None = None,
    stop: threading.Event | None = None,
    on_activity: Callable[[str], None] | None = None,
) -> list[DuplicateGroup]:
    entries: list[tuple[Path, TrackInfo]] = []
    files = find_mp3(folder, recursive)
    for index, path in enumerate(files, start=1):
        if stop is not None and stop.is_set():
            break
        if on_activity and (index == 1 or index == len(files) or index % 25 == 0):
            on_activity(f"Leyendo datos para buscar repetidas: {index} de {len(files)}")
        tags = read_tags(path)
        if not tags.artist or not tags.title:
            tags = merge_info(tags, parse_filename(path))
        entries.append((path, tags))
    return find_duplicates(entries, on_quality, stop)


def _process_file(
    folder: Path,
    index: int,
    total: int,
    path: Path,
    options: Options,
    lookup: MetadataLookup | None,
    on_stage: Callable[..., None] | None = None,
    artist_names: dict[str, str] | None = None,
) -> FileResult:
    def result(status: Status, message: str, **extra) -> FileResult:
        extra.setdefault("original", stored)
        return FileResult(index=index, total=total, path=path, status=status, message=message, **extra)

    def stage(name: str, before: TrackInfo, during: TrackInfo | None, after: TrackInfo | None, filename: str, note: str) -> None:
        if on_stage:
            on_stage(name, path, before, during, after, filename, note)

    current = read_tags(path)
    stored = read_tags(path, normalize=False)
    stage("antes", stored, None, None, path.name, "Leyendo los datos actuales")
    problem = audio_problem(path)
    if problem:
        stage("despues", stored, stored, stored, path.name, problem)
        return result(Status.ERROR, problem, final_path=path, saved=stored)
    if stored.source in {"error de lectura"}:
        stage("despues", stored, stored, stored, path.name, "No se pudieron leer los tags")
        return result(Status.ERROR, "No se pudieron leer los tags", final_path=path, saved=stored)
    from_name = parse_filename(path)
    if bad_identity(path.name, stored.title, stored.artist):
        current.title = ""
        current.artist = ""
        current.album_artist = ""
    if _is_done(current, stored, path, rename=options.rename, require_verified=lookup is not None):
        stage("despues", stored, stored, stored, path.name, "Sin cambios: ya estaba correcto")
        return result(Status.SKIPPED, "Ya estaba correcto y verificado", final_path=path, change=_unchanged(path, stored), saved=stored)

    if lookup:
        local = current.cleaned()
    else:
        local = strip_redundant_artist(merge_info(current, from_name))
    warning = _conflict(current, from_name)
    stage("durante", stored, local, None, path.name, "Reconociendo la pista por el audio" if lookup else "Preparando los cambios")
    duration = audio_duration(path)
    match = lookup.search(current, from_name, filename_text(path), duration, path) if lookup else None
    if match and not is_sure_match(match, current, from_name, duration):
        match = None
    if lookup and not match:
        local = stored.cleaned()
    change = _plan_change(path, stored, local, match, options.rename, artist_names)
    if lookup and not match and options.rename and not _usable_song_name(change.proposed, path.name):
        change.new_filename = _normalized_download_name(path)
    stage(
        "durante",
        stored,
        change.proposed,
        None,
        change.new_filename,
        "Datos encontrados, aplicando cambios" if match else "Sin coincidencia segura, aplicando solo datos locales",
    )
    updated = _updated_labels(change)
    missing = change.proposed.missing_fields()
    needs_marker = bool(match) and not current.verified
    extra = {"change": change, "match": match, "missing": missing, "warning": warning}
    unverified = bool(lookup) and not match
    needs_local_save = bool(_verify_tags(path, change))

    if not updated and not needs_marker and not needs_local_save:
        disk = read_tags(path, normalize=False)
        stage("despues", stored, change.proposed, disk, path.name, "No hubo nada que guardar")
        if unverified:
            return result(
                Status.PENDING,
                "Sin coincidencia en internet. Los datos locales ya estaban normalizados",
                final_path=path,
                saved=disk,
                **extra,
            )
        if missing:
            return result(Status.UNCHANGED, f"Sin datos para: {', '.join(missing)}", final_path=path, saved=disk, **extra)
        return result(Status.UNCHANGED, "Los datos ya estaban bien", final_path=path, saved=disk, **extra)
    if needs_local_save and not updated:
        updated = ["datos locales normalizados"]

    prefix = "Se cambiaría" if options.simulate else "Cambiado"
    detail = f"{prefix}: {', '.join(updated) or 'marca de verificación'}"
    saved = None
    if options.simulate:
        final_path = path.with_name(change.new_filename)
        stage("despues", stored, change.proposed, change.proposed, change.new_filename, "Modo prueba: estos cambios no se guardarían")
    else:
        try:
            save_original(folder, path)
            final_path = _apply_change(change, lookup, match)
        except OSError as exc:
            stage("despues", stored, change.proposed, stored, path.name, f"No se pudo guardar: {exc}")
            return result(Status.ERROR, f"No se pudo guardar: {exc}", **extra)
        saved = read_tags(final_path, normalize=False)
        stage("despues", stored, change.proposed, saved, final_path.name, "Guardado y vuelto a leer del archivo")
        problems = _verify_saved(final_path, change, require_identity=bool(match))
        audio_after = audio_problem(final_path)
        if audio_after:
            problems.append(audio_after)
        if problems:
            restore_original(folder, path, final_path)
            restored = read_tags(path, normalize=False) if path.exists() else stored
            stage("despues", stored, change.proposed, restored, path.name, "Se recuperó la copia original porque la comprobación falló")
            return result(
                Status.ERROR,
                "La comprobación falló y se recuperó el original: " + "; ".join(problems),
                final_path=path,
                saved=restored,
                **extra,
            )
        remember_current(folder, path, final_path)
        if change.will_rename and final_path == path:
            warning = "No se renombró: ya existe otro archivo con ese nombre (posible duplicado)"
            change.new_filename = path.name
            updated = [label for label in updated if label != "nombre de archivo"]
            detail = f"{prefix}: {', '.join(updated) or 'marca de verificación'}"

    extra["warning"] = warning
    if unverified:
        saved_now = saved if saved is not None else change.proposed
        note = "No se reconoció la pista por el audio; se normalizaron los datos locales"
        return result(
            Status.PENDING,
            f"{detail}. {note}" if updated or needs_local_save else note,
            final_path=final_path,
            saved=saved_now,
            **extra,
        )
    status = Status.FIXED if match else Status.UPDATED
    return result(status, detail, final_path=final_path, saved=saved, **extra)


def _artist_canon(files: list[Path]) -> dict[str, str]:
    """Una sola escritura por cantante, aunque en los archivos cambien las mayúsculas."""
    chosen: dict[str, str] = {}
    for path in files:
        info = read_tags(path)
        for name in (info.artist, info.album_artist):
            key = artist_key(name)
            if key and key not in chosen:
                chosen[key] = canonical_name(name)
    return chosen


def _unify_artist(info: TrackInfo, artist_names: dict[str, str]) -> TrackInfo:
    data = info.cleaned()
    artist = artist_names.get(artist_key(data.artist), data.artist)
    album_artist = artist_names.get(artist_key(data.album_artist), data.album_artist)
    data.artist = artist
    data.album_artist = album_artist or artist
    return data


def _review_is_sure(result: FileResult, options: Options) -> bool:
    """Un archivo solo queda como completo si la canción quedó confirmada."""
    if result.status == Status.ERROR:
        return False
    if result.status == Status.FIXED and result.match:
        return True
    saved = result.saved
    if result.status == Status.SKIPPED and saved and saved.verified:
        return True
    if not options.use_internet and result.status in (Status.UPDATED, Status.UNCHANGED, Status.SKIPPED):
        return not result.missing
    return False


def _unchanged(path: Path, current: TrackInfo) -> PlannedChange:
    return PlannedChange(path=path, current=current, proposed=current, new_filename=path.name)


def _is_done(current: TrackInfo, stored: TrackInfo, path: Path, rename: bool, require_verified: bool) -> bool:
    data = current.cleaned()
    raw = stored.cleaned()
    if (stored.title, stored.artist, stored.album, stored.album_artist, stored.genre) != (
        raw.title, raw.artist, raw.album, raw.album_artist, raw.genre
    ):
        return False
    if not data.is_complete() or is_noisy_text(data.title) or is_placeholder(stored.title):
        return False
    if bad_identity(path.name, stored.title, stored.artist) or dirty_song_name(stored.title, stored.artist):
        return False
    if data.artist and not data.album_artist:
        return False
    if require_verified and not data.verified:
        return False
    if not rename:
        return True
    return build_filename(data, path) == path.name


def _conflict(current: TrackInfo, from_name: TrackInfo) -> str:
    tags, name = current.cleaned(), from_name.cleaned()
    if tags.title and tags.artist and name.title and name.artist:
        if tags.title.casefold() != name.title.casefold() or tags.artist.casefold() != name.artist.casefold():
            return f"Los tags decían '{tags.artist} - {tags.title}' y el nombre '{name.artist} - {name.title}'"
    return ""


def _plan_change(
    path: Path,
    current: TrackInfo,
    local: TrackInfo,
    match: Match | None,
    rename: bool,
    artist_names: dict[str, str] | None = None,
) -> PlannedChange:
    proposed = apply_catalog(local, match.info) if match else local
    proposed = strip_redundant_artist(proposed).cleaned()
    if match:
        # Con identificación segura manda el artistName del catálogo, ya normalizado en mayúsculas.
        catalog_artist = canonical_name(match.info.artist) or proposed.artist
        proposed.artist = catalog_artist
        proposed.album_artist = canonical_name(match.info.album_artist) or catalog_artist
    else:
        proposed = _unify_artist(proposed, artist_names or {})
    if not proposed.album_artist and proposed.artist:
        proposed.album_artist = proposed.artist
    if rename and proposed.title and not is_noisy_text(proposed.title) and not is_placeholder(proposed.title):
        new_name = build_filename(proposed, path)
    else:
        new_name = path.name
    return PlannedChange(path=path, current=current, proposed=proposed, new_filename=new_name, lookup_used=bool(match))


def _apply_change(change: PlannedChange, lookup: MetadataLookup | None, match: Match | None) -> Path:
    cover = None
    if lookup and match and change.proposed.cover_url:
        cover = lookup.download_cover(change.proposed.cover_url)
    write_tags(change.path, change.proposed, cover, verified_by=match.info.source if match else "")
    if not change.will_rename:
        return change.path

    target = change.path.with_name(change.new_filename)
    if target.exists() and not os.path.samefile(target, change.path):
        return change.path
    if target.exists():
        temporary = change.path.with_name(f"{change.path.stem}.__renombrando__{change.path.suffix}")
        change.path.rename(temporary)
        temporary.rename(target)
    else:
        change.path.rename(target)
    return target


def _usable_song_name(info: TrackInfo, path_name: str) -> bool:
    data = info.cleaned()
    if not data.artist or not data.title or is_placeholder(data.title) or is_noisy_text(data.title):
        return False
    return not (bad_identity(path_name, data.title, data.artist) or dirty_song_name(data.title, data.artist))


def _normalized_download_name(path: Path) -> str:
    stem = clean_text(path.stem) or path.stem
    return f"{sanitize_filename(stem)}{path.suffix.lower()}"


def _verify_tags(saved: Path, change: PlannedChange, require_identity: bool = True) -> list[str]:
    if not saved.exists():
        return [f"el archivo {saved.name} no existe después de guardar"]
    problems: list[str] = []
    written = read_tags(saved, normalize=False)
    proposed = change.proposed.cleaned()
    for label, expected, actual in (
        ("título", proposed.title, written.title),
        ("artista", proposed.artist, written.artist),
        ("álbum", proposed.album, written.album),
        ("artista del álbum", proposed.album_artist or proposed.artist, written.album_artist),
        ("género", proposed.genre, written.genre),
        ("año", proposed.year, written.year),
    ):
        if expected and actual != expected:
            problems.append(f"{label}: se esperaba '{expected}' y quedó '{actual or '(vacío)'}'")
    cleaned_written = written.cleaned()
    for label, raw_value, clean_value in (
        ("título", written.title, cleaned_written.title),
        ("artista", written.artist, cleaned_written.artist),
        ("álbum", written.album, cleaned_written.album),
        ("género", written.genre, cleaned_written.genre),
    ):
        if raw_value and clean_value and raw_value != clean_value:
            problems.append(f"{label}: quedó sin normalizar ('{raw_value}')")
        if raw_value and is_placeholder(raw_value):
            problems.append(f"{label}: quedó un dato de relleno ('{raw_value}')")
    identity = bad_identity(saved.name, written.title, written.artist)
    if require_identity and identity:
        problems.append(identity)
    return problems


def _verify_saved(saved: Path, change: PlannedChange, require_identity: bool = True) -> list[str]:
    problems = _verify_tags(saved, change, require_identity=require_identity)
    actual_name = _exact_filename(saved)
    rename_blocked = (
        change.will_rename
        and actual_name != change.new_filename
        and saved.with_name(change.new_filename).exists()
        and not _same_file(saved.with_name(change.new_filename), saved)
    )
    if change.will_rename and actual_name != change.new_filename and not rename_blocked:
        problems.append(f"nombre: se esperaba '{change.new_filename}' y quedó '{actual_name}'")
    return problems


def _exact_filename(path: Path) -> str:
    try:
        for child in path.parent.iterdir():
            if child.name.casefold() == path.name.casefold():
                return child.name
    except OSError:
        pass
    return path.name


def _rename_kept_files(folder: Path, recursive: bool, reviews: dict, pending: dict) -> None:
    """Si se eliminó la repetida, la copia que queda recupera el nombre correcto."""
    for path in find_mp3(folder, recursive):
        if audio_problem(path):
            continue
        key = estado.relative_key(folder, path)
        record = reviews.get(key) or {}
        if record.get("estado") == estado.REVIEW_ERROR:
            continue
        raw = read_tags(path, normalize=False)
        info = raw.cleaned()
        if _usable_song_name(info, path.name):
            expected = build_filename(info, path)
        else:
            expected = _normalized_download_name(path)
        actual = _exact_filename(path)
        if actual == expected:
            continue
        target = path.with_name(expected)
        if target.exists() and not _same_file(target, path):
            continue
        try:
            if target.exists():
                temporary = path.with_name(f"{path.stem}.__renombrando__{path.suffix}")
                path.rename(temporary)
                temporary.rename(target)
            else:
                path.rename(target)
        except OSError:
            continue
        old_key = estado.relative_key(folder, path)
        new_key = estado.relative_key(folder, target)
        if old_key in reviews:
            reviews[new_key] = reviews.pop(old_key)
            reviews[new_key]["huella"] = estado.fingerprint(target)
        if old_key in pending:
            pending[new_key] = pending.pop(old_key)


def verify_library(
    folder: Path,
    recursive: bool = True,
    rename: bool = True,
    on_activity: Callable[[str], None] | None = None,
) -> list[str]:
    """Vuelve a leer la biblioteca y confirma que la normalización y los nombres quedaron aplicados."""
    problems: list[str] = []
    entries: list[tuple[Path, TrackInfo]] = []
    files = find_mp3(folder, recursive)
    for index, path in enumerate(files, start=1):
        if on_activity and (index == 1 or index == len(files) or index % 25 == 0):
            on_activity(f"Comprobando cambios: {index} de {len(files)} · {path.name}")
        if audio_problem(path):
            continue
        raw = read_tags(path, normalize=False)
        cleaned = raw.cleaned()
        for label, raw_value, clean_value in (
            ("título", raw.title, cleaned.title),
            ("artista", raw.artist, cleaned.artist),
            ("álbum", raw.album, cleaned.album),
            ("artista del álbum", raw.album_artist, cleaned.album_artist),
            ("género", raw.genre, cleaned.genre),
        ):
            if raw_value and clean_value and raw_value != clean_value:
                problems.append(f"{path.name}: {label} no quedó normalizado ('{raw_value}')")
            if label != "título" and raw_value and is_placeholder(raw_value):
                problems.append(f"{path.name}: {label} conserva un dato de relleno ('{raw_value}')")
        if cleaned.artist and not cleaned.album_artist:
            problems.append(f"{path.name}: falta el artista del álbum")
        if re.search(r"\s[-–—]\s*(?:128|160|192|224|256|320)$", path.stem):
            problems.append(f"{path.name}: el nombre todavía termina en el bitrate")
        info = cleaned
        if rename:
            if _usable_song_name(cleaned, path.name):
                expected = build_filename(cleaned, path)
            else:
                expected = _normalized_download_name(path)
            actual = _exact_filename(path)
            taken = path.with_name(expected)
            blocked = expected != actual and taken.exists() and not _same_file(taken, path)
            if actual != expected and not blocked:
                problems.append(f"{path.name}: el nombre debía ser '{expected}'")
        entries.append((path, info))
    for label in repeated_labels(entries):
        problems.append(f"sigue repetida: {label}")
    problems.extend(folder_problems(folder, recursive))
    return problems


def _same_file(left: Path, right: Path) -> bool:
    try:
        return os.path.samefile(left, right)
    except OSError:
        return False


def _updated_labels(change: PlannedChange) -> list[str]:
    labels = change.proposed.completed_fields(change.current)
    proposed = change.proposed.cleaned()
    raw = change.current
    for label, before, after in (
        ("título", raw.title, proposed.title),
        ("artista", raw.artist, proposed.artist),
        ("álbum", raw.album, proposed.album),
        ("género", raw.genre, proposed.genre),
        ("año", raw.year, proposed.year),
        ("artista del álbum", raw.album_artist, proposed.album_artist or proposed.artist),
    ):
        if after and before != after and label not in labels:
            labels.append(label)
    if change.will_rename:
        labels.append("nombre de archivo")
    return labels
