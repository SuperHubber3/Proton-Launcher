# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import http.client
import io
import unittest
import urllib.request
import urllib.response
from unittest.mock import patch

from proton_launcher import steamgriddb as sgdb

API = f"{sgdb.API_BASE}/games/steam/620"
OK_BODY = b'{"success": true, "data": {"id": 9, "name": "Portal 2"}}'


def _response(url: str, code: int, body: bytes, headers: dict[str, str]):
    raw = "".join(f"{key}: {value}\r\n" for key, value in headers.items())
    message = http.client.parse_headers(io.BytesIO(raw.encode() + b"\r\n"))
    response = urllib.response.addinfourl(io.BytesIO(body), message, url, code)
    response.msg = "Found" if 300 <= code < 400 else "OK"
    return response


class FakeWeb:
    """Answer https/http requests in-process; record what each one carried."""

    def __init__(self, redirects: dict[str, str]):
        self.redirects = redirects
        self.requests: list[tuple[str, dict[str, str]]] = []

    def open(self, request):
        url = request.full_url
        headers = {key.lower(): value for key, value in request.header_items()}
        self.requests.append((url, headers))
        if url in self.redirects:
            return _response(url, 302, b"", {"Location": self.redirects[url]})
        return _response(url, 200, OK_BODY, {"Content-Type": "application/json"})

    def patches(self):
        def handler_open(_self, request):
            return self.open(request)

        return (
            patch.object(urllib.request.HTTPSHandler, "https_open", handler_open),
            patch.object(urllib.request.HTTPHandler, "http_open", handler_open),
        )

    def run(self, call):
        first, second = self.patches()
        with first, second:
            return call()


class RedirectTests(unittest.TestCase):
    def client(self) -> sgdb.SteamGridDBClient:
        return sgdb.SteamGridDBClient("secret-key")

    def test_key_is_not_sent_to_another_origin(self):
        for target in (
            "https://cdn.example.invalid/game.json",
            "https://www.steamgriddb.com:8443/api/v2/games/steam/620",
        ):
            with self.subTest(target=target):
                web = FakeWeb({API: target})
                game = web.run(lambda: self.client().game_for_steam_app(620))
                self.assertEqual(game.id, 9)
                self.assertEqual([url for url, _ in web.requests], [API, target])
                self.assertEqual(
                    web.requests[0][1]["authorization"], "Bearer secret-key"
                )
                self.assertNotIn("authorization", web.requests[1][1])

    def test_key_is_kept_on_same_origin_redirect(self):
        target = "https://www.steamgriddb.com/api/v2/games/steam/620/"
        web = FakeWeb({API: target})
        web.run(lambda: self.client().game_for_steam_app(620))
        self.assertEqual(web.requests[1][1]["authorization"], "Bearer secret-key")

    def test_redirects_to_plain_http_are_refused(self):
        image = "https://cdn2.steamgriddb.com/grid/a.png"
        insecure = "http://cdn.example.invalid/a.png"
        cases = {
            "api": (API, lambda: self.client().game_for_steam_app(620)),
            "image": (image, lambda: sgdb.download_image(image)),
        }
        for name, (url, call) in cases.items():
            with self.subTest(name):
                web = FakeWeb({url: insecure})
                with self.assertRaisesRegex(sgdb.SteamGridDBError, "https"):
                    web.run(call)
                self.assertEqual([seen for seen, _ in web.requests], [url])

    def test_redirect_handler_directly(self):
        handler = sgdb.SafeRedirectHandler()
        request = urllib.request.Request(
            API, headers={"Authorization": "Bearer k", "Accept": "application/json"}
        )
        fp = io.BytesIO(b"")
        moved = handler.redirect_request(
            request, fp, 302, "Found", {}, "https://other.example.invalid/x"
        )
        self.assertIsNone(moved.get_header("Authorization"))
        self.assertEqual(moved.get_header("Accept"), "application/json")
        same = handler.redirect_request(
            request, fp, 301, "Moved", {}, "https://WWW.steamgriddb.com:443/api/v2/y"
        )
        self.assertEqual(same.get_header("Authorization"), "Bearer k")
        with self.assertRaises(sgdb.SteamGridDBError):
            handler.redirect_request(
                request, fp, 302, "Found", {}, "http://www.steamgriddb.com/api/v2/y"
            )


if __name__ == "__main__":
    unittest.main()
