import io
import subprocess
from pathlib import Path

import pytest
from mutagen.id3 import ID3
from mutagen.mp4 import MP4, MP4Cover
from PIL import Image

from app.models import CatalogTrack, ExplicitVerdict
from app.services.lyrics import LyricsResult
from app.services.metadata import (
    compute_plex_paths,
    ensure_player_mp3,
    install_track_into_plex,
    sanitize_filename_part,
)


def test_sanitize_and_plex_folder_structure(tmp_path: Path):
    assert sanitize_filename_part('AC/DC: "Back*?"..') == "AC_DC_ _Back____"

    single_disc = CatalogTrack(
        title="Let It Go",
        artist="Idina Menzel",
        album_artist="Disney",
        album="Frozen: Soundtrack",
        year="2013",
        track_number=5,
        track_count=10,
        disc_number=1,
        disc_count=1,
        explicit_verdict=ExplicitVerdict.CLEAN,
    )
    p1 = compute_plex_paths(tmp_path, single_disc)
    assert p1.audio_path == tmp_path / "Disney" / "Frozen_ Soundtrack (2013)" / "05 - Let It Go.mp3"

    multi_disc = single_disc.model_copy(update={"disc_number": 2, "disc_count": 2, "track_number": 3})
    p2 = compute_plex_paths(tmp_path, multi_disc)
    assert p2.audio_path.name == "2-03 - Let It Go.mp3"


def test_install_track_embeds_id3v23_mp3_metadata_500px_art_and_lyrics(tmp_path: Path):
    staged_mp3 = tmp_path / "staged.mp3"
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
            "320k",
            str(staged_mp3),
        ],
        check=True,
        capture_output=True,
    )

    img_buf = io.BytesIO()
    Image.new("RGB", (1200, 1200), color=(229, 90, 60)).save(img_buf, format="PNG")
    art_bytes = img_buf.getvalue()

    track = CatalogTrack(
        title="Surface Pressure",
        artist="Jessica Darrow",
        album_artist="Lin-Manuel Miranda",
        album="Encanto",
        year="2021",
        genre="Soundtrack",
        track_number=4,
        track_count=12,
        disc_number=1,
        disc_count=1,
        explicit_verdict=ExplicitVerdict.CLEAN,
        musicbrainz_recording_id="mb-rec-123",
        musicbrainz_release_id="mb-rel-456",
    )
    lyrics = LyricsResult(
        plain_lyrics="Under the surface",
        synced_lyrics="[00:01.00] Under the surface",
    )

    music_root = tmp_path / "plex_music"
    paths = install_track_into_plex(
        staged_audio_path=staged_mp3,
        music_dir=music_root,
        track=track,
        lyrics=lyrics,
        artwork=(art_bytes, MP4Cover.FORMAT_PNG),
    )

    assert paths.audio_path.exists()
    assert paths.audio_path.suffix == ".mp3"
    assert paths.cover_path.exists()
    assert paths.lrc_path.exists()
    assert paths.lrc_path.read_text(encoding="utf-8") == "[00:01.00] Under the surface"

    id3 = ID3(str(paths.audio_path))
    assert id3.version[:2] == (2, 3)
    assert id3["TIT2"].text == ["Surface Pressure"]
    assert id3["TPE1"].text == ["Jessica Darrow"]
    assert id3["TPE2"].text == ["Lin-Manuel Miranda"]
    assert id3["TALB"].text == ["Encanto"]
    assert id3["TRCK"].text == ["4/12"]
    assert id3["TCON"].text == ["Soundtrack"]
    apics = id3.getall("APIC")
    assert len(apics) == 1
    assert apics[0].mime == "image/jpeg"
    with Image.open(io.BytesIO(apics[0].data)) as embedded_img:
        assert embedded_img.width <= 500 and embedded_img.height <= 500


@pytest.mark.asyncio
async def test_ensure_player_mp3_transcodes_flac_without_touching_original(tmp_path: Path):
    src_flac = tmp_path / "master.flac"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=523:duration=1",
            "-c:a",
            "flac",
            str(src_flac),
        ],
        check=True,
        capture_output=True,
    )
    orig_bytes = src_flac.read_bytes()
    track = CatalogTrack(
        title="Happy",
        artist="Pharrell Williams",
        album="G I R L",
        year="2014",
        explicit_verdict=ExplicitVerdict.CLEAN,
    )
    mp3_path = await ensure_player_mp3(
        source_path=src_flac,
        cache_dir=tmp_path / "mp3_cache",
        track=track,
        bitrate=256,
    )
    assert mp3_path.suffix == ".mp3"
    assert mp3_path.exists()
    assert src_flac.read_bytes() == orig_bytes
    id3 = ID3(str(mp3_path))
    assert id3["TIT2"].text == ["Happy"]
    assert id3["TPE1"].text == ["Pharrell Williams"]
