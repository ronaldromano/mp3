"""Reconoce la canción por el audio, no por el nombre del archivo."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from pathlib import Path

import requests

from .lookup import (
    Candidate,
    Match,
    MetadataLookup,
    artist_similarity,
    core_title,
    normalize,
    title_similarity,
)
from .models import TrackInfo

ACOUSTID_URL = "https://api.acoustid.org/v2/lookup"
MIN_SCORE = 0.85
DURATION_SLACK = 8.0
CATALOG_DURATION_SLACK = 4.0
SHAZAM_TIMEOUT = 40.0
ROOT = Path(__file__).resolve().parent.parent
FPCALC = ROOT / "tools" / "fpcalc.exe"
AUDIO_SOURCES = ("Shazam", "AcoustID")


def recognize_track(path: Path, duration: float | None, lookup: MetadataLookup | None = None) -> Match | None:
    """Devuelve el nombre del catálogo solo si el audio se reconoció en internet."""
    heard = _recognize_shazam(path)
    if heard:
        confirmed = _confirm_with_catalog(heard, duration, lookup or MetadataLookup())
        return confirmed or Match(heard, 0.93, "Shazam: la pista se reconoció por el audio", duration)
    return _recognize_acoustid(path, duration)


def is_audio_match(match: Match | None) -> bool:
    if match is None:
        return False
    source = match.info.source or ""
    reason = match.reason or ""
    return source.startswith(AUDIO_SOURCES) or reason.startswith(AUDIO_SOURCES)


def _recognize_shazam(path: Path) -> TrackInfo | None:
    try:
        from shazamio import Shazam
    except ImportError:
        return None

    async def run() -> dict:
        async with Shazam() as shazam:
            return await asyncio.wait_for(shazam.recognize(str(path)), timeout=SHAZAM_TIMEOUT)

    try:
        payload = asyncio.run(run())
    except Exception:
        return None
    track = (payload or {}).get("track") or {}
    title = str(track.get("title") or "").strip()
    artist = str(track.get("subtitle") or "").strip()
    if not title or not artist:
        return None
    album, year = _shazam_album_year(track)
    images = track.get("images") or {}
    genre = str((track.get("genres") or {}).get("primary") or "")
    return TrackInfo(
        title=title,
        artist=artist,
        album=album,
        album_artist=artist,
        genre=genre,
        year=year,
        cover_url=str(images.get("coverarthq") or images.get("coverart") or ""),
        source="Shazam",
    ).cleaned()


def _shazam_album_year(track: dict) -> tuple[str, str]:
    album = ""
    year = ""
    for section in track.get("sections") or []:
        for item in section.get("metadata") or []:
            label = str(item.get("title") or "").strip().casefold()
            value = str(item.get("text") or "").strip()
            if label == "album" and value and not album:
                album = value
            elif label in {"released", "año", "year"} and value and not year:
                year = value[:4] if value[:4].isdigit() else ""
    return album, year


def _confirm_with_catalog(heard: TrackInfo, duration: float | None, lookup: MetadataLookup) -> Match | None:
    query = f"{heard.artist} {core_title(heard.title) or heard.title}".strip()
    candidates: list[Candidate] = []
    for country in ("ES", "US"):
        candidates += lookup._search_itunes(query, country)
    candidates += lookup._search_musicbrainz(_mb_query(heard.title, heard.artist))
    compatible = [item for item in candidates if _same_song(heard, item)]
    if not compatible:
        return None

    duration_hits = [
        item for item in compatible
        if duration and item.duration and abs(duration - item.duration) <= CATALOG_DURATION_SLACK
    ]
    chosen = _pick_catalog(duration_hits, duration) if duration_hits else None
    artist = _fuller_artist(heard.artist, [item.info.artist for item in compatible])
    if chosen:
        info = chosen.info
        info.artist = _fuller_artist(artist, [info.artist])
        info.album_artist = info.album_artist or info.artist
        info.source = f"Shazam + {info.source}"
        return Match(info.cleaned(), 0.97, f"{info.source}: la pista se reconoció por el audio", chosen.duration)

    info = TrackInfo(
        title=heard.title,
        artist=artist,
        album=heard.album,
        album_artist=artist,
        genre=heard.genre,
        year=heard.year,
        cover_url=heard.cover_url,
        source="Shazam + catálogo" if artist != heard.artist else "Shazam",
    ).cleaned()
    return Match(info, 0.94, f"{info.source}: la pista se reconoció por el audio", duration)


def _same_song(heard: TrackInfo, candidate: Candidate) -> bool:
    info = candidate.info
    if not info.title or not info.artist:
        return False
    if title_similarity(heard.title, info.title) < 0.90 and core_title(heard.title) != core_title(info.title):
        return False
    return _artist_compatible(heard.artist, info.artist)


def _artist_compatible(recognized: str, catalog: str) -> bool:
    if artist_similarity(recognized, catalog) >= 0.70:
        return True
    left = normalize(recognized).split()
    right = normalize(catalog).split()
    return bool(left and right and left[-1] == right[-1] and len(left[-1]) >= 3)


def _fuller_artist(current: str, names: list[str]) -> str:
    best = current
    for name in names:
        if not name or not _artist_compatible(current, name):
            continue
        if len(normalize(name)) > len(normalize(best)):
            best = name
        elif normalize(name) == normalize(best) and name != best and any(ord(ch) > 127 for ch in name):
            best = name
    return best


def _pick_catalog(candidates: list[Candidate], duration: float | None) -> Candidate | None:
    ranked: list[tuple[float, int, Candidate]] = []
    for item in candidates:
        gap = abs((duration or 0) - (item.duration or 0)) if duration and item.duration else 99
        compilation = 1 if item.compilation else 0
        ranked.append((gap, compilation, item))
    if not ranked:
        return None
    ranked.sort(key=lambda row: (row[0], row[1]))
    best = ranked[0][2]
    for gap, _compilation, other in ranked[1:]:
        if gap - ranked[0][0] < 0.4 and not _artist_compatible(best.info.artist, other.info.artist):
            return None
        if gap - ranked[0][0] < 0.4 and core_title(best.info.title) != core_title(other.info.title):
            return None
    return best


def _mb_query(title: str, artist: str) -> str:
    clean_title = " ".join((title or "").replace('"', " ").split())
    clean_artist = " ".join((artist or "").replace('"', " ").split())
    if not clean_title or not clean_artist:
        return ""
    return f'recording:"{clean_title}" AND artist:"{clean_artist}"'


def _recognize_acoustid(path: Path, duration: float | None) -> Match | None:
    """Respaldo gratuito si Shazam no reconoce la pista y hay clave de AcoustID."""
    app_key, user_key = _keys()
    if not app_key or not FPCALC.exists():
        return None
    fingerprint = _fingerprint(path)
    if not fingerprint:
        return None
    payload = _lookup(app_key, user_key, fingerprint)
    if not payload:
        return None
    chosen = _best_recording(payload, duration or fingerprint["duration"])
    if not chosen:
        return None
    info, score, recording_duration = chosen
    return Match(info, score, "AcoustID: la pista se reconoció por el audio", recording_duration)


def _keys() -> tuple[str, str]:
    app = os.environ.get("ACOUSTID_API_KEY", "").strip()
    user = os.environ.get("ACOUSTID_USER_KEY", "").strip()
    key_file = ROOT / "acoustid.key"
    if key_file.exists():
        lines = [line.strip() for line in key_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        if lines and not app:
            app = lines[0]
        if len(lines) > 1 and not user:
            user = lines[1]
    return app, user


def _fingerprint(path: Path) -> dict | None:
    try:
        completed = subprocess.run(
            [str(FPCALC), "-json", "-length", "120", str(path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0 or not completed.stdout.strip():
        return None
    try:
        data = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return None
    if not data.get("fingerprint") or not data.get("duration"):
        return None
    return data


def _lookup(app_key: str, user_key: str, fingerprint: dict) -> dict | None:
    headers = {"Acoustid-App-Key": app_key}
    if user_key:
        headers["Acoustid-User-Key"] = user_key
    body = {
        "meta": "recordings releasegroups",
        "duration": str(int(round(float(fingerprint["duration"])))),
        "fingerprint": fingerprint["fingerprint"],
    }
    for attempt in range(3):
        try:
            response = requests.post(ACOUSTID_URL, headers=headers, data=body, timeout=30)
        except requests.RequestException:
            time.sleep(2)
            continue
        if response.status_code == 429:
            time.sleep(2 + attempt * 2)
            continue
        if response.status_code != 200:
            return None
        try:
            payload = response.json()
        except ValueError:
            return None
        if payload.get("status") != "ok":
            return None
        return payload
    return None


def _best_recording(payload: dict, duration: float | None) -> tuple[TrackInfo, float, float | None] | None:
    ranked: list[tuple[float, TrackInfo, float | None]] = []
    for result in payload.get("results") or []:
        score = float(result.get("score") or 0)
        if score < MIN_SCORE:
            continue
        for recording in result.get("recordings") or []:
            info = _recording_info(recording)
            if not info.title or not info.artist:
                continue
            rec_duration = recording.get("duration")
            rec_seconds = float(rec_duration) if rec_duration else None
            if duration and rec_seconds and abs(duration - rec_seconds) > DURATION_SLACK:
                continue
            ranked.append((score, info, rec_seconds))
    if not ranked:
        return None
    ranked.sort(key=lambda item: -item[0])
    best_score, best_info, best_duration = ranked[0]
    for score, info, _duration in ranked[1:]:
        if best_score - score < 0.08 and (
            info.artist.casefold() != best_info.artist.casefold()
            or info.title.casefold() != best_info.title.casefold()
        ):
            return None
    return best_info, best_score, best_duration


def _recording_info(recording: dict) -> TrackInfo:
    artists = []
    for artist in recording.get("artists") or []:
        name = str(artist.get("name") or "").strip()
        join = str(artist.get("joinphrase") or "")
        if name:
            artists.append(name + join)
    groups = recording.get("releasegroups") or []
    album = str(groups[0].get("title") or "") if groups else ""
    return TrackInfo(
        title=str(recording.get("title") or ""),
        artist="".join(artists).strip(),
        album=album,
        album_artist="".join(artists).strip(),
        source="AcoustID",
    ).cleaned()
