"""FFmpeg 零轉碼截圖／錄影、Tapo 直連 ONVIF PTZ 控制與 Gemini Vision 行為判讀。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from app.config import BaseSettings, CameraEntry, resolve_tz

logger = logging.getLogger(__name__)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
MAX_TELEGRAM_VIDEO_BYTES = 49 * 1024 * 1024

PET_VISION_PROMPT = (
    "你是專業的居家寵物行為與健康狀態分析助手。你可能會收到 1 張或連續 3 張（間隔約 1.5 秒，依時間順序排列）的監視器截圖。\n"
    "【重要原則：只偵測目標寵物，絕對不要追蹤、回報或描述畫面中的人類！】\n"
    "請對比連續畫面中的位置、姿勢、耳朵、尾巴與周圍物品（飯碗、水盆、尿墊、門口、陽台欄杆、家具、地板水漬），精準判斷：\n"
    "1. has_pet / matched_pets：畫面中是否出現指定的目標寵物（若只有人、人臉、手腳、背影、家具、抱枕、陰影或光線變化，務必將 has_pet 設為 false 且 matched_pets 設為 []，絕不可把人誤判為寵物）。\n"
    "2. has_person：畫面中是否出現任何人類（包含人臉、身體、手、腳、背影或走動的人影），有則 true，沒有則 false。\n"
    "3. pet_is_moving：在連續畫面中，目標寵物本身是否有明顯移動、改變姿勢或正在活動？若變動只是人走動、開關門或光影變化，而目標寵物全程靜止／趴睡不動，請設為 false。\n"
    "4. 姿勢（posture）：從「趴睡、坐著、站立、走動、奔跑打鬧、低頭進食/喝水、抬腳尿尿、蹲姿尿尿、弓背大便」中選最貼近的一項。\n"
    "5. 情緒狀態（emotion）：從「放鬆、開心、警戒、焦慮、異常」中選一項。\n"
    "6. 行為標籤（behavior_tag）：從「eat(吃飯)、drink(喝水)、toilet(尿尿/大便/亂尿尿)、sleep(睡覺)、play(活動玩耍)、bark(吠叫哀鳴)、vomit(嘔吐不適)、lick_excess(過度舔咬/跛行)、danger(危險攀爬/咬電線/破壞)、normal(一般)」中選最貼近的一個英文標籤。\n"
    "7. 【狗狗尿尿與排便精準辨識指引】：\n"
    "   - 抬腳尿尿（公狗／記號尿）：單側後腿抬高對著牆角、門框、桌腳、椅腳、沙發腳、柱子、盆栽或尿盆尿尿，身體略側傾。\n"
    "   - 低蹲尿尿（母狗／幼犬）：後肢微彎下蹲、屁股降低但「懸空未貼地」、後腳微張、尾巴微抬（注意區分：一般坐著是屁股完全貼地且前腳挺直；蹲尿時重心偏後且常伴隨先低頭聞地板／繞圈）。\n"
    "   - 弓背大便：背部明顯圓拱、後腿深蹲、尾巴平舉。\n"
    "   - 檢查地面痕跡：同時留意狗狗身旁或剛離開的地板、地毯、家具腳旁是否出現反光水漬或潮濕尿痕。\n"
    "   - 定點 vs 亂尿區分：若在「尿布墊／便盆」上尿尿或大便，設 behavior_tag=\"toilet\"、is_anomaly=false（activity 寫「尿墊尿尿」或「尿墊大便」）；若在「非尿布墊區域」（地板、地毯、家具旁、牆角、桌腳、床上等）尿尿或發現新鮮地板尿漬，務必設 behavior_tag=\"toilet\"、is_anomaly=true、anomaly_severity=\"warning\"，activity 寫「疑似地板亂尿尿」或「抬腳亂尿尿」，並在 anomaly_reason 寫出位置提醒主人清理！\n"
    "8. 具體行為（activity）：2~8字，例如「尿墊尿尿、疑似地板亂尿尿、抬腳亂尿尿、正在大便、正在吃飯、喝水中、趴著睡覺、客廳走動、焦慮踱步、啃咬家具、疑似嘔吐」，不可提及人類。\n"
    "9. 異常警示（is_anomaly / anomaly_severity）：若出現亂尿尿（非尿布墊區尿尿）、疑似嘔吐/乾嘔、跛行、過度舔咬同一部位、咬電線/家具拆家、激烈打架、危險攀爬陽台/窗台或明顯焦慮抓門吠叫，請設 is_anomaly 為 true，填寫 anomaly_reason，並依嚴重度填 anomaly_severity（\"urgent\"=危險/嘔吐/啃電線/攀爬，\"warning\"=亂尿尿/拆家/焦慮/過度舔咬，\"none\"=無）。\n"
    "10. summary：一句35字內親切繁中描述，只描述寵物行為（若有尿尿請註明是在尿墊還是地板位置），完全不要提及或追蹤人類。\n"
    "請嚴格只回傳 JSON 格式，不要加上 markdown 程式碼區塊：\n"
    '{"has_pet": true或false, "has_person": false, "pet_is_moving": true, '
    '"matched_pets": ["出現的寵物名稱"], "pet_type": "寵物名稱(多隻用、分隔)", '
    '"posture": "姿勢", "emotion": "情緒", "behavior_tag": "normal", "activity": "2~8字行為", '
    '"is_anomaly": false, "anomaly_severity": "none", "anomaly_reason": "", "summary": "一句35字內親切繁中描述"}'
)

HUMAN_LABEL_KEYWORDS = {
    "人",
    "人類",
    "人物",
    "人影",
    "主人",
    "家人",
    "陌生人",
    "person",
    "human",
    "people",
    "man",
    "woman",
    "無",
    "none",
}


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
    has_person: bool = False
    pet_is_moving: bool = True
    behavior_tag: str = "normal"
    anomaly_severity: str = "none"


def evaluate_pet_only_filter(
    vision: VisionAnalysis | None,
    *,
    analyzer_enabled: bool,
    filter_pets_only: bool,
    ignore_when_person_present: bool,
    pet_profiles: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """嚴格判定是否為純寵物事件，避免誤報或追蹤人類（採 fail-closed 策略）。"""
    if not filter_pets_only:
        if vision is not None and ignore_when_person_present and vision.has_person:
            return False, "畫面中出現人類（已開啟有人入鏡略過）"
        return True, ""

    if not analyzer_enabled:
        return False, "尚未設定 Gemini API Key，為避免追蹤人類已略過未驗證動態"
    if vision is None:
        return False, "Gemini 分析失敗，為避免誤報人類已略過未驗證動態"
    if ignore_when_person_present and vision.has_person:
        return False, "畫面中出現人類（已開啟有人入鏡略過）"
    if not vision.has_pet:
        return False, f"未出現目標寵物（{vision.summary or '非寵物'}）"
    if pet_profiles:
        matched = [p for p in vision.matched_pets if p in pet_profiles]
        if not matched and vision.pet_type not in pet_profiles:
            return False, "未符合鎖定的目標寵物清單"
    if vision.has_person and not vision.pet_is_moving:
        return False, "變動由人類造成且寵物靜止未活動，已略過"
    return True, ""


def is_valid_jpeg(data: bytes | bytearray | None) -> bool:
    """驗證位元組為完整有效的 JPEG（具 SOI 0xFFD8 與 EOI 0xFFD9 標記，避免讀到半寫入畫面）。"""
    if not data or len(data) < 2048:
        return False
    return data[:2] == b"\xff\xd8" and data[-2:] == b"\xff\xd9"


async def terminate_ffmpeg_gracefully(
    proc: asyncio.subprocess.Process | None,
    term_timeout: float = 2.0,
) -> None:
    """先送 SIGTERM 讓 FFmpeg 送出 RTSP TEARDOWN 釋放 Tapo 連線槽位，逾時才 SIGKILL。"""
    if proc is None or proc.returncode is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        return
    except Exception:
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=term_timeout)
        return
    except Exception:
        pass
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            return
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.5)
        except Exception:
            pass


class TapoMediaClient:
    """透過系統內建 ffmpeg 直接抓取 Tapo 截圖與零轉碼 MP4 短片（極省 TS-131P CPU）。"""

    def __init__(
        self,
        settings: BaseSettings,
        ip_provider: Callable[[], str] | None = None,
        camera: CameraEntry | None = None,
    ) -> None:
        self.settings = settings
        self._ip_provider = ip_provider
        self.camera = camera
        self.tz = resolve_tz(settings.tz)
        self.clips_dir = Path(settings.clips_dir)
        self.clips_dir.mkdir(parents=True, exist_ok=True)

    @property
    def current_ip(self) -> str:
        if self.camera is not None and self.camera.ip.strip():
            return self.camera.ip.strip()
        if self._ip_provider is not None:
            val = self._ip_provider().strip()
            if val:
                return val
        return self.settings.tapo_ip

    @property
    def current_user(self) -> str:
        if self.camera is not None and self.camera.user.strip():
            return self.camera.user.strip()
        return self.settings.tapo_user

    @property
    def current_password(self) -> str:
        if self.camera is not None and self.camera.password.strip():
            return self.camera.password.strip()
        return self.settings.tapo_password

    @property
    def current_rtsp_port(self) -> int:
        if self.camera is not None and self.camera.rtsp_port:
            return self.camera.rtsp_port
        return self.settings.tapo_rtsp_port

    def rtsp_url(self, stream: str = "stream1") -> str:
        user = quote(self.current_user, safe="")
        pwd = quote(self.current_password, safe="")
        return f"rtsp://{user}:{pwd}@{self.current_ip}:{self.current_rtsp_port}/{stream}"

    async def check_rtsp_port(self, timeout: float = 3.0) -> tuple[bool, str]:
        """3 秒內快速檢查 Tapo RTSP 埠是否可連線，區分 IP 跳號／離線與串流忙碌。"""
        ip = self.current_ip
        port = self.current_rtsp_port
        cam_tag = f"【{self.camera.name}】" if self.camera is not None else ""
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(ip, port), timeout=timeout
            )
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except Exception:
                pass
            _ = reader
            return True, ""
        except Exception:
            return (
                False,
                f"無法連線至 {cam_tag}Tapo {ip}:{port}（攝影機離線或 IP 已變更，可用 /setip 新IP 立即修改）",
            )

    async def probe_rtsp_status(
        self, stream: str = "stream1", timeout: float = 2.5
    ) -> tuple[bool, str, int]:
        """快速 2.5 秒以單一連線執行 RTSP OPTIONS 探測，區分離線、非 RTSP 裝置與 453 連線滿；實際帳密驗證交由 FFmpeg 原生處理避免跨連線 nonce 誤判。

        回傳 (ok_to_proceed, error_message, rtsp_status_code)。
        """
        ip = self.current_ip
        port = self.current_rtsp_port
        cam_tag = f"【{self.camera.name}】" if self.camera is not None else ""
        uri = f"rtsp://{ip}:{port}/{stream}"

        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(ip, port), timeout=timeout
            )
            try:
                req = (
                    f"OPTIONS {uri} RTSP/1.0\r\n"
                    "CSeq: 1\r\n"
                    "User-Agent: LibVLC/3.0.20\r\n\r\n"
                ).encode("ascii")
                writer.write(req)
                await asyncio.wait_for(writer.drain(), timeout=timeout)
                buf = b""
                while b"\r\n\r\n" not in buf and len(buf) < 4096:
                    chunk = await asyncio.wait_for(reader.read(1024), timeout=timeout)
                    if not chunk:
                        break
                    buf += chunk
                text = buf.decode("utf-8", errors="replace")
                first_line = text.splitlines()[0].strip() if text.splitlines() else ""
                m = re.match(r"^RTSP/\d\.\d\s+(\d{3})", first_line)
                code = int(m.group(1)) if m else 0
            finally:
                writer.close()
                try:
                    await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
                except Exception:
                    pass
        except OSError:
            return (
                False,
                f"無法連線至 {cam_tag}Tapo {ip}:{port}（攝影機離線或 IP 已變更，可點 📷 攝影機 → 📡 按鍵修改 IP）",
                0,
            )
        except asyncio.TimeoutError:
            return (
                False,
                f"{cam_tag}{ip}:{port} 沒有 RTSP 回應（可能選到非攝影機 IP、Tapo App 開啟了「隱私模式」，或新 C200 尚未開啟「第三方相容性」／需重開機）",
                0,
            )
        except Exception as exc:
            return False, f"連線 {cam_tag}{ip}:{port} 失敗：{exc}", 0

        if code == 0:
            return (
                False,
                f"{cam_tag}{ip}:{port} 回應非 RTSP 格式（{first_line[:40] or '空回應'}），請確認此 IP 是否確實為 Tapo C200",
                0,
            )
        if code in {453, 503}:
            return (
                False,
                f"{cam_tag}{ip} Tapo RTSP 連線數已滿 ({code})，請先關閉手機 Tapo App 即時畫面或其他監控軟體",
                code,
            )
        if code == 404:
            return (
                False,
                f"{cam_tag}{ip} 找不到 {stream} (404)，請確認此 IP 是否確實為 Tapo 攝影機",
                404,
            )
        return True, "", code

    async def capture_snapshot(self, stream: str = "stream1", timeout: float = 12.0) -> bytes:
        url = self.rtsp_url(stream)
        ip = self.current_ip
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-threads",
            "1",
            "-user_agent",
            "LibVLC/3.0.20",
            "-rtsp_transport",
            "tcp",
            "-fflags",
            "nobuffer",
            "-flags",
            "low_delay",
            "-analyzeduration",
            "1000000",
            "-probesize",
            "1000000",
            "-i",
            url,
            "-frames:v",
            "1",
            "-q:v",
            "4",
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
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            await terminate_ffmpeg_gracefully(proc, term_timeout=1.5)
            err_tail = ""
            if proc.stderr is not None:
                try:
                    raw_err = await asyncio.wait_for(proc.stderr.read(), timeout=0.8)
                    err_tail = raw_err.decode("utf-8", errors="replace").strip()
                except Exception:
                    pass
            suffix = f"（{err_tail[:100]}）" if err_tail else "（可能 RTSP 連線數已滿、Wi-Fi 訊號不穩，或新 C200 需在 Tapo App 重開機一次）"
            raise RuntimeError(f"擷取 {ip} {stream} 畫面逾時{suffix}")

        if proc.returncode != 0 or not stdout:
            err = stderr.decode("utf-8", errors="replace").strip()
            if "401" in err or "Unauthorized" in err:
                raise RuntimeError(
                    f"{ip} Tapo 帳號密碼不符 (401)，請確認此台 Tapo App 的「攝影機帳號」與「第三方相容性」設定"
                )
            raise RuntimeError(f"FFmpeg 擷取 {ip} 截圖失敗：{err or '無畫面資料'}")
        if not is_valid_jpeg(stdout):
            raise RuntimeError(f"FFmpeg 擷取 {ip} {stream} 影像不完整（{len(stdout)} bytes）")
        return stdout

    async def capture_burst_frames(
        self,
        count: int = 3,
        interval_seconds: float = 1.5,
        stream: str = "stream1",
    ) -> list[bytes]:
        """以單一 RTSP 連線連續擷取多張畫面（預設 3 張、間隔 1.5 秒），供 VLM 精準判讀連續動作。"""
        url = self.rtsp_url(stream)
        fps_expr = f"1/{interval_seconds:g}"
        with tempfile.TemporaryDirectory(prefix="tapo_burst_") as tmp_dir:
            out_pattern = str(Path(tmp_dir) / "frame_%02d.jpg")
            cmd = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-threads",
                "1",
                "-user_agent",
                "LibVLC/3.0.20",
                "-rtsp_transport",
                "tcp",
                "-analyzeduration",
                "1000000",
                "-probesize",
                "1000000",
                "-i",
                url,
                "-an",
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
                    proc.communicate(), timeout=count * interval_seconds + 15.0
                )
            except asyncio.TimeoutError:
                await terminate_ffmpeg_gracefully(proc, term_timeout=1.5)
                raise RuntimeError("連續擷取 Tapo 多張畫面逾時")

            frames = [
                data
                for p in sorted(Path(tmp_dir).glob("frame_*.jpg"))
                if is_valid_jpeg(data := p.read_bytes())
            ]
            if not frames:
                err = stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"FFmpeg 連拍失敗：{err or '無畫面資料'}")
            return frames

    async def record_clip(
        self,
        duration_seconds: int = 12,
        stream: str = "stream1",
        *,
        allow_stream2_fallback: bool = True,
    ) -> Path:
        now = datetime.now(self.tz)
        day_dir = self.clips_dir / now.strftime("%Y-%m-%d")
        day_dir.mkdir(parents=True, exist_ok=True)
        cam_prefix = f"{self.camera.key}_" if self.camera is not None else ""
        out_path = day_dir / f"pet_{cam_prefix}{now.strftime('%H%M%S')}.mp4"

        def _build_cmd(target_stream: str, *, with_audio: bool) -> list[str]:
            cmd = [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-threads",
                "1",
                "-fflags",
                "+genpts",
                "-analyzeduration",
                "1000000",
                "-probesize",
                "1000000",
                "-user_agent",
                "LibVLC/3.0.20",
                "-rtsp_transport",
                "tcp",
                "-i",
                self.rtsp_url(target_stream),
                "-t",
                str(duration_seconds),
                "-c:v",
                "copy",
            ]
            if with_audio:
                cmd.extend(["-c:a", "aac", "-b:a", "64k"])
            else:
                cmd.append("-an")
            cmd.extend(["-movflags", "+faststart", str(out_path)])
            return cmd

        def _is_good_mp4(p: Path) -> bool:
            return p.exists() and p.stat().st_size >= 4096

        # 視訊直接 -c:v copy 零轉碼（幾乎不吃 TS-131P CPU），音訊轉 AAC 確保 iPhone 原生可播
        attempts: list[tuple[str, bool]] = [(stream, True), (stream, False)]
        if allow_stream2_fallback and stream != "stream2":
            attempts.append(("stream2", False))

        last_err = ""
        for target_stream, with_audio in attempts:
            try:
                out_path.unlink(missing_ok=True)
            except OSError:
                pass
            ok, err = await self._run_ffmpeg(
                _build_cmd(target_stream, with_audio=with_audio),
                timeout=duration_seconds + 20.0,
            )
            if ok and _is_good_mp4(out_path):
                self.cleanup_old_clips()
                return out_path
            last_err = err

        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise RuntimeError(f"FFmpeg 錄製 Tapo 短片失敗{f'（{last_err[:100]}）' if last_err else ''}")

    async def _run_ffmpeg(self, cmd: list[str], timeout: float) -> tuple[bool, str]:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            await terminate_ffmpeg_gracefully(proc, term_timeout=1.5)
            return False, "錄製逾時"
        if proc.returncode != 0:
            err_msg = stderr.decode("utf-8", errors="replace").strip()
            logger.warning("FFmpeg 錯誤：%s", err_msg)
            return False, err_msg
        return True, ""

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

    def __init__(
        self,
        settings: BaseSettings,
        ip_provider: Callable[[], str] | None = None,
        camera: CameraEntry | None = None,
    ) -> None:
        self.settings = settings
        self._ip_provider = ip_provider
        self.camera = camera

    @property
    def ptz_url(self) -> str:
        if self.camera is not None and self.camera.ip.strip():
            ip = self.camera.ip.strip()
            port = self.camera.onvif_port or self.settings.tapo_onvif_port
            return f"http://{ip}:{port}/onvif/service"
        ip = self._ip_provider().strip() if self._ip_provider is not None else ""
        if not ip:
            ip = self.settings.tapo_ip
        return f"http://{ip}:{self.settings.tapo_onvif_port}/onvif/service"

    def _wsse_header(self) -> str:
        user = (
            self.camera.user.strip()
            if self.camera is not None and self.camera.user.strip()
            else self.settings.tapo_user
        )
        pwd = (
            self.camera.password.strip()
            if self.camera is not None and self.camera.password.strip()
            else self.settings.tapo_password
        )
        nonce_raw = os.urandom(16)
        created = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        digest_raw = hashlib.sha1(
            nonce_raw + created.encode("utf-8") + pwd.encode("utf-8")
        ).digest()
        nonce_b64 = base64.b64encode(nonce_raw).decode("ascii")
        digest_b64 = base64.b64encode(digest_raw).decode("ascii")
        return f"""
        <s:Header>
          <Security s:mustUnderstand="1" xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">
            <UsernameToken>
              <Username>{user}</Username>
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


DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
SELECTABLE_GEMINI_MODELS: tuple[tuple[str, str], ...] = (
    ("gemini-2.5-flash-lite", "💰 最省錢（2.5 Flash-Lite｜約0.01元/次）"),
    ("gemini-3.5-flash-lite", "⚡ 平衡極速（3.5 Flash-Lite｜約0.04元/次）"),
    ("gemini-3.8-flash", "🎯 高階細膩（3.8 Flash｜約0.24元/次⚠️較貴）"),
    ("gemini-4-hydrogen", "🚀 最新世代（4 Hydrogen｜約0.24元/次⚠️較貴）"),
)
LEGACY_DEPRECATED_MODELS = {
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gemini-2.0-flash",
    "gemini-2.0-flash-exp",
    "gemini-1.5-flash",
    "gemini-1.5-pro",
}
# 備援順序優先低費率 Flash-Lite，避免逾時時誤切昂貴模型增加帳單
FALLBACK_GEMINI_MODELS = (
    "gemini-2.5-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
    "gemini-flash-latest",
)


def estimate_call_cost_ntd(model: str) -> float:
    """估算單次含圖辨識若使用付費層（Tier 1）的大約台幣成本（2027/1 官方費率）。"""
    m = model.strip().lower()
    if "2.5-flash-lite" in m:
        return 0.01
    if "3.5-flash-lite" in m or "3.1-flash-lite" in m or "flash-lite" in m:
        return 0.04
    if "3.8-flash" in m or "3.6-flash" in m or "hydrogen" in m:
        return 0.24
    return 0.06


class LiteGeminiAnalyzer:
    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_GEMINI_MODEL,
        *,
        daily_limit_check: Callable[[bool], tuple[bool, str]] | None = None,
        on_api_call: Callable[[], None] | None = None,
    ) -> None:
        self.api_key = api_key.strip()
        raw_model = model.strip() or DEFAULT_GEMINI_MODEL
        if raw_model in LEGACY_DEPRECATED_MODELS:
            logger.info("偵測到舊版受限模型 %s，自動升級為 %s。", raw_model, DEFAULT_GEMINI_MODEL)
            raw_model = DEFAULT_GEMINI_MODEL
        self.model = raw_model
        self.last_error: str = ""
        self.last_status_code: int = 0
        self._daily_limit_check = daily_limit_check
        self._on_api_call = on_api_call
        self._sem: asyncio.Semaphore | None = None
        self._sem_loop: asyncio.AbstractEventLoop | None = None
        self._dead_models: set[str] = set()
        self._discovered_models: list[str] | None = None
        self._model_429_until: dict[str, float] = {}
        self.quota_backoff_until: float = 0.0

    def _get_sem(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._sem is None or self._sem_loop is not loop:
            self._sem = asyncio.Semaphore(3)
            self._sem_loop = loop
        return self._sem

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def _candidate_models(self) -> list[str]:
        raw: list[str] = []
        for m in [self.model, *FALLBACK_GEMINI_MODELS, *(self._discovered_models or [])]:
            if m and m not in raw and m not in self._dead_models:
                raw.append(m)
        if not raw:
            raw = [self.model]
        now = time.time()
        ready = [m for m in raw if now >= self._model_429_until.get(m, 0.0)]
        cooled = [m for m in raw if now < self._model_429_until.get(m, 0.0)]
        # 若有未冷卻的模型，優先試它們；若全部都在 429 冷卻中，僅留 1 個探測模型避免浪費數十秒重複撞牆
        return ready if ready else cooled[:1]

    @staticmethod
    def build_content_parts(
        *,
        prompt: str,
        frame_list: list[bytes],
        pet_ref_images: dict[str, bytes] | None = None,
    ) -> list[dict[str, Any]]:
        """組裝 Gemini 多模態輸入；若有狗狗參考照，明確區隔「標準參考照」與「即時監視器畫面」避免誤報。"""
        parts: list[dict[str, Any]] = [{"text": prompt}]
        if pet_ref_images:
            parts.append(
                {
                    "text": (
                        "\n【以下是目標寵物的「標準參考照」（僅供外觀、臉部與毛色比對，絕非目前監視器畫面！）】\n"
                        "請務必注意：若下方「即時監視器畫面」中沒有看到狗狗，即使上方有參考照，has_pet 也必須為 false！"
                    )
                }
            )
            for pet_name, ref_bytes in pet_ref_images.items():
                parts.append({"text": f"參考照 — 這是「{pet_name}」："})
                parts.append(
                    {
                        "inline_data": {
                            "mime_type": "image/jpeg",
                            "data": base64.b64encode(ref_bytes).decode("ascii"),
                        }
                    }
                )
            parts.append(
                {
                    "text": (
                        "\n【以下才是現在的監視器即時畫面】\n"
                        "請只針對以下即時畫面判斷是否出現上述寵物、牠們的名字與目前行為："
                    )
                }
            )
        for img_bytes in frame_list:
            parts.append(
                {
                    "inline_data": {
                        "mime_type": "image/jpeg",
                        "data": base64.b64encode(img_bytes).decode("ascii"),
                    }
                }
            )
        return parts

    async def analyze(
        self,
        images: bytes | list[bytes],
        zone_hint: str = "",
        pet_profiles: dict[str, str] | None = None,
        pet_ref_images: dict[str, bytes] | None = None,
        is_background: bool = False,
        fast_mode: bool = False,
    ) -> VisionAnalysis | None:
        if not self.enabled:
            self.last_error = "尚未設定 Gemini API Key"
            return None
        if self._daily_limit_check is not None:
            allowed_budget, budget_reason = self._daily_limit_check(is_background)
            if not allowed_budget:
                self.last_status_code = 429
                self.last_error = budget_reason
                return None
        now_start = time.time()
        if is_background and now_start < self.quota_backoff_until:
            remain = int(max(1, self.quota_backoff_until - now_start))
            self.last_status_code = 429
            self.last_error = f"Gemini 免費額度冷卻中（約 {remain} 秒後自動恢復）"
            return None
        import httpx

        frame_list = [images] if isinstance(images, (bytes, bytearray)) else list(images)
        if not frame_list:
            self.last_error = "無可用影像畫面"
            return None

        prompt = PET_VISION_PROMPT
        if len(frame_list) > 1:
            prompt += (
                f"\n\n【多幀時間序列】以下附上連續 {len(frame_list)} 張即時畫面（由早到晚間隔約 1.5 秒），"
                "請對比前後張變化來區分「只是短暫路過」與「持續進行中的行為（進食/喝水/如廁/睡覺/焦慮踱步/拆家）」。"
            )
        if pet_profiles:
            target_lines = "\n".join(
                f"- {name}：{desc}" for name, desc in pet_profiles.items()
            )
            prompt += (
                "\n\n【鎖定辨識目標（僅針對以下寵物辨識並回報名稱）】\n"
                f"{target_lines}\n"
                "請根據毛色、臉型與參考照精準辨識是哪一隻（或兩隻都在畫面中），"
                "matched_pets 與 pet_type 必須直接使用上述清單中的名稱（不要用「白狗／黃狗」代稱），"
                "summary 描述中也請直接稱呼牠們的名字；若兩隻都出現，請同時列出並分別描述牠們的動作。"
            )
        if zone_hint:
            prompt += f"\n補充線索：偵測到變動的區域為「{zone_hint}」。"

        parts = self.build_content_parts(
            prompt=prompt,
            frame_list=frame_list,
            pet_ref_images=pet_ref_images,
        )

        # Gemini 3.6+ 棄用 temperature 等舊參數，保留 responseMimeType 即可相容全系列模型
        payload = {
            "contents": [{"parts": parts}],
            "generationConfig": {
                "responseMimeType": "application/json",
            },
        }

        self.last_error = ""
        self.last_status_code = 0
        read_timeout = 24.0 if fast_mode else 45.0
        timeout_cfg = httpx.Timeout(connect=10.0, read=read_timeout, write=20.0, pool=15.0)
        try:
            async with self._get_sem():
                async with httpx.AsyncClient(timeout=timeout_cfg) as client:
                    tried: set[str] = set()
                    candidates = self._candidate_models()
                    had_404_on_primary = False
                    had_429 = False
                    rate_limit_hits = 0
                    transient_attempts = 0
                    idx = 0
                    while idx < len(candidates):
                        candidate = candidates[idx]
                        idx += 1
                        if candidate in tried:
                            continue
                        tried.add(candidate)
                        url = f"{GEMINI_API_BASE}/{candidate}:generateContent"
                        try:
                            resp = await client.post(
                                url, params={"key": self.api_key}, json=payload
                            )
                        except httpx.TimeoutException as exc:
                            transient_attempts += 1
                            self.last_error = f"{type(exc).__name__} ({candidate})"
                            logger.warning(
                                "模型 %s 回應逾時（%s），自動切換備援模型重試...",
                                candidate,
                                type(exc).__name__,
                            )
                            if transient_attempts >= 2:
                                break
                            continue

                        self.last_status_code = resp.status_code
                        if resp.status_code == 404:
                            self._dead_models.add(candidate)
                            if candidate == self.model:
                                had_404_on_primary = True
                            detail = ""
                            try:
                                detail = str(
                                    resp.json().get("error", {}).get("message", "")
                                ).strip()
                            except Exception:
                                pass
                            self.last_error = f"Gemini HTTP 404 ({candidate}: {detail[:80]})"
                            logger.warning(
                                "模型 %s 回傳 404，已加入略過清單並嘗試下一個可用模型...",
                                candidate,
                            )
                            if idx == len(candidates) and self._discovered_models is None:
                                self._discovered_models = await self._discover_flash_models(client)
                                for extra in self._discovered_models:
                                    if extra not in tried and extra not in candidates and extra not in self._dead_models:
                                        candidates.append(extra)
                            continue

                        if resp.status_code == 429:
                            had_429 = True
                            rate_limit_hits += 1
                            # 各模型家族擁有獨立免費配額池：將滿額模型暫時冷卻 5 分鐘並輪替下一個模型
                            self._model_429_until[candidate] = time.time() + 300.0
                            self.last_error = (
                                "Gemini 免費額度暫滿 (HTTP 429)，建議人在家時點「🏠 在家靜音」省額度"
                            )
                            logger.warning(
                                "模型 %s 額度已滿 (HTTP 429)，冷卻 5 分鐘並自動輪替下一個可用模型...",
                                candidate,
                            )
                            if fast_mode and rate_limit_hits >= 3:
                                break
                            if idx == len(candidates) and self._discovered_models is None:
                                self._discovered_models = await self._discover_flash_models(client)
                                for extra in self._discovered_models:
                                    if extra not in tried and extra not in candidates and extra not in self._dead_models:
                                        candidates.append(extra)
                            continue

                        if resp.status_code in {500, 502, 503, 504}:
                            transient_attempts += 1
                            detail = ""
                            try:
                                detail = str(
                                    resp.json().get("error", {}).get("message", "")
                                ).strip()
                            except Exception:
                                pass
                            self.last_error = f"Gemini HTTP {resp.status_code}" + (
                                f"（{detail[:60]}）" if detail else ""
                            )
                            logger.warning(
                                "模型 %s 暫時忙碌（HTTP %s），自動改用備援模型...",
                                candidate,
                                resp.status_code,
                            )
                            if transient_attempts >= 2:
                                break
                            continue

                        resp.raise_for_status()
                        if self._on_api_call is not None:
                            try:
                                self._on_api_call()
                            except Exception:
                                pass
                        self._model_429_until.pop(candidate, None)
                        self.quota_backoff_until = 0.0
                        text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                        if candidate != self.model and had_404_on_primary:
                            logger.info("已自動切換為可用 Gemini 模型：%s", candidate)
                            self.model = candidate
                        allowed = set(pet_profiles.keys()) if pet_profiles else None
                        parsed = self.parse_response(text, allowed_pets=allowed)
                        if parsed is None:
                            self.last_error = "Gemini 回傳格式無法解析"
                        else:
                            self.last_error = ""
                        return parsed
            if had_429:
                # 所有可用模型皆已達 429 額度上限：暫停背景自動呼叫 5 分鐘避免持續耗損
                self.quota_backoff_until = time.time() + 300.0
                self.last_status_code = 429
            logger.warning("所有候選 Gemini 模型皆無法使用：%s", self.last_error)
            return None
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            self.last_status_code = code
            detail = ""
            try:
                err_obj = exc.response.json().get("error", {})
                detail = str(err_obj.get("message", "")).strip()
            except Exception:
                pass
            self.last_error = f"Gemini HTTP {code}" + (f"（{detail[:80]}）" if detail else "")
            logger.warning("Gemini 分析失敗（%s）", self.last_error)
            return None
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}"
            logger.warning("Gemini 分析失敗（若已開啟只測寵物模式將略過此動態，避免誤報人影）：%s", self.last_error)
            return None

    async def _discover_flash_models(self, client: Any) -> list[str]:
        """向 Gemini API 動態查詢此金鑰目前可用的 Flash 模型作為最終備援。"""
        try:
            resp = await client.get(GEMINI_API_BASE, params={"key": self.api_key})
            resp.raise_for_status()
            models = resp.json().get("models", [])
        except Exception:
            return []
        found: list[str] = []
        skip_tokens = ("tts", "audio", "image", "live", "embedding", "aqa", "robotics")
        for item in models:
            methods = item.get("supportedGenerationMethods") or []
            if "generateContent" not in methods:
                continue
            raw_name = str(item.get("name", "")).strip()
            short = raw_name.removeprefix("models/")
            low = short.lower()
            if "flash" not in low or short in LEGACY_DEPRECATED_MODELS:
                continue
            if any(tok in low for tok in skip_tokens):
                continue
            found.append(short)
        return sorted(found, reverse=True)

    @staticmethod
    def _match_allowed_pet(name: str, allowed_pets: set[str]) -> str | None:
        if name in allowed_pets:
            return name
        low = name.lower()
        for target in sorted(allowed_pets, key=len, reverse=True):
            t_low = target.lower()
            if t_low and (t_low in low or low in t_low):
                return target
        return None

    @staticmethod
    def parse_response(
        raw_text: str, *, allowed_pets: set[str] | None = None
    ) -> VisionAnalysis | None:
        cleaned = raw_text.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`")
            if cleaned.lower().startswith("json"):
                cleaned = cleaned[4:].strip()
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None

        raw_matched = data.get("matched_pets")
        matched_pets: list[str] = []
        if isinstance(raw_matched, list):
            for item in raw_matched:
                name = str(item).strip()
                if not name or name.lower() in HUMAN_LABEL_KEYWORDS:
                    continue
                if allowed_pets is not None:
                    mapped = LiteGeminiAnalyzer._match_allowed_pet(name, allowed_pets)
                    if mapped is None:
                        continue
                    name = mapped
                if name not in matched_pets:
                    matched_pets.append(name)

        has_person = bool(data.get("has_person", False))
        pet_is_moving = bool(data.get("pet_is_moving", True))
        has_pet = bool(data.get("has_pet", bool(matched_pets)))
        pet_type = str(data.get("pet_type", "")).strip()

        if pet_type.lower() in HUMAN_LABEL_KEYWORDS and not matched_pets:
            has_pet = False
            pet_type = "無"

        if allowed_pets is not None:
            if not matched_pets and has_pet and pet_type:
                for piece in pet_type.replace("，", ",").replace("、", ",").split(","):
                    part = piece.strip()
                    if not part or part.lower() in HUMAN_LABEL_KEYWORDS:
                        continue
                    mapped = LiteGeminiAnalyzer._match_allowed_pet(part, allowed_pets)
                    if mapped and mapped not in matched_pets:
                        matched_pets.append(mapped)
            if matched_pets:
                pet_type = "、".join(matched_pets)
            else:
                has_pet = False
                pet_type = "無"
        else:
            if matched_pets:
                pet_type = "、".join(matched_pets)
            elif not pet_type:
                pet_type = "寵物" if has_pet else "無"

        raw_tag = str(data.get("behavior_tag", "normal")).strip().lower() or "normal"
        raw_sev = str(data.get("anomaly_severity", "none")).strip().lower()
        is_anom = bool(data.get("is_anomaly", False))
        if raw_sev not in {"urgent", "warning", "none"}:
            raw_sev = "warning" if is_anom else "none"
        if is_anom and raw_sev == "none":
            raw_sev = "urgent" if raw_tag in {"vomit", "danger"} else "warning"

        return VisionAnalysis(
            has_pet=has_pet,
            pet_type=pet_type,
            activity=str(data.get("activity", "")).strip(),
            summary=str(data.get("summary", "")).strip(),
            matched_pets=matched_pets,
            posture=str(data.get("posture", "")).strip(),
            emotion=str(data.get("emotion", "")).strip(),
            is_anomaly=is_anom,
            anomaly_reason=str(data.get("anomaly_reason", "")).strip(),
            has_person=has_person,
            pet_is_moving=pet_is_moving,
            behavior_tag=raw_tag,
            anomaly_severity=raw_sev,
        )


RMS_LEVEL_RE = re.compile(r"lavfi\.astats\.Overall\.RMS_level=([-\d\.]+)")


def parse_ffmpeg_rms_db(line: str) -> float | None:
    """從 FFmpeg astats/ametadata 輸出解析音訊 RMS 分貝值（dBFS），無效或靜音回傳 None。"""
    m = RMS_LEVEL_RE.search(line)
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    if val != val or val < -120.0 or val > 10.0:  # NaN 或異常值
        return None
    return val


async def compress_jpeg_for_ai(data: bytes, max_width: int = 512) -> bytes:
    """若參考照較大且環境有 FFmpeg，低耗能壓縮至 <= max_width 寬以加快 Gemini 上傳並避免逾時。"""
    if len(data) <= 55_000:
        return data
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-threads",
            "1",
            "-i",
            "pipe:0",
            "-vf",
            f"scale='min({max_width},iw)':-2",
            "-q:v",
            "6",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(input=data), timeout=10.0)
        if proc.returncode == 0 and is_valid_jpeg(out) and len(out) < len(data):
            return out
    except Exception:
        await terminate_ffmpeg_gracefully(proc, term_timeout=1.0)
    return data


async def build_daily_highlight(
    clips_dir: Path,
    date_str: str,
    *,
    max_clips: int = 6,
    seg_seconds: int = 4,
) -> tuple[Path | None, int]:
    """將當日多支毛孩錄影自動剪輯拼接成一支低記憶體 15~25 秒精華短片（供 Telegram 播放）。"""
    day_dir = clips_dir / date_str
    if not day_dir.exists():
        return None, 0
    candidates = sorted(
        [
            p
            for p in day_dir.glob("*.mp4")
            if not p.name.startswith("highlight_") and p.stat().st_size >= 4096
        ]
    )
    if not candidates:
        return None, 0

    if len(candidates) > max_clips:
        step = (len(candidates) - 1) / max(1, max_clips - 1)
        picked = [candidates[round(i * step)] for i in range(max_clips)]
    else:
        picked = candidates

    out_path = day_dir / f"highlight_{date_str}.mp4"
    with tempfile.TemporaryDirectory(prefix="pet_hl_") as tmp:
        tmp_dir = Path(tmp)
        seg_files: list[Path] = []
        for idx, src in enumerate(picked):
            seg = tmp_dir / f"seg_{idx:02d}.mp4"
            # 優先零轉碼 -c:v copy（ARMv7 NAS 幾乎 0% CPU、1 秒完成），失敗才退回輕量轉碼
            cmd_copy = [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-threads",
                "1",
                "-i",
                str(src),
                "-t",
                str(seg_seconds),
                "-c:v",
                "copy",
                "-an",
                "-movflags",
                "+faststart",
                str(seg),
            ]
            ok_seg = False
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd_copy,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(proc.communicate(), timeout=15.0)
                if proc.returncode == 0 and seg.exists() and seg.stat().st_size >= 1024:
                    ok_seg = True
            except Exception:
                await terminate_ffmpeg_gracefully(proc, term_timeout=1.0)
            if not ok_seg:
                cmd_reencode = [
                    "ffmpeg",
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-threads",
                    "1",
                    "-i",
                    str(src),
                    "-t",
                    str(seg_seconds),
                    "-vf",
                    "scale='min(640,iw)':-2,fps=15",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-crf",
                    "30",
                    "-pix_fmt",
                    "yuv420p",
                    "-an",
                    str(seg),
                ]
                proc2 = None
                try:
                    proc2 = await asyncio.create_subprocess_exec(
                        *cmd_reencode,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await asyncio.wait_for(proc2.communicate(), timeout=45.0)
                    if proc2.returncode == 0 and seg.exists() and seg.stat().st_size >= 1024:
                        ok_seg = True
                except Exception:
                    await terminate_ffmpeg_gracefully(proc2, term_timeout=1.0)
            if ok_seg:
                seg_files.append(seg)

        if not seg_files:
            return None, 0

        if len(seg_files) == 1:
            out_path.write_bytes(seg_files[0].read_bytes())
            return out_path, 1

        list_file = tmp_dir / "concat.txt"
        list_file.write_text(
            "\n".join(f"file '{p.as_posix()}'" for p in seg_files) + "\n",
            encoding="utf-8",
        )
        cmd_concat = [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-threads",
            "1",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_file),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
        proc_c = None
        try:
            proc_c = await asyncio.create_subprocess_exec(
                *cmd_concat,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc_c.communicate(), timeout=30.0)
            if proc_c.returncode == 0 and out_path.exists() and out_path.stat().st_size >= 2048:
                return out_path, len(seg_files)
        except Exception:
            await terminate_ffmpeg_gracefully(proc_c, term_timeout=1.0)
    return None, 0


async def scan_lan_tapo_cameras(
    subnet_prefix: str,
    *,
    rtsp_port: int = 554,
    onvif_port: int = 2020,
    timeout: float = 0.65,
    concurrency: int = 64,
) -> list[tuple[str, bool]]:
    """極輕量非同步掃描區網 /24 內開放 RTSP(554) 的攝影機，並檢查 ONVIF(2020) 標註 Tapo 機型。

    回傳 [(ip, is_tapo_onvif), ...]，Tapo ONVIF 裝置排前面並依 IP 順序排列。
    """
    prefix = subnet_prefix.strip().rstrip(".")
    parts = prefix.split(".")
    if len(parts) != 3 or not all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
        return []

    sem = asyncio.Semaphore(max(1, concurrency))

    async def _probe_port(ip: str, port: int) -> bool:
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout=timeout)
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except Exception:
                pass
            return True
        except Exception:
            return False

    async def _probe_rtsp(ip: str, port: int) -> bool:
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout=timeout)
            try:
                req = (
                    f"OPTIONS rtsp://{ip}:{port}/stream1 RTSP/1.0\r\n"
                    "CSeq: 1\r\n"
                    "User-Agent: LibVLC/3.0.20\r\n\r\n"
                ).encode("ascii")
                writer.write(req)
                await asyncio.wait_for(writer.drain(), timeout=timeout)
                data = await asyncio.wait_for(reader.read(256), timeout=timeout)
                return data.startswith(b"RTSP/")
            finally:
                writer.close()
                try:
                    await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
                except Exception:
                    pass
        except Exception:
            return False

    async def _check_host(last_octet: int) -> tuple[str, bool] | None:
        ip = f"{prefix}.{last_octet}"
        async with sem:
            if not await _probe_rtsp(ip, rtsp_port):
                return None
            has_onvif = await _probe_port(ip, onvif_port)
            return (ip, has_onvif)

    results = await asyncio.gather(*(_check_host(i) for i in range(1, 255)))
    found = [r for r in results if r is not None]
    found.sort(key=lambda item: (not item[1], int(item[0].rsplit(".", 1)[1])))
    return found
