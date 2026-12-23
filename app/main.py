from __future__ import annotations

import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import (
    BackgroundTasks,
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.auth import (
    ACTIVE_FAMILY_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    create_session_token,
    extract_authenticated_email,
    is_parent_session_valid,
    require_parent_session,
)
from app.config import Settings, get_settings, resolve_public_base_url
from app.database import Database
from app.models import (
    AlbumDetailsResult,
    AlbumRequestCreate,
    AlbumRequestResponse,
    ApproveRequestPayload,
    AuthUser,
    BulkImportCommitRequest,
    BulkImportCommitResponse,
    BulkImportPreviewRequest,
    BulkImportPreviewResponse,
    CastAnnounceRequest,
    DeclineRequestPayload,
    ExplicitVerdict,
    ExportTrackManifestItem,
    FamilyCreate,
    FamilyRecord,
    FamilySettingsUpdate,
    GlobalSettingsUpdate,
    GlobalSettingsView,
    KidProfile,
    KidProfileCreate,
    KidProfileUpdate,
    LibraryCoverItem,
    MusicRequestCreate,
    MusicRequestRecord,
    ParentLoginRequest,
    PinChangeRequest,
    PushSubscriptionPayload,
    RequestCleanupPayload,
    RequestCleanupResponse,
    RequestSource,
    RequestStatus,
    SearchAlbumResult,
    SearchTrackResult,
    SyncMarkPayload,
    WebDavCredentialsResponse,
)
from app.services.artwork import (
    extract_local_cover,
    fetch_and_cache_artwork,
    is_allowed_artwork_url,
    list_library_covers,
    resolve_library_cover_path,
)
from app.services.bulk import preview_bulk_import
from app.services.catalog import (
    find_clean_alternative,
    get_album_tracks,
    get_similar_tracks,
    search_albums,
    search_catalog,
    search_tracks_by_lyrics,
)
from app.services.exporter import (
    build_export_manifest,
    build_export_zip,
    find_lrc_for_record,
    resolve_player_mp3_for_record,
)
from app.services.google_cast import announce_on_google_home, discover_cast_devices
from app.services.google_keep import update_keep_item_status
from app.services.library_index import scan_music_library
from app.services.lidarr import test_lidarr_connection
from app.services.lyrics import fetch_lyrics, fetch_lyrics_batch
from app.services.notifications import (
    ensure_vapid_keys,
    send_email,
    send_family_daily_digest,
    send_webhook_notification,
)
from app.services.plex import discover_music_sections, trigger_library_scan
from app.services.request_pipeline import (
    commit_bulk_import,
    resolve_kid_and_age_tier,
    submit_album_request,
    submit_music_request,
)
from app.services.safety import (
    assess_album,
    assess_request,
    extract_flagged_lyric_lines,
    find_profanity_matches,
)
from app.services.webdav import handle_webdav_request
from app.services.worker import BackgroundWorker

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
FALLBACK_ICON_PATH = STATIC_DIR / "icons" / "icon-192.png"
_TTS_FILENAME_RE = re.compile(r"^[a-f0-9]{32}\.mp3$")
_FINISHED_STATUSES = {
    RequestStatus.COMPLETED,
    RequestStatus.BLOCKED,
    RequestStatus.DECLINED,
    RequestStatus.FAILED,
}


def _cleanup_temp_file(path: Path) -> None:
    try:
        if path.exists():
            os.unlink(path)
    except OSError:
        pass


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    cfg = settings or get_settings()
    cfg.ensure_directories()
    session_secret = cfg.resolve_session_secret()

    db = Database(cfg.db_path)
    db.init_db(cfg)
    worker = BackgroundWorker(db=db, settings=cfg)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if cfg.enable_background_worker:
            worker.start()
        try:
            yield
        finally:
            await worker.stop()

    app = FastAPI(
        title="PocketTunes",
        version=__version__,
        description="Remote, family-safe music request & offline MP3 player portal for Lidarr & Plex",
        lifespan=lifespan,
    )
    app.state.db = db
    app.state.settings = cfg
    app.state.worker = worker
    app.state.session_secret = session_secret

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # ------------------------------------------------------------------
    # Auth & Multi-Family Context Helpers
    # ------------------------------------------------------------------

    def _resolve_context(request: Request) -> tuple[AuthUser, FamilyRecord]:
        email = extract_authenticated_email(request, cfg)
        if not email:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "error": "AUTH_REQUIRED",
                    "message": "Valid Cloudflare Access session required.",
                    "auth_mode": cfg.auth_mode,
                },
            )

        is_super = (email in cfg.admin_email_list) or (
            cfg.auth_mode == "dev" and email == cfg.dev_user_email.lower()
        )
        all_families = db.list_families()
        if is_super:
            allowed_families = all_families
        else:
            allowed_families = [
                f for f in all_families if email in [e.lower() for e in f.parent_emails]
            ]

        if not allowed_families:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error": "FAMILY_NOT_ASSIGNED",
                    "message": f"'{email}' is signed in via Cloudflare Access, but is not assigned to a PocketTunes family yet. Ask the server admin to add your email.",
                },
            )

        requested_fid = (
            request.headers.get("x-family-id")
            or request.query_params.get("family_id")
            or request.cookies.get(ACTIVE_FAMILY_COOKIE_NAME)
        )
        active_family = allowed_families[0]
        if requested_fid and str(requested_fid).isdigit():
            fid_int = int(requested_fid)
            match = next((f for f in allowed_families if f.id == fid_int), None)
            if match is not None:
                active_family = match

        user = AuthUser(
            email=email,
            role="super_admin" if is_super else "family",
            auth_mode=cfg.auth_mode,
            family_ids=[f.id for f in allowed_families],
            active_family_id=active_family.id,
        )
        return user, active_family

    def _require_super_admin(request: Request) -> tuple[AuthUser, FamilyRecord]:
        user, family = _resolve_context(request)
        if user.role != "super_admin":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Super-Admin privileges required.",
            )
        return user, family

    def _require_parent(request: Request) -> tuple[AuthUser, FamilyRecord]:
        user, family = _resolve_context(request)
        require_parent_session(request, session_secret, family.id)
        return user, family

    # ------------------------------------------------------------------
    # Static Frontend & Health
    # ------------------------------------------------------------------

    @app.get("/", include_in_schema=False)
    async def serve_index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def serve_manifest() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "manifest.webmanifest",
            media_type="application/manifest+json",
        )

    @app.get("/sw.js", include_in_schema=False)
    async def serve_sw() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "sw.js",
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "app": cfg.app_name, "version": __version__}

    # ------------------------------------------------------------------
    # Built-In Read-Only Per-Family WebDAV (Basic Auth)
    # ------------------------------------------------------------------

    @app.api_route(
        "/webdav/{family_slug}",
        methods=["OPTIONS", "PROPFIND", "GET", "HEAD", "PUT", "DELETE", "MKCOL", "MOVE", "COPY"],
        include_in_schema=False,
    )
    @app.api_route(
        "/webdav/{family_slug}/{subpath:path}",
        methods=["OPTIONS", "PROPFIND", "GET", "HEAD", "PUT", "DELETE", "MKCOL", "MOVE", "COPY"],
        include_in_schema=False,
    )
    async def webdav_route(
        family_slug: str, request: Request, subpath: str = ""
    ) -> Response:
        return await handle_webdav_request(
            request=request,
            db=db,
            settings=cfg,
            family_slug=family_slug,
            subpath=subpath,
        )

    # ------------------------------------------------------------------
    # Bootstrap & Parent PIN Session
    # ------------------------------------------------------------------

    @app.get("/api/bootstrap")
    async def bootstrap(request: Request) -> dict:
        user, family = _resolve_context(request)
        is_parent = is_parent_session_valid(request, session_secret, family.id)
        pending = db.list_requests(
            family_id=family.id,
            status=RequestStatus.PENDING_APPROVAL,
            limit=300,
        )
        completed_unsynced = db.list_requests(
            family_id=family.id,
            status=RequestStatus.COMPLETED,
            unsynced_only=True,
            limit=500,
        )
        completed_total = db.list_requests(
            family_id=family.id,
            status=RequestStatus.COMPLETED,
            limit=500,
        )
        global_view = db.get_global_settings_view()
        vapid_public = ensure_vapid_keys(cfg.vapid_keys_path)["public_key"]

        available_families = []
        if user.role == "super_admin" or len(user.family_ids) > 1:
            for f in db.list_families():
                if f.id in user.family_ids:
                    available_families.append(
                        {"id": f.id, "slug": f.slug, "name": f.name}
                    )

        return {
            "app_name": cfg.app_name,
            "version": __version__,
            "user": user.model_dump(),
            "family": family.model_dump(mode="json"),
            "available_families": available_families,
            "parent_authenticated": is_parent,
            "parent_pin_is_default": family.parent_pin_is_default if is_parent else False,
            "pending_approval_count": len(pending),
            "unsynced_count": len(completed_unsynced),
            "completed_count": len(completed_total),
            "lidarr_enabled": global_view.lidarr_enabled,
            "smtp_configured": bool(global_view.smtp_host),
            "google_keep_enabled": global_view.google_keep_enabled,
            "google_cast_enabled": global_view.google_cast_enabled,
            "vapid_public_key": vapid_public,
        }

    @app.post("/api/family/select/{family_id}")
    async def select_active_family(family_id: int, request: Request, response: Response) -> dict:
        user, _ = _resolve_context(request)
        if family_id not in user.family_ids:
            raise HTTPException(status_code=403, detail="Access denied to that family")
        response.set_cookie(
            key=ACTIVE_FAMILY_COOKIE_NAME,
            value=str(family_id),
            max_age=60 * 60 * 24 * 30,
            httponly=False,
            samesite="lax",
        )
        return {"active_family_id": family_id}

    @app.post("/api/parent/login")
    async def parent_login(payload: ParentLoginRequest, request: Request) -> JSONResponse:
        _, family = _resolve_context(request)
        if not db.verify_family_pin(family.id, payload.pin):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect Parent PIN",
            )
        token = create_session_token(session_secret, family_id=family.id)
        resp = JSONResponse(
            {
                "authenticated": True,
                "family_id": family.id,
                "pin_is_default": family.parent_pin_is_default,
            }
        )
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
        )
        return resp

    @app.post("/api/parent/logout")
    async def parent_logout() -> JSONResponse:
        resp = JSONResponse({"authenticated": False})
        resp.delete_cookie(SESSION_COOKIE_NAME)
        return resp

    @app.post("/api/parent/pin")
    async def change_parent_pin(payload: PinChangeRequest, request: Request) -> dict:
        _, family = _require_parent(request)
        if not db.verify_family_pin(family.id, payload.current_pin):
            raise HTTPException(status_code=400, detail="Current PIN is incorrect")
        db.set_family_pin(family.id, payload.new_pin)
        return {"ok": True, "pin_is_default": payload.new_pin == "1234"}

    # ------------------------------------------------------------------
    # Artwork & Ambient Library Covers
    # ------------------------------------------------------------------

    @app.get("/api/artwork", include_in_schema=False)
    async def proxy_artwork(
        request: Request, url: str = Query(..., min_length=8, max_length=2048)
    ) -> Response:
        _resolve_context(request)
        if not is_allowed_artwork_url(url):
            raise HTTPException(status_code=400, detail="Unsupported artwork host")
        cached = await fetch_and_cache_artwork(url, cfg.artwork_cache_dir)
        if cached is not None:
            img_bytes, mime = cached
            return Response(
                content=img_bytes,
                media_type=mime,
                headers={"Cache-Control": "public, max-age=86400"},
            )
        return FileResponse(
            FALLBACK_ICON_PATH,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=300"},
        )

    @app.get("/api/requests/{request_id}/artwork", include_in_schema=False)
    async def serve_request_artwork(request_id: int, request: Request) -> Response:
        _, family = _resolve_context(request)
        rec = db.get_request(request_id, family_id=family.id)
        if rec is None:
            return FileResponse(FALLBACK_ICON_PATH, media_type="image/png")

        local = extract_local_cover(rec.file_path)
        if local is not None:
            img_bytes, mime = local
            return Response(
                content=img_bytes,
                media_type=mime,
                headers={"Cache-Control": "public, max-age=3600"},
            )

        if rec.artwork_url and is_allowed_artwork_url(rec.artwork_url):
            cached = await fetch_and_cache_artwork(rec.artwork_url, cfg.artwork_cache_dir)
            if cached is not None:
                img_bytes, mime = cached
                return Response(
                    content=img_bytes,
                    media_type=mime,
                    headers={"Cache-Control": "public, max-age=86400"},
                )

        return FileResponse(
            FALLBACK_ICON_PATH,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=300"},
        )

    @app.get("/api/library/covers", response_model=list[LibraryCoverItem])
    async def get_library_covers(
        request: Request, limit: int = Query(default=28, ge=1, le=60)
    ) -> list[LibraryCoverItem]:
        _, family = _resolve_context(request)
        fam_requests = db.list_requests(family_id=family.id, limit=300)
        return list_library_covers(
            music_dir=cfg.music_dir,
            requests=fam_requests,
            limit=limit,
        )

    @app.get("/api/library/cover/{cover_hash}", include_in_schema=False)
    async def serve_library_cover(cover_hash: str, request: Request) -> Response:
        _resolve_context(request)
        path = resolve_library_cover_path(cfg.music_dir, cover_hash)
        if path is None:
            raise HTTPException(status_code=404, detail="Cover not found")
        mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        return FileResponse(
            path,
            media_type=mime,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    # ------------------------------------------------------------------
    # Discovery: Multi-Mode Search (Title/Artist + Lyrics), Albums, Recommendations
    # ------------------------------------------------------------------

    @app.get("/api/search", response_model=list[SearchTrackResult])
    async def search_tracks(
        request: Request,
        q: str = Query(..., min_length=1, max_length=240),
        mode: str = Query(default="all", pattern="^(all|tracks|lyrics)$"),
        kid_id: Optional[int] = Query(default=None),
    ) -> list[SearchTrackResult]:
        _, family = _resolve_context(request)
        _, age_tier, _ = resolve_kid_and_age_tier(family, kid_id)
        query_text = q.strip()

        tracks = []
        if mode == "lyrics":
            tracks = await search_tracks_by_lyrics(query_text, limit=12)
        elif mode == "tracks":
            tracks = await search_catalog(query_text, limit=15)
        else:
            tracks = await search_catalog(query_text, limit=14)
            # If the user typed a remembered lyric phrase (4+ words) or catalog returned few hits,
            # automatically blend in LRCLIB lyric matches!
            if len(tracks) < 4 or len(query_text.split()) >= 4:
                lyric_tracks = await search_tracks_by_lyrics(query_text, limit=6)
                seen = {(t.artist.lower(), t.title.lower()) for t in tracks}
                for lt in lyric_tracks:
                    key = (lt.artist.lower(), lt.title.lower())
                    if key not in seen:
                        seen.add(key)
                        tracks.append(lt)

        lyrics_map = {}
        if cfg.check_lyrics_on_search and tracks:
            lyrics_map = await fetch_lyrics_batch(tracks, timeout=3.5, concurrency=6)

        results: list[SearchTrackResult] = []
        for track in tracks:
            key = track.track_id or f"{track.artist}::{track.title}"
            lyrics_obj = lyrics_map.get(key)
            lyrics_text = (
                (lyrics_obj.plain_lyrics or lyrics_obj.synced_lyrics) if lyrics_obj else ""
            )
            safety = assess_request(
                query=query_text,
                track=track,
                lyrics_text=lyrics_text,
                lyrics_checked=bool(cfg.check_lyrics_on_search),
                policy_mode=family.policy_mode,
                age_tier=age_tier,
                blocked_words=family.blocked_words,
                blocked_artists=family.blocked_artists,
                max_track_duration_sec=family.max_track_duration_sec,
            )
            results.append(SearchTrackResult(track=track, safety=safety))
        return results

    @app.get("/api/search/albums", response_model=list[SearchAlbumResult])
    async def search_album_catalog(
        request: Request,
        q: str = Query(..., min_length=1, max_length=200),
        kid_id: Optional[int] = Query(default=None),
    ) -> list[SearchAlbumResult]:
        _, family = _resolve_context(request)
        _, age_tier, _ = resolve_kid_and_age_tier(family, kid_id)
        albums = await search_albums(q.strip(), limit=12)
        results: list[SearchAlbumResult] = []
        for album in albums:
            safety = assess_album(
                query=q.strip(),
                album=album,
                policy_mode=family.policy_mode,
                age_tier=age_tier,
                blocked_words=family.blocked_words,
                blocked_artists=family.blocked_artists,
            )
            results.append(SearchAlbumResult(album=album, safety=safety))
        return results

    @app.get("/api/albums/{provider}/{album_id}", response_model=AlbumDetailsResult)
    async def get_album_details(
        provider: str,
        album_id: str,
        request: Request,
        kid_id: Optional[int] = Query(default=None),
    ) -> AlbumDetailsResult:
        _, family = _resolve_context(request)
        _, age_tier, _ = resolve_kid_and_age_tier(family, kid_id)
        if provider not in {"itunes", "deezer"}:
            raise HTTPException(status_code=400, detail="Unsupported album provider")
        fetched = await get_album_tracks(provider, album_id)
        if fetched is None:
            raise HTTPException(status_code=404, detail="Album not found")
        album, tracks = fetched

        lyrics_map = {}
        if cfg.check_lyrics_on_search and tracks:
            lyrics_map = await fetch_lyrics_batch(tracks, timeout=3.5, concurrency=6)

        album_safety = assess_album(
            query=f"{album.title} {album.artist}",
            album=album,
            policy_mode=family.policy_mode,
            age_tier=age_tier,
            blocked_words=family.blocked_words,
            blocked_artists=family.blocked_artists,
        )
        track_results: list[SearchTrackResult] = []
        for track in tracks:
            key = track.track_id or f"{track.artist}::{track.title}"
            lyrics_obj = lyrics_map.get(key)
            lyrics_text = (
                (lyrics_obj.plain_lyrics or lyrics_obj.synced_lyrics) if lyrics_obj else ""
            )
            safety = assess_request(
                query=f"{track.title} by {track.artist}",
                track=track,
                lyrics_text=lyrics_text,
                lyrics_checked=bool(cfg.check_lyrics_on_search),
                policy_mode=family.policy_mode,
                age_tier=age_tier,
                blocked_words=family.blocked_words,
                blocked_artists=family.blocked_artists,
                max_track_duration_sec=family.max_track_duration_sec,
            )
            track_results.append(SearchTrackResult(track=track, safety=safety))
        return AlbumDetailsResult(album=album, safety=album_safety, tracks=track_results)

    @app.get("/api/recommendations", response_model=list[SearchTrackResult])
    async def get_recommendations(
        request: Request,
        artist: str = Query(..., min_length=1, max_length=150),
        title: str = Query(default="", max_length=150),
        genre: str = Query(default="", max_length=80),
        kid_id: Optional[int] = Query(default=None),
        limit: int = Query(default=10, ge=1, le=20),
    ) -> list[SearchTrackResult]:
        _, family = _resolve_context(request)
        _, age_tier, _ = resolve_kid_and_age_tier(family, kid_id)
        raw_global = db.get_global_settings_dict()
        lastfm_key = str(raw_global.get("lastfm_api_key") or "")

        candidates = await get_similar_tracks(
            artist=artist.strip(),
            title=title.strip(),
            genre=genre.strip(),
            lastfm_api_key=lastfm_key,
            limit=limit + 6,
        )

        safe_results: list[SearchTrackResult] = []
        for track in candidates:
            chosen = track
            if chosen.explicit_verdict == ExplicitVerdict.EXPLICIT and chosen.clean_alternative:
                chosen = chosen.clean_alternative.model_copy(
                    update={"recommendation_reason": track.recommendation_reason}
                )
            safety = assess_request(
                query=f"{chosen.title} by {chosen.artist}",
                track=chosen,
                policy_mode=family.policy_mode,
                age_tier=age_tier,
                blocked_words=family.blocked_words,
                blocked_artists=family.blocked_artists,
                max_track_duration_sec=family.max_track_duration_sec,
            )
            # Hide explicitly blocked songs from kid recommendations
            if safety.blocked:
                continue
            safe_results.append(SearchTrackResult(track=chosen, safety=safety))
            if len(safe_results) >= limit:
                break
        return safe_results

    # ------------------------------------------------------------------
    # Requests & Parent Approvals (Family-Scoped)
    # ------------------------------------------------------------------

    @app.get("/api/requests", response_model=list[MusicRequestRecord])
    async def list_requests(
        request: Request,
        status_filter: Optional[RequestStatus] = Query(default=None, alias="status"),
        kid_id: Optional[int] = Query(default=None),
        unsynced_only: bool = Query(default=False),
        limit: int = Query(default=120, ge=1, le=500),
    ) -> list[MusicRequestRecord]:
        _, family = _resolve_context(request)
        return db.list_requests(
            family_id=family.id,
            kid_id=kid_id,
            status=status_filter,
            unsynced_only=unsynced_only,
            limit=limit,
        )

    @app.post("/api/requests", response_model=MusicRequestRecord)
    async def create_request(
        payload: MusicRequestCreate, request: Request
    ) -> MusicRequestRecord:
        user, family = _resolve_context(request)
        if payload.source in {RequestSource.PARENT, RequestSource.BULK} or payload.parent_override:
            require_parent_session(request, session_secret, family.id)

        record, _ = await submit_music_request(
            db=db,
            settings=cfg,
            family=family,
            payload=payload,
            approved_by_email=user.email if payload.source == RequestSource.PARENT else "",
        )
        if record.status == RequestStatus.QUEUED:
            worker.wake()
        return record

    @app.post("/api/requests/album", response_model=AlbumRequestResponse)
    async def create_album_request(
        payload: AlbumRequestCreate, request: Request
    ) -> AlbumRequestResponse:
        user, family = _resolve_context(request)
        if payload.source in {RequestSource.PARENT, RequestSource.BULK} or payload.parent_override:
            require_parent_session(request, session_secret, family.id)

        result = await submit_album_request(
            db=db,
            settings=cfg,
            family=family,
            payload=payload,
            approved_by_email=user.email if payload.source == RequestSource.PARENT else "",
        )
        if result is None:
            raise HTTPException(status_code=404, detail="Album not found")
        if result.queued_count > 0:
            worker.wake()
        return result

    @app.get("/api/requests/{request_id}/lyrics")
    async def get_request_lyrics(request_id: int, request: Request) -> dict:
        _, family = _require_parent(request)
        rec = db.get_request(request_id, family_id=family.id)
        if rec is None:
            raise HTTPException(status_code=404, detail="Request not found")

        lyrics_text = rec.lyrics_text
        if not lyrics_text and rec.artist and rec.title:
            fetched = await fetch_lyrics(
                artist=rec.artist,
                title=rec.title,
                album=rec.album,
                duration_sec=rec.duration_sec,
            )
            if fetched:
                lyrics_text = fetched.plain_lyrics or fetched.synced_lyrics
                db.update_request(rec.id, lyrics_text=lyrics_text)

        _, age_tier, _ = resolve_kid_and_age_tier(family, rec.kid_id, rec.requester_name)
        flagged_words = find_profanity_matches(
            lyrics_text, family.blocked_words, age_tier=age_tier
        )
        flagged_lines = extract_flagged_lyric_lines(
            lyrics_text, family.blocked_words, age_tier=age_tier
        )
        return {
            "request_id": rec.id,
            "title": rec.title or rec.query,
            "artist": rec.artist,
            "lyrics": lyrics_text,
            "flagged_words": flagged_words or rec.flagged_words,
            "flagged_lines": flagged_lines,
            "safety_reasons": rec.safety_reasons,
        }

    @app.post("/api/requests/{request_id}/approve", response_model=MusicRequestRecord)
    async def approve_request(
        request_id: int, payload: ApproveRequestPayload, request: Request
    ) -> MusicRequestRecord:
        user, family = _require_parent(request)
        rec = db.get_request(request_id, family_id=family.id)
        if rec is None:
            raise HTTPException(status_code=404, detail="Request not found")

        track = rec.catalog_metadata.model_copy(deep=True) if rec.catalog_metadata else None
        if payload.use_clean_alternative and track is not None:
            if track.clean_alternative is not None:
                track = track.clean_alternative
            else:
                alt = await find_clean_alternative(track.artist, track.title)
                if alt is not None:
                    track = alt

        is_explicit_blocked = (
            rec.status == RequestStatus.BLOCKED
            or rec.explicit_verdict == ExplicitVerdict.EXPLICIT
        )
        switched_to_clean = bool(
            payload.use_clean_alternative
            and track is not None
            and track.explicit_verdict in {ExplicitVerdict.CLEAN, ExplicitVerdict.CLEANED_EDIT}
        )
        if is_explicit_blocked and not payload.override_explicit and not switched_to_clean:
            raise HTTPException(
                status_code=400,
                detail="Blocked or explicit track requires override_explicit=true or a clean edit",
            )

        updates: dict = {
            "status": RequestStatus.QUEUED,
            "status_detail": (
                "Approved by parent (explicit override) — queued for download"
                if payload.override_explicit
                else "Approved by parent — queued for download"
            ),
            "approved_by_email": user.email,
        }
        if track is not None:
            updates["catalog_metadata"] = track
            updates["title"] = payload.title or track.title
            updates["artist"] = payload.artist or track.artist
            updates["album_artist"] = payload.album_artist or track.album_artist or track.artist
            updates["album"] = payload.album or track.album
            updates["year"] = payload.year or track.year
            updates["genre"] = payload.genre or track.genre
            updates["track_number"] = payload.track_number or track.track_number
            updates["disc_number"] = payload.disc_number or track.disc_number
            updates["artwork_url"] = track.artwork_url
            updates["preview_url"] = track.preview_url
            updates["explicit_verdict"] = track.explicit_verdict
        else:
            for field in ("title", "artist", "album_artist", "album", "year", "genre", "track_number", "disc_number"):
                val = getattr(payload, field)
                if val is not None:
                    updates[field] = val

        if payload.source_url is not None:
            updates["source_url"] = payload.source_url.strip()

        updated = db.update_request(request_id, **updates)
        assert updated is not None
        worker.wake()
        return updated

    @app.post("/api/requests/{request_id}/decline", response_model=MusicRequestRecord)
    async def decline_request(
        request_id: int, payload: DeclineRequestPayload, request: Request
    ) -> MusicRequestRecord:
        _, family = _require_parent(request)
        rec = db.get_request(request_id, family_id=family.id)
        if rec is None:
            raise HTTPException(status_code=404, detail="Request not found")

        updated = db.update_request(
            request_id,
            status=RequestStatus.DECLINED,
            status_detail=payload.reason.strip() or "Not approved by parent",
        )
        assert updated is not None
        if rec.keep_item_id:
            raw_global = db.get_global_settings_dict()
            await update_keep_item_status(
                email=str(raw_global.get("google_keep_email") or ""),
                master_token=str(raw_global.get("google_keep_master_token") or ""),
                list_name=str(raw_global.get("google_keep_list_name") or "Music Requests"),
                item_id=rec.keep_item_id,
                check_off=True,
                status_tag="Declined",
            )
        return updated

    @app.post("/api/requests/{request_id}/retry", response_model=MusicRequestRecord)
    async def retry_request(request_id: int, request: Request) -> MusicRequestRecord:
        _, family = _require_parent(request)
        rec = db.get_request(request_id, family_id=family.id)
        if rec is None:
            raise HTTPException(status_code=404, detail="Request not found")
        updated = db.update_request(
            request_id,
            status=RequestStatus.QUEUED,
            status_detail="Retrying download...",
        )
        assert updated is not None
        worker.wake()
        return updated

    @app.post("/api/requests/cleanup", response_model=RequestCleanupResponse)
    async def cleanup_requests(
        payload: RequestCleanupPayload, request: Request
    ) -> RequestCleanupResponse:
        _, family = _require_parent(request)
        deleted = db.cleanup_requests(family_id=family.id, scope=payload.scope)
        return RequestCleanupResponse(deleted_count=deleted, scope=payload.scope)

    @app.delete("/api/requests/{request_id}")
    async def delete_request(request_id: int, request: Request) -> dict:
        _, family = _require_parent(request)
        rec = db.get_request(request_id, family_id=family.id)
        if rec is None:
            raise HTTPException(status_code=404, detail="Request not found")
        if rec.status not in _FINISHED_STATUSES and rec.status != RequestStatus.PENDING_APPROVAL:
            raise HTTPException(status_code=409, detail="Cannot delete an active download")
        db.delete_request(request_id, family_id=family.id)
        return {"deleted": True, "id": request_id}

    # ------------------------------------------------------------------
    # Parent Bulk Import
    # ------------------------------------------------------------------

    @app.post("/api/bulk/preview", response_model=BulkImportPreviewResponse)
    async def bulk_preview(
        payload: BulkImportPreviewRequest, request: Request
    ) -> BulkImportPreviewResponse:
        _, family = _require_parent(request)
        _, age_tier, _ = resolve_kid_and_age_tier(family, payload.kid_id)
        return await preview_bulk_import(
            raw_text=payload.raw_text,
            family=family,
            age_tier=age_tier,
            max_items=payload.max_items,
        )

    @app.post("/api/bulk/commit", response_model=BulkImportCommitResponse)
    async def bulk_commit(
        payload: BulkImportCommitRequest, request: Request
    ) -> BulkImportCommitResponse:
        user, family = _require_parent(request)
        res = await commit_bulk_import(
            db=db,
            settings=cfg,
            family=family,
            payload=payload,
            approved_by_email=user.email,
        )
        if res.queued_count > 0:
            worker.wake()
        return res

    # ------------------------------------------------------------------
    # Offline MP3 Player Export, USB Sync Manifest & ZIP Downloads
    # ------------------------------------------------------------------

    @app.get("/api/export/manifest", response_model=list[ExportTrackManifestItem])
    async def get_export_manifest(
        request: Request,
        kid_id: Optional[int] = Query(default=None),
        unsynced_only: bool = Query(default=False),
    ) -> list[ExportTrackManifestItem]:
        _, family = _resolve_context(request)
        return await build_export_manifest(
            db=db,
            settings=cfg,
            family=family,
            kid_id=kid_id,
            unsynced_only=unsynced_only,
            include_kid_subfolders=(kid_id is None and len(family.kids) > 1),
        )

    @app.get("/api/export/track/{request_id}")
    async def download_single_mp3(request_id: int, request: Request) -> FileResponse:
        _, family = _resolve_context(request)
        rec = db.get_request(request_id, family_id=family.id)
        if rec is None or rec.status != RequestStatus.COMPLETED:
            raise HTTPException(status_code=404, detail="Completed track not found")
        mp3_path = await resolve_player_mp3_for_record(
            db=db, settings=cfg, family=family, record=rec
        )
        if mp3_path is None or not mp3_path.is_file():
            raise HTTPException(status_code=404, detail="Audio file not available on disk")
        filename = f"{rec.artist or 'Unknown'} - {rec.title or rec.query}.mp3".replace("/", "_")
        return FileResponse(mp3_path, media_type="audio/mpeg", filename=filename)

    @app.get("/api/export/track/{request_id}/lrc")
    async def download_single_lrc(request_id: int, request: Request) -> FileResponse:
        _, family = _resolve_context(request)
        rec = db.get_request(request_id, family_id=family.id)
        if rec is None or rec.status != RequestStatus.COMPLETED:
            raise HTTPException(status_code=404, detail="Completed track not found")
        lrc_path = find_lrc_for_record(rec)
        if lrc_path is None or not lrc_path.is_file():
            raise HTTPException(status_code=404, detail="Lyrics file not found")
        filename = f"{rec.artist or 'Unknown'} - {rec.title or rec.query}.lrc".replace("/", "_")
        return FileResponse(lrc_path, media_type="text/plain; charset=utf-8", filename=filename)

    @app.get("/api/export/zip")
    async def download_export_zip(
        request: Request,
        background_tasks: BackgroundTasks,
        kid_id: Optional[int] = Query(default=None),
        unsynced_only: bool = Query(default=True),
        mark_synced: bool = Query(default=False),
    ) -> FileResponse:
        _, family = _resolve_context(request)
        zip_path, included_ids = await build_export_zip(
            db=db,
            settings=cfg,
            family=family,
            kid_id=kid_id,
            unsynced_only=unsynced_only,
        )
        if not included_ids:
            _cleanup_temp_file(zip_path)
            raise HTTPException(status_code=404, detail="No songs available to export")
        if mark_synced:
            db.mark_requests_synced(family.id, included_ids, synced=True)
        background_tasks.add_task(_cleanup_temp_file, zip_path)
        label = "new-songs" if unsynced_only else "all-songs"
        return FileResponse(
            zip_path,
            media_type="application/zip",
            filename=f"PocketTunes-{family.slug}-{label}.zip",
        )

    @app.post("/api/export/mark-synced")
    async def mark_exported_synced(payload: SyncMarkPayload, request: Request) -> dict:
        _, family = _resolve_context(request)
        updated = db.mark_requests_synced(family.id, payload.request_ids, synced=payload.synced)
        return {"updated_count": updated, "synced": payload.synced}

    # ------------------------------------------------------------------
    # Family Settings, Kid Profiles, WebDAV & Notifications (Parent Mode)
    # ------------------------------------------------------------------

    @app.get("/api/family", response_model=FamilyRecord)
    async def get_family_settings(request: Request) -> FamilyRecord:
        _, family = _require_parent(request)
        return family

    @app.put("/api/family", response_model=FamilyRecord)
    async def update_family_settings(
        payload: FamilySettingsUpdate, request: Request
    ) -> FamilyRecord:
        user, family = _require_parent(request)
        # Only super_admin may edit parent_emails allowlist for a family
        if payload.parent_emails is not None and user.role != "super_admin":
            payload = payload.model_copy(update={"parent_emails": None})
        updated = db.update_family_settings(family.id, payload)
        assert updated is not None
        return updated

    @app.post("/api/family/kids", response_model=KidProfile)
    async def add_kid_profile(payload: KidProfileCreate, request: Request) -> KidProfile:
        _, family = _require_parent(request)
        return db.create_kid(family.id, payload)

    @app.put("/api/family/kids/{kid_id}", response_model=KidProfile)
    async def edit_kid_profile(
        kid_id: int, payload: KidProfileUpdate, request: Request
    ) -> KidProfile:
        _, family = _require_parent(request)
        updated = db.update_kid(family.id, kid_id, payload)
        if updated is None:
            raise HTTPException(status_code=404, detail="Kid profile not found")
        return updated

    @app.delete("/api/family/kids/{kid_id}")
    async def remove_kid_profile(kid_id: int, request: Request) -> dict:
        _, family = _require_parent(request)
        if len(family.kids) <= 1:
            raise HTTPException(status_code=400, detail="A family must keep at least one kid profile")
        deleted = db.delete_kid(family.id, kid_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Kid profile not found")
        return {"deleted": True}

    @app.post("/api/family/webdav/rotate", response_model=WebDavCredentialsResponse)
    async def rotate_webdav(request: Request) -> WebDavCredentialsResponse:
        _, family = _require_parent(request)
        creds = db.rotate_webdav_credentials(family.id)
        if creds is None:
            raise HTTPException(status_code=404, detail="Family not found")
        username, raw_password = creds
        raw_global = db.get_global_settings_dict()
        base_url = resolve_public_base_url(
            str(raw_global.get("public_base_url") or cfg.public_base_url),
            cfg.port,
        )
        return WebDavCredentialsResponse(
            webdav_enabled=True,
            webdav_url=f"{base_url}/webdav/{family.slug}/",
            username=username,
            password=raw_password,
        )

    @app.post("/api/notifications/push/subscribe")
    async def subscribe_web_push(payload: PushSubscriptionPayload, request: Request) -> dict:
        _, family = _require_parent(request)
        p256dh = payload.keys.get("p256dh", "")
        auth = payload.keys.get("auth", "")
        if not payload.endpoint or not p256dh or not auth:
            raise HTTPException(status_code=400, detail="Invalid Web Push subscription")
        db.upsert_push_subscription(family.id, payload.endpoint, p256dh, auth)
        # Automatically enable web_push_enabled toggle on the family's notification prefs
        prefs = family.notification_prefs.model_copy(update={"web_push_enabled": True})
        db.update_family_settings(family.id, FamilySettingsUpdate(notification_prefs=prefs))
        return {"subscribed": True}

    @app.delete("/api/notifications/push/subscribe")
    async def unsubscribe_web_push(
        request: Request, endpoint: str = Query(..., min_length=8)
    ) -> dict:
        _require_parent(request)
        db.delete_push_subscription(endpoint)
        return {"subscribed": False}

    @app.post("/api/notifications/test-email")
    async def send_test_email(request: Request) -> dict:
        user, family = _require_parent(request)
        raw_global = db.get_global_settings_dict()
        recipients = family.notification_prefs.email_recipients or family.parent_emails or [user.email]
        try:
            sent = await send_email(
                raw_global_settings=raw_global,
                to_addrs=recipients,
                subject="[PocketTunes] Test Notification Email",
                text_body=f"Hello from PocketTunes! Email notifications for {family.name} are working.",
                html_body=f"<p>Hello from <strong>PocketTunes</strong>! Email notifications for <strong>{family.name}</strong> are working cleanly.</p>",
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"SMTP send failed: {exc}") from exc
        if not sent:
            raise HTTPException(
                status_code=400,
                detail="SMTP host is not configured yet (ask the server admin to set SMTP in Super-Admin settings).",
            )
        return {"sent": True, "recipients": recipients}

    @app.post("/api/notifications/test-webhook")
    async def test_webhook(request: Request) -> dict:
        _, family = _require_parent(request)
        ok = await send_webhook_notification(
            family=family,
            event="test",
            title="PocketTunes Test Notification",
            message=f"Webhook notifications for {family.name} are connected!",
        )
        if not ok:
            raise HTTPException(status_code=400, detail="Webhook is not configured or failed to deliver")
        return {"sent": True}

    @app.post("/api/notifications/send-digest-now")
    async def trigger_digest_now(request: Request) -> dict:
        _, family = _require_parent(request)
        try:
            count = await send_family_daily_digest(
                db=db, settings=cfg, family=family, force=True
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Digest email failed: {exc}") from exc
        return {"sent_count": count}

    # ------------------------------------------------------------------
    # Super-Admin Endpoints (Multi-Family & Global Integrations)
    # ------------------------------------------------------------------

    @app.get("/api/admin/families", response_model=list[FamilyRecord])
    async def admin_list_families(request: Request) -> list[FamilyRecord]:
        _require_super_admin(request)
        return db.list_families()

    @app.post("/api/admin/families", response_model=FamilyRecord)
    async def admin_create_family(payload: FamilyCreate, request: Request) -> FamilyRecord:
        _require_super_admin(request)
        return db.create_family(payload)

    @app.delete("/api/admin/families/{family_id}")
    async def admin_delete_family(family_id: int, request: Request) -> dict:
        _require_super_admin(request)
        if len(db.list_families()) <= 1:
            raise HTTPException(status_code=400, detail="Cannot delete the last remaining family")
        if not db.delete_family(family_id):
            raise HTTPException(status_code=404, detail="Family not found")
        return {"deleted": True}

    @app.get("/api/admin/requests", response_model=list[MusicRequestRecord])
    async def admin_list_all_requests(
        request: Request, limit: int = Query(default=200, ge=1, le=500)
    ) -> list[MusicRequestRecord]:
        _require_super_admin(request)
        return db.list_requests(family_id=None, limit=limit)

    @app.get("/api/admin/settings", response_model=GlobalSettingsView)
    async def admin_get_global_settings(request: Request) -> GlobalSettingsView:
        _require_super_admin(request)
        return db.get_global_settings_view()

    @app.put("/api/admin/settings", response_model=GlobalSettingsView)
    async def admin_update_global_settings(
        payload: GlobalSettingsUpdate, request: Request
    ) -> GlobalSettingsView:
        _require_super_admin(request)
        updates = payload.model_dump(exclude_none=True)
        # Preserve existing secrets if empty string passed unless explicitly cleared?
        for secret_field in ("lidarr_api_key", "plex_token", "smtp_password", "lastfm_api_key", "google_keep_master_token"):
            if secret_field in updates and updates[secret_field] == "":
                updates.pop(secret_field)
        db.update_global_settings_dict(updates)
        return db.get_global_settings_view()

    @app.post("/api/admin/lidarr/test")
    async def admin_test_lidarr(request: Request) -> dict:
        _require_super_admin(request)
        raw = db.get_global_settings_dict()
        try:
            return await test_lidarr_connection(
                str(raw.get("lidarr_url") or ""),
                str(raw.get("lidarr_api_key") or ""),
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Lidarr test failed: {exc}") from exc

    @app.post("/api/admin/plex/test")
    async def admin_test_plex(request: Request) -> dict:
        _require_super_admin(request)
        raw = db.get_global_settings_dict()
        plex_url = str(raw.get("plex_url") or "")
        plex_token = str(raw.get("plex_token") or "")
        if not plex_url or not plex_token:
            raise HTTPException(status_code=400, detail="Enter Plex URL and Plex Token first")
        try:
            sections = await discover_music_sections(plex_url, plex_token)
            return {"ok": True, "sections": sections}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Plex connection failed: {exc}") from exc

    @app.post("/api/admin/library/scan")
    async def admin_scan_library(request: Request) -> dict:
        _require_super_admin(request)
        indexed = await scan_music_library(db, cfg.music_dir)
        raw = db.get_global_settings_dict()
        plex_scanned = False
        if raw.get("plex_url") and raw.get("plex_token"):
            try:
                plex_scanned = await trigger_library_scan(
                    plex_url=str(raw["plex_url"]),
                    plex_token=str(raw["plex_token"]),
                    section_id=str(raw.get("plex_music_section_id") or ""),
                )
            except Exception as exc:
                logger.warning("Manual Plex scan failed: %s", exc)
        return {"indexed_tracks": indexed, "plex_scanned": plex_scanned}

    # ------------------------------------------------------------------
    # Optional Google Home Integrations (Disabled by Default)
    # ------------------------------------------------------------------

    @app.post("/api/admin/keep/poll")
    async def admin_poll_keep_now(request: Request) -> dict:
        _require_super_admin(request)
        count = await worker.poll_keep_once()
        return {"imported_count": count}

    @app.get("/api/admin/cast/devices")
    async def admin_list_cast_devices(request: Request) -> dict:
        _require_super_admin(request)
        devices = await discover_cast_devices()
        return {"devices": devices}

    @app.post("/api/admin/cast/announce")
    async def admin_test_cast_announce(
        payload: CastAnnounceRequest, request: Request
    ) -> dict:
        _require_super_admin(request)
        raw = db.get_global_settings_dict()
        base_url = resolve_public_base_url(
            str(raw.get("public_base_url") or cfg.public_base_url),
            cfg.port,
        )
        targets = (
            payload.devices
            if payload.devices is not None
            else list(raw.get("google_cast_devices") or [])
        )
        announced = await announce_on_google_home(
            message=payload.message,
            tts_dir=cfg.tts_dir,
            public_base_url=base_url,
            devices=targets,
        )
        return {"announced_to": announced}

    @app.get("/api/tts/{filename}", include_in_schema=False)
    async def serve_tts_audio(filename: str) -> FileResponse:
        if not _TTS_FILENAME_RE.match(filename):
            raise HTTPException(status_code=400, detail="Invalid TTS filename")
        path = (cfg.tts_dir / filename).resolve()
        if not path.is_file() or path.parent != cfg.tts_dir.resolve():
            raise HTTPException(status_code=404, detail="TTS clip not found")
        return FileResponse(path, media_type="audio/mpeg")

    return app


app = create_app()
