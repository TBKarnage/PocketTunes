from __future__ import annotations

import asyncio
import html
import logging
import re
from typing import Optional

from app.models import (
    AgeTier,
    BulkImportItem,
    BulkImportPreviewResponse,
    FamilyRecord,
)
from app.services.catalog import match_text_request
from app.services.downloader import extract_playlist_entries_sync
from app.services.http_client import make_async_client
from app.services.safety import assess_request

logger = logging.getLogger(__name__)

_YOUTUBE_PLAYLIST_RE = re.compile(
    r"^https?://(?:www\.|music\.)?(?:youtube\.com|youtu\.be)/.*(?:list=|playlist)",
    re.IGNORECASE,
)
_SPOTIFY_URL_RE = re.compile(
    r"^https?://open\.spotify\.com/(playlist|album)/([A-Za-z0-9]+)",
    re.IGNORECASE,
)
_LEADING_BULLET_RE = re.compile(r"^\s*(?:\d+[\.\)\-]\s*|[-*•]\s*)")


async def _extract_spotify_public_tracks(url: str, max_items: int = 50) -> list[str]:
    """Best-effort extraction of public Spotify playlist/album track titles via embed page."""
    match = _SPOTIFY_URL_RE.match(url.strip())
    if not match:
        return []
    kind, item_id = match.group(1).lower(), match.group(2)
    embed_url = f"https://open.spotify.com/embed/{kind}/{item_id}"
    try:
        async with make_async_client(
            timeout=10.0,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (compatible; PocketTunes/2.0)"},
        ) as client:
            resp = await client.get(embed_url)
            if resp.status_code != 200:
                return []
            body = resp.text
        # Spotify embed pages include JSON with "title" and "subtitle" pairs inside trackList
        pairs = re.findall(
            r'"title"\s*:\s*"([^"\\]{1,140})"\s*,\s*"subtitle"\s*:\s*"([^"\\]{1,140})"',
            body,
        )
        lines: list[str] = []
        seen: set[str] = set()
        for title, artist in pairs:
            clean_title = html.unescape(title).strip()
            clean_artist = html.unescape(artist).replace("\u00a0", " ").strip()
            line = f"{clean_artist} - {clean_title}" if clean_artist else clean_title
            key = line.lower()
            if clean_title and key not in seen:
                seen.add(key)
                lines.append(line)
                if len(lines) >= max_items:
                    break
        return lines
    except Exception as exc:
        logger.warning("Spotify embed parse failed for %s: %s", url, exc)
        return []


async def parse_bulk_lines(raw_text: str, max_items: int = 40) -> tuple[str, list[str]]:
    text = (raw_text or "").strip()
    if not text:
        return "lines", []

    first_line = text.splitlines()[0].strip()
    if len(text.splitlines()) == 1:
        if _YOUTUBE_PLAYLIST_RE.match(first_line):
            entries = await asyncio.to_thread(
                extract_playlist_entries_sync, first_line, max_items
            )
            return "youtube_playlist", entries
        if _SPOTIFY_URL_RE.match(first_line):
            entries = await _extract_spotify_public_tracks(first_line, max_items)
            return "spotify_playlist", entries

    cleaned: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = _LEADING_BULLET_RE.sub("", raw_line).strip()
        if not line or line.startswith("#"):
            continue
        key = line.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(line)
            if len(cleaned) >= max_items:
                break
    return "lines", cleaned


async def preview_bulk_import(
    *,
    raw_text: str,
    family: FamilyRecord,
    age_tier: AgeTier,
    max_items: int = 40,
) -> BulkImportPreviewResponse:
    source_type, lines = await parse_bulk_lines(raw_text, max_items=max_items)
    if not lines:
        return BulkImportPreviewResponse(source_type=source_type, total_lines=0, items=[])

    sem = asyncio.Semaphore(5)

    async def _resolve_one(line: str) -> BulkImportItem:
        async with sem:
            try:
                matched, _ = await match_text_request(line)
                if matched is None:
                    return BulkImportItem(
                        raw_line=line,
                        matched=False,
                        error="No confident catalog match found",
                    )
                safety = assess_request(
                    query=line,
                    track=matched,
                    policy_mode=family.policy_mode,
                    age_tier=age_tier,
                    blocked_words=family.blocked_words,
                    blocked_artists=family.blocked_artists,
                    max_track_duration_sec=family.max_track_duration_sec,
                )
                return BulkImportItem(
                    raw_line=line,
                    matched=True,
                    track=matched,
                    safety=safety,
                )
            except Exception as exc:
                return BulkImportItem(raw_line=line, matched=False, error=str(exc))

    items = list(await asyncio.gather(*(_resolve_one(ln) for ln in lines)))
    return BulkImportPreviewResponse(
        source_type=source_type,
        total_lines=len(lines),
        items=items,
    )
