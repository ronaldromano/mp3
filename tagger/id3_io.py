from __future__ import annotations

from pathlib import Path

from mutagen.id3 import (
    APIC,
    ID3,
    ID3NoHeaderError,
    TALB,
    TCON,
    TDRC,
    TIT2,
    TPE1,
    TPE2,
    TRCK,
    TXXX,
    Encoding,
)
from mutagen.mp3 import MP3

from .models import TrackInfo

ENCODING = Encoding.UTF16
VERIFIED_DESC = "WEBELMP3_VERIFICADO"


def read_tags(path: Path, normalize: bool = True) -> TrackInfo:
    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        return TrackInfo(source="archivo sin tags")
    except Exception:
        return TrackInfo(source="error de lectura")

    info = TrackInfo(
        title=_first(tags, "TIT2"),
        artist=_first(tags, "TPE1"),
        album=_first(tags, "TALB"),
        album_artist=_first(tags, "TPE2"),
        genre=_genre(tags),
        year=_year(tags),
        track_number=_first(tags, "TRCK"),
        source="tags ID3",
        verified=bool(tags.getall(f"TXXX:{VERIFIED_DESC}")),
        has_cover=bool(tags.getall("APIC")),
    )
    return info.cleaned() if normalize else info


def write_tags(
    path: Path,
    info: TrackInfo,
    cover_bytes: bytes | None = None,
    verified_by: str = "",
) -> None:
    """Actualiza los campos indicados y conserva el resto (portada, letra, comentarios)."""
    data = info.cleaned()
    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()

    _replace(tags, TIT2, "TIT2", data.title)
    _replace(tags, TPE1, "TPE1", data.artist)
    _replace(tags, TALB, "TALB", data.album)
    _replace(tags, TPE2, "TPE2", data.album_artist or data.artist)
    _replace(tags, TCON, "TCON", data.genre)
    _set(tags, TRCK, data.track_number)
    if data.year:
        for old in ("TYER", "TDAT", "TIME", "TRDA", "TDRC"):
            tags.delall(old)
        tags.add(TDRC(encoding=ENCODING, text=data.year))
    if cover_bytes:
        mime = "image/jpeg" if cover_bytes[:3] == b"\xff\xd8\xff" else "image/png"
        tags.delall("APIC")
        tags.add(APIC(encoding=ENCODING, mime=mime, type=3, desc="Cover", data=cover_bytes))
    tags.delall(f"TXXX:{VERIFIED_DESC}")
    if verified_by:
        tags.add(TXXX(encoding=ENCODING, desc=VERIFIED_DESC, text=verified_by))

    # ID3v2.3 + ID3v1: la combinación que reconocen radios, autos y teléfonos antiguos.
    tags.save(path, v1=2, v2_version=3)


def audio_problem(path: Path) -> str:
    """Detecta archivos .mp3 que no tienen audio reproducible: descarga fallida, otro formato o corte."""
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            header = handle.read(10)
            start = 0
            if header[:3] == b"ID3" and len(header) == 10:
                tag_size = (header[6] << 21) | (header[7] << 14) | (header[8] << 7) | header[9]
                start = 10 + tag_size
                if header[5] & 0x10:
                    start += 10
            if size < 128:
                return "el archivo está cortado: no contiene audio"
            if start > size or size - start < 64:
                return "el archivo está cortado: después de los tags no queda audio"
            handle.seek(start)
            payload_head = handle.read(min(64 * 1024, size - start))
            handle.seek(size - 128)
            tail = handle.read(128)
    except OSError as exc:
        return f"no se pudo leer el archivo: {exc}"
    head = payload_head[:64]
    if head.startswith(b"Forbidden") or head.startswith(b"{") or head.startswith(b"<"):
        return "el archivo está cortado: la descarga falló y no se guardó la canción"
    if head.startswith(b"\x1a\x45\xdf\xa3") or b"webm" in head.lower() or head.startswith(b"fLaC") or head.startswith(b"OggS") or head.startswith(b"RIFF"):
        return "el archivo no es un MP3 real: el audio está en otro formato y puede sonar cortado"
    if _first_mpeg_frame(payload_head) is None:
        return "el archivo está cortado o dañado: no se encuentra el audio MP3"
    try:
        audio = MP3(path)
        length = float(audio.info.length or 0)
        bitrate = float(audio.info.bitrate or 0)
    except Exception:
        return "el archivo está cortado o dañado: no se puede leer la duración"
    if not length or length < 1:
        return "el archivo está cortado: la duración del audio es casi cero"
    audio_bytes = size - start - (128 if tail[:3] == b"TAG" else 0)
    expected = length * bitrate / 8 if bitrate else 0
    if expected and audio_bytes < expected * 0.95:
        return "el archivo está cortado: falta parte del audio"
    return ""


def _id3_payload_offset(data: bytes) -> int:
    if data[:3] != b"ID3" or len(data) < 10:
        return 0
    size = (data[6] << 21) | (data[7] << 14) | (data[8] << 7) | data[9]
    end = 10 + size
    if data[5] & 0x10:
        end += 10
    return min(end, len(data))


def _first_mpeg_frame(payload: bytes) -> int | None:
    limit = min(len(payload) - 3, 64 * 1024)
    for index in range(max(limit, 0)):
        b1, b2, b3 = payload[index], payload[index + 1], payload[index + 2]
        if b1 == 0xFF and (b2 & 0xE0) == 0xE0 and (b2 & 0x18) != 0x08 and (b3 & 0xF0) not in (0x00, 0xF0):
            return index
    return None


def audio_duration(path: Path) -> float | None:
    try:
        length = MP3(path).info.length
    except Exception:
        return None
    return float(length) if length else None


def _set(tags: ID3, frame_class: type, value: str) -> None:
    if not value:
        return
    tags.setall(frame_class.__name__, [frame_class(encoding=ENCODING, text=value)])


def _replace(tags: ID3, frame_class: type, frame: str, value: str) -> None:
    """Guarda el valor normalizado. Si el dato era un relleno vacío, se quita del archivo."""
    tags.delall(frame)
    if value:
        tags.add(frame_class(encoding=ENCODING, text=value))


def _first(tags: ID3, frame: str) -> str:
    item = tags.get(frame)
    if not item:
        return ""
    text = item.text[0] if getattr(item, "text", None) else str(item)
    return str(text).strip()


def _genre(tags: ID3) -> str:
    item = tags.get("TCON")
    if not item:
        return ""
    # El texto crudo conserva un solo género. mutagen a veces traduce el número ID3v1
    # y no debe partir nombres como Hip-Hop/Rap.
    raw = str(item.text[0]).strip() if getattr(item, "text", None) else ""
    if raw and not raw.startswith("("):
        return raw
    genres = [genre for genre in item.genres if genre]
    return genres[0].strip() if genres else raw


def _year(tags: ID3) -> str:
    for frame in ("TDRC", "TYER", "TORY", "TDOR"):
        value = _first(tags, frame)
        if value:
            return value
    return ""
