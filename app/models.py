from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field


class PolicyMode(str, Enum):
    HYBRID = "hybrid"
    STRICT = "strict"
    AUTO_CLEAN = "auto_clean"


class AgeTier(str, Enum):
    KID = "kid"
    TWEEN = "tween"
    TEEN = "teen"
    UNRESTRICTED = "unrestricted"


class ExportLayout(str, Enum):
    FLAT = "flat"
    ARTIST = "artist"
    PLEX = "plex"


class ApprovalNotifyMode(str, Enum):
    DAILY_DIGEST = "daily_digest"
    INSTANT = "instant"
    OFF = "off"


class WebhookType(str, Enum):
    NONE = "none"
    NTFY = "ntfy"
    DISCORD = "discord"
    GENERIC = "generic"


class AcquisitionSource(str, Enum):
    LIBRARY_HIT = "library_hit"
    LIDARR = "lidarr"
    YTDLP = "ytdlp"
    MANUAL = "manual"


class RequestSource(str, Enum):
    WEB = "web"
    IPAD = "ipad"
    GOOGLE_HOME = "google_home"
    PARENT = "parent"
    BULK = "bulk"


class RequestStatus(str, Enum):
    PENDING_APPROVAL = "pending_approval"
    QUEUED = "queued"
    SEARCHING_LIDARR = "searching_lidarr"
    DOWNLOADING = "downloading"
    TAGGING = "tagging"
    COMPLETED = "completed"
    BLOCKED = "blocked"
    DECLINED = "declined"
    FAILED = "failed"


class ExplicitVerdict(str, Enum):
    CLEAN = "clean"
    CLEANED_EDIT = "cleaned_edit"
    EXPLICIT = "explicit"
    UNVERIFIED = "unverified"


class CatalogTrack(BaseModel):
    provider: str = "itunes"
    track_id: str = ""
    collection_id: str = ""
    title: str
    artist: str
    album_artist: str = ""
    album: str = ""
    year: str = ""
    genre: str = ""
    track_number: int = 1
    track_count: int = 1
    disc_number: int = 1
    disc_count: int = 1
    duration_sec: int = 0
    explicit_verdict: ExplicitVerdict = ExplicitVerdict.UNVERIFIED
    is_explicit: bool = False
    collection_explicit: bool = False
    artwork_url: str = ""
    preview_url: str = ""
    musicbrainz_recording_id: str = ""
    musicbrainz_release_id: str = ""
    lyric_snippet: str = ""
    matched_by_lyrics: bool = False
    recommendation_reason: str = ""
    clean_alternative: Optional["CatalogTrack"] = None


CatalogTrack.model_rebuild()


class CatalogAlbum(BaseModel):
    provider: str = "itunes"
    album_id: str = ""
    title: str
    artist: str
    year: str = ""
    genre: str = ""
    track_count: int = 0
    explicit_verdict: ExplicitVerdict = ExplicitVerdict.UNVERIFIED
    is_explicit: bool = False
    artwork_url: str = ""
    clean_alternative_id: str = ""


class SafetyAssessment(BaseModel):
    verdict: ExplicitVerdict
    allowed_auto: bool
    requires_approval: bool
    blocked: bool
    reasons: list[str] = Field(default_factory=list)
    matched_profanity: list[str] = Field(default_factory=list)
    flagged_lyric_lines: list[str] = Field(default_factory=list)
    clean_alternative: Optional[CatalogTrack] = None


class SearchTrackResult(BaseModel):
    track: CatalogTrack
    safety: SafetyAssessment


class SearchAlbumResult(BaseModel):
    album: CatalogAlbum
    safety: SafetyAssessment


class AlbumDetailsResult(BaseModel):
    album: CatalogAlbum
    safety: SafetyAssessment
    tracks: list[SearchTrackResult] = Field(default_factory=list)


class NotificationPrefs(BaseModel):
    approval_mode: ApprovalNotifyMode = ApprovalNotifyMode.DAILY_DIGEST
    digest_time_hhmm: str = Field(default="19:00", pattern=r"^\d{2}:\d{2}$")
    digest_timezone: str = "America/Los_Angeles"
    notify_ready_to_sync: bool = True
    email_recipients: list[str] = Field(default_factory=list)
    web_push_enabled: bool = False
    web_push_on_pending: bool = True
    web_push_on_ready: bool = True
    webhook_type: WebhookType = WebhookType.NONE
    webhook_url: str = ""
    webhook_on_pending: bool = True
    webhook_on_ready: bool = True


class KidProfile(BaseModel):
    id: int
    family_id: int
    name: str
    avatar: str = "headphones"
    accent_color: str = "#6366f1"
    age_tier: AgeTier = AgeTier.KID
    export_layout: Optional[ExportLayout] = None
    created_at: datetime


class KidProfileCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=40)
    avatar: str = Field(default="headphones", max_length=32)
    accent_color: str = Field(default="#6366f1", max_length=20)
    age_tier: AgeTier = AgeTier.KID
    export_layout: Optional[ExportLayout] = None


class KidProfileUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=40)
    avatar: Optional[str] = Field(default=None, max_length=32)
    accent_color: Optional[str] = Field(default=None, max_length=20)
    age_tier: Optional[AgeTier] = None
    export_layout: Optional[ExportLayout] = None
    clear_export_layout: bool = False


class FamilyRecord(BaseModel):
    id: int
    slug: str
    name: str
    parent_emails: list[str] = Field(default_factory=list)
    policy_mode: PolicyMode = PolicyMode.HYBRID
    default_age_tier: AgeTier = AgeTier.KID
    prefer_clean_edits: bool = True
    auto_substitute_clean_edit: bool = False
    max_track_duration_sec: int = 600
    max_duration_diff_sec: int = 20
    blocked_words: list[str] = Field(default_factory=list)
    blocked_artists: list[str] = Field(default_factory=list)
    export_layout: ExportLayout = ExportLayout.FLAT
    include_lrc_on_export: bool = False
    mp3_bitrate: int = 320
    webdav_enabled: bool = False
    webdav_username: str = ""
    webdav_password_configured: bool = False
    parent_pin_is_default: bool = True
    notification_prefs: NotificationPrefs = Field(default_factory=NotificationPrefs)
    last_digest_sent_at: Optional[datetime] = None
    kids: list[KidProfile] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class FamilyCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    slug: Optional[str] = Field(default=None, max_length=48)
    parent_emails: list[str] = Field(default_factory=list)
    parent_pin: str = Field(default="1234", min_length=4, max_length=20)
    policy_mode: PolicyMode = PolicyMode.STRICT
    default_age_tier: AgeTier = AgeTier.KID
    export_layout: ExportLayout = ExportLayout.FLAT
    initial_kids: list[str] = Field(default_factory=list)


class FamilySettingsUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    parent_emails: Optional[list[str]] = None
    policy_mode: Optional[PolicyMode] = None
    default_age_tier: Optional[AgeTier] = None
    prefer_clean_edits: Optional[bool] = None
    auto_substitute_clean_edit: Optional[bool] = None
    max_track_duration_sec: Optional[int] = Field(default=None, ge=60, le=3600)
    max_duration_diff_sec: Optional[int] = Field(default=None, ge=5, le=120)
    blocked_words: Optional[list[str]] = None
    blocked_artists: Optional[list[str]] = None
    export_layout: Optional[ExportLayout] = None
    include_lrc_on_export: Optional[bool] = None
    mp3_bitrate: Optional[int] = Field(default=None, ge=128, le=320)
    webdav_enabled: Optional[bool] = None
    notification_prefs: Optional[NotificationPrefs] = None


class WebDavCredentialsResponse(BaseModel):
    webdav_enabled: bool
    webdav_url: str
    username: str
    password: str


class AuthUser(BaseModel):
    email: str
    role: Literal["super_admin", "family"]
    auth_mode: Literal["cloudflare", "dev"]
    family_ids: list[int] = Field(default_factory=list)
    active_family_id: Optional[int] = None


class MusicRequestCreate(BaseModel):
    query: str = Field(..., min_length=1, max_length=300)
    requester_name: str = Field(default="Kids", min_length=1, max_length=40)
    kid_id: Optional[int] = None
    source: RequestSource = RequestSource.WEB
    catalog_track: Optional[CatalogTrack] = None
    source_url: Optional[str] = None
    use_clean_alternative: bool = False
    parent_override: bool = False


class AlbumRequestCreate(BaseModel):
    provider: str = Field(default="itunes", pattern="^(itunes|deezer)$")
    album_id: str = Field(..., min_length=1, max_length=80)
    requester_name: str = Field(default="Kids", min_length=1, max_length=40)
    kid_id: Optional[int] = None
    source: RequestSource = RequestSource.WEB
    skip_explicit: bool = True
    parent_override: bool = False


class AlbumRequestResponse(BaseModel):
    album_title: str
    artist: str
    total_tracks: int
    queued_count: int
    pending_count: int
    blocked_count: int
    skipped_explicit_count: int = 0
    requests: list["MusicRequestRecord"] = Field(default_factory=list)


class BulkImportPreviewRequest(BaseModel):
    raw_text: str = Field(..., min_length=1, max_length=25000)
    kid_id: Optional[int] = None
    max_items: int = Field(default=40, ge=1, le=100)


class BulkImportItem(BaseModel):
    raw_line: str
    matched: bool = False
    track: Optional[CatalogTrack] = None
    safety: Optional[SafetyAssessment] = None
    error: str = ""


class BulkImportPreviewResponse(BaseModel):
    source_type: str = "lines"
    total_lines: int
    items: list[BulkImportItem] = Field(default_factory=list)


class BulkImportCommitRequest(BaseModel):
    kid_id: Optional[int] = None
    requester_name: str = Field(default="Parent", min_length=1, max_length=40)
    tracks: list[CatalogTrack] = Field(default_factory=list)
    skip_explicit: bool = True
    use_clean_alternatives: bool = True
    parent_override: bool = False


class BulkImportCommitResponse(BaseModel):
    queued_count: int
    skipped_count: int
    blocked_count: int
    requests: list["MusicRequestRecord"] = Field(default_factory=list)


class RequestCleanupPayload(BaseModel):
    scope: str = Field(default="finished", pattern="^(completed|errors|finished)$")


class RequestCleanupResponse(BaseModel):
    deleted_count: int
    scope: str


class LibraryCoverItem(BaseModel):
    id: str
    title: str = ""
    artist: str = ""
    album: str = ""
    url: str


class MusicRequestRecord(BaseModel):
    id: int
    family_id: int
    kid_id: Optional[int] = None
    query: str
    requester_name: str
    source: RequestSource
    status: RequestStatus
    status_detail: str = ""
    explicit_verdict: ExplicitVerdict = ExplicitVerdict.UNVERIFIED
    safety_reasons: list[str] = Field(default_factory=list)
    flagged_words: list[str] = Field(default_factory=list)
    lyrics_text: str = ""
    title: str = ""
    artist: str = ""
    album_artist: str = ""
    album: str = ""
    year: str = ""
    genre: str = ""
    track_number: int = 1
    track_count: int = 1
    disc_number: int = 1
    disc_count: int = 1
    duration_sec: int = 0
    artwork_url: str = ""
    preview_url: str = ""
    source_url: str = ""
    youtube_url: str = ""
    youtube_title: str = ""
    acquisition_source: str = ""
    lidarr_album_id: int = 0
    file_path: str = ""
    mp3_cache_path: str = ""
    lyrics_embedded: bool = False
    plex_scanned: bool = False
    keep_item_id: str = ""
    approved_by_email: str = ""
    synced_to_player_at: Optional[datetime] = None
    digest_notified_at: Optional[datetime] = None
    catalog_metadata: Optional[CatalogTrack] = None
    created_at: datetime
    updated_at: datetime


AlbumRequestResponse.model_rebuild()
BulkImportCommitResponse.model_rebuild()


class ParentLoginRequest(BaseModel):
    pin: str = Field(..., min_length=4, max_length=20)


class PinChangeRequest(BaseModel):
    current_pin: str = Field(..., min_length=4, max_length=20)
    new_pin: str = Field(..., min_length=4, max_length=20)


class ApproveRequestPayload(BaseModel):
    title: Optional[str] = None
    artist: Optional[str] = None
    album_artist: Optional[str] = None
    album: Optional[str] = None
    year: Optional[str] = None
    genre: Optional[str] = None
    track_number: Optional[int] = Field(default=None, ge=1, le=999)
    disc_number: Optional[int] = Field(default=None, ge=1, le=99)
    source_url: Optional[str] = None
    use_clean_alternative: bool = False
    override_explicit: bool = False


class DeclineRequestPayload(BaseModel):
    reason: str = Field(default="Not approved by parent", max_length=200)


class SyncMarkPayload(BaseModel):
    request_ids: list[int] = Field(default_factory=list)
    synced: bool = True


class ExportTrackManifestItem(BaseModel):
    request_id: int
    kid_id: Optional[int] = None
    requester_name: str
    title: str
    artist: str
    album: str
    relative_path: str
    lrc_relative_path: str = ""
    download_url: str
    lrc_download_url: str = ""
    file_size_bytes: int = 0
    synced: bool = False
    synced_to_player_at: Optional[datetime] = None


class PushSubscriptionPayload(BaseModel):
    endpoint: str
    keys: dict[str, str]


class GlobalSettingsView(BaseModel):
    public_base_url: str = ""
    lidarr_enabled: bool = False
    lidarr_url: str = ""
    lidarr_api_key_configured: bool = False
    lidarr_quality_profile_id: int = 1
    lidarr_metadata_profile_id: int = 1
    lidarr_root_folder: str = "/music"
    lidarr_timeout_sec: int = 180
    plex_url: str = ""
    plex_token_configured: bool = False
    plex_music_section_id: str = ""
    plex_library_path_prefix: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password_configured: bool = False
    smtp_from: str = ""
    smtp_use_tls: bool = True
    smtp_use_ssl: bool = False
    lastfm_api_key_configured: bool = False
    google_keep_enabled: bool = False
    google_keep_email: str = ""
    google_keep_token_configured: bool = False
    google_keep_list_name: str = "Music Requests"
    google_keep_poll_seconds: int = 45
    google_cast_enabled: bool = False
    google_cast_devices: list[str] = Field(default_factory=list)


class GlobalSettingsUpdate(BaseModel):
    public_base_url: Optional[str] = None
    lidarr_enabled: Optional[bool] = None
    lidarr_url: Optional[str] = None
    lidarr_api_key: Optional[str] = None
    lidarr_quality_profile_id: Optional[int] = Field(default=None, ge=1)
    lidarr_metadata_profile_id: Optional[int] = Field(default=None, ge=1)
    lidarr_root_folder: Optional[str] = None
    lidarr_timeout_sec: Optional[int] = Field(default=None, ge=15, le=1800)
    plex_url: Optional[str] = None
    plex_token: Optional[str] = None
    plex_music_section_id: Optional[str] = None
    plex_library_path_prefix: Optional[str] = None
    smtp_host: Optional[str] = None
    smtp_port: Optional[int] = Field(default=None, ge=1, le=65535)
    smtp_user: Optional[str] = None
    smtp_password: Optional[str] = None
    smtp_from: Optional[str] = None
    smtp_use_tls: Optional[bool] = None
    smtp_use_ssl: Optional[bool] = None
    lastfm_api_key: Optional[str] = None
    google_keep_enabled: Optional[bool] = None
    google_keep_email: Optional[str] = None
    google_keep_master_token: Optional[str] = None
    google_keep_list_name: Optional[str] = None
    google_keep_poll_seconds: Optional[int] = Field(default=None, ge=15, le=3600)
    google_cast_enabled: Optional[bool] = None
    google_cast_devices: Optional[list[str]] = None


class CastAnnounceRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=300)
    devices: Optional[list[str]] = None
