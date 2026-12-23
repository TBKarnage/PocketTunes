# PocketTunes — Remote Family-Safe Music Portal & Offline MP3 Player Sync

PocketTunes is a self-hosted, Dockerized fork of [KidTune](https://github.com/TBKarnage/KidTune) built to pair with [PocketVault](https://github.com/TBKarnage/pocketvault). It lets invited remote families safely discover music (by song, artist, album, **or remembered lyrics**), get kid-safe **"Songs Like This"** recommendations, review flagged lyrics and approve songs, and transfer clean **ID3v2.3 CBR MP3s** straight to offline MP3 players — while sharing your central **Lidarr (`*arr`) + Plex** music library.

---

## Key Features

- **Dual-Layer Remote Security (PocketVault Pattern)**
  - **Cloudflare Access Zero Trust** RS256 JWKS verification (`CF_TEAM_DOMAIN` + `CF_AUD_TAG`) using one-time email codes, plus `AUTH_MODE=dev` for local LAN development.
  - **Per-Family Parent PIN**: Kids use a desktop shortcut in Kid Mode without touching Parent Approvals, settings, or blocklists.
  - **Multi-Family Isolation**: Invite multiple friends/families; each household gets its own kids, isolated library/sync state, custom blocklists, and parent approver, while Super-Admins manage global integrations across all households.
- **Discovery Made for Kids & Parents**
  - **Search by Title, Artist, Album, AND Lyrics** (powered by iTunes + Deezer + LRCLIB lyric search with matched lyric snippets).
  - **Kid-Safe "Songs Like This" Suggestions** (Deezer Related Artists + Artist Top Tracks + iTunes + optional Last.fm, pre-filtered through the active kid's age & safety rules).
  - **30-Second In-Browser Audio Previews** on search results, recommendations, and Parent Approvals.
  - **Flagged Lyrics Inspector**: Parents can inspect full lyrics with matched profanity/blocked lines highlighted before approving, swapping to a Clean Edit, or declining.
- **Per-Family Safety & Age Presets**
  - Per-family modes: **Strict** (parent approves every song), **Hybrid** (auto-download verified clean, queue unverified), and **Auto-Clean**.
  - Per-kid age presets: **Kid (G)**, **Tween (PG)**, **Teen (PG-13)**, and **Unrestricted**, plus custom blocked words/artists and Parent Override for false positives.
- **Smart Hybrid Acquisition (Library → Lidarr `*arr` → `yt-dlp`) + Bulk Import**
  - Checks your existing Plex/Lidarr `/music` library first to avoid duplicate downloads.
  - Optional **Lidarr v1 API** integration (monitors only the requested album, falls back cleanly to `yt-dlp` on timeout or for Clean/Radio Edits).
  - Outputs standard **44.1kHz CBR ID3v2.3 MP3s (up to 320kbps)** with **500×500 baseline JPEG cover art** in Plex-native folders and automatically transcodes/caches FLAC/M4A library files to MP3 on export without touching your Plex originals.
  - **Parent Bulk Import**: paste song lists, YouTube playlists, or public Spotify playlists/albums, safety-preview them, and queue in one click.
- **4-Way Offline MP3 Player Delivery**
  1. **One-Click USB MP3 Player Sync** (Chrome/Edge File System Access API — pick the plugged-in USB MP3 player folder and auto-copy only new unsynced MP3s!).
  2. **One-Click ZIP Downloads** ("Download New Songs" or "Download Full Library") + individual MP3 downloads, with per-track sync tracking.
  3. **Built-In Read-Only Per-Family WebDAV** (`/webdav/<family-slug>/`) with per-family generated passwords for desktop drag-and-drop folder mapping.
  4. **Shared Plex Music Library** with automatic targeted Plex library scans.
  - Configurable FAT32-safe player folder layouts: **Flat (`Artist - Title.mp3`)**, **By Artist (`Artist/Title.mp3`)**, or **Plex Style (`Artist/Album (Year)/01 - Title.mp3`)** with optional `.lrc` lyrics toggle.
- **Fully Customizable Parent Notifications**
  - Per-family choice of **Daily Wrap-Up Digest Email** (configurable time & timezone), **Instant Email**, or **Off** via standard SMTP.
  - Optional **Ready-to-Sync Email** when approved downloads finish.
  - **Free PWA Web Push Notifications** (auto-generated VAPID keys — works on Android & iOS Home Screen PWAs without paying for SMS!).
  - **Webhook Support** (`ntfy`, Discord, or Generic JSON) with independent toggles per event.
- **Optional Google Home Support**: Inherited Google Keep & Google Cast TTS toggles (disabled by default in Super-Admin).

---

## Quick Start (Docker Compose)

1. Copy `.env.example` to `.env` and fill in `HOST_MUSIC_PATH`, Cloudflare Access (`AUTH_MODE`, `CF_TEAM_DOMAIN`, `CF_AUD_TAG`, `ADMIN_EMAILS`), and optional SMTP/Lidarr/Plex settings:
   ```bash
   cp .env.example .env
   ```
2. Build and start PocketTunes:
   ```bash
   docker compose up -d --build
   ```
3. See the setup guides:
   - [Cloudflare Tunnel & Access Setup](docs/CLOUDFLARE_ACCESS_SETUP.md)
   - [Lidarr (`*arr`) + slskd + Soularr Setup](docs/LIDARR_SETUP.md) & [`docker-compose.media-arr.example.yml`](docker-compose.media-arr.example.yml)

---

## Local Development & Tests

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pytest -v
AUTH_MODE=dev uvicorn app.main:app --reload --port 8484
```
