from __future__ import annotations

import base64
import io
import subprocess
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.auth import verify_cloudflare_jwt
from app.config import Settings
from app.database import Database
from app.main import create_app
from app.models import (
    AgeTier,
    ApprovalNotifyMode,
    CatalogTrack,
    ExplicitVerdict,
    ExportLayout,
    FamilyCreate,
    NotificationPrefs,
    PolicyMode,
    RequestSource,
    RequestStatus,
)
from app.services.exporter import compute_export_relative_path, sanitize_fat32_part
from app.services.library_index import find_existing_library_track, scan_music_library_sync
from app.services.lyrics import extract_matching_lyric_snippet
from app.services.notifications import (
    ensure_vapid_keys,
    is_digest_due,
    send_family_daily_digest,
)
from app.services.safety import assess_request, extract_flagged_lyric_lines
from app.services.worker import BackgroundWorker


def _make_real_mp3(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "192k",
            str(path),
        ],
        check=True,
        capture_output=True,
    )


def test_cloudflare_rs256_jwt_verification_and_auth_gate(tmp_path: Path):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    team_domain = "https://burks.cloudflareaccess.com"
    aud_tag = "aud-pockettunes-12345"

    valid_jwt = jwt.encode(
        {
            "email": "daxparent@example.com",
            "iss": team_domain,
            "aud": aud_tag,
            "exp": int(time.time()) + 300,
        },
        private_key,
        algorithm="RS256",
    )
    assert (
        verify_cloudflare_jwt(
            valid_jwt,
            cf_team_domain=team_domain,
            cf_aud_tag=aud_tag,
            signing_key_override=public_key,
        )
        == "daxparent@example.com"
    )
    # Wrong audience fails
    assert (
        verify_cloudflare_jwt(
            valid_jwt,
            cf_team_domain=team_domain,
            cf_aud_tag="wrong-aud",
            signing_key_override=public_key,
        )
        is None
    )

    # AUTH_MODE=cloudflare rejects unauthenticated /api/* requests with 401
    cfg = Settings(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        auth_mode="cloudflare",
        cf_team_domain=team_domain,
        cf_aud_tag=aud_tag,
        admin_emails="owner@example.com",
        enable_background_worker=False,
    )
    with TestClient(create_app(cfg)) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/").status_code == 200
        boot = client.get("/api/bootstrap")
        assert boot.status_code == 401
        assert boot.json()["detail"]["error"] == "AUTH_REQUIRED"


def test_multi_family_isolation_export_zip_and_webdav(tmp_path: Path):
    cfg = Settings(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        auth_mode="dev",
        admin_emails="admin@pockettunes.local",
        dev_user_email="admin@pockettunes.local",
        parent_pin="1234",
        enable_background_worker=False,
        check_lyrics_on_search=False,
    )
    app = create_app(cfg)
    db: Database = app.state.db

    with TestClient(app) as client:
        # Super-admin creates Dax's Family
        fam_resp = client.post(
            "/api/admin/families",
            json={
                "name": "Dax Family",
                "parent_emails": ["daxparent@example.com"],
                "parent_pin": "5678",
                "policy_mode": "strict",
                "default_age_tier": "kid",
                "export_layout": "flat",
                "initial_kids": ["Dax"],
            },
        )
        assert fam_resp.status_code == 200
        dax_fam = fam_resp.json()
        dax_fam_id = dax_fam["id"]
        dax_slug = dax_fam["slug"]
        dax_kid_id = dax_fam["kids"][0]["id"]

        # Create a real MP3 in the shared Plex library for Dax and another for Home Family
        dax_mp3 = cfg.music_dir / "Pharrell Williams" / "G I R L (2014)" / "05 - Happy.mp3"
        home_mp3 = cfg.music_dir / "Disney" / "Frozen (2013)" / "01 - Let It Go.mp3"
        _make_real_mp3(dax_mp3)
        _make_real_mp3(home_mp3)

        home_fam = db.list_families()[0]
        rec_home = db.create_request(
            family_id=home_fam.id,
            query="Let It Go",
            requester_name="Kids",
            source=RequestSource.WEB,
            status=RequestStatus.COMPLETED,
            track=CatalogTrack(title="Let It Go", artist="Idina Menzel", album="Frozen"),
        )
        db.update_request(rec_home.id, file_path=str(home_mp3))

        rec_dax = db.create_request(
            family_id=dax_fam_id,
            kid_id=dax_kid_id,
            query="Happy by Pharrell Williams",
            requester_name="Dax",
            source=RequestSource.WEB,
            status=RequestStatus.COMPLETED,
            track=CatalogTrack(title="Happy", artist="Pharrell Williams", album="G I R L"),
        )
        db.update_request(rec_dax.id, file_path=str(dax_mp3))

        # Switch identity to Dax's parent via dev header
        dax_headers = {"X-Dev-User-Email": "daxparent@example.com"}

        # Dax's parent CANNOT access Super-Admin routes
        assert client.get("/api/admin/families", headers=dax_headers).status_code == 403

        # Dax's parent ONLY sees Dax's track, never Home Family's track
        dax_reqs = client.get("/api/requests", headers=dax_headers).json()
        assert len(dax_reqs) == 1
        assert dax_reqs[0]["id"] == rec_dax.id

        # Dax's parent CANNOT download Home Family's MP3
        assert client.get(f"/api/export/track/{rec_home.id}", headers=dax_headers).status_code == 404

        # Export manifest & ZIP contain Dax's FAT32-safe flat MP3
        manifest = client.get("/api/export/manifest?unsynced_only=true", headers=dax_headers).json()
        assert len(manifest) == 1
        assert manifest[0]["relative_path"] == "Pharrell Williams - Happy.mp3"
        assert manifest[0]["synced"] is False

        zip_resp = client.get("/api/export/zip?unsynced_only=true", headers=dax_headers)
        assert zip_resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
            assert zf.namelist() == ["Pharrell Williams - Happy.mp3"]

        # Mark synced -> unsynced manifest becomes empty
        mark = client.post(
            "/api/export/mark-synced",
            headers=dax_headers,
            json={"request_ids": [rec_dax.id], "synced": True},
        )
        assert mark.status_code == 200
        assert mark.json()["updated_count"] == 1
        assert client.get("/api/export/manifest?unsynced_only=true", headers=dax_headers).json() == []

        # Unlock Dax Parent Mode (PIN 5678) and rotate WebDAV credentials
        assert client.post("/api/parent/login", headers=dax_headers, json={"pin": "1234"}).status_code == 401
        login_res = client.post("/api/parent/login", headers=dax_headers, json={"pin": "5678"})
        assert login_res.status_code == 200

        dav_creds = client.post("/api/family/webdav/rotate", headers=dax_headers).json()
        assert dav_creds["webdav_enabled"] is True
        basic_ok = base64.b64encode(
            f"{dav_creds['username']}:{dav_creds['password']}".encode("utf-8")
        ).decode("ascii")
        basic_bad = base64.b64encode(b"wrong:wrong").decode("ascii")

        # WebDAV auth & read-only enforcement
        assert client.request("PROPFIND", f"/webdav/{dax_slug}/").status_code == 401
        assert (
            client.request(
                "PROPFIND",
                f"/webdav/{dax_slug}/",
                headers={"Authorization": f"Basic {basic_bad}"},
            ).status_code
            == 401
        )
        pf = client.request(
            "PROPFIND",
            f"/webdav/{dax_slug}/",
            headers={"Authorization": f"Basic {basic_ok}", "Depth": "1"},
        )
        assert pf.status_code == 207
        assert "Pharrell Williams - Happy.mp3" in pf.text
        assert "Let It Go" not in pf.text

        # WebDAV GET downloads the MP3 cleanly, while PUT/DELETE are rejected 405
        dl = client.get(
            f"/webdav/{dax_slug}/Pharrell%20Williams%20-%20Happy.mp3",
            headers={"Authorization": f"Basic {basic_ok}"},
        )
        assert dl.status_code == 200
        assert len(dl.content) > 500
        assert (
            client.put(
                f"/webdav/{dax_slug}/hack.mp3",
                headers={"Authorization": f"Basic {basic_ok}"},
                content=b"nope",
            ).status_code
            == 405
        )


def test_age_presets_and_flagged_lyrics():
    track = CatalogTrack(
        title="Party Song",
        artist="Pop Star",
        explicit_verdict=ExplicitVerdict.CLEAN,
    )
    mild_lyrics = "We are getting drunk on vodka tonight\nDancing in the moonlight"
    # Kid (G) blocks alcohol-heavy lyrics
    kid_res = assess_request(
        query="Party Song",
        track=track,
        lyrics_text=mild_lyrics,
        lyrics_checked=True,
        policy_mode=PolicyMode.HYBRID,
        age_tier=AgeTier.KID,
    )
    assert kid_res.blocked is True
    assert "alcohol-heavy" in kid_res.matched_profanity
    assert len(kid_res.flagged_lyric_lines) == 1

    # Teen (PG-13) allows mild alcohol lyrics
    teen_res = assess_request(
        query="Party Song",
        track=track,
        lyrics_text=mild_lyrics,
        lyrics_checked=True,
        policy_mode=PolicyMode.HYBRID,
        age_tier=AgeTier.TEEN,
    )
    assert teen_res.blocked is False
    assert teen_res.allowed_auto is True

    # Flagged lyric line extraction strips LRC timestamps
    lines = extract_flagged_lyric_lines(
        "[00:12.34] What the hell is going on\n[00:15.00] Happy sunny day",
        age_tier=AgeTier.TWEEN,
    )
    assert lines == ["What the hell is going on"]


def test_lyrics_snippet_and_fat32_export_layouts():
    lyrics = "It might seem crazy what I'm 'bout to say\nSunshine she's here, you can take a break\nClap along if you feel like a room without a roof"
    snippet, score = extract_matching_lyric_snippet(lyrics, "room without a roof")
    assert "room without a roof" in snippet.lower()
    assert score >= 0.8

    assert sanitize_fat32_part('Beyoncé: "Halo?" / 2008') == "Beyonce_ _Halo__ _ 2008"


@pytest.mark.asyncio
async def test_library_hit_skips_ytdlp_download(tmp_path: Path, monkeypatch):
    cfg = Settings(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        enable_background_worker=False,
    )
    cfg.ensure_directories()
    db = Database(cfg.db_path)
    db.init_db(cfg)
    fam = db.list_families()[0]

    existing_mp3 = cfg.music_dir / "Pharrell Williams" / "G I R L (2014)" / "05 - Happy.mp3"
    _make_real_mp3(existing_mp3)
    assert scan_music_library_sync(db, cfg.music_dir) == 1

    track = CatalogTrack(
        title="Happy",
        artist="Pharrell Williams",
        album="G I R L",
        explicit_verdict=ExplicitVerdict.CLEAN,
    )
    assert find_existing_library_track(db, track) == existing_mp3

    rec = db.create_request(
        family_id=fam.id,
        query="Happy",
        requester_name="Kids",
        source=RequestSource.WEB,
        status=RequestStatus.QUEUED,
        explicit_verdict=ExplicitVerdict.CLEAN,
        track=track,
    )
    # Fail test if yt-dlp is called — library hit should bypass download!
    monkeypatch.setattr(
        "app.services.worker.search_and_download_track",
        AsyncMock(side_effect=AssertionError("yt-dlp should not be called on library hit")),
    )
    worker = BackgroundWorker(db=db, settings=cfg)
    claimed = db.claim_next_queued_request()
    assert claimed is not None
    await worker.process_one_request(claimed)

    done = db.get_request(rec.id)
    assert done is not None
    assert done.status == RequestStatus.COMPLETED
    assert done.acquisition_source == "library_hit"
    assert Path(done.file_path) == existing_mp3


@pytest.mark.asyncio
async def test_daily_digest_schedule_and_vapid_keys(tmp_path: Path, monkeypatch):
    cfg = Settings(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        smtp_host="smtp.example.com",
        enable_background_worker=False,
    )
    cfg.ensure_directories()
    db = Database(cfg.db_path)
    db.init_db(cfg)
    fam = db.create_family(
        FamilyCreate(
            name="Digest Family",
            parent_emails=["mom@example.com"],
            policy_mode=PolicyMode.STRICT,
            initial_kids=["Dax"],
        )
    )

    # Not due at 18:59 UTC when set to 19:00 UTC, due at 19:05 UTC
    fam_utc = fam.model_copy(
        update={
            "notification_prefs": NotificationPrefs(
                approval_mode=ApprovalNotifyMode.DAILY_DIGEST,
                digest_time_hhmm="19:00",
                digest_timezone="UTC",
                email_recipients=["mom@example.com"],
            )
        }
    )
    assert is_digest_due(fam_utc, now_utc=datetime(2026, 12, 23, 18, 59, tzinfo=timezone.utc)) is False
    assert is_digest_due(fam_utc, now_utc=datetime(2026, 12, 23, 19, 5, tzinfo=timezone.utc)) is True

    db.create_request(
        family_id=fam.id,
        query="Shake It Off",
        requester_name="Dax",
        source=RequestSource.WEB,
        status=RequestStatus.PENDING_APPROVAL,
        track=CatalogTrack(title="Shake It Off", artist="Taylor Swift"),
    )

    sent_emails = []

    async def fake_send_email(**kwargs):
        sent_emails.append(kwargs)
        return True

    monkeypatch.setattr("app.services.notifications.send_email", fake_send_email)
    count = await send_family_daily_digest(db=db, settings=cfg, family=fam_utc)
    assert count == 1
    assert len(sent_emails) == 1
    assert "Shake It Off" in sent_emails[0]["text_body"]

    # Second run same day does not re-send already-digested requests
    count2 = await send_family_daily_digest(db=db, settings=cfg, family=fam_utc)
    assert count2 == 0

    # VAPID keys persist cleanly
    k1 = ensure_vapid_keys(cfg.vapid_keys_path)
    k2 = ensure_vapid_keys(cfg.vapid_keys_path)
    assert k1["public_key"] == k2["public_key"]
    assert len(k1["public_key"]) > 40
