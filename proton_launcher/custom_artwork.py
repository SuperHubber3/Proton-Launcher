# SPDX-License-Identifier: GPL-3.0-only
"""Per-game artwork the user picked, kept in an app-managed folder.

Images are copied into ``$XDG_DATA_HOME/proton-launcher/artwork/<game>/`` as
``<kind>.<ext>``, so the original file can move or disappear afterwards. A
custom image wins over everything Steam, Heroic or Lutris have cached.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path

# Artwork kinds the app shows: wide header (920x430), portrait library capsule
# (600x900), library hero background, transparent logo and a small icon.
KINDS = ("header", "capsule", "hero", "logo", "icon")
KIND_LABELS = {
    "header": "Header (wide, 920×430)",
    "capsule": "Capsule (portrait, 600×900)",
    "hero": "Hero (background, 1920×620)",
    "logo": "Logo",
    "icon": "Icon",
}
EXTENSIONS = ("png", "jpg", "webp", "ico", "gif", "bmp")
MAX_IMAGE_BYTES = 32 * 1024 * 1024
# Decoded size limit: 8192×8192 at 4 bytes a pixel is 256 MiB.
MAX_IMAGE_PIXELS = 8192 * 8192
# Qt's own allocation limit for one decode, in MiB.
DECODE_ALLOCATION_LIMIT_MB = 256


class ArtworkError(ValueError):
    pass


def artwork_root(environ: Mapping[str, str] | None = None) -> Path:
    environ = os.environ if environ is None else environ
    home = Path(environ.get("HOME") or Path.home())
    value = environ.get("XDG_DATA_HOME", "")
    data_home = (
        Path(value) if value and Path(value).is_absolute() else home / ".local/share"
    )
    return data_home / "proton-launcher" / "artwork"


def game_folder(key: str, root: Path | None = None) -> Path:
    """The folder holding ``key``'s custom images; stable for a game key."""
    root = artwork_root() if root is None else root
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    source, _, rest = key.partition(":")
    # Steam keys contain the Steam root path; its tail (the app ID) is enough.
    tail = rest.rsplit(":", 1)[-1] if source in {"steam", "shortcut"} else rest
    slug = re.sub(r"[^A-Za-z0-9]+", "-", f"{source}-{tail}").strip("-").lower()
    return root / f"{slug[:48].rstrip('-')}-{digest}"


def image_type(data: bytes) -> str | None:
    """The file extension for image ``data``, from its magic bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"\x00\x00\x01\x00"):
        return "ico"
    if data[:6] in {b"GIF87a", b"GIF89a"}:
        return "gif"
    if data.startswith(b"BM"):
        return "bmp"
    return None


def check_decodes(data: bytes, extension: str) -> None:
    """Raise ArtworkError unless ``data`` decodes as an ``extension`` image.

    The magic bytes only name the format; a file can carry them and still be
    no image. The size in the header is checked before any pixel is decoded,
    so a small file claiming huge dimensions is refused without allocating.
    """
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QImageReader

    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    buffer.open(QIODevice.ReadOnly)
    reader = QImageReader(buffer, extension.encode("ascii"))
    reader.setAutoDetectImageFormat(False)
    reader.setDecideFormatFromContent(False)
    size = reader.size()
    if size.isValid() and size.width() * size.height() > MAX_IMAGE_PIXELS:
        raise ArtworkError(
            f"The image is {size.width()}×{size.height()} pixels; the limit is "
            f"{MAX_IMAGE_PIXELS:,} pixels"
        )
    previous_limit = QImageReader.allocationLimit()
    QImageReader.setAllocationLimit(DECODE_ALLOCATION_LIMIT_MB)
    try:
        image = reader.read()
    finally:
        QImageReader.setAllocationLimit(previous_limit)
    if image.isNull() or image.width() * image.height() > MAX_IMAGE_PIXELS:
        detail = reader.errorString()
        raise ArtworkError(
            "The file could not be read as an image" + (f": {detail}" if detail else "")
        )


def custom_artwork(key: str, kind: str, root: Path | None = None) -> Path | None:
    """The custom image of ``kind`` for the game ``key``, if one was set."""
    if kind not in KINDS:
        return None
    folder = game_folder(key, root)
    for extension in EXTENSIONS:
        path = folder / f"{kind}.{extension}"
        if path.is_file():
            return path
    return None


def custom_kinds(key: str, root: Path | None = None) -> list[str]:
    return [kind for kind in KINDS if custom_artwork(key, kind, root)]


def store_artwork_bytes(
    key: str, kind: str, data: bytes, root: Path | None = None
) -> Path:
    """Save ``data`` as the custom ``kind`` image of ``key``; return its path."""
    if kind not in KINDS:
        raise ArtworkError(f"Unknown artwork kind “{kind}”")
    if len(data) > MAX_IMAGE_BYTES:
        raise ArtworkError("The image is larger than 32 MiB")
    extension = image_type(data)
    if extension is None:
        raise ArtworkError("The file is not a PNG, JPEG, WebP, ICO, GIF or BMP image")
    check_decodes(data, extension)
    folder = game_folder(key, root)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{kind}.{extension}"
    descriptor, temporary = tempfile.mkstemp(prefix=f".{kind}.", dir=folder)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, target)
    except OSError:
        Path(temporary).unlink(missing_ok=True)
        raise
    for other in EXTENSIONS:
        if other != extension:
            (folder / f"{kind}.{other}").unlink(missing_ok=True)
    return target


def store_artwork_file(
    key: str, kind: str, source: Path, root: Path | None = None
) -> Path:
    """Copy the image file ``source`` into the cache as ``key``'s ``kind``."""
    try:
        size = source.stat().st_size
        if size > MAX_IMAGE_BYTES:
            raise ArtworkError("The image is larger than 32 MiB")
        data = source.read_bytes()
    except OSError as error:
        raise ArtworkError(f"Could not read {source}: {error}") from error
    return store_artwork_bytes(key, kind, data, root)


def remove_custom_artwork(key: str, kind: str, root: Path | None = None) -> bool:
    folder = game_folder(key, root)
    removed = False
    for extension in EXTENSIONS:
        path = folder / f"{kind}.{extension}"
        if path.is_file():
            path.unlink()
            removed = True
    try:
        folder.rmdir()  # only when no other kind is left
    except OSError:
        pass
    return removed
