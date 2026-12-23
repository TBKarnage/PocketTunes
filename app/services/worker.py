from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path
from typing import Optional

from app.config import Settings, resolve_public_base_url
from app.database import Database
from app.models import (
    AcquisitionSource,
    AgeTier,
    CatalogTrack,
    ExplicitVerdict,
    FamilyRecord,
    MusicRequestCreate,
    MusicRequestRecord,
    RequestSource,
    RequestStatus,
)
from app.services.catalog import enrich_with_musicbrainz
from app.services.downloader import UnsafeDownloadCandidateError, search_and_download_track
from app.services.google_cast import announce_on_google_home
from app.services.google_keep import (
    fetch_unchecked_keep_requests,
    update_keep_item_status,
)
from app.services.library_index import find_existing_library_track, scan_music_library
from app.services.lidarr import try_acquire_via_lidarr
from app.services.lyrics import fetch_lyrics
from app.services.metadata import (
    ensure_player_mp3,
    fetch_artwork_bytes,
    install_track_into_plex,
)
from app.services.notifications import (
    notify_pending_approval_request,
    notify_song_ready_to_sync,
    run_due_digests,
)
from app.services.plex import trigger_library_scan
from app.services.request_pipeline import resolve_kid_and_age_tier, submit_music_request
from app.services.safety import find_profanity_matches

logger = logging.getLogger(__name__)


def _build_track_from_record(record: MusicRequestRecord) -> CatalogTrack:
    if record.catalog_metadata is not None:
        base = record.catalog_metadata.model_copy(deep=True)
    else:
        base = CatalogTrack(
            provider="manual",
            title=record.title or record.query,
            artist=record.artist or "Unknown Artist",
            explicit_verdict=record.explicit_verdict,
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
    base.duration_sec = record.duration_sec or base.duration_sec
    base.artwork_url = record.artwork_url or base.artwork_url
    base.preview_url = record.preview_url or base.preview_url
    base.explicit_verdict = record.explicit_verdict
    return base


class BackgroundWorker:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    def wake(self) -> None:
        self._wake_event.set()

    def start(self) -> None:
        self.db.requeue_interrupted_jobs()
        self._tasks = [
            asyncio.create_task(self._initial_library_scan(), name="pockettunes-library-scan"),
            asyncio.create_task(self._download_loop(), name="pockettunes-downloader"),
            asyncio.create_task(self._digest_loop(), name="pockettunes-digest-scheduler"),
            asyncio.create_task(self._keep_poll_loop(), name="pockettunes-keep-poller"),
        ]

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _initial_library_scan(self) -> None:
        try:
            count = await scan_music_library(self.db, self.settings.music_dir)
            logger.info("Indexed %d existing tracks in %s", count, self.settings.music_dir)
        except Exception as exc:
            logger.warning("Initial music library scan failed: %s", exc)

    async def _maybe_announce(self, message: str) -> None:
        raw_global = self.db.get_global_settings_dict()
        if not raw_global.get("google_cast_enabled"):
            return
        base_url = resolve_public_base_url(
            str(raw_global.get("public_base_url") or self.settings.public_base_url),
            self.settings.port,
        )
        try:
            await announce_on_google_home(
                message=message,
                tts_dir=self.settings.tts_dir,
                public_base_url=base_url,
                devices=list(raw_global.get("google_cast_devices") or []),
            )
        except Exception as exc:
            logger.warning("Google Home announcement failed: %s", exc)

    async def _maybe_scan_plex(self, album_dir: Path) -> bool:
        raw_global = self.db.get_global_settings_dict()
        plex_token = str(raw_global.get("plex_token") or "")
        plex_url = str(raw_global.get("plex_url") or "")
        if not plex_url or not plex_token:
            return False
        try:
            return await trigger_library_scan(
                plex_url=plex_url,
                plex_token=plex_token,
                section_id=str(raw_global.get("plex_music_section_id") or ""),
                album_dir=album_dir,
                local_music_dir=self.settings.music_dir,
                plex_library_path_prefix=str(raw_global.get("plex_library_path_prefix") or ""),
            )
        except Exception as exc:
            logger.warning("Plex scan failed: %s", exc)
            return False

    async def _finalize_existing_file(
        self,
        *,
        record: MusicRequestRecord,
        family: FamilyRecord,
        track: CatalogTrack,
        existing_path: Path,
        acquisition_source: AcquisitionSource,
        lidarr_album_id: int = 0,
    ) -> None:
        mp3_cache_path = ""
        if existing_path.suffix.lower() != ".mp3":
            try:
                cached = await ensure_player_mp3(
                    source_path=existing_path,
                    cache_dir=self.settings.mp3_cache_dir,
                    track=track,
                    bitrate=family.mp3_bitrate,
                )
                mp3_cache_path = str(cached)
            except Exception as exc:
                logger.warning("Could not pre-transcode %s to MP3: %s", existing_path, exc)

        plex_scanned = False
        if acquisition_source == AcquisitionSource.LIDARR:
            plex_scanned = await self._maybe_scan_plex(existing_path.parent)

        detail = (
            "Matched from existing Plex library"
            if acquisition_source == AcquisitionSource.LIBRARY_HIT
            else "Acquired via Lidarr & ready to sync"
        )
        updated = self.db.update_request(
            record.id,
            status=RequestStatus.COMPLETED,
            status_detail=detail,
            title=track.title,
            artist=track.artist,
            album_artist=track.album_artist or track.artist,
            album=track.album,
            year=track.year,
            genre=track.genre,
            duration_sec=track.duration_sec,
            artwork_url=track.artwork_url,
            acquisition_source=acquisition_source.value,
            lidarr_album_id=lidarr_album_id,
            file_path=str(existing_path),
            mp3_cache_path=mp3_cache_path,
            plex_scanned=plex_scanned,
            catalog_metadata=track,
        )
        if updated:
            await notify_song_ready_to_sync(
                db=self.db, settings=self.settings, family=family, record=updated
            )

    async def process_one_request(self, record: MusicRequestRecord) -> None:
        family = self.db.get_family(record.family_id)
        if family is None:
            self.db.update_request(
                record.id,
                status=RequestStatus.FAILED,
                status_detail="Family no longer exists",
            )
            return

        _, age_tier, _ = resolve_kid_and_age_tier(family, record.kid_id, record.requester_name)
        raw_global = self.db.get_global_settings_dict()
        staging_dir = self.settings.tmp_dir / f"req_{record.id}"
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True, exist_ok=True)

        track = _build_track_from_record(record)
        parent_override = (
            "Approved by parent" in record.status_detail
            or "override" in record.status_detail.lower()
            or record.source in {RequestSource.PARENT, RequestSource.BULK}
        )

        try:
            # 1. Smart Library Hit Check (avoid re-downloading tracks already in Plex/Lidarr library)
            if not record.source_url and track.artist and track.title:
                existing = find_existing_library_track(
                    self.db, track, max_duration_diff_sec=family.max_duration_diff_sec + 10
                )
                if existing is not None:
                    await self._finalize_existing_file(
                        record=record,
                        family=family,
                        track=track,
                        existing_path=existing,
                        acquisition_source=AcquisitionSource.LIBRARY_HIT,
                    )
                    return

            # 2. Optional Lidarr (*arr) Smart Hybrid Acquisition
            if (
                not record.source_url
                and bool(raw_global.get("lidarr_enabled"))
                and str(raw_global.get("lidarr_url") or "").strip()
                and str(raw_global.get("lidarr_api_key") or "").strip()
                and track.artist
                and track.explicit_verdict != ExplicitVerdict.CLEANED_EDIT
            ):
                self.db.update_request(
                    record.id,
                    status=RequestStatus.SEARCHING_LIDARR,
                    status_detail="Requesting studio track via Lidarr (*arr)...",
                )
                lidarr_res = await try_acquire_via_lidarr(
                    db=self.db,
                    music_dir=self.settings.music_dir,
                    track=track,
                    lidarr_url=str(raw_global.get("lidarr_url") or ""),
                    lidarr_api_key=str(raw_global.get("lidarr_api_key") or ""),
                    quality_profile_id=int(raw_global.get("lidarr_quality_profile_id") or 1),
                    metadata_profile_id=int(raw_global.get("lidarr_metadata_profile_id") or 1),
                    root_folder=str(raw_global.get("lidarr_root_folder") or "/music"),
                    timeout_sec=int(raw_global.get("lidarr_timeout_sec") or 180),
                    on_album_queued=lambda alb_id: self.db.update_request(
                        record.id, lidarr_album_id=alb_id
                    ),
                )
                if lidarr_res is not None:
                    await self._finalize_existing_file(
                        record=record,
                        family=family,
                        track=track,
                        existing_path=lidarr_res.audio_path,
                        acquisition_source=AcquisitionSource.LIDARR,
                        lidarr_album_id=lidarr_res.lidarr_album_id,
                    )
                    return

            # 3. Primary / Fallback yt-dlp Clean CBR MP3 Download
            self.db.update_request(
                record.id,
                status=RequestStatus.DOWNLOADING,
                status_detail="Finding clean studio audio via yt-dlp...",
            )
            downloaded = await search_and_download_track(
                staging_dir=staging_dir,
                track=track if record.catalog_metadata else None,
                fallback_query=f"{track.artist} {track.title}".strip() or record.query,
                source_url=record.source_url or None,
                max_duration_diff_sec=family.max_duration_diff_sec,
                max_track_duration_sec=family.max_track_duration_sec,
                blocked_words=family.blocked_words,
                age_tier=age_tier,
                allow_unverified_override=parent_override,
                mp3_bitrate=family.mp3_bitrate,
            )

            self.db.update_request(
                record.id,
                status=RequestStatus.TAGGING,
                status_detail="Embedding ID3v2.3 MP3 tags, cover art, and lyrics...",
                youtube_url=downloaded.youtube_url,
                youtube_title=downloaded.youtube_title,
                duration_sec=track.duration_sec or downloaded.duration_sec,
            )

            if track.artist == "Unknown Artist" and downloaded.youtube_channel:
                track.artist = downloaded.youtube_channel.removesuffix(" - Topic").strip()
                track.album_artist = track.artist

            track = await enrich_with_musicbrainz(track)
            lyrics = await fetch_lyrics(
                artist=track.artist,
                title=track.title,
                album=track.album,
                duration_sec=track.duration_sec or downloaded.duration_sec,
            )

            # Defense-in-depth lyrics check before installing to Plex library
            lyric_text = (lyrics.plain_lyrics or lyrics.synced_lyrics) if lyrics else ""
            if not parent_override and lyric_text and age_tier != AgeTier.UNRESTRICTED:
                lyric_hits = find_profanity_matches(
                    lyric_text, family.blocked_words, age_tier=age_tier
                )
                if lyric_hits:
                    reason = f"Explicit or mature language detected in lyrics ({', '.join(lyric_hits)})"
                    logger.info("Blocking request %s before Plex install: %s", record.id, reason)
                    self.db.update_request(
                        record.id,
                        status=RequestStatus.BLOCKED,
                        status_detail=reason,
                        explicit_verdict=ExplicitVerdict.EXPLICIT,
                        safety_reasons=[reason],
                        flagged_words=lyric_hits,
                        lyrics_text=lyric_text,
                    )
                    if record.keep_item_id:
                        await update_keep_item_status(
                            email=str(raw_global.get("google_keep_email") or ""),
                            master_token=str(raw_global.get("google_keep_master_token") or ""),
                            list_name=str(raw_global.get("google_keep_list_name") or "Music Requests"),
                            item_id=record.keep_item_id,
                            check_off=True,
                            status_tag="Blocked",
                        )
                    await self._maybe_announce(
                        f"Sorry, {track.title} could not be added because explicit lyrics were detected."
                    )
                    return

            artwork = await fetch_artwork_bytes(
                track.artwork_url,
                fallback_url=downloaded.thumbnail_url,
            )

            plex_paths = install_track_into_plex(
                staged_audio_path=downloaded.audio_path,
                music_dir=self.settings.music_dir,
                track=track,
                lyrics=lyrics,
                artwork=artwork,
            )

            # Update library index so future families get an instant library hit
            await scan_music_library(self.db, plex_paths.album_dir)
            plex_scanned = await self._maybe_scan_plex(plex_paths.album_dir)

            final_artwork_url = track.artwork_url or downloaded.thumbnail_url
            updated = self.db.update_request(
                record.id,
                status=RequestStatus.COMPLETED,
                status_detail="Added to Plex library & ready for MP3 player",
                title=track.title,
                artist=track.artist,
                album_artist=track.album_artist or track.artist,
                album=track.album,
                year=track.year,
                genre=track.genre,
                duration_sec=track.duration_sec or downloaded.duration_sec,
                artwork_url=final_artwork_url,
                acquisition_source=AcquisitionSource.YTDLP.value,
                file_path=str(plex_paths.audio_path),
                lyrics_text=lyric_text,
                lyrics_embedded=bool(lyric_text),
                plex_scanned=plex_scanned,
                catalog_metadata=track,
            )

            if record.keep_item_id:
                await update_keep_item_status(
                    email=str(raw_global.get("google_keep_email") or ""),
                    master_token=str(raw_global.get("google_keep_master_token") or ""),
                    list_name=str(raw_global.get("google_keep_list_name") or "Music Requests"),
                    item_id=record.keep_item_id,
                    check_off=True,
                    status_tag="Added",
                )

            if updated:
                await notify_song_ready_to_sync(
                    db=self.db, settings=self.settings, family=family, record=updated
                )

            if record.source not in {RequestSource.PARENT, RequestSource.BULK}:
                await self._maybe_announce(
                    f"Added {track.title} by {track.artist} to PocketTunes!"
                )

        except UnsafeDownloadCandidateError as exc:
            logger.info("Candidate rejected for request %s: %s", record.id, exc)
            if not parent_override:
                updated = self.db.update_request(
                    record.id,
                    status=RequestStatus.PENDING_APPROVAL,
                    status_detail=f"{exc} — sent to Parent Approval",
                )
                if updated:
                    await notify_pending_approval_request(
                        db=self.db, settings=self.settings, family=family, record=updated
                    )
            else:
                self.db.update_request(
                    record.id,
                    status=RequestStatus.FAILED,
                    status_detail=str(exc),
                )
        except Exception as exc:
            logger.exception("Processing failed for request %s: %s", record.id, exc)
            self.db.update_request(
                record.id,
                status=RequestStatus.FAILED,
                status_detail=f"Download failed: {exc}",
            )
            if record.keep_item_id:
                await update_keep_item_status(
                    email=str(raw_global.get("google_keep_email") or ""),
                    master_token=str(raw_global.get("google_keep_master_token") or ""),
                    list_name=str(raw_global.get("google_keep_list_name") or "Music Requests"),
                    item_id=record.keep_item_id,
                    check_off=False,
                    status_tag="Failed",
                )
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

    async def _download_loop(self) -> None:
        while not self._stop_event.is_set():
            record = self.db.claim_next_queued_request()
            if record is not None:
                await self.process_one_request(record)
                continue
            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                pass

    async def _digest_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await run_due_digests(self.db, self.settings)
            except Exception as exc:
                logger.warning("Digest scheduler error: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=60.0)
            except asyncio.TimeoutError:
                pass

    async def poll_keep_once(self) -> int:
        raw_global = self.db.get_global_settings_dict()
        if not raw_global.get("google_keep_enabled"):
            return 0
        email = str(raw_global.get("google_keep_email") or "")
        master_token = str(raw_global.get("google_keep_master_token") or "")
        list_name = str(raw_global.get("google_keep_list_name") or "Music Requests")
        if not email or not master_token or not list_name:
            return 0

        families = self.db.list_families()
        if not families:
            return 0
        home_family = families[0]

        entries = await fetch_unchecked_keep_requests(
            email=email,
            master_token=master_token,
            list_name=list_name,
        )
        created_count = 0
        for entry in entries:
            if self.db.has_seen_keep_item(entry.item_id):
                continue

            record, _ = await submit_music_request(
                db=self.db,
                settings=self.settings,
                family=home_family,
                payload=MusicRequestCreate(
                    query=entry.cleaned_query,
                    requester_name="Google Home",
                    source=RequestSource.GOOGLE_HOME,
                ),
                keep_item_id=entry.item_id,
            )
            self.db.mark_keep_item_seen(entry.item_id, entry.raw_text, record.id)
            created_count += 1

            if record.status == RequestStatus.QUEUED:
                self.wake()
                await update_keep_item_status(
                    email=email,
                    master_token=master_token,
                    list_name=list_name,
                    item_id=entry.item_id,
                    check_off=False,
                    status_tag="Queued",
                )
            elif record.status == RequestStatus.BLOCKED:
                await update_keep_item_status(
                    email=email,
                    master_token=master_token,
                    list_name=list_name,
                    item_id=entry.item_id,
                    check_off=True,
                    status_tag="Blocked",
                )
                await self._maybe_announce(
                    f"Sorry, {record.title or entry.cleaned_query} could not be added because it has explicit content."
                )
            elif record.status == RequestStatus.PENDING_APPROVAL:
                await update_keep_item_status(
                    email=email,
                    master_token=master_token,
                    list_name=list_name,
                    item_id=entry.item_id,
                    check_off=False,
                    status_tag="Waiting for parent",
                )
                await self._maybe_announce(
                    f"I sent {record.title or entry.cleaned_query} to a parent to check first."
                )
        return created_count

    async def _keep_poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.poll_keep_once()
            except Exception as exc:
                logger.warning("Google Keep poll error: %s", exc)
            raw_global = self.db.get_global_settings_dict()
            interval = max(15, int(raw_global.get("google_keep_poll_seconds") or 45))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=float(interval))
            except asyncio.TimeoutError:
                pass
