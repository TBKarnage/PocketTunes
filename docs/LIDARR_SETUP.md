# Setting Up Lidarr (`*arr`) + slskd / Soularr for PocketTunes

PocketTunes works immediately out of the box with `yt-dlp` (producing clean 320kbps ID3v2.3 MP3s), and seamlessly upgrades to a **Smart Hybrid** pipeline when connected to **Lidarr**:

1. **Existing Plex/Lidarr Library Check** — If a matching clean track is already in `/music`, PocketTunes links it instantly with zero downloading.
2. **Lidarr (`*arr`) Acquisition** — For studio tracks (non-Clean-Edit), PocketTunes looks up the artist in Lidarr, monitors **only the requested album** (never the entire discography!), triggers `AlbumSearch`, and waits up to `LIDARR_TIMEOUT_SEC` (default 180s).
3. **Automatic `yt-dlp` Fallback** — If Lidarr can't find the track within the timeout, or if the kid requested an official **Clean / Radio Edit** or YouTube-only kids song, PocketTunes automatically grabs clean studio audio via `yt-dlp` and saves it directly into `/music` in Plex's folder structure.
4. **Automatic MP3 Export Transcoding** — If Lidarr downloads a `.flac` file into `/music`, PocketTunes keeps the original FLAC untouched for Plex and transparently transcodes + caches a player-safe **320kbps CBR ID3v2.3 MP3 (with 500×500 baseline JPEG cover art)** in `/data/app/mp3_cache/` whenever a parent syncs to an offline MP3 player, downloads a ZIP, or browses WebDAV!

---

## Step 1: Add Lidarr (and optional slskd + Soularr) to Your Docker Media Stack

See [`docker-compose.media-arr.example.yml`](../docker-compose.media-arr.example.yml) for ready-to-paste services.

Make sure **PocketTunes**, **Lidarr**, and **Plex** all mount the **same host music library directory** (e.g. `/mnt/media/music:/music`), and run on the same Docker network (or point `LIDARR_URL` at your host LAN IP `http://10.1.10.x:8686`).

---

## Step 2: Configure Lidarr

1. Open Lidarr at `http://<SERVER_IP>:8686`.
2. Go to **Settings → Media Management → Root Folders** and add `/music`.
3. Under **Track Naming**, enable Plex-friendly naming:
   - Artist Folder: `{Artist Name}`
   - Album Folder: `{Album Title} ({Release Year})`
   - Track Format: `{track:00} - {Track Title}`
4. Connect your indexers/downloaders:
   - If you already run **Prowlarr** + **qBittorrent / SABnzbd**, add Lidarr as an App in Prowlarr (`Settings → Apps → + Lidarr`).
   - For the best single-song & kids-music hit rate, also pair Lidarr with **slskd (Soulseek)** + **Soularr** (included in `docker-compose.media-arr.example.yml`).
5. Copy your Lidarr API key from **Settings → General → Security → API Key**.

---

## Step 3: Connect Lidarr in PocketTunes

1. Sign in to PocketTunes as a **Super-Admin** (`ADMIN_EMAILS`).
2. Open **Super Admin → Lidarr & Plex**.
3. Check **Enable Smart Hybrid Lidarr acquisition**, enter:
   - **Lidarr URL**: `http://lidarr:8686` (or `http://<LAN-IP>:8686`)
   - **Lidarr API Key**: your key from Step 2
   - **Root Folder**: `/music`
4. Click **Test Lidarr Connection** — PocketTunes will display your Quality Profile IDs and confirm connectivity.
5. Click **Save Lidarr & Plex Settings**!

---

## Optional: Soularr Quick Config (`./soularr-data/config.ini`)

If you enable `slskd` + `soularr`, place a `config.ini` in `./soularr-data/`:

```ini
[Lidarr]
api_key = YOUR_LIDARR_API_KEY
host_url = http://lidarr:8686
download_dir = /downloads

[Slskd]
api_key = YOUR_SLSKD_API_KEY
host_url = http://slskd:5030
stalled_timeout = 3600
delete_searches = True
download_dir = /downloads

[Search Settings]
search_timeout = 5000
maximum_peer_queue = 50
minimum_peer_upload_speed = 0
allowed_filetypes = flac,mp3 320,mp3 256,mp3
```
