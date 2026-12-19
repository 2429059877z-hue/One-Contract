"""Delta contact-sheet builder for visual DOCX review.

Compares rendered `reviewed` page PNGs against `baseline` (`rejected`) page PNGs,
skips unchanged pages, and packs only changed pages into 2x2 contact-sheet PNGs.
Uses Pillow if installed and seamlessly falls back to a dependency-free stdlib
`zlib` + `struct` PNG decoder/encoder across Windows, Linux, and macOS.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import struct
from typing import Any
import zlib

try:
    from PIL import Image as _PILImage  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - exercised when Pillow is absent
    _PILImage = None

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_CANVAS_BG = (217, 226, 243)  # #D9E2F3 slate separator
_EMPTY_TILE_BG = (244, 246, 250)


def _extract_page_number(path: Path, fallback_index: int) -> int:
    match = re.search(r"-(\d+)$", path.stem)
    return int(match.group(1)) if match else fallback_index


def decode_png_to_rgb(data: bytes) -> tuple[int, int, bytearray]:
    """Decode an 8-bit non-interlaced PNG into `(width, height, rgb_bytes)`."""
    if data[:8] != _PNG_SIGNATURE:
        raise ValueError("invalid PNG signature")
    if _PILImage is not None:
        import io

        with _PILImage.open(io.BytesIO(data)) as img:
            rgb_img = img.convert("RGB")
            return rgb_img.width, rgb_img.height, bytearray(rgb_img.tobytes())

    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    palette = b""
    idat_parts: list[bytes] = []
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        tag = data[pos + 4 : pos + 8]
        payload = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if tag == b"IHDR":
            (
                width,
                height,
                bit_depth,
                color_type,
                _comp,
                _filt,
                interlace,
            ) = struct.unpack(">IIBBBBB", payload)
            if bit_depth != 8 or interlace != 0:
                raise ValueError(
                    f"unsupported PNG format bit_depth={bit_depth} interlace={interlace}"
                )
        elif tag == b"PLTE":
            palette = payload
        elif tag == b"IDAT":
            idat_parts.append(payload)
        elif tag == b"IEND":
            break

    bpp_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    if color_type not in bpp_map or width <= 0 or height <= 0:
        raise ValueError(f"unsupported PNG color_type={color_type}")
    bpp = bpp_map[color_type]
    stride = width * bpp
    raw = zlib.decompress(b"".join(idat_parts))
    expected_min = height * (stride + 1)
    if len(raw) < expected_min:
        raise ValueError("truncated PNG IDAT stream")

    recon = bytearray(height * stride)
    prev = bytearray(stride)
    cur = bytearray(stride)
    offset = 0
    for row in range(height):
        ftype = raw[offset]
        line = raw[offset + 1 : offset + 1 + stride]
        offset += 1 + stride
        if ftype == 0:
            cur[:] = line
        elif ftype == 1:
            cur[:bpp] = line[:bpp]
            for i in range(bpp, stride):
                cur[i] = (line[i] + cur[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                cur[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(bpp):
                cur[i] = (line[i] + (prev[i] >> 1)) & 0xFF
            for i in range(bpp, stride):
                cur[i] = (line[i] + ((cur[i - bpp] + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(bpp):
                cur[i] = (line[i] + prev[i]) & 0xFF
            for i in range(bpp, stride):
                a = cur[i - bpp]
                b = prev[i]
                c = prev[i - bpp]
                p = a + b - c
                pa = p - a if p >= a else a - p
                pb = p - b if p >= b else b - p
                pc = p - c if p >= c else c - p
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                cur[i] = (line[i] + pr) & 0xFF
        else:
            raise ValueError(f"unsupported PNG scanline filter={ftype}")
        recon[row * stride : (row + 1) * stride] = cur
        prev[:] = cur

    if color_type == 2:
        return width, height, recon
    rgb = bytearray(width * height * 3)
    if color_type == 6:
        # Composite RGBA onto white paper so semi-transparent glyphs look crisp
        alpha = recon[3::4]
        if all(a == 255 for a in alpha):
            rgb[0::3] = recon[0::4]
            rgb[1::3] = recon[1::4]
            rgb[2::3] = recon[2::4]
        else:
            for px in range(width * height):
                src = px * 4
                dst = px * 3
                a = recon[src + 3]
                inv = 255 - a
                rgb[dst] = (recon[src] * a + 255 * inv) // 255
                rgb[dst + 1] = (recon[src + 1] * a + 255 * inv) // 255
                rgb[dst + 2] = (recon[src + 2] * a + 255 * inv) // 255
    elif color_type == 0:
        rgb[0::3] = recon
        rgb[1::3] = recon
        rgb[2::3] = recon
    elif color_type == 4:
        rgb[0::3] = recon[0::2]
        rgb[1::3] = recon[0::2]
        rgb[2::3] = recon[0::2]
    elif color_type == 3:
        for px, pal_idx in enumerate(recon):
            p_off = pal_idx * 3
            rgb[px * 3 : px * 3 + 3] = palette[p_off : p_off + 3]
    return width, height, rgb


def encode_rgb_png(width: int, height: int, rgb: bytes | bytearray) -> bytes:
    """Encode raw 24-bit RGB buffer into a valid PNG byte string."""
    if _PILImage is not None:
        import io

        buf = io.BytesIO()
        img = _PILImage.frombytes("RGB", (width, height), bytes(rgb))
        img.save(buf, format="PNG", optimize=False)
        return buf.getvalue()

    stride = width * 3
    raw = bytearray((stride + 1) * height)
    for y in range(height):
        dst = y * (stride + 1)
        src = y * stride
        raw[dst] = 0
        raw[dst + 1 : dst + 1 + stride] = rgb[src : src + stride]

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=3)
    return (
        _PNG_SIGNATURE
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _stitch_grid_png(
    tiles: list[tuple[int, int, bytearray]],
    *,
    cols: int,
    rows: int,
    gap: int,
) -> tuple[int, int, bytes]:
    tile_w = max(w for w, _, _ in tiles)
    tile_h = max(h for _, h, _ in tiles)
    used_rows = max(1, min(rows, (len(tiles) + cols - 1) // cols))
    canvas_w = cols * tile_w + (cols + 1) * gap
    canvas_h = used_rows * tile_h + (used_rows + 1) * gap

    bg_row = bytes(_CANVAS_BG) * canvas_w
    canvas = bytearray(bg_row * canvas_h)
    canvas_stride = canvas_w * 3

    empty_tile_row = bytes(_EMPTY_TILE_BG) * tile_w
    total_slots = cols * used_rows
    for slot in range(total_slots):
        col = slot % cols
        row = slot // cols
        x0 = gap + col * (tile_w + gap)
        y0 = gap + row * (tile_h + gap)
        if slot >= len(tiles):
            for ty in range(tile_h):
                dst = (y0 + ty) * canvas_stride + x0 * 3
                canvas[dst : dst + tile_w * 3] = empty_tile_row
            continue
        w, h, rgb = tiles[slot]
        # Fill tile background white first in case page sizes vary within a document
        if w != tile_w or h != tile_h:
            white_row = b"\xff\xff\xff" * tile_w
            for ty in range(tile_h):
                dst = (y0 + ty) * canvas_stride + x0 * 3
                canvas[dst : dst + tile_w * 3] = white_row
        src_stride = w * 3
        for ty in range(h):
            dst = (y0 + ty) * canvas_stride + x0 * 3
            src = ty * src_stride
            canvas[dst : dst + src_stride] = rgb[src : src + src_stride]

    return canvas_w, canvas_h, encode_rgb_png(canvas_w, canvas_h, canvas)


def build_delta_contact_sheets(
    reviewed_pages: list[Path],
    baseline_pages: list[Path],
    output_dir: Path,
    *,
    grid: tuple[int, int] = (2, 2),
    gap: int = 12,
) -> dict[str, Any]:
    """Compare reviewed vs baseline page PNGs and stitch only changed pages."""
    cols, rows = grid
    if cols < 1 or rows < 1:
        raise ValueError("grid dimensions must be >= 1")
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    rev_map: dict[int, Path] = {}
    for idx, path in enumerate(reviewed_pages, start=1):
        p = Path(path)
        rev_map[_extract_page_number(p, idx)] = p

    base_map: dict[int, Path] = {}
    for idx, path in enumerate(baseline_pages, start=1):
        p = Path(path)
        base_map[_extract_page_number(p, idx)] = p

    all_nums = sorted(set(rev_map) | set(base_map))
    changed_page_numbers: list[int] = []
    unchanged_page_numbers: list[int] = []
    removed_trailing_pages: list[int] = []
    decoded_cache: dict[int, tuple[int, int, bytearray]] = {}

    for num in all_nums:
        rev_path = rev_map.get(num)
        base_path = base_map.get(num)
        if rev_path is None:
            removed_trailing_pages.append(num)
            continue
        if base_path is None:
            changed_page_numbers.append(num)
            continue
        rev_bytes = rev_path.read_bytes()
        base_bytes = base_path.read_bytes()
        if rev_bytes == base_bytes:
            unchanged_page_numbers.append(num)
            continue
        rev_decoded = decode_png_to_rgb(rev_bytes)
        base_decoded = decode_png_to_rgb(base_bytes)
        if (
            rev_decoded[0] == base_decoded[0]
            and rev_decoded[1] == base_decoded[1]
            and rev_decoded[2] == base_decoded[2]
        ):
            unchanged_page_numbers.append(num)
        else:
            changed_page_numbers.append(num)
            decoded_cache[num] = rev_decoded

    # If pagination shrank (e.g. 4 pages -> 3 pages) and surviving pages happened
    # to be identical, still surface the last surviving page for visual inspection.
    if removed_trailing_pages and rev_map:
        last_surviving = max(rev_map)
        if last_surviving not in changed_page_numbers:
            changed_page_numbers.append(last_surviving)
            changed_page_numbers.sort()
            if last_surviving in unchanged_page_numbers:
                unchanged_page_numbers.remove(last_surviving)

    per_sheet = cols * rows
    contact_sheets: list[dict[str, Any]] = []
    for sheet_idx in range(0, len(changed_page_numbers), per_sheet):
        chunk_nums = changed_page_numbers[sheet_idx : sheet_idx + per_sheet]
        tiles: list[tuple[int, int, bytearray]] = []
        for num in chunk_nums:
            if num not in decoded_cache:
                decoded_cache[num] = decode_png_to_rgb(rev_map[num].read_bytes())
            tiles.append(decoded_cache[num])
        sheet_w, sheet_h, png_bytes = _stitch_grid_png(
            tiles, cols=cols, rows=rows, gap=gap
        )
        sheet_number = (sheet_idx // per_sheet) + 1
        sheet_path = output_dir / f"contact-sheet-{sheet_number:02d}.png"
        sheet_path.write_bytes(png_bytes)
        contact_sheets.append(
            {
                "path": str(sheet_path),
                "page_numbers": chunk_nums,
                "width": sheet_w,
                "height": sheet_h,
                "bytes": len(png_bytes),
            }
        )

    manifest: dict[str, Any] = {
        "schema_version": 1,
        "grid": [cols, rows],
        "reviewed_total_pages": len(rev_map),
        "baseline_total_pages": len(base_map),
        "changed_page_numbers": changed_page_numbers,
        "removed_trailing_pages": removed_trailing_pages,
        "unchanged_page_numbers": unchanged_page_numbers,
        "unchanged_pages_skipped": len(unchanged_page_numbers),
        "sheet_count": len(contact_sheets),
        "contact_sheets": contact_sheets,
    }
    (output_dir / "delta-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(
        description="生成仅包含变更页的 2x2 视觉复核联络表（Delta Contact Sheets）"
    )
    parser.add_argument("--reviewed-dir", type=Path, required=True)
    parser.add_argument("--baseline-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--cols", type=int, default=2)
    parser.add_argument("--rows", type=int, default=2)
    args = parser.parse_args()

    rev_pages = sorted(args.reviewed_dir.glob("*.png"))
    base_pages = sorted(args.baseline_dir.glob("*.png"))
    manifest = build_delta_contact_sheets(
        rev_pages,
        base_pages,
        args.output_dir,
        grid=(args.cols, args.rows),
    )
    print(
        json.dumps(
            {
                "sheet_count": manifest["sheet_count"],
                "changed_page_numbers": manifest["changed_page_numbers"],
                "unchanged_pages_skipped": manifest["unchanged_pages_skipped"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
