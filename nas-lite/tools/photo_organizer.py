#!/usr/bin/env python3
"""QNAP TS-131P 資料救援相片特徵整理工具（純 Python 標準函式庫、零外部依賴、極低記憶體）。

專為 10,000+ 張資料救援後四散的相片設計（ARMv7 / 1GB RAM 友善）：
1. 兩階段快速去重（先比對檔案大小，同大小才串流計算 SHA-256）。
2. 純二進位標頭解析（免安裝 Pillow/OpenCV）：驗證完整性、讀取精準寬高與 EXIF 拍攝日期／相機型號。
3. 自動分離：極小縮圖（救援常見殘留）、重複檔、損毀無法開啟檔。
4. 正常相片依「EXIF 年份／月份」或「畫面解析度與方向特徵」自動分資料夾。
5. 預設先掃描統計（--scan-only）；實際整理時產生 manifest.csv 並支援 --undo 一鍵無損還原。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import os
import re
import shutil
import sqlite3
import struct
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable

PHOTO_EXTS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
    ".heic",
    ".heif",
    ".tif",
    ".tiff",
}
RAW_EXTS = {".cr2", ".cr3", ".nef", ".arw", ".dng", ".orf", ".rw2", ".raf", ".pef"}
VIDEO_EXTS = {".mp4", ".mov", ".avi", ".3gp", ".mkv", ".m4v", ".mts", ".wmv"}
ALL_MEDIA_EXTS = PHOTO_EXTS | RAW_EXTS | VIDEO_EXTS

SKIP_DIR_NAMES = {
    "@recycle",
    ".@__thumb",
    ".streams",
    "@recently-snapshot",
    ".appledouble",
    "@eadir",
    "$recycle.bin",
    "system volume information",
    ".trashes",
    "_整理報告與還原紀錄",
}

EXIF_DATE_RE = re.compile(r"^(\d{4})[:\-/](\d{2})[:\-/](\d{2})")
FILENAME_DATE_RE = re.compile(r"(?:^|[^0-9])((?:19|20)\d{2})[-_]?([01]\d)[-_]?([0-3]\d)(?:[^0-9]|$)")
RECOVERY_NAME_RE = re.compile(r"^(?:f\d+|t\d+|file\d+|img_?\d{6,}|recup_?\d+)$", re.IGNORECASE)

DEFAULT_MIN_THUMB_BYTES = 30 * 1024  # 30 KB 以下視為疑似縮圖
DEFAULT_MIN_THUMB_EDGE = 300  # 長寬皆小於 300px 視為縮圖


@dataclass
class MediaInspection:
    path: Path
    size: int
    ext: str
    media_kind: str  # "photo", "raw", "video"
    is_corrupted: bool = False
    corrupt_reason: str = ""
    width: int = 0
    height: int = 0
    exif_year: str = ""
    exif_ym: str = ""
    camera_model: str = ""
    sha256: str = ""
    category_rel: str = ""
    reason: str = ""


def _valid_ym(year: str, month: str) -> tuple[str, str]:
    try:
        y = int(year)
        m = int(month)
    except ValueError:
        return "", ""
    if 1990 <= y <= 2035 and 1 <= m <= 12:
        return f"{y:04d}", f"{y:04d}-{m:02d}"
    return "", ""


def _parse_tiff_exif(tiff_bytes: bytes) -> tuple[str, str, str]:
    """從 EXIF TIFF 區塊解析 (year, YYYY-MM, camera_model)。"""
    if len(tiff_bytes) < 8:
        return "", "", ""
    byte_order = tiff_bytes[:2]
    if byte_order == b"II":
        endian = "<"
    elif byte_order == b"MM":
        endian = ">"
    else:
        return "", "", ""

    magic = struct.unpack(endian + "H", tiff_bytes[2:4])[0]
    if magic != 42:
        return "", "", ""

    ifd0_offset = struct.unpack(endian + "I", tiff_bytes[4:8])[0]
    type_sizes = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8}

    def read_ifd(offset: int) -> dict[int, bytes | int]:
        out: dict[int, bytes | int] = {}
        if offset <= 0 or offset + 2 > len(tiff_bytes):
            return out
        count = struct.unpack(endian + "H", tiff_bytes[offset : offset + 2])[0]
        pos = offset + 2
        for _ in range(min(count, 128)):
            if pos + 12 > len(tiff_bytes):
                break
            tag, typ, cnt = struct.unpack(endian + "HHI", tiff_bytes[pos : pos + 8])
            val_field = tiff_bytes[pos + 8 : pos + 12]
            pos += 12
            unit = type_sizes.get(typ, 0)
            if unit == 0:
                continue
            total = unit * cnt
            if typ == 4 and cnt == 1:
                out[tag] = struct.unpack(endian + "I", val_field)[0]
            elif typ == 2:  # ASCII string
                if total <= 4:
                    raw = val_field[:total]
                else:
                    val_off = struct.unpack(endian + "I", val_field)[0]
                    if val_off + total > len(tiff_bytes):
                        continue
                    raw = tiff_bytes[val_off : val_off + total]
                out[tag] = raw.split(b"\x00", 1)[0]
        return out

    ifd0 = read_ifd(ifd0_offset)
    exif_ifd: dict[int, bytes | int] = {}
    exif_ptr = ifd0.get(0x8769)
    if isinstance(exif_ptr, int):
        exif_ifd = read_ifd(exif_ptr)

    date_candidates = [
        exif_ifd.get(0x9003),  # DateTimeOriginal
        exif_ifd.get(0x9004),  # DateTimeDigitized
        ifd0.get(0x0132),  # DateTime
    ]
    year, ym = "", ""
    for raw_date in date_candidates:
        if isinstance(raw_date, bytes):
            s = raw_date.decode("ascii", errors="ignore").strip()
            m = EXIF_DATE_RE.match(s)
            if m:
                year, ym = _valid_ym(m.group(1), m.group(2))
                if year:
                    break

    model = ""
    raw_model = ifd0.get(0x0110)
    if isinstance(raw_model, bytes):
        model = raw_model.decode("ascii", errors="ignore").strip()
    if not model:
        raw_make = ifd0.get(0x010F)
        if isinstance(raw_make, bytes):
            model = raw_make.decode("ascii", errors="ignore").strip()

    return year, ym, model


def _inspect_jpeg(path: Path, size: int) -> tuple[bool, str, int, int, str, str, str]:
    """檢查 JPEG 完整性，並取得 (corrupted, reason, w, h, year, ym, model)。"""
    if size < 128:
        return True, "檔案過小（疑為損毀檔頭）", 0, 0, "", "", ""
    try:
        with path.open("rb") as f:
            head = f.read(2)
            if head != b"\xff\xd8":
                return True, "JPEG 檔頭損毀（非 FFD8）", 0, 0, "", "", ""

            # 檢查檔尾是否含 EOI (FFD9)，偵測救援截斷檔
            tail_seek = max(0, size - 4096)
            f.seek(tail_seek)
            tail = f.read(4096)
            if b"\xff\xd9" not in tail:
                return True, "JPEG 結尾截斷損毀（缺少 FFD9）", 0, 0, "", "", ""

            # 解析標記區段（SOF 寬高 + APP1 EXIF），最多掃描前 256 KB
            f.seek(2)
            width = 0
            height = 0
            year = ""
            ym = ""
            model = ""
            bytes_scanned = 2
            max_scan = 262144

            while bytes_scanned < max_scan:
                b = f.read(1)
                if not b:
                    break
                bytes_scanned += 1
                if b != b"\xff":
                    continue
                marker = f.read(1)
                while marker == b"\xff":
                    marker = f.read(1)
                    bytes_scanned += 1
                if not marker:
                    break
                bytes_scanned += 1
                m = marker[0]

                # SOS (DA) 或 EOI (D9) 代表進入影像資料區
                if m in (0xDA, 0xD9):
                    break
                # 無長度欄位的獨立標記
                if m == 0x01 or (0xD0 <= m <= 0xD7):
                    continue

                seg_len_raw = f.read(2)
                if len(seg_len_raw) < 2:
                    break
                bytes_scanned += 2
                seg_len = struct.unpack(">H", seg_len_raw)[0]
                if seg_len < 2:
                    break
                payload_len = seg_len - 2

                # SOF0..SOF3, SOF5..SOF7, SOF9..SOF11, SOF13..SOF15
                if m in (
                    0xC0, 0xC1, 0xC2, 0xC3,
                    0xC5, 0xC6, 0xC7,
                    0xC9, 0xCA, 0xCB,
                    0xCD, 0xCE, 0xCF,
                ):
                    sof = f.read(min(payload_len, 16))
                    if len(sof) >= 5:
                        height, width = struct.unpack(">HH", sof[1:5])
                    rem = payload_len - len(sof)
                    if rem > 0:
                        f.seek(rem, os.SEEK_CUR)
                    bytes_scanned += payload_len
                elif m == 0xE1 and not year:
                    data = f.read(min(payload_len, 65536))
                    rem = payload_len - len(data)
                    if rem > 0:
                        f.seek(rem, os.SEEK_CUR)
                    bytes_scanned += payload_len
                    if data.startswith(b"Exif\x00\x00"):
                        y, y_m, mdl = _parse_tiff_exif(data[6:])
                        if y:
                            year, ym = y, y_m
                        if mdl and not model:
                            model = mdl
                else:
                    f.seek(payload_len, os.SEEK_CUR)
                    bytes_scanned += payload_len

                if width and height and year:
                    break

            return False, "", width, height, year, ym, model
    except OSError as exc:
        return True, f"讀取錯誤：{exc}", 0, 0, "", "", ""


def _inspect_png(path: Path, size: int) -> tuple[bool, str, int, int]:
    if size < 64:
        return True, "PNG 檔案過小", 0, 0
    try:
        with path.open("rb") as f:
            hdr = f.read(24)
            if len(hdr) < 24 or hdr[:8] != b"\x89PNG\r\n\x1a\n" or hdr[12:16] != b"IHDR":
                return True, "PNG 檔頭損毀", 0, 0
            width, height = struct.unpack(">II", hdr[16:24])
            f.seek(max(0, size - 256))
            tail = f.read(256)
            if b"IEND" not in tail:
                return True, "PNG 結尾截斷（缺少 IEND）", width, height
            return False, "", width, height
    except OSError as exc:
        return True, f"讀取錯誤：{exc}", 0, 0


def _inspect_gif(path: Path, size: int) -> tuple[bool, str, int, int]:
    if size < 32:
        return True, "GIF 檔案過小", 0, 0
    try:
        with path.open("rb") as f:
            hdr = f.read(10)
            if len(hdr) < 10 or hdr[:6] not in (b"GIF87a", b"GIF89a"):
                return True, "GIF 檔頭損毀", 0, 0
            width, height = struct.unpack("<HH", hdr[6:10])
            return False, "", width, height
    except OSError as exc:
        return True, f"讀取錯誤：{exc}", 0, 0


def _inspect_webp(path: Path, size: int) -> tuple[bool, str, int, int]:
    if size < 32:
        return True, "WebP 檔案過小", 0, 0
    try:
        with path.open("rb") as f:
            hdr = f.read(30)
            if len(hdr) < 16 or hdr[:4] != b"RIFF" or hdr[8:12] != b"WEBP":
                return True, "WebP 檔頭損毀", 0, 0
            chunk = hdr[12:16]
            width, height = 0, 0
            if chunk == b"VP8X" and len(hdr) >= 30:
                width = 1 + int.from_bytes(hdr[24:27], "little")
                height = 1 + int.from_bytes(hdr[27:30], "little")
            elif chunk == b"VP8 " and len(hdr) >= 30:
                width = struct.unpack("<H", hdr[26:28])[0] & 0x3FFF
                height = struct.unpack("<H", hdr[28:30])[0] & 0x3FFF
            elif chunk == b"VP8L" and len(hdr) >= 25:
                bits = struct.unpack("<I", hdr[21:25])[0]
                width = (bits & 0x3FFF) + 1
                height = ((bits >> 14) & 0x3FFF) + 1
            return False, "", width, height
    except OSError as exc:
        return True, f"讀取錯誤：{exc}", 0, 0


def _inspect_bmp(path: Path, size: int) -> tuple[bool, str, int, int]:
    if size < 54:
        return True, "BMP 檔案過小", 0, 0
    try:
        with path.open("rb") as f:
            hdr = f.read(26)
            if len(hdr) < 26 or hdr[:2] != b"BM":
                return True, "BMP 檔頭損毀", 0, 0
            width, height = struct.unpack("<ii", hdr[18:26])
            return False, "", abs(width), abs(height)
    except OSError as exc:
        return True, f"讀取錯誤：{exc}", 0, 0


def _inspect_generic_magic(path: Path, size: int, ext: str) -> tuple[bool, str]:
    if size < 512:
        return True, "檔案過小（疑為損毀）"
    try:
        with path.open("rb") as f:
            hdr = f.read(32)
        if ext in {".heic", ".heif", ".mp4", ".mov", ".m4v", ".3gp"}:
            if b"ftyp" not in hdr and b"moov" not in hdr and b"mdat" not in hdr:
                return True, f"{ext} 檔頭不符"
        elif ext == ".avi":
            if hdr[:4] != b"RIFF":
                return True, "AVI 檔頭不符"
        elif ext in {".tif", ".tiff", ".cr2", ".nef", ".arw", ".dng"}:
            if hdr[:2] not in (b"II", b"MM"):
                return True, f"{ext} TIFF 檔頭不符"
        return False, ""
    except OSError as exc:
        return True, f"讀取錯誤：{exc}"


def _extract_filename_ym(name: str) -> tuple[str, str]:
    m = FILENAME_DATE_RE.search(name)
    if m:
        return _valid_ym(m.group(1), m.group(2))
    return "", ""


def inspect_media_file(path: Path) -> MediaInspection | None:
    ext = path.suffix.lower()
    if ext not in ALL_MEDIA_EXTS:
        return None
    try:
        st = path.stat()
    except OSError:
        return None

    size = st.st_size
    if ext in PHOTO_EXTS:
        kind = "photo"
    elif ext in RAW_EXTS:
        kind = "raw"
    else:
        kind = "video"

    info = MediaInspection(path=path, size=size, ext=ext, media_kind=kind)
    if size == 0:
        info.is_corrupted = True
        info.corrupt_reason = "0 位元組空檔"
        return info

    if ext in {".jpg", ".jpeg"}:
        corrupted, reason, w, h, y, ym, model = _inspect_jpeg(path, size)
        info.is_corrupted = corrupted
        info.corrupt_reason = reason
        info.width = w
        info.height = h
        info.exif_year = y
        info.exif_ym = ym
        info.camera_model = model
    elif ext == ".png":
        info.is_corrupted, info.corrupt_reason, info.width, info.height = _inspect_png(path, size)
    elif ext == ".gif":
        info.is_corrupted, info.corrupt_reason, info.width, info.height = _inspect_gif(path, size)
    elif ext == ".webp":
        info.is_corrupted, info.corrupt_reason, info.width, info.height = _inspect_webp(path, size)
    elif ext == ".bmp":
        info.is_corrupted, info.corrupt_reason, info.width, info.height = _inspect_bmp(path, size)
    else:
        info.is_corrupted, info.corrupt_reason = _inspect_generic_magic(path, size, ext)

    # 若沒有 EXIF 日期，嘗試從檔名（例如 IMG_20190512_102030.jpg）推測年月
    if not info.exif_year:
        fy, fym = _extract_filename_ym(path.stem)
        if fy:
            info.exif_year = fy
            info.exif_ym = fym

    return info


def compute_sha256(path: Path, chunk_size: int = 65536) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def is_thumbnail_candidate(
    info: MediaInspection,
    *,
    min_bytes: int = DEFAULT_MIN_THUMB_BYTES,
    min_edge: int = DEFAULT_MIN_THUMB_EDGE,
) -> tuple[bool, str]:
    """判斷是否為資料救援常見的極小縮圖或網頁殘留圖示。"""
    if info.media_kind != "photo":
        return False, ""
    if info.width > 0 and info.height > 0:
        if info.width <= min_edge and info.height <= min_edge:
            return True, f"極小解析度 ({info.width}x{info.height})"
        if min(info.width, info.height) < 160:
            return True, f"窄邊過小 ({info.width}x{info.height})"
    if info.size < min_bytes:
        # 若確定解析度 >= 600px（例如高壓縮白底文件 PNG）則保留為正常相片
        if max(info.width, info.height) >= 600:
            return False, ""
        return True, f"檔案極小 ({info.size // 1024} KB)"
    return False, ""


def classify_photo_feature_folder(info: MediaInspection) -> tuple[str, str]:
    """依 EXIF 拍攝日期或圖片解析度／比例特徵決定目標資料夾相對路徑。"""
    if info.media_kind == "video":
        if info.exif_year:
            return f"02_影片/{info.exif_year}", f"影片（{info.exif_year}）"
        return "02_影片/未知日期", "影片（無日期）"

    if info.media_kind == "raw":
        if info.exif_year:
            return f"03_RAW原始檔/{info.exif_year}", f"RAW 原始檔（{info.exif_year}）"
        return "03_RAW原始檔/未知日期", "RAW 原始檔"

    # 正常相片：優先依 EXIF / 檔名拍攝年份月份整理
    if info.exif_year and info.exif_ym:
        return f"01_相片_依年份/{info.exif_year}/{info.exif_ym}", f"拍攝日期 {info.exif_ym}"

    # 無日期相片：依畫面解析度、檔案格式與長寬比特徵自動分類
    w, h = info.width, info.height
    if w > 0 and h > 0:
        ratio = max(w, h) / max(1, min(w, h))
        long_edge = max(w, h)
        if info.ext == ".png" and ratio >= 1.65:
            return "01_相片_依特徵_無日期/手機截圖與長圖", f"PNG 截圖特徵 ({w}x{h})"
        if ratio >= 2.1:
            return "01_相片_依特徵_無日期/手機截圖與長圖", f"長條比例 ({w}x{h})"
        if long_edge >= 1200:
            if w > h * 1.05:
                return "01_相片_依特徵_無日期/橫向高畫質相片", f"橫向高畫質 ({w}x{h})"
            if h > w * 1.05:
                return "01_相片_依特徵_無日期/直向高畫質相片", f"直向高畫質 ({w}x{h})"
            return "01_相片_依特徵_無日期/方形高畫質相片", f"方形高畫質 ({w}x{h})"
        return "01_相片_依特徵_無日期/社群壓縮與中等畫質", f"中等解析度 ({w}x{h})"

    return "01_相片_依特徵_無日期/其他相片", "無日期一般相片"


def _filename_quality_score(info: MediaInspection) -> tuple[int, int, str]:
    """重複檔擇優保留分數：優先保留有 EXIF、非救援隨機檔名、檔名較有意義者。"""
    has_exif = 1 if info.exif_year else 0
    not_recovery = 0 if RECOVERY_NAME_RE.match(info.path.stem) else 1
    return (has_exif, not_recovery, -len(str(info.path)), str(info.path))


def _iter_media_files(source_dir: Path, exclude_dir: Path | None = None) -> Iterable[Path]:
    exclude_resolved = exclude_dir.resolve() if exclude_dir else None
    for root, dirs, files in os.walk(source_dir):
        root_path = Path(root)
        # 跳過 QNAP 系統縮圖、資源回收桶與目標輸出資料夾（防止遞迴）
        kept_dirs: list[str] = []
        for d in dirs:
            if d.lower() in SKIP_DIR_NAMES or d.startswith(".@"):
                continue
            cand = (root_path / d).resolve()
            if exclude_resolved is not None and (
                cand == exclude_resolved or exclude_resolved in cand.parents
            ):
                continue
            kept_dirs.append(d)
        dirs[:] = sorted(kept_dirs)
        for fname in sorted(files):
            if fname.startswith("._"):
                continue
            p = root_path / fname
            if p.suffix.lower() in ALL_MEDIA_EXTS:
                yield p


def _unique_dest_path(dest_dir: Path, filename: str) -> Path:
    candidate = dest_dir / filename
    if not candidate.exists():
        return candidate
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    idx = 1
    while True:
        alt = dest_dir / f"{stem}_{idx}{suffix}"
        if not alt.exists():
            return alt
        idx += 1


def _fmt_bytes(num_bytes: int) -> str:
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{num_bytes} B"


def run_organize(
    source_dir: Path,
    dest_dir: Path,
    *,
    apply: bool = False,
    mode: str = "move",
    min_thumb_bytes: int = DEFAULT_MIN_THUMB_BYTES,
    min_thumb_edge: int = DEFAULT_MIN_THUMB_EDGE,
    progress_every: int = 500,
) -> dict[str, int]:
    """掃描並（於 apply=True 時）整理救回來的相片。"""
    source_dir = source_dir.resolve()
    dest_dir = dest_dir.resolve()
    if not source_dir.is_dir():
        raise FileNotFoundError(f"找不到來源資料夾：{source_dir}")

    report_dir = dest_dir / "_整理報告與還原紀錄"
    report_dir.mkdir(parents=True, exist_ok=True)
    db_path = report_dir / "organizer_state.db"

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("DROP TABLE IF EXISTS files;")
    conn.execute(
        """
        CREATE TABLE files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            src_path TEXT NOT NULL,
            size INTEGER NOT NULL,
            ext TEXT NOT NULL,
            media_kind TEXT NOT NULL,
            is_corrupted INTEGER NOT NULL,
            corrupt_reason TEXT NOT NULL,
            width INTEGER NOT NULL,
            height INTEGER NOT NULL,
            exif_year TEXT NOT NULL,
            exif_ym TEXT NOT NULL,
            camera_model TEXT NOT NULL,
            is_thumb INTEGER NOT NULL,
            thumb_reason TEXT NOT NULL,
            sha256 TEXT NOT NULL DEFAULT '',
            is_duplicate INTEGER NOT NULL DEFAULT 0,
            category_rel TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute("CREATE INDEX idx_files_size ON files (size);")

    start_ts = time.time()
    scanned = 0
    print(f"🔍 [階段 1/3] 正在掃描來源資料夾：{source_dir}")
    batch: list[tuple] = []
    for path in _iter_media_files(source_dir, exclude_dir=dest_dir):
        info = inspect_media_file(path)
        if info is None:
            continue
        is_thumb, thumb_reason = (False, "")
        if not info.is_corrupted:
            is_thumb, thumb_reason = is_thumbnail_candidate(
                info, min_bytes=min_thumb_bytes, min_edge=min_thumb_edge
            )
        batch.append(
            (
                str(info.path),
                info.size,
                info.ext,
                info.media_kind,
                1 if info.is_corrupted else 0,
                info.corrupt_reason,
                info.width,
                info.height,
                info.exif_year,
                info.exif_ym,
                info.camera_model,
                1 if is_thumb else 0,
                thumb_reason,
            )
        )
        scanned += 1
        if len(batch) >= 500:
            conn.executemany(
                """
                INSERT INTO files (
                    src_path, size, ext, media_kind, is_corrupted, corrupt_reason,
                    width, height, exif_year, exif_ym, camera_model, is_thumb, thumb_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                batch,
            )
            conn.commit()
            batch.clear()
        if progress_every > 0 and scanned % progress_every == 0:
            print(f"   已掃描 {scanned:,} 個媒體檔案...")

    if batch:
        conn.executemany(
            """
            INSERT INTO files (
                src_path, size, ext, media_kind, is_corrupted, corrupt_reason,
                width, height, exif_year, exif_ym, camera_model, is_thumb, thumb_reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            batch,
        )
        conn.commit()
        batch.clear()

    print(f"✅ 掃描完成：共發現 {scanned:,} 個相片／影片檔案。")

    # 階段 2：只對「檔案大小相同且未損毀」的候選群組計算 SHA-256（極度節省 ARMv7 CPU！）
    print("🔎 [階段 2/3] 正在精準比對重複檔案（兩階段大小 + SHA-256）...")
    dup_sizes = [
        row[0]
        for row in conn.execute(
            "SELECT size FROM files WHERE is_corrupted = 0 AND size > 0 GROUP BY size HAVING COUNT(*) > 1"
        ).fetchall()
    ]
    hashed_count = 0
    dup_marked = 0
    for sz in dup_sizes:
        rows = conn.execute(
            """
            SELECT id, src_path, exif_year, is_thumb
            FROM files
            WHERE is_corrupted = 0 AND size = ?
            """,
            (sz,),
        ).fetchall()
        by_hash: dict[str, list[tuple[int, str, str, int]]] = {}
        for row in rows:
            fid, spath, ey, ith = row
            try:
                digest = compute_sha256(Path(spath))
            except OSError:
                continue
            hashed_count += 1
            conn.execute("UPDATE files SET sha256 = ? WHERE id = ?", (digest, fid))
            by_hash.setdefault(digest, []).append((fid, spath, ey, ith))

        for digest, group in by_hash.items():
            if len(group) <= 1:
                continue
            # 擇優保留 1 份，其餘標記為重複檔
            group.sort(
                key=lambda r: (
                    1 if r[2] else 0,
                    0 if RECOVERY_NAME_RE.match(Path(r[1]).stem) else 1,
                    -len(r[1]),
                    r[1],
                ),
                reverse=True,
            )
            for dup_row in group[1:]:
                conn.execute("UPDATE files SET is_duplicate = 1 WHERE id = ?", (dup_row[0],))
                dup_marked += 1
        conn.commit()

    print(f"✅ 重複比對完成：共雜湊驗證 {hashed_count:,} 檔，找出 {dup_marked:,} 個完全重複副本。")

    # 階段 3：分類與（可選）執行搬移／複製／硬連結
    stats: Counter[str] = Counter()
    folder_counts: Counter[str] = Counter()
    camera_counts: Counter[str] = Counter()
    total_bytes = 0
    reclaimable_bytes = 0

    manifest_path = report_dir / ("manifest.csv" if apply else "scan_preview.csv")
    action_label = {"move": "搬移", "copy": "複製", "hardlink": "硬連結"}.get(mode, mode)
    print(
        f"📂 [階段 3/3] {'開始整理檔案（模式：' + action_label + '）' if apply else '產生預覽統計報告（不更動任何原檔）'}..."
    )

    processed = 0
    with manifest_path.open("w", newline="", encoding="utf-8-sig") as mf:
        writer = csv.writer(mf)
        writer.writerow(
            [
                "action",
                "src_path",
                "dest_path",
                "category",
                "reason",
                "size_bytes",
                "width",
                "height",
                "exif_ym",
                "camera_model",
                "sha256",
            ]
        )

        cursor = conn.execute(
            """
            SELECT id, src_path, size, ext, media_kind, is_corrupted, corrupt_reason,
                   width, height, exif_year, exif_ym, camera_model, is_thumb, thumb_reason,
                   sha256, is_duplicate
            FROM files
            ORDER BY id ASC
            """
        )
        for row in cursor:
            (
                fid,
                src_str,
                size,
                ext,
                media_kind,
                is_corrupted,
                corrupt_reason,
                width,
                height,
                exif_year,
                exif_ym,
                camera_model,
                is_thumb,
                thumb_reason,
                sha256,
                is_duplicate,
            ) = row

            src_path = Path(src_str)
            total_bytes += size
            if camera_model:
                camera_counts[camera_model] += 1

            if is_corrupted:
                cat_rel = "93_損毀無法開啟"
                reason = corrupt_reason or "檔案損毀"
                stats["corrupted"] += 1
                reclaimable_bytes += size
            elif is_duplicate:
                cat_rel = "92_重複檔案"
                reason = "與主副本內容完全相同（SHA-256 一致）"
                stats["duplicates"] += 1
                reclaimable_bytes += size
            elif is_thumb:
                cat_rel = "91_極小縮圖_疑殘留檔"
                reason = thumb_reason
                stats["thumbnails"] += 1
                reclaimable_bytes += size
            else:
                tmp_info = MediaInspection(
                    path=src_path,
                    size=size,
                    ext=ext,
                    media_kind=media_kind,
                    width=width,
                    height=height,
                    exif_year=exif_year,
                    exif_ym=exif_ym,
                    camera_model=camera_model,
                )
                cat_rel, reason = classify_photo_feature_folder(tmp_info)
                stats[media_kind] += 1
                if media_kind == "photo":
                    if exif_year:
                        stats["photo_with_date"] += 1
                    else:
                        stats["photo_no_date"] += 1

            folder_counts[cat_rel] += 1
            target_dir = dest_dir / cat_rel
            dest_path_str = str(target_dir / src_path.name)

            if apply:
                target_dir.mkdir(parents=True, exist_ok=True)
                final_dest = _unique_dest_path(target_dir, src_path.name)
                dest_path_str = str(final_dest)
                try:
                    if mode == "move":
                        shutil.move(str(src_path), str(final_dest))
                    elif mode == "hardlink":
                        os.link(str(src_path), str(final_dest))
                    elif mode == "copy":
                        shutil.copy2(str(src_path), str(final_dest))
                    else:
                        raise ValueError(f"不支援的模式：{mode}")
                    stats["applied"] += 1
                except Exception as exc:
                    stats["errors"] += 1
                    writer.writerow(
                        [
                            f"error:{exc}",
                            src_str,
                            dest_path_str,
                            cat_rel,
                            reason,
                            size,
                            width,
                            height,
                            exif_ym,
                            camera_model,
                            sha256,
                        ]
                    )
                    continue

            writer.writerow(
                [
                    mode if apply else "preview",
                    src_str,
                    dest_path_str,
                    cat_rel,
                    reason,
                    size,
                    width,
                    height,
                    exif_ym,
                    camera_model,
                    sha256,
                ]
            )
            processed += 1
            if apply and progress_every > 0 and processed % progress_every == 0:
                print(f"   已整理 {processed:,} / {scanned:,} 檔...")

    conn.close()
    elapsed = time.time() - start_ts

    report_lines = [
        "================================================================",
        f"📸 資料救援相片整理報告（{'實際執行：' + action_label if apply else '僅掃描預覽，未更動原檔'}）",
        "================================================================",
        f"• 掃描時間：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}（耗時 {elapsed:.1f} 秒）",
        f"• 來源目錄：{source_dir}",
        f"• 輸出目錄：{dest_dir}",
        f"• 掃描總數：{scanned:,} 檔（總大小 {_fmt_bytes(total_bytes)}）",
        "",
        "【分類統計】",
        f"• ✅ 正常相片（有拍攝日期）：{stats['photo_with_date']:,} 張",
        f"• ✅ 正常相片（無日期，依畫面特徵分類）：{stats['photo_no_date']:,} 張",
        f"• 🎬 影片檔：{stats['video']:,} 支",
        f"• 📷 RAW 原始檔：{stats['raw']:,} 張",
        f"• 🪪 極小縮圖／殘留檔（91_極小縮圖）：{stats['thumbnails']:,} 張",
        f"• ♻️ 完全重複副本（92_重複檔案）：{stats['duplicates']:,} 檔",
        f"• ❌ 損毀無法開啟（93_損毀無法開啟）：{stats['corrupted']:,} 檔",
        f"• 💾 過濾雜質後可整理／待清理空間：約 {_fmt_bytes(reclaimable_bytes)}",
        "",
        "【資料夾分布（前 25 名）】",
    ]
    for folder, cnt in folder_counts.most_common(25):
        report_lines.append(f"  - {folder}: {cnt:,} 檔")

    if camera_counts:
        report_lines.append("")
        report_lines.append("【偵測到的相機／手機型號（前 10 名）】")
        for mdl, cnt in camera_counts.most_common(10):
            report_lines.append(f"  - {mdl}: {cnt:,} 張")

    report_lines.append("")
    report_lines.append(f"• 明細清單：{manifest_path}")
    if apply and mode == "move":
        report_lines.append(
            f"• ⏪ 一鍵還原指令：python3 photo_organizer.py --undo \"{manifest_path}\""
        )

    report_text = "\n".join(report_lines)
    summary_path = report_dir / "summary_report.txt"
    summary_path.write_text(report_text + "\n", encoding="utf-8")
    print("\n" + report_text)

    return {
        "total": scanned,
        "photo_with_date": stats["photo_with_date"],
        "photo_no_date": stats["photo_no_date"],
        "video": stats["video"],
        "raw": stats["raw"],
        "thumbnails": stats["thumbnails"],
        "duplicates": stats["duplicates"],
        "corrupted": stats["corrupted"],
        "applied": stats["applied"],
        "errors": stats["errors"],
    }


def run_undo(manifest_path: Path) -> tuple[int, int]:
    """依據 manifest.csv 將搬移過的檔案完整還原回原始路徑。"""
    if not manifest_path.exists():
        raise FileNotFoundError(f"找不到還原紀錄檔：{manifest_path}")

    restored = 0
    skipped = 0
    with manifest_path.open("r", newline="", encoding="utf-8-sig") as mf:
        rows = list(csv.DictReader(mf))

    for row in reversed(rows):
        if row.get("action") != "move":
            continue
        src = Path(row["src_path"])
        dest = Path(row["dest_path"])
        if not dest.exists():
            skipped += 1
            continue
        src.parent.mkdir(parents=True, exist_ok=True)
        if src.exists():
            skipped += 1
            continue
        shutil.move(str(dest), str(src))
        restored += 1

    print(f"⏪ 還原完成：已還原 {restored:,} 檔，略過 {skipped:,} 檔。")
    return restored, skipped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="QNAP TS-131P 資料救援相片自動特徵分類工具（零外部套件、支援萬張斷點與一鍵還原）"
    )
    parser.add_argument("--source", type=Path, help="救回來的雜亂相片來源資料夾")
    parser.add_argument("--dest", type=Path, help="整理後的輸出資料夾（不可與來源完全同名，建議放隔壁）")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="實際執行整理（未加此參數時預設只掃描產生預覽報告，不更動原檔）",
    )
    parser.add_argument(
        "--mode",
        choices=["move", "copy", "hardlink"],
        default="move",
        help="整理方式：move=原磁碟秒搬不佔空間(附還原檔)、hardlink=不佔空間雙邊保留、copy=複製保留原檔",
    )
    parser.add_argument(
        "--min-thumb-kb",
        type=int,
        default=30,
        help="小於此 KB 數且非大解析度者視為縮圖（預設 30 KB）",
    )
    parser.add_argument(
        "--min-thumb-px",
        type=int,
        default=300,
        help="長寬皆小於等於此像素者視為縮圖（預設 300 px）",
    )
    parser.add_argument("--undo", type=Path, help="指定 manifest.csv 將已搬移的檔案一鍵還原")

    args = parser.parse_args(argv)
    if args.undo:
        run_undo(args.undo)
        return 0

    if not args.source or not args.dest:
        parser.error("請指定 --source 與 --dest（或使用 --undo manifest.csv 還原）")

    run_organize(
        args.source,
        args.dest,
        apply=args.apply,
        mode=args.mode,
        min_thumb_bytes=max(1, args.min_thumb_kb) * 1024,
        min_thumb_edge=max(16, args.min_thumb_px),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
