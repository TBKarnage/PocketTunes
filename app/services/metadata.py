from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from mutagen.id3 import (
    APIC,
    COMM,
    ID3,
    ID3NoHeaderError,
    TALB,
    TCON,
    TDRC,
    TIT2,
    TPE1,
    TPE2,
    TPOS,
    TRCK,
    TXXX,
    TYER,
    USLT,
)
from mutagen.mp4 import MP4, MP4Cover
from PIL import Image

from app.models import CatalogTrack, ExplicitVerdict
from app.services.http_client import make_async_client
from app.services.lyrics import LyricsResult

logger = logging.getLogger(__name__)

_ILLEGAL_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@dataclass
class PlexTrackPaths:
    artist_dir: Path
    album_dir: Path
    audio_path: Path
    cover_path: Path
    lrc_path: Path


def sanitize_filename_part(value: str, fallback: str = "Unknown") -> str:
    cleaned = _ILLEGAL_CHARS_RE.sub("_", value or "")
    cleaned = cleaned.replace("..", "_")
    cleaned = " ".join(cleaned.split()).strip(" .")
    return cleaned[:120] if cleaned else fallback


def compute_plex_paths(
    music_dir: Path,
    track: CatalogTrack,
    *,
    ext: str = ".mp3",
) -> PlexTrackPaths:
    album_artist = sanitize_filename_part(track.album_artist or track.artist, "Unknown Artist")
    album_name = sanitize_filename_part(track.album or f"{track.title} - Single", "Singles")
    year = track.year.strip() if track.year and track.year.strip().isdigit() else ""
    album_folder = f"{album_name} ({year})" if year else album_name

    track_title = sanitize_filename_part(track.title, "Untitled")
    track_num = max(1, int(track.track_number or 1))
    disc_num = max(1, int(track.disc_number or 1))
    disc_count = max(1, int(track.disc_count or 1))

    if disc_count > 1 or disc_num > 1:
        stem = f"{disc_num}-{track_num:02d} - {track_title}"
    else:
        stem = f"{track_num:02d} - {track_title}"

    norm_ext = ext if ext.startswith(".") else f".{ext}"
    artist_dir = music_dir / album_artist
    album_dir = artist_dir / album_folder
    return PlexTrackPaths(
        artist_dir=artist_dir,
        album_dir=album_dir,
        audio_path=album_dir / f"{stem}{norm_ext}",
        cover_path=album_dir / "cover.jpg",
        lrc_path=album_dir / f"{stem}.lrc",
    )


def prepare_player_artwork(raw: bytes, max_dim: int = 500) -> Optional[bytes]:
    """Convert cover art to a baseline RGB JPEG <= max_dim x max_dim for MP3 player compatibility."""
    if not raw:
        return None
    try:
        with Image.open(io.BytesIO(raw)) as img:
            rgb = img.convert("RGB")
            if rgb.width > max_dim or rgb.height > max_dim:
                rgb.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=88, progressive=False, optimize=True)
            return buf.getvalue()
    except Exception as exc:
        logger.debug("Could not normalize player artwork: %s", exc)
        return None


async def fetch_artwork_bytes(
    artwork_url: str,
    fallback_url: str = "",
) -> Optional[tuple[bytes, int]]:
    for url in (artwork_url, fallback_url):
        if not url:
            continue
        try:
            async with make_async_client(timeout=12.0, follow_redirects=True) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                raw = resp.content
            if not raw:
                continue
            with Image.open(io.BytesIO(raw)) as img:
                fmt = (img.format or "").upper()
                if fmt == "PNG":
                    return raw, MP4Cover.FORMAT_PNG
                if fmt in {"JPEG", "JPG"}:
                    return raw, MP4Cover.FORMAT_JPEG
                buf = io.BytesIO()
                img.convert("RGB").save(buf, format="JPEG", quality=92)
                return buf.getvalue(), MP4Cover.FORMAT_JPEG
        except Exception as exc:
            logger.debug("Artwork fetch failed for %s: %s", url, exc)
    return None


def tag_mp3_file(
    *,
    audio_path: Path,
    track: CatalogTrack,
    lyrics: Optional[LyricsResult] = None,
    artwork: Optional[tuple[bytes, int]] = None,
    source_note: str = "Added via PocketTunes",
) -> None:
    """Write ID3v2.3 tags + 500x500 baseline JPEG cover art for maximum offline MP3 player compatibility."""
    try:
        tags = ID3(str(audio_path))
    except ID3NoHeaderError:
        tags = ID3()

    tags.delall("TIT2")
    tags.delall("TPE1")
    tags.delall("TPE2")
    tags.delall("TALB")
    tags.delall("TDRC")
    tags.delall("TYER")
    tags.delall("TCON")
    tags.delall("TRCK")
    tags.delall("TPOS")
    tags.delall("COMM")
    tags.delall("USLT")
    tags.delall("APIC")

    tags.add(TIT2(encoding=3, text=track.title))
    tags.add(TPE1(encoding=3, text=track.artist))
    tags.add(TPE2(encoding=3, text=track.album_artist or track.artist))
    tags.add(TALB(encoding=3, text=track.album or f"{track.title} - Single"))

    if track.year:
        tags.add(TYER(encoding=3, text=track.year[:4]))
        tags.add(TDRC(encoding=3, text=track.year))
    if track.genre:
        tags.add(TCON(encoding=3, text=track.genre))

    track_num = max(1, int(track.track_number or 1))
    track_total = max(track_num, int(track.track_count or 1))
    tags.add(TRCK(encoding=3, text=f"{track_num}/{track_total}"))

    disc_num = max(1, int(track.disc_number or 1))
    disc_total = max(disc_num, int(track.disc_count or 1))
    tags.add(TPOS(encoding=3, text=f"{disc_num}/{disc_total}"))

    tags.add(COMM(encoding=3, lang="eng", desc="", text=source_note))

    if lyrics:
        lyric_text = (lyrics.plain_lyrics or lyrics.synced_lyrics or "").strip()
        if lyric_text:
            tags.add(USLT(encoding=3, lang="eng", desc="", text=lyric_text))

    if track.musicbrainz_recording_id:
        tags.add(
            TXXX(encoding=3, desc="MusicBrainz Track Id", text=track.musicbrainz_recording_id)
        )
    if track.musicbrainz_release_id:
        tags.add(
            TXXX(encoding=3, desc="MusicBrainz Album Id", text=track.musicbrainz_release_id)
        )

    if artwork:
        art_bytes, _ = artwork
        player_jpeg = prepare_player_artwork(art_bytes, max_dim=500)
        if player_jpeg:
            tags.add(
                APIC(
                    encoding=3,
                    mime="image/jpeg",
                    type=3,  # Front cover
                    desc="Cover",
                    data=player_jpeg,
                )
            )

    tags.save(str(audio_path), v2_version=3)


def tag_m4a_file(
    *,
    audio_path: Path,
    track: CatalogTrack,
    lyrics: Optional[LyricsResult] = None,
    artwork: Optional[tuple[bytes, int]] = None,
    source_note: str = "Added via PocketTunes",
) -> None:
    mp4 = MP4(str(audio_path))
    if mp4.tags is None:
        mp4.add_tags()

    tags = mp4.tags
    tags["\xa9nam"] = [track.title]
    tags["\xa9ART"] = [track.artist]
    tags["aART"] = [track.album_artist or track.artist]
    tags["\xa9alb"] = [track.album or f"{track.title} - Single"]

    if track.year:
        tags["\xa9day"] = [track.year]
    if track.genre:
        tags["\xa9gen"] = [track.genre]

    track_num = max(1, int(track.track_number or 1))
    track_total = max(track_num, int(track.track_count or 1))
    tags["trkn"] = [(track_num, track_total)]

    disc_num = max(1, int(track.disc_number or 1))
    disc_total = max(disc_num, int(track.disc_count or 1))
    tags["disk"] = [(disc_num, disc_total)]

    if track.explicit_verdict in {ExplicitVerdict.CLEAN, ExplicitVerdict.CLEANED_EDIT}:
        tags["rtng"] = [2]
    else:
        tags["rtng"] = [0]

    tags["\xa9cmt"] = [source_note]

    if lyrics:
        lyric_text = (lyrics.plain_lyrics or lyrics.synced_lyrics or "").strip()
        if lyric_text:
            tags["\xa9lyr"] = [lyric_text]

    if track.musicbrainz_recording_id:
        tags["----:com.apple.iTunes:MusicBrainz Track Id"] = [
            track.musicbrainz_recording_id.encode("utf-8")
        ]
    if track.musicbrainz_release_id:
        tags["----:com.apple.iTunes:MusicBrainz Album Id"] = [
            track.musicbrainz_release_id.encode("utf-8")
        ]

    if artwork:
        art_bytes, art_format = artwork
        tags["covr"] = [MP4Cover(art_bytes, imageformat=art_format)]

    mp4.save()


def install_track_into_plex(
    *,
    staged_audio_path: Path,
    music_dir: Path,
    track: CatalogTrack,
    lyrics: Optional[LyricsResult] = None,
    artwork: Optional[tuple[bytes, int]] = None,
) -> PlexTrackPaths:
    ext = staged_audio_path.suffix.lower() or ".mp3"
    paths = compute_plex_paths(music_dir, track, ext=ext)
    paths.album_dir.mkdir(parents=True, exist_ok=True)

    if ext == ".mp3":
        tag_mp3_file(
            audio_path=staged_audio_path,
            track=track,
            lyrics=lyrics,
            artwork=artwork,
        )
    elif ext in {".m4a", ".mp4"}:
        tag_m4a_file(
            audio_path=staged_audio_path,
            track=track,
            lyrics=lyrics,
            artwork=artwork,
        )

    shutil.move(str(staged_audio_path), str(paths.audio_path))

    if artwork and not paths.cover_path.exists():
        art_bytes, art_format = artwork
        try:
            if art_format == MP4Cover.FORMAT_JPEG:
                paths.cover_path.write_bytes(art_bytes)
            else:
                with Image.open(io.BytesIO(art_bytes)) as img:
                    img.convert("RGB").save(paths.cover_path, format="JPEG", quality=92)
        except Exception as exc:
            logger.debug("Could not write album cover.jpg: %s", exc)

    if lyrics and lyrics.synced_lyrics:
        try:
            paths.lrc_path.write_text(lyrics.synced_lyrics, encoding="utf-8")
        except Exception as exc:
            logger.debug("Could not write sidecar .lrc lyrics: %s", exc)

    return paths


def _transcode_to_mp3_sync(source_path: Path, dest_path: Path, bitrate: int = 320) -> Path:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(".tmp.mp3")
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(source_path),
        "-vn",
        "-c:a",
        "libmp3lame",
        "-b:a",
        f"{max(128, min(320, int(bitrate)))}k",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-id3v2_version",
        "3",
        str(tmp_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not tmp_path.exists():
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg MP3 transcode failed: {proc.stderr[-300:]}")
    tmp_path.replace(dest_path)
    return dest_path


async def ensure_player_mp3(
    *,
    source_path: Path,
    cache_dir: Path,
    track: CatalogTrack,
    bitrate: int = 320,
    lyrics: Optional[LyricsResult] = None,
    artwork: Optional[tuple[bytes, int]] = None,
) -> Path:
    """Return an offline-MP3-player-ready ID3v2.3 CBR MP3, transcoding & caching FLAC/M4A if needed."""
    if not source_path.is_file():
        raise FileNotFoundError(f"Source audio not found: {source_path}")

    if source_path.suffix.lower() == ".mp3":
        return source_path

    stat = source_path.stat()
    cache_key = hashlib.sha256(
        f"{source_path.resolve()}::{stat.st_mtime_ns}::{bitrate}".encode("utf-8")
    ).hexdigest()[:24]
    cached_mp3 = cache_dir / f"{cache_key}.mp3"
    if cached_mp3.is_file() and cached_mp3.stat().st_size > 0:
        return cached_mp3

    await asyncio.to_thread(_transcode_to_mp3_sync, source_path, cached_mp3, bitrate)
    if artwork is None:
        cover_file = source_path.parent / "cover.jpg"
        if cover_file.is_file():
            artwork = (cover_file.read_bytes(), MP4Cover.FORMAT_JPEG)
    await asyncio.to_thread(
        tag_mp3_file,
        audio_path=cached_mp3,
        track=track,
        lyrics=lyrics,
        artwork=artwork,
        source_note="Exported for MP3 player via PocketTunes",
    )
    return cached_mp3
