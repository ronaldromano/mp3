from __future__ import annotations

import re
from pathlib import Path

from .models import BIDI_MARKS, TrackInfo, clean_download_text

WINDOWS_INVALID = re.compile(r'[<>:"/\\|?*]')
TRACK_PREFIX = re.compile(r"^\s*(?:(0\d)\s+|(0?\d{1,2})\s*[-.)\]]\s*)(?=\S)")
ARTIST_TITLE = re.compile(r"^\s*(.+?)\s+[-–—]\s+(.+?)\s*$")
ARTIST_TITLE_AFTER = re.compile(r"^\s*(.+?)[-–—]\s+(.+?)\s*$")
ARTIST_TITLE_BOTH = re.compile(r"^\s*(\S+(?:\s+\S+)+)[-–—](\S+(?:\s+\S+)+)\s*$")
BITRATE_TAIL = re.compile(r"\s*[-–—]\s*(?:128|160|192|224|256|320)\s*$")
FILE_EXT_TAIL = re.compile(r"\.(?:flv|mp4|mkv|avi|webm)$", re.IGNORECASE)
TIMESTAMP = re.compile(
    r"[_\-\s.(]*"
    r"(?:20\d{2}[01]\d[0-3]\d[_\-\s]*[0-2]\d[0-5]\d[0-5]\d"
    r"|20\d{2}[01]\d[0-3]\d"
    r"|[0-2]\d[0-5]\d[0-5]\d)"
    r"[_\-\s.)]*$"
)
JUNK_WORDS = (
    r"official|oficial|video|videoclip|v[ií]deo\s*oficial|audio|lyrics?|letra|"
    r"hd|hq|4k|1080p|720p|480p|360p|visuali[sz]er|remaster(?:ed)?|remasterizado|"
    r"youtube|spotify|y2mate(?:\.com)?|mp3|\d{2,3}\s*kbps|\d{3}k|full\s*album|"
    r"subtitulado|sub\s*español|con\s*letra|clip\s*officiel"
)
JUNK_BRACKETS = re.compile(
    rf"\s*[\(\[\{{【][^\)\]\}}】]*\b(?:{JUNK_WORDS})\b[^\)\]\}}】]*[\)\]\}}】]",
    re.IGNORECASE,
)
JUNK_TRAILING = re.compile(
    r"\s*[-–—|]?\s*\b(?:official\s*(?:music\s*)?(?:video|audio)|v[ií]deo\s*oficial|audio\s*oficial|"
    r"lyrics?\s*video|lyrics?|letra|hd|hq|4k|y2mate(?:\.com)?|mp3|\d{3}\s*kbps)\s*$",
    re.IGNORECASE,
)
JUNK_LEADING = re.compile(r"^\s*(?:y2mate(?:\.com)?|www\.\S+|\S+\.(?:com|net|org))\s*[-–—|]\s*", re.IGNORECASE)
WINDOWS_COPY = re.compile(r"\s*(?:\(\d+\)|-\s*(?:copia|copy)(?:\s*\(\d+\))?)\s*$", re.IGNORECASE)
SUBTITLE_TAIL = re.compile(
    r"\s*[\(\[]?\s*subtitul\w*(?:\s+en)?(?:\s+espa[nñ]ol|\s+ingl[eé]s|\s+y|\s+and)*[\)\]]?\s*$",
    re.IGNORECASE,
)


def parse_filename(path: Path) -> TrackInfo:
    """Extrae artista y título solo cuando el nombre tiene la forma 'Artista - Título'."""
    track_number, cleaned = _split_track(path.stem)
    artist = ""
    title = cleaned
    match = ARTIST_TITLE.match(cleaned) or ARTIST_TITLE_AFTER.match(cleaned) or ARTIST_TITLE_BOTH.match(cleaned)
    if match:
        artist = match.group(1).strip()
        title = match.group(2).strip()
    return TrackInfo(
        title=clean_text(title),
        artist=clean_text(artist),
        track_number=track_number,
        source="nombre de archivo",
    ).cleaned()


def filename_text(path: Path) -> str:
    """Nombre del archivo limpio, sin número de pista ni coletillas, para buscar en internet."""
    return _split_track(path.stem)[1]


def build_filename(info: TrackInfo, original: Path) -> str:
    data = info.cleaned()
    title = data.title
    artist = data.artist
    if artist and title:
        title = re.sub(rf"^{re.escape(artist)}\s*[-–—:]\s+", "", title, flags=re.IGNORECASE) or title
        base = f"{artist} - {title}"
    elif title:
        base = title
    else:
        base = clean_text(original.stem) or original.stem
    return f"{sanitize_filename(base)}{original.suffix.lower()}"


def sanitize_filename(name: str) -> str:
    cleaned = WINDOWS_INVALID.sub(" ", name)
    cleaned = cleaned.replace("\x00", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned[:180].strip(" .") or "cancion"


def clean_text(stem: str) -> str:
    text = clean_download_text(stem)
    text = re.sub(r"\s*[–—]\s*", " - ", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = JUNK_LEADING.sub("", text)
    previous = None
    while text and text != previous:
        previous = text
        text = FILE_EXT_TAIL.sub("", text).strip()
        text = TIMESTAMP.sub("", text).strip(" -_")
        text = WINDOWS_COPY.sub("", text).strip()
        text = JUNK_BRACKETS.sub("", text).strip()
        text = JUNK_TRAILING.sub("", text).strip(" -_|")
        text = BITRATE_TAIL.sub("", text).strip(" -_|")
        text = SUBTITLE_TAIL.sub("", text).strip(" -_|")
    return re.sub(r"\s+", " ", text).strip(" -_|")


def _split_track(stem: str) -> tuple[str, str]:
    cleaned = clean_text(stem)
    match = TRACK_PREFIX.match(cleaned)
    if not match:
        return "", cleaned
    rest = cleaned[match.end():].strip(" -_")
    if not rest:
        return "", cleaned
    number = match.group(1) or match.group(2)
    return number.lstrip("0"), rest
