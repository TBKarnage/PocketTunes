from __future__ import annotations

import logging
import re
import tempfile
import unicodedata
import zipfile
from pathlib import Path
from typing import Optional

from app.config import Settings
from app.database import Database
from app.models import (
    CatalogTrack,
    ExportLayout,
    ExportTrackManifestItem,
    FamilyRecord,
    MusicRequestRecord,
    RequestStatus,
)
from app.services.lyrics import LyricsResult
from app.services.metadata import ensure_player_mp3

logger = logging.getLogger(__name__)

_FAT32_BAD_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def sanitize_fat32_part(value: str, fallback: str = "Unknown") -> str:
    """Create a clean, ASCII-friendly FAT32-safe filename/folder segment for offline MP3 players."""
    raw = unicodedata.normalize("NFKD", value or "")
    ascii_only = raw.encode("ascii", "ignore").decode("ascii")
    cleaned = _FAT32_BAD_CHARS_RE.sub("_", ascii_only)
    cleaned = cleaned.replace("..", "_")
    cleaned = " ".join(cleaned.split()).strip(" .")
    return cleaned[:90] if cleaned else fallback


def _effective_layout(family: FamilyRecord, kid_id: Optional[int]) -> ExportLayout:
    if kid_id is not None:
        for k in family.kids:
            if k.id == kid_id and k.export_layout is not None:
                return k.export_layout
    return family.export_layout


def compute_export_relative_path(
    record: MusicRequestRecord,
    layout: ExportLayout,
    *,
    kid_prefix: str = "",
) -> str:
    artist = sanitize_fat32_part(record.artist or record.album_artist, "Unknown Artist")
    album_artist = sanitize_fat32_part(record.album_artist or record.artist, "Unknown Artist")
    title = sanitize_fat32_part(record.title or record.query, f"Track {record.id}")
    album = sanitize_fat32_part(record.album or f"{title} - Single", "Singles")
    year = record.year.strip() if record.year and record.year.strip().isdigit() else ""
    album_folder = f"{album} ({year})" if year else album

    track_num = max(1, int(record.track_number or 1))
    disc_num = max(1, int(record.disc_number or 1))
    disc_count = max(1, int(record.disc_count or 1))
    num_prefix = f"{disc_num}-{track_num:02d}" if (disc_count > 1 or disc_num > 1) else f"{track_num:02d}"

    if layout == ExportLayout.FLAT:
        rel = f"{artist} - {title}.mp3"
    elif layout == ExportLayout.ARTIST:
        rel = f"{artist}/{title}.mp3"
    else:
        rel = f"{album_artist}/{album_folder}/{num_prefix} - {title}.mp3"

    if kid_prefix:
        prefix_clean = sanitize_fat32_part(kid_prefix, "Kids")
        return f"{prefix_clean}/{rel}"
    return rel


def _deduplicate_path(rel_path: str, used: set[str], req_id: int) -> str:
    key = rel_path.lower()
    if key not in used:
        used.add(key)
        return rel_path
    p = Path(rel_path)
    alt = str(p.with_name(f"{p.stem} ({req_id}){p.suffix}")).replace("\\", "/")
    used.add(alt.lower())
    return alt


def _track_from_record(record: MusicRequestRecord) -> CatalogTrack:
    if record.catalog_metadata is not None:
        base = record.catalog_metadata.model_copy(deep=True)
    else:
        base = CatalogTrack(
            provider="library",
            title=record.title or record.query,
            artist=record.artist or "Unknown Artist",
        )
    base.title = record.title or base.title
    base.artist = record.artist or base.artist
    base.album_artist = record.album_artist or base.album_artist or base.artist
    base.album = record.album or base.album or f"{base.title} - Single"
    base.year = record.year or base.year
    base.genre = record.genre or base.genre
    base.track_number = record.track_number or base.track_number or 1
    base.track_count = record.track_count or base.track_count or 1
    base.disc_number = record.disc_number or base.disc_number or 1
    base.disc_count = record.disc_count or base.disc_count or 1
    return base


async def resolve_player_mp3_for_record(
    *,
    db: Database,
    settings: Settings,
    family: FamilyRecord,
    record: MusicRequestRecord,
) -> Optional[Path]:
    """Ensure a completed request has a valid offline-MP3-player-ready .mp3 file."""
    if record.mp3_cache_path:
        cached = Path(record.mp3_cache_path)
        if cached.is_file() and cached.stat().st_size > 0:
            return cached

    if not record.file_path:
        return None
    src = Path(record.file_path)
    if not src.is_file():
        return None

    if src.suffix.lower() == ".mp3":
        return src

    lyrics_obj = LyricsResult(plain_lyrics=record.lyrics_text) if record.lyrics_text else None
    mp3_path = await ensure_player_mp3(
        source_path=src,
        cache_dir=settings.mp3_cache_dir,
        track=_track_from_record(record),
        bitrate=family.mp3_bitrate,
        lyrics=lyrics_obj,
    )
    db.update_request(record.id, mp3_cache_path=str(mp3_path))
    return mp3_path


def find_lrc_for_record(record: MusicRequestRecord) -> Optional[Path]:
    if not record.file_path:
        return None
    lrc = Path(record.file_path).with_suffix(".lrc")
    return lrc if lrc.is_file() else None


async def build_export_manifest(
    *,
    db: Database,
    settings: Settings,
    family: FamilyRecord,
    kid_id: Optional[int] = None,
    unsynced_only: bool = False,
    include_kid_subfolders: bool = False,
) -> list[ExportTrackManifestItem]:
    records = db.list_requests(
        family_id=family.id,
        kid_id=kid_id,
        status=RequestStatus.COMPLETED,
        unsynced_only=unsynced_only,
        limit=1000,
    )
    # Chronological order so oldest/track order feels natural
    records.reverse()

    used_paths: set[str] = set()
    items: list[ExportTrackManifestItem] = []

    for rec in records:
        mp3_path = await resolve_player_mp3_for_record(
            db=db, settings=settings, family=family, record=rec
        )
        if mp3_path is None or not mp3_path.is_file():
            continue

        layout = _effective_layout(family, rec.kid_id or kid_id)
        prefix = rec.requester_name if include_kid_subfolders else ""
        rel_path = _deduplicate_path(
            compute_export_relative_path(rec, layout, kid_prefix=prefix),
            used_paths,
            rec.id,
        )

        lrc_rel = ""
        lrc_url = ""
        if family.include_lrc_on_export and find_lrc_for_record(rec) is not None:
            lrc_rel = str(Path(rel_path).with_suffix(".lrc")).replace("\\", "/")
            lrc_url = f"/api/export/track/{rec.id}/lrc"

        try:
            size_bytes = mp3_path.stat().st_size
        except OSError:
            size_bytes = 0

        items.append(
            ExportTrackManifestItem(
                request_id=rec.id,
                kid_id=rec.kid_id,
                requester_name=rec.requester_name,
                title=rec.title or rec.query,
                artist=rec.artist or "Unknown Artist",
                album=rec.album,
                relative_path=rel_path,
                lrc_relative_path=lrc_rel,
                download_url=f"/api/export/track/{rec.id}",
                lrc_download_url=lrc_url,
                file_size_bytes=size_bytes,
                synced=rec.synced_to_player_at is not None,
                synced_to_player_at=rec.synced_to_player_at,
            )
        )

    return items


async def build_export_zip(
    *,
    db: Database,
    settings: Settings,
    family: FamilyRecord,
    kid_id: Optional[int] = None,
    unsynced_only: bool = True,
) -> tuple[Path, list[int]]:
    """Build a ZIP archive of MP3s formatted for the offline player; returns (zip_path, request_ids)."""
    manifest = await build_export_manifest(
        db=db,
        settings=settings,
        family=family,
        kid_id=kid_id,
        unsynced_only=unsynced_only,
        include_kid_subfolders=(kid_id is None and len(family.kids) > 1),
    )

    tmp_dir = settings.tmp_dir / "exports"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"pockettunes_{family.slug}_", suffix=".zip", dir=tmp_dir)
    Path(tmp_name).unlink(missing_ok=True)
    zip_path = Path(tmp_name)

    included_ids: list[int] = []
    with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_STORED) as zf:
        for item in manifest:
            rec = db.get_request(item.request_id, family_id=family.id)
            if rec is None:
                continue
            mp3_path = await resolve_player_mp3_for_record(
                db=db, settings=settings, family=family, record=rec
            )
            if mp3_path and mp3_path.is_file():
                zf.write(mp3_path, arcname=item.relative_path)
                included_ids.append(rec.id)
                if item.lrc_relative_path:
                    lrc = find_lrc_for_record(rec)
                    if lrc and lrc.is_file():
                        zf.write(lrc, arcname=item.lrc_relative_path)

    return zip_path, included_ids
