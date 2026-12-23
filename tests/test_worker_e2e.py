import io
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from mutagen.id3 import ID3
from mutagen.mp4 import MP4Cover
from PIL import Image

from app.config import Settings
from app.database import Database
from app.models import CatalogTrack, ExplicitVerdict, RequestSource, RequestStatus
from app.services.downloader import DownloadedAudio
from app.services.lyrics import LyricsResult
from app.services.worker import BackgroundWorker


@pytest.mark.asyncio
async def test_worker_full_download_tag_and_plex_scan_pipeline(tmp_path: Path, monkeypatch):
    cfg = Settings(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        plex_url="http://plex.local:32400",
        plex_token="secret-plex-token",
        plex_music_section_id="7",
        plex_library_path_prefix="/media/kids-music",
        enable_background_worker=False,
    )
    cfg.ensure_directories()
    db = Database(cfg.db_path)
    db.init_db(cfg)
    family = db.list_families()[0]
    worker = BackgroundWorker(db=db, settings=cfg)

    track = CatalogTrack(
        track_id="99",
        title="Try Everything",
        artist="Shakira",
        album_artist="Shakira",
        album="Zootopia",
        year="2016",
        genre="Soundtrack",
        track_number=1,
        track_count=12,
        duration_sec=196,
        explicit_verdict=ExplicitVerdict.CLEAN,
        artwork_url="https://example.com/art.jpg",
    )

    rec = db.create_request(
        family_id=family.id,
        query="Try Everything by Shakira",
        requester_name="Sam",
        source=RequestSource.WEB,
        status=RequestStatus.QUEUED,
        explicit_verdict=ExplicitVerdict.CLEAN,
        track=track,
    )

    async def fake_download(**kwargs):
        staging_dir: Path = kwargs["staging_dir"]
        staged = staging_dir / "audio.mp3"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=523:duration=1",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "320k",
                str(staged),
            ],
            check=True,
            capture_output=True,
        )
        return DownloadedAudio(
            audio_path=staged,
            youtube_url="https://www.youtube.com/watch?v=test123",
            youtube_title="Shakira - Try Everything (Official Audio)",
            youtube_channel="Shakira - Topic",
            duration_sec=196,
        )

    img_buf = io.BytesIO()
    Image.new("RGB", (120, 120), color=(15, 118, 110)).save(img_buf, format="JPEG")

    plex_scan_calls = []

    async def fake_plex_scan(**kwargs):
        plex_scan_calls.append(kwargs)
        return True

    monkeypatch.setattr("app.services.worker.search_and_download_track", fake_download)
    monkeypatch.setattr(
        "app.services.worker.enrich_with_musicbrainz",
        AsyncMock(return_value=track),
    )
    monkeypatch.setattr(
        "app.services.worker.fetch_lyrics",
        AsyncMock(
            return_value=LyricsResult(
                plain_lyrics="I won't give up",
                synced_lyrics="[00:00.50] I won't give up",
            )
        ),
    )
    monkeypatch.setattr(
        "app.services.worker.fetch_artwork_bytes",
        AsyncMock(return_value=(img_buf.getvalue(), MP4Cover.FORMAT_JPEG)),
    )
    monkeypatch.setattr("app.services.worker.trigger_library_scan", fake_plex_scan)

    claimed = db.claim_next_queued_request()
    assert claimed is not None and claimed.id == rec.id
    await worker.process_one_request(claimed)

    final = db.get_request(rec.id)
    assert final is not None
    assert final.status == RequestStatus.COMPLETED
    assert final.acquisition_source == "ytdlp"
    assert final.lyrics_embedded is True
    assert final.plex_scanned is True

    expected_file = cfg.music_dir / "Shakira" / "Zootopia (2016)" / "01 - Try Everything.mp3"
    assert Path(final.file_path) == expected_file
    assert expected_file.exists()
    assert (expected_file.parent / "cover.jpg").exists()
    assert (expected_file.parent / "01 - Try Everything.lrc").exists()

    id3 = ID3(str(expected_file))
    assert id3["TIT2"].text == ["Try Everything"]
    assert id3["TPE1"].text == ["Shakira"]
    assert id3["TALB"].text == ["Zootopia"]
    assert len(id3.getall("APIC")) == 1

    assert len(plex_scan_calls) == 1
    assert plex_scan_calls[0]["section_id"] == "7"
    assert plex_scan_calls[0]["album_dir"] == expected_file.parent


@pytest.mark.asyncio
async def test_worker_blocks_explicit_lyrics_before_plex_install(tmp_path: Path, monkeypatch):
    cfg = Settings(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        enable_background_worker=False,
    )
    cfg.ensure_directories()
    db = Database(cfg.db_path)
    db.init_db(cfg)
    family = db.list_families()[0]
    worker = BackgroundWorker(db=db, settings=cfg)

    track = CatalogTrack(
        track_id="100",
        title="Untagged Song",
        artist="Rock Band",
        album="Album",
        year="2024",
        duration_sec=180,
        explicit_verdict=ExplicitVerdict.CLEAN,
    )
    rec = db.create_request(
        family_id=family.id,
        query="Untagged Song",
        requester_name="Alex",
        source=RequestSource.WEB,
        status=RequestStatus.QUEUED,
        explicit_verdict=ExplicitVerdict.CLEAN,
        track=track,
    )

    async def fake_download(**kwargs):
        staged = kwargs["staging_dir"] / "audio.mp3"
        staged.write_bytes(b"fake")
        return DownloadedAudio(
            audio_path=staged,
            youtube_url="https://www.youtube.com/watch?v=test999",
            youtube_title="Rock Band - Untagged Song",
            youtube_channel="Rock Band - Topic",
            duration_sec=180,
        )

    monkeypatch.setattr("app.services.worker.search_and_download_track", fake_download)
    monkeypatch.setattr("app.services.worker.enrich_with_musicbrainz", AsyncMock(return_value=track))
    monkeypatch.setattr(
        "app.services.worker.fetch_lyrics",
        AsyncMock(return_value=LyricsResult(plain_lyrics="This has fucking explicit lyrics")),
    )

    claimed = db.claim_next_queued_request()
    assert claimed is not None
    await worker.process_one_request(claimed)

    final = db.get_request(rec.id)
    assert final is not None
    assert final.status == RequestStatus.BLOCKED
    assert final.file_path == ""
    assert list(cfg.music_dir.rglob("*.mp3")) == []
