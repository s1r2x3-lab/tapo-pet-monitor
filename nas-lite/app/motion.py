"""零 OpenCV / 零 NumPy 極輕量動態偵測引擎（專為 QNAP TS-131P ARMv7 1GB RAM 設計）。

透過 FFmpeg 以每秒 1 幀輸出 160x90 灰階原始像素（每幀僅 14.4 KB），
以純 Python bytes 比對全畫面或自訂矩形區域的像素變化率，CPU < 5%、記憶體 < 10 MB。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.config import ZoneRect

FRAME_WIDTH = 160
FRAME_HEIGHT = 90
FRAME_BYTES = FRAME_WIDTH * FRAME_HEIGHT
PIXEL_DIFF_CUTOFF = 24  # 單一像素灰階差超過 24 視為有變動（過濾攝影機夜視雜訊）


@dataclass(frozen=True)
class MotionMatch:
    triggered_zones: list[str]
    max_ratio: float


def compute_region_motion_ratio(
    prev_frame: bytes,
    curr_frame: bytes,
    *,
    width: int = FRAME_WIDTH,
    height: int = FRAME_HEIGHT,
    x1: float = 0.0,
    y1: float = 0.0,
    x2: float = 1.0,
    y2: float = 1.0,
    pixel_cutoff: int = PIXEL_DIFF_CUTOFF,
) -> float:
    """計算指定正規化矩形區域內變動像素佔比（0.0 ~ 1.0）。"""
    if len(prev_frame) != width * height or len(curr_frame) != width * height:
        return 0.0

    px1 = max(0, min(width - 1, int(x1 * width)))
    px2 = max(px1 + 1, min(width, int(x2 * width)))
    py1 = max(0, min(height - 1, int(y1 * height)))
    py2 = max(py1 + 1, min(height, int(y2 * height)))

    changed = 0
    total = (py2 - py1) * (px2 - px1)
    if total <= 0:
        return 0.0

    for row in range(py1, py2):
        row_start = row * width + px1
        row_end = row * width + px2
        p_slice = prev_frame[row_start:row_end]
        c_slice = curr_frame[row_start:row_end]
        for a, b in zip(p_slice, c_slice):
            if abs(a - b) > pixel_cutoff:
                changed += 1

    return changed / total


def evaluate_motion_with_ratio(
    prev_frame: bytes,
    curr_frame: bytes,
    *,
    threshold: float,
    zones: dict[str, ZoneRect],
    watch_zones: set[str],
) -> tuple[MotionMatch | None, float]:
    """判斷動態是否達標，並同時回傳當幀最大像素變動比（供系統診斷顯示）。"""
    if watch_zones:
        hit_zones: list[str] = []
        max_ratio = 0.0
        for key in sorted(watch_zones):
            zr = zones.get(key)
            if zr is None:
                continue
            ratio = compute_region_motion_ratio(
                prev_frame,
                curr_frame,
                x1=zr.x1,
                y1=zr.y1,
                x2=zr.x2,
                y2=zr.y2,
            )
            max_ratio = max(max_ratio, ratio)
            if ratio >= threshold:
                hit_zones.append(key)
        if hit_zones:
            return MotionMatch(triggered_zones=hit_zones, max_ratio=max_ratio), max_ratio
        return None, max_ratio

    # 全畫面模式：先看整體是否變動，若達標再順便標註有變動的子區域
    full_ratio = compute_region_motion_ratio(prev_frame, curr_frame)
    if full_ratio < threshold:
        return None, full_ratio

    active_zones: list[str] = []
    for key, zr in zones.items():
        r = compute_region_motion_ratio(
            prev_frame,
            curr_frame,
            x1=zr.x1,
            y1=zr.y1,
            x2=zr.x2,
            y2=zr.y2,
        )
        if r >= threshold:
            active_zones.append(key)

    return MotionMatch(triggered_zones=sorted(active_zones), max_ratio=full_ratio), full_ratio


def evaluate_motion(
    prev_frame: bytes,
    curr_frame: bytes,
    *,
    threshold: float,
    zones: dict[str, ZoneRect],
    watch_zones: set[str],
) -> MotionMatch | None:
    """判斷目前畫面是否在目標區域（或全畫面）達到動態觸發門檻。"""
    match, _ = evaluate_motion_with_ratio(
        prev_frame,
        curr_frame,
        threshold=threshold,
        zones=zones,
        watch_zones=watch_zones,
    )
    return match
