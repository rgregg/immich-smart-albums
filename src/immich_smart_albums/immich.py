"""HTTP client for the Immich REST API."""

from __future__ import annotations

import logging
import uuid
from typing import Any, Callable, Sequence

import httpx

logger = logging.getLogger(__name__)


class ImmichAPIError(RuntimeError):
    """Raised when an Immich API call fails or returns an invalid response."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class ImmichClient:
    """Thin, testable httpx client for Immich."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 30.0,
        verify_ssl: bool = True,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._owns_client = http_client is None
        headers = {
            "x-api-key": api_key,
            "Accept": "application/json",
        }
        if http_client is not None:
            self._client = http_client
            self._client.headers.update(headers)
        else:
            self._client = httpx.Client(
                base_url=self.base_url,
                headers=headers,
                timeout=timeout,
                verify=verify_ssl,
                limits=httpx.Limits(
                    max_connections=20,
                    max_keepalive_connections=12,
                ),
            )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> ImmichClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> Any:
        url = path if self._client.base_url else f"{self.base_url}{path}"
        try:
            response = self._client.request(
                method, url, params=params, json=json_body
            )
        except httpx.HTTPError as exc:
            raise ImmichAPIError(f"HTTP error calling {method} {path}: {exc}") from exc

        if allow_404 and response.status_code == 404:
            return None

        if response.status_code >= 400:
            detail = response.text.strip()
            if len(detail) > 300:
                detail = detail[:300] + "..."
            raise ImmichAPIError(
                f"Immich API {method} {path} returned HTTP {response.status_code}: {detail}",
                status_code=response.status_code,
            )

        try:
            return response.json()
        except ValueError as exc:
            raise ImmichAPIError(
                f"Immich API {method} {path} returned invalid JSON: {exc}",
                status_code=response.status_code,
            ) from exc

    def _request_bytes(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> tuple[bytes, str] | None:
        url = path if self._client.base_url else f"{self.base_url}{path}"
        try:
            response = self._client.request(
                method,
                url,
                params=params,
                headers={"Accept": "image/*,*/*;q=0.8"},
            )
        except httpx.HTTPError as exc:
            raise ImmichAPIError(f"HTTP error calling {method} {path}: {exc}") from exc

        if allow_404 and response.status_code == 404:
            return None

        if response.status_code >= 400:
            raise ImmichAPIError(
                f"Immich API {method} {path} returned HTTP {response.status_code}",
                status_code=response.status_code,
            )

        content_type = response.headers.get("content-type", "application/octet-stream")
        return response.content, content_type

    @staticmethod
    def _validate_uuid(value: str, label: str) -> str:
        try:
            parsed = uuid.UUID(value)
        except ValueError as exc:
            raise ValueError(f"Invalid {label} UUID: {value!r}") from exc
        if str(parsed) != value.lower():
            raise ValueError(f"Invalid {label} UUID format: {value!r}")
        return str(parsed)

    def get_person_thumbnail(self, person_id: str) -> tuple[bytes, str] | None:
        """Fetch raw thumbnail bytes and content-type for a person UUID."""
        clean_id = self._validate_uuid(person_id, "person_id")
        return self._request_bytes(
            "GET", f"/api/people/{clean_id}/thumbnail", allow_404=True
        )

    def get_asset_thumbnail(
        self, asset_id: str, *, size: str = "thumbnail"
    ) -> tuple[bytes, str] | None:
        """Fetch raw thumbnail bytes and content-type for an asset UUID."""
        clean_id = self._validate_uuid(asset_id, "asset_id")
        if size not in ("thumbnail", "preview"):
            raise ValueError("Thumbnail size must be 'thumbnail' or 'preview'.")
        return self._request_bytes(
            "GET",
            f"/api/assets/{clean_id}/thumbnail",
            params={"size": size},
            allow_404=True,
        )

    def get_server_version(self) -> dict[str, Any]:
        data = self._request_json("GET", "/api/server/version")
        if not isinstance(data, dict):
            raise ImmichAPIError("Unexpected response from /api/server/version")
        return data

    def list_people(
        self,
        *,
        with_hidden: bool = False,
        page_size: int = 500,
        max_pages: int = 200,
    ) -> list[dict[str, Any]]:
        """Return all people across all pages of GET /api/people."""
        people_by_id: dict[str, dict[str, Any]] = {}
        ordered: list[dict[str, Any]] = []
        page = 1

        while page <= max_pages:
            data = self._request_json(
                "GET",
                "/api/people",
                params={
                    "page": page,
                    "size": page_size,
                    "withHidden": str(with_hidden).lower(),
                },
            )
            if isinstance(data, list):
                items = data
                has_next = False
            elif isinstance(data, dict):
                items = data.get("people", [])
                has_next = bool(data.get("hasNextPage", False))
            else:
                raise ImmichAPIError("Unexpected response shape from GET /api/people")

            added_this_page = 0
            for person in items:
                pid = person.get("id")
                if pid and pid not in people_by_id:
                    people_by_id[pid] = person
                    ordered.append(person)
                    added_this_page += 1

            if not has_next or not items or added_this_page == 0:
                break
            page += 1
        else:
            raise ImmichAPIError(
                f"Exceeded max_pages ({max_pages}) while paginating GET /api/people"
            )

        return ordered

    def get_person(self, person_id: str) -> dict[str, Any] | None:
        data = self._request_json("GET", f"/api/people/{person_id}", allow_404=True)
        if data is None:
            return None
        if not isinstance(data, dict):
            raise ImmichAPIError(f"Unexpected response from GET /api/people/{person_id}")
        return data

    def list_albums(self) -> list[dict[str, Any]]:
        data = self._request_json("GET", "/api/albums")
        if not isinstance(data, list):
            raise ImmichAPIError("Unexpected response shape from GET /api/albums")
        return data

    def get_album(self, album_id: str) -> dict[str, Any] | None:
        data = self._request_json("GET", f"/api/albums/{album_id}", allow_404=True)
        if data is None:
            return None
        if not isinstance(data, dict):
            raise ImmichAPIError(f"Unexpected response from GET /api/albums/{album_id}")
        return data

    def get_album_asset_ids(
        self, album_id: str, *, album_info: dict[str, Any] | None = None
    ) -> set[str]:
        """Return the set of asset IDs currently belonging to an album.

        Immich v3.x removed the embedded `assets` array from `GET /api/albums/{id}`,
        so we check `GET /api/albums/{id}` first for backward compatibility and fall
        back to paginating `POST /api/search/metadata` with `albumIds: [album_id]`.
        """
        detail = self.get_album(album_id)
        if detail is None:
            raise ImmichAPIError(f"Album {album_id} not found", status_code=404)

        embedded = detail.get("assets")
        expected_count = detail.get("assetCount")
        if expected_count is None and album_info is not None:
            expected_count = album_info.get("assetCount")

        if isinstance(embedded, list) and (
            len(embedded) > 0 or expected_count == 0
        ):
            return {a["id"] for a in embedded if isinstance(a, dict) and a.get("id")}

        if expected_count == 0:
            return set()

        # Immich v3+: paginate metadata search scoped to albumIds.
        # Omit `visibility` so archived assets already in the album are included too.
        items = self.search_metadata({"albumIds": [album_id]})
        return {a["id"] for a in items if isinstance(a, dict) and a.get("id")}

    def create_album(self, name: str) -> dict[str, Any]:
        data = self._request_json("POST", "/api/albums", json_body={"albumName": name})
        if not isinstance(data, dict) or not data.get("id"):
            raise ImmichAPIError("Unexpected response from POST /api/albums")
        return data

    def add_assets_to_album(
        self,
        album_id: str,
        asset_ids: Sequence[str],
        *,
        batch_size: int = 500,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Add assets to an album in batches and return per-asset results."""
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        results: list[dict[str, Any]] = []
        ids_list = list(asset_ids)
        total = len(ids_list)

        for start in range(0, total, batch_size):
            chunk = ids_list[start : start + batch_size]
            data = self._request_json(
                "PUT",
                f"/api/albums/{album_id}/assets",
                json_body={"ids": chunk},
            )
            if not isinstance(data, list):
                raise ImmichAPIError(
                    f"Unexpected response from PUT /api/albums/{album_id}/assets"
                )
            results.extend(data)
            if progress_cb is not None:
                progress_cb(min(start + len(chunk), total), total)
        return results

    def remove_assets_from_album(
        self,
        album_id: str,
        asset_ids: Sequence[str],
        *,
        batch_size: int = 500,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Remove assets from an album ONLY (never deletes assets from library).

        Calls `DELETE /api/albums/{album_id}/assets` with `{"ids": [...]}` in batches.
        """
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        results: list[dict[str, Any]] = []
        ids_list = list(asset_ids)
        total = len(ids_list)

        for start in range(0, total, batch_size):
            chunk = ids_list[start : start + batch_size]
            data = self._request_json(
                "DELETE",
                f"/api/albums/{album_id}/assets",
                json_body={"ids": chunk},
            )
            if not isinstance(data, list):
                raise ImmichAPIError(
                    f"Unexpected response from DELETE /api/albums/{album_id}/assets"
                )
            results.extend(data)
            if progress_cb is not None:
                progress_cb(min(start + len(chunk), total), total)
        return results

    def search_metadata(
        self,
        payload: dict[str, Any],
        *,
        page_size: int = 1000,
        max_pages: int = 500,
    ) -> list[dict[str, Any]]:
        """Paginate POST /api/search/metadata until nextPage is null."""
        all_items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        page = 1

        while page <= max_pages:
            body = dict(payload)
            body["size"] = page_size
            body["page"] = page

            data = self._request_json("POST", "/api/search/metadata", json_body=body)
            if not isinstance(data, dict) or not isinstance(data.get("assets"), dict):
                raise ImmichAPIError(
                    "Unexpected response shape from POST /api/search/metadata"
                )

            assets_obj = data["assets"]
            items = assets_obj.get("items", [])
            if not isinstance(items, list):
                raise ImmichAPIError("search/metadata assets.items is not a list")

            for item in items:
                aid = item.get("id")
                if aid and aid not in seen_ids:
                    seen_ids.add(aid)
                    all_items.append(item)

            next_page_raw = assets_obj.get("nextPage")
            if next_page_raw is None or next_page_raw == "":
                break

            if not items:
                logger.warning(
                    "search/metadata returned empty items with nextPage=%r; stopping pagination",
                    next_page_raw,
                )
                break

            try:
                next_page = int(next_page_raw)
            except (TypeError, ValueError) as exc:
                raise ImmichAPIError(
                    f"Invalid nextPage value from search/metadata: {next_page_raw!r}"
                ) from exc

            if next_page <= page:
                raise ImmichAPIError(
                    f"Pagination loop detected in search/metadata: page={page}, nextPage={next_page}"
                )

            page = next_page
        else:
            raise ImmichAPIError(
                f"Exceeded max_pages ({max_pages}) while paginating POST /api/search/metadata"
            )

        return all_items
