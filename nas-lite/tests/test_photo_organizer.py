"""資料救援相片整理工具（nas-lite/tools/photo_organizer.py）單元測試。"""

from __future__ import annotations

import struct
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import photo_organizer as po  # noqa: E402


def _build_exif_app1(date_str: str, model_str: str = "iPhone 12", little_endian: bool = True) -> bytes:
    """構造合法的最小 JPEG APP1 EXIF 區塊（含 IFD0 Model + ExifIFD DateTimeOriginal）。"""
    endian = "<" if little_endian else ">"
    bom = b"II" if little_endian else b"MM"

    model_bytes = model_str.encode("ascii") + b"\x00"
    date_bytes = date_str.encode("ascii") + b"\x00"

    # TIFF header (8) + IFD0 (2 + 2*12 + 4 = 30) -> ExifIFD at 38 (2 + 1*12 + 4 = 18) -> data at 56
    ifd0_offset = 8
    exif_ifd_offset = 8 + 2 + 2 * 12 + 4  # 38
    model_offset = exif_ifd_offset + 2 + 1 * 12 + 4  # 56
    date_offset = model_offset + len(model_bytes)

    header = bom + struct.pack(endian + "HI", 42, ifd0_offset)
    ifd0 = (
        struct.pack(endian + "H", 2)
        + struct.pack(endian + "HHII", 0x0110, 2, len(model_bytes), model_offset)
        + struct.pack(endian + "HHII", 0x8769, 4, 1, exif_ifd_offset)
        + struct.pack(endian + "I", 0)
    )
    exif_ifd = (
        struct.pack(endian + "H", 1)
        + struct.pack(endian + "HHII", 0x9003, 2, len(date_bytes), date_offset)
        + struct.pack(endian + "I", 0)
    )
    tiff = header + ifd0 + exif_ifd + model_bytes + date_bytes
    payload = b"Exif\x00\x00" + tiff
    return b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload


def _make_jpeg(
    width: int,
    height: int,
    *,
    pad_bytes: int = 40000,
    date_str: str | None = None,
    model_str: str = "Canon EOS",
    little_endian: bool = True,
    truncated: bool = False,
    seed: int = 1,
) -> bytes:
    parts = [b"\xff\xd8"]
    if date_str:
        parts.append(_build_exif_app1(date_str, model_str=model_str, little_endian=little_endian))
    # SOF0 標記段：precision(1) + height(2) + width(2) + components(1)
    sof_payload = struct.pack(">BHHB", 8, height, width, 3)
    parts.append(b"\xff\xc0" + struct.pack(">H", len(sof_payload) + 2) + sof_payload)
    # SOS + 假影像資料
    parts.append(b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00")
    parts.append(bytes([(seed + i) % 251 for i in range(pad_bytes)]))
    if not truncated:
        parts.append(b"\xff\xd9")
    return b"".join(parts)


def _make_png(width: int, height: int, *, pad_bytes: int = 40000, truncated: bool = False) -> bytes:
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    idat_body = b"\x01" * pad_bytes
    idat = struct.pack(">I", len(idat_body)) + b"IDAT" + idat_body + b"\x00\x00\x00\x00"
    iend = struct.pack(">I", 0) + b"IEND" + b"\x00\x00\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + ihdr + idat + (b"" if truncated else iend)


class TestPhotoOrganizer(unittest.TestCase):
    def test_scan_organize_dedup_thumbnails_corrupted_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "recovered_raw"
            dest = root / "organized_out"
            (src / "recup_dir.1").mkdir(parents=True)
            (src / "recup_dir.2").mkdir(parents=True)
            (src / "@Recycle").mkdir(parents=True)
            (src / ".@__thumb").mkdir(parents=True)

            # 1. 有 EXIF 拍攝日期的正常高畫質相片（以及一份完全相同的救援重複檔）
            exif_jpg = _make_jpeg(4000, 3000, date_str="2019:05:18 14:22:01", model_str="iPhone X", seed=11)
            p_good = src / "recup_dir.1" / "trip_beach.jpg"
            p_dup = src / "recup_dir.2" / "f9876543.jpg"
            p_good.write_bytes(exif_jpg)
            p_dup.write_bytes(exif_jpg)

            # 2. Big-Endian EXIF 正常相片
            p_be = src / "recup_dir.2" / "f111111.jpg"
            p_be.write_bytes(
                _make_jpeg(3000, 2000, date_str="2017:12:03 09:00:00", little_endian=False, seed=22)
            )

            # 3. 無 EXIF 的直向高畫質相片 + PNG 手機截圖
            p_portrait = src / "recup_dir.1" / "f222222.jpg"
            p_portrait.write_bytes(_make_jpeg(1080, 1920, seed=33))
            p_screen = src / "recup_dir.1" / "f333333.png"
            p_screen.write_bytes(_make_png(1170, 2532))

            # 4. 資料救援常見的極小 EXIF 縮圖（160x120, 8KB）
            p_thumb = src / "recup_dir.1" / "t000001.jpg"
            p_thumb.write_bytes(_make_jpeg(160, 120, pad_bytes=5000, seed=44))

            # 5. 截斷損毀的 JPEG + 0-byte 空檔
            p_corrupt = src / "recup_dir.2" / "f444444.jpg"
            p_corrupt.write_bytes(_make_jpeg(2000, 1500, truncated=True, seed=55))
            p_zero = src / "recup_dir.2" / "f555555.jpg"
            p_zero.write_bytes(b"")

            # 6. 影片檔（檔名帶日期）
            p_vid = src / "recup_dir.2" / "VID_20200815_120000.mp4"
            p_vid.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)

            # 7. QNAP 系統垃圾目錄中的檔案（必須被完全略過）
            (src / "@Recycle" / "ignored.jpg").write_bytes(exif_jpg)
            (src / ".@__thumb" / "s100_ignored.jpg").write_bytes(exif_jpg)

            # 先執行純掃描預覽：確認完全不動原檔
            preview_stats = po.run_organize(src, dest, apply=False, progress_every=0)
            self.assertEqual(preview_stats["total"], 9)
            self.assertEqual(preview_stats["photo_with_date"], 2)
            self.assertEqual(preview_stats["photo_no_date"], 2)
            self.assertEqual(preview_stats["video"], 1)
            self.assertEqual(preview_stats["thumbnails"], 1)
            self.assertEqual(preview_stats["duplicates"], 1)
            self.assertEqual(preview_stats["corrupted"], 2)
            self.assertTrue(p_good.exists() and p_dup.exists())

            # 實際執行整理（move 模式）
            apply_stats = po.run_organize(src, dest, apply=True, mode="move", progress_every=0)
            self.assertEqual(apply_stats["applied"], 9)
            self.assertEqual(apply_stats["errors"], 0)

            # 驗證主副本保留較佳檔名 trip_beach.jpg 於 2019-05，隨機檔名 f9876543.jpg 進 92_重複檔案
            self.assertTrue((dest / "01_相片_依年份" / "2019" / "2019-05" / "trip_beach.jpg").exists())
            self.assertTrue((dest / "92_重複檔案" / "f9876543.jpg").exists())
            self.assertTrue((dest / "01_相片_依年份" / "2017" / "2017-12" / "f111111.jpg").exists())
            self.assertTrue((dest / "01_相片_依特徵_無日期" / "直向高畫質相片" / "f222222.jpg").exists())
            self.assertTrue((dest / "01_相片_依特徵_無日期" / "手機截圖與長圖" / "f333333.png").exists())
            self.assertTrue((dest / "91_極小縮圖_疑殘留檔" / "t000001.jpg").exists())
            self.assertTrue((dest / "93_損毀無法開啟" / "f444444.jpg").exists())
            self.assertTrue((dest / "93_損毀無法開啟" / "f555555.jpg").exists())
            self.assertTrue((dest / "02_影片" / "2020" / "VID_20200815_120000.mp4").exists())
            # 確認 QNAP 系統目錄未被碰觸
            self.assertTrue((src / "@Recycle" / "ignored.jpg").exists())

            # 驗證一鍵還原（--undo）能將 9 個檔案全部無損歸位
            manifest = dest / "_整理報告與還原紀錄" / "manifest.csv"
            restored, skipped = po.run_undo(manifest)
            self.assertEqual(restored, 9)
            self.assertEqual(skipped, 0)
            for orig in [p_good, p_dup, p_be, p_portrait, p_screen, p_thumb, p_corrupt, p_zero, p_vid]:
                self.assertTrue(orig.exists(), f"還原失敗：{orig}")


if __name__ == "__main__":
    unittest.main()
