from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Optional

from mutagen import File as MutagenFile

from app.database import Database
from app.models import CatalogTrack, ExplicitVerdict
from app.services.catalog import normalize_music_text

logger = logging.getLogger(__name__)

SUPPORTED_AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav"}
_TRACK_PREFIX_RE = re.compile(r"^(?:\d+[-.])?\d{1,2}\s*[-._]\s*")


def _extract_tags_from_file(path: Path) -> tuple[str, str, str, int]:
    """Return (artist, title, album, duration_sec) from embedded audio tags or folder structure."""
    artist = ""
    title = ""
    album = ""
    duration_sec = 0
    try:
        audio = MutagenFile(str(path), easy=True)
        if audio is not None:
            tags = audio.tags or {}
            artist = str((tags.get("artist") or tags.get("albumartist") or [""])[0]).strip()
            title = str((tags.get("title") or [""])[0]).strip()
            album = str((tags.get("album") or [""])[0]).strip()
            if getattr(audio, "info", None) and getattr(audio.info, "length", None):
                duration_sec = int(round(float(audio.info.length)))
    except Exception as exc:
        logger.debug("Could not read tags from %s: %s", path, exc)

    if not title:
        title = _TRACK_PREFIX_RE.sub("", path.stem).strip()
    if not artist and len(path.parts) >= 3:
        # Assume Plex structure: <music_dir>/<Artist>/<Album>/<Track>
        artist = path.parent.parent.name
    if not album and len(path.parts) >= 2:
        album = path.parent.name
    return artist, title, album, duration_sec


def scan_music_library_sync(db: Database, music_dir: Path) -> int:
    """Walk music_dir and update the SQLite library_index table."""
    if not music_dir.exists():
        return 0

    valid_paths: set[str] = set()
    indexed = 0
    for root, _, files in os.walk(music_dir):
        for fname in files:
            ext = Path(fname).suffix.lower()
            if ext not in SUPPORTED_AUDIO_EXTS:
                continue
            full_path = Path(root) / fname
            str_path = str(full_path)
            valid_paths.add(str_path)
            try:
                stat = full_path.stat()
            except OSError:
                continue
            artist, title, album, duration_sec = _extract_tags_from_file(full_path)
            norm_artist = normalize_music_text(artist)
            norm_title = normalize_music_text(title)
            if not norm_title:
                continue
            db.upsert_library_entry(
                file_path=str_path,
                norm_artist=norm_artist,
                norm_title=norm_title,
                title=title,
                artist=artist,
                album=album,
                duration_sec=duration_sec,
                ext=ext,
                mtime=stat.st_mtime,
                file_size=stat.st_size,
            )
            indexed += 1

    db.prune_missing_library_paths(valid_paths)
    return indexed


async def scan_music_library(db: Database, music_dir: Path) -> int:
    return await asyncio.to_thread(scan_music_library_sync, db, music_dir)


def find_existing_library_track(
    db: Database,
    track: CatalogTrack,
    *,
    max_duration_diff_sec: int = 25,
) -> Optional[Path]:
    """Check if a matching clean track already exists in the shared Plex/Lidarr music library."""
    # Do not auto-reuse an existing file if the kid specifically requested a Clean/Radio Edit
    # unless the filename explicitly marks it as clean/edited.
    require_clean_tag = track.explicit_verdict == ExplicitVerdict.CLEANED_EDIT
    norm_artist = normalize_music_text(track.artist)
    norm_title = normalize_music_text(track.title)
    if not norm_artist or not norm_title:
        return None

    matches = db.find_library_matches(norm_artist, norm_title)
    for row in matches:
        p = Path(row["file_path"])
        if not p.is_file():
            continue
        if require_clean_tag and not any(
            tok in p.name.lower() for tok in ("clean", "radio edit", "edited")
        ):
            continue
        dur = int(row.get("duration_sec") or 0)
        if track.duration_sec > 0 and dur > 0 and abs(dur - track.duration_sec) > max_duration_diff_sec:
            continue
        return p
    return None
