"""Frigate NVR 非同步 HTTP API 客戶端。"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)

# Telegram Bot API 單檔上傳上限為 50 MB，預留 1 MB 緩衝
MAX_TELEGRAM_VIDEO_BYTES = 49 * 1024 * 1024


class ClipTooLargeError(Exception):
    """短片超過 Telegram Bot 上傳限制。"""

    def __init__(self, size_bytes: int) -> None:
        self.size_bytes = size_bytes
        super().__init__(f"短片檔案過大（{size_bytes / (1024 * 1024):.1f} MB），超過 Telegram 50 MB 上限")


@dataclass(frozen=True)
class FrigateStatus:
    reachable: bool
    cameras: list[str]
    detectors: dict[str, float]
    error: str | None = None


class FrigateClient:
    def __init__(self, base_url: str, timeout: float = 20.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout, read=60.0),
            follow_redirects=True,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def get_live_snapshot(self, camera: str, height: int = 720, quality: int = 85) -> bytes:
        resp = await self._client.get(
            f"/api/{camera}/latest.jpg",
            params={"h": height, "quality": quality},
        )
        resp.raise_for_status()
        return resp.content

    async def get_event_snapshot(
        self,
        event_id: str,
        *,
        bbox: bool = True,
        timestamp: bool = True,
        quality: int = 85,
    ) -> bytes:
        resp = await self._client.get(
            f"/api/events/{event_id}/snapshot.jpg",
            params={
                "bbox": 1 if bbox else 0,
                "timestamp": 1 if timestamp else 0,
                "quality": quality,
            },
        )
        resp.raise_for_status()
        return resp.content

    async def get_event_clip(self, event_id: str) -> bytes:
        async with self._client.stream("GET", f"/api/events/{event_id}/clip.mp4") as resp:
            resp.raise_for_status()
            content_length = resp.headers.get("content-length")
            if content_length and int(content_length) > MAX_TELEGRAM_VIDEO_BYTES:
                raise ClipTooLargeError(int(content_length))

            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes(chunk_size=65536):
                total += len(chunk)
                if total > MAX_TELEGRAM_VIDEO_BYTES:
                    raise ClipTooLargeError(total)
                chunks.append(chunk)
            return b"".join(chunks)

    async def restart(self) -> None:
        resp = await self._client.post("/api/restart", timeout=10.0)
        resp.raise_for_status()

    async def get_status(self) -> FrigateStatus:
        try:
            resp = await self._client.get("/api/stats", timeout=8.0)
            resp.raise_for_status()
            data = resp.json()
            cameras = sorted(data.get("cameras", {}).keys())
            detectors: dict[str, float] = {}
            for name, info in data.get("detectors", {}).items():
                if isinstance(info, dict) and "inference_speed" in info:
                    detectors[name] = float(info["inference_speed"])
            return FrigateStatus(reachable=True, cameras=cameras, detectors=detectors)
        except Exception as exc:
            logger.warning("無法取得 Frigate 狀態：%s", exc)
            return FrigateStatus(reachable=False, cameras=[], detectors={}, error=str(exc))
