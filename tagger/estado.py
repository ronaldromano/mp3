from __future__ import annotations

import json
import time
from pathlib import Path

STATE_NAME = "_mp3_pendientes.json"
REVIEW_OK = "completo"
REVIEW_PENDING = "pendiente"
REVIEW_ERROR = "error"
HOUR_SECONDS = 60 * 60
PENDING_SECONDS = 6 * 60 * 60


def load(folder: Path) -> dict[str, list[str]]:
    return _read(folder).get("pendientes_map", {})


def load_reviews(folder: Path) -> dict[str, dict]:
    return _read(folder).get("revisados", {})


def save(folder: Path, pendientes: dict[str, list[str]], revisados: dict[str, dict] | None = None) -> Path:
    path = folder / STATE_NAME
    previous = load_reviews(folder) if revisados is None else revisados
    payload = {
        "pendientes": dict(sorted(pendientes.items())),
        "revisados": dict(sorted(previous.items())),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def relative_key(folder: Path, file_path: Path) -> str:
    try:
        return file_path.resolve().relative_to(folder.resolve()).as_posix()
    except ValueError:
        return file_path.name


def fingerprint(path: Path) -> str:
    try:
        stat = path.stat()
    except OSError:
        return ""
    return f"{stat.st_size}:{stat.st_mtime_ns}"


def skip_reason(record: dict | None, current_fingerprint: str, now: float | None = None) -> str:
    """Decide si un archivo ya revisado se puede pasar en esta ejecución."""
    if not record or not current_fingerprint or record.get("huella") != current_fingerprint:
        return ""
    checked_at = float(record.get("cuando") or 0)
    if checked_at <= 0:
        return ""
    age = (now if now is not None else time.time()) - checked_at
    status = str(record.get("estado") or "")
    if age < HOUR_SECONDS:
        return "Ya se revisó hace menos de 1 hora"
    if status == REVIEW_OK and record.get("seguro"):
        return "Ya quedó correcto y verificado"
    if status == REVIEW_PENDING and age < PENDING_SECONDS:
        return "Pendiente: se volverá a revisar después de 6 horas"
    return ""


def make_record(path: Path, status: str, seguro: bool, missing: list[str] | None = None) -> dict:
    return {
        "cuando": time.time(),
        "estado": status,
        "seguro": bool(seguro),
        "huella": fingerprint(path),
        "faltan": list(missing or []),
    }


def _read(folder: Path) -> dict:
    path = folder / STATE_NAME
    empty = {"pendientes_map": {}, "revisados": {}}
    if not path.exists():
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return empty
    pendientes = data.get("pendientes") or {}
    revisados = data.get("revisados") or {}
    return {
        "pendientes_map": {
            str(key): list(value)
            for key, value in pendientes.items()
            if isinstance(value, list)
        },
        "revisados": {
            str(key): value
            for key, value in revisados.items()
            if isinstance(value, dict)
        },
    }
