"""FFmpeg 零轉碼截圖／錄影、Tapo 直連 ONVIF PTZ 控制與 Gemini Vision 行為判讀。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.config import BaseSettings, resolve_tz

logger = logging.getLogger(__name__)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
MAX_TELEGRAM_VIDEO_BYTES = 49 * 1024 * 1024

PET_VISION_PROMPT = (
    "你是專業的居家狗狗行為與健康狀態分析助手。你可能會收到 1 張或連續 3 張（間隔約 1.5 秒，依時間順序排列）的監視器截圖。\n"
    "請對比連續畫面中的位置、姿勢、耳朵、尾巴與周圍物品（飯碗、水盆、尿墊、門口、家具），精準判斷：\n"
    "1. 畫面中是否出現指定的目標寵物（若只有人、家具、抱枕、陰影或光線變化，務必將 has_pet 設為 false 且 matched_pets 設為 []）。\n"
    "2. 姿勢（posture）：從「趴睡、坐著、站立、走動、奔跑打鬧、低頭進食/喝水、蹲姿如廁」中選最貼近的一項。\n"
    "3. 情緒狀態（emotion）：從「放鬆、開心、警戒、焦慮、異常」中選一項。\n"
    "4. 具體行為（activity）：2~8字，例如「正在吃飯、喝水中、上廁所、趴著睡覺、客廳走動、路過畫面、焦慮踱步、咬家具」。\n"
    "5. 異常警示（is_anomaly）：僅在出現咬家具拆家、激烈打架、疑似嘔吐/不適、危險攀爬或明顯焦慮踱步抓門時設為 true，並填寫簡短 anomaly_reason。\n"
    "請嚴格只回傳 JSON 格式，不要加上 markdown 程式碼區塊：\n"
    '{"has_pet": true或false, "matched_pets": ["出現的寵物名稱"], "pet_type": "寵物名稱(多隻用、分隔)", '
    '"posture": "姿勢", "emotion": "情緒", "activity": "2~8字行為", '
    '"is_anomaly": false, "anomaly_reason": "", "summary": "一句35字內親切繁中描述"}'
)


@dataclass(frozen=True)
class VisionAnalysis:
    has_pet: bool
    pet_type: str
    activity: str
    summary: str
    matched_pets: list[str] = ()  # type: ignore[assignment]
    posture: str = ""
    emotion: str = ""
    is_anomaly: bool = False
    anomaly_reason: str = ""


class TapoMediaClient:
    """透過系統內建 ffmpeg 直接抓取 Tapo 截圖與零轉碼 MP4 短片（極省 TS-131P CPU）。"""

    def __init__(self, settings: BaseSettings) -> None:
        self.settings = settings
        self.tz = resolve_tz(settings.tz)
        self.clips_dir = Path(settings.clips_dir)
        self.clips_dir.mkdir(parents=True, exist_ok=True)

    async def capture_snapshot(self, stream: str = "stream1") -> bytes:
        url = self.settings.rtsp_url(stream)
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-user_agent",
            "LibVLC/3.0.20",
            "-rtsp_transport",
            "tcp",
            "-i",
            url,
            "-frames:v",
            "1",
            "-q:v",
            "3",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "pipe:1",
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=20.0)
        except asyncio.TimeoutError:
            proc.kill()
            raise RuntimeError("擷取 Tapo 即時畫面逾時（請確認攝影機連線）")

        if proc.returncode != 0 or not stdout:
            err = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"FFmpeg 擷取截圖失敗：{err or '無畫面資料'}")
        return stdout

    async def capture_burst_frames(
        self,
        count: int = 3,
        interval_seconds: float = 1.5,
        stream: str = "stream1",
    ) -> list[bytes]:
        """以單一 RTSP 連線連續擷取多張畫面（預設 3 張、間隔 1.5 秒），供 VLM 精準判讀連續動作。"""
        url = self.settings.rtsp_url(stream)
        fps_expr = f"1/{interval_seconds:g}"
        with tempfile.TemporaryDirectory(prefix="tapo_burst_") as tmp_dir:
            out_pattern = str(Path(tmp_dir) / "frame_%02d.jpg")
            cmd = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-user_agent",
                "LibVLC/3.0.20",
                "-rtsp_transport",
                "tcp",
                "-i",
                url,
                "-vf",
                f"fps={fps_expr},scale='min(1024,iw)':-2",
                "-frames:v",
                str(max(1, count)),
                "-q:v",
                "4",
                out_pattern,
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, stderr = await asyncio.wait_for(
                    proc.communicate(), timeout=count * interval_seconds + 20.0
                )
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise RuntimeError("連續擷取 Tapo 多張畫面逾時")

            frames = [p.read_bytes() for p in sorted(Path(tmp_dir).glob("frame_*.jpg"))]
            if not frames:
                err = stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"FFmpeg 連拍失敗：{err or '無畫面資料'}")
            return frames

    async def record_clip(self, duration_seconds: int = 12, stream: str = "stream1") -> Path:
        now = datetime.now(self.tz)
        day_dir = self.clips_dir / now.strftime("%Y-%m-%d")
        day_dir.mkdir(parents=True, exist_ok=True)
        out_path = day_dir / f"pet_{now.strftime('%H%M%S')}.mp4"
        url = self.settings.rtsp_url(stream)

        # 視訊直接 -c:v copy 零轉碼（幾乎不吃 TS-131P CPU），音訊轉 AAC 確保 iPhone 原生可播
        cmd_with_audio = [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-user_agent",
            "LibVLC/3.0.20",
            "-rtsp_transport",
            "tcp",
            "-i",
            url,
            "-t",
            str(duration_seconds),
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
        ok = await self._run_ffmpeg(cmd_with_audio, timeout=duration_seconds + 25.0)
        if not ok or not out_path.exists() or out_path.stat().st_size < 1024:
            # 若攝影機音訊軌不相容，安全退回無聲零轉碼模式
            cmd_video_only = [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-user_agent",
                "LibVLC/3.0.20",
                "-rtsp_transport",
                "tcp",
                "-i",
                url,
                "-t",
                str(duration_seconds),
                "-c:v",
                "copy",
                "-an",
                "-movflags",
                "+faststart",
                str(out_path),
            ]
            ok2 = await self._run_ffmpeg(cmd_video_only, timeout=duration_seconds + 25.0)
            if not ok2 or not out_path.exists() or out_path.stat().st_size < 1024:
                raise RuntimeError("FFmpeg 錄製 Tapo 短片失敗")

        self.cleanup_old_clips()
        return out_path

    async def _run_ffmpeg(self, cmd: list[str], timeout: float) -> bool:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return False
        if proc.returncode != 0:
            logger.warning("FFmpeg 錯誤：%s", stderr.decode("utf-8", errors="replace").strip())
            return False
        return True

    def cleanup_old_clips(self) -> int:
        """自動清理超過保留天數的舊錄影，避免 1-bay QNAP TS-131P 硬碟空間爆滿。"""
        cutoff = time.time() - max(1, self.settings.retention_days) * 86400
        removed = 0
        for mp4 in self.clips_dir.rglob("*.mp4"):
            try:
                if mp4.stat().st_mtime < cutoff:
                    mp4.unlink()
                    removed += 1
            except OSError:
                pass
        return removed


class TapoOnvifPtzClient:
    """純 Python SOAP WS-Security 控制 Tapo ONVIF 雲台（免裝重型 onvif-zeep / lxml）。"""

    def __init__(self, settings: BaseSettings) -> None:
        self.settings = settings
        self.ptz_url = f"http://{settings.tapo_ip}:{settings.tapo_onvif_port}/onvif/service"

    def _wsse_header(self) -> str:
        nonce_raw = os.urandom(16)
        created = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        digest_raw = hashlib.sha1(
            nonce_raw + created.encode("utf-8") + self.settings.tapo_password.encode("utf-8")
        ).digest()
        nonce_b64 = base64.b64encode(nonce_raw).decode("ascii")
        digest_b64 = base64.b64encode(digest_raw).decode("ascii")
        return f"""
        <s:Header>
          <Security s:mustUnderstand="1" xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">
            <UsernameToken>
              <Username>{self.settings.tapo_user}</Username>
              <Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">{digest_b64}</Password>
              <Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">{nonce_b64}</Nonce>
              <Created xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">{created}</Created>
            </UsernameToken>
          </Security>
        </s:Header>
        """

    async def move_step(self, x: float, y: float, duration: float = 0.45) -> bool:
        move_body = f"""<?xml version="1.0" encoding="UTF-8"?>
        <s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
                    xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl"
                    xmlns:tt="http://www.onvif.org/ver10/schema">
          {self._wsse_header()}
          <s:Body>
            <tptz:ContinuousMove>
              <tptz:ProfileToken>profile_1</tptz:ProfileToken>
              <tptz:Velocity>
                <tt:PanTilt x="{x:.2f}" y="{y:.2f}"/>
              </tptz:Velocity>
            </tptz:ContinuousMove>
          </s:Body>
        </s:Envelope>"""

        stop_body = f"""<?xml version="1.0" encoding="UTF-8"?>
        <s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
                    xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">
          {self._wsse_header()}
          <s:Body>
            <tptz:Stop>
              <tptz:ProfileToken>profile_1</tptz:ProfileToken>
              <tptz:PanTilt>true</tptz:PanTilt>
              <tptz:Zoom>false</tptz:Zoom>
            </tptz:Stop>
          </s:Body>
        </s:Envelope>"""

        import httpx

        headers = {"Content-Type": "application/soap+xml; charset=utf-8"}
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                r1 = await client.post(self.ptz_url, content=move_body.encode("utf-8"), headers=headers)
                if r1.status_code >= 400:
                    logger.warning("Tapo ONVIF ContinuousMove 回應 %s", r1.status_code)
                    return False
                await asyncio.sleep(duration)
                await client.post(self.ptz_url, content=stop_body.encode("utf-8"), headers=headers)
                return True
        except Exception as exc:
            logger.warning("Tapo ONVIF PTZ 控制失敗：%s", exc)
            return False


class LiteGeminiAnalyzer:
    def __init__(self, api_key: str, model: str = "gemini-2.5-flash") -> None:
        self.api_key = api_key.strip()
        self.model = model.strip() or "gemini-2.5-flash"

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    async def analyze(
        self,
        images: bytes | list[bytes],
        zone_hint: str = "",
        pet_profiles: dict[str, str] | None = None,
    ) -> VisionAnalysis | None:
        if not self.enabled:
            return None
        import httpx

        frame_list = [images] if isinstance(images, (bytes, bytearray)) else list(images)
        if not frame_list:
            return None

        prompt = PET_VISION_PROMPT
        if len(frame_list) > 1:
            prompt += (
                f"\n\n【多幀時間序列】以下附上連續 {len(frame_list)} 張畫面（由早到晚間隔約 1.5 秒），"
                "請對比前後張變化來區分「只是短暫路過」與「持續進行中的行為（進食/喝水/如廁/睡覺/焦慮踱步/拆家）」。"
            )
        if pet_profiles:
            target_lines = "\n".join(
                f"- {name}：{desc}" for name, desc in pet_profiles.items()
            )
            prompt += (
                "\n\n【鎖定辨識目標（僅針對以下寵物辨識並回報名稱）】\n"
                f"{target_lines}\n"
                "請根據毛色與外觀精準辨識是哪一隻（或兩隻都在畫面中），"
                "matched_pets 只能填寫上述清單中的名稱；若兩隻都出現，請同時列出並分別描述牠們的動作。"
            )
        if zone_hint:
            prompt += f"\n補充線索：偵測到變動的區域為「{zone_hint}」。"

        parts: list[dict[str, Any]] = [{"text": prompt}]
        for img_bytes in frame_list:
            parts.append(
                {
                    "inline_data": {
                        "mime_type": "image/jpeg",
                        "data": base64.b64encode(img_bytes).decode("ascii"),
                    }
                }
            )

        payload = {
            "contents": [{"parts": parts}],
            "generationConfig": {
                "temperature": 0.2,
                "responseMimeType": "application/json",
            },
        }

        url = f"{GEMINI_API_BASE}/{self.model}:generateContent"
        try:
            async with httpx.AsyncClient(timeout=22.0) as client:
                resp = await client.post(url, params={"key": self.api_key}, json=payload)
                resp.raise_for_status()
                text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                return self.parse_response(text)
        except Exception as exc:
            logger.warning("Gemini 分析失敗（將退回純動態通知）：%s", exc)
            return None

    @staticmethod
    def parse_response(raw_text: str) -> VisionAnalysis | None:
        cleaned = raw_text.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`")
            if cleaned.lower().startswith("json"):
                cleaned = cleaned[4:].strip()
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError:
            return None
        raw_matched = data.get("matched_pets")
        matched_pets: list[str] = []
        if isinstance(raw_matched, list):
            matched_pets = [str(x).strip() for x in raw_matched if str(x).strip()]

        has_pet = bool(data.get("has_pet", bool(matched_pets)))
        pet_type = str(data.get("pet_type", "")).strip()
        if matched_pets:
            pet_type = "、".join(matched_pets)
        elif not pet_type:
            pet_type = "寵物" if has_pet else "無"

        return VisionAnalysis(
            has_pet=has_pet,
            pet_type=pet_type,
            activity=str(data.get("activity", "")).strip(),
            summary=str(data.get("summary", "")).strip(),
            matched_pets=matched_pets,
            posture=str(data.get("posture", "")).strip(),
            emotion=str(data.get("emotion", "")).strip(),
            is_anomaly=bool(data.get("is_anomaly", False)),
            anomaly_reason=str(data.get("anomaly_reason", "")).strip(),
        )
