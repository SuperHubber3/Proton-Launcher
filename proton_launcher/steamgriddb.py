# SPDX-License-Identifier: GPL-3.0-only
"""A small client for the SteamGridDB API v2 (https://www.steamgriddb.com/api/v2).

Requests carry the user's API key as ``Authorization: Bearer <key>`` and only
the game name or Steam app ID being looked up. Image files and thumbnails come
from the URLs in the responses and are fetched without the key. Redirects
must stay on https, and the key is dropped when one leaves the API's origin.
Every call blocks; run it off the GUI thread.

Response envelope (openapi.yml 2.10.0): ``{"success": true, "data": ...}``,
or ``{"success": false, "errors": [...]}`` with HTTP 401 for a missing or
invalid key and 404 for an unknown game.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

API_BASE = "https://www.steamgriddb.com/api/v2"
USER_AGENT = "Proton Launcher/1.0"
TIMEOUT_SECONDS = 15
MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_IMAGE_BYTES = 32 * 1024 * 1024
# The app's artwork kinds and the matching endpoint and filters. Steam's
# portrait capsule is 600x900 (342x482 and 660x930 share its shape); its wide
# header is 920x430, formerly 460x215.
KIND_QUERIES: dict[str, tuple[str, dict[str, str]]] = {
    "capsule": (
        "grids",
        {"dimensions": "600x900,342x482,660x930", "mimes": "image/png,image/jpeg"},
    ),
    "header": (
        "grids",
        {"dimensions": "920x430,460x215", "mimes": "image/png,image/jpeg"},
    ),
    "hero": ("heroes", {"mimes": "image/png,image/jpeg"}),
    "logo": ("logos", {"mimes": "image/png"}),
    "icon": ("icons", {"mimes": "image/png"}),
}


class SteamGridDBError(Exception):
    pass


class InvalidKeyError(SteamGridDBError):
    pass


class RateLimitError(SteamGridDBError):
    pass


class NotFoundError(SteamGridDBError):
    pass


@dataclass(frozen=True, slots=True)
class SGDBGame:
    id: int
    name: str
    verified: bool = False
    release_date: int = 0

    @property
    def label(self) -> str:
        if self.release_date > 0:
            year = time.gmtime(self.release_date).tm_year
            return f"{self.name} ({year})"
        return self.name


@dataclass(frozen=True, slots=True)
class SGDBImage:
    id: int
    url: str
    thumb: str
    width: int = 0
    height: int = 0
    style: str = ""
    mime: str = ""
    score: int = 0

    @property
    def label(self) -> str:
        size = f"{self.width}×{self.height}" if self.width and self.height else ""
        return " · ".join(part for part in (size, self.style) if part)


# (url, headers, timeout, limit) -> (status, body bytes, response headers)
Transport = Callable[
    [str, Mapping[str, str], float, int], tuple[int, bytes, Mapping[str, str]]
]


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    port = parts.port or {"http": 80, "https": 443}.get(scheme)
    return scheme, (parts.hostname or "").lower(), port


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow https redirects only; keep the key on the original origin.

    urllib's own handler copies every request header, ``Authorization``
    included, into the redirected request, whatever host it points to.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme.lower() != "https":
            fp.close()
            raise SteamGridDBError(
                "SteamGridDB redirected to an address that is not https"
            )
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and _origin(newurl) != _origin(req.full_url):
            for name in [key for key in new.headers if key.lower() == "authorization"]:
                del new.headers[name]
            new.unredirected_hdrs.pop("Authorization", None)
        return new


def urllib_transport(
    url: str, headers: Mapping[str, str], timeout: float, limit: int
) -> tuple[int, bytes, Mapping[str, str]]:
    request = urllib.request.Request(url, headers=dict(headers))
    opener = urllib.request.build_opener(SafeRedirectHandler)
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read(limit + 1), dict(response.headers)
    except urllib.error.HTTPError as error:
        try:
            body = error.read(MAX_JSON_BYTES)
        except OSError:
            body = b""
        return error.code, body, dict(error.headers or {})
    except urllib.error.URLError as error:
        raise SteamGridDBError(
            f"SteamGridDB could not be reached: {error.reason}"
        ) from error
    except (OSError, TimeoutError) as error:
        raise SteamGridDBError(f"SteamGridDB could not be reached: {error}") from error


def _int(value: Any) -> int:
    try:
        return int(value)
    except TypeError, ValueError:
        return 0


def _error_text(body: bytes) -> str:
    try:
        document = json.loads(body.decode("utf-8"))
    except UnicodeDecodeError, ValueError:
        return ""
    errors = document.get("errors") if isinstance(document, dict) else None
    if isinstance(errors, list):
        return "; ".join(str(item) for item in errors if item)
    return ""


def parse_envelope(status: int, body: bytes, headers: Mapping[str, str]) -> Any:
    """Return ``data`` from an API response or raise a readable error."""
    detail = _error_text(body)
    if status in {401, 403}:
        raise InvalidKeyError(
            "SteamGridDB rejected the API key. Check it in Settings > Integrations"
            + (f" ({detail})" if detail else "")
        )
    if status == 429:
        retry = next(
            (value for key, value in headers.items() if key.lower() == "retry-after"),
            "",
        )
        wait = f" Try again in {retry} seconds." if str(retry).isdigit() else ""
        raise RateLimitError("SteamGridDB is limiting requests right now." + wait)
    if status == 404:
        raise NotFoundError(detail or "SteamGridDB has no such game")
    if not 200 <= status < 300:
        raise SteamGridDBError(
            f"SteamGridDB answered HTTP {status}" + (f": {detail}" if detail else "")
        )
    if len(body) > MAX_JSON_BYTES:
        raise SteamGridDBError("SteamGridDB sent an unexpectedly large response")
    try:
        document = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise SteamGridDBError(
            "SteamGridDB sent a response that is not JSON"
        ) from error
    if not isinstance(document, dict):
        raise SteamGridDBError("SteamGridDB sent an unexpected response")
    if document.get("success") is not True:
        raise SteamGridDBError(
            "SteamGridDB reported an error: " + (detail or "unknown error")
        )
    return document.get("data")


def parse_game(item: Any) -> SGDBGame | None:
    if not isinstance(item, dict) or _int(item.get("id")) <= 0:
        return None
    return SGDBGame(
        _int(item.get("id")),
        str(item.get("name") or "").strip() or f"Game {item.get('id')}",
        bool(item.get("verified")),
        _int(item.get("release_date")),
    )


def parse_games(data: Any) -> list[SGDBGame]:
    if not isinstance(data, list):
        return []
    return [game for game in map(parse_game, data) if game is not None]


def _https(value: Any) -> str:
    text = str(value or "").strip()
    return text if urllib.parse.urlsplit(text).scheme == "https" else ""


def parse_images(data: Any) -> list[SGDBImage]:
    if not isinstance(data, list):
        return []
    images: list[SGDBImage] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        url = _https(item.get("url"))
        if not url:
            continue
        images.append(
            SGDBImage(
                _int(item.get("id")),
                url,
                _https(item.get("thumb")) or url,
                _int(item.get("width")),
                _int(item.get("height")),
                str(item.get("style") or ""),
                str(item.get("mime") or ""),
                _int(item.get("score")),
            )
        )
    return images


class SteamGridDBClient:
    def __init__(
        self,
        api_key: str,
        transport: Transport = urllib_transport,
        timeout: float = TIMEOUT_SECONDS,
    ):
        key = api_key.strip()
        if not key:
            raise InvalidKeyError(
                "Enter a SteamGridDB API key in Settings > Integrations first"
            )
        self.api_key = key
        self.transport = transport
        self.timeout = timeout

    def _get(self, path: str, query: Mapping[str, str] | None = None) -> Any:
        url = f"{API_BASE}/{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        status, body, response_headers = self.transport(
            url, headers, self.timeout, MAX_JSON_BYTES
        )
        return parse_envelope(status, body, response_headers)

    def search(self, term: str) -> list[SGDBGame]:
        term = term.strip()
        if not term:
            return []
        quoted = urllib.parse.quote(term, safe="")
        try:
            return parse_games(self._get(f"search/autocomplete/{quoted}"))
        except NotFoundError:
            return []

    def game_for_steam_app(self, app_id: int) -> SGDBGame | None:
        try:
            return parse_game(self._get(f"games/steam/{int(app_id)}"))
        except NotFoundError:
            return None

    def images(self, game_id: int, kind: str) -> list[SGDBImage]:
        if kind not in KIND_QUERIES:
            raise ValueError(f"Unknown artwork kind “{kind}”")
        endpoint, query = KIND_QUERIES[kind]
        try:
            return parse_images(self._get(f"{endpoint}/game/{int(game_id)}", query))
        except NotFoundError:
            return []


def download_image(
    url: str,
    transport: Transport = urllib_transport,
    timeout: float = TIMEOUT_SECONDS,
    limit: int = MAX_IMAGE_BYTES,
) -> bytes:
    """Fetch an image URL from a SteamGridDB response; the key is not sent."""
    if not _https(url):
        raise SteamGridDBError("Only https image addresses are downloaded")
    status, body, _headers = transport(url, {"User-Agent": USER_AGENT}, timeout, limit)
    if status == 429:
        raise RateLimitError("SteamGridDB is limiting downloads right now.")
    if not 200 <= status < 300:
        raise SteamGridDBError(f"The image download failed with HTTP {status}")
    if len(body) > limit:
        raise SteamGridDBError("The image is too large")
    return body
