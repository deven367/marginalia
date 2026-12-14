"""Read-only Zotero Web API v3 client."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlencode

from .store import Store

_BASE_URL = "https://api.zotero.org"
_PAGE_SIZE = 100
_SYNC_ATTEMPTS = 3


class ZoteroError(RuntimeError):
    """A Zotero request or snapshot could not be completed."""


class _VersionChanged(ZoteroError):
    pass


class ZoteroClient:
    def __init__(self, api_key: str | None = None, user_id: str | None = None):
        self._api_key = api_key if api_key is not None else os.environ.get("ZOTERO_API_KEY")
        self._user_id = user_id if user_id is not None else os.environ.get("ZOTERO_USER_ID")
        if not self._api_key:
            raise ZoteroError("Set ZOTERO_API_KEY to read your Zotero library.")

    def _open(self, path: str, **params):
        query = "?" + urlencode(params) if params else ""
        request = urllib.request.Request(
            _BASE_URL + path + query,
            headers={"Zotero-API-Version": "3"},
            method="GET",
        )
        # Zotero can redirect file downloads to its storage provider.
        request.add_unredirected_header("Zotero-API-Key", self._api_key)
        return urllib.request.urlopen(request, timeout=30)

    def _json(self, path: str, **params):
        try:
            with self._open(path, **params) as response:
                return json.load(response), response.headers
        except urllib.error.HTTPError as exc:
            exc.close()
            raise ZoteroError(f"Zotero returned HTTP {exc.code} for {path}.") from None
        except (OSError, http.client.HTTPException, ValueError):
            raise ZoteroError(f"Could not read the Zotero response for {path}.") from None

    def _library_path(self) -> str:
        if not self._user_id:
            data, _ = self._json("/keys/current")
            user_id = data.get("userID") if isinstance(data, dict) else None
            if not user_id:
                raise ZoteroError("Zotero did not return a user ID for this key.")
            self._user_id = str(user_id)
        return f"/users/{quote(str(self._user_id), safe='')}"

    def _pages(self, path: str, since: int, snapshot: list[int], **params):
        start = 0
        entries = []
        while True:
            page, headers = self._json(path, since=since, limit=_PAGE_SIZE, start=start, **params)
            self._check_version(headers, snapshot)
            total = self._int_header(headers, "Total-Results")
            if not isinstance(page, list) or start + len(page) > total or (not page and start < total):
                raise ZoteroError(f"Invalid Zotero pagination for {path}.")
            entries.extend(page)
            start += len(page)
            if start == total:
                return entries

    @staticmethod
    def _int_header(headers, name: str) -> int:
        try:
            return int(headers[name])
        except (KeyError, TypeError, ValueError):
            raise ZoteroError(f"Zotero did not return a valid {name} header.") from None

    @classmethod
    def _check_version(cls, headers, snapshot: list[int]) -> None:
        received = cls._int_header(headers, "Last-Modified-Version")
        if not snapshot:
            snapshot.append(received)
        elif received != snapshot[0]:
            raise _VersionChanged("The Zotero library changed during sync.")

    def sync_library(self, store: Store, full: bool = False) -> int:
        library = self._library_path()
        for attempt in range(_SYNC_ATTEMPTS):
            previous_owner = store.get_meta("zotero_user_id")
            if previous_owner is not None and previous_owner != str(self._user_id):
                raise ZoteroError("This database belongs to another Zotero library. Use a different --db.")
            previous_version = store.get_meta("last_library_version")
            since = 0 if full else int(previous_version or 0)
            snapshot = []
            try:
                collections = self._pages(f"{library}/collections", since, snapshot)
                # Fetch trash transitions as well so incrementals can hide newly trashed items.
                items = self._pages(f"{library}/items", since, snapshot, includeTrashed=1)
                deleted, headers = self._json(f"{library}/deleted", since=since)
                self._check_version(headers, snapshot)
                if not isinstance(deleted, dict):
                    raise ZoteroError("Invalid Zotero deleted-items response.")
                if snapshot[0] < since:
                    raise ZoteroError("Zotero returned an older library version. Retry with sync --full.")
                with store.transaction():
                    if (store.get_meta("last_library_version"), store.get_meta("zotero_user_id")) != (
                        previous_version, previous_owner,
                    ):
                        raise _VersionChanged("The local database changed during sync.")
                    for entry in collections:
                        store.upsert_collection(entry)
                    for entry in items:
                        store.upsert_item(entry)
                    if full:
                        store.prune_missing(
                            {entry["key"] for entry in items},
                            {entry["key"] for entry in collections},
                        )
                    store.delete_items(deleted.get("items", []))
                    store.delete_collections(deleted.get("collections", []))
                    store.set_meta("last_library_version", snapshot[0])
                    store.set_meta("zotero_user_id", self._user_id)
                return snapshot[0]
            except _VersionChanged:
                if attempt == _SYNC_ATTEMPTS - 1:
                    raise
                time.sleep(0.25 * 2 ** attempt)

    def download_pdf(self, attachment_key: str, dest_path: Path | str) -> Path | None:
        dest = Path(dest_path)
        try:
            if is_cached_pdf(dest):
                return dest
            path = f"{self._library_path()}/items/{quote(attachment_key, safe='')}/file"
            with self._open(path) as response:
                signature = response.read(5)
                if signature != b"%PDF-":
                    return None
                dest.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=dest.parent, delete_on_close=False) as temp:
                    temp.write(signature)
                    shutil.copyfileobj(response, temp)
                    temp.close()
                    Path(temp.name).replace(dest)
            return dest
        except urllib.error.HTTPError as exc:
            exc.close()
            return None
        except (OSError, http.client.HTTPException, ZoteroError, ValueError):
            return None


def is_cached_pdf(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            return stream.read(5) == b"%PDF-"
    except OSError:
        return False
