from __future__ import annotations

import asyncio
import difflib
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import httpx

from app.database import Database
from app.models import CatalogTrack, ExplicitVerdict
from app.services.catalog import normalize_music_text
from app.services.http_client import make_async_client
from app.services.library_index import find_existing_library_track, scan_music_library

logger = logging.getLogger(__name__)


@dataclass
class LidarrAcquireResult:
    audio_path: Path
    lidarr_album_id: int = 0


def _lidarr_headers(api_key: str) -> dict[str, str]:
    return {"X-Api-Key": api_key.strip(), "Accept": "application/json"}


async def test_lidarr_connection(
    lidarr_url: str,
    lidarr_api_key: str,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    """Test Lidarr connectivity and fetch quality profiles, metadata profiles, and root folders."""
    base = lidarr_url.strip().rstrip("/")
    key = lidarr_api_key.strip()
    if not base or not key:
        raise ValueError("Lidarr URL and API key are required")

    own_client = client is None
    if own_client:
        client = make_async_client(timeout=10.0)
    try:
        headers = _lidarr_headers(key)
        status_resp, qp_resp, mp_resp, rf_resp = await asyncio.gather(
            client.get(f"{base}/api/v1/system/status", headers=headers),
            client.get(f"{base}/api/v1/qualityprofile", headers=headers),
            client.get(f"{base}/api/v1/metadataprofile", headers=headers),
            client.get(f"{base}/api/v1/rootfolder", headers=headers),
        )
        status_resp.raise_for_status()
        status_data = status_resp.json()
        quality_profiles = [
            {"id": int(p["id"]), "name": str(p.get("name", ""))}
            for p in (qp_resp.json() if qp_resp.status_code == 200 else [])
            if isinstance(p, dict) and "id" in p
        ]
        metadata_profiles = [
            {"id": int(p["id"]), "name": str(p.get("name", ""))}
            for p in (mp_resp.json() if mp_resp.status_code == 200 else [])
            if isinstance(p, dict) and "id" in p
        ]
        root_folders = [
            {"id": int(r.get("id", 0)), "path": str(r.get("path", ""))}
            for r in (rf_resp.json() if rf_resp.status_code == 200 else [])
            if isinstance(r, dict) and r.get("path")
        ]
        return {
            "ok": True,
            "version": str(status_data.get("version") or "unknown"),
            "app_name": str(status_data.get("appName") or "Lidarr"),
            "quality_profiles": quality_profiles,
            "metadata_profiles": metadata_profiles,
            "root_folders": root_folders,
        }
    finally:
        if own_client:
            await client.aclose()


async def _find_or_add_artist(
    *,
    client: httpx.AsyncClient,
    base: str,
    headers: dict[str, str],
    artist_name: str,
    quality_profile_id: int,
    metadata_profile_id: int,
    root_folder: str,
) -> Optional[dict[str, Any]]:
    norm_target = normalize_music_text(artist_name)
    if not norm_target:
        return None

    # 1. Check artists already in Lidarr
    existing_resp = await client.get(f"{base}/api/v1/artist", headers=headers)
    if existing_resp.status_code == 200:
        for item in existing_resp.json() or []:
            if not isinstance(item, dict):
                continue
            cand = normalize_music_text(str(item.get("artistName") or ""))
            if cand == norm_target or difflib.SequenceMatcher(None, cand, norm_target).ratio() >= 0.9:
                return item

    # 2. Lookup artist via Lidarr MusicBrainz search
    lookup_resp = await client.get(
        f"{base}/api/v1/artist/lookup",
        params={"term": artist_name},
        headers=headers,
    )
    if lookup_resp.status_code != 200:
        return None
    candidates = lookup_resp.json() or []
    best = None
    best_sim = 0.0
    for item in candidates[:8]:
        if not isinstance(item, dict) or not item.get("foreignArtistId"):
            continue
        sim = difflib.SequenceMatcher(
            None, norm_target, normalize_music_text(str(item.get("artistName") or ""))
        ).ratio()
        if sim > best_sim:
            best_sim = sim
            best = item
    if not best or best_sim < 0.72:
        return None

    # Add artist with monitor="none" so Lidarr doesn't download the entire discography
    add_payload = {
        "artistName": best.get("artistName") or artist_name,
        "foreignArtistId": best["foreignArtistId"],
        "qualityProfileId": quality_profile_id,
        "metadataProfileId": metadata_profile_id,
        "rootFolderPath": root_folder,
        "monitored": True,
        "addOptions": {
            "monitor": "none",
            "searchForMissingAlbums": False,
        },
    }
    add_resp = await client.post(
        f"{base}/api/v1/artist", json=add_payload, headers=headers
    )
    if add_resp.status_code in {200, 201}:
        return add_resp.json()
    logger.warning("Lidarr add artist failed (%s): %s", add_resp.status_code, add_resp.text[:200])
    return None


async def _find_and_trigger_album_search(
    *,
    client: httpx.AsyncClient,
    base: str,
    headers: dict[str, str],
    artist_id: int,
    track: CatalogTrack,
) -> Optional[int]:
    resp = await client.get(
        f"{base}/api/v1/album",
        params={"artistId": artist_id},
        headers=headers,
    )
    if resp.status_code != 200:
        return None
    albums = resp.json() or []
    if not albums:
        return None

    target_album = normalize_music_text(track.album or track.title)
    best_album = None
    best_score = 0.0
    for alb in albums:
        if not isinstance(alb, dict) or not alb.get("id"):
            continue
        if track.musicbrainz_release_id and str(alb.get("foreignAlbumId") or "") == track.musicbrainz_release_id:
            best_album = alb
            best_score = 1.0
            break
        cand = normalize_music_text(str(alb.get("title") or ""))
        sim = difflib.SequenceMatcher(None, target_album, cand).ratio()
        if sim > best_score:
            best_score = sim
            best_album = alb

    if not best_album or best_score < 0.62:
        return None

    album_id = int(best_album["id"])
    # Ensure album is monitored
    if not best_album.get("monitored"):
        await client.put(
            f"{base}/api/v1/album/monitor",
            json={"albumIds": [album_id], "monitored": True},
            headers=headers,
        )

    # Trigger AlbumSearch command
    cmd_resp = await client.post(
        f"{base}/api/v1/command",
        json={"name": "AlbumSearch", "albumIds": [album_id]},
        headers=headers,
    )
    if cmd_resp.status_code not in {200, 201, 202}:
        logger.warning("Lidarr AlbumSearch failed (%s)", cmd_resp.status_code)
    return album_id


async def try_acquire_via_lidarr(
    *,
    db: Database,
    music_dir: Path,
    track: CatalogTrack,
    lidarr_url: str,
    lidarr_api_key: str,
    quality_profile_id: int = 1,
    metadata_profile_id: int = 1,
    root_folder: str = "/music",
    timeout_sec: int = 180,
    poll_interval_sec: float = 8.0,
    on_album_queued=None,
    client: Optional[httpx.AsyncClient] = None,
) -> Optional[LidarrAcquireResult]:
    """Attempt to acquire a clean studio track via Lidarr; returns None to let yt-dlp fallback."""
    base = lidarr_url.strip().rstrip("/")
    key = lidarr_api_key.strip()
    if not base or not key or not track.artist:
        return None

    # Lidarr releases rarely guarantee a specific Radio/Clean Edit — let yt-dlp handle Clean Edits directly
    if track.explicit_verdict == ExplicitVerdict.CLEANED_EDIT:
        logger.info("Skipping Lidarr for Clean/Radio Edit '%s' — delegating to yt-dlp", track.title)
        return None

    own_client = client is None
    if own_client:
        client = make_async_client(timeout=15.0)
    try:
        headers = _lidarr_headers(key)
        artist_obj = await _find_or_add_artist(
            client=client,
            base=base,
            headers=headers,
            artist_name=track.album_artist or track.artist,
            quality_profile_id=quality_profile_id,
            metadata_profile_id=metadata_profile_id,
            root_folder=root_folder,
        )
        if not artist_obj or not artist_obj.get("id"):
            return None

        album_id = await _find_and_trigger_album_search(
            client=client,
            base=base,
            headers=headers,
            artist_id=int(artist_obj["id"]),
            track=track,
        )
        if not album_id:
            return None

        if on_album_queued is not None:
            on_album_queued(album_id)

        # Poll library & Lidarr until timeout_sec expires
        deadline = time.monotonic() + max(5, int(timeout_sec))
        while time.monotonic() < deadline:
            await scan_music_library(db, music_dir)
            hit = find_existing_library_track(db, track)
            if hit is not None:
                return LidarrAcquireResult(audio_path=hit, lidarr_album_id=album_id)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(poll_interval_sec, remaining))

        return None
    except Exception as exc:
        logger.warning("Lidarr acquisition attempt failed for '%s': %s", track.title, exc)
        return None
    finally:
        if own_client:
            await client.aclose()
