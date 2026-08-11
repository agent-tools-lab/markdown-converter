#!/usr/bin/env python3
"""Validate that a conversion artifact is non-empty and structurally plausible."""

from __future__ import annotations

import argparse
import json
import re
import struct
import sys
import zipfile
import zlib
from pathlib import Path

FORMAT_ALIASES = {
    "md": "markdown",
    "txt": "text",
    "htm": "html",
    "jpeg": "jpg",
    "card": "png",
    "doc": "docx",
    "word": "docx",
    "excel": "xlsx",
    "powerpoint": "pptx",
}

ZIP_REQUIREMENTS = {
    "docx": {"[Content_Types].xml", "word/document.xml"},
    "xlsx": {"[Content_Types].xml", "xl/workbook.xml"},
    "pptx": {"[Content_Types].xml", "ppt/presentation.xml"},
    "epub": {"mimetype", "META-INF/container.xml"},
}


def normalize_format(path: Path, raw: str | None) -> str:
    value = (raw or path.suffix.lstrip(".")).strip().lower()
    return FORMAT_ALIASES.get(value, value)


def check_zip(path: Path, fmt: str) -> tuple[bool, str]:
    if not zipfile.is_zipfile(path):
        return False, "File is not a valid ZIP container."
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        missing = sorted(ZIP_REQUIREMENTS[fmt] - names)
        if missing:
            return False, f"Missing required entries: {', '.join(missing)}"
        if fmt == "epub":
            media_type = archive.read("mimetype").decode("ascii", errors="replace").strip()
            if media_type != "application/epub+zip":
                return False, "EPUB mimetype entry is invalid."
    return True, f"Valid {fmt.upper()} ZIP structure."


def check_text(data: bytes, fmt: str) -> tuple[bool, str]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False, "File is not valid UTF-8 text."
    if not text.strip():
        return False, "Text output is empty."
    lowered = text.lower()
    if fmt == "html" and "<html" not in lowered and "<!doctype html" not in lowered:
        return False, "HTML output has no document element or doctype."
    return True, f"Non-empty UTF-8 {fmt} output."


def check_png(data: bytes) -> tuple[bool, str]:
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False, "Invalid PNG signature."
    offset = 8
    width = height = bit_depth = color_type = 0
    compressed = bytearray()
    while offset + 12 <= len(data):
        length = struct.unpack(">I", data[offset : offset + 4])[0]
        chunk_type = data[offset + 4 : offset + 8]
        payload = data[offset + 8 : offset + 8 + length]
        checksum = data[offset + 8 + length : offset + 12 + length]
        if len(payload) != length:
            return False, "PNG chunk is truncated."
        if len(checksum) != 4 or zlib.crc32(chunk_type + payload) != struct.unpack(">I", checksum)[0]:
            return False, f"PNG {chunk_type.decode('ascii', errors='replace')} checksum is invalid."
        if chunk_type == b"IHDR":
            width, height, bit_depth, color_type = struct.unpack(">IIBB", payload[:10])
        elif chunk_type == b"IDAT":
            compressed.extend(payload)
        elif chunk_type == b"IEND":
            break
        offset += length + 12
    if width <= 0 or height <= 0:
        return False, "PNG dimensions are invalid."
    if bit_depth != 8 or color_type not in {2, 6}:
        return False, f"PNG uses unsupported validation layout: depth={bit_depth}, color={color_type}."
    channels = 4 if color_type == 6 else 3
    stride = width * channels
    try:
        raw = zlib.decompress(bytes(compressed))
    except zlib.error as error:
        return False, f"PNG image data cannot be decompressed: {error}."
    if len(raw) != (stride + 1) * height:
        return False, "PNG decompressed data length does not match its dimensions."

    previous = bytearray(stride)
    non_white = 0
    cursor = 0
    for _ in range(height):
        filter_type = raw[cursor]
        scanline = bytearray(raw[cursor + 1 : cursor + 1 + stride])
        cursor += stride + 1
        for index in range(stride):
            left = scanline[index - channels] if index >= channels else 0
            up = previous[index]
            upper_left = previous[index - channels] if index >= channels else 0
            if filter_type == 1:
                scanline[index] = (scanline[index] + left) & 0xFF
            elif filter_type == 2:
                scanline[index] = (scanline[index] + up) & 0xFF
            elif filter_type == 3:
                scanline[index] = (scanline[index] + ((left + up) // 2)) & 0xFF
            elif filter_type == 4:
                predictor = left + up - upper_left
                pa, pb, pc = abs(predictor - left), abs(predictor - up), abs(predictor - upper_left)
                chosen = left if pa <= pb and pa <= pc else up if pb <= pc else upper_left
                scanline[index] = (scanline[index] + chosen) & 0xFF
            elif filter_type != 0:
                return False, f"PNG uses unknown filter type {filter_type}."
        for pixel in range(0, stride, channels):
            if scanline[pixel] < 245 or scanline[pixel + 1] < 245 or scanline[pixel + 2] < 245:
                non_white += 1
        previous = scanline
    minimum = max(10, int(width * height * 0.0005))
    if non_white < minimum:
        return False, f"PNG appears blank: only {non_white} non-white pixels."
    return True, f"Valid {width}x{height} PNG with {non_white} non-white pixels."


def check_jpeg(data: bytes) -> tuple[bool, str]:
    if not (data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")):
        return False, "Invalid JPEG boundaries."
    offset = 2
    while offset + 4 <= len(data):
        if data[offset] != 0xFF:
            offset += 1
            continue
        marker = data[offset + 1]
        offset += 2
        if marker in {0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
            continue
        if offset + 2 > len(data):
            break
        length = struct.unpack(">H", data[offset : offset + 2])[0]
        if length < 2 or offset + length > len(data):
            return False, "JPEG segment is truncated."
        if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}:
            height, width = struct.unpack(">HH", data[offset + 3 : offset + 7])
            if width <= 0 or height <= 0:
                return False, "JPEG dimensions are invalid."
            return True, f"Valid {width}x{height} JPEG structure."
        offset += length
    return False, "JPEG has no readable frame dimensions."


def check_pdf(data: bytes) -> tuple[bool, str]:
    if not data.startswith(b"%PDF-"):
        return False, "Invalid PDF signature."
    if b"%%EOF" not in data[-2048:]:
        return False, "PDF end marker is missing."
    pages = len(re.findall(rb"/Type\s*/Page\b", data))
    if pages < 1:
        return False, "PDF has no page objects."
    return True, f"Valid PDF structure with {pages} page(s)."


def validate(path: Path, fmt: str) -> tuple[bool, str]:
    if not path.exists():
        return False, "File does not exist."
    if not path.is_file():
        return False, "Path is not a file."
    if path.stat().st_size == 0:
        return False, "File is empty."

    data = path.read_bytes()
    if fmt in ZIP_REQUIREMENTS:
        return check_zip(path, fmt)
    if fmt == "pdf":
        return check_pdf(data)
    if fmt == "png":
        return check_png(data)
    if fmt == "jpg":
        return check_jpeg(data)
    if fmt in {"markdown", "text", "html", "csv", "json", "xml", "latex", "asciidoc", "rtf", "rst"}:
        return check_text(data, fmt)
    return False, f"No structural verifier is defined for '{fmt}'."


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--format", dest="fmt")
    args = parser.parse_args()

    fmt = normalize_format(args.path, args.fmt)
    valid, message = validate(args.path, fmt)
    payload = {
        "valid": valid,
        "path": str(args.path.resolve()),
        "format": fmt,
        "bytes": args.path.stat().st_size if args.path.is_file() else 0,
        "message": message,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    raise SystemExit(0 if valid else 1)


if __name__ == "__main__":
    main()
