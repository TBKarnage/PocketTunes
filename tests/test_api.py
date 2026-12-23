from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import CatalogAlbum, CatalogTrack, ExplicitVerdict, RequestStatus


def _make_client(tmp_path: Path) -> TestClient:
    cfg = Settings(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        auth_mode="dev",
        parent_pin="4321",
        enable_background_worker=False,
        check_lyrics_on_search=False,
    )
    app = create_app(cfg)
    return TestClient(app)


def test_pwa_routes_and_bootstrap(tmp_path: Path):
    with _make_client(tmp_path) as client:
        assert client.get("/api/health").json()["status"] == "ok"
        assert client.get("/").status_code == 200
        assert client.get("/manifest.webmanifest").status_code == 200
        assert client.get("/sw.js").status_code == 200
        boot = client.get("/api/bootstrap").json()
        assert boot["app_name"] == "PocketTunes"
        assert boot["parent_authenticated"] is False
        assert boot["user"]["role"] == "super_admin"
        assert len(boot["family"]["kids"]) >= 1
        assert boot["vapid_public_key"]


def test_kid_request_safety_and_parent_approval_flow(tmp_path: Path, monkeypatch):
    clean_track = CatalogTrack(
        track_id="1",
        title="Happy",
        artist="Pharrell Williams",
        album="G I R L",
        year="2014",
        duration_sec=233,
        explicit_verdict=ExplicitVerdict.CLEAN,
    )
    explicit_track = CatalogTrack(
        track_id="2",
        title="Explicit Song",
        artist="Rapper",
        album="Album",
        year="2024",
        duration_sec=190,
        explicit_verdict=ExplicitVerdict.EXPLICIT,
        is_explicit=True,
    )

    monkeypatch.setattr(
        "app.main.search_catalog",
        AsyncMock(return_value=[clean_track, explicit_track]),
    )
    monkeypatch.setattr(
        "app.main.search_tracks_by_lyrics",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "app.services.request_pipeline.match_text_request",
        AsyncMock(return_value=(None, [])),
    )
    monkeypatch.setattr(
        "app.services.request_pipeline.find_clean_alternative",
        AsyncMock(return_value=None),
    )

    with _make_client(tmp_path) as client:
        search_res = client.get("/api/search?q=happy").json()
        assert len(search_res) == 2
        assert search_res[0]["safety"]["allowed_auto"] is True
        assert search_res[1]["safety"]["blocked"] is True

        r_clean = client.post(
            "/api/requests",
            json={
                "query": "Happy by Pharrell Williams",
                "requester_name": "Kids",
                "source": "web",
                "catalog_track": clean_track.model_dump(),
            },
        )
        assert r_clean.status_code == 200
        assert r_clean.json()["status"] == RequestStatus.QUEUED.value

        r_exp = client.post(
            "/api/requests",
            json={
                "query": "Explicit Song",
                "requester_name": "Kids",
                "source": "web",
                "catalog_track": explicit_track.model_dump(),
            },
        )
        assert r_exp.status_code == 200
        assert r_exp.json()["status"] == RequestStatus.BLOCKED.value

        # Unauthenticated kid cannot spoof source="parent"
        spoof = client.post(
            "/api/requests",
            json={
                "query": "Obscure Indie Kid Song",
                "requester_name": "Kids",
                "source": "parent",
            },
        )
        assert spoof.status_code == 401

        # Unmatched kid request routes to pending_approval
        r_custom = client.post(
            "/api/requests",
            json={
                "query": "Obscure Indie Kid Song",
                "requester_name": "Kids",
                "source": "web",
            },
        )
        assert r_custom.status_code == 200
        custom_data = r_custom.json()
        assert custom_data["status"] == RequestStatus.PENDING_APPROVAL.value

        # Parent endpoints require PIN login
        assert client.get("/api/family").status_code == 401
        assert client.post("/api/parent/login", json={"pin": "0000"}).status_code == 401
        assert client.post("/api/parent/login", json={"pin": "4321"}).status_code == 200

        # Parent approves and edits metadata
        approve_res = client.post(
            f"/api/requests/{custom_data['id']}/approve",
            json={"artist": "Local Band", "album": "Kids Live"},
        )
        assert approve_res.status_code == 200
        assert approve_res.json()["status"] == RequestStatus.QUEUED.value
        assert approve_res.json()["artist"] == "Local Band"

        # Parent cannot approve a blocked explicit song without override or clean alt
        bad_approve = client.post(
            f"/api/requests/{r_exp.json()['id']}/approve",
            json={},
        )
        assert bad_approve.status_code == 400

        # Parent override approves explicitly
        good_override = client.post(
            f"/api/requests/{r_exp.json()['id']}/approve",
            json={"override_explicit": True},
        )
        assert good_override.status_code == 200
        assert good_override.json()["status"] == RequestStatus.QUEUED.value

        # Parent changes PIN and verifies old PIN fails
        pin_res = client.post(
            "/api/parent/pin",
            json={"current_pin": "4321", "new_pin": "9876"},
        )
        assert pin_res.status_code == 200
        client.post("/api/parent/logout")
        assert client.post("/api/parent/login", json={"pin": "4321"}).status_code == 401
        assert client.post("/api/parent/login", json={"pin": "9876"}).status_code == 200


def test_album_search_details_and_download_flow(tmp_path: Path, monkeypatch):
    album = CatalogAlbum(
        provider="itunes",
        album_id="9001",
        title="Family Hits",
        artist="Various Kids",
        year="2024",
        track_count=2,
        explicit_verdict=ExplicitVerdict.CLEAN,
    )
    t_clean = CatalogTrack(
        provider="itunes",
        track_id="90011",
        title="Sunshine Day",
        artist="Various Kids",
        album="Family Hits",
        track_number=1,
        track_count=2,
        explicit_verdict=ExplicitVerdict.CLEAN,
    )
    t_explicit = CatalogTrack(
        provider="itunes",
        track_id="90012",
        title="Explicit Track",
        artist="Various Kids",
        album="Family Hits",
        track_number=2,
        track_count=2,
        explicit_verdict=ExplicitVerdict.EXPLICIT,
        is_explicit=True,
    )

    monkeypatch.setattr("app.main.search_albums", AsyncMock(return_value=[album]))
    monkeypatch.setattr(
        "app.main.get_album_tracks", AsyncMock(return_value=(album, [t_clean, t_explicit]))
    )
    monkeypatch.setattr(
        "app.services.request_pipeline.get_album_tracks",
        AsyncMock(return_value=(album, [t_clean, t_explicit])),
    )
    monkeypatch.setattr(
        "app.services.request_pipeline.find_clean_alternative",
        AsyncMock(return_value=None),
    )

    with _make_client(tmp_path) as client:
        albums = client.get("/api/search/albums?q=family").json()
        assert len(albums) == 1
        assert albums[0]["album"]["title"] == "Family Hits"

        details = client.get("/api/albums/itunes/9001").json()
        assert len(details["tracks"]) == 2
        assert details["tracks"][0]["safety"]["allowed_auto"] is True
        assert details["tracks"][1]["safety"]["blocked"] is True

        kid_alb = client.post(
            "/api/requests/album",
            json={
                "provider": "itunes",
                "album_id": "9001",
                "requester_name": "Kids",
                "source": "web",
                "skip_explicit": True,
            },
        )
        assert kid_alb.status_code == 200
        data = kid_alb.json()
        assert data["queued_count"] == 1
        assert data["skipped_explicit_count"] == 1
