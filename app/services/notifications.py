from __future__ import annotations

import asyncio
import base64
import html
import json
import logging
import smtplib
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app.config import Settings, resolve_public_base_url
from app.database import Database
from app.models import (
    ApprovalNotifyMode,
    FamilyRecord,
    MusicRequestRecord,
    RequestStatus,
    WebhookType,
)
from app.services.http_client import make_async_client

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# VAPID Web Push Key Management
# ---------------------------------------------------------------------------

def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def ensure_vapid_keys(vapid_path: Path) -> dict[str, str]:
    """Load or generate ECDSA P-256 VAPID keys for free PWA Web Push notifications."""
    if vapid_path.is_file():
        try:
            data = json.loads(vapid_path.read_text(encoding="utf-8"))
            if data.get("public_key") and data.get("private_pem"):
                return data
        except Exception:
            pass

    vapid_path.parent.mkdir(parents=True, exist_ok=True)
    private_key = ec.generate_private_key(ec.SECP256R1())
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    public_raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    keys = {
        "public_key": _b64url(public_raw),
        "private_pem": private_pem,
    }
    vapid_path.write_text(json.dumps(keys, indent=2), encoding="utf-8")
    try:
        vapid_path.chmod(0o600)
    except OSError:
        pass
    return keys


# ---------------------------------------------------------------------------
# SMTP Email Delivery
# ---------------------------------------------------------------------------

def _smtp_send_sync(
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    from_addr: str,
    to_addrs: list[str],
    subject: str,
    text_body: str,
    html_body: str,
    use_tls: bool = True,
    use_ssl: bool = False,
) -> None:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr or user
    msg["To"] = ", ".join(to_addrs)
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=15) as server:
            if user and password:
                server.login(user, password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=15) as server:
            server.ehlo()
            if use_tls:
                server.starttls()
                server.ehlo()
            if user and password:
                server.login(user, password)
            server.send_message(msg)


async def send_email(
    *,
    raw_global_settings: dict[str, Any],
    to_addrs: list[str],
    subject: str,
    text_body: str,
    html_body: str,
) -> bool:
    host = str(raw_global_settings.get("smtp_host") or "").strip()
    recipients = [a.strip() for a in to_addrs if a and "@" in a]
    if not host or not recipients:
        return False

    port = int(raw_global_settings.get("smtp_port") or 587)
    user = str(raw_global_settings.get("smtp_user") or "").strip()
    password = str(raw_global_settings.get("smtp_password") or "")
    from_addr = str(raw_global_settings.get("smtp_from") or user or "pockettunes@localhost").strip()
    use_tls = bool(raw_global_settings.get("smtp_use_tls", True))
    use_ssl = bool(raw_global_settings.get("smtp_use_ssl", False))

    await asyncio.to_thread(
        _smtp_send_sync,
        host=host,
        port=port,
        user=user,
        password=password,
        from_addr=from_addr,
        to_addrs=recipients,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        use_tls=use_tls,
        use_ssl=use_ssl,
    )
    return True


def _family_email_recipients(family: FamilyRecord) -> list[str]:
    if family.notification_prefs.email_recipients:
        return [e for e in family.notification_prefs.email_recipients if "@" in e]
    return [e for e in family.parent_emails if "@" in e]


def _render_email_shell(title: str, subtitle: str, body_html: str, cta_url: str, cta_label: str) -> str:
    return f"""<!doctype html>
<html>
<body style="margin:0;padding:24px;background:#0f172a;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#e2e8f0;">
  <div style="max-width:600px;margin:0 auto;background:#1e293b;border-radius:16px;overflow:hidden;border:1px solid #334155;">
    <div style="padding:24px 28px;background:linear-gradient(135deg,#6366f1,#06b6d4);">
      <div style="font-size:12px;letter-spacing:0.12em;text-transform:uppercase;color:#e0f2fe;font-weight:700;">PocketTunes</div>
      <h1 style="margin:6px 0 4px;font-size:22px;color:#ffffff;">{html.escape(title)}</h1>
      <div style="font-size:14px;color:#e0f2fe;">{html.escape(subtitle)}</div>
    </div>
    <div style="padding:24px 28px;line-height:1.55;font-size:14px;">
      {body_html}
      <div style="margin-top:24px;">
        <a href="{html.escape(cta_url)}" style="display:inline-block;padding:12px 20px;background:#6366f1;color:#ffffff;text-decoration:none;border-radius:10px;font-weight:700;">{html.escape(cta_label)}</a>
      </div>
    </div>
    <div style="padding:14px 28px;background:#0f172a;font-size:12px;color:#94a3b8;">
      You can customize digest schedules, instant alerts, push, and webhooks anytime in PocketTunes &rarr; Parent Mode &rarr; Notifications.
    </div>
  </div>
</body>
</html>"""


# ---------------------------------------------------------------------------
# Web Push & Webhook Delivery
# ---------------------------------------------------------------------------

async def send_web_push_to_family(
    *,
    db: Database,
    settings: Settings,
    family: FamilyRecord,
    title: str,
    body: str,
    url: str = "/",
) -> int:
    if not family.notification_prefs.web_push_enabled:
        return 0
    subs = db.list_push_subscriptions(family.id)
    if not subs:
        return 0

    try:
        from pywebpush import WebPushException, webpush
    except ImportError:
        logger.warning("pywebpush not installed; skipping Web Push")
        return 0

    keys = ensure_vapid_keys(settings.vapid_keys_path)
    payload = json.dumps({"title": title, "body": body, "url": url})
    sent = 0

    def _send_one(sub: dict[str, str]) -> Optional[str]:
        try:
            webpush(
                subscription_info={
                    "endpoint": sub["endpoint"],
                    "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
                },
                data=payload,
                vapid_private_key=keys["private_pem"],
                vapid_claims={"sub": "mailto:pockettunes@localhost"},
            )
            return "ok"
        except WebPushException as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code in {404, 410}:
                return "gone"
            logger.debug("Web Push failed: %s", exc)
            return None
        except Exception as exc:
            logger.debug("Web Push error: %s", exc)
            return None

    for sub in subs:
        res = await asyncio.to_thread(_send_one, sub)
        if res == "ok":
            sent += 1
        elif res == "gone":
            db.delete_push_subscription(sub["endpoint"])
    return sent


async def send_webhook_notification(
    *,
    family: FamilyRecord,
    event: str,
    title: str,
    message: str,
    url: str = "",
) -> bool:
    prefs = family.notification_prefs
    if prefs.webhook_type == WebhookType.NONE or not prefs.webhook_url.strip():
        return False

    target = prefs.webhook_url.strip()
    try:
        async with make_async_client(timeout=10.0) as client:
            if prefs.webhook_type == WebhookType.NTFY:
                headers = {"Title": title, "Tags": "musical_note"}
                if url:
                    headers["Click"] = url
                resp = await client.post(target, content=message.encode("utf-8"), headers=headers)
            elif prefs.webhook_type == WebhookType.DISCORD:
                resp = await client.post(
                    target,
                    json={
                        "embeds": [
                            {
                                "title": title,
                                "description": message,
                                "url": url or None,
                                "color": 0x6366F1,
                            }
                        ]
                    },
                )
            else:
                resp = await client.post(
                    target,
                    json={
                        "app": "PocketTunes",
                        "family": family.name,
                        "event": event,
                        "title": title,
                        "message": message,
                        "url": url,
                    },
                )
            resp.raise_for_status()
            return True
    except Exception as exc:
        logger.warning("Webhook notification failed for family %s: %s", family.slug, exc)
        return False


# ---------------------------------------------------------------------------
# High-Level Event Triggers & Daily Digest Scheduler
# ---------------------------------------------------------------------------

async def notify_pending_approval_request(
    *,
    db: Database,
    settings: Settings,
    family: FamilyRecord,
    record: MusicRequestRecord,
) -> None:
    prefs = family.notification_prefs
    raw_global = db.get_global_settings_dict()
    base_url = resolve_public_base_url(
        str(raw_global.get("public_base_url") or settings.public_base_url),
        settings.port,
    )
    review_url = f"{base_url}/#approvals"
    song_label = f"{record.title or record.query}" + (f" by {record.artist}" if record.artist else "")
    reason_line = "; ".join(record.safety_reasons) or "Waiting for parent review"

    if prefs.approval_mode == ApprovalNotifyMode.INSTANT:
        recipients = _family_email_recipients(family)
        if recipients:
            body_html = (
                f"<p><strong>{html.escape(record.requester_name)}</strong> requested a new song:</p>"
                f"<div style='padding:14px;background:#0f172a;border-radius:10px;border:1px solid #334155;'>"
                f"<div style='font-size:16px;font-weight:700;color:#fff;'>{html.escape(song_label)}</div>"
                f"<div style='margin-top:6px;font-size:13px;color:#fbbf24;'>{html.escape(reason_line)}</div>"
                f"</div>"
            )
            html_doc = _render_email_shell(
                f"Song Request from {record.requester_name}",
                f"{family.name} • Parent Approval Needed",
                body_html,
                review_url,
                "Review & Approve",
            )
            text_body = (
                f"{record.requester_name} requested: {song_label}\n"
                f"Note: {reason_line}\n\n"
                f"Review & approve here: {review_url}\n"
            )
            try:
                await send_email(
                    raw_global_settings=raw_global,
                    to_addrs=recipients,
                    subject=f"[PocketTunes] {record.requester_name} requested: {song_label}",
                    text_body=text_body,
                    html_body=html_doc,
                )
                db.update_request(record.id, digest_notified_at=datetime.now(timezone.utc))
            except Exception as exc:
                logger.warning("Instant approval email failed: %s", exc)

    if prefs.web_push_enabled and prefs.web_push_on_pending:
        await send_web_push_to_family(
            db=db,
            settings=settings,
            family=family,
            title=f"Approval needed ({record.requester_name})",
            body=song_label,
            url=review_url,
        )

    if prefs.webhook_type != WebhookType.NONE and prefs.webhook_on_pending:
        await send_webhook_notification(
            family=family,
            event="pending_approval",
            title=f"Song Request from {record.requester_name}",
            message=f"{song_label}\n{reason_line}",
            url=review_url,
        )


async def notify_song_ready_to_sync(
    *,
    db: Database,
    settings: Settings,
    family: FamilyRecord,
    record: MusicRequestRecord,
) -> None:
    prefs = family.notification_prefs
    raw_global = db.get_global_settings_dict()
    base_url = resolve_public_base_url(
        str(raw_global.get("public_base_url") or settings.public_base_url),
        settings.port,
    )
    sync_url = f"{base_url}/#sync"
    song_label = f"{record.title or record.query}" + (f" by {record.artist}" if record.artist else "")
    unsynced = db.list_requests(
        family_id=family.id,
        status=RequestStatus.COMPLETED,
        unsynced_only=True,
        limit=500,
    )
    unsynced_count = len(unsynced)

    if prefs.notify_ready_to_sync:
        recipients = _family_email_recipients(family)
        if recipients:
            body_html = (
                f"<p><strong>{html.escape(song_label)}</strong> finished downloading and is ready for "
                f"<strong>{html.escape(record.requester_name)}</strong>'s MP3 player!</p>"
                f"<p style='color:#38bdf8;font-weight:600;'>You now have {unsynced_count} new song"
                f"{'' if unsynced_count == 1 else 's'} ready to sync or download as ZIP.</p>"
            )
            html_doc = _render_email_shell(
                "New Song Ready for MP3 Player",
                f"{family.name} • {unsynced_count} unsynced track{'' if unsynced_count == 1 else 's'}",
                body_html,
                sync_url,
                "Open MP3 Player Sync",
            )
            text_body = (
                f"{song_label} is ready for {record.requester_name}'s MP3 player!\n"
                f"Unsynced songs waiting: {unsynced_count}\n\n"
                f"Sync or download ZIP: {sync_url}\n"
            )
            try:
                await send_email(
                    raw_global_settings=raw_global,
                    to_addrs=recipients,
                    subject=f"[PocketTunes] Ready to sync: {song_label}",
                    text_body=text_body,
                    html_body=html_doc,
                )
            except Exception as exc:
                logger.warning("Ready-to-sync email failed: %s", exc)

    if prefs.web_push_enabled and prefs.web_push_on_ready:
        await send_web_push_to_family(
            db=db,
            settings=settings,
            family=family,
            title="Song Ready for MP3 Player",
            body=f"{song_label} ({unsynced_count} new ready to sync)",
            url=sync_url,
        )

    if prefs.webhook_type != WebhookType.NONE and prefs.webhook_on_ready:
        await send_webhook_notification(
            family=family,
            event="song_ready",
            title="Song Ready for MP3 Player",
            message=f"{song_label} is ready ({unsynced_count} new songs waiting to sync).",
            url=sync_url,
        )


async def send_family_daily_digest(
    *,
    db: Database,
    settings: Settings,
    family: FamilyRecord,
    force: bool = False,
) -> int:
    """Send a daily wrap-up digest email for all pending approvals in a family. Returns song count."""
    pending = db.list_requests(
        family_id=family.id,
        status=RequestStatus.PENDING_APPROVAL,
        undigested_only=(not force),
        limit=200,
    )
    if not pending:
        return 0

    recipients = _family_email_recipients(family)
    if not recipients:
        return 0

    raw_global = db.get_global_settings_dict()
    base_url = resolve_public_base_url(
        str(raw_global.get("public_base_url") or settings.public_base_url),
        settings.port,
    )
    review_url = f"{base_url}/#approvals"

    rows_html: list[str] = []
    lines_text: list[str] = []
    for rec in pending:
        song_label = f"{rec.title or rec.query}" + (f" — {rec.artist}" if rec.artist else "")
        note = "; ".join(rec.safety_reasons) or rec.explicit_verdict.value
        rows_html.append(
            f"<li style='margin-bottom:10px;padding:10px 12px;background:#0f172a;border-radius:8px;border:1px solid #334155;'>"
            f"<div style='font-weight:700;color:#fff;'>{html.escape(song_label)}</div>"
            f"<div style='font-size:12px;color:#94a3b8;margin-top:2px;'>Requested by <strong>{html.escape(rec.requester_name)}</strong> &bull; {html.escape(note)}</div>"
            f"</li>"
        )
        lines_text.append(f"- {song_label} (by {rec.requester_name}) [{note}]")

    body_html = (
        f"<p>Here is today's wrap-up of <strong>{len(pending)}</strong> song request"
        f"{'' if len(pending) == 1 else 's'} waiting for your approval:</p>"
        f"<ul style='list-style:none;padding:0;margin:14px 0;'>{''.join(rows_html)}</ul>"
    )
    html_doc = _render_email_shell(
        f"Daily Music Requests Wrap-Up ({len(pending)})",
        f"{family.name} • PocketTunes Digest",
        body_html,
        review_url,
        "Review & Approve Requests",
    )
    text_body = (
        f"PocketTunes Daily Wrap-Up for {family.name} ({len(pending)} pending):\n\n"
        + "\n".join(lines_text)
        + f"\n\nReview & approve here: {review_url}\n"
    )

    sent = await send_email(
        raw_global_settings=raw_global,
        to_addrs=recipients,
        subject=f"[PocketTunes] Daily Wrap-Up: {len(pending)} song request{'' if len(pending) == 1 else 's'} waiting",
        text_body=text_body,
        html_body=html_doc,
    )
    if sent:
        db.mark_family_digest_sent(family.id, [r.id for r in pending])
        return len(pending)
    return 0


def is_digest_due(family: FamilyRecord, now_utc: Optional[datetime] = None) -> bool:
    prefs = family.notification_prefs
    if prefs.approval_mode != ApprovalNotifyMode.DAILY_DIGEST:
        return False

    now_utc = now_utc or datetime.now(timezone.utc)
    try:
        tz = ZoneInfo(prefs.digest_timezone or "America/Los_Angeles")
    except Exception:
        tz = timezone.utc

    local_now = now_utc.astimezone(tz)
    try:
        hh, mm = [int(part) for part in (prefs.digest_time_hhmm or "19:00").split(":", 1)]
    except ValueError:
        hh, mm = 19, 0

    if (local_now.hour, local_now.minute) < (hh, mm):
        return False

    if family.last_digest_sent_at is not None:
        last_local = family.last_digest_sent_at.astimezone(tz)
        if last_local.date() >= local_now.date():
            return False

    return True


async def run_due_digests(db: Database, settings: Settings) -> int:
    total_sent = 0
    now_utc = datetime.now(timezone.utc)
    for family in db.list_families():
        if not is_digest_due(family, now_utc=now_utc):
            continue
        try:
            count = await send_family_daily_digest(db=db, settings=settings, family=family)
            if count > 0:
                total_sent += 1
        except Exception as exc:
            logger.warning("Daily digest failed for family %s: %s", family.slug, exc)
    return total_sent
