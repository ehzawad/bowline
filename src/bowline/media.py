"""Check an image before it enters the conversation.

An image the provider rejects is sent again with every later request, so one bad file can end a session. The type is taken
from the bytes, not the file name: an HTML error page saved as `.png` is the classic case.
"""

from __future__ import annotations

import struct
import zlib

MAX_BYTES = 5_000_000
MAX_SIDE = 8000


class MediaError(Exception):
    pass


def sniff(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def size(data: bytes, kind: str) -> tuple[int, int]:
    try:
        if kind == "image/png":
            if data[12:16] != b"IHDR" or b"IEND" not in data[-16:]:
                raise MediaError("the PNG is truncated or damaged")
            at = 8
            while at < len(data):
                end = at + 8 + struct.unpack(">I", data[at : at + 4])[0]
                if zlib.crc32(data[at + 4 : end]) != struct.unpack(">I", data[end : end + 4])[0]:
                    raise MediaError("the PNG is damaged")
                if data[at + 4 : at + 8] == b"IEND":
                    break
                at = end + 4
            return struct.unpack(">II", data[16:24])
        if kind == "image/gif":
            return struct.unpack("<HH", data[6:10])
        if kind == "image/webp":
            return _webp(data)
        return _jpeg(data)
    except (struct.error, IndexError) as err:
        raise MediaError(f"the {kind.split('/')[1]} file is truncated or damaged") from err


def _webp(d: bytes) -> tuple[int, int]:
    if d[12:16] == b"VP8 ":
        w, h = struct.unpack("<HH", d[26:30])
        return w & 0x3FFF, h & 0x3FFF
    if d[12:16] == b"VP8L":
        bits = struct.unpack("<I", d[21:25])[0]
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    return int.from_bytes(d[24:27], "little") + 1, int.from_bytes(d[27:30], "little") + 1


def _jpeg(d: bytes) -> tuple[int, int]:
    i = 2
    while i < len(d):
        if d[i] != 0xFF:
            raise MediaError("the JPEG is damaged")
        marker = d[i + 1]
        if marker == 0xFF:
            i += 1
        elif 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            h, w = struct.unpack(">HH", d[i + 5 : i + 9])
            return w, h
        else:
            i += 2 + struct.unpack(">H", d[i + 2 : i + 4])[0]
    raise MediaError("the JPEG has no size information")


def check(data: bytes) -> str:
    """Return the media type, or raise MediaError with what to do about it."""
    kind = sniff(data)
    if kind is None:
        raise MediaError("this is not a PNG, JPEG, GIF or WebP image")
    w, h = size(data, kind)
    if not (0 < w <= MAX_SIDE and 0 < h <= MAX_SIDE):
        raise MediaError(f"the image is {w}x{h} pixels; the limit is {MAX_SIDE} on either side. Make a smaller copy and read that.")
    if len(data) > MAX_BYTES:
        raise MediaError(f"the image is {len(data) / 1e6:.1f} MB; the limit is {MAX_BYTES / 1e6:.0f} MB. Make a smaller copy and read that.")
    return kind
