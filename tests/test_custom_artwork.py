# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QColor, QImage

from proton_launcher import launcher_artwork
from proton_launcher.artwork import game_artwork
from proton_launcher.custom_artwork import (
    ArtworkError,
    artwork_root,
    custom_artwork,
    custom_kinds,
    game_folder,
    image_type,
    remove_custom_artwork,
    store_artwork_bytes,
    store_artwork_file,
)
from proton_launcher.external_games import launcher_locations
from proton_launcher.launcher_artwork import (
    HEROIC_CARD_SUFFIX,
    heroic_artwork,
    heroic_image_path,
    lutris_artwork,
)
from proton_launcher.models import GameEntry, GameSource
from proton_launcher.profiles import ConfigStore, ConfigValidator, default_config
from proton_launcher.steamgriddb import (
    API_BASE,
    InvalidKeyError,
    NotFoundError,
    RateLimitError,
    SteamGridDBClient,
    SteamGridDBError,
    download_image,
    parse_envelope,
)


def _encoded(image_format: str, width: int = 4, height: int = 3) -> bytes:
    image = QImage(width, height, QImage.Format_RGB32)
    image.fill(QColor("red"))
    buffer = QBuffer()
    buffer.open(QIODevice.WriteOnly)
    image.save(buffer, image_format)
    return bytes(buffer.data())


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    body = kind + payload
    return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body))


def _png_header(width: int, height: int) -> bytes:
    """A small PNG that claims ``width``×``height`` pixels."""
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(b"\x00" * 4096))
        + _png_chunk(b"IEND", b"")
    )


PNG = _encoded("PNG")
JPEG = _encoded("JPEG")
# Only the magic bytes of a PNG: sniffed as one, but not an image.
PNG_SIGNATURE_ONLY = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24


def _write(path: Path, data: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_bytes(data)
    return path


class _TempHome(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.tmp),
                "XDG_CONFIG_HOME": str(self.tmp / ".config"),
                "XDG_DATA_HOME": str(self.tmp / ".local" / "share"),
                "XDG_CACHE_HOME": str(self.tmp / "cache"),
            },
        )
        self.environment.start()
        launcher_artwork.clear_cache()

    def tearDown(self):
        launcher_artwork.clear_cache()
        self.environment.stop()
        self.directory.cleanup()

    def steam_game(self, source=GameSource.STEAM, app_id=620) -> GameEntry:
        root = self.tmp / "Steam"
        return GameEntry(source, app_id, "Portal 2", root, root)

    def external(self, source: GameSource, external_id: str) -> GameEntry:
        root = self.tmp / "Steam"
        return GameEntry(
            source, 1, "Imported", root, root, None, external_id=external_id
        )


class CustomArtworkTests(_TempHome):
    def test_image_type_sniffs_magic_bytes(self):
        self.assertEqual(image_type(PNG), "png")
        self.assertEqual(image_type(PNG_SIGNATURE_ONLY), "png")
        self.assertEqual(image_type(JPEG), "jpg")
        self.assertEqual(image_type(b"RIFF\x00\x00\x00\x00WEBPVP8 "), "webp")
        self.assertEqual(image_type(b"GIF89a..."), "gif")
        self.assertIsNone(image_type(b"<svg></svg>"))

    def test_cache_lives_in_data_home_and_copies_the_file(self):
        source = _write(self.tmp / "Pictures" / "cover.png", PNG)
        stored = store_artwork_file("custom:abc", "capsule", source)
        self.assertTrue(stored.is_relative_to(artwork_root()))
        self.assertEqual(
            artwork_root(),
            self.tmp / ".local" / "share" / "proton-launcher" / "artwork",
        )
        self.assertEqual(stored.name, "capsule.png")
        source.unlink()  # the original may disappear afterwards
        self.assertEqual(custom_artwork("custom:abc", "capsule"), stored)
        self.assertEqual(stored.read_bytes(), PNG)

    def test_replacing_with_another_format_drops_the_old_file(self):
        store_artwork_bytes("custom:abc", "header", PNG)
        jpeg = store_artwork_bytes("custom:abc", "header", JPEG)
        folder = game_folder("custom:abc")
        self.assertEqual(sorted(path.name for path in folder.iterdir()), ["header.jpg"])
        self.assertEqual(custom_artwork("custom:abc", "header"), jpeg)

    def test_rejects_non_images_and_unknown_kinds(self):
        with self.assertRaises(ArtworkError):
            store_artwork_bytes("custom:abc", "header", b"not an image")
        with self.assertRaises(ArtworkError):
            store_artwork_bytes("custom:abc", "banner", PNG)
        self.assertFalse(game_folder("custom:abc").exists())

    def test_undecodable_image_keeps_the_previous_one(self):
        stored = store_artwork_bytes("custom:abc", "header", PNG)
        broken = _write(self.tmp / "broken.png", PNG_SIGNATURE_ONLY)
        for data_source in (
            lambda: store_artwork_bytes("custom:abc", "header", PNG_SIGNATURE_ONLY),
            lambda: store_artwork_file("custom:abc", "header", broken),
            # A cut-off file: the header decodes, the pixels do not.
            lambda: store_artwork_bytes("custom:abc", "header", PNG[:-20]),
        ):
            with self.assertRaises(ArtworkError):
                data_source()
        self.assertEqual(custom_artwork("custom:abc", "header"), stored)
        self.assertEqual(stored.read_bytes(), PNG)

    def test_rejects_images_with_too_many_pixels_before_decoding(self):
        with self.assertRaises(ArtworkError) as raised:
            store_artwork_bytes("custom:abc", "hero", _png_header(60000, 60000))
        self.assertIn("pixels", str(raised.exception))
        self.assertIsNone(custom_artwork("custom:abc", "hero"))

    def test_remove_deletes_only_that_kind(self):
        store_artwork_bytes("custom:abc", "header", PNG)
        store_artwork_bytes("custom:abc", "icon", PNG)
        self.assertEqual(custom_kinds("custom:abc"), ["header", "icon"])
        self.assertTrue(remove_custom_artwork("custom:abc", "header"))
        self.assertFalse(remove_custom_artwork("custom:abc", "header"))
        self.assertEqual(custom_kinds("custom:abc"), ["icon"])
        remove_custom_artwork("custom:abc", "icon")
        self.assertFalse(game_folder("custom:abc").exists())

    def test_folders_are_distinct_per_game(self):
        self.assertNotEqual(
            game_folder("steam:/a/Steam:620"), game_folder("steam:/b/Steam:620")
        )
        self.assertTrue(game_folder("steam:/a/Steam:620").name.startswith("steam-620-"))


class ArtworkPrecedenceTests(_TempHome):
    def test_custom_wins_over_steam_grid_and_cache(self):
        game = self.steam_game()
        cached = _write(
            game.steam_root / "appcache" / "librarycache" / "620" / "header.jpg", JPEG
        )
        self.assertEqual(game_artwork(game, "header"), cached)
        grid = _write(
            game.steam_root / "userdata" / "1" / "config" / "grid" / "620.png", PNG
        )
        self.assertEqual(game_artwork(game, "header"), grid)
        custom = store_artwork_bytes(game.key, "header", PNG)
        self.assertEqual(game_artwork(game, "header"), custom)
        remove_custom_artwork(game.key, "header")
        self.assertEqual(game_artwork(game, "header"), grid)

    def test_custom_game_uses_custom_art(self):
        game = self.external(GameSource.CUSTOM, "abc")
        self.assertIsNone(game_artwork(game, "capsule"))
        custom = store_artwork_bytes(game.key, "capsule", PNG)
        self.assertEqual(game_artwork(game, "capsule"), custom)

    def test_custom_wins_over_heroic(self):
        heroic = self.tmp / ".config" / "heroic"
        url = "https://cdn.example/cover.jpg"
        _write(
            heroic / "store_cache" / "gog_library.json",
            json.dumps({"games": [{"app_name": "42", "art_cover": url}]}),
        )
        cached = _write(heroic_image_path(heroic, url), JPEG)
        game = self.external(GameSource.HEROIC_GOG, "42")
        self.assertEqual(game_artwork(game, "header"), cached)
        custom = store_artwork_bytes(game.key, "header", PNG)
        self.assertEqual(game_artwork(game, "header"), custom)


class HeroicArtworkTests(_TempHome):
    def setUp(self):
        super().setUp()
        self.heroic = self.tmp / ".config" / "heroic"
        self.locations = launcher_locations()

    def test_cache_file_is_sha256_of_the_url(self):
        url = "https://example/a.jpg"
        self.assertEqual(
            heroic_image_path(self.heroic, url).name,
            hashlib.sha256(url.encode()).hexdigest(),
        )

    def test_epic_portrait_with_card_suffix_logo_and_cover(self):
        square = "https://cdn1.epicgames.com/tall.jpg"
        cover = "https://cdn1.epicgames.com/wide.jpg"
        logo = "https://cdn1.epicgames.com/logo.png"
        _write(
            self.heroic / "store_cache" / "legendary_library.json",
            json.dumps(
                {
                    "library": [
                        {"app_name": "Other", "art_square": "https://x/y.jpg"},
                        {
                            "app_name": "Fortnite",
                            "art_square": square,
                            "art_cover": cover,
                            "art_logo": logo,
                        },
                    ],
                    "__timestamp": {"library": "now"},
                }
            ),
        )
        portrait = _write(
            heroic_image_path(self.heroic, square + HEROIC_CARD_SUFFIX), JPEG
        )
        wide = _write(heroic_image_path(self.heroic, cover), JPEG)
        logo_file = _write(
            heroic_image_path(self.heroic, logo + HEROIC_CARD_SUFFIX), PNG
        )
        game = self.external(GameSource.HEROIC_EPIC, "Fortnite")
        self.assertEqual(heroic_artwork(game, "capsule", self.locations), portrait)
        self.assertEqual(heroic_artwork(game, "header", self.locations), wide)
        self.assertEqual(heroic_artwork(game, "logo", self.locations), logo_file)
        # The background falls back to the wide cover.
        self.assertEqual(heroic_artwork(game, "hero", self.locations), wide)
        self.assertIsNone(heroic_artwork(game, "icon", self.locations))

    def test_overrides_win_and_failed_downloads_are_ignored(self):
        own = "https://example/own.png"
        store = "https://example/store.png"
        _write(
            self.heroic / "store_cache" / "nile_library.json",
            json.dumps(
                {
                    "library": [
                        {
                            "app_name": "amzn1",
                            "art_square": store,
                            "overrides": {"art_square": own},
                        }
                    ]
                }
            ),
        )
        # An empty file is a download still in progress or a failure.
        _write(heroic_image_path(self.heroic, own), b"")
        stored = _write(heroic_image_path(self.heroic, store), PNG)
        game = self.external(GameSource.HEROIC_AMAZON, "amzn1")
        self.assertEqual(heroic_artwork(game, "capsule", self.locations), stored)
        override = _write(heroic_image_path(self.heroic, own), PNG)
        self.assertEqual(heroic_artwork(game, "capsule", self.locations), override)

    def test_flatpak_heroic_and_reparse_after_change(self):
        flatpak = self.tmp / ".var/app/com.heroicgameslauncher.hgl/config/heroic"
        library = flatpak / "store_cache" / "gog_library.json"
        _write(library, json.dumps({"games": []}))
        game = self.external(GameSource.HEROIC_GOG, "7")
        self.assertIsNone(heroic_artwork(game, "header", self.locations))
        url = "https://images.gog.com/x.webp"
        _write(library, json.dumps({"games": [{"app_name": "7", "art_cover": url}]}))
        os.utime(library, ns=(1, 10**18))
        image = _write(heroic_image_path(flatpak, url), b"RIFF\0\0\0\0WEBPVP8 ")
        self.assertEqual(heroic_artwork(game, "header", self.locations), image)

    def test_broken_library_is_ignored(self):
        _write(self.heroic / "store_cache" / "gog_library.json", "{broken")
        game = self.external(GameSource.HEROIC_GOG, "7")
        self.assertIsNone(heroic_artwork(game, "header", self.locations))


class LutrisArtworkTests(_TempHome):
    def setUp(self):
        super().setUp()
        self.data = self.tmp / ".local" / "share" / "lutris"
        self.data.mkdir(parents=True)
        with sqlite3.connect(self.data / "pga.db") as connection:
            connection.execute(
                "CREATE TABLE games (id INTEGER PRIMARY KEY, name TEXT, slug TEXT, "
                "runner TEXT, directory TEXT, configpath TEXT, installed INTEGER)"
            )
            connection.execute(
                "INSERT INTO games (name, slug, runner, configpath, installed) "
                "VALUES ('Diablo', 'diablo', 'wine', 'diablo-1700000000', 1)"
            )
        connection.close()
        self.game = self.external(GameSource.LUTRIS, "diablo-1700000000")

    def test_banner_cover_and_icon_by_slug(self):
        banner = _write(self.data / "banners" / "diablo.jpg", JPEG)
        cover = _write(self.data / "coverart" / "diablo.png", PNG)
        icon = _write(
            self.tmp / ".local/share/icons/hicolor/128x128/apps/lutris_diablo.png",
            PNG,
        )
        locations = launcher_locations()
        self.assertEqual(lutris_artwork(self.game, "header", locations), banner)
        self.assertEqual(lutris_artwork(self.game, "capsule", locations), cover)
        self.assertEqual(lutris_artwork(self.game, "icon", locations), icon)
        self.assertIsNone(lutris_artwork(self.game, "hero", locations))
        self.assertEqual(game_artwork(self.game, "header"), banner)

    def test_jpg_before_png_and_empty_files_skipped(self):
        _write(self.data / "coverart" / "diablo.jpg", b"")
        png = _write(self.data / "coverart" / "diablo.png", PNG)
        self.assertEqual(game_artwork(self.game, "capsule"), png)

    def test_unknown_game_has_no_art(self):
        _write(self.data / "banners" / "diablo.jpg", JPEG)
        other = self.external(GameSource.LUTRIS, "missing")
        self.assertIsNone(game_artwork(other, "header"))


class _Transport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url, headers, timeout, limit):
        self.calls.append((url, dict(headers)))
        status, body = self.responses.pop(0)
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        return status, body, {"Retry-After": "30"}


class SteamGridDBTests(unittest.TestCase):
    def test_search_sends_bearer_key_and_parses_games(self):
        transport = _Transport(
            [
                (
                    200,
                    {
                        "success": True,
                        "data": [
                            {
                                "id": 5,
                                "name": "Hollow Knight",
                                "types": ["steam"],
                                "verified": True,
                                "release_date": 1488326400,
                            },
                            {"id": "x"},
                        ],
                    },
                )
            ]
        )
        client = SteamGridDBClient(" key123 ", transport)
        games = client.search("Hollow Knight: Voidheart/Edition")
        self.assertEqual(
            [(game.id, game.name) for game in games], [(5, "Hollow Knight")]
        )
        self.assertEqual(games[0].label, "Hollow Knight (2017)")
        url, headers = transport.calls[0]
        self.assertEqual(
            url,
            f"{API_BASE}/search/autocomplete/Hollow%20Knight%3A%20Voidheart%2FEdition",
        )
        self.assertEqual(headers["Authorization"], "Bearer key123")

    def test_steam_app_lookup_and_not_found(self):
        transport = _Transport(
            [
                (200, {"success": True, "data": {"id": 9, "name": "Portal 2"}}),
                (404, {"success": False, "errors": ["Game not found"]}),
            ]
        )
        client = SteamGridDBClient("k", transport)
        self.assertEqual(client.game_for_steam_app(620).id, 9)
        self.assertIsNone(client.game_for_steam_app(1))
        self.assertEqual(transport.calls[0][0], f"{API_BASE}/games/steam/620")

    def test_images_query_and_parsing(self):
        transport = _Transport(
            [
                (
                    200,
                    {
                        "success": True,
                        "page": 0,
                        "total": 2,
                        "limit": 50,
                        "data": [
                            {
                                "id": 1,
                                "score": 3,
                                "style": "alternate",
                                "url": "https://cdn2.steamgriddb.com/grid/a.png",
                                "thumb": "https://cdn2.steamgriddb.com/thumb/a.png",
                                "width": 600,
                                "height": 900,
                                "mime": "image/png",
                                "tags": [],
                                "author": {"name": "x"},
                            },
                            {"id": 2, "url": "http://insecure/b.png"},
                        ],
                    },
                )
            ]
        )
        images = SteamGridDBClient("k", transport).images(5, "capsule")
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0].width, 600)
        self.assertEqual(images[0].label, "600×900 · alternate")
        url = transport.calls[0][0]
        self.assertTrue(url.startswith(f"{API_BASE}/grids/game/5?"))
        self.assertIn("dimensions=600x900%2C342x482%2C660x930", url)

    def test_hero_logo_icon_endpoints(self):
        for kind, endpoint in (
            ("hero", "heroes"),
            ("logo", "logos"),
            ("icon", "icons"),
        ):
            transport = _Transport([(200, {"success": True, "data": []})])
            self.assertEqual(SteamGridDBClient("k", transport).images(3, kind), [])
            self.assertTrue(
                transport.calls[0][0].startswith(f"{API_BASE}/{endpoint}/game/3")
            )

    def test_errors(self):
        with self.assertRaises(InvalidKeyError):
            parse_envelope(
                401, b'{"success":false,"errors":["Authentication Required"]}', {}
            )
        with self.assertRaisesRegex(RateLimitError, "30 seconds"):
            parse_envelope(429, b"", {"retry-after": "30"})
        with self.assertRaises(NotFoundError):
            parse_envelope(404, b"{}", {})
        with self.assertRaisesRegex(SteamGridDBError, "HTTP 500"):
            parse_envelope(500, b"", {})
        with self.assertRaisesRegex(SteamGridDBError, "bad things"):
            parse_envelope(200, b'{"success":false,"errors":["bad things"]}', {})
        with self.assertRaisesRegex(SteamGridDBError, "not JSON"):
            parse_envelope(200, b"<html>", {})
        with self.assertRaises(InvalidKeyError):
            SteamGridDBClient("   ")

    def test_download_never_sends_the_key(self):
        transport = _Transport([(200, PNG)])
        self.assertEqual(
            download_image("https://cdn2.steamgriddb.com/a.png", transport), PNG
        )
        self.assertNotIn("Authorization", transport.calls[0][1])
        with self.assertRaises(SteamGridDBError):
            download_image("file:///etc/passwd", transport)


class SettingsTests(unittest.TestCase):
    def test_api_key_default_and_repair(self):
        config = default_config()
        self.assertEqual(config["settings"]["steamgriddb_api_key"], "")
        del config["settings"]["steamgriddb_api_key"]
        report = ConfigValidator.validate(config)
        self.assertFalse(report.errors)
        self.assertEqual(report.repaired["settings"]["steamgriddb_api_key"], "")
        config["settings"]["steamgriddb_api_key"] = 42
        report = ConfigValidator.validate(config)
        self.assertFalse(report.errors)
        self.assertEqual(report.repaired["settings"]["steamgriddb_api_key"], "")

    def test_config_file_is_private(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ConfigStore(Path(directory) / "config.json")
            store.settings["steamgriddb_api_key"] = "secret"
            store.save()
            store.save()
            for path in Path(directory).iterdir():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)


if __name__ == "__main__":
    unittest.main()
