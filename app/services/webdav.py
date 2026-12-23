from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Optional
from urllib.parse import quote
from xml.sax.saxutils import escape

from fastapi import Request, Response
from fastapi.responses import FileResponse

from app.auth import parse_basic_auth
from app.config import Settings
from app.database import Database
from app.models import FamilyRecord
from app.services.exporter import (
    build_export_manifest,
    find_lrc_for_record,
    resolve_player_mp3_for_record,
)

logger = logging.getLogger(__name__)


@dataclass
class _VirtualNode:
    href: str
    display_name: str
    is_dir: bool
    file_path: Optional[Path] = None
    content_type: str = "audio/mpeg"
    content_length: int = 0
    mtime: float = 0.0


def _http_date(ts: float) -> str:
    dt = datetime.fromtimestamp(ts or datetime.now(timezone.utc).timestamp(), tz=timezone.utc)
    return format_datetime(dt, usegmt=True)


def _iso_date(ts: float) -> str:
    dt = datetime.fromtimestamp(ts or datetime.now(timezone.utc).timestamp(), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _encode_href(base_prefix: str, rel_path: str, is_dir: bool) -> str:
    parts = [quote(p, safe="") for p in rel_path.split("/") if p]
    joined = "/".join(parts)
    if joined:
        href = f"{base_prefix}/{joined}"
    else:
        href = base_prefix
    if is_dir and not href.endswith("/"):
        href += "/"
    return href


def _render_multistatus(nodes: list[_VirtualNode]) -> str:
    entries: list[str] = []
    for node in nodes:
        name_xml = escape(node.display_name)
        href_xml = escape(node.href)
        if node.is_dir:
            res_type = "<D:collection/>"
            extra_props = ""
        else:
            res_type = ""
            extra_props = (
                f"<D:getcontentlength>{node.content_length}</D:getcontentlength>"
                f"<D:getcontenttype>{escape(node.content_type)}</D:getcontenttype>"
            )
        entries.append(
            "<D:response>"
            f"<D:href>{href_xml}</D:href>"
            "<D:propstat>"
            "<D:prop>"
            f"<D:displayname>{name_xml}</D:displayname>"
            f"<D:resourcetype>{res_type}</D:resourcetype>"
            f"<D:getlastmodified>{_http_date(node.mtime)}</D:getlastmodified>"
            f"<D:creationdate>{_iso_date(node.mtime)}</D:creationdate>"
            f"{extra_props}"
            "</D:prop>"
            "<D:status>HTTP/1.1 200 OK</D:status>"
            "</D:propstat>"
            "</D:response>"
        )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<D:multistatus xmlns:D="DAV:">'
        + "".join(entries)
        + "</D:multistatus>"
    )


async def _build_virtual_tree(
    *,
    db: Database,
    settings: Settings,
    family: FamilyRecord,
    base_prefix: str,
) -> tuple[dict[str, _VirtualNode], dict[str, list[str]]]:
    """Build a virtual read-only directory tree of a family's approved MP3 files."""
    manifest = await build_export_manifest(
        db=db,
        settings=settings,
        family=family,
        kid_id=None,
        unsynced_only=False,
        include_kid_subfolders=(len(family.kids) > 1),
    )

    now_ts = datetime.now(timezone.utc).timestamp()
    nodes: dict[str, _VirtualNode] = {
        "": _VirtualNode(
            href=_encode_href(base_prefix, "", True),
            display_name=family.name,
            is_dir=True,
            mtime=now_ts,
        )
    }
    children: dict[str, list[str]] = {"": []}

    def _ensure_dir(rel_dir: str) -> None:
        if not rel_dir or rel_dir in nodes:
            return
        parent = "/".join(rel_dir.split("/")[:-1])
        _ensure_dir(parent)
        nodes[rel_dir] = _VirtualNode(
            href=_encode_href(base_prefix, rel_dir, True),
            display_name=rel_dir.split("/")[-1],
            is_dir=True,
            mtime=now_ts,
        )
        children.setdefault(parent, []).append(rel_dir)
        children.setdefault(rel_dir, [])

    def _add_file(rel_file: str, path: Path, content_type: str) -> None:
        norm = rel_file.strip("/")
        if norm in nodes or not path.is_file():
            return
        parent = "/".join(norm.split("/")[:-1])
        _ensure_dir(parent)
        try:
            st = path.stat()
            size = st.st_size
            mtime = st.st_mtime
        except OSError:
            size = 0
            mtime = now_ts
        nodes[norm] = _VirtualNode(
            href=_encode_href(base_prefix, norm, False),
            display_name=norm.split("/")[-1],
            is_dir=False,
            file_path=path,
            content_type=content_type,
            content_length=size,
            mtime=mtime,
        )
        children.setdefault(parent, []).append(norm)

    for item in manifest:
        rec = db.get_request(item.request_id, family_id=family.id)
        if not rec:
            continue
        mp3_path = await resolve_player_mp3_for_record(
            db=db, settings=settings, family=family, record=rec
        )
        if mp3_path and mp3_path.is_file():
            _add_file(item.relative_path, mp3_path, "audio/mpeg")
            if item.lrc_relative_path:
                lrc_path = find_lrc_for_record(rec)
                if lrc_path and lrc_path.is_file():
                    _add_file(item.lrc_relative_path, lrc_path, "text/plain; charset=utf-8")

    return nodes, children


async def handle_webdav_request(
    *,
    request: Request,
    db: Database,
    settings: Settings,
    family_slug: str,
    subpath: str = "",
) -> Response:
    method = request.method.upper()
    if method == "OPTIONS":
        return Response(
            status_code=200,
            headers={
                "DAV": "1",
                "Allow": "OPTIONS, PROPFIND, GET, HEAD",
                "MS-Author-Via": "DAV",
            },
        )

    if method not in {"PROPFIND", "GET", "HEAD"}:
        return Response(
            content="Read-only WebDAV share",
            status_code=405,
            headers={"Allow": "OPTIONS, PROPFIND, GET, HEAD"},
        )

    creds = parse_basic_auth(request.headers.get("authorization"))
    if creds is None:
        return Response(
            status_code=401,
            headers={"WWW-Authenticate": f'Basic realm="PocketTunes ({family_slug})"'},
        )
    username, password = creds
    family = db.verify_webdav_credentials(family_slug, username, password)
    if family is None:
        return Response(
            status_code=401,
            headers={"WWW-Authenticate": f'Basic realm="PocketTunes ({family_slug})"'},
        )

    base_prefix = f"/webdav/{family.slug}"
    nodes, children = await _build_virtual_tree(
        db=db, settings=settings, family=family, base_prefix=base_prefix
    )

    clean_sub = subpath.strip("/")
    node = nodes.get(clean_sub)
    if node is None:
        return Response(status_code=404, content="Not Found")

    if method == "PROPFIND":
        depth = (request.headers.get("depth") or "1").strip().lower()
        result_nodes = [node]
        if node.is_dir and depth != "0":
            for child_key in sorted(children.get(clean_sub, [])):
                result_nodes.append(nodes[child_key])
        xml_body = _render_multistatus(result_nodes)
        return Response(
            content=xml_body,
            status_code=207,
            media_type="application/xml; charset=utf-8",
            headers={"DAV": "1"},
        )

    if node.is_dir or node.file_path is None:
        return Response(status_code=405, content="Cannot GET directory directly; use PROPFIND")

    if method == "HEAD":
        return Response(
            status_code=200,
            headers={
                "Content-Type": node.content_type,
                "Content-Length": str(node.content_length),
                "Last-Modified": _http_date(node.mtime),
                "Accept-Ranges": "bytes",
            },
        )

    return FileResponse(
        node.file_path,
        media_type=node.content_type,
        filename=node.display_name,
    )
