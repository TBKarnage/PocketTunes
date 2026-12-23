from __future__ import annotations

import json
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from app.auth import hash_pin, verify_pin
from app.config import Settings
from app.models import (
    AgeTier,
    CatalogTrack,
    ExplicitVerdict,
    ExportLayout,
    FamilyCreate,
    FamilyRecord,
    FamilySettingsUpdate,
    GlobalSettingsView,
    KidProfile,
    KidProfileCreate,
    KidProfileUpdate,
    MusicRequestRecord,
    NotificationPrefs,
    PolicyMode,
    RequestSource,
    RequestStatus,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def slugify(text: str, fallback: str = "family") -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return cleaned[:40] if cleaned else fallback


def _parse_dt(val: Optional[str]) -> Optional[datetime]:
    if not val:
        return None
    try:
        return datetime.fromisoformat(val)
    except ValueError:
        return None


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(self.db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA foreign_keys=ON;")
                yield conn
                conn.commit()
            finally:
                conn.close()

    def init_db(self, settings: Settings) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS families (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    slug TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    parent_emails_json TEXT NOT NULL DEFAULT '[]',
                    parent_pin_hash TEXT NOT NULL,
                    parent_pin_is_default INTEGER NOT NULL DEFAULT 1,
                    policy_mode TEXT NOT NULL DEFAULT 'hybrid',
                    default_age_tier TEXT NOT NULL DEFAULT 'kid',
                    prefer_clean_edits INTEGER NOT NULL DEFAULT 1,
                    auto_substitute_clean_edit INTEGER NOT NULL DEFAULT 0,
                    max_track_duration_sec INTEGER NOT NULL DEFAULT 600,
                    max_duration_diff_sec INTEGER NOT NULL DEFAULT 20,
                    blocked_words_json TEXT NOT NULL DEFAULT '[]',
                    blocked_artists_json TEXT NOT NULL DEFAULT '[]',
                    export_layout TEXT NOT NULL DEFAULT 'flat',
                    include_lrc_on_export INTEGER NOT NULL DEFAULT 0,
                    mp3_bitrate INTEGER NOT NULL DEFAULT 320,
                    webdav_enabled INTEGER NOT NULL DEFAULT 0,
                    webdav_username TEXT NOT NULL DEFAULT '',
                    webdav_password_hash TEXT NOT NULL DEFAULT '',
                    notification_prefs_json TEXT NOT NULL DEFAULT '{}',
                    last_digest_sent_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kids (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    family_id INTEGER NOT NULL REFERENCES families(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    avatar TEXT NOT NULL DEFAULT 'headphones',
                    accent_color TEXT NOT NULL DEFAULT '#6366f1',
                    age_tier TEXT NOT NULL DEFAULT 'kid',
                    export_layout TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_kids_family
                    ON kids(family_id);

                CREATE TABLE IF NOT EXISTS requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    family_id INTEGER NOT NULL REFERENCES families(id) ON DELETE CASCADE,
                    kid_id INTEGER REFERENCES kids(id) ON DELETE SET NULL,
                    query TEXT NOT NULL,
                    requester_name TEXT NOT NULL DEFAULT 'Kids',
                    source TEXT NOT NULL DEFAULT 'web',
                    status TEXT NOT NULL,
                    status_detail TEXT NOT NULL DEFAULT '',
                    explicit_verdict TEXT NOT NULL DEFAULT 'unverified',
                    safety_reasons_json TEXT NOT NULL DEFAULT '[]',
                    flagged_words_json TEXT NOT NULL DEFAULT '[]',
                    lyrics_text TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    artist TEXT NOT NULL DEFAULT '',
                    album_artist TEXT NOT NULL DEFAULT '',
                    album TEXT NOT NULL DEFAULT '',
                    year TEXT NOT NULL DEFAULT '',
                    genre TEXT NOT NULL DEFAULT '',
                    track_number INTEGER NOT NULL DEFAULT 1,
                    track_count INTEGER NOT NULL DEFAULT 1,
                    disc_number INTEGER NOT NULL DEFAULT 1,
                    disc_count INTEGER NOT NULL DEFAULT 1,
                    duration_sec INTEGER NOT NULL DEFAULT 0,
                    artwork_url TEXT NOT NULL DEFAULT '',
                    preview_url TEXT NOT NULL DEFAULT '',
                    source_url TEXT NOT NULL DEFAULT '',
                    youtube_url TEXT NOT NULL DEFAULT '',
                    youtube_title TEXT NOT NULL DEFAULT '',
                    acquisition_source TEXT NOT NULL DEFAULT '',
                    lidarr_album_id INTEGER NOT NULL DEFAULT 0,
                    file_path TEXT NOT NULL DEFAULT '',
                    mp3_cache_path TEXT NOT NULL DEFAULT '',
                    lyrics_embedded INTEGER NOT NULL DEFAULT 0,
                    plex_scanned INTEGER NOT NULL DEFAULT 0,
                    keep_item_id TEXT NOT NULL DEFAULT '',
                    approved_by_email TEXT NOT NULL DEFAULT '',
                    synced_to_player_at TEXT,
                    digest_notified_at TEXT,
                    catalog_metadata_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_requests_family_status
                    ON requests(family_id, status, created_at);

                CREATE INDEX IF NOT EXISTS idx_requests_status
                    ON requests(status, created_at);

                CREATE TABLE IF NOT EXISTS library_index (
                    file_path TEXT PRIMARY KEY,
                    norm_artist TEXT NOT NULL,
                    norm_title TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    artist TEXT NOT NULL DEFAULT '',
                    album TEXT NOT NULL DEFAULT '',
                    duration_sec INTEGER NOT NULL DEFAULT 0,
                    ext TEXT NOT NULL DEFAULT '',
                    mtime REAL NOT NULL DEFAULT 0,
                    file_size INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_library_norm
                    ON library_index(norm_artist, norm_title);

                CREATE TABLE IF NOT EXISTS push_subscriptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    family_id INTEGER NOT NULL REFERENCES families(id) ON DELETE CASCADE,
                    endpoint TEXT NOT NULL UNIQUE,
                    p256dh TEXT NOT NULL,
                    auth TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_push_family
                    ON push_subscriptions(family_id);

                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS keep_seen_items (
                    keep_item_id TEXT PRIMARY KEY,
                    raw_text TEXT NOT NULL,
                    request_id INTEGER,
                    processed_at TEXT NOT NULL
                );
                """
            )

        self._bootstrap_global_settings(settings)
        self._bootstrap_default_family(settings)

    def _bootstrap_global_settings(self, settings: Settings) -> None:
        devices = [d.strip() for d in settings.google_cast_devices.split(",") if d.strip()]
        defaults: dict[str, Any] = {
            "public_base_url": settings.public_base_url,
            "lidarr_enabled": settings.lidarr_enabled,
            "lidarr_url": settings.lidarr_url,
            "lidarr_api_key": settings.lidarr_api_key,
            "lidarr_quality_profile_id": settings.lidarr_quality_profile_id,
            "lidarr_metadata_profile_id": settings.lidarr_metadata_profile_id,
            "lidarr_root_folder": settings.lidarr_root_folder,
            "lidarr_timeout_sec": settings.lidarr_timeout_sec,
            "plex_url": settings.plex_url,
            "plex_token": settings.plex_token,
            "plex_music_section_id": settings.plex_music_section_id,
            "plex_library_path_prefix": settings.plex_library_path_prefix,
            "smtp_host": settings.smtp_host,
            "smtp_port": settings.smtp_port,
            "smtp_user": settings.smtp_user,
            "smtp_password": settings.smtp_password,
            "smtp_from": settings.smtp_from,
            "smtp_use_tls": settings.smtp_use_tls,
            "smtp_use_ssl": settings.smtp_use_ssl,
            "lastfm_api_key": settings.lastfm_api_key,
            "google_keep_enabled": settings.google_keep_enabled,
            "google_keep_email": settings.google_keep_email,
            "google_keep_master_token": settings.google_keep_master_token,
            "google_keep_list_name": settings.google_keep_list_name,
            "google_keep_poll_seconds": settings.google_keep_poll_seconds,
            "google_cast_enabled": settings.google_cast_enabled,
            "google_cast_devices": devices,
        }
        with self._conn() as conn:
            existing = {
                row["key"]
                for row in conn.execute("SELECT key FROM app_settings").fetchall()
            }
            for key, value in defaults.items():
                if key not in existing:
                    conn.execute(
                        "INSERT INTO app_settings(key, value_json) VALUES (?, ?)",
                        (key, json.dumps(value)),
                    )

    def _bootstrap_default_family(self, settings: Settings) -> None:
        with self._conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM families").fetchone()
            if row and int(row["cnt"]) > 0:
                return

        admin_emails = settings.admin_email_list or [settings.dev_user_email.lower()]
        self.create_family(
            FamilyCreate(
                name="Home Family",
                slug="home",
                parent_emails=admin_emails,
                parent_pin=settings.parent_pin,
                policy_mode=settings.policy_mode,
                default_age_tier=settings.default_age_tier,
                export_layout=settings.default_export_layout,
                initial_kids=["Kids"],
            ),
            prefer_clean_edits=settings.prefer_clean_edits,
            auto_substitute_clean_edit=settings.auto_substitute_clean_edit,
            max_track_duration_sec=settings.max_track_duration_sec,
            max_duration_diff_sec=settings.max_duration_diff_sec,
            mp3_bitrate=settings.mp3_bitrate,
        )

    # ------------------------------------------------------------------
    # Global Super-Admin Settings
    # ------------------------------------------------------------------

    def get_global_settings_dict(self) -> dict[str, Any]:
        with self._conn() as conn:
            rows = conn.execute("SELECT key, value_json FROM app_settings").fetchall()
        return {row["key"]: json.loads(row["value_json"]) for row in rows}

    def update_global_settings_dict(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self._conn() as conn:
            for key, value in updates.items():
                conn.execute(
                    """
                    INSERT INTO app_settings(key, value_json)
                    VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json
                    """,
                    (key, json.dumps(value)),
                )
        return self.get_global_settings_dict()

    def get_global_settings_view(self) -> GlobalSettingsView:
        raw = self.get_global_settings_dict()
        return GlobalSettingsView(
            public_base_url=str(raw.get("public_base_url", "")),
            lidarr_enabled=bool(raw.get("lidarr_enabled", False)),
            lidarr_url=str(raw.get("lidarr_url", "")),
            lidarr_api_key_configured=bool(raw.get("lidarr_api_key", "")),
            lidarr_quality_profile_id=int(raw.get("lidarr_quality_profile_id", 1)),
            lidarr_metadata_profile_id=int(raw.get("lidarr_metadata_profile_id", 1)),
            lidarr_root_folder=str(raw.get("lidarr_root_folder", "/music")),
            lidarr_timeout_sec=int(raw.get("lidarr_timeout_sec", 180)),
            plex_url=str(raw.get("plex_url", "")),
            plex_token_configured=bool(raw.get("plex_token", "")),
            plex_music_section_id=str(raw.get("plex_music_section_id", "")),
            plex_library_path_prefix=str(raw.get("plex_library_path_prefix", "")),
            smtp_host=str(raw.get("smtp_host", "")),
            smtp_port=int(raw.get("smtp_port", 587)),
            smtp_user=str(raw.get("smtp_user", "")),
            smtp_password_configured=bool(raw.get("smtp_password", "")),
            smtp_from=str(raw.get("smtp_from", "")),
            smtp_use_tls=bool(raw.get("smtp_use_tls", True)),
            smtp_use_ssl=bool(raw.get("smtp_use_ssl", False)),
            lastfm_api_key_configured=bool(raw.get("lastfm_api_key", "")),
            google_keep_enabled=bool(raw.get("google_keep_enabled", False)),
            google_keep_email=str(raw.get("google_keep_email", "")),
            google_keep_token_configured=bool(raw.get("google_keep_master_token", "")),
            google_keep_list_name=str(raw.get("google_keep_list_name", "Music Requests")),
            google_keep_poll_seconds=int(raw.get("google_keep_poll_seconds", 45)),
            google_cast_enabled=bool(raw.get("google_cast_enabled", False)),
            google_cast_devices=list(raw.get("google_cast_devices", [])),
        )

    # ------------------------------------------------------------------
    # Families & Kids
    # ------------------------------------------------------------------

    def _row_to_kid(self, row: sqlite3.Row) -> KidProfile:
        return KidProfile(
            id=int(row["id"]),
            family_id=int(row["family_id"]),
            name=row["name"],
            avatar=row["avatar"],
            accent_color=row["accent_color"],
            age_tier=AgeTier(row["age_tier"]),
            export_layout=ExportLayout(row["export_layout"]) if row["export_layout"] else None,
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    def _row_to_family(self, row: sqlite3.Row, kids: list[KidProfile]) -> FamilyRecord:
        raw_prefs = json.loads(row["notification_prefs_json"] or "{}")
        prefs = NotificationPrefs.model_validate(raw_prefs) if raw_prefs else NotificationPrefs()
        return FamilyRecord(
            id=int(row["id"]),
            slug=row["slug"],
            name=row["name"],
            parent_emails=json.loads(row["parent_emails_json"] or "[]"),
            policy_mode=PolicyMode(row["policy_mode"]),
            default_age_tier=AgeTier(row["default_age_tier"]),
            prefer_clean_edits=bool(row["prefer_clean_edits"]),
            auto_substitute_clean_edit=bool(row["auto_substitute_clean_edit"]),
            max_track_duration_sec=int(row["max_track_duration_sec"]),
            max_duration_diff_sec=int(row["max_duration_diff_sec"]),
            blocked_words=json.loads(row["blocked_words_json"] or "[]"),
            blocked_artists=json.loads(row["blocked_artists_json"] or "[]"),
            export_layout=ExportLayout(row["export_layout"]),
            include_lrc_on_export=bool(row["include_lrc_on_export"]),
            mp3_bitrate=int(row["mp3_bitrate"]),
            webdav_enabled=bool(row["webdav_enabled"]),
            webdav_username=row["webdav_username"],
            webdav_password_configured=bool(row["webdav_password_hash"]),
            parent_pin_is_default=bool(row["parent_pin_is_default"]),
            notification_prefs=prefs,
            last_digest_sent_at=_parse_dt(row["last_digest_sent_at"]),
            kids=kids,
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    def list_kids(self, family_id: int) -> list[KidProfile]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM kids WHERE family_id = ? ORDER BY id ASC",
                (family_id,),
            ).fetchall()
        return [self._row_to_kid(r) for r in rows]

    def get_kid(self, kid_id: int, family_id: Optional[int] = None) -> Optional[KidProfile]:
        with self._conn() as conn:
            if family_id is not None:
                row = conn.execute(
                    "SELECT * FROM kids WHERE id = ? AND family_id = ?",
                    (kid_id, family_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM kids WHERE id = ?",
                    (kid_id,),
                ).fetchone()
        return self._row_to_kid(row) if row else None

    def create_kid(self, family_id: int, payload: KidProfileCreate) -> KidProfile:
        now = _utc_now_iso()
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO kids(family_id, name, avatar, accent_color, age_tier, export_layout, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    family_id,
                    payload.name.strip(),
                    payload.avatar.strip() or "headphones",
                    payload.accent_color.strip() or "#6366f1",
                    payload.age_tier.value,
                    payload.export_layout.value if payload.export_layout else None,
                    now,
                ),
            )
            kid_id = int(cur.lastrowid)
        kid = self.get_kid(kid_id)
        assert kid is not None
        return kid

    def update_kid(
        self, family_id: int, kid_id: int, payload: KidProfileUpdate
    ) -> Optional[KidProfile]:
        existing = self.get_kid(kid_id, family_id=family_id)
        if not existing:
            return None
        assignments: list[str] = []
        values: list[Any] = []
        if payload.name is not None:
            assignments.append("name = ?")
            values.append(payload.name.strip())
        if payload.avatar is not None:
            assignments.append("avatar = ?")
            values.append(payload.avatar.strip())
        if payload.accent_color is not None:
            assignments.append("accent_color = ?")
            values.append(payload.accent_color.strip())
        if payload.age_tier is not None:
            assignments.append("age_tier = ?")
            values.append(payload.age_tier.value)
        if payload.clear_export_layout:
            assignments.append("export_layout = NULL")
        elif payload.export_layout is not None:
            assignments.append("export_layout = ?")
            values.append(payload.export_layout.value)
        if not assignments:
            return existing
        values.extend([kid_id, family_id])
        with self._conn() as conn:
            conn.execute(
                f"UPDATE kids SET {', '.join(assignments)} WHERE id = ? AND family_id = ?",
                values,
            )
        return self.get_kid(kid_id, family_id=family_id)

    def delete_kid(self, family_id: int, kid_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM kids WHERE id = ? AND family_id = ?",
                (kid_id, family_id),
            )
            return cur.rowcount > 0

    def _unique_slug(self, conn: sqlite3.Connection, desired: str) -> str:
        base = slugify(desired)
        candidate = base
        idx = 2
        while conn.execute("SELECT 1 FROM families WHERE slug = ?", (candidate,)).fetchone():
            candidate = f"{base}-{idx}"
            idx += 1
        return candidate

    def create_family(
        self,
        payload: FamilyCreate,
        *,
        prefer_clean_edits: bool = True,
        auto_substitute_clean_edit: bool = False,
        max_track_duration_sec: int = 600,
        max_duration_diff_sec: int = 20,
        mp3_bitrate: int = 320,
    ) -> FamilyRecord:
        now = _utc_now_iso()
        emails = sorted({e.strip().lower() for e in payload.parent_emails if e.strip()})
        prefs = NotificationPrefs(email_recipients=list(emails))
        with self._conn() as conn:
            slug = self._unique_slug(conn, payload.slug or payload.name)
            cur = conn.execute(
                """
                INSERT INTO families (
                    slug, name, parent_emails_json, parent_pin_hash, parent_pin_is_default,
                    policy_mode, default_age_tier, prefer_clean_edits, auto_substitute_clean_edit,
                    max_track_duration_sec, max_duration_diff_sec, blocked_words_json,
                    blocked_artists_json, export_layout, include_lrc_on_export, mp3_bitrate,
                    webdav_enabled, webdav_username, webdav_password_hash,
                    notification_prefs_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', '[]', ?, 0, ?, 0, ?, '', ?, ?, ?)
                """,
                (
                    slug,
                    payload.name.strip(),
                    json.dumps(emails),
                    hash_pin(payload.parent_pin),
                    1 if payload.parent_pin == "1234" else 0,
                    payload.policy_mode.value,
                    payload.default_age_tier.value,
                    1 if prefer_clean_edits else 0,
                    1 if auto_substitute_clean_edit else 0,
                    max_track_duration_sec,
                    max_duration_diff_sec,
                    payload.export_layout.value,
                    mp3_bitrate,
                    slug,
                    prefs.model_dump_json(),
                    now,
                    now,
                ),
            )
            family_id = int(cur.lastrowid)

        kid_names = [k.strip() for k in payload.initial_kids if k.strip()] or ["Kids"]
        palette = ["#6366f1", "#ec4899", "#10b981", "#f59e0b", "#06b6d4"]
        for i, name in enumerate(kid_names):
            self.create_kid(
                family_id,
                KidProfileCreate(
                    name=name,
                    accent_color=palette[i % len(palette)],
                    age_tier=payload.default_age_tier,
                ),
            )
        fam = self.get_family(family_id)
        assert fam is not None
        return fam

    def get_family(self, family_id: int) -> Optional[FamilyRecord]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM families WHERE id = ?", (family_id,)
            ).fetchone()
        if not row:
            return None
        return self._row_to_family(row, self.list_kids(family_id))

    def get_family_by_slug(self, slug: str) -> Optional[FamilyRecord]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM families WHERE slug = ?", (slug.strip().lower(),)
            ).fetchone()
        if not row:
            return None
        return self._row_to_family(row, self.list_kids(int(row["id"])))

    def list_families(self) -> list[FamilyRecord]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM families ORDER BY id ASC").fetchall()
        return [self._row_to_family(r, self.list_kids(int(r["id"]))) for r in rows]

    def find_families_for_email(self, email: str) -> list[FamilyRecord]:
        norm = email.strip().lower()
        return [f for f in self.list_families() if norm in [e.lower() for e in f.parent_emails]]

    def verify_family_pin(self, family_id: int, pin: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT parent_pin_hash FROM families WHERE id = ?", (family_id,)
            ).fetchone()
        if not row:
            return False
        return verify_pin(pin, str(row["parent_pin_hash"] or ""))

    def set_family_pin(self, family_id: int, new_pin: str) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE families
                SET parent_pin_hash = ?, parent_pin_is_default = ?, updated_at = ?
                WHERE id = ?
                """,
                (hash_pin(new_pin), 1 if new_pin == "1234" else 0, _utc_now_iso(), family_id),
            )
            return cur.rowcount > 0

    def rotate_webdav_credentials(self, family_id: int) -> Optional[tuple[str, str]]:
        fam = self.get_family(family_id)
        if not fam:
            return None
        username = fam.webdav_username or fam.slug
        raw_password = secrets.token_urlsafe(18)
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE families
                SET webdav_enabled = 1, webdav_username = ?, webdav_password_hash = ?, updated_at = ?
                WHERE id = ?
                """,
                (username, hash_pin(raw_password), _utc_now_iso(), family_id),
            )
        return username, raw_password

    def verify_webdav_credentials(self, slug: str, username: str, password: str) -> Optional[FamilyRecord]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM families WHERE slug = ?",
                (slug.strip().lower(),),
            ).fetchone()
        if not row or not bool(row["webdav_enabled"]):
            return None
        stored_user = str(row["webdav_username"] or row["slug"])
        stored_hash = str(row["webdav_password_hash"] or "")
        if username != stored_user or not stored_hash:
            return None
        if not verify_pin(password, stored_hash):
            return None
        return self._row_to_family(row, self.list_kids(int(row["id"])))

    def update_family_settings(
        self, family_id: int, payload: FamilySettingsUpdate
    ) -> Optional[FamilyRecord]:
        existing = self.get_family(family_id)
        if not existing:
            return None
        assignments: list[str] = []
        values: list[Any] = []
        data = payload.model_dump(exclude_none=True)
        for key, value in data.items():
            if key == "parent_emails":
                cleaned = sorted({e.strip().lower() for e in value if e.strip()})
                assignments.append("parent_emails_json = ?")
                values.append(json.dumps(cleaned))
            elif key == "blocked_words":
                cleaned = [w.strip() for w in value if w.strip()]
                assignments.append("blocked_words_json = ?")
                values.append(json.dumps(cleaned))
            elif key == "blocked_artists":
                cleaned = [a.strip() for a in value if a.strip()]
                assignments.append("blocked_artists_json = ?")
                values.append(json.dumps(cleaned))
            elif key == "notification_prefs":
                prefs = NotificationPrefs.model_validate(value)
                assignments.append("notification_prefs_json = ?")
                values.append(prefs.model_dump_json())
            elif key in {"policy_mode", "default_age_tier", "export_layout"}:
                assignments.append(f"{key} = ?")
                values.append(value.value if hasattr(value, "value") else str(value))
            elif key in {
                "prefer_clean_edits",
                "auto_substitute_clean_edit",
                "include_lrc_on_export",
                "webdav_enabled",
            }:
                assignments.append(f"{key} = ?")
                values.append(1 if value else 0)
            else:
                assignments.append(f"{key} = ?")
                values.append(value)

        if not assignments:
            return existing
        assignments.append("updated_at = ?")
        values.append(_utc_now_iso())
        values.append(family_id)
        with self._conn() as conn:
            conn.execute(
                f"UPDATE families SET {', '.join(assignments)} WHERE id = ?",
                values,
            )
        return self.get_family(family_id)

    def mark_family_digest_sent(self, family_id: int, request_ids: list[int]) -> None:
        now = _utc_now_iso()
        with self._conn() as conn:
            conn.execute(
                "UPDATE families SET last_digest_sent_at = ?, updated_at = ? WHERE id = ?",
                (now, now, family_id),
            )
            if request_ids:
                placeholders = ", ".join("?" for _ in request_ids)
                conn.execute(
                    f"UPDATE requests SET digest_notified_at = ? WHERE family_id = ? AND id IN ({placeholders})",
                    [now, family_id, *request_ids],
                )

    def delete_family(self, family_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM families WHERE id = ?", (family_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Requests
    # ------------------------------------------------------------------

    def _row_to_record(self, row: sqlite3.Row) -> MusicRequestRecord:
        catalog_meta = None
        if row["catalog_metadata_json"]:
            catalog_meta = CatalogTrack.model_validate_json(row["catalog_metadata_json"])
        return MusicRequestRecord(
            id=int(row["id"]),
            family_id=int(row["family_id"]),
            kid_id=int(row["kid_id"]) if row["kid_id"] is not None else None,
            query=row["query"],
            requester_name=row["requester_name"],
            source=RequestSource(row["source"]),
            status=RequestStatus(row["status"]),
            status_detail=row["status_detail"],
            explicit_verdict=ExplicitVerdict(row["explicit_verdict"]),
            safety_reasons=json.loads(row["safety_reasons_json"] or "[]"),
            flagged_words=json.loads(row["flagged_words_json"] or "[]"),
            lyrics_text=row["lyrics_text"] or "",
            title=row["title"],
            artist=row["artist"],
            album_artist=row["album_artist"],
            album=row["album"],
            year=row["year"],
            genre=row["genre"],
            track_number=int(row["track_number"]),
            track_count=int(row["track_count"]),
            disc_number=int(row["disc_number"]),
            disc_count=int(row["disc_count"]),
            duration_sec=int(row["duration_sec"]),
            artwork_url=row["artwork_url"],
            preview_url=row["preview_url"] or (catalog_meta.preview_url if catalog_meta else ""),
            source_url=row["source_url"],
            youtube_url=row["youtube_url"],
            youtube_title=row["youtube_title"],
            acquisition_source=row["acquisition_source"],
            lidarr_album_id=int(row["lidarr_album_id"]),
            file_path=row["file_path"],
            mp3_cache_path=row["mp3_cache_path"],
            lyrics_embedded=bool(row["lyrics_embedded"]),
            plex_scanned=bool(row["plex_scanned"]),
            keep_item_id=row["keep_item_id"],
            approved_by_email=row["approved_by_email"],
            synced_to_player_at=_parse_dt(row["synced_to_player_at"]),
            digest_notified_at=_parse_dt(row["digest_notified_at"]),
            catalog_metadata=catalog_meta,
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    def create_request(
        self,
        *,
        family_id: int,
        query: str,
        requester_name: str,
        source: RequestSource,
        status: RequestStatus,
        kid_id: Optional[int] = None,
        status_detail: str = "",
        explicit_verdict: ExplicitVerdict = ExplicitVerdict.UNVERIFIED,
        safety_reasons: Optional[list[str]] = None,
        flagged_words: Optional[list[str]] = None,
        lyrics_text: str = "",
        track: Optional[CatalogTrack] = None,
        source_url: str = "",
        keep_item_id: str = "",
        approved_by_email: str = "",
    ) -> MusicRequestRecord:
        now = _utc_now_iso()
        catalog_json = track.model_dump_json() if track else None
        with self._conn() as conn:
            cursor = conn.execute(
                """
                INSERT INTO requests (
                    family_id, kid_id, query, requester_name, source, status, status_detail,
                    explicit_verdict, safety_reasons_json, flagged_words_json, lyrics_text,
                    title, artist, album_artist, album, year, genre,
                    track_number, track_count, disc_number, disc_count,
                    duration_sec, artwork_url, preview_url, source_url, keep_item_id,
                    approved_by_email, catalog_metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    family_id,
                    kid_id,
                    query,
                    requester_name,
                    source.value,
                    status.value,
                    status_detail,
                    explicit_verdict.value,
                    json.dumps(safety_reasons or []),
                    json.dumps(flagged_words or []),
                    lyrics_text,
                    track.title if track else query,
                    track.artist if track else "",
                    (track.album_artist or track.artist) if track else "",
                    track.album if track else "",
                    track.year if track else "",
                    track.genre if track else "",
                    track.track_number if track else 1,
                    track.track_count if track else 1,
                    track.disc_number if track else 1,
                    track.disc_count if track else 1,
                    track.duration_sec if track else 0,
                    track.artwork_url if track else "",
                    track.preview_url if track else "",
                    source_url,
                    keep_item_id,
                    approved_by_email,
                    catalog_json,
                    now,
                    now,
                ),
            )
            request_id = int(cursor.lastrowid)
        rec = self.get_request(request_id)
        assert rec is not None
        return rec

    def get_request(
        self, request_id: int, family_id: Optional[int] = None
    ) -> Optional[MusicRequestRecord]:
        with self._conn() as conn:
            if family_id is not None:
                row = conn.execute(
                    "SELECT * FROM requests WHERE id = ? AND family_id = ?",
                    (request_id, family_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM requests WHERE id = ?", (request_id,)
                ).fetchone()
        return self._row_to_record(row) if row else None

    def list_requests(
        self,
        *,
        family_id: Optional[int] = None,
        kid_id: Optional[int] = None,
        status: Optional[RequestStatus] = None,
        requester_name: Optional[str] = None,
        source: Optional[RequestSource] = None,
        exclude_source: Optional[RequestSource] = None,
        unsynced_only: bool = False,
        undigested_only: bool = False,
        limit: int = 200,
    ) -> list[MusicRequestRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if family_id is not None:
            clauses.append("family_id = ?")
            params.append(family_id)
        if kid_id is not None:
            clauses.append("kid_id = ?")
            params.append(kid_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        if requester_name:
            clauses.append("requester_name = ?")
            params.append(requester_name)
        if source is not None:
            clauses.append("source = ?")
            params.append(source.value)
        if exclude_source is not None:
            clauses.append("source != ?")
            params.append(exclude_source.value)
        if unsynced_only:
            clauses.append("synced_to_player_at IS NULL")
        if undigested_only:
            clauses.append("digest_notified_at IS NULL")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM requests {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def delete_request(self, request_id: int, family_id: Optional[int] = None) -> bool:
        with self._conn() as conn:
            if family_id is not None:
                cursor = conn.execute(
                    "DELETE FROM requests WHERE id = ? AND family_id = ?",
                    (request_id, family_id),
                )
            else:
                cursor = conn.execute("DELETE FROM requests WHERE id = ?", (request_id,))
            return cursor.rowcount > 0

    def cleanup_requests(
        self,
        *,
        family_id: int,
        scope: str = "finished",
        source: Optional[RequestSource] = None,
        exclude_source: Optional[RequestSource] = None,
    ) -> int:
        if scope == "completed":
            statuses = (RequestStatus.COMPLETED.value,)
        elif scope == "errors":
            statuses = (
                RequestStatus.BLOCKED.value,
                RequestStatus.DECLINED.value,
                RequestStatus.FAILED.value,
            )
        else:
            statuses = (
                RequestStatus.COMPLETED.value,
                RequestStatus.BLOCKED.value,
                RequestStatus.DECLINED.value,
                RequestStatus.FAILED.value,
            )
        placeholders = ", ".join("?" for _ in statuses)
        clauses = ["family_id = ?", f"status IN ({placeholders})"]
        params: list[Any] = [family_id, *statuses]
        if source is not None:
            clauses.append("source = ?")
            params.append(source.value)
        if exclude_source is not None:
            clauses.append("source != ?")
            params.append(exclude_source.value)
        with self._conn() as conn:
            cursor = conn.execute(
                f"DELETE FROM requests WHERE {' AND '.join(clauses)}",
                params,
            )
            return cursor.rowcount

    def update_request(self, request_id: int, **fields: Any) -> Optional[MusicRequestRecord]:
        if not fields:
            return self.get_request(request_id)
        allowed = {
            "status",
            "status_detail",
            "explicit_verdict",
            "safety_reasons",
            "flagged_words",
            "lyrics_text",
            "title",
            "artist",
            "album_artist",
            "album",
            "year",
            "genre",
            "track_number",
            "track_count",
            "disc_number",
            "disc_count",
            "duration_sec",
            "artwork_url",
            "preview_url",
            "source_url",
            "youtube_url",
            "youtube_title",
            "acquisition_source",
            "lidarr_album_id",
            "file_path",
            "mp3_cache_path",
            "lyrics_embedded",
            "plex_scanned",
            "approved_by_email",
            "synced_to_player_at",
            "digest_notified_at",
            "catalog_metadata",
        }
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"Unsupported request field update: {key}")
            if key == "safety_reasons":
                assignments.append("safety_reasons_json = ?")
                values.append(json.dumps(value))
            elif key == "flagged_words":
                assignments.append("flagged_words_json = ?")
                values.append(json.dumps(value))
            elif key == "catalog_metadata":
                assignments.append("catalog_metadata_json = ?")
                values.append(value.model_dump_json() if value else None)
            elif key in {"status", "explicit_verdict"} and hasattr(value, "value"):
                assignments.append(f"{key} = ?")
                values.append(value.value)
            elif key in {"lyrics_embedded", "plex_scanned"}:
                assignments.append(f"{key} = ?")
                values.append(1 if value else 0)
            elif key in {"synced_to_player_at", "digest_notified_at"}:
                assignments.append(f"{key} = ?")
                values.append(value.isoformat() if isinstance(value, datetime) else value)
            else:
                assignments.append(f"{key} = ?")
                values.append(value)
        assignments.append("updated_at = ?")
        values.append(_utc_now_iso())
        values.append(request_id)
        with self._conn() as conn:
            conn.execute(
                f"UPDATE requests SET {', '.join(assignments)} WHERE id = ?",
                values,
            )
        return self.get_request(request_id)

    def mark_requests_synced(
        self, family_id: int, request_ids: list[int], synced: bool = True
    ) -> int:
        if not request_ids:
            return 0
        placeholders = ", ".join("?" for _ in request_ids)
        ts = _utc_now_iso() if synced else None
        with self._conn() as conn:
            cur = conn.execute(
                f"""
                UPDATE requests
                SET synced_to_player_at = ?, updated_at = ?
                WHERE family_id = ? AND status = ? AND id IN ({placeholders})
                """,
                [ts, _utc_now_iso(), family_id, RequestStatus.COMPLETED.value, *request_ids],
            )
            return cur.rowcount

    def claim_next_queued_request(self) -> Optional[MusicRequestRecord]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT id FROM requests WHERE status = ? ORDER BY id ASC LIMIT 1",
                (RequestStatus.QUEUED.value,),
            ).fetchone()
            if not row:
                return None
            request_id = int(row["id"])
            conn.execute(
                "UPDATE requests SET status = ?, status_detail = ?, updated_at = ? WHERE id = ? AND status = ?",
                (
                    RequestStatus.DOWNLOADING.value,
                    "Checking library & preparing acquisition...",
                    _utc_now_iso(),
                    request_id,
                    RequestStatus.QUEUED.value,
                ),
            )
        return self.get_request(request_id)

    def requeue_interrupted_jobs(self) -> int:
        with self._conn() as conn:
            cursor = conn.execute(
                """
                UPDATE requests
                SET status = ?, status_detail = ?, updated_at = ?
                WHERE status IN (?, ?, ?)
                """,
                (
                    RequestStatus.QUEUED.value,
                    "Re-queued after server restart",
                    _utc_now_iso(),
                    RequestStatus.SEARCHING_LIDARR.value,
                    RequestStatus.DOWNLOADING.value,
                    RequestStatus.TAGGING.value,
                ),
            )
            return cursor.rowcount

    # ------------------------------------------------------------------
    # Library Index
    # ------------------------------------------------------------------

    def upsert_library_entry(
        self,
        *,
        file_path: str,
        norm_artist: str,
        norm_title: str,
        title: str,
        artist: str,
        album: str,
        duration_sec: int,
        ext: str,
        mtime: float,
        file_size: int,
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO library_index (
                    file_path, norm_artist, norm_title, title, artist, album,
                    duration_sec, ext, mtime, file_size
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_path) DO UPDATE SET
                    norm_artist = excluded.norm_artist,
                    norm_title = excluded.norm_title,
                    title = excluded.title,
                    artist = excluded.artist,
                    album = excluded.album,
                    duration_sec = excluded.duration_sec,
                    ext = excluded.ext,
                    mtime = excluded.mtime,
                    file_size = excluded.file_size
                """,
                (
                    file_path,
                    norm_artist,
                    norm_title,
                    title,
                    artist,
                    album,
                    duration_sec,
                    ext,
                    mtime,
                    file_size,
                ),
            )

    def find_library_matches(self, norm_artist: str, norm_title: str) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM library_index
                WHERE norm_artist = ? AND norm_title = ?
                ORDER BY CASE ext WHEN '.mp3' THEN 0 WHEN '.flac' THEN 1 ELSE 2 END
                """,
                (norm_artist, norm_title),
            ).fetchall()
        return [dict(r) for r in rows]

    def prune_missing_library_paths(self, valid_paths: set[str]) -> int:
        with self._conn() as conn:
            rows = conn.execute("SELECT file_path FROM library_index").fetchall()
            stale = [r["file_path"] for r in rows if r["file_path"] not in valid_paths]
            if not stale:
                return 0
            for path in stale:
                conn.execute("DELETE FROM library_index WHERE file_path = ?", (path,))
            return len(stale)

    def count_library_entries(self) -> int:
        with self._conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM library_index").fetchone()
        return int(row["cnt"]) if row else 0

    # ------------------------------------------------------------------
    # Push Subscriptions
    # ------------------------------------------------------------------

    def upsert_push_subscription(
        self, family_id: int, endpoint: str, p256dh: str, auth: str
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO push_subscriptions(family_id, endpoint, p256dh, auth, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(endpoint) DO UPDATE SET
                    family_id = excluded.family_id,
                    p256dh = excluded.p256dh,
                    auth = excluded.auth
                """,
                (family_id, endpoint, p256dh, auth, _utc_now_iso()),
            )

    def list_push_subscriptions(self, family_id: int) -> list[dict[str, str]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT endpoint, p256dh, auth FROM push_subscriptions WHERE family_id = ?",
                (family_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_push_subscription(self, endpoint: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))

    # ------------------------------------------------------------------
    # Optional Google Keep Tracking
    # ------------------------------------------------------------------

    def has_seen_keep_item(self, keep_item_id: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM keep_seen_items WHERE keep_item_id = ?",
                (keep_item_id,),
            ).fetchone()
        return row is not None

    def mark_keep_item_seen(
        self, keep_item_id: str, raw_text: str, request_id: Optional[int] = None
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO keep_seen_items(keep_item_id, raw_text, request_id, processed_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(keep_item_id) DO NOTHING
                """,
                (keep_item_id, raw_text, request_id, _utc_now_iso()),
            )
