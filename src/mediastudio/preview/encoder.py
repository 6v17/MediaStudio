"""Formal preview PNG encoder adapters (Phase 1.8.3-B).

Both encoders consume the same detached RGBA bytes and emit standards-compliant
PNG bytes. They are pure functions and run only on the PreviewWorker thread.
The legacy Qt encoder remains available as the explicit rollback choice.
"""
from __future__ import annotations
import struct
import zlib

from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QImage

SUPPORTED_ENCODERS = ("qt", "fast_zlib")


def validate_encoder_name(name: str) -> str:
    if name not in SUPPORTED_ENCODERS:
        raise ValueError(f"preview encoder must be one of {SUPPORTED_ENCODERS!r}, got {name!r}")
    return name


def encode_png_fast_rgba(rgba: bytes, width: int, height: int, level: int = 1) -> bytes:
    """Minimal RGBA8 PNG: filter-none scanlines + zlib level 1.

    Trade-off measured in Phase 1.8.2 Step 5: much faster than QImage.save for
    these frames, with larger compressed payloads. CRC/IHDR/IDAT/IEND follow the
    PNG specification; no ancillary metadata is emitted.
    """
    if isinstance(width, bool) or isinstance(height, bool) or not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        raise ValueError("PNG width and height must be positive integers")
    if len(rgba) != width * height * 4:
        raise ValueError("RGBA byte length does not match width*height*4")
    if level not in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9):
        raise ValueError("zlib compression level must be in 0..9")
    stride = width * 4
    scanlines = b"".join(b"\x00" + rgba[y * stride:(y + 1) * stride] for y in range(height))
    compressed = zlib.compress(scanlines, level)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", compressed)
        + chunk(b"IEND", b"")
    )


def encode_png_qt_rgba(rgba: bytes, width: int, height: int) -> bytes:
    if isinstance(width, bool) or isinstance(height, bool) or not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        raise ValueError("PNG width and height must be positive integers")
    if len(rgba) != width * height * 4:
        raise ValueError("RGBA byte length does not match width*height*4")
    image = QImage(rgba, width, height, width * 4, QImage.Format_RGBA8888).copy()
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    try:
        if not image.save(buffer, "PNG"):
            raise RuntimeError("QImage PNG encoding failed")
        return bytes(buffer.data())
    finally:
        buffer.close()


def encode_preview_png(rgba: bytes, width: int, height: int, encoder: str = "qt") -> bytes:
    validate_encoder_name(encoder)
    if encoder == "fast_zlib":
        return encode_png_fast_rgba(rgba, width, height, 1)
    return encode_png_qt_rgba(rgba, width, height)
