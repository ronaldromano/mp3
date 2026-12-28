from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import requests

from .models import TrackInfo, is_placeholder

ITUNES_URL = "https://itunes.apple.com/search"
MUSICBRAINZ_URL = "https://musicbrainz.org/ws/2/recording/"
COVER_ART_URL = "https://coverartarchive.org/release/{id}/front-500"
USER_AGENT = "WebELMP3Tagger/2.0 (local music organizer)"
TIMEOUT = 15
ITUNES_INTERVAL = 3.2
MUSICBRAINZ_INTERVAL = 1.1

TITLE_MIN = 0.94
ARTIST_MIN = 0.90
TITLE_ONLY_MAX_SECONDS = 2.0
DURATION_MAX_SECONDS = 3.0
DURATION_EXACT_SECONDS = 12.0
SURE_SCORE = 0.90

REJECT_WORDS = re.compile(
    r"\b(karaoke|tribute|tributo|in the style of|made famous|originally performed|"
    r"instrumental|backing track|ringtone|cover version|8 bit|lullaby|cancion de cuna)\b"
)
VERSION_WORDS = (
    "remix", "live", "en vivo", "en directo", "acoustic", "acustico", "unplugged",
    "mix", "edit", "version", "demo", "sped up", "slowed", "reprise", "dub", "extended",
)
COMPILATION_WORDS = re.compile(
    r"\b(greatest hits|best of|the best|hits|exitos|grandes exitos|lo mejor|collection|"
    r"coleccion|anthology|antologia|essential|esenciales|gold|now that s|now|"
    r"lo esencial|the very best|compilation|recopilatorio|soundtrack|banda sonora|ost|"
    r"original motion picture|music from|pure|party|fiesta|summer|verano|workout|fitness|"
    r"playlist|mixtape|anos 80|anos 90|80s|90s|00s|clasicos|classics|love songs|baladas)\b"
)
VARIOUS_ARTISTS = {"various artists", "varios artistas", "various", "varios", "artistas varios"}
MAX_SERVICE_FAILURES = 3
ARTIST_SPLIT = re.compile(
    r"\s*(?:,|&|/|;|\+|\bfeat\.?|\bft\.?|\bfeaturing\b|\bwith\b|\band\b|\by\b|\bx\b|\bcon\b)\s*",
    re.IGNORECASE,
)
REMASTER_NOISE = re.compile(
    r"\s*(?:[\(\[][^\)\]]*remaster[^\)\]]*[\)\]]|\s-\s[^-]*remaster.*$)", re.IGNORECASE
)
FILLER_TOKENS = {"feat", "ft", "featuring", "x", "y", "and", "con", "with", "the", "el", "la", "los", "las", "de"}
SEARCH_JUNK = {
    "subtitulado", "subtitulada", "subtitulos", "subtitulado", "espanol", "ingles",
    "official", "lyrics", "lyric", "audio", "video", "hd", "hq", "en", "spanish",
    "subtitulada", "letra", "videoclip",
}


@dataclass
class Candidate:
    info: TrackInfo
    duration: float | None = None
    compilation: bool = False


@dataclass
class Match:
    info: TrackInfo
    confidence: float
    reason: str
    duration: float | None = None


class MetadataLookup:
    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        self._last_call: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self.network_errors = 0

    def search(
        self,
        current: TrackInfo,
        filename_hint: TrackInfo,
        filename_text: str,
        duration: float | None,
        path: Path | None = None,
    ) -> Match | None:
        if path is not None:
            from .recognize import recognize_track
            return recognize_track(path, duration, self)
        refs = _references(current, filename_hint)
        texts = _texts(current, filename_text)
        queries = _queries(refs, filename_text)
        if not queries:
            return None

        for query in queries:
            for country in ("ES", "US"):
                found = _pick(self._search_itunes(query, country), refs, texts, duration)
                if found:
                    return found

        candidates: list[Candidate] = []
        for title, artist in refs:
            if artist:
                candidates += self._search_musicbrainz(_mb_structured(title, artist))
        if filename_text:
            candidates += self._search_musicbrainz(_mb_escape(filename_text))
        found = _pick(candidates, refs, texts, duration)
        if found:
            return found
        return self._search_completed_title(refs, duration)

    def _search_completed_title(self, refs: list[tuple[str, str]], duration: float | None) -> Match | None:
        """Completa un título cortado solo si el cantante y la duración confirman la canción."""
        if not duration:
            return None
        for title, artist in refs:
            if not artist or not _looks_cut(title):
                continue
            words = title.split()
            queries = [f"{artist} {' '.join(words[:2])}"]
            if len(words) > 2:
                queries.append(f"{artist} {' '.join(words[:-1])}")
            if words and len(words[0]) > 1:
                rest = " ".join(words[1:2])
                queries.append(f"{artist} {words[0][:-1]} {rest}".strip())
                queries.append(f"{artist} {words[0][0]} {rest}".strip())
            seen: set[str] = set()
            candidates: list[Candidate] = []
            for query in queries:
                key = normalize(query)
                if not key or key in seen:
                    continue
                seen.add(key)
                for country in ("US", "ES"):
                    candidates += self._search_itunes(query, country)
            match = _pick_completed(candidates, title, artist, duration)
            if match:
                return match
        return None

    def download_cover(self, url: str) -> bytes | None:
        if not url:
            return None
        try:
            response = self.session.get(url, timeout=TIMEOUT)
            response.raise_for_status()
            content = response.content
            if len(content) > 1000 and (content[:3] == b"\xff\xd8\xff" or content[:8] == b"\x89PNG\r\n\x1a\n"):
                return content
        except requests.RequestException:
            return None
        return None

    def _get_json(self, service: str, url: str, params: dict[str, Any], interval: float) -> dict[str, Any] | None:
        if self._failures.get(service, 0) >= MAX_SERVICE_FAILURES:
            return None
        waits = (30, 60) if service == "iTunes" else (5,)
        for attempt in range(len(waits) + 1):
            elapsed = time.time() - self._last_call.get(service, 0.0)
            if elapsed < interval:
                time.sleep(interval - elapsed)
            self._last_call[service] = time.time()
            try:
                response = self.session.get(url, params=params, timeout=TIMEOUT)
                if response.status_code in (403, 429, 503) and attempt < len(waits):
                    print(f"    {service} está ocupado (código {response.status_code}). Reintento en {waits[attempt]} s...")
                    time.sleep(waits[attempt])
                    continue
                response.raise_for_status()
                self._failures[service] = 0
                return response.json()
            except (requests.RequestException, ValueError):
                if attempt < len(waits):
                    time.sleep(3)
        self.network_errors += 1
        self._failures[service] = self._failures.get(service, 0) + 1
        if self._failures[service] == MAX_SERVICE_FAILURES:
            print(f"    {service} no responde. No se consultará más en esta ejecución.")
        return None

    def _search_itunes(self, query: str, country: str) -> list[Candidate]:
        params = {"term": query, "media": "music", "entity": "song", "limit": 25, "country": country}
        data = self._get_json("iTunes", ITUNES_URL, params, ITUNES_INTERVAL)
        if not data:
            return []
        candidates = []
        for item in data.get("results", []):
            if item.get("kind") != "song":
                continue
            millis = item.get("trackTimeMillis")
            album_artist = normalize(str(item.get("collectionArtistName") or ""))
            candidates.append(
                Candidate(
                    TrackInfo(
                        title=_clean_catalog_title(str(item.get("trackName") or "")),
                        artist=str(item.get("artistName") or ""),
                        album=_clean_album(str(item.get("collectionName") or "")),
                        album_artist=str(item.get("collectionArtistName") or item.get("artistName") or ""),
                        genre=str(item.get("primaryGenreName") or ""),
                        year=str(item.get("releaseDate") or "")[:4],
                        track_number=str(item.get("trackNumber") or ""),
                        cover_url=_upgrade_artwork(str(item.get("artworkUrl100") or "")),
                        source="iTunes",
                    ).cleaned(),
                    duration=millis / 1000 if millis else None,
                    compilation=album_artist in VARIOUS_ARTISTS,
                )
            )
        return candidates

    def _search_musicbrainz(self, query: str) -> list[Candidate]:
        if not query:
            return []
        params = {"query": query, "fmt": "json", "limit": 15}
        data = self._get_json("MusicBrainz", MUSICBRAINZ_URL, params, MUSICBRAINZ_INTERVAL)
        if not data:
            return []
        candidates = []
        for recording in data.get("recordings", []):
            release = _best_mb_release(recording.get("releases") or [])
            group = release.get("release-group") or {}
            tags = sorted(recording.get("tags") or [], key=lambda tag: -int(tag.get("count") or 0))
            artist = _mb_artist(recording.get("artist-credit") or [])
            length = recording.get("length")
            candidates.append(
                Candidate(
                    TrackInfo(
                        title=_clean_catalog_title(str(recording.get("title") or "")),
                        artist=artist,
                        album=str(release.get("title") or ""),
                        album_artist=_mb_artist(release.get("artist-credit") or []) or artist,
                        genre=str(tags[0]["name"]).title() if tags else "",
                        year=str(release.get("date") or recording.get("first-release-date") or "")[:4],
                        cover_url=COVER_ART_URL.format(id=release["id"]) if release.get("id") else "",
                        source="MusicBrainz",
                    ).cleaned(),
                    duration=length / 1000 if length else None,
                    compilation="Compilation" in (group.get("secondary-types") or []),
                )
            )
        return candidates


def merge_info(base: TrackInfo, *sources: TrackInfo) -> TrackInfo:
    merged = TrackInfo(verified=base.verified, has_cover=base.has_cover)
    for source in (base, *sources):
        if not source:
            continue
        for field_name in ("title", "artist", "album", "album_artist", "genre", "year", "track_number", "cover_url"):
            if not getattr(merged, field_name) and getattr(source, field_name):
                setattr(merged, field_name, getattr(source, field_name))
        if source.source and not merged.source:
            merged.source = source.source
    return merged.cleaned()


def apply_catalog(local: TrackInfo, catalog: TrackInfo) -> TrackInfo:
    """Solo se llama con una coincidencia verificada: el catálogo manda en todos los campos."""
    local = local.cleaned()
    catalog = catalog.cleaned()
    artist = catalog.artist or local.artist
    return TrackInfo(
        title=catalog.title or local.title,
        artist=artist,
        album=catalog.album or local.album,
        album_artist=catalog.album_artist or artist,
        genre=catalog.genre or local.genre,
        year=catalog.year or local.year,
        track_number=catalog.track_number or local.track_number,
        cover_url=catalog.cover_url,
        source=catalog.source,
        verified=True,
        has_cover=local.has_cover,
    ).cleaned()


def strip_redundant_artist(info: TrackInfo) -> TrackInfo:
    """Quita 'Artista - ' del principio del título solo si hay un separador explícito."""
    data = info.cleaned()
    if not data.title or not data.artist:
        return data
    pattern = re.compile(rf"^{re.escape(data.artist)}\s*[-–—:]\s+", re.IGNORECASE)
    title = pattern.sub("", data.title).strip()
    if title:
        data.title = title
    return data


def is_noisy_text(value: str) -> bool:
    text = value or ""
    if re.search(r"20\d{2}[01]\d[0-3]\d", text):
        return True
    if re.search(r"\b\d{6,8}\b", text):
        return True
    return False


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", (text or "").casefold())
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = re.sub(r"['’´`]", "", text).replace("&", " and ")
    text = re.sub(r"[\W_]+", " ", text)
    return " ".join(text.split())


def core_title(title: str) -> str:
    text = re.sub(r"\s*[\(\[\{][^\)\]\}]*[\)\]\}]", " ", title or "")
    text = re.sub(r"\s+[-–—]\s+.*$", "", text)
    text = re.sub(r"\s+(?:feat\.?|ft\.?|featuring)\s+.*$", "", text, flags=re.IGNORECASE)
    return normalize(text) or normalize(title)


def primary_artists(artist: str) -> list[str]:
    parts = [normalize(part) for part in ARTIST_SPLIT.split(artist or "")]
    return [re.sub(r"^the ", "", part) for part in parts if part]


def title_similarity(left: str, right: str) -> float:
    a, b = core_title(left), core_title(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def artist_similarity(left: str, right: str) -> float:
    a, b = normalize(left), normalize(right)
    if not a or not b:
        return 0.0
    best = SequenceMatcher(None, re.sub(r"^the ", "", a), re.sub(r"^the ", "", b)).ratio()
    for part_a in primary_artists(left):
        for part_b in primary_artists(right):
            best = max(best, SequenceMatcher(None, part_a, part_b).ratio())
    return best


def _references(current: TrackInfo, hint: TrackInfo) -> list[tuple[str, str]]:
    refs: list[tuple[str, str]] = []
    for info in (hint, current):
        data = strip_redundant_artist(info.cleaned())
        if (
            data.title
            and not is_noisy_text(data.title)
            and not is_placeholder(data.title)
            and (data.title, data.artist) not in refs
        ):
            refs.append((data.title, data.artist))
    return refs


def _texts(current: TrackInfo, filename_text: str) -> list[str]:
    data = current.cleaned()
    texts = [normalize(filename_text), normalize(f"{data.artist} {data.title}")]
    return [text for text in texts if text]


def _queries(refs: list[tuple[str, str]], filename_text: str) -> list[str]:
    queries: list[str] = []
    for title, artist in refs:
        if artist:
            query = f"{artist} {core_title(title) or title}".strip()
            if query not in queries:
                queries.append(query)
    text = re.sub(r"[-–—_]+", " ", filename_text or "").strip()
    if text and normalize(text) not in {normalize(query) for query in queries}:
        queries.append(text)
    return queries[:3]


def _verify(candidate: Candidate, refs: list[tuple[str, str]], texts: list[str], duration: float | None) -> tuple[float, str] | None:
    info = candidate.info
    if not info.title or not info.artist:
        return None
    reference_blob = " ".join(texts + [normalize(f"{a} {t}") for t, a in refs])
    candidate_blob = normalize(f"{info.title} {info.artist} {info.album}")
    rejected = REJECT_WORDS.search(candidate_blob)
    if rejected and not REJECT_WORDS.search(reference_blob):
        return None
    if duration and candidate.duration:
        exact = any(
            artist
            and normalize(info.title) == normalize(title)
            and artist_similarity(info.artist, artist) >= ARTIST_MIN
            for title, artist in refs
        )
        limit = DURATION_EXACT_SECONDS if exact else DURATION_MAX_SECONDS
        if abs(duration - candidate.duration) > limit:
            return None

    best: tuple[float, str] | None = None

    def keep(score: float, reason: str) -> None:
        nonlocal best
        if best is None or score > best[0]:
            best = (score, reason)

    for title, artist in refs:
        t_sim = title_similarity(info.title, title)
        if artist:
            a_sim = artist_similarity(info.artist, artist)
            if t_sim >= TITLE_MIN and a_sim >= ARTIST_MIN:
                keep((t_sim + a_sim) / 2, f"artista y título coinciden ({t_sim:.0%} / {a_sim:.0%})")
        elif (
            t_sim == 1.0
            and _title_specific(title)
            and duration
            and candidate.duration
            and abs(duration - candidate.duration) <= TITLE_ONLY_MAX_SECONDS
        ):
            keep(0.92, f"título exacto y duración idéntica ({abs(duration - candidate.duration):.1f} s de diferencia)")

    title_norm = core_title(info.title)
    artist_tokens = set(normalize(info.artist).split())
    for text in texts:
        padded = f" {text} "
        if not title_norm or f" {title_norm} " not in padded:
            continue
        artist_hit = next((part for part in primary_artists(info.artist) if f" {part} " in padded), "")
        if not artist_hit:
            continue
        leftover = set(text.split()) - set(title_norm.split()) - artist_tokens - FILLER_TOKENS - SEARCH_JUNK
        leftover = {word for word in leftover if not word.isdigit()}
        if len(leftover) <= 1:
            keep(0.93, "el nombre del archivo contiene exactamente artista y título")

    if best is None:
        return None
    score, reason = best
    candidate_title = normalize(info.title)
    for word in VERSION_WORDS:
        if re.search(rf"\b{word}\b", candidate_title) and not re.search(rf"\b{word}\b", reference_blob):
            score -= 0.15
    return score, reason


def _title_specific(title: str) -> bool:
    """Un título corto o de una sola palabra no basta para aceptar una canción sin cantante."""
    words = [word for word in normalize(title).split() if word]
    return len(words) >= 2 and len(normalize(title)) >= 10


def _looks_cut(title: str) -> bool:
    words = [word for word in re.split(r"\s+", title or "") if word]
    text = normalize(title)
    return len(words) >= 2 and len(text) >= 8


def _title_extends(short: str, full: str) -> bool:
    left, right = normalize(short), normalize(full)
    if len(left) < 8 or len(right) < len(left) + 4:
        return False
    head = right[:len(left)]
    return SequenceMatcher(None, left, head).ratio() >= 0.72


def _pick_completed(candidates: list[Candidate], title: str, artist: str, duration: float) -> Match | None:
    ranked: list[tuple[float, int, Candidate]] = []
    for candidate in candidates:
        info = candidate.info
        if not info.title or not info.artist or not candidate.duration:
            continue
        if artist_similarity(info.artist, artist) < ARTIST_MIN:
            continue
        gap = abs(duration - candidate.duration)
        if gap > TITLE_ONLY_MAX_SECONDS:
            continue
        if not duration or not candidate.duration:
            continue
        if not _title_extends(title, info.title):
            continue
        title_norm = normalize(info.title)
        if any(re.search(rf"\b{word}\b", title_norm) for word in ("live", "en vivo", "remix", "karaoke")):
            continue
        ranked.append((0 if "(" not in info.title else 1, gap, candidate))
    if not ranked:
        return None
    ranked.sort(key=lambda item: (item[0], item[1]))
    chosen = ranked[0][2]
    return Match(chosen.info, 0.93, f"{chosen.info.source}: título cortado completado por cantante y duración")


def _pick(candidates: list[Candidate], refs: list[tuple[str, str]], texts: list[str], duration: float | None) -> Match | None:
    ranked: list[tuple[float, int, Candidate, str]] = []
    for candidate in candidates:
        verdict = _verify(candidate, refs, texts, duration)
        if not verdict:
            continue
        score, reason = verdict
        if score < SURE_SCORE:
            continue
        if candidate.compilation or COMPILATION_WORDS.search(normalize(candidate.info.album)):
            score -= 0.15
        if duration and candidate.duration:
            score += max(0.0, 0.06 - abs(duration - candidate.duration) / 200)
        year = int(candidate.info.year) if candidate.info.year.isdigit() else 9999
        ranked.append((round(score, 2), year, candidate, reason))
    if not ranked:
        return None
    ranked.sort(key=lambda item: (-item[0], item[1]))
    score, _, candidate, reason = ranked[0]
    if len(ranked) > 1:
        other = ranked[1][2].info
        same_song = normalize(other.title) == normalize(candidate.info.title) and artist_similarity(other.artist, candidate.info.artist) >= ARTIST_MIN
        if not same_song and score - ranked[1][0] < 0.04:
            return None
    if score < SURE_SCORE:
        return None
    return Match(candidate.info, score, f"{candidate.info.source}: {reason}")


def is_sure_match(match: Match | None, current: TrackInfo, filename_hint: TrackInfo, duration: float | None) -> bool:
    """Solo acepta la corrección si cantante, título y duración confirman la misma canción."""
    if match is None or match.confidence < SURE_SCORE:
        return False
    info = match.info.cleaned()
    if not info.title or not info.artist:
        return False
    from .recognize import is_audio_match
    if is_audio_match(match):
        if (info.source == "AcoustID" or (match.reason or "").startswith("AcoustID")) and duration and match.duration and abs(duration - match.duration) > 8:
            return False
        return match.confidence >= 0.85
    refs = _references(current, filename_hint)
    cut_title = "cortado" in (match.reason or "")
    for title, artist in refs:
        title_ok = (
            title_similarity(info.title, title) >= TITLE_MIN
            or _title_extends(title, info.title)
            or cut_title
        )
        if artist:
            if title_ok and artist_similarity(info.artist, artist) >= ARTIST_MIN:
                return True
    blob = normalize(f"{filename_hint.artist} {filename_hint.title} {current.artist} {current.title}")
    if normalize(info.artist) and normalize(info.artist) in blob and normalize(info.title) in blob:
        return True
    return False


def _clean_catalog_title(title: str) -> str:
    return REMASTER_NOISE.sub("", title).strip()


def _clean_album(album: str) -> str:
    album = re.sub(r"\s+-\s+(?:Single|EP)$", "", album)
    return REMASTER_NOISE.sub("", album).strip()


def _upgrade_artwork(url: str) -> str:
    if not url:
        return ""
    return url.replace("100x100bb", "600x600bb").replace("100x100", "600x600")


def _mb_artist(credits: list[dict[str, Any]]) -> str:
    return "".join(str(item.get("name") or "") + str(item.get("joinphrase") or "") for item in credits).strip()


def _best_mb_release(releases: list[dict[str, Any]]) -> dict[str, Any]:
    def rank(release: dict[str, Any]) -> tuple[int, int, int, str]:
        group = release.get("release-group") or {}
        official = 0 if release.get("status") == "Official" else 1
        album = 0 if group.get("primary-type") == "Album" else 1
        compilation = 1 if group.get("secondary-types") else 0
        return official, compilation, album, str(release.get("date") or "9999")

    return sorted(releases, key=rank)[0] if releases else {}


def _mb_escape(text: str) -> str:
    return " ".join(re.sub(r'[+\-&|!(){}\[\]^"~*?:\\/]', " ", text or "").split())


def _mb_structured(title: str, artist: str) -> str:
    title_q, artist_q = _mb_escape(title), _mb_escape(artist)
    if not title_q or not artist_q:
        return ""
    return f'recording:"{title_q}" AND artist:"{artist_q}"'
