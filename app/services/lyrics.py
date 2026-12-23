from __future__ import annotations

import asyncio
import difflib
import logging
import re
import time
from dataclasses import dataclass
from typing import Optional

import httpx

from app.models import CatalogTrack, ExplicitVerdict
from app.services.catalog import normalize_music_text
from app.services.http_client import make_async_client

logger = logging.getLogger(__name__)

LRCLIB_GET_URL = "https://lrclib.net/api/get"
LRCLIB_SEARCH_URL = "https://lrclib.net/api/search"
USER_AGENT = "PocketTunes/2.0 (https://github.com/TBKarnage/PocketTunes)"

_CACHE_TTL_SECONDS = 1800.0
_CACHE_MAX_SIZE = 500
_LYRICS_CACHE: dict[tuple[str, str], tuple[float, Optional["LyricsResult"]]] = {}


@dataclass
class LyricsResult:
    plain_lyrics: str = ""
    synced_lyrics: str = ""
    source: str = "lrclib"


@dataclass
class LyricSearchHit:
    artist: str
    title: str
    album: str
    duration_sec: int
    snippet: str
    plain_lyrics: str
    score: float


def _cache_key(artist: str, title: str) -> tuple[str, str]:
    return (normalize_music_text(artist), normalize_music_text(title))


def _get_cached_lyrics(artist: str, title: str) -> tuple[bool, Optional[LyricsResult]]:
    key = _cache_key(artist, title)
    entry = _LYRICS_CACHE.get(key)
    if entry is None:
        return False, None
    ts, val = entry
    if time.monotonic() - ts > _CACHE_TTL_SECONDS:
        _LYRICS_CACHE.pop(key, None)
        return False, None
    return True, val


def _set_cached_lyrics(artist: str, title: str, result: Optional[LyricsResult]) -> None:
    if len(_LYRICS_CACHE) >= _CACHE_MAX_SIZE:
        oldest_key = min(_LYRICS_CACHE.items(), key=lambda kv: kv[1][0])[0]
        _LYRICS_CACHE.pop(oldest_key, None)
    _LYRICS_CACHE[_cache_key(artist, title)] = (time.monotonic(), result)


def extract_matching_lyric_snippet(lyrics_text: str, query: str) -> tuple[str, float]:
    """Find the best matching 1-2 line snippet from lyrics for a lyric search query."""
    if not lyrics_text or not query:
        return "", 0.0
    norm_q = normalize_music_text(query)
    tokens = [tok for tok in norm_q.split() if len(tok) >= 2]
    if not tokens:
        return "", 0.0

    raw_lines = [
        re.sub(r"^\[\d{2}:\d{2}(?:\.\d{1,3})?\]\s*", "", ln).strip()
        for ln in lyrics_text.splitlines()
    ]
    lines = [ln for ln in raw_lines if ln]
    if not lines:
        return "", 0.0

    best_idx = 0
    best_score = 0.0
    for idx, line in enumerate(lines):
        window = line
        if idx + 1 < len(lines):
            window = f"{line} / {lines[idx + 1]}"
        norm_window = normalize_music_text(window)
        if not norm_window:
            continue
        if norm_q in norm_window:
            return window[:160], 1.0
        matched_tokens = sum(1 for tok in tokens if tok in norm_window)
        token_ratio = matched_tokens / len(tokens)
        seq_ratio = difflib.SequenceMatcher(None, norm_q, norm_window).ratio()
        score = max(token_ratio * 0.85, seq_ratio * 0.9)
        if score > best_score:
            best_score = score
            best_idx = idx

    if best_score < 0.35:
        return lines[0][:160], best_score
    snippet = lines[best_idx]
    if best_idx + 1 < len(lines) and len(snippet) < 70:
        snippet = f"{snippet} / {lines[best_idx + 1]}"
    return snippet[:160], best_score


async def search_by_lyrics(
    query: str,
    *,
    limit: int = 10,
    client: Optional[httpx.AsyncClient] = None,
) -> list[LyricSearchHit]:
    """Search LRCLIB by remembered lyric phrase and return ranked song hits with snippets."""
    cleaned = (query or "").strip()
    if len(cleaned) < 3:
        return []

    own_client = client is None
    if own_client:
        client = make_async_client(timeout=7.0, headers={"User-Agent": USER_AGENT})
    try:
        resp = await client.get(LRCLIB_SEARCH_URL, params={"q": cleaned})
        if resp.status_code != 200:
            return []
        items = resp.json()
        if not isinstance(items, list):
            return []

        hits: list[LyricSearchHit] = []
        seen: set[tuple[str, str]] = set()
        for item in items[:30]:
            artist = str(item.get("artistName") or "").strip()
            title = str(item.get("trackName") or "").strip()
            if not artist or not title:
                continue
            dedup = (normalize_music_text(artist), normalize_music_text(title))
            if dedup in seen:
                continue
            plain = (item.get("plainLyrics") or item.get("syncedLyrics") or "").strip()
            if not plain:
                continue
            snippet, score = extract_matching_lyric_snippet(plain, cleaned)
            seen.add(dedup)
            hits.append(
                LyricSearchHit(
                    artist=artist,
                    title=title,
                    album=str(item.get("albumName") or "").strip(),
                    duration_sec=int(round(float(item.get("duration") or 0))),
                    snippet=snippet,
                    plain_lyrics=plain,
                    score=score,
                )
            )
        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:limit]
    except Exception as exc:
        logger.debug("LRCLIB lyrics search failed for %r: %s", query, exc)
        return []
    finally:
        if own_client:
            await client.aclose()


async def fetch_lyrics(
    *,
    artist: str,
    title: str,
    album: str = "",
    duration_sec: int = 0,
    client: Optional[httpx.AsyncClient] = None,
    use_cache: bool = True,
) -> Optional[LyricsResult]:
    if not artist or not title:
        return None

    if use_cache:
        hit, cached = _get_cached_lyrics(artist, title)
        if hit:
            return cached

    own_client = client is None
    if own_client:
        client = make_async_client(timeout=6.0, headers={"User-Agent": USER_AGENT})
    result: Optional[LyricsResult] = None
    try:
        params: dict[str, str | int] = {
            "artist_name": artist,
            "track_name": title,
        }
        if album:
            params["album_name"] = album
        if duration_sec > 0:
            params["duration"] = duration_sec

        resp = await client.get(LRCLIB_GET_URL, params=params)
        if resp.status_code != 200 and (album or duration_sec > 0):
            resp = await client.get(
                LRCLIB_GET_URL,
                params={"artist_name": artist, "track_name": title},
            )
        if resp.status_code == 200:
            data = resp.json()
            plain = (data.get("plainLyrics") or "").strip()
            synced = (data.get("syncedLyrics") or "").strip()
            if plain or synced:
                result = LyricsResult(plain_lyrics=plain, synced_lyrics=synced)
                if use_cache:
                    _set_cached_lyrics(artist, title, result)
                return result

        search_resp = await client.get(
            LRCLIB_SEARCH_URL,
            params={"q": f"{artist} {title}"},
        )
        if search_resp.status_code != 200:
            if use_cache:
                _set_cached_lyrics(artist, title, None)
            return None
        items = search_resp.json()
        if not isinstance(items, list) or not items:
            if use_cache:
                _set_cached_lyrics(artist, title, None)
            return None

        target_artist = normalize_music_text(artist)
        target_title = normalize_music_text(title)
        best_item = None
        best_score = -1.0

        for item in items[:10]:
            item_artist = normalize_music_text(str(item.get("artistName") or ""))
            item_title = normalize_music_text(str(item.get("trackName") or ""))
            a_sim = difflib.SequenceMatcher(None, target_artist, item_artist).ratio()
            t_sim = difflib.SequenceMatcher(None, target_title, item_title).ratio()
            if a_sim < 0.72 or t_sim < 0.75:
                continue
            item_dur = int(round(float(item.get("duration") or 0)))
            if duration_sec > 0 and item_dur > 0 and abs(item_dur - duration_sec) > 12:
                continue
            score = a_sim + t_sim + (0.2 if item.get("syncedLyrics") else 0.0)
            if score > best_score:
                best_score = score
                best_item = item

        if best_item:
            plain = (best_item.get("plainLyrics") or "").strip()
            synced = (best_item.get("syncedLyrics") or "").strip()
            if plain or synced:
                result = LyricsResult(plain_lyrics=plain, synced_lyrics=synced)
        if use_cache:
            _set_cached_lyrics(artist, title, result)
        return result
    except Exception as exc:
        logger.debug("LRCLIB lookup failed for %r - %r: %s", artist, title, exc)
        return None
    finally:
        if own_client:
            await client.aclose()


async def fetch_lyrics_batch(
    tracks: list[CatalogTrack],
    *,
    timeout: float = 4.0,
    concurrency: int = 6,
) -> dict[str, Optional[LyricsResult]]:
    """Concurrently fetch lyrics for non-explicit catalog tracks with bounded latency."""
    targets = [
        t
        for t in tracks
        if t.artist and t.title and t.explicit_verdict != ExplicitVerdict.EXPLICIT and not t.is_explicit
    ]
    if not targets:
        return {}

    results: dict[str, Optional[LyricsResult]] = {}
    sem = asyncio.Semaphore(concurrency)

    async with make_async_client(timeout=timeout, headers={"User-Agent": USER_AGENT}) as client:
        async def _one(track: CatalogTrack) -> None:
            key = track.track_id or f"{track.artist}::{track.title}"
            async with sem:
                try:
                    res = await asyncio.wait_for(
                        fetch_lyrics(
                            artist=track.artist,
                            title=track.title,
                            album=track.album,
                            duration_sec=track.duration_sec,
                            client=client,
                        ),
                        timeout=timeout,
                    )
                    results[key] = res
                except Exception:
                    results[key] = None

        await asyncio.gather(*(_one(t) for t in targets), return_exceptions=True)

    return results
