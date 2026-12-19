"""Stateful fake Immich HTTP backend for unit and integration tests."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs

import httpx


def make_asset(
    asset_id: str,
    *,
    people: list[str] | None = None,
    asset_type: str = "IMAGE",
    file_created_at: str = "2025-06-15T12:00:00.000Z",
    local_date_time: str | None = None,
    is_archived: bool = False,
    is_trashed: bool = False,
    is_favorite: bool = False,
    visibility: str | None = None,
    original_file_name: str = "IMG_0001.JPG",
    original_mime_type: str = "image/jpeg",
    exif_info: dict[str, Any] | None = None,
    width: int | None = None,
    height: int | None = None,
    stack_id: str | None = None,
    stack: dict[str, Any] | None = None,
    duplicate_id: str | None = None,
) -> dict[str, Any]:
    if visibility is None:
        visibility = "archive" if is_archived else "timeline"
    asset: dict[str, Any] = {
        "id": asset_id,
        "type": asset_type,
        "originalFileName": original_file_name,
        "originalMimeType": original_mime_type,
        "fileCreatedAt": file_created_at,
        "localDateTime": local_date_time or file_created_at,
        "createdAt": file_created_at,
        "isArchived": is_archived,
        "isTrashed": is_trashed,
        "isFavorite": is_favorite,
        "visibility": visibility,
        "duplicateId": duplicate_id,
        "_people": list(people or []),
    }
    if exif_info is not None:
        asset["exifInfo"] = dict(exif_info)
    if width is not None:
        asset["width"] = width
    if height is not None:
        asset["height"] = height
    if stack_id is not None:
        asset["stackId"] = stack_id
    if stack is not None:
        asset["stack"] = dict(stack)
    return asset


def _parse_iso(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


@dataclass
class FakeImmichServer:
    """In-memory mock of Immich v3.4+ API endpoints using httpx.MockTransport."""

    people: list[dict[str, Any]] = field(default_factory=list)
    albums: dict[str, dict[str, Any]] = field(default_factory=dict)
    album_assets: dict[str, list[str]] = field(default_factory=dict)
    assets: dict[str, dict[str, Any]] = field(default_factory=dict)
    asset_thumbnails: dict[str, bytes] = field(default_factory=dict)
    search_page_size: int = 1000
    people_page_size: int = 500
    embed_album_assets_in_get: bool = False
    leaky_search_filters: bool = False
    failing_asset_adds: dict[str, str] = field(default_factory=dict)
    failing_asset_removals: dict[str, str] = field(default_factory=dict)
    force_pagination_loop: bool = False
    requests_log: list[tuple[str, str, dict[str, Any] | None]] = field(default_factory=list)

    def add_person(
        self,
        person_id: str,
        name: str,
        *,
        is_hidden: bool = False,
    ) -> dict[str, Any]:
        person = {"id": person_id, "name": name, "isHidden": is_hidden}
        self.people.append(person)
        return person

    def add_asset(
        self, asset: dict[str, Any], *, thumbnail_bytes: bytes | None = None
    ) -> None:
        self.assets[asset["id"]] = asset
        if thumbnail_bytes is not None:
            self.asset_thumbnails[asset["id"]] = thumbnail_bytes

    def add_album(
        self,
        album_id: str,
        name: str,
        asset_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        ids = list(asset_ids or [])
        album = {
            "id": album_id,
            "albumName": name,
            "assetCount": len(ids),
        }
        self.albums[album_id] = album
        self.album_assets[album_id] = ids
        return album

    def remove_asset_from_album(self, album_id: str, asset_id: str) -> None:
        if album_id in self.album_assets and asset_id in self.album_assets[album_id]:
            self.album_assets[album_id].remove(asset_id)
            self.albums[album_id]["assetCount"] = len(self.album_assets[album_id])

    def tag_person_on_asset(self, asset_id: str, person_id: str) -> None:
        people = self.assets[asset_id].setdefault("_people", [])
        if person_id not in people:
            people.append(person_id)

    def mutating_requests(self) -> list[tuple[str, str, dict[str, Any] | None]]:
        """Return any non-read-only HTTP requests (excluding POST /api/search/metadata)."""
        mutating: list[tuple[str, str, dict[str, Any] | None]] = []
        for method, path, body in self.requests_log:
            if method == "GET":
                continue
            if method == "POST" and path == "/api/search/metadata":
                continue
            mutating.append((method, path, body))
        return mutating

    def build_http_client(self, base_url: str = "https://photos.example.com") -> httpx.Client:
        transport = httpx.MockTransport(self._handle_request)
        return httpx.Client(base_url=base_url, transport=transport)

    def _public_asset(
        self, asset: dict[str, Any], *, with_people: bool = False
    ) -> dict[str, Any]:
        out = {k: v for k, v in asset.items() if not k.startswith("_")}
        if with_people:
            people_by_id = {p["id"]: p for p in self.people}
            out["people"] = [
                people_by_id.get(pid, {"id": pid, "name": ""})
                for pid in asset.get("_people", [])
            ]
        return out

    def _handle_request(self, request: httpx.Request) -> httpx.Response:
        method = request.method
        path = request.url.path
        body: dict[str, Any] | None = None
        if request.content:
            body = json.loads(request.content.decode("utf-8"))
        self.requests_log.append((method, path, body))

        if method == "GET" and path == "/api/server/version":
            return httpx.Response(
                200,
                json={"major": 3, "minor": 4, "patch": 1, "prerelease": None, "featureLevel": 2},
            )

        if method == "GET" and path == "/api/people":
            qs = parse_qs(request.url.query.decode("utf-8"))
            page = int(qs.get("page", ["1"])[0])
            size = min(int(qs.get("size", [str(self.people_page_size)])[0]), self.people_page_size)
            with_hidden = qs.get("withHidden", ["false"])[0].lower() == "true"

            filtered = [p for p in self.people if with_hidden or not p.get("isHidden")]
            start = (page - 1) * size
            chunk = filtered[start : start + size]
            has_next = (start + size) < len(filtered)
            return httpx.Response(
                200,
                json={
                    "people": chunk,
                    "hasNextPage": has_next,
                    "total": len(filtered),
                    "hidden": sum(1 for p in self.people if p.get("isHidden")),
                },
            )

        if method == "GET" and path.startswith("/api/people/") and path.endswith("/thumbnail"):
            pid = path[len("/api/people/") : -len("/thumbnail")]
            for person in self.people:
                if person["id"] == pid:
                    return httpx.Response(
                        200,
                        content=b"\xff\xd8\xff\xe0FAKEJPEG_PERSON",
                        headers={"content-type": "image/jpeg"},
                    )
            return httpx.Response(404, json={"message": "Not found"})

        if method == "GET" and path.startswith("/api/assets/") and path.endswith("/thumbnail"):
            aid = path[len("/api/assets/") : -len("/thumbnail")]
            if aid in self.assets:
                custom = self.asset_thumbnails.get(aid)
                if custom is not None:
                    ctype = "image/jpeg" if custom.startswith(b"\xff\xd8") else "image/png"
                    return httpx.Response(200, content=custom, headers={"content-type": ctype})
                return httpx.Response(
                    200,
                    content=b"RIFF____WEBPFAKE_ASSET",
                    headers={"content-type": "image/webp"},
                )
            return httpx.Response(404, json={"message": "Not found"})

        if method == "GET" and path.startswith("/api/people/"):
            pid = path.split("/api/people/", 1)[1]
            for person in self.people:
                if person["id"] == pid:
                    return httpx.Response(200, json=person)
            return httpx.Response(404, json={"message": "Not found"})

        if method == "GET" and path == "/api/albums":
            out = []
            for aid, album in self.albums.items():
                entry = dict(album)
                entry["assetCount"] = len(self.album_assets.get(aid, []))
                out.append(entry)
            return httpx.Response(200, json=out)

        if method == "POST" and path == "/api/albums":
            assert body is not None
            new_id = str(uuid.uuid4())
            album = self.add_album(new_id, body["albumName"], [])
            return httpx.Response(201, json=album)

        if method == "GET" and path.startswith("/api/albums/") and not path.endswith("/assets"):
            aid = path.split("/api/albums/", 1)[1]
            album = self.albums.get(aid)
            if album is None:
                return httpx.Response(404, json={"message": "Album not found"})
            resp = dict(album)
            asset_ids = self.album_assets.get(aid, [])
            resp["assetCount"] = len(asset_ids)
            if self.embed_album_assets_in_get:
                resp["assets"] = [
                    self._public_asset(self.assets[x])
                    if x in self.assets
                    else {"id": x}
                    for x in asset_ids
                ]
            return httpx.Response(200, json=resp)

        if method == "PUT" and path.startswith("/api/albums/") and path.endswith("/assets"):
            aid = path[len("/api/albums/") : -len("/assets")]
            if aid not in self.albums:
                return httpx.Response(404, json={"message": "Album not found"})
            assert body is not None
            ids = body.get("ids", [])
            current = self.album_assets.setdefault(aid, [])
            results: list[dict[str, Any]] = []
            for asset_id in ids:
                if asset_id in self.failing_asset_adds:
                    results.append(
                        {
                            "id": asset_id,
                            "success": False,
                            "error": self.failing_asset_adds[asset_id],
                        }
                    )
                elif asset_id in current:
                    results.append(
                        {"id": asset_id, "success": False, "error": "duplicate"}
                    )
                else:
                    current.append(asset_id)
                    results.append({"id": asset_id, "success": True})
            self.albums[aid]["assetCount"] = len(current)
            return httpx.Response(200, json=results)

        if method == "DELETE" and path.startswith("/api/albums/") and path.endswith("/assets"):
            aid = path[len("/api/albums/") : -len("/assets")]
            if aid not in self.albums:
                return httpx.Response(404, json={"message": "Album not found"})
            assert body is not None
            ids = body.get("ids", [])
            current = self.album_assets.setdefault(aid, [])
            results = []
            for asset_id in ids:
                if asset_id in self.failing_asset_removals:
                    results.append(
                        {
                            "id": asset_id,
                            "success": False,
                            "error": self.failing_asset_removals[asset_id],
                        }
                    )
                elif asset_id in current:
                    current.remove(asset_id)
                    results.append({"id": asset_id, "success": True})
                else:
                    results.append(
                        {"id": asset_id, "success": False, "error": "not_found"}
                    )
            self.albums[aid]["assetCount"] = len(current)
            return httpx.Response(200, json=results)

        if method == "POST" and path == "/api/search/metadata":
            assert body is not None
            return self._handle_search_metadata(body)

        return httpx.Response(404, json={"message": f"Unhandled {method} {path}"})

    def _handle_search_metadata(self, body: dict[str, Any]) -> httpx.Response:
        page = int(body.get("page", 1))
        size = min(int(body.get("size", self.search_page_size)), self.search_page_size)

        candidates = list(self.assets.values())

        # Album scoping (for Immich v3 album asset lookup).
        album_ids = body.get("albumIds")
        if album_ids:
            allowed: set[str] = set()
            for aid in album_ids:
                allowed.update(self.album_assets.get(aid, []))
            candidates = [a for a in candidates if a["id"] in allowed]
            # Also synthesize stub entries if album_assets references IDs not in self.assets.
            present_ids = {a["id"] for a in candidates}
            for missing_id in sorted(allowed - present_ids):
                candidates.append(make_asset(missing_id))

        # Immich treats multiple personIds as logical AND.
        person_ids = body.get("personIds")
        if person_ids:
            required = set(person_ids)
            candidates = [
                a for a in candidates if required.issubset(set(a.get("_people", [])))
            ]

        if not self.leaky_search_filters:
            # Mirror real Immich v3.4.1 behavior:
            # - `isTrashed` assets are excluded by default
            # - `visibility` is honored when provided; omitted returns timeline+archive
            # - `isArchived` / `withArchived` are IGNORED by Immich v3.4.1
            candidates = [a for a in candidates if not a.get("isTrashed")]

            req_type = body.get("type")
            if req_type:
                candidates = [a for a in candidates if a.get("type") == req_type]

            req_vis = body.get("visibility")
            if req_vis:
                candidates = [a for a in candidates if a.get("visibility") == req_vis]
            else:
                candidates = [
                    a for a in candidates if a.get("visibility") in ("timeline", "archive", None)
                ]

            taken_after = body.get("takenAfter")
            if taken_after:
                cutoff = _parse_iso(taken_after)
                candidates = [
                    a
                    for a in candidates
                    if _parse_iso(a["fileCreatedAt"]) >= cutoff
                ]

        candidates.sort(key=lambda a: a["id"])
        start = (page - 1) * size
        with_people = bool(body.get("withPeople", False))
        page_items = [
            self._public_asset(a, with_people=with_people)
            for a in candidates[start : start + size]
        ]
        has_next = (start + size) < len(candidates)

        if self.force_pagination_loop and page_items:
            next_page: str | None = str(page)
        else:
            next_page = str(page + 1) if has_next else None

        return httpx.Response(
            200,
            json={
                "albums": {"total": 0, "count": 0, "items": [], "facets": []},
                "assets": {
                    "total": len(page_items),
                    "count": len(page_items),
                    "items": page_items,
                    "facets": [],
                    "nextPage": next_page,
                    "nextCursor": None,
                },
            },
        )
