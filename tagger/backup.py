"""Guarda solo los tags y el nombre originales. El audio no se copia."""
from __future__ import annotations

import json
from pathlib import Path

BACKUP_DIR = "_cambios_originales"
OLD_BACKUP_DIR = "_copias_originales"
INDEX_NAME = "indice.json"
MAGIC = b"MP3TAGS1"


def _index_path(folder: Path) -> Path:
    return folder / BACKUP_DIR / INDEX_NAME


def _load_index(folder: Path) -> dict:
    path = _index_path(folder)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    songs = data.get("canciones")
    return songs if isinstance(songs, dict) else {}


def _save_index(folder: Path, songs: dict) -> None:
    path = _index_path(folder)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"canciones": songs}, ensure_ascii=False, indent=2), encoding="utf-8")


def _key(folder: Path, original: Path) -> str:
    return original.resolve().relative_to(folder.resolve()).as_posix()


def rewrite_prefix(folder: Path, old_prefix: str, new_prefix: str) -> None:
    """Actualiza las rutas guardadas cuando cambia el nombre de una carpeta."""
    songs = _load_index(folder)
    if not songs:
        return
    updated = {}
    for key, item in songs.items():
        new_key = _swap_prefix(key, old_prefix, new_prefix)
        record = dict(item) if isinstance(item, dict) else {}
        if record.get("original"):
            record["original"] = _swap_prefix(str(record["original"]), old_prefix, new_prefix)
        if record.get("actual"):
            record["actual"] = _swap_prefix(str(record["actual"]), old_prefix, new_prefix)
        updated[new_key] = record
    _save_index(folder, updated)


def _swap_prefix(value: str, old_prefix: str, new_prefix: str) -> str:
    if value == old_prefix or value.startswith(old_prefix + "/"):
        return new_prefix + value[len(old_prefix):]
    return value


def _tags_file(folder: Path, key: str) -> Path:
    safe = key.replace("/", "__")
    return folder / BACKUP_DIR / f"{safe}.tags"


def split_tags(data: bytes) -> tuple[bytes, bytes, bytes]:
    """Separa ID3v2, audio e ID3v1. El audio queda igual."""
    id3v2 = b""
    start = 0
    if data[:3] == b"ID3" and len(data) >= 10:
        size = (data[6] << 21) | (data[7] << 14) | (data[8] << 7) | data[9]
        end = 10 + size
        if data[5] & 0x10:
            end += 10
        end = min(end, len(data))
        id3v2 = data[:end]
        start = end
    body = data[start:]
    id3v1 = b""
    if len(body) >= 128 and body[-128:-125] == b"TAG":
        id3v1 = body[-128:]
        body = body[:-128]
    return id3v2, body, id3v1


def _pack(id3v2: bytes, id3v1: bytes) -> bytes:
    return MAGIC + len(id3v2).to_bytes(4, "big") + id3v2 + len(id3v1).to_bytes(4, "big") + id3v1


def _unpack(payload: bytes) -> tuple[bytes, bytes]:
    if not payload.startswith(MAGIC) or len(payload) < 12:
        raise ValueError("la copia de tags no es válida")
    pos = len(MAGIC)
    v2_len = int.from_bytes(payload[pos:pos + 4], "big")
    pos += 4
    id3v2 = payload[pos:pos + v2_len]
    pos += v2_len
    v1_len = int.from_bytes(payload[pos:pos + 4], "big")
    pos += 4
    id3v1 = payload[pos:pos + v1_len]
    if len(id3v2) != v2_len or len(id3v1) != v1_len:
        raise ValueError("la copia de tags está incompleta")
    return id3v2, id3v1


def save_original(folder: Path, original: Path) -> Path:
    """Guarda los tags y el nombre de la primera versión. No copia el audio."""
    key = _key(folder, original)
    songs = _load_index(folder)
    target = _tags_file(folder, key)
    if key not in songs or not target.exists():
        id3v2, _audio, id3v1 = split_tags(original.read_bytes())
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_pack(id3v2, id3v1))
        songs[key] = {"original": key, "actual": key, "tags": target.name}
        _save_index(folder, songs)
    return target


def remember_current(folder: Path, original: Path, current: Path) -> None:
    key = _key(folder, original)
    songs = _load_index(folder)
    if key not in songs:
        return
    try:
        songs[key]["actual"] = current.resolve().relative_to(folder.resolve()).as_posix()
    except ValueError:
        songs[key]["actual"] = current.name
    _save_index(folder, songs)


def has_original(folder: Path, original: Path) -> bool:
    try:
        key = _key(folder, original)
    except ValueError:
        return False
    songs = _load_index(folder)
    item = songs.get(key)
    return bool(item) and _tags_file(folder, key).is_file()


def restore_original(folder: Path, original: Path, current: Path | None = None) -> str:
    """Vuelve a poner los tags y el nombre originales. El audio no se toca."""
    try:
        key = _key(folder, original)
    except ValueError:
        return "el archivo no está dentro de la carpeta de música"
    songs = _load_index(folder)
    item = songs.get(key)
    tags_path = _tags_file(folder, key)
    if not item or not tags_path.is_file():
        return "no hay tags originales guardados"
    source = _current_file(folder, original, current, item.get("actual", ""))
    if source is None:
        return "no se encontró el archivo para restaurar"
    try:
        id3v2, id3v1 = _unpack(tags_path.read_bytes())
        _old_v2, audio, _old_v1 = split_tags(source.read_bytes())
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_bytes(id3v2 + audio + id3v1)
        if source.resolve() != original.resolve() and source.exists():
            source.unlink()
        item["actual"] = key
        songs[key] = item
        _save_index(folder, songs)
    except (OSError, ValueError) as exc:
        return str(exc)
    return ""


def _current_file(folder: Path, original: Path, current: Path | None, actual: str) -> Path | None:
    candidates = []
    if current is not None:
        candidates.append(current)
    if actual:
        candidates.append(folder / actual)
    candidates.append(original)
    for path in candidates:
        if path.is_file():
            return path
    return None
