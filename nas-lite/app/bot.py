"""QNAP TS-131P 本機直跑版 Telegram 寵物監控機器人（全設定與更新在 Telegram 完成）。"""

from __future__ import annotations

import asyncio
import hashlib
import html
import io
import logging
import math
import os
import re
import tempfile
import time
from collections import Counter, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Coroutine

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from app.config import (
    DEFAULT_PET_PROFILES,
    LEGACY_PET_NAME_MAP,
    BaseSettings,
    CameraEntry,
    LiteConfigStore,
    ZoneRect,
    resolve_tz,
)
from app.media import (
    MAX_TELEGRAM_VIDEO_BYTES,
    SELECTABLE_GEMINI_MODELS,
    LiteGeminiAnalyzer,
    TapoMediaClient,
    TapoOnvifPtzClient,
    build_daily_highlight,
    compress_jpeg_for_ai,
    estimate_call_cost_ntd,
    evaluate_pet_only_filter,
    is_valid_jpeg,
    parse_ffmpeg_rms_db,
    scan_lan_tapo_cameras,
    terminate_ffmpeg_gracefully,
)
from app.motion import FRAME_BYTES, FRAME_HEIGHT, FRAME_WIDTH, evaluate_motion_with_ratio
from app.presence import PetPresenceTracker
from app.storage import LiteEventRecord, LiteEventStorage, classify_behavior_tag
from app.updater import LiteGitHubUpdater
try:
    from app.ghibli_art import get_ghibli_welcome_banner
except Exception:  # pragma: no cover
    def get_ghibli_welcome_banner() -> bytes:  # type: ignore[misc]
        return b""

logger = logging.getLogger(__name__)
HHMM_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
IPV4_PATTERN = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")
PRESET_CAMERA_NAMES: list[tuple[str, str]] = [
    ("🛏️", "房間"),
    ("🛋️", "客廳"),
    ("🍽️", "餐廳"),
    ("🌿", "陽台"),
    ("🚪", "玄關"),
    ("📚", "書房"),
    ("🐶", "狗窩"),
    ("🐾", "走道"),
]


def _is_valid_ipv4(ip: str) -> bool:
    if not IPV4_PATTERN.match(ip):
        return False
    return all(0 <= int(part) <= 255 for part in ip.split("."))


@dataclass
class _CameraRuntime:
    """單台 Tapo 攝影機的獨立執行狀態、統一 RTSP 連線仲裁鎖、即時影格快取與背景監控行程。"""

    entry: CameraEntry
    media: TapoMediaClient
    ptz: TapoOnvifPtzClient
    monitor_task: asyncio.Task[None] | None = None
    monitor_proc: asyncio.subprocess.Process | None = None
    monitor_resume_event: asyncio.Event = field(default_factory=asyncio.Event)
    rtsp_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    recording_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    stream_connected: bool = False
    frames_received: int = 0
    last_frame_ts: float = 0.0
    last_motion_ratio: float = 0.0
    peak_motion_ratio: float = 0.0
    last_alert_ts: float = 0.0
    last_check_ts: float = 0.0
    analyzing: bool = False
    last_event_summary: str = "尚無動態觸發"
    latest_jpeg: bytes = b""
    latest_jpeg_ts: float = 0.0
    recent_jpegs: deque[tuple[float, bytes]] = field(default_factory=lambda: deque(maxlen=4))
    live_jpeg_unsupported: bool = False
    audio_unsupported: bool = False
    last_audio_db: float = -90.0
    peak_audio_db: float = -90.0
    bark_start_ts: float = 0.0
    bark_last_loud_ts: float = 0.0
    last_bark_alert_ts: float = 0.0
    offline_alerted: bool = False
    next_motion_check_ts: float = 0.0
    empty_streak: int = 0
    consecutive_motion: int = 0

    def __post_init__(self) -> None:
        self.monitor_resume_event.set()


def _authorized_only(
    func: Callable[..., Coroutine[Any, Any, None]],
) -> Callable[..., Coroutine[Any, Any, None]]:
    @wraps(func)
    async def wrapper(
        self: "LitePetMonitorBot", update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        chat = update.effective_chat
        if chat is None or chat.id not in self.store.config.allowed_chat_ids:
            await self._handle_unauthorized_access(update)
            return
        await func(self, update, context)

    return wrapper


class LitePetMonitorBot:
    def __init__(self, settings: BaseSettings) -> None:
        self.settings = settings
        self.tz = resolve_tz(settings.tz)
        self.store = LiteConfigStore(settings)
        self.storage = LiteEventStorage(str(Path(settings.data_dir) / "lite_events.db"), settings.tz)
        self._cams: dict[str, _CameraRuntime] = {
            key: self._build_camera_runtime(entry)
            for key, entry in self.store.config.cameras.items()
        }
        self.analyzer = LiteGeminiAnalyzer(
            self.store.config.gemini_api_key,
            self.store.config.gemini_model or settings.gemini_model,
            daily_limit_check=self._check_daily_ai_budget,
            on_api_call=self._record_ai_api_call,
        )
        self.updater = LiteGitHubUpdater(
            repo=settings.github_repo,
            branch=settings.github_branch,
            token=settings.github_token,
            state_file=Path(settings.data_dir) / "update_state.json",
        )
        self.presence = PetPresenceTracker(
            list(self.store.config.pet_profiles.keys()),
            started_ts=time.time(),
        )
        self._seed_presence_from_today()
        self._app: Application | None = None
        self._daily_task: asyncio.Task[None] | None = None
        self._checkin_task: asyncio.Task[None] | None = None
        self._watchdog_task: asyncio.Task[None] | None = None
        self._ffmpeg_sem: asyncio.Semaphore | None = None
        self._ffmpeg_sem_loop: asyncio.AbstractEventLoop | None = None
        self._started_ts = time.time()
        self._muted_until = 0.0
        self._last_checkin_ts = time.time()
        self._ptz_scan_lock = asyncio.Lock()
        self._last_daily_sent = ""
        self._daily_limit_notified_date = ""
        self._ai_hour_key = ""
        self._ai_hour_count = 0
        self._ai_breakdown_date = ""
        self._ai_breakdown: Counter[str] = Counter()
        self._missing_key_warned = False
        self._ip_wizard: dict[int, dict[str, Any]] = {}
        self._pending_join_requests: dict[int, dict[str, Any]] = {}
        self._pet_refs_dir = Path(settings.data_dir) / "pet_refs"
        self._pending_pet_ref: dict[int, str] = {}
        self._pet_ref_cache: dict[str, bytes] = {}

        # 即時監控診斷總計（供 /status 顯示系統是否正常作動與略過原因）
        self._frames_received = 0
        self._last_frame_ts = 0.0
        self._last_motion_ratio = 0.0
        self._peak_motion_ratio = 0.0
        self._motion_triggers = 0
        self._pet_alerts_sent = 0
        self._bark_alerts_sent = 0
        self._skipped_count = 0
        self._last_event_summary = "尚無動態觸發"

    def _load_pet_ref_images(self) -> dict[str, bytes]:
        """載入已上傳的寵物參考照並快取於記憶體，供 Gemini Few-Shot 外觀比對。"""
        refs: dict[str, bytes] = {}
        for pet_name in self.cfg.pet_profiles.keys():
            fn = self.cfg.pet_ref_photos.get(pet_name, "").strip()
            if not fn:
                continue
            cached = self._pet_ref_cache.get(pet_name)
            if cached:
                refs[pet_name] = cached
                continue
            p = self._pet_refs_dir / fn
            if p.exists():
                try:
                    data = p.read_bytes()
                    if data:
                        self._pet_ref_cache[pet_name] = data
                        refs[pet_name] = data
                except Exception:
                    pass
        return refs

    def _save_pet_ref_bytes(self, pet_name: str, data: bytes) -> Path:
        self._pet_refs_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.md5(pet_name.encode("utf-8")).hexdigest()[:10]
        filename = f"ref_{digest}.jpg"
        target = self._pet_refs_dir / filename
        target.write_bytes(data)
        self.store.set_pet_ref_photo(pet_name, filename)
        self._pet_ref_cache[pet_name] = data
        return target

    def _clear_pet_ref_files(self, pet_name: str | None = None) -> None:
        removed_files = self.store.clear_pet_ref_photos(pet_name)
        if pet_name is None:
            self._pet_ref_cache.clear()
        else:
            self._pet_ref_cache.pop(pet_name, None)
        for fn in removed_files:
            try:
                (self._pet_refs_dir / fn).unlink(missing_ok=True)
            except Exception:
                pass

    def _today_str(self) -> str:
        return datetime.now(self.tz).strftime("%Y-%m-%d")

    def _bump_ai_breakdown(self, bucket: str) -> None:
        today = self._today_str()
        if self._ai_breakdown_date != today:
            self._ai_breakdown_date = today
            self._ai_breakdown.clear()
        self._ai_breakdown[bucket] += 1

    def _format_ai_breakdown(self) -> str:
        today = self._today_str()
        if self._ai_breakdown_date != today or not self._ai_breakdown:
            return ""
        labels = [
            ("pet", "🐶拍到狗"),
            ("person", "👤有人略過"),
            ("empty", "🌫️光影空畫面"),
            ("checkin", "⏱️定時巡檢"),
            ("bark", "🔊聲響"),
        ]
        parts = [f"{lbl} {self._ai_breakdown[k]}" for k, lbl in labels if self._ai_breakdown[k] > 0]
        return " ｜ ".join(parts)

    def _current_hourly_ai_cap(self, now_dt: datetime | None = None) -> tuple[int, int]:
        """計算目前這個小時的動態配速上限，確保每日總上限能均勻撐滿 24 小時不提早歸零。"""
        limit = int(self.cfg.daily_ai_limit)
        if limit <= 0:
            return 0, 0
        now = now_dt.astimezone(self.tz) if now_dt else datetime.now(self.tz)
        today = now.strftime("%Y-%m-%d")
        hour_key = now.strftime("%Y-%m-%d-%H")
        hour_used = self._ai_hour_count if self._ai_hour_key == hour_key else 0
        used_today = self.store.get_today_ai_usage(today)
        remaining_today = max(0, limit - used_today)
        start_of_hour_remaining = min(limit, remaining_today + hour_used)
        if start_of_hour_remaining <= 0:
            return hour_used, 0
        hours_left = max(1, 24 - now.hour)
        hour_cap = max(
            2,
            min(start_of_hour_remaining, math.ceil((start_of_hour_remaining / hours_left) * 1.25)),
        )
        return hour_used, hour_cap

    def _record_ai_api_call(self) -> None:
        now = datetime.now(self.tz)
        self.store.increment_ai_usage(now.strftime("%Y-%m-%d"))
        hour_key = now.strftime("%Y-%m-%d-%H")
        if self._ai_hour_key != hour_key:
            self._ai_hour_key = hour_key
            self._ai_hour_count = 0
        self._ai_hour_count += 1

    def _check_daily_ai_budget(
        self, is_background: bool, *, now_dt: datetime | None = None
    ) -> tuple[bool, str]:
        """每日防爆鎖＋每小時智能配速：背景自動監控均勻分配 24 小時額度，手動查詢不受影響。"""
        limit = int(self.cfg.daily_ai_limit)
        if not is_background or limit <= 0:
            return True, ""
        now = now_dt.astimezone(self.tz) if now_dt else datetime.now(self.tz)
        today = now.strftime("%Y-%m-%d")
        used = self.store.get_today_ai_usage(today)
        if used >= limit:
            if self._daily_limit_notified_date != today and self._app is not None:
                self._daily_limit_notified_date = today
                try:
                    asyncio.get_running_loop()
                    asyncio.create_task(self._notify_daily_budget_reached(used, limit))
                except RuntimeError:
                    pass
            return False, f"已達今日 AI 背景防爆上限（{used}/{limit} 次，手動查詢不受影響）"

        hour_used, hour_cap = self._current_hourly_ai_cap(now_dt=now)
        if hour_cap > 0 and hour_used >= hour_cap:
            return (
                False,
                f"本小時智能配速已達 {hour_used}/{hour_cap} 次（整點自動恢復，避免提早耗盡全天額度）",
            )
        return True, ""

    async def _notify_daily_budget_reached(self, used: int, limit: int) -> None:
        if self._app is None:
            return
        unit_cost = estimate_call_cost_ntd(self.analyzer.model)
        est_today = used * unit_cost
        breakdown = self._format_ai_breakdown()
        breakdown_line = f"• 今日消耗來源：{breakdown}\n" if breakdown else ""
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "💰 調整上限 / 一鍵省錢耐撐組",
                        callback_data="cfg:menu_budget",
                    )
                ]
            ]
        )
        msg = (
            f"🛡️ <b>今日 AI 背景防爆上限已觸發（{used} / {limit} 次）</b>\n"
            f"• 目前模型：<code>{html.escape(self.analyzer.model)}</code>（若綁付費今日預估約 NT${est_today:.1f}）\n"
            f"{breakdown_line}"
            "• <b>背景自動監控 AI</b> 已暫停至午夜 00:00 自動重置，保護額度與帳單不爆表。\n"
            "• 你仍可隨時點「🐾 寵物現況」、「📸 看即時畫面」或「🔍 找狗狗」手動查詢（不受影響）。"
        )
        for cid in list(self.cfg.allowed_chat_ids):
            try:
                await self._app.bot.send_message(
                    chat_id=cid,
                    text=msg,
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                )
            except Exception:
                pass

    def _render_budget_menu(self) -> tuple[str, InlineKeyboardMarkup]:
        today = self._today_str()
        used = self.store.get_today_ai_usage(today)
        limit = int(self.cfg.daily_ai_limit)
        cur_model = self.analyzer.model
        unit_cost = estimate_call_cost_ntd(cur_model)
        est_today = used * unit_cost
        if limit > 0:
            est_month_cap = limit * 30 * unit_cost
            hour_used, hour_cap = self._current_hourly_ai_cap()
            limit_line = f"<b>{limit} 次 / 天</b>（本小時配速 {hour_used}/{hour_cap} 次｜綁卡月封頂約 <b>NT${est_month_cap:.0f}</b>）"
        else:
            limit_line = "<b>♾️ 不設上限</b>（⚠️ 若綁付費請留意帳單）"

        cam_cnt = max(1, len(self._cams))
        checkin_min = int(self.cfg.checkin_interval_minutes)
        if checkin_min > 0:
            checkin_calls_day = int((1440 / checkin_min) * cam_cnt)
            checkin_note = f"每 <b>{checkin_min} 分鐘</b>（{cam_cnt} 台鏡頭每天純巡檢約 <b>{checkin_calls_day} 次</b>）"
        else:
            checkin_note = "⚪ 關閉（每天純巡檢 0 次，僅動態觸發才叫 AI）"

        breakdown = self._format_ai_breakdown()
        breakdown_line = f"• 今日消耗來源：{breakdown}\n" if breakdown else ""
        burst_note = "🎞️ 3連拍（耗約 2.5 倍額度）" if self.cfg.burst_analysis_enabled else "📸 單張（最省額度）"
        text = (
            "💰 <b>每日 AI 呼叫上限防爆鎖＋24H 智能配速</b>\n"
            f"• 目前模型：<code>{html.escape(cur_model)}</code>（付費約 NT${unit_cost:.2f}/次）\n"
            f"• 今日已呼叫：<b>{used} 次</b>（若綁付費今日預估約 NT${est_today:.1f}）\n"
            f"{breakdown_line}"
            f"• 每日上限／配速：{limit_line}\n"
            f"• 定時巡檢消耗：{checkin_note}\n"
            f"• 動態冷卻／靈敏度：<b>{self.cfg.cooldown_seconds} 秒</b> ／ <b>{self.cfg.motion_threshold * 100:.1f}%</b>（{burst_note}）\n\n"
            "🛡️ <b>24 小時智能配速已啟用</b>：系統會把剩餘額度自動平均分配到今天剩下的每小時，絕不再半天就燒光！\n"
            "點下方 <b>「一鍵省錢耐撐組」</b> 會自動設為：\n"
            "<code>2.5 Flash-Lite</code> ＋ <b>2小時巡檢</b>（整天僅 36 次）＋ <b>3分鐘冷卻</b> ＋ <b>4.5% 抗雜訊</b> ＋ <b>單張</b> ＋ <b>上限 200 次</b>！"
        )

        def _cap_btn(val: int, label: str) -> InlineKeyboardButton:
            return InlineKeyboardButton(
                f"{'✅ ' if limit == val else ''}{label}",
                callback_data=f"cfg:set_budget:{val}",
            )

        rows = [
            [
                InlineKeyboardButton(
                    "💰 一鍵省錢耐撐組（2.5 Lite＋2h巡檢＋3分冷卻）",
                    callback_data="cfg:preset_budget_safe",
                )
            ],
            [
                _cap_btn(100, "100 次/天"),
                _cap_btn(200, "200 次/天"),
                _cap_btn(300, "300 次/天"),
            ],
            [
                _cap_btn(500, "500 次/天"),
                _cap_btn(0, "♾️ 不設上限"),
            ],
            [
                InlineKeyboardButton("⏱️ 調整巡檢頻率", callback_data="cfg:menu_checkin"),
                InlineKeyboardButton("🤖 切換 AI 模型", callback_data="cfg:menu_model"),
            ],
            [
                InlineKeyboardButton("⬅️ 返回設定中心", callback_data="cfg:main"),
            ],
        ]
        return text, InlineKeyboardMarkup(rows)

    def _render_model_menu(self) -> tuple[str, InlineKeyboardMarkup]:
        cur = self.analyzer.model
        unit_cost = estimate_call_cost_ntd(cur)
        text = (
            "🤖 <b>選擇 Gemini AI 寵物辨識模型</b>\n"
            f"目前使用：<code>{html.escape(cur)}</code>（付費約 NT${unit_cost:.2f}/次）\n\n"
            "• <b>2.5 Flash-Lite（最省推薦）</b>：約 NT$0.01/次，日 200 次月費約 <b>NT$60</b>，適合 24H 長開\n"
            "• <b>3.5 Flash-Lite（均衡推薦）</b>：約 NT$0.04/次，日 200 次月費約 <b>NT$240</b>，辨識更穩\n"
            "• <b>3.8 Flash（⚠️ 較貴）</b>：約 NT$0.24/次，視覺最精準但不建議綁卡 24H 長開\n"
            "• <b>4 Hydrogen（⚠️ 較貴）</b>：約 NT$0.24/次，最新世代（若 Key 未開放自動備援）"
        )
        rows = [
            [
                InlineKeyboardButton(
                    f"{'✅ ' if m_id == cur else ''}{label}",
                    callback_data=f"cfg:set_model:{m_id}",
                )
            ]
            for m_id, label in SELECTABLE_GEMINI_MODELS
        ]
        rows.append(
            [
                InlineKeyboardButton("💰 設定每日防爆上限", callback_data="cfg:menu_budget"),
                InlineKeyboardButton("⬅️ 返回設定中心", callback_data="cfg:main"),
            ]
        )
        return text, InlineKeyboardMarkup(rows)

    def _render_pet_refs_menu(self) -> tuple[str, InlineKeyboardMarkup]:
        pet_names = list(self.cfg.pet_profiles.keys())
        loaded = self._load_pet_ref_images()
        lines = [
            f"🐶 <b>狗狗專屬參考照管理（已設定 {len(loaded)}/{len(pet_names)} 隻）</b>",
            "上傳 Natasha 與 Wanda 的清楚照片後，AI 每次判讀都會附上標準照比對，大幅提升辨識準確率！",
            "",
        ]
        rows: list[list[InlineKeyboardButton]] = []
        for idx, name in enumerate(pet_names):
            has_ref = name in loaded
            lines.append(f"• <b>{html.escape(name)}</b>：{'🟢 已設定參考照' if has_ref else '⬜ 尚未設定'}")
            rows.append(
                [
                    InlineKeyboardButton(
                        f"📸 {'更換' if has_ref else '上傳'}【{name}】參考照",
                        callback_data=f"petref:ask:{idx}",
                    )
                ]
            )
        if loaded:
            rows.append(
                [
                    InlineKeyboardButton("👁️ 查看參考照", callback_data="petref:view"),
                    InlineKeyboardButton("🗑️ 清除全部", callback_data="petref:clear"),
                ]
            )
        rows.append([InlineKeyboardButton("⬅️ 返回設定中心", callback_data="cfg:main")])
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    @_authorized_only
    async def handle_photo_upload(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message or not update.message.photo or not update.effective_chat:
            return
        chat_id = update.effective_chat.id
        pet_name = self._pending_pet_ref.pop(chat_id, "")
        if not pet_name and update.message.caption:
            cap = update.message.caption.strip().lower()
            for candidate in self.cfg.pet_profiles.keys():
                if candidate.lower() in cap:
                    pet_name = candidate
                    break
        if not pet_name:
            return

        # 挑選寬度 <= 640px 的精簡清晰版本，並自動壓縮以兼顧認狗準確度與極速 Gemini 上傳
        photos = update.message.photo
        chosen = photos[-1]
        for p in reversed(photos):
            if getattr(p, "width", 9999) <= 640:
                chosen = p
                break

        try:
            tg_file = await chosen.get_file()
            raw_bytes = bytes(await tg_file.download_as_bytearray())
            if not raw_bytes:
                raise RuntimeError("下載照片內容為空")
            raw_bytes = await compress_jpeg_for_ai(raw_bytes, max_width=512)
            self._save_pet_ref_bytes(pet_name, raw_bytes)
        except Exception as exc:
            await update.message.reply_text(
                f"❌ 儲存【{html.escape(pet_name)}】參考照失敗：<code>{html.escape(str(exc))}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        text, kb = self._render_pet_refs_menu()
        await update.message.reply_text(
            f"✅ 已永久儲存 <b>【{html.escape(pet_name)}】</b> 專屬參考照（{max(1, len(raw_bytes) // 1024)} KB）！之後每次 AI 辨識都會自動比對。\n\n{text}",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )

    def _render_danger_menu(self) -> tuple[str, InlineKeyboardMarkup]:
        c = self.cfg
        lines = [
            "⚠️ <b>危險電子圍籬設定（陽台／禁區高優先級警戒）</b>",
            "被標記為危險圍籬的鏡頭或區域，一旦偵測到狗狗進入：",
            "• 🚨 <b>無視「在家模式」與「靜音」</b>立即發出高優先級警報＋自動錄影",
            "• ⏱️ 冷卻時間自動縮短至最多 30 秒，防止危險動作漏拍",
            "",
            "<b>📷 危險警戒鏡頭（點擊開關）：</b>",
        ]
        rows: list[list[InlineKeyboardButton]] = []
        for cam in self._cams.values():
            on = cam.entry.key in c.danger_cameras
            lines.append(f"• {html.escape(cam.entry.name)}：{'🚨 警戒中' if on else '⬜ 一般'}")
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{'🚨 警戒中：' if on else '⬜ 設為危險圍籬：'}{cam.entry.name}",
                        callback_data=f"danger:cam:{cam.entry.key}",
                    )
                ]
            )
        if c.zones:
            lines.append("")
            lines.append("<b>📍 危險警戒區域（點擊開關）：</b>")
            z_row: list[InlineKeyboardButton] = []
            for zk, zv in c.zones.items():
                on = zk in c.danger_zones
                z_row.append(
                    InlineKeyboardButton(
                        f"{'🚨 ' if on else '⬜ '}{zv.name}",
                        callback_data=f"danger:zone:{zk}",
                    )
                )
                if len(z_row) == 2:
                    rows.append(z_row)
                    z_row = []
            if z_row:
                rows.append(z_row)
        rows.append([InlineKeyboardButton("⬅️ 返回設定中心", callback_data="cfg:main")])
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    def _render_bark_menu(self) -> tuple[str, InlineKeyboardMarkup]:
        c = self.cfg
        db_label = (
            "靈敏（-28 dB）"
            if c.bark_db_threshold <= -26.0
            else ("嚴格（-16 dB）" if c.bark_db_threshold >= -18.0 else "標準（-22 dB）")
        )
        cam_audio_lines = []
        for cam in self._cams.values():
            if cam.audio_unsupported:
                cam_audio_lines.append(f"• {html.escape(cam.entry.name)}：⚪ 無音軌（純影像監控）")
            else:
                cam_audio_lines.append(
                    f"• {html.escape(cam.entry.name)}：即時 <code>{cam.last_audio_db:.1f} dB</code>（峰值 {cam.peak_audio_db:.1f} dB）"
                )
        text = (
            "🔊 <b>吠叫／哀鳴聲響偵測（Tapo 麥克風單連線整合）</b>\n"
            "利用既有 RTSP 串流同步監測音量，不額外佔用 Tapo 連線槽位。\n"
            "連續大聲吠叫／哀鳴超過設定秒數時，自動截圖＋錄製含音訊短片＋AI 判讀原因！\n\n"
            f"• 狀態：{'🟢 開啟' if c.bark_detect_enabled else '⚪ 關閉'}\n"
            f"• 音量靈敏度：<b>{db_label}</b>\n"
            f"• 持續秒數門檻：<b>{c.bark_sustained_seconds} 秒</b>（避免單聲雜音誤報）\n"
            f"• 累計吠叫警示：<b>{self._bark_alerts_sent} 次</b>\n\n"
            "<b>🎙️ 各鏡頭目前音量：</b>\n" + "\n".join(cam_audio_lines)
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        f"🔊 吠叫偵測：{'🟢 開啟中（點此關閉）' if c.bark_detect_enabled else '⚪ 已關閉（點此開啟）'}",
                        callback_data="cfg:toggle_bark",
                    )
                ],
                [
                    InlineKeyboardButton("靈敏 -28dB", callback_data="bark:db:-28"),
                    InlineKeyboardButton("標準 -22dB", callback_data="bark:db:-22"),
                    InlineKeyboardButton("嚴格 -16dB", callback_data="bark:db:-16"),
                ],
                [
                    InlineKeyboardButton("持續 5 秒", callback_data="bark:sec:5"),
                    InlineKeyboardButton("持續 8 秒", callback_data="bark:sec:8"),
                    InlineKeyboardButton("持續 12 秒", callback_data="bark:sec:12"),
                ],
                [InlineKeyboardButton("⬅️ 返回設定中心", callback_data="cfg:main")],
            ]
        )
        return text, kb

    def _render_health_report_html(self, now: datetime | None = None) -> tuple[str, InlineKeyboardMarkup]:
        cur = now.astimezone(self.tz) if now else datetime.now(self.tz)
        pet_names = list(self.cfg.pet_profiles.keys())
        summary = self.storage.compute_health_summary(pet_names, now=cur, days=7)
        per_pet = summary["per_pet"]  # type: ignore[assignment]
        warnings = summary["warnings"]  # type: ignore[assignment]
        anomalies = summary["anomaly_records"]  # type: ignore[assignment]
        baseline_days = int(summary["baseline_days"])  # type: ignore[arg-type]

        lines = [
            f"🩺 <b>毛孩 7 天獸醫健康趨勢摘要（{cur.strftime('%Y-%m-%d')}）</b>",
            f"基準線統計天數：過去 <b>{baseline_days}</b> 天（累計 {summary['total_events']} 筆事件）",
            "",
        ]
        if warnings:
            lines.append("<b>⚠️ 獸醫級基準線異常提醒：</b>")
            for w in warnings:
                lines.append(f"• {w}")
            lines.append("")
        else:
            lines.append("✅ <b>今日飲食、飲水、如廁與行為基準線皆無明顯異常</b>")
            lines.append("")

        for p_name, data in per_pet.items():  # type: ignore[union-attr]
            t = data["today"]
            avg = data["avg_7d"]
            lines.append(f"🐶 <b>{html.escape(str(p_name))}</b>（今日 vs 7日日均）：")
            lines.append(
                f"  • 🍚 進食：<b>{t['eat']}</b> 次（均 {avg['eat']}）　💧 飲水：<b>{t['drink']}</b> 次（均 {avg['drink']}）"
            )
            lines.append(
                f"  • 🧻 如廁：<b>{t['toilet']}</b> 次（均 {avg['toilet']}）　🔊 吠叫：<b>{t['bark']}</b> 次（均 {avg['bark']}）"
            )
            lines.append(
                f"  • 😴 休息：<b>{t['sleep']}</b> 次　🏃 活動：<b>{t['play']}</b> 次　🚨 異常：<b>{t['anomaly']}</b> 次"
            )

        if anomalies:
            lines.append("")
            lines.append("<b>📋 近 7 天異常事件（看診時可直接給獸醫參考）：</b>")
            for ev in anomalies[:6]:
                ts_str = datetime.fromtimestamp(ev.timestamp, tz=self.tz).strftime("%m/%d %H:%M")
                norm_name = self._normalize_pet_display(ev.pet_type)
                reason = ev.anomaly_reason or ev.activity or ev.summary
                lines.append(
                    f"• {ts_str} <b>{html.escape(norm_name)}</b>：{html.escape(reason[:48])}"
                )

        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🎬 產生今日精華短片", callback_data="highlight:now"),
                    InlineKeyboardButton("🐾 立即查毛孩現況", callback_data="pet:status_now"),
                ],
                [InlineKeyboardButton("⚙️ 設定中心", callback_data="cfg:main")],
            ]
        )
        return "\n".join(lines), kb

    async def _send_daily_highlight(
        self,
        chat_id: int | None = None,
        *,
        date_str: str | None = None,
        notify_empty: bool = True,
    ) -> bool:
        if self._app is None:
            return False
        cur = datetime.now(self.tz)
        d_str = date_str or cur.strftime("%Y-%m-%d")
        recipients = [chat_id] if chat_id is not None else list(self.cfg.allowed_chat_ids)
        hl_path, clip_count = await build_daily_highlight(
            Path(self.settings.clips_dir), d_str, max_clips=6, seg_seconds=4
        )
        if hl_path is None or not hl_path.exists():
            if notify_empty:
                for cid in recipients:
                    try:
                        await self._app.bot.send_message(
                            chat_id=cid,
                            text=f"🎬 今日（{d_str}）尚無已存的毛孩短片可剪輯，待系統錄到新片段後再試！",
                        )
                    except Exception:
                        pass
            return False

        caption = (
            f"🎬 <b>今日毛孩精華縮時短片（{d_str}）</b>\n"
            f"精選今日 <b>{clip_count}</b> 段精彩瞬間自動剪輯完成 🐾"
        )
        await self._send_video_safe(
            recipients=recipients,
            video_path=hl_path,
            caption=caption,
        )
        return True

    def _default_subnet_prefix(self) -> str:
        ip = self._active_tapo_ip()
        parts = ip.split(".")
        if len(parts) == 4 and all(p.isdigit() for p in parts[:3]):
            return ".".join(parts[:3]) + "."
        return "192.168.0."

    def _build_camera_runtime(self, entry: CameraEntry) -> _CameraRuntime:
        return _CameraRuntime(
            entry=entry,
            media=TapoMediaClient(self.settings, camera=entry),
            ptz=TapoOnvifPtzClient(self.settings, camera=entry),
        )

    def _primary_cam(self) -> _CameraRuntime:
        if "cam1" in self._cams:
            return self._cams["cam1"]
        return next(iter(self._cams.values()))

    def _get_cam(self, query_or_key: str | None = None) -> _CameraRuntime | None:
        if not query_or_key:
            return self._primary_cam()
        q = query_or_key.strip().lower()
        if q in self._cams:
            return self._cams[q]
        for cam in self._cams.values():
            if cam.entry.name.strip().lower() == q:
                return cam
        return None

    @property
    def media(self) -> TapoMediaClient:
        return self._primary_cam().media

    @property
    def ptz(self) -> TapoOnvifPtzClient:
        return self._primary_cam().ptz

    @property
    def _stream_connected(self) -> bool:
        return any(c.stream_connected for c in self._cams.values())

    def _active_tapo_ip(self) -> str:
        return self._primary_cam().media.current_ip

    def _start_camera_monitor(self, cam_key: str) -> None:
        cam = self._cams.get(cam_key)
        if cam is None:
            return
        if cam.monitor_task is None or cam.monitor_task.done():
            cam.monitor_task = asyncio.create_task(self._motion_monitor_loop(cam_key))

    def _stop_camera_monitor(self, cam_key: str) -> None:
        cam = self._cams.get(cam_key)
        if cam is None:
            return
        if cam.monitor_task and not cam.monitor_task.done():
            cam.monitor_task.cancel()
        if cam.monitor_proc and cam.monitor_proc.returncode is None:
            try:
                cam.monitor_proc.terminate()
            except Exception:
                pass
        cam.stream_connected = False

    @staticmethod
    def _restart_camera_stream(cam: _CameraRuntime) -> None:
        proc = cam.monitor_proc
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except Exception:
                pass

    @staticmethod
    def _normalize_pet_display(raw_pet_type: str) -> str:
        parts = [LEGACY_PET_NAME_MAP.get(p.strip(), p.strip()) for p in raw_pet_type.split("、") if p.strip()]
        return "、".join(parts) if parts else raw_pet_type

    def _seed_presence_from_today(self) -> None:
        try:
            for ev in self.storage.get_today_events():
                for part in [p.strip() for p in ev.pet_type.split("、") if p.strip()]:
                    mapped = LEGACY_PET_NAME_MAP.get(part, part)
                    self.presence.seed_last_seen(
                        mapped,
                        timestamp=ev.timestamp,
                        posture=ev.posture,
                        emotion=ev.emotion,
                        activity=ev.activity,
                        summary=ev.summary,
                    )
        except Exception:
            pass

    @property
    def cfg(self):
        return self.store.config

    def is_muted(self) -> bool:
        return time.time() < self._muted_until

    def _get_ffmpeg_sem(self) -> asyncio.Semaphore:
        """限制同時執行的重度按需 FFmpeg 行程上限（2 個），避免 ARMv7 256MB 容器記憶體不足。"""
        loop = asyncio.get_running_loop()
        if self._ffmpeg_sem is None or self._ffmpeg_sem_loop is not loop:
            self._ffmpeg_sem = asyncio.Semaphore(2)
            self._ffmpeg_sem_loop = loop
        return self._ffmpeg_sem

    @asynccontextmanager
    async def _yield_monitor_stream(self, cam: _CameraRuntime) -> AsyncIterator[None]:
        """溫和暫停單台攝影機背景監控並發送 RTSP TEARDOWN，確保 Tapo C200 釋放連線槽位後再執行按需擷取/錄影。"""
        cam.monitor_resume_event.clear()
        try:
            proc = cam.monitor_proc
            if proc is not None and proc.returncode is None:
                await terminate_ffmpeg_gracefully(proc, term_timeout=2.0)
            await asyncio.sleep(1.5)
            yield
        finally:
            cam.monitor_resume_event.set()

    def _get_fresh_cached_jpeg(self, cam: _CameraRuntime, max_age: float) -> bytes | None:
        if (
            cam.latest_jpeg
            and (time.time() - cam.latest_jpeg_ts) <= max_age
            and is_valid_jpeg(cam.latest_jpeg)
        ):
            return cam.latest_jpeg
        return None

    async def _capture_snapshot_resilient(
        self,
        cam_key: str | None = None,
        *,
        prefer_fast: bool = False,
        max_cache_age: float = 6.0,
    ) -> bytes:
        """四層防錯統一截圖引擎：
        0. prefer_fast=True 且有 6 秒內即時快取 -> 0.01 秒免開新 RTSP 直接回傳。
        1. 統一 rtsp_lock 下直抓 stream1 HD。
        2. 溫和讓出該台背景監控（SIGTERM RTSP TEARDOWN）-> 抓 stream1 HD。
        3. 讓出狀態下改抓 stream2。
        4. 若所有即時連線皆滿（例如同時開著 Tapo App），安全回傳 30 秒內有效快取畫面。
        """
        cam = self._get_cam(cam_key) or self._primary_cam()
        if prefer_fast:
            cached = self._get_fresh_cached_jpeg(cam, max_cache_age)
            if cached is not None:
                return cached

        async with cam.rtsp_lock:
            if prefer_fast:
                cached = self._get_fresh_cached_jpeg(cam, max_cache_age)
                if cached is not None:
                    return cached

            async with self._get_ffmpeg_sem():
                if cam.stream_connected:
                    ok_probe = True
                    probe_err = ""
                    rtsp_code = 200
                else:
                    ok_probe, probe_err, rtsp_code = await cam.media.probe_rtsp_status(
                        "stream1", timeout=1.5
                    )
                    if not ok_probe and rtsp_code not in {453, 503}:
                        fallback_cached = self._get_fresh_cached_jpeg(cam, 30.0)
                        if fallback_cached is not None:
                            return fallback_cached
                        raise RuntimeError(probe_err)

                if ok_probe:
                    try:
                        img = await cam.media.capture_snapshot("stream1", timeout=10.0)
                        cam.latest_jpeg = img
                        cam.latest_jpeg_ts = time.time()
                        return img
                    except Exception as first_exc:
                        err_str = str(first_exc)
                        if "401" in err_str or "404" in err_str:
                            raise
                        logger.warning(
                            "[%s] stream1 直抓失敗（%s），改為溫和讓出該台背景串流槽位再重試...",
                            cam.entry.name,
                            first_exc,
                        )

                async with self._yield_monitor_stream(cam):
                    try:
                        img = await cam.media.capture_snapshot("stream1", timeout=12.0)
                        cam.latest_jpeg = img
                        cam.latest_jpeg_ts = time.time()
                        return img
                    except Exception as second_exc:
                        logger.warning(
                            "[%s] 讓出連線後 stream1 仍失敗（%s），改抓 stream2...",
                            cam.entry.name,
                            second_exc,
                        )
                        try:
                            img = await cam.media.capture_snapshot("stream2", timeout=10.0)
                            cam.latest_jpeg = img
                            cam.latest_jpeg_ts = time.time()
                            return img
                        except Exception as third_exc:
                            fallback_cached = self._get_fresh_cached_jpeg(cam, 30.0)
                            if fallback_cached is not None:
                                logger.warning(
                                    "[%s] stream2 亦逾時（%s），自動回傳 30 秒內快取畫面。",
                                    cam.entry.name,
                                    third_exc,
                                )
                                return fallback_cached
                            raise

    async def _capture_burst_resilient(
        self,
        cam_key: str,
        *,
        count: int = 3,
        interval_seconds: float = 1.5,
    ) -> list[bytes]:
        """優先零連線重用背景即時影格環形緩衝（0.01 秒），不足時才在統一 rtsp_lock 下安全連拍。"""
        cam = self._get_cam(cam_key) or self._primary_cam()
        now = time.time()
        fresh_ring = [
            data
            for ts, data in list(cam.recent_jpegs)
            if (now - ts) <= 10.0 and is_valid_jpeg(data)
        ]
        if len(fresh_ring) >= 2:
            return fresh_ring[-count:]

        async with cam.rtsp_lock:
            async with self._get_ffmpeg_sem():
                try:
                    frames = await cam.media.capture_burst_frames(
                        count=count, interval_seconds=interval_seconds, stream="stream1"
                    )
                    cam.latest_jpeg = frames[-1]
                    cam.latest_jpeg_ts = time.time()
                    return frames
                except Exception as exc:
                    logger.warning("[%s] stream1 連拍失敗（%s），改用單張高可靠截圖...", cam.entry.name, exc)
        return [await self._capture_snapshot_resilient(cam_key, prefer_fast=True)]

    async def _record_clip_resilient(
        self,
        cam_key: str,
        duration_seconds: int,
    ) -> Path:
        """統一 RTSP 仲裁錄影：先直錄 stream1，若連線槽滿自動讓出監控並支援 stream2 備援。"""
        cam = self._get_cam(cam_key) or self._primary_cam()
        async with cam.rtsp_lock:
            async with self._get_ffmpeg_sem():
                try:
                    return await cam.media.record_clip(
                        duration_seconds,
                        stream="stream1",
                        allow_stream2_fallback=False,
                    )
                except Exception as first_exc:
                    logger.warning(
                        "[%s] stream1 直錄失敗（%s），改為溫和讓出監控槽位並啟用 stream2 備援重錄...",
                        cam.entry.name,
                        first_exc,
                    )
                async with self._yield_monitor_stream(cam):
                    return await cam.media.record_clip(
                        duration_seconds,
                        stream="stream1",
                        allow_stream2_fallback=True,
                    )

    # ------------------------------------------------------------------
    # 背景 1-FPS 極輕量 FFmpeg 串流動態偵測迴圈（每台攝影機獨立一條＋即時 JPEG 快取）
    # ------------------------------------------------------------------

    async def _motion_monitor_loop(self, cam_key: str) -> None:
        retry_delay = 5.0
        live_jpg_path = Path(tempfile.gettempdir()) / f"tapo_live_{cam_key}.jpg"
        while cam_key in self._cams:
            cam = self._cams[cam_key]
            await cam.monitor_resume_event.wait()
            if cam_key not in self._cams:
                break
            stream_url = cam.media.rtsp_url("stream2")
            proc: asyncio.subprocess.Process | None = None
            got_any_frame = False
            use_live_cache = not cam.live_jpeg_unsupported
            last_jpg_mtime = 0.0
            try:
                # 單一 RTSP 連線同時產出：1-FPS 灰階動態偵測 + 0.5-FPS 彩色即時快取（失敗自動 1 秒退回純灰階）
                cmd = [
                    "ffmpeg",
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-threads",
                    "1",
                    "-fflags",
                    "nobuffer",
                    "-probesize",
                    "32768",
                    "-analyzeduration",
                    "500000",
                    "-user_agent",
                    "LibVLC/3.0.20",
                    "-rtsp_transport",
                    "tcp",
                    "-i",
                    stream_url,
                ]
                if use_live_cache:
                    cmd.extend(
                        [
                            "-map",
                            "0:v:0",
                            "-an",
                            "-vf",
                            f"fps=1,scale={FRAME_WIDTH}:{FRAME_HEIGHT}",
                            "-f",
                            "rawvideo",
                            "-pix_fmt",
                            "gray",
                            "pipe:1",
                            "-map",
                            "0:v:0",
                            "-an",
                            "-vf",
                            "fps=0.5",
                            "-f",
                            "image2",
                            "-vcodec",
                            "mjpeg",
                            "-q:v",
                            "5",
                            "-update",
                            "1",
                            str(live_jpg_path),
                        ]
                    )
                else:
                    cmd.extend(
                        [
                            "-an",
                            "-vf",
                            f"fps=1,scale={FRAME_WIDTH}:{FRAME_HEIGHT}",
                            "-f",
                            "rawvideo",
                            "-pix_fmt",
                            "gray",
                            "pipe:1",
                        ]
                    )
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                cam.monitor_proc = proc
                assert proc.stdout is not None
                prev_frame: bytes | None = None

                while cam_key in self._cams:
                    try:
                        frame = await asyncio.wait_for(
                            proc.stdout.readexactly(FRAME_BYTES), timeout=20.0
                        )
                    except (asyncio.IncompleteReadError, asyncio.TimeoutError):
                        break

                    now_ts = time.time()
                    cam.frames_received += 1
                    cam.last_frame_ts = now_ts
                    self._frames_received += 1
                    self._last_frame_ts = now_ts

                    if use_live_cache:
                        try:
                            if live_jpg_path.exists():
                                st = live_jpg_path.stat()
                                if st.st_mtime > last_jpg_mtime and st.st_size >= 2048:
                                    raw_jpg = live_jpg_path.read_bytes()
                                    if is_valid_jpeg(raw_jpg):
                                        last_jpg_mtime = st.st_mtime
                                        cam.latest_jpeg = raw_jpg
                                        cam.latest_jpeg_ts = now_ts
                                        if (
                                            not cam.recent_jpegs
                                            or (now_ts - cam.recent_jpegs[-1][0]) >= 1.4
                                        ):
                                            cam.recent_jpegs.append((now_ts, raw_jpg))
                        except OSError:
                            pass

                    if not got_any_frame:
                        got_any_frame = True
                        retry_delay = 5.0
                        cam.stream_connected = True
                        logger.info(
                            "[%s] 已連上 Tapo 子串流 (%s)，開始 1-FPS 輕量寵物動態偵測%s。",
                            cam.entry.name,
                            cam.media.current_ip,
                            "（含即時影格快取）" if use_live_cache else "",
                        )
                        if cam.offline_alerted:
                            cam.offline_alerted = False
                            asyncio.create_task(self._notify_camera_recovered(cam.entry.name, cam.media.current_ip))

                    if prev_frame is not None:
                        match, curr_ratio = evaluate_motion_with_ratio(
                            prev_frame,
                            frame,
                            threshold=self.cfg.motion_threshold,
                            zones=self.cfg.zones,
                            watch_zones=self.cfg.watch_zones,
                        )
                        cam.last_motion_ratio = curr_ratio
                        cam.peak_motion_ratio = max(cam.peak_motion_ratio, curr_ratio)
                        self._last_motion_ratio = curr_ratio
                        self._peak_motion_ratio = max(self._peak_motion_ratio, curr_ratio)
                        if match is not None:
                            # 過濾瞬間全域亮度跳動（開關燈、夜視紅外線切換、電視換幕、陽光雲影 > 45% 全畫面變動）
                            if curr_ratio >= 0.45:
                                cam.consecutive_motion = 0
                                prev_frame = frame
                                continue
                            cam.consecutive_motion += 1
                            is_danger_hit = (cam_key in self.cfg.danger_cameras) or bool(
                                set(match.triggered_zones) & self.cfg.danger_zones
                            )
                            # 微小雜訊（< 8%）需連續 2 秒有動才送 AI，避免單幀窗簾/光影/壓縮雜訊白耗額度
                            if not is_danger_hit and curr_ratio < 0.08 and cam.consecutive_motion < 2:
                                prev_frame = frame
                                continue
                            # 在家模式下僅保留危險電子圍籬觸發，省去一般走動洗版與 Gemini 額度
                            if self.cfg.presence_mode == "home" and not is_danger_hit:
                                prev_frame = frame
                                continue
                            eff_cd = (
                                min(self.cfg.cooldown_seconds, 30)
                                if is_danger_hit
                                else self.cfg.cooldown_seconds
                            )
                            if (
                                not cam.analyzing
                                and now_ts >= cam.next_motion_check_ts
                                and now_ts >= self.analyzer.quota_backoff_until
                                and (now_ts - cam.last_alert_ts) >= eff_cd
                                and (now_ts - cam.last_check_ts) >= 5.0
                            ):
                                cam.analyzing = True
                                cam.consecutive_motion = 0
                                cam.last_check_ts = now_ts
                                self._motion_triggers += 1
                                asyncio.create_task(
                                    self._run_motion_trigger(
                                        cam_key, match.triggered_zones, match.max_ratio
                                    )
                                )
                        else:
                            cam.consecutive_motion = 0
                    prev_frame = frame
            except asyncio.CancelledError:
                await terminate_ffmpeg_gracefully(proc, term_timeout=1.5)
                raise
            except Exception as exc:
                logger.warning("[%s] Tapo 串流監控發生異常：%s", cam.entry.name, exc)
            finally:
                cam.stream_connected = False
                if cam.monitor_proc is proc:
                    cam.monitor_proc = None
                if proc is not None:
                    await terminate_ffmpeg_gracefully(proc, term_timeout=1.5)
                    err_text = ""
                    paused_intentionally = not cam.monitor_resume_event.is_set()
                    if (
                        proc.stderr is not None
                        and not paused_intentionally
                        and not asyncio.current_task().cancelled()  # type: ignore[union-attr]
                    ):
                        try:
                            err_bytes = await asyncio.wait_for(proc.stderr.read(), timeout=1.0)
                            err_text = err_bytes.decode("utf-8", errors="replace").strip()
                        except Exception:
                            pass
                    if (
                        not got_any_frame
                        and not paused_intentionally
                        and cam_key in self._cams
                        and not asyncio.current_task().cancelled()  # type: ignore[union-attr]
                    ):
                        if use_live_cache:
                            cam.live_jpeg_unsupported = True
                            retry_delay = 1.0
                            logger.warning(
                                "[%s] 即時快取雙輸出啟動失敗（%s），1 秒後自動退回純灰階穩定模式。",
                                cam.entry.name,
                                err_text or "無資料",
                            )
                        else:
                            retry_delay = min(60.0, retry_delay * 2.0)
                            logger.warning(
                                "[%s] Tapo 串流尚未取得畫面（%s），%.0f 秒後重試。",
                                cam.entry.name,
                                err_text or "無資料",
                                retry_delay,
                            )

            if cam_key not in self._cams:
                break
            if not cam.monitor_resume_event.is_set():
                await cam.monitor_resume_event.wait()
                await asyncio.sleep(0.5)
            else:
                await asyncio.sleep(retry_delay)

    def _handle_audio_rms_sample(self, cam_key: str, db: float, now_ts: float) -> bool:
        """處理單秒音訊 RMS 分貝樣本；若連續大聲超過設定秒數則觸發吠叫警示。"""
        cam = self._cams.get(cam_key)
        if cam is None:
            return False
        cam.last_audio_db = db
        if db > cam.peak_audio_db:
            cam.peak_audio_db = db
        if not self.cfg.bark_detect_enabled:
            cam.bark_start_ts = 0.0
            return False
        if db >= self.cfg.bark_db_threshold:
            if cam.bark_start_ts <= 0.0 or (now_ts - cam.bark_last_loud_ts) > 2.5:
                cam.bark_start_ts = now_ts
            cam.bark_last_loud_ts = now_ts
            sustained = now_ts - cam.bark_start_ts
            if sustained >= max(2, self.cfg.bark_sustained_seconds - 1):
                is_danger = cam_key in self.cfg.danger_cameras
                if self.cfg.presence_mode == "home" and not is_danger:
                    cam.bark_start_ts = 0.0
                    return False
                bark_cd = max(45, self.cfg.cooldown_seconds * 2)
                if not cam.analyzing and (now_ts - cam.last_bark_alert_ts) >= bark_cd:
                    cam.bark_start_ts = 0.0
                    cam.last_bark_alert_ts = now_ts
                    cam.analyzing = True
                    asyncio.create_task(
                        self._run_bark_trigger(cam_key, db, int(round(sustained)) + 1)
                    )
                    return True
        elif cam.bark_start_ts > 0.0 and (now_ts - cam.bark_last_loud_ts) > 2.5:
            cam.bark_start_ts = 0.0
        return False

    async def _run_bark_trigger(self, cam_key: str, peak_db: float, duration_sec: int) -> None:
        cam = self._cams.get(cam_key)
        if cam is None:
            return
        try:
            await self._handle_bark_trigger(cam_key, peak_db, duration_sec)
        finally:
            cam.analyzing = False

    async def _handle_bark_trigger(self, cam_key: str, peak_db: float, duration_sec: int) -> None:
        cam = self._cams.get(cam_key)
        if self._app is None or cam is None:
            return
        cam_name = cam.entry.name
        try:
            image_bytes = await self._capture_snapshot_resilient(cam_key)
        except Exception as exc:
            logger.warning("[%s] 吠叫偵測截圖失敗：%s", cam_name, exc)
            return

        vision = None
        if self.analyzer.enabled:
            vision = await self.analyzer.analyze(
                [image_bytes],
                zone_hint=f"【{cam_name}】🔊 麥克風偵測到持續 {duration_sec} 秒明顯聲響（{peak_db:.1f} dB），請確認是否為狗狗吠叫、哀鳴或焦慮",
                pet_profiles=self.cfg.pet_profiles,
                pet_ref_images=self._load_pet_ref_images(),
                is_background=True,
            )
            if vision is not None:
                self._bump_ai_breakdown("bark")
            # 嚴格防拍人：若有人在畫面中且開啟防拍人，略過（可能是人在講話）
            if self.cfg.ignore_when_person_present and vision is not None and vision.has_person:
                logger.info("[%s] 聲響觸發時偵測到人類入鏡，略過通知。", cam_name)
                return

        now_ts = time.time()
        self._bark_alerts_sent += 1
        pet_type = (
            vision.pet_type
            if (vision is not None and vision.has_pet and vision.pet_type)
            else "、".join(self.cfg.pet_profiles.keys()) or "毛孩"
        )
        summary = (
            vision.summary
            if (vision is not None and vision.has_pet and vision.summary)
            else f"於【{cam_name}】偵測到持續 {duration_sec} 秒大聲響（{peak_db:.1f} dB），可能為狗狗吠叫或哀鳴"
        )
        activity = (
            vision.activity
            if (vision is not None and vision.has_pet and vision.activity)
            else "持續吠叫／哀鳴"
        )
        is_anomaly = bool(vision.is_anomaly) if vision is not None else False
        event_id = self.storage.add_event(
            timestamp=now_ts,
            pet_type=pet_type,
            zones=[cam_name, "聲響偵測"],
            activity=activity,
            summary=summary,
            posture=vision.posture if vision else "",
            emotion=vision.emotion if vision else "警戒",
            is_anomaly=is_anomaly,
            anomaly_reason=vision.anomaly_reason if (vision and is_anomaly) else "",
            behavior_tag="bark",
        )
        if self.is_muted() and not is_anomaly:
            return

        time_str = datetime.fromtimestamp(now_ts, tz=self.tz).strftime("%H:%M:%S")
        caption = (
            f"🔊 <b>【吠叫／哀鳴警示・{html.escape(cam_name)}】</b>\n"
            f"🕒 時間：{time_str}　🎙️ 持續 <b>{duration_sec} 秒</b>（音量 <code>{peak_db:.1f} dB</code>）\n"
            f"🐶 對象：<b>{html.escape(pet_type)}</b>\n"
            f"🤖 AI 判讀：{html.escape(summary)}\n"
            "🎬 正在同步錄製含音訊短片，馬上送達給你聽現場聲音..."
        )
        for cid in list(self.cfg.allowed_chat_ids):
            try:
                await self._send_photo_safe(
                    chat_id=cid,
                    image_bytes=image_bytes,
                    filename=f"bark_{cam.entry.key}_{event_id}.jpg",
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                logger.exception("傳送吠叫截圖至 chat_id=%s 失敗", cid)

        asyncio.create_task(
            self._record_and_send_clip(
                event_id,
                f"🔊 {pet_type}吠叫",
                cam_name,
                cam_key=cam.entry.key,
            )
        )

    async def _notify_camera_recovered(self, cam_name: str, cam_ip: str) -> None:
        if self._app is None:
            return
        now_str = datetime.now(self.tz).strftime("%H:%M:%S")
        text = (
            f"✅ <b>【鏡頭恢復連線】{html.escape(cam_name)}</b>（<code>{html.escape(cam_ip)}</code>）\n"
            f"🕒 恢復時間：{now_str}，已重新啟動 1-FPS 即時監控！"
        )
        for cid in list(self.cfg.allowed_chat_ids):
            try:
                await self._app.bot.send_message(chat_id=cid, text=text, parse_mode=ParseMode.HTML)
            except Exception:
                pass

    async def _run_motion_trigger(self, cam_key: str, zone_keys: list[str], ratio: float) -> None:
        cam = self._cams.get(cam_key)
        if cam is None:
            return
        try:
            await self._handle_motion_trigger(cam_key, zone_keys, ratio)
        finally:
            cam.analyzing = False

    async def _handle_motion_trigger(self, cam_key: str, zone_keys: list[str], ratio: float) -> None:
        cam = self._cams.get(cam_key)
        if self._app is None or cam is None:
            return
        cam_name = cam.entry.name
        now_str = datetime.now(self.tz).strftime("%H:%M:%S")
        if self.cfg.gemini_filter_pets_only and not self.analyzer.enabled:
            self._skipped_count += 1
            msg = f"{now_str} [{cam_name}] 略過：尚未設定 Gemini API Key"
            cam.last_event_summary = msg
            self._last_event_summary = msg
            logger.warning("尚未設定 Gemini API Key，已啟用「只測寵物」模式故略過未驗證動態（避免拍到人）。")
            if not self._missing_key_warned:
                self._missing_key_warned = True
                try:
                    await self._app.bot.send_message(
                        chat_id=self.settings.telegram_chat_id,
                        text=(
                            "⚠️ <b>目前尚未設定 Gemini API Key</b>\n"
                            "為避免誤拍或追蹤人類，系統已暫停推播未驗證的動態畫面。\n"
                            "請輸入 <code>/setkey 你的GEMINI_API_KEY</code> 即可啟用純寵物偵測！"
                        ),
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass
            return

        if self.analyzer.enabled:
            allowed_budget, budget_reason = self._check_daily_ai_budget(is_background=True)
            if not allowed_budget:
                cam.next_motion_check_ts = time.time() + 180.0
                self._skipped_count += 1
                msg = f"{now_str} [{cam_name}] ⏭️ {budget_reason}"
                cam.last_event_summary = msg
                self._last_event_summary = msg
                return

        try:
            if self.analyzer.enabled and self.cfg.burst_analysis_enabled:
                frames = await self._capture_burst_resilient(cam_key, count=3, interval_seconds=1.5)
                image_bytes = frames[len(frames) // 2]
            else:
                image_bytes = await self._capture_snapshot_resilient(cam_key, prefer_fast=True)
                frames = [image_bytes]
        except Exception as exc:
            self._skipped_count += 1
            msg = f"{now_str} [{cam_name}] ⚠️ 截圖失敗：{str(exc)[:60]}"
            cam.last_event_summary = msg
            self._last_event_summary = msg
            logger.warning("[%s] 動態觸發後抓取截圖失敗：%s", cam_name, exc)
            return

        zone_names = [
            self.cfg.zones[k].name if k in self.cfg.zones else k for k in zone_keys
        ]
        sub_zone_hint = "、".join(zone_names)
        zone_hint = f"{cam_name}・{sub_zone_hint}" if sub_zone_hint else cam_name

        pet_type = "寵物動態"
        activity = ""
        summary = ""
        posture = ""
        emotion = ""
        is_anomaly = False
        anomaly_reason = ""
        vision = None
        if self.analyzer.enabled:
            vision = await self.analyzer.analyze(
                frames,
                zone_hint=zone_hint,
                pet_profiles=self.cfg.pet_profiles,
                pet_ref_images=self._load_pet_ref_images(),
                is_background=True,
            )

        accepted, reject_reason = evaluate_pet_only_filter(
            vision,
            analyzer_enabled=self.analyzer.enabled,
            filter_pets_only=self.cfg.gemini_filter_pets_only,
            ignore_when_person_present=self.cfg.ignore_when_person_present,
            pet_profiles=self.cfg.pet_profiles,
        )
        if not accepted:
            cam.empty_streak = min(5, cam.empty_streak + 1)
            if vision is None and self.analyzer.last_status_code == 429:
                backoff_sec = 180.0
            elif vision is not None and vision.has_person:
                self._bump_ai_breakdown("person")
                # 畫面有人活動（例如家人看電視或煮飯）：退避 3~10 分鐘，大幅避免家人活動白燒每日額度
                backoff_sec = min(600.0, 180.0 * cam.empty_streak)
            elif vision is not None and not vision.has_pet:
                self._bump_ai_breakdown("empty")
                # 電視閃動、窗簾陽光或光影雜訊：退避 1.5~5 分鐘
                backoff_sec = min(300.0, 90.0 * cam.empty_streak)
            else:
                backoff_sec = 60.0
            cam.next_motion_check_ts = time.time() + backoff_sec

            detail_reason = reject_reason
            if vision is None and self.analyzer.last_error:
                detail_reason = f"{reject_reason}（{self.analyzer.last_error}）"
            self._skipped_count += 1
            msg = f"{now_str} [{cam_name}] ⏭️ {detail_reason}"
            cam.last_event_summary = msg
            self._last_event_summary = msg
            logger.info("[%s] 已略過本次動態觸發（退避 %.0f 秒）：%s", cam_name, backoff_sec, detail_reason)
            return

        if vision is not None:
            self._bump_ai_breakdown("pet")
        cam.empty_streak = 0
        cam.next_motion_check_ts = 0.0

        behavior_tag = ""
        anomaly_severity = "none"
        if vision is not None:
            pet_type = vision.pet_type or "寵物"
            activity = vision.activity
            summary = vision.summary
            posture = vision.posture
            emotion = vision.emotion
            is_anomaly = vision.is_anomaly
            anomaly_reason = vision.anomaly_reason
            behavior_tag = vision.behavior_tag
            anomaly_severity = vision.anomaly_severity

        is_danger_hit = (cam.entry.key in self.cfg.danger_cameras) or bool(
            set(zone_keys) & self.cfg.danger_zones
        )
        is_urgent = is_danger_hit or anomaly_severity == "urgent" or behavior_tag in {"vomit", "danger"}

        now_ts = time.time()
        cam.last_alert_ts = now_ts
        self._pet_alerts_sent += 1
        act_note = f"（{activity}）" if activity else ""
        msg = f"{now_str} [{cam_name}] ✅ {pet_type}{act_note}"
        cam.last_event_summary = msg
        self._last_event_summary = msg
        if vision is not None and vision.matched_pets:
            self.presence.record_observation(
                matched_pets=vision.matched_pets,
                now_ts=now_ts,
                mark_missing_out_of_view=False,
                posture=posture,
                emotion=emotion,
                activity=activity,
                summary=summary,
                location_hint=zone_hint,
            )
        resolved_tag = (
            "danger"
            if is_danger_hit
            else classify_behavior_tag(
                activity=activity,
                summary=summary,
                posture=posture,
                zones=[cam_name, *zone_names],
                is_anomaly=is_anomaly,
                anomaly_reason=anomaly_reason,
                explicit_tag=behavior_tag,
            )
        )
        event_id = self.storage.add_event(
            timestamp=now_ts,
            pet_type=pet_type,
            zones=[cam_name, *zone_names],
            activity=activity,
            summary=summary,
            posture=posture,
            emotion=emotion,
            is_anomaly=is_anomaly or is_danger_hit,
            anomaly_reason=anomaly_reason or (f"進入危險圍籬（{zone_hint}）" if is_danger_hit else ""),
            behavior_tag=resolved_tag,
        )

        # 危險電子圍籬與異常警示（含亂尿尿）不受靜音或在家模式限制，確保即時保護毛孩
        if (self.is_muted() or self.cfg.presence_mode == "home") and not (is_anomaly or is_urgent):
            return

        time_str = datetime.fromtimestamp(now_ts, tz=self.tz).strftime("%H:%M:%S")
        if is_danger_hit:
            title = f"🚨⚠️ <b>【危險圍籬警報・{html.escape(cam_name)}】{html.escape(pet_type)}進入警戒區！</b>"
        elif is_urgent:
            title = f"🚨 <b>【緊急異常警報・{html.escape(cam_name)}】{html.escape(pet_type)}需立即查看！</b>"
        elif resolved_tag == "toilet" and is_anomaly:
            title = f"💧⚠️ <b>【疑似亂尿尿提醒・{html.escape(cam_name)}】{html.escape(pet_type)}！</b>"
        elif is_anomaly:
            title = f"🚨 <b>【異常警示・{html.escape(cam_name)}】{html.escape(pet_type)}出現異常狀態！</b>"
        elif resolved_tag == "toilet":
            title = f"💧 <b>【毛孩如廁紀錄・{html.escape(cam_name)}】{html.escape(pet_type)}</b>"
        else:
            title = f"🐾 <b>偵測到【{html.escape(pet_type)}】於【{html.escape(zone_hint)}】活動</b>"

        mode_tag = f"🎞️ {len(frames)}連拍分析" if len(frames) > 1 else "📸 單張分析"
        lines = [title, f"🕒 時間：{time_str}　{mode_tag}"]
        if posture or emotion:
            meta_parts = []
            if posture:
                meta_parts.append(f"姿勢：<b>{html.escape(posture)}</b>")
            if emotion:
                meta_parts.append(f"情緒：<b>{html.escape(emotion)}</b>")
            lines.append("🐶 狀態：" + "　".join(meta_parts))
        if activity or summary:
            ai_text = " — ".join(
                p
                for p in [
                    f"<b>{html.escape(activity)}</b>" if activity else "",
                    html.escape(summary),
                ]
                if p
            )
            lines.append(f"🤖 AI 行為：{ai_text}")
        if is_anomaly and anomaly_reason:
            lines.append(f"⚠️ 異常原因：<b>{html.escape(anomaly_reason)}</b>")
        caption = "\n".join(lines)

        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🎬 立即錄短片", callback_data=f"rec_cam:{cam.entry.key}"),
                    InlineKeyboardButton("🐾 寵物現況", callback_data="pet:status_now"),
                ],
                [
                    InlineKeyboardButton("🔍 掃描找狗狗", callback_data="ptz:scan_pets"),
                    InlineKeyboardButton("🔕 靜音 30 分鐘", callback_data="mute:30"),
                ],
            ]
        )

        for cid in list(self.cfg.allowed_chat_ids):
            try:
                await self._send_photo_safe(
                    chat_id=cid,
                    image_bytes=image_bytes,
                    filename=f"pet_{cam.entry.key}_{event_id}.jpg",
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                )
            except Exception:
                logger.exception("傳送截圖至 chat_id=%s 失敗", cid)

        if self.cfg.auto_record_clip or is_anomaly or is_urgent:
            asyncio.create_task(
                self._record_and_send_clip(event_id, pet_type, zone_hint, cam_key=cam.entry.key)
            )

    async def _record_and_send_clip(
        self,
        event_id: int | None,
        pet_type: str,
        zone_hint: str,
        target_chat_id: int | None = None,
        cam_key: str | None = None,
    ) -> None:
        cam = self._get_cam(cam_key) or self._primary_cam()
        if self._app is None or cam.recording_lock.locked():
            return
        async with cam.recording_lock:
            try:
                clip_path = await self._record_clip_resilient(
                    cam.entry.key, self.cfg.clip_duration_seconds
                )
            except Exception as exc:
                logger.warning("[%s] 錄製短片失敗：%s", cam.entry.name, exc)
                if target_chat_id:
                    await self._app.bot.send_message(
                        chat_id=target_chat_id,
                        text=f"❌ 【{cam.entry.name}】錄製短片失敗：{exc}",
                    )
                return

            if event_id:
                self.storage.update_clip_path(event_id, str(clip_path))

            recipients = [target_chat_id] if target_chat_id else list(self.cfg.allowed_chat_ids)
            label_text = zone_hint or cam.entry.name
            zone_label = f"（{html.escape(label_text)}）" if label_text else ""
            caption = (
                f"🎬 <b>{html.escape(pet_type)}短片</b>{zone_label}\n"
                f"⏱ 長度：{self.cfg.clip_duration_seconds} 秒　💾 已存於 NAS：<code>{html.escape(clip_path.name)}</code>"
            )
            await self._send_video_safe(
                recipients=recipients,
                video_path=clip_path,
                caption=caption,
            )

    async def _daily_report_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(30)
                target = self.cfg.daily_report_time
                if not target or not self._app:
                    continue
                now = datetime.now(self.tz)
                today_key = now.strftime("%Y-%m-%d")
                if now.strftime("%H:%M") == target and self._last_daily_sent != today_key:
                    self._last_daily_sent = today_key
                    summary = "🌙 <b>每日定時寵物日報</b>\n\n" + self._format_today(
                        self.storage.get_today_events(now), now
                    )
                    for cid in list(self.cfg.allowed_chat_ids):
                        await self._app.bot.send_message(
                            chat_id=cid, text=summary, parse_mode=ParseMode.HTML
                        )
                    if self.cfg.daily_highlight_enabled:
                        asyncio.create_task(
                            self._send_daily_highlight(
                                chat_id=None, date_str=today_key, notify_empty=False
                            )
                        )
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("每日日報排程異常")

    async def _camera_watchdog_loop(self) -> None:
        """背景巡檢每台攝影機連線心跳，斷線超過設定分鐘數即主動推播通知。"""
        while True:
            try:
                await asyncio.sleep(30)
                threshold_min = self.cfg.offline_alert_minutes
                if threshold_min <= 0 or not self._app:
                    continue
                now = time.time()
                # 啟動前 2 分鐘緩衝，避免重啟初期誤報
                if (now - self._started_ts) < 120:
                    continue
                for cam in list(self._cams.values()):
                    if not cam.monitor_resume_event.is_set():
                        continue
                    ref_ts = cam.last_frame_ts if cam.last_frame_ts > 0 else self._started_ts
                    gap = now - ref_ts
                    if gap >= threshold_min * 60 and not cam.offline_alerted:
                        cam.offline_alerted = True
                        mins = int(gap // 60)
                        text = (
                            f"⚠️ <b>【鏡頭斷線警報】{html.escape(cam.entry.name)}</b>"
                            f"（<code>{html.escape(cam.media.current_ip)}</code>）\n"
                            f"已超過 <b>{mins} 分鐘</b> 未收到即時畫面！\n"
                            "請確認該台 Tapo 電源或 Wi-Fi 訊號，系統將持續在背景自動重連，恢復時會主動通知。"
                        )
                        for cid in list(self.cfg.allowed_chat_ids):
                            try:
                                await self._app.bot.send_message(
                                    chat_id=cid, text=text, parse_mode=ParseMode.HTML
                                )
                            except Exception:
                                pass
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("攝影機斷線監測排程異常")

    # ------------------------------------------------------------------
    # 定時在鏡巡檢、離鏡提醒、即時現況查詢與 PTZ 左右掃描找狗狗
    # ------------------------------------------------------------------

    async def _checkin_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(60)
                interval_min = self.cfg.checkin_interval_minutes
                if interval_min <= 0 or not self._app:
                    continue
                if self.cfg.presence_mode == "home":
                    continue
                if not self.analyzer.enabled or not self._stream_connected:
                    continue
                if any(c.analyzing for c in self._cams.values()) or self._ptz_scan_lock.locked():
                    continue
                now = time.time()
                if now < self.analyzer.quota_backoff_until:
                    continue
                if (now - self._last_checkin_ts) < interval_min * 60:
                    continue
                self._last_checkin_ts = now
                await self._perform_periodic_checkin()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("定時在鏡巡檢排程異常")

    async def _perform_periodic_checkin(self) -> None:
        if self._app is None or not self.analyzer.enabled:
            return
        if time.time() < self.analyzer.quota_backoff_until:
            return
        allowed_budget, _ = self._check_daily_ai_budget(is_background=True)
        if not allowed_budget:
            return
        cams_to_check = [c for c in self._cams.values() if c.stream_connected] or list(self._cams.values())
        now_ts = time.time()
        all_found_pets: set[str] = set()
        checked_photos: list[tuple[_CameraRuntime, bytes, Any]] = []
        anomalies: list[tuple[_CameraRuntime, bytes, Any]] = []
        skipped_for_person = False
        had_error = False

        for cam in cams_to_check:
            if time.time() < self.analyzer.quota_backoff_until:
                had_error = True
                break
            allowed_cam, _ = self._check_daily_ai_budget(is_background=True)
            if not allowed_cam:
                had_error = True
                break
            try:
                img = await self._capture_snapshot_resilient(cam.entry.key, prefer_fast=True)
            except Exception as exc:
                had_error = True
                logger.warning("[%s] 定時巡檢截圖失敗：%s", cam.entry.name, exc)
                continue

            vision = await self.analyzer.analyze(
                [img],
                zone_hint=f"【{cam.entry.name}】定時在鏡巡檢（即使寵物靜止睡覺也請回報）",
                pet_profiles=self.cfg.pet_profiles,
                pet_ref_images=self._load_pet_ref_images(),
                is_background=True,
            )
            if vision is None:
                had_error = True
                continue
            self._bump_ai_breakdown("checkin")

            # 嚴格防拍人保護：有人入鏡時不發照片也不追蹤人類
            if self.cfg.ignore_when_person_present and vision.has_person:
                skipped_for_person = True
                logger.info("[%s] 定時巡檢偵測到人類入鏡，依防拍人設定略過回報。", cam.entry.name)
                continue

            checked_photos.append((cam, img, vision))
            if vision.has_pet and vision.matched_pets:
                all_found_pets.update(vision.matched_pets)
                self.presence.record_observation(
                    matched_pets=vision.matched_pets,
                    now_ts=now_ts,
                    mark_missing_out_of_view=False,
                    posture=vision.posture,
                    emotion=vision.emotion,
                    activity=vision.activity,
                    summary=vision.summary,
                    location_hint=cam.entry.name,
                )
            if vision.has_pet and vision.is_anomaly:
                anomalies.append((cam, img, vision))

        if not checked_photos:
            return

        # 彙整完所有鏡頭後，才將完全不在任何鏡頭內的寵物標記為離鏡
        if not skipped_for_person and not had_error:
            self.presence.record_observation(
                matched_pets=sorted(all_found_pets),
                now_ts=now_ts,
                mark_missing_out_of_view=True,
            )

        # 若定時巡檢發現異常（例如亂尿尿／咬家具／不適），立即警示（不受靜音限制）
        if anomalies:
            for cam, img, vision in anomalies:
                anom_tag = classify_behavior_tag(
                    activity=vision.activity,
                    summary=vision.summary,
                    posture=vision.posture,
                    zones=[cam.entry.name],
                    is_anomaly=True,
                    anomaly_reason=vision.anomaly_reason,
                    explicit_tag=vision.behavior_tag,
                )
                header = (
                    f"💧⚠️ <b>【巡檢亂尿尿提醒・{html.escape(cam.entry.name)}】{html.escape(vision.pet_type)}</b>"
                    if anom_tag == "toilet"
                    else f"🚨 <b>【巡檢異常警示・{html.escape(cam.entry.name)}】{html.escape(vision.pet_type)}</b>"
                )
                caption = (
                    f"{header}\n"
                    f"• 狀態：{html.escape(vision.posture or '異常')}／{html.escape(vision.emotion or '異常')}\n"
                    f"• 原因：<b>{html.escape(vision.anomaly_reason or vision.summary)}</b>"
                )
                for cid in list(self.cfg.allowed_chat_ids):
                    buf = io.BytesIO(img)
                    buf.name = f"checkin_anomaly_{cam.entry.key}.jpg"
                    try:
                        await self._app.bot.send_photo(
                            chat_id=cid, photo=buf, caption=caption, parse_mode=ParseMode.HTML
                        )
                    except Exception:
                        pass
            return

        if self.is_muted():
            return

        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔍 左右掃描找狗狗", callback_data="ptz:scan_pets"),
                    InlineKeyboardButton("🕹️ 手動轉鏡頭", callback_data="ptz_menu"),
                ],
                [
                    InlineKeyboardButton("🐾 再看一次現況", callback_data="pet:status_now"),
                    InlineKeyboardButton("⚙️ 設定巡檢", callback_data="cfg:main"),
                ],
            ]
        )

        # 1. 檢查是否有寵物離鏡超過門檻時間（跨全部鏡頭彙整後才提醒）
        oov_alerts = self.presence.find_out_of_view_alerts(
            now_ts=now_ts,
            threshold_minutes=self.cfg.out_of_view_alert_minutes,
        )
        if oov_alerts:
            missing_names = "、".join(p.name for p, _ in oov_alerts)
            max_mins = max(m for _, m in oov_alerts)
            self.presence.mark_alerted([p.name for p, _ in oov_alerts])
            presence_html = self.presence.format_html(now_ts=now_ts, tz=self.tz)
            cam_count_note = f"（已檢查 {len(checked_photos)} 台鏡頭）" if len(self._cams) > 1 else ""
            caption = (
                f"👀 <b>【離鏡提醒】超過 {max_mins} 分鐘未在鏡頭內看到【{html.escape(missing_names)}】</b>{cam_count_note}\n\n"
                f"{presence_html}\n\n"
                "💡 可點下方「🔍 左右掃描找狗狗」讓鏡頭左右找看看！"
            )
            rep_cam, rep_img, _ = checked_photos[0]
            for cid in list(self.cfg.allowed_chat_ids):
                try:
                    await self._send_photo_safe(
                        chat_id=cid,
                        image_bytes=rep_img,
                        filename=f"checkin_oov_{rep_cam.entry.key}.jpg",
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        reply_markup=kb,
                    )
                except Exception:
                    logger.exception("傳送離鏡提醒失敗")
            return

        # 2. 若使用者開啟「定時平安報」，主動回傳目前所有鏡頭在鏡狀態照片（有看到狗狗且開自動錄影時也附上短片）
        if self.cfg.checkin_send_periodic_photo:
            t_str = datetime.fromtimestamp(now_ts, tz=self.tz).strftime("%H:%M")
            presence_html = self.presence.format_html(now_ts=now_ts, tz=self.tz)
            for idx, (cam, img, vision) in enumerate(checked_photos):
                is_last = idx == len(checked_photos) - 1
                extra = (
                    f"\n🤖 【{html.escape(cam.entry.name)}】觀察：{html.escape(vision.summary)}"
                    if vision.has_pet and vision.summary
                    else f"\n👀 【{html.escape(cam.entry.name)}】目前未看到目標寵物"
                )
                if is_last:
                    caption = (
                        f"📋 <b>定時在鏡平安巡檢（{t_str}）</b>\n"
                        f"{extra.lstrip()}\n\n"
                        f"{presence_html}"
                    )
                else:
                    caption = f"📋 <b>【{html.escape(cam.entry.name)}】巡檢畫面（{t_str}）</b>{extra}"
                for cid in list(self.cfg.allowed_chat_ids):
                    try:
                        await self._send_photo_safe(
                            chat_id=cid,
                            image_bytes=img,
                            filename=f"checkin_report_{cam.entry.key}.jpg",
                            caption=caption,
                            parse_mode=ParseMode.HTML,
                            reply_markup=kb if is_last else None,
                        )
                    except Exception:
                        logger.exception("傳送定時平安報失敗")
                if self.cfg.auto_record_clip and vision.has_pet and vision.matched_pets:
                    asyncio.create_task(
                        self._record_and_send_clip(
                            None,
                            vision.pet_type or "寵物",
                            f"{cam.entry.name}・定時巡檢",
                            cam_key=cam.entry.key,
                        )
                    )

    async def _send_live_pet_status(self, chat_id: int) -> None:
        if self._app is None:
            return
        cams = list(self._cams.values())
        now_ts = time.time()
        status_msg = None
        try:
            status_msg = await self._app.bot.send_message(
                chat_id=chat_id,
                text=f"⏳ 正在並行擷取 <b>{len(cams)} 台</b>鏡頭即時畫面並分析毛孩現況...",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass

        async def _inspect_one(
            cam: _CameraRuntime,
        ) -> tuple[_CameraRuntime, bytes | None, Any, str, str]:
            try:
                img = await asyncio.wait_for(
                    self._capture_snapshot_resilient(cam.entry.key, prefer_fast=True),
                    timeout=42.0,
                )
            except Exception as exc:
                return (
                    cam,
                    None,
                    None,
                    "",
                    f"• 【{html.escape(cam.entry.name)}】無法擷取：{html.escape(str(exc))}",
                )

            vision = None
            err_msg = ""
            if self.analyzer.enabled:
                vision = await self.analyzer.analyze(
                    [img],
                    zone_hint=f"【{cam.entry.name}】主人主動查詢即時在鏡狀態（即使靜止睡覺也請完整辨識）",
                    pet_profiles=self.cfg.pet_profiles,
                    pet_ref_images=self._load_pet_ref_images(),
                    fast_mode=True,
                )
                if vision is None:
                    err_msg = self.analyzer.last_error or "未知錯誤"
            return (cam, img, vision, err_msg, "")

        # 多台攝影機並行截圖與 AI 辨識，3 台總耗時大幅縮短
        gathered = await asyncio.gather(*(_inspect_one(c) for c in cams))

        results: list[tuple[_CameraRuntime, bytes, Any, str]] = []
        errors: list[str] = []
        all_found_pets: set[str] = set()
        clip_targets: list[tuple[_CameraRuntime, str]] = []
        any_analyzed = False
        all_analyzed_ok = True

        for cam, img, vision, err_msg, cap_err in gathered:
            if img is None:
                errors.append(cap_err)
                all_analyzed_ok = False
                continue
            if self.analyzer.enabled:
                if vision is not None:
                    any_analyzed = True
                    if vision.has_pet and vision.matched_pets:
                        all_found_pets.update(vision.matched_pets)
                        clip_targets.append((cam, vision.pet_type or "寵物"))
                        self.presence.record_observation(
                            matched_pets=vision.matched_pets,
                            now_ts=now_ts,
                            mark_missing_out_of_view=False,
                            posture=vision.posture,
                            emotion=vision.emotion,
                            activity=vision.activity,
                            summary=vision.summary,
                            location_hint=cam.entry.name,
                        )
                else:
                    all_analyzed_ok = False
            results.append((cam, img, vision, err_msg))

        if any_analyzed and all_analyzed_ok:
            self.presence.record_observation(
                matched_pets=sorted(all_found_pets),
                now_ts=now_ts,
                mark_missing_out_of_view=True,
            )

        if not results:
            err_text = "❌ <b>所有攝影機目前都無法擷取即時畫面</b>\n" + "\n".join(errors)
            if status_msg is not None:
                try:
                    await status_msg.edit_text(err_text, parse_mode=ParseMode.HTML)
                    return
                except Exception:
                    pass
            await self._app.bot.send_message(
                chat_id=chat_id,
                text=err_text,
                parse_mode=ParseMode.HTML,
            )
            return

        t_str = datetime.fromtimestamp(now_ts, tz=self.tz).strftime("%H:%M:%S")
        presence_html = self.presence.format_html(now_ts=now_ts, tz=self.tz)
        rec_row = [
            InlineKeyboardButton(f"🎬 錄【{c.entry.name}】", callback_data=f"rec_cam:{c.entry.key}")
            for c in cams[:3]
        ]
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔍 左右掃描找狗狗", callback_data="ptz:scan_pets"),
                    InlineKeyboardButton("🕹️ 手動轉鏡頭", callback_data="ptz_menu"),
                ],
                rec_row,
                [
                    InlineKeyboardButton("🔄 再看一次", callback_data="pet:status_now"),
                    InlineKeyboardButton("⚙️ 追蹤頻率", callback_data="cfg:main"),
                ],
            ]
        )

        auto_clip_note = self.cfg.auto_record_clip and bool(clip_targets)

        def _build_caption(
            cam: _CameraRuntime, vision: Any, err_msg: str, is_last: bool
        ) -> str:
            lines = [f"🐾 <b>【{html.escape(cam.entry.name)}】即時畫面（{t_str}）</b>"]
            if err_msg:
                lines.append(f"⚠️ AI 辨識暫時失敗：<code>{html.escape(err_msg)}</code>")
            elif vision is not None:
                if vision.has_pet and (vision.activity or vision.summary):
                    desc = " — ".join(p for p in [vision.activity, vision.summary] if p)
                    lines.append(f"🤖 即時觀察：{html.escape(desc)}")
                elif not vision.has_pet:
                    lines.append("👀 此鏡頭目前正前方未看到目標寵物")
            if is_last:
                lines.append("")
                lines.append("<b>🐾 全部鏡頭在鏡總覽：</b>")
                lines.append(presence_html)
                if auto_clip_note:
                    cam_lbls = "、".join(c.entry.name for c, _ in clip_targets)
                    lines.append(
                        f"\n🎬 <b>正在自動錄製【{html.escape(cam_lbls)}】現場短片，約 {self.cfg.clip_duration_seconds} 秒後傳送...</b>"
                    )
                if errors:
                    lines.append("")
                    lines.append("⚠️ <b>離線／失敗鏡頭：</b>")
                    lines.extend(errors)
                if not all_found_pets and any_analyzed:
                    lines.append("\n💡 可點下方「🔍 左右掃描找狗狗」讓全部鏡頭左右找看看！")
            return "\n".join(lines)

        async def _send_one_photo(
            cam: _CameraRuntime, img: bytes, caption: str, markup: Any
        ) -> None:
            assert self._app is not None
            try:
                await self._send_photo_safe(
                    chat_id=chat_id,
                    image_bytes=img,
                    filename=f"pet_where_{cam.entry.key}.jpg",
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                )
            except Exception as exc:
                await self._app.bot.send_message(
                    chat_id=chat_id,
                    text=f"⚠️ 【{cam.entry.name}】傳送即時照片失敗：{exc}",
                )

        # 前 N-1 張並行上傳至 Telegram，最後一張附上總覽與快捷按鍵壓軸送出
        if len(results) > 1:
            await asyncio.gather(
                *(
                    _send_one_photo(cam, img, _build_caption(cam, vision, err_msg, False), None)
                    for cam, img, vision, err_msg in results[:-1]
                )
            )
        last_cam, last_img, last_vision, last_err = results[-1]
        await _send_one_photo(
            last_cam,
            last_img,
            _build_caption(last_cam, last_vision, last_err, True),
            kb,
        )

        if status_msg is not None:
            try:
                await status_msg.delete()
            except Exception:
                pass

        if auto_clip_note:
            for cam, pet_lbl in clip_targets:
                asyncio.create_task(
                    self._record_and_send_clip(
                        None,
                        pet_lbl,
                        f"{cam.entry.name}・即時現況",
                        target_chat_id=chat_id,
                        cam_key=cam.entry.key,
                    )
                )

    async def _send_photo_safe(
        self,
        *,
        chat_id: int,
        image_bytes: bytes,
        filename: str,
        caption: str,
        parse_mode: str | None = ParseMode.HTML,
        reply_markup: Any = None,
    ) -> None:
        """傳送照片至 Telegram，遇暫時性上傳逾時自動重試一次（避免多鏡頭同時上傳失敗）。"""
        assert self._app is not None
        last_exc: Exception | None = None
        for attempt in range(2):
            buf = io.BytesIO(image_bytes)
            buf.name = filename
            try:
                await self._app.bot.send_photo(
                    chat_id=chat_id,
                    photo=buf,
                    caption=caption,
                    parse_mode=parse_mode,
                    reply_markup=reply_markup,
                    write_timeout=45.0,
                    read_timeout=30.0,
                )
                return
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    logger.warning("傳送照片 %s 失敗（%s），1 秒後重試...", filename, exc)
                    await asyncio.sleep(1.0)
        if last_exc is not None:
            raise last_exc

    async def _send_video_safe(
        self,
        *,
        recipients: list[int],
        video_path: Path,
        caption: str,
        parse_mode: str | None = ParseMode.HTML,
    ) -> None:
        """統一高可靠影片傳送：驗證檔案大小、90 秒上傳逾時與自動重試。"""
        if self._app is None or not video_path.exists():
            return
        size = video_path.stat().st_size
        if size < 2048:
            logger.warning("略過傳送無效短片 %s（%d bytes）", video_path.name, size)
            return
        if size > MAX_TELEGRAM_VIDEO_BYTES:
            for cid in recipients:
                try:
                    await self._app.bot.send_message(
                        chat_id=cid,
                        text=f"{caption}\n⚠️ 檔案超過 Telegram 50 MB 上限，請用 iPhone Qfile Pro 觀看。",
                        parse_mode=parse_mode,
                    )
                except Exception:
                    pass
            return

        clip_bytes = video_path.read_bytes()
        for cid in recipients:
            for attempt in range(2):
                buf = io.BytesIO(clip_bytes)
                buf.name = video_path.name
                try:
                    await self._app.bot.send_video(
                        chat_id=cid,
                        video=buf,
                        caption=caption,
                        parse_mode=parse_mode,
                        supports_streaming=True,
                        write_timeout=90.0,
                        read_timeout=60.0,
                    )
                    break
                except Exception:
                    if attempt == 0:
                        await asyncio.sleep(1.5)
                    else:
                        logger.exception("傳送短片 %s 至 chat_id=%s 失敗", video_path.name, cid)

    async def _run_ptz_find_pets(self, chat_id: int) -> None:
        if self._app is None:
            return
        if self._ptz_scan_lock.locked():
            await self._app.bot.send_message(chat_id=chat_id, text="⏳ 正在掃描鏡頭中，請稍候...")
            return

        async with self._ptz_scan_lock:
            cams = list(self._cams.values())
            cam_names_str = "、".join(c.entry.name for c in cams)
            status_msg = await self._app.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"🔍 <b>正在啟動 {len(cams)} 台鏡頭找狗狗（{html.escape(cam_names_str)}）...</b>\n"
                    "階段 1/2：先快速查看全部鏡頭正前方，找不到才左右轉動並自動回正（只找寵物、不拍人）。"
                ),
                parse_mode=ParseMode.HTML,
            )

            async def _update_progress(line: str) -> None:
                try:
                    await status_msg.edit_text(line, parse_mode=ParseMode.HTML)
                except Exception:
                    pass

            target_pets = set(self.cfg.pet_profiles.keys())
            found_photos: list[tuple[str, str, bytes, Any]] = []
            found_names: set[str] = set()

            async def _check_angle(cam: _CameraRuntime, angle_short: str) -> bool:
                angle_label = f"{cam.entry.name}・{angle_short}"
                try:
                    img = await asyncio.wait_for(
                        self._capture_snapshot_resilient(
                            cam.entry.key,
                            prefer_fast=(angle_short == "正前方"),
                        ),
                        timeout=30.0,
                    )
                except Exception as exc:
                    logger.warning("找狗掃描 [%s] 截圖失敗：%s", angle_label, exc)
                    return False
                if not self.analyzer.enabled:
                    return False
                vision = await self.analyzer.analyze(
                    [img],
                    zone_hint=f"主動掃描找狗狗（目前角度：{angle_label}）",
                    pet_profiles=self.cfg.pet_profiles,
                    pet_ref_images=self._load_pet_ref_images(),
                    fast_mode=True,
                )
                if vision is None:
                    return False
                if self.cfg.ignore_when_person_present and vision.has_person:
                    logger.info("找狗掃描 [%s] 偵測到人類入鏡，依防拍人設定略過。", angle_label)
                    return False
                if vision.has_pet and vision.matched_pets:
                    now_ts = time.time()
                    self.presence.record_observation(
                        matched_pets=vision.matched_pets,
                        now_ts=now_ts,
                        mark_missing_out_of_view=False,
                        posture=vision.posture,
                        emotion=vision.emotion,
                        activity=vision.activity,
                        summary=vision.summary,
                        location_hint=angle_label,
                    )
                    found_names.update(vision.matched_pets)
                    found_photos.append((cam.entry.key, angle_label, img, vision))
                    return True
                return False

            try:
                # 階段 1：先快速掃完所有鏡頭「正前方」，全部找到就不必轉動任何馬達
                for idx, cam in enumerate(cams, 1):
                    if target_pets and target_pets.issubset(found_names):
                        break
                    found_note = f"\n✅ 已找到：{'、'.join(sorted(found_names))}" if found_names else ""
                    await _update_progress(
                        f"🔍 <b>階段 1/2：快速查看正前方（{idx}/{len(cams)}）</b>\n"
                        f"目前查看：<b>【{html.escape(cam.entry.name)}】</b>正前方...{found_note}"
                    )
                    await _check_angle(cam, "正前方")

                # 階段 2：若仍有目標寵物未出現，再逐台左右轉動尋找並回正
                if not target_pets or not target_pets.issubset(found_names):
                    for idx, cam in enumerate(cams, 1):
                        if target_pets and target_pets.issubset(found_names):
                            break
                        panned_left = False
                        panned_right = False
                        try:
                            found_note = (
                                f"\n✅ 已找到：{'、'.join(sorted(found_names))}" if found_names else ""
                            )
                            await _update_progress(
                                f"🔍 <b>階段 2/2：左右環景掃描（{idx}/{len(cams)}）</b>\n"
                                f"正在轉動 <b>【{html.escape(cam.entry.name)}】</b> 查看左側／右側...{found_note}"
                            )
                            if await cam.ptz.move_step(-0.6, 0.0, duration=0.85):
                                panned_left = True
                                await asyncio.sleep(1.2)
                                await _check_angle(cam, "左側")

                            if panned_left and (not target_pets or not target_pets.issubset(found_names)):
                                if await cam.ptz.move_step(0.6, 0.0, duration=1.70):
                                    panned_right = True
                                    await asyncio.sleep(1.2)
                                    await _check_angle(cam, "右側")
                        finally:
                            if panned_right:
                                await cam.ptz.move_step(-0.6, 0.0, duration=0.85)
                            elif panned_left:
                                await cam.ptz.move_step(0.6, 0.0, duration=0.85)

                now_ts = time.time()
                self.presence.record_observation(
                    matched_pets=sorted(found_names),
                    now_ts=now_ts,
                    mark_missing_out_of_view=True,
                )

                presence_html = self.presence.format_html(now_ts=now_ts, tz=self.tz)
                kb = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("🕹️ 手動轉鏡頭", callback_data="ptz_menu"),
                            InlineKeyboardButton("🔍 再掃描一次", callback_data="ptz:scan_pets"),
                        ]
                    ]
                )

                try:
                    await status_msg.delete()
                except Exception:
                    pass

                if not found_photos:
                    await self._app.bot.send_message(
                        chat_id=chat_id,
                        text=(
                            f"👀 <b>{len(cams)} 台鏡頭掃描完成（已全部回正）</b>\n"
                            "目前各角度都沒有看到目標寵物，可能躲在家具後方、鏡頭死角或畫面內剛好有人入鏡（防拍人保護已略過）。\n\n"
                            f"{presence_html}"
                        ),
                        parse_mode=ParseMode.HTML,
                        reply_markup=kb,
                    )
                    return

                recorded_cams: dict[str, tuple[str, str]] = {}
                for idx, (cam_key, angle, img, vision) in enumerate(found_photos):
                    recorded_cams.setdefault(cam_key, (vision.pet_type or "寵物", angle))
                    tags = [x for x in (vision.posture, vision.emotion, vision.activity) if x]
                    tag_str = "／".join(html.escape(x) for x in tags)
                    lines = [
                        f"🎯 <b>在【{html.escape(angle)}】找到【{html.escape(vision.pet_type)}】！</b>"
                    ]
                    if tag_str:
                        lines.append(f"🐶 狀態：{tag_str}")
                    if vision.summary:
                        lines.append(f"🤖 描述：{html.escape(vision.summary)}")
                    if idx == len(found_photos) - 1:
                        lines.append("")
                        lines.append("<b>🐾 最新在鏡總覽（鏡頭已自動回正）：</b>")
                        lines.append(presence_html)
                        if self.cfg.auto_record_clip:
                            lines.append(
                                f"\n🎬 <b>正在自動錄製現場短片，約 {self.cfg.clip_duration_seconds} 秒後傳送...</b>"
                            )
                    await self._send_photo_safe(
                        chat_id=chat_id,
                        image_bytes=img,
                        filename=f"find_{idx + 1}.jpg",
                        caption="\n".join(lines),
                        parse_mode=ParseMode.HTML,
                        reply_markup=kb if idx == len(found_photos) - 1 else None,
                    )

                if self.cfg.auto_record_clip:
                    for cam_key, (pet_lbl, angle_lbl) in recorded_cams.items():
                        asyncio.create_task(
                            self._record_and_send_clip(
                                None,
                                pet_lbl,
                                angle_lbl,
                                target_chat_id=chat_id,
                                cam_key=cam_key,
                            )
                        )
            except Exception as exc:
                logger.exception("掃描找狗狗過程發生例外")
                try:
                    await status_msg.edit_text(
                        f"⚠️ <b>掃描找狗狗時發生暫時性錯誤</b>：<code>{html.escape(str(exc))}</code>\n請稍後再試一次。",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass

    def _format_today(self, events: list[LiteEventRecord], now: datetime | None = None) -> str:
        cur = now.astimezone(self.tz) if now else datetime.now(self.tz)
        date_str = cur.strftime("%Y-%m-%d")
        presence_html = self.presence.format_html(now_ts=cur.timestamp(), tz=self.tz)
        if not events:
            return (
                f"📊 <b>今日寵物活動統計（{date_str}）</b>\n\n"
                f"<b>🐾 目前在鏡現況：</b>\n{presence_html}\n\n"
                "目前還沒有動態事件紀錄。"
            )

        pet_counts: Counter[str] = Counter()
        emotion_counts: Counter[str] = Counter()
        anomalies: list[LiteEventRecord] = []
        for ev in events:
            # 若同時出現多隻（例如「Natasha、Wanda」），分別計入各自統計次數
            norm_type = self._normalize_pet_display(ev.pet_type)
            parts = [p.strip() for p in norm_type.split("、") if p.strip()]
            for p in parts or [norm_type]:
                pet_counts[p] += 1
            if ev.emotion:
                emotion_counts[ev.emotion] += 1
            if ev.is_anomaly:
                anomalies.append(ev)

        lines = [
            f"📊 <b>今日狗狗活動與狀態統計（{date_str}）</b>",
            f"總計活動：<b>{len(events)}</b> 次"
            + (f"　🚨 異常警示：<b>{len(anomalies)}</b> 次" if anomalies else "　✅ 無異常"),
            "",
            "<b>🐾 目前在鏡現況：</b>",
            presence_html,
            "",
            "<b>🐶 狗狗出現統計：</b>",
        ]
        for k, v in pet_counts.most_common():
            lines.append(f"• {html.escape(k)}：{v} 次")

        if emotion_counts:
            lines.append("")
            lines.append("<b>🧠 今日情緒狀態分布：</b>")
            for k, v in emotion_counts.most_common():
                lines.append(f"• {html.escape(k)}：{v} 次")

        # 獸醫級 7 天健康基準線對比摘要
        health = self.storage.compute_health_summary(
            list(self.cfg.pet_profiles.keys()), now=cur, days=7
        )
        per_pet = health["per_pet"]  # type: ignore[assignment]
        warnings = health["warnings"]  # type: ignore[assignment]
        lines.append("")
        lines.append("<b>🩺 飲食／飲水／如廁健康指標（今日 vs 7日均）：</b>")
        for p_name, data in per_pet.items():  # type: ignore[union-attr]
            t = data["today"]
            avg = data["avg_7d"]
            lines.append(
                f"• <b>{html.escape(str(p_name))}</b>：🍚進食 {t['eat']}({avg['eat']})　"
                f"💧飲水 {t['drink']}({avg['drink']})　🧻如廁 {t['toilet']}({avg['toilet']})　🔊吠叫 {t['bark']}"
            )
        if warnings:
            lines.append("")
            lines.append("<b>⚠️ 7 天基準線異常提醒：</b>")
            for w in warnings[:4]:
                lines.append(f"• {w}")

        if anomalies:
            lines.append("")
            lines.append("<b>🚨 異常紀錄：</b>")
            for ev in anomalies[:3]:
                t_str = datetime.fromtimestamp(ev.timestamp, tz=self.tz).strftime("%H:%M")
                norm_name = self._normalize_pet_display(ev.pet_type)
                lines.append(
                    f"• {t_str} {html.escape(norm_name)}：{html.escape(ev.anomaly_reason or ev.activity)}"
                )

        lines.append("")
        lines.append("<b>🕒 最近 5 筆詳細紀錄：</b>")
        for ev in events[:5]:
            t_str = datetime.fromtimestamp(ev.timestamp, tz=self.tz).strftime("%H:%M")
            tags = [x for x in (ev.posture, ev.emotion, ev.activity) if x]
            detail = f"（{' / '.join(html.escape(x) for x in tags)}）" if tags else ""
            prefix = "🚨 " if ev.is_anomaly else "• "
            norm_name = self._normalize_pet_display(ev.pet_type)
            lines.append(f"{prefix}{t_str} <b>{html.escape(norm_name)}</b>{detail}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 吉卜力陽光小屋・iPhone 直覺分組設定中心（/settings）
    # ------------------------------------------------------------------

    def _ghibli_greeting(self) -> str:
        hour = datetime.now(self.tz).hour
        if 5 <= hour < 11:
            return "☀️ 早安"
        if 11 <= hour < 14:
            return "🌤️ 午安"
        if 14 <= hour < 18:
            return "🍃 午後好"
        if 18 <= hour < 22:
            return "🌅 晚安"
        return "🌙 夜深了"

    async def _send_ghibli_welcome(
        self,
        chat_id: int,
        *,
        headline: str = "",
        extra_note: str = "",
    ) -> None:
        """發送吉卜力風格陽光小屋插畫歡迎卡，並同步刷新底部 iPhone 3×2 快捷列。"""
        if self._app is None:
            return
        pets_str = " ＆ ".join(self.cfg.pet_profiles.keys()) if self.cfg.pet_profiles else "毛孩"
        cams_str = "、".join(c.entry.name for c in self._cams.values())
        mode_str = "🍃 外出守護中" if self.cfg.presence_mode == "away" else "🏡 在家靜音中"
        greeting = self._ghibli_greeting()
        title = headline or f"{greeting}，歡迎回到 <b>陽光毛孩小屋</b> 🏡"
        lines = [
            title,
            "──────────────",
            f"🐾 守護主角：<b>{html.escape(pets_str)}</b>",
            f"📷 守望窗口：{len(self._cams)} 處（{html.escape(cams_str)}）",
            f"🌿 目前模式：{mode_str}",
        ]
        if extra_note:
            lines.append(extra_note)
        lines.extend(
            [
                "",
                "👇 輕觸下方 <b>6 顆快捷按鈕</b> 就能像用 iPhone App 一樣順手看毛孩、拍畫面、翻日記與調整小屋設定！",
            ]
        )
        caption = "\n".join(lines)
        banner = get_ghibli_welcome_banner()
        if banner:
            try:
                await self._send_photo_safe(
                    chat_id=chat_id,
                    image_bytes=banner,
                    filename="ghibli_pet_home.jpg",
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=self._main_icon_keyboard(),
                )
                return
            except Exception:
                logger.warning("傳送吉卜力歡迎插畫失敗，退回文字歡迎訊息")
        await self._app.bot.send_message(
            chat_id=chat_id,
            text=caption,
            parse_mode=ParseMode.HTML,
            reply_markup=self._main_icon_keyboard(),
        )

    def _render_clip_menu(self) -> tuple[str, InlineKeyboardMarkup]:
        rows: list[list[InlineKeyboardButton]] = []
        if len(self._cams) > 1:
            for cam in self._cams.values():
                rows.append(
                    [
                        InlineKeyboardButton(
                            f"🎥 拍【{cam.entry.name}】{self.cfg.clip_duration_seconds} 秒小短片",
                            callback_data=f"rec_cam:{cam.entry.key}",
                        )
                    ]
                )
        else:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"🎥 現拍一段 {self.cfg.clip_duration_seconds} 秒小短片",
                        callback_data="rec_now",
                    )
                ]
            )
        rows.append([InlineKeyboardButton("✨ 剪輯今日毛孩精華縮時", callback_data="highlight:now")])
        rows.append(
            [
                InlineKeyboardButton("📂 重看最近一段", callback_data="last_clip"),
                InlineKeyboardButton("📸 先拍即時照片", callback_data="snap"),
            ]
        )
        text = (
            "🎬 <b>毛孩小影廳</b>\n"
            "──────────────\n"
            "想立刻錄一段現場短片，還是回顧今天剪輯好的精華呢？輕觸下方選項即可："
        )
        return text, InlineKeyboardMarkup(rows)

    def _render_settings(self) -> tuple[str, InlineKeyboardMarkup]:
        """iPhone 設定 App 風格主頁：精簡呈現核心狀態＋4 大直覺分組，不洗版、好上手。"""
        c = self.cfg
        pets_str = " ＆ ".join(c.pet_profiles.keys()) if c.pet_profiles else "毛孩"
        cams_str = "、".join(cam.entry.name for cam in self._cams.values())
        mode_desc = (
            "🍃 <b>外出守護中</b>（自動追蹤・異常提醒）"
            if c.presence_mode == "away"
            else "🏡 <b>在家靜音中</b>（省額度・保留危險圍籬）"
        )
        used_today = self.store.get_today_ai_usage(self._today_str())
        if c.daily_ai_limit > 0:
            h_used, h_cap = self._current_hourly_ai_cap()
            budget_line = f"<b>{used_today}/{c.daily_ai_limit}</b> 次（本小時 {h_used}/{h_cap}）"
        else:
            budget_line = f"<b>{used_today}</b> 次（無上限）"
        pending_cnt = len(self._pending_join_requests)
        pending_tag = f"・📩{pending_cnt}待審" if pending_cnt > 0 else ""

        text = (
            "⚙️ <b>陽光小屋設定</b>\n"
            "──────────────\n"
            f"• 守護狀態：{mode_desc}\n"
            f"• 主角鏡頭：<b>{html.escape(pets_str)}</b> ｜ {len(self._cams)} 處（{html.escape(cams_str)}）\n"
            f"• AI 配速：{budget_line} ｜ <code>{html.escape(self.analyzer.model)}</code>\n"
            f"• 家庭成員：<b>{len(c.allowed_chat_ids)} 位</b>{pending_tag}\n"
            "──────────────\n"
            "💡 像 iPhone 設定一樣，點下方分組進入細調："
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "🏡 切「在家靜音」" if c.presence_mode == "away" else "🍃 切「外出守護」",
                        callback_data="cfg:toggle_mode",
                    ),
                    InlineKeyboardButton("🔍 掃描找毛孩", callback_data="ptz:scan_pets"),
                ],
                [
                    InlineKeyboardButton(
                        "✨ 一鍵省錢耐撐組（2.5 Lite＋24H配速）",
                        callback_data="cfg:preset_budget_safe",
                    )
                ],
                [
                    InlineKeyboardButton("🌿 守護與防爆 ›", callback_data="cfg:cat_guard"),
                    InlineKeyboardButton("🐾 毛孩與安全 ›", callback_data="cfg:cat_pets"),
                ],
                [
                    InlineKeyboardButton(f"📷 鏡頭與錄影 ({len(self._cams)}) ›", callback_data="cfg:cat_cams"),
                    InlineKeyboardButton(
                        f"🏡 家人與系統{pending_tag} ›",
                        callback_data="cfg:cat_home",
                    ),
                ],
            ]
        )
        return text, kb

    def _render_settings_guard(self) -> tuple[str, InlineKeyboardMarkup]:
        """設定分組 1：AI 模型、每日防爆與 24H 配速、巡檢頻率、冷卻、靈敏度與連拍。"""
        c = self.cfg
        used_today = self.store.get_today_ai_usage(self._today_str())
        unit_cost = estimate_call_cost_ntd(self.analyzer.model)
        est_today = used_today * unit_cost
        if c.daily_ai_limit > 0:
            h_used, h_cap = self._current_hourly_ai_cap()
            budget_desc = f"<b>{used_today} / {c.daily_ai_limit} 次</b>（本小時 {h_used}/{h_cap}｜付費約 NT${est_today:.1f}）"
            budget_btn = f"💰 防爆上限 ({c.daily_ai_limit}) ›"
        else:
            budget_desc = f"<b>{used_today} 次 / 無上限</b>（付費約 NT${est_today:.1f}）"
            budget_btn = "💰 防爆上限 (無) ›"
        checkin_desc = f"每 <b>{c.checkin_interval_minutes} 分鐘</b>" if c.checkin_interval_minutes > 0 else "⚪ 關閉"
        breakdown = self._format_ai_breakdown()
        breakdown_line = f"• 消耗來源：{breakdown}\n" if breakdown else ""

        text = (
            "🌿 <b>守護與防爆設定</b>\n"
            "──────────────\n"
            f"• AI 模型：<code>{html.escape(self.analyzer.model)}</code>（約 NT${unit_cost:.2f}/次）\n"
            f"• 今日防爆配速：{budget_desc}\n"
            f"{breakdown_line}"
            f"• 定時巡檢：{checkin_desc}　冷卻：<b>{c.cooldown_seconds} 秒</b>\n"
            f"• 靈敏度：<b>{c.motion_threshold * 100:.1f}%</b>　畫面：{'🎞️ 3連拍' if c.burst_analysis_enabled else '📸 單張'}"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✨ 一鍵省錢耐撐組（2.5 Lite＋2h巡檢＋3分冷卻）",
                        callback_data="cfg:preset_budget_safe",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "⚡ 一鍵高頻追蹤（10分巡檢＋15秒冷卻）",
                        callback_data="cfg:preset_realtime",
                    )
                ],
                [
                    InlineKeyboardButton("🤖 AI 模型 ›", callback_data="cfg:menu_model"),
                    InlineKeyboardButton(budget_btn, callback_data="cfg:menu_budget"),
                ],
                [
                    InlineKeyboardButton("⏱️ 巡檢頻率 ›", callback_data="cfg:menu_checkin"),
                    InlineKeyboardButton("⏳ 冷卻秒數 ›", callback_data="cfg:menu_cd"),
                ],
                [
                    InlineKeyboardButton("🎚️ 靈敏度 ›", callback_data="cfg:menu_sens"),
                    InlineKeyboardButton(
                        f"🎞️ 3連拍：{'開' if c.burst_analysis_enabled else '關'}",
                        callback_data="cfg:toggle_burst",
                    ),
                ],
                [InlineKeyboardButton("‹ 返回小屋設定", callback_data="cfg:main")],
            ]
        )
        return text, kb

    def _render_settings_pets(self) -> tuple[str, InlineKeyboardMarkup]:
        """設定分組 2：狗狗參考照、防拍人隱私、吠叫偵測、危險圍籬、監控區域、離鏡提醒。"""
        c = self.cfg
        ref_count = len(self._load_pet_ref_images())
        pet_total = len(c.pet_profiles)
        danger_labels = [
            self._cams[k].entry.name for k in sorted(c.danger_cameras) if k in self._cams
        ] + [c.zones[k].name for k in sorted(c.danger_zones) if k in c.zones]
        danger_desc = "、".join(danger_labels) if danger_labels else "尚未設定（可設陽台）"
        zones_desc = (
            "、".join(c.zones[k].name if k in c.zones else k for k in sorted(c.watch_zones))
            if c.watch_zones
            else "全畫面守護"
        )
        bark_desc = (
            f"🟢 開啟（{c.bark_db_threshold:.0f} dB / {c.bark_sustained_seconds}秒）"
            if c.bark_detect_enabled
            else "⚪ 關閉"
        )
        oov_desc = f"超過 <b>{c.out_of_view_alert_minutes} 分鐘</b>提醒" if c.out_of_view_alert_minutes > 0 else "⚪ 關閉"
        person_desc = "🟢 有人不拍不錄" if c.ignore_when_person_present else "🟡 僅濾純人影"

        text = (
            "🐾 <b>毛孩與安全保護</b>\n"
            "──────────────\n"
            f"• 認狗參考照：<b>{ref_count}/{pet_total} 隻</b>（辨識更精準）\n"
            f"• 只測寵物：{'🟢 開啟' if c.gemini_filter_pets_only else '⚪ 關閉'}　隱私保護：{person_desc}\n"
            f"• 危險圍籬：{html.escape(danger_desc)}\n"
            f"• 吠叫偵測：{bark_desc}\n"
            f"• 監控區域：{html.escape(zones_desc)}\n"
            f"• 離鏡提醒：{oov_desc}（平安照：{'開' if c.checkin_send_periodic_photo else '關'}）"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(f"🐶 認狗參考照 ({ref_count}/{pet_total}) ›", callback_data="petref:menu"),
                    InlineKeyboardButton(f"⚠️ 危險圍籬 ({len(danger_labels)}) ›", callback_data="danger:menu"),
                ],
                [
                    InlineKeyboardButton(
                        f"🔊 吠叫偵測：{'開' if c.bark_detect_enabled else '關'} ›",
                        callback_data="bark:menu",
                    ),
                    InlineKeyboardButton("📍 監控區域 ›", callback_data="cfg:menu_zones"),
                ],
                [
                    InlineKeyboardButton(
                        f"🐾 只測寵物：{'開' if c.gemini_filter_pets_only else '關'}",
                        callback_data="cfg:toggle_ai",
                    ),
                    InlineKeyboardButton(
                        f"🙈 有人不拍：{'開' if c.ignore_when_person_present else '關'}",
                        callback_data="cfg:toggle_no_person",
                    ),
                ],
                [
                    InlineKeyboardButton("👀 離鏡提醒 ›", callback_data="cfg:menu_oov"),
                    InlineKeyboardButton(
                        f"📋 平安照：{'開' if c.checkin_send_periodic_photo else '關'}",
                        callback_data="cfg:toggle_checkin_photo",
                    ),
                ],
                [InlineKeyboardButton("‹ 返回小屋設定", callback_data="cfg:main")],
            ]
        )
        return text, kb

    def _render_settings_cams(self) -> tuple[str, InlineKeyboardMarkup]:
        """設定分組 3：攝影機管理、雲台旋轉、自動錄影、短片秒數、每日精華與斷線告警。"""
        c = self.cfg
        cams_desc = "、".join(f"{cam.entry.name}({cam.media.current_ip})" for cam in self._cams.values())
        offline_desc = f"斷線 {c.offline_alert_minutes} 分鐘通知" if c.offline_alert_minutes > 0 else "⚪ 關閉"
        text = (
            "📷 <b>鏡頭與錄影設定</b>\n"
            "──────────────\n"
            f"• 守望鏡頭：<b>{len(self._cams)} 台</b>（{html.escape(cams_desc)}）\n"
            f"• 自動錄影：{'🟢 開啟' if c.auto_record_clip else '⚪ 關閉'}（每段 <b>{c.clip_duration_seconds} 秒</b>）\n"
            f"• 每日精華短片：{'🟢 隨日報自動剪輯' if c.daily_highlight_enabled else '⚪ 關閉'}\n"
            f"• 斷線提醒：{offline_desc}"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(f"📷 攝影機管理 ({len(self._cams)}台) ›", callback_data="cams:list"),
                    InlineKeyboardButton("🕹️ 轉動鏡頭 ›", callback_data="ptz_menu"),
                ],
                [
                    InlineKeyboardButton(
                        f"🎥 自動錄影：{'開' if c.auto_record_clip else '關'}",
                        callback_data="cfg:toggle_rec",
                    ),
                    InlineKeyboardButton(f"🎞️ 短片 {c.clip_duration_seconds}秒 ›", callback_data="cfg:menu_len"),
                ],
                [
                    InlineKeyboardButton(
                        f"🎬 每日精華：{'開' if c.daily_highlight_enabled else '關'}",
                        callback_data="cfg:toggle_highlight",
                    ),
                    InlineKeyboardButton(
                        f"📡 斷線告警：{c.offline_alert_minutes}分" if c.offline_alert_minutes > 0 else "📡 斷線告警：關",
                        callback_data="cfg:cycle_offline",
                    ),
                ],
                [InlineKeyboardButton("‹ 返回小屋設定", callback_data="cfg:main")],
            ]
        )
        return text, kb

    def _render_settings_home(self) -> tuple[str, InlineKeyboardMarkup]:
        """設定分組 4：家人共用與核准、小屋系統狀態、AI 測試、GitHub 線上更新。"""
        c = self.cfg
        online_cams = sum(1 for cam in self._cams.values() if cam.stream_connected)
        pending_cnt = len(self._pending_join_requests)
        pending_line = f"（📩 <b>{pending_cnt} 位等待核准</b>）" if pending_cnt > 0 else ""
        text = (
            "🏡 <b>家人與小屋系統</b>\n"
            "──────────────\n"
            f"• 已授權家人：<b>{len(c.allowed_chat_ids)} 位</b>{pending_line}\n"
            f"• 鏡頭連線狀態：<b>{online_cams}/{len(self._cams)} 台</b> 穩定守望中\n"
            f"• 每日溫馨日報：<b>{c.daily_report_time or '關閉'}</b>（可用 <code>/daily 21:00</code> 調整）"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        f"👨‍👩‍👧 家人管理 ({len(c.allowed_chat_ids)}人) ›",
                        callback_data="mem:list",
                    ),
                    InlineKeyboardButton("📡 小屋狀態 ›", callback_data="diag:refresh"),
                ],
                [
                    InlineKeyboardButton("🧪 測試 AI 辨識", callback_data="diag:test_ai"),
                    InlineKeyboardButton("🔄 線上更新 ›", callback_data="upd:check"),
                ],
                [InlineKeyboardButton("‹ 返回小屋設定", callback_data="cfg:main")],
            ]
        )
        return text, kb

    def _main_icon_keyboard(self) -> ReplyKeyboardMarkup:
        """iPhone 單手拇指友善 3×2 吉卜力風格底部快捷列（不換行、零負擔、家人一看就會用）。"""
        mode_btn = "🍃 外出守護" if self.cfg.presence_mode == "away" else "🏡 在家靜音"
        return ReplyKeyboardMarkup(
            [
                [
                    KeyboardButton("🌿 看毛孩"),
                    KeyboardButton("📸 拍即時"),
                    KeyboardButton("🎬 看短片"),
                ],
                [
                    KeyboardButton("📖 成長日記"),
                    KeyboardButton(mode_btn),
                    KeyboardButton("⚙️ 小屋設定"),
                ],
            ],
            resize_keyboard=True,
            is_persistent=True,
            input_field_placeholder="輕觸下方陽光小屋按鈕 🌿",
        )

    # ------------------------------------------------------------------
    # Telegram 指令
    # ------------------------------------------------------------------

    @_authorized_only
    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_chat:
            await self._send_ghibli_welcome(update.effective_chat.id)

    @_authorized_only
    async def cmd_where(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_chat:
            await self._send_live_pet_status(update.effective_chat.id)

    @_authorized_only
    async def cmd_find(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_chat:
            asyncio.create_task(self._run_ptz_find_pets(update.effective_chat.id))

    @_authorized_only
    async def cmd_health(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message:
            text, kb = self._render_health_report_html()
            await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    @_authorized_only
    async def cmd_home(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self.store.set_presence_mode("home")
        if update.message:
            await update.message.reply_text(
                "🏡 <b>已切換「在家靜音中」</b>\n"
                "──────────────\n"
                "家人回家休息時不再打擾，也幫你省下 AI 額度 🌿\n"
                "（仍會默默守護 <b>危險圍籬</b>，隨時也能點「🌿 看毛孩」或「📸 拍即時」查看）",
                parse_mode=ParseMode.HTML,
                reply_markup=self._main_icon_keyboard(),
            )

    @_authorized_only
    async def cmd_away(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self.store.set_presence_mode("away")
        if update.message:
            await update.message.reply_text(
                "🍃 <b>已切換「外出守護中」</b>\n"
                "──────────────\n"
                "出門安心交給小屋守望 🐾\n"
                f"{len(self._cams)} 處鏡頭自動守護、尿尿／異常提醒與 24H 智能配速皆已啟動！",
                parse_mode=ParseMode.HTML,
                reply_markup=self._main_icon_keyboard(),
            )

    @_authorized_only
    async def cmd_highlight(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        if update.message:
            await update.message.reply_text("✨ 正在把今天毛孩的可愛片段剪成精華小電影，稍候約 15~30 秒...")
        asyncio.create_task(self._send_daily_highlight(chat_id=chat_id, notify_empty=True))

    @_authorized_only
    async def handle_icon_menu(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message or not update.message.text:
            return
        label = update.message.text.strip()
        chat_id = update.effective_chat.id  # type: ignore[union-attr]

        icon_labels = {
            # 新版吉卜力 iPhone 3×2 快捷列
            "🌿 看毛孩",
            "📸 拍即時",
            "🎬 看短片",
            "📖 成長日記",
            "🍃 外出守護",
            "🏡 在家靜音",
            "⚙️ 小屋設定",
            # 完整相容舊版按鈕文字
            "🐾 寵物現況",
            "🔍 掃描找狗狗",
            "📷 攝影機",
            "📸 即時畫面",
            "🎬 錄製短片",
            "🕹️ 轉動鏡頭",
            "🐶 今日紀錄",
            "🩺 健康摘要",
            "⚙️ 設定中心",
            "🚗 外出警戒中",
            "🏠 在家靜音中",
            "🔕 靜音 30 分",
            "🔔 恢復通知",
            "🩺 系統狀態",
            "📡 系統狀態",
            "👨‍👩‍👧 家人共用",
            "🔄 線上更新",
        }
        if label in icon_labels:
            self._ip_wizard.pop(chat_id, None)
            self._pending_pet_ref.pop(chat_id, None)

        if label in {"🌿 看毛孩", "🐾 寵物現況"}:
            asyncio.create_task(self._send_live_pet_status(chat_id))
        elif label == "🔍 掃描找狗狗":
            asyncio.create_task(self._run_ptz_find_pets(chat_id))
        elif label == "📷 攝影機":
            await self.cmd_cams(update, context)
        elif label in {"📸 拍即時", "📸 即時畫面"}:
            asyncio.create_task(self._send_snap(chat_id))
        elif label in {"🎬 看短片", "🎬 錄製短片"}:
            text, kb = self._render_clip_menu()
            await update.message.reply_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
        elif label == "🕹️ 轉動鏡頭":
            await self.cmd_ptz(update, context)
        elif label in {"📖 成長日記", "🐶 今日紀錄"}:
            await self.cmd_today(update, context)
        elif label == "🩺 健康摘要":
            await self.cmd_health(update, context)
        elif label in {"⚙️ 小屋設定", "⚙️ 設定中心"}:
            await self.cmd_settings(update, context)
        elif label in {"🍃 外出守護", "🚗 外出警戒中"}:
            await self.cmd_home(update, context)
        elif label in {"🏡 在家靜音", "🏠 在家靜音中"}:
            await self.cmd_away(update, context)
        elif label == "🔕 靜音 30 分":
            self._muted_until = time.time() + 30 * 60
            until_str = datetime.fromtimestamp(self._muted_until, tz=self.tz).strftime("%H:%M")
            await update.message.reply_text(
                f"🔕 已安靜 <b>30 分鐘</b>（至 {until_str}），隨時點「🔔 恢復通知」即可解除。",
                parse_mode=ParseMode.HTML,
                reply_markup=self._main_icon_keyboard(),
            )
        elif label == "🔔 恢復通知":
            self._muted_until = 0.0
            await update.message.reply_text(
                "🔔 已恢復即時守護通知！",
                reply_markup=self._main_icon_keyboard(),
            )
        elif label in {"🩺 系統狀態", "📡 系統狀態"}:
            await self.cmd_status(update, context)
        elif label == "👨‍👩‍👧 家人共用":
            await self.cmd_members(update, context)
        elif label == "🔄 線上更新":
            await self.cmd_update(update, context)
        elif chat_id in self._ip_wizard:
            await self._handle_wizard_text(chat_id, label, update.message)

    @_authorized_only
    async def cmd_settings(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        text, kb = self._render_settings()
        if update.message:
            await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    @_authorized_only
    async def cmd_snap(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        if context.args:
            q = context.args[0].strip()
            cam = self._get_cam(q)
            if cam is None:
                if update.message:
                    await update.message.reply_text(
                        f"❌ 找不到攝影機「{html.escape(q)}」，請輸入 /cams 查看名單。",
                        parse_mode=ParseMode.HTML,
                    )
                return
            await self._send_snap(chat_id, cam_key=cam.entry.key)
            return
        await self._send_snap(chat_id)

    async def _send_snap(self, chat_id: int, cam_key: str | None = None) -> None:
        if self._app is None:
            return
        if cam_key:
            cam = self._get_cam(cam_key)
            targets = [cam] if cam is not None else [self._primary_cam()]
        else:
            targets = list(self._cams.values())

        status_msg = None
        try:
            status_msg = await self._app.bot.send_message(
                chat_id=chat_id,
                text=f"📸 正在為你拍下 <b>{len(targets)} 處</b>小屋即時畫面...",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass

        async def _snap_one(cam: _CameraRuntime) -> None:
            assert self._app is not None
            try:
                img = await asyncio.wait_for(
                    self._capture_snapshot_resilient(cam.entry.key), timeout=45.0
                )
                snap_kb = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("🕹️ 轉動鏡頭", callback_data=f"ptz_sel:{cam.entry.key}"),
                            InlineKeyboardButton("🎬 錄這台", callback_data=f"rec_cam:{cam.entry.key}"),
                            InlineKeyboardButton("🔍 找毛孩", callback_data="ptz:scan_pets"),
                        ]
                    ]
                )
                await self._send_photo_safe(
                    chat_id=chat_id,
                    image_bytes=img,
                    filename=f"tapo_live_{cam.entry.key}.jpg",
                    caption=f"🌿 【{cam.entry.name}】此刻窗邊畫面",
                    parse_mode=None,
                    reply_markup=snap_kb,
                )
            except asyncio.TimeoutError:
                await self._app.bot.send_message(
                    chat_id=chat_id,
                    text=f"❌ 【{cam.entry.name}】擷取逾時（超過 45 秒無回應）",
                )
            except Exception as exc:
                await self._app.bot.send_message(
                    chat_id=chat_id,
                    text=f"❌ 【{cam.entry.name}】擷取即時畫面失敗：{exc}",
                )

        await asyncio.gather(*(_snap_one(c) for c in targets))
        if status_msg is not None:
            try:
                await status_msg.delete()
            except Exception:
                pass

    @_authorized_only
    async def cmd_clip(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        if context.args and context.args[0].lower() == "now":
            cam = self._get_cam(context.args[1]) if len(context.args) > 1 else self._primary_cam()
            if cam is None:
                await self._app.bot.send_message(chat_id=chat_id, text="❌ 找不到指定攝影機，請輸入 /cams 查看名單。")  # type: ignore[union-attr]
                return
            await self._app.bot.send_message(chat_id=chat_id, text=f"🎬 正在錄製【{cam.entry.name}】最新短片，請稍候...")  # type: ignore[union-attr]
            asyncio.create_task(
                self._record_and_send_clip(
                    None, "手動錄製", cam.entry.name, target_chat_id=chat_id, cam_key=cam.entry.key
                )
            )
            return
        latest = self.storage.get_latest_clip()
        if not latest or not Path(latest.clip_path).exists():
            cam = self._primary_cam()
            await self._app.bot.send_message(  # type: ignore[union-attr]
                chat_id=chat_id,
                text=f"📭 尚無已存短片，正在為你即時錄製一段【{cam.entry.name}】新短片...",
            )
            asyncio.create_task(
                self._record_and_send_clip(
                    None, "手動錄製", cam.entry.name, target_chat_id=chat_id, cam_key=cam.entry.key
                )
            )
            return
        p = Path(latest.clip_path)
        await self._send_video_safe(
            recipients=[chat_id],
            video_path=p,
            caption=f"🎬 最近一次短片：<code>{html.escape(p.name)}</code>",
        )

    @_authorized_only
    async def cmd_today(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message:
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("🩺 7天健康本 ›", callback_data="health:show"),
                        InlineKeyboardButton("✨ 今日精華短片", callback_data="highlight:now"),
                    ],
                    [
                        InlineKeyboardButton("🌿 看看毛孩現在", callback_data="pet:status_now"),
                        InlineKeyboardButton("🔍 左右找毛孩", callback_data="ptz:scan_pets"),
                    ],
                ]
            )
            await update.message.reply_text(
                self._format_today(self.storage.get_today_events()),
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )

    @_authorized_only
    async def cmd_ptz(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        cam = self._get_cam(context.args[0]) if context.args else self._primary_cam()
        if cam is None:
            await update.message.reply_text("❌ 找不到指定攝影機，請輸入 /cams 查看名單。")
            return
        await update.message.reply_text(
            self._ptz_header(cam),
            parse_mode=ParseMode.HTML,
            reply_markup=self._ptz_kb(cam.entry.key),
        )

    def _ptz_header(self, cam: _CameraRuntime) -> str:
        if len(self._cams) > 1:
            return (
                f"🕹️ <b>Tapo 雲台旋轉控制（直連 ONVIF）</b>\n"
                f"目前控制：<b>【{html.escape(cam.entry.name)}】</b>（<code>{html.escape(cam.media.current_ip)}</code>）"
            )
        return f"🕹️ <b>Tapo 雲台旋轉控制（【{html.escape(cam.entry.name)}】直連 ONVIF）</b>"

    def _ptz_kb(self, selected_key: str | None = None) -> InlineKeyboardMarkup:
        cam = self._get_cam(selected_key) or self._primary_cam()
        key = cam.entry.key
        rows: list[list[InlineKeyboardButton]] = []
        if len(self._cams) > 1:
            cam_buttons = [
                InlineKeyboardButton(
                    f"{'✅ ' if k == key else '📷 '}{c.entry.name}",
                    callback_data=f"ptz_sel:{k}",
                )
                for k, c in self._cams.items()
            ]
            for i in range(0, len(cam_buttons), 3):
                rows.append(cam_buttons[i : i + 3])
        rows.extend(
            [
                [InlineKeyboardButton("⬆️ 上", callback_data=f"ptz_cam:{key}:0:0.5")],
                [
                    InlineKeyboardButton("⬅️ 左", callback_data=f"ptz_cam:{key}:-0.5:0"),
                    InlineKeyboardButton("📸 拍一張", callback_data=f"snap_cam:{key}"),
                    InlineKeyboardButton("➡️ 右", callback_data=f"ptz_cam:{key}:0.5:0"),
                ],
                [InlineKeyboardButton("⬇️ 下", callback_data=f"ptz_cam:{key}:0:-0.5")],
            ]
        )
        return InlineKeyboardMarkup(rows)

    @_authorized_only
    async def cmd_mute(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        mins = 30
        if context.args:
            try:
                mins = max(1, min(1440, int(context.args[0])))
            except ValueError:
                pass
        self._muted_until = time.time() + mins * 60
        until_str = datetime.fromtimestamp(self._muted_until, tz=self.tz).strftime("%H:%M")
        if update.message:
            await update.message.reply_text(f"🔕 已靜音 {mins} 分鐘（至 {until_str}），輸入 /unmute 可立即恢復。")

    @_authorized_only
    async def cmd_unmute(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._muted_until = 0.0
        if update.message:
            await update.message.reply_text("🔔 已恢復寵物即時推播通知！")

    @_authorized_only
    async def cmd_daily(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        if not context.args:
            await update.message.reply_text(
                f"📅 目前每日日報：<b>{self.cfg.daily_report_time or '關閉'}</b>\n用法：<code>/daily 21:00</code> 或 <code>/daily off</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        arg = context.args[0].strip().lower()
        if arg in {"off", "0", "none", "關閉"}:
            self.cfg.daily_report_time = ""
            self.store.save()
            await update.message.reply_text("🔕 已關閉每日定時日報。")
            return
        if not HHMM_PATTERN.match(arg):
            await update.message.reply_text("❌ 請使用 24 小時制格式，例如 <code>/daily 21:00</code>", parse_mode=ParseMode.HTML)
            return
        self.cfg.daily_report_time = arg
        self.store.save()
        await update.message.reply_text(f"✅ 已設定每天 <b>{arg}</b> 自動推播寵物日報！", parse_mode=ParseMode.HTML)

    async def _handle_unauthorized_access(self, update: Update) -> None:
        """未授權使用者按 /start 或發訊息時，自動通知主管理員並附「✅ 一鍵核准／❌ 拒絕」按鈕。"""
        chat = update.effective_chat
        if update.callback_query is not None:
            try:
                await update.callback_query.answer("⛔ 權限不足，請先按 /start 申請加入家庭名單。", show_alert=True)
            except Exception:
                pass
            return
        if chat is None or update.message is None:
            return

        user = update.effective_user
        chat_type = getattr(chat, "type", "private") or "private"
        chat_title = (getattr(chat, "title", "") or "").strip()
        if chat_type != "private" and chat_title:
            display_name = f"群組「{chat_title}」"
        elif user is not None:
            full = " ".join(
                p for p in [getattr(user, "first_name", "") or "", getattr(user, "last_name", "") or ""] if p
            ).strip()
            display_name = full or (getattr(user, "username", "") or f"成員 {chat.id}")
        else:
            display_name = f"成員 {chat.id}"
        username = (getattr(user, "username", "") or "").strip() if user is not None else ""
        uname_str = f"（@{username}）" if username else ""

        now = time.time()
        existing = self._pending_join_requests.get(chat.id)
        if existing and (now - float(existing.get("ts", 0.0))) < 300.0:
            await update.message.reply_text(
                "⏳ <b>已送出加入申請，請等待管理員按下「✅ 核准」</b>\n"
                f"（你的 Chat ID：<code>{chat.id}</code>）",
                parse_mode=ParseMode.HTML,
            )
            return

        if len(self._pending_join_requests) >= 50:
            oldest_key = min(
                self._pending_join_requests,
                key=lambda k: float(self._pending_join_requests[k].get("ts", 0.0)),
            )
            self._pending_join_requests.pop(oldest_key, None)

        self._pending_join_requests[chat.id] = {
            "name": display_name,
            "username": username,
            "chat_type": chat_type,
            "ts": now,
        }

        await update.message.reply_text(
            "👋 <b>已為你送出家庭成員加入申請！</b>\n"
            "等管理員在 Telegram 按下「✅ 核准」後，你就會立刻收到通知並啟用底部快捷按鈕。\n"
            f"（你的 Chat ID：<code>{chat.id}</code>）",
            parse_mode=ParseMode.HTML,
        )

        if self._app is not None:
            admin_id = self.settings.telegram_chat_id
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("✅ 核准加入", callback_data=f"mem:approve:{chat.id}"),
                        InlineKeyboardButton("❌ 拒絕", callback_data=f"mem:deny:{chat.id}"),
                    ]
                ]
            )
            admin_msg = (
                "👤 <b>收到新的家人加入申請！</b>\n"
                f"• 申請對象：<b>{html.escape(display_name)}</b>{html.escape(uname_str)}\n"
                f"• Chat ID：<code>{chat.id}</code>\n\n"
                "按下下方 <b>「✅ 核准加入」</b> 後，對方手機會立刻開通並自動顯示寵物監控快捷選單！"
            )
            try:
                await self._app.bot.send_message(
                    chat_id=admin_id,
                    text=admin_msg,
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                )
            except Exception:
                logger.exception("傳送家人加入申請給主管理員失敗")

    def _render_members(self, viewer_chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
        is_admin = viewer_chat_id == self.settings.telegram_chat_id
        member_lines = [
            f"• <code>{cid}</code>{'（👑 主管理員）' if cid == self.settings.telegram_chat_id else ''}"
            for cid in sorted(self.cfg.allowed_chat_ids)
        ]
        lines = [
            f"👨‍👩‍👧‍👦 <b>已授權家庭成員名單（共 {len(self.cfg.allowed_chat_ids)} 位）</b>",
            *member_lines,
        ]
        rows: list[list[InlineKeyboardButton]] = []

        if is_admin and self._pending_join_requests:
            lines.append("")
            lines.append(f"📩 <b>待核准申請（{len(self._pending_join_requests)} 筆）：</b>")
            for req_id, info in list(self._pending_join_requests.items())[:8]:
                r_name = str(info.get("name") or req_id)
                lines.append(f"• <b>{html.escape(r_name)}</b>（<code>{req_id}</code>）")
                rows.append(
                    [
                        InlineKeyboardButton(f"✅ 核准 {r_name[:12]}", callback_data=f"mem:approve:{req_id}"),
                        InlineKeyboardButton("❌ 拒絕", callback_data=f"mem:deny:{req_id}"),
                    ]
                )

        if is_admin:
            for cid in sorted(self.cfg.allowed_chat_ids):
                if cid == self.settings.telegram_chat_id:
                    continue
                rows.append(
                    [InlineKeyboardButton(f"🗑️ 移除成員 {cid}", callback_data=f"mem:del:{cid}")]
                )

        lines.append("")
        lines.append(
            "💡 <b>最簡單邀請方式（免查 ID）：</b>\n"
            "把本機器人名片分享給家人，請家人點開按「<b>開始 / Start</b>」，"
            "主管理員的聊天室就會立刻跳出「<b>✅ 核准加入</b>」按鈕，按一下馬上開通！\n"
            "（也支援手動指令：<code>/addmember ID</code> ／ <code>/removemember ID</code>）"
        )
        rows.append(
            [
                InlineKeyboardButton("🔄 重新整理", callback_data="mem:list"),
                InlineKeyboardButton("⬅️ 返回設定中心", callback_data="cfg:main"),
            ]
        )
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    @_authorized_only
    async def cmd_members(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message or not update.effective_chat:
            return
        text, kb = self._render_members(update.effective_chat.id)
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    @_authorized_only
    async def cmd_addmember(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message or not context.args:
            if update.message:
                await update.message.reply_text("用法：<code>/addmember 數字ChatID</code>", parse_mode=ParseMode.HTML)
            return
        try:
            cid = int(context.args[0].strip())
        except ValueError:
            await update.message.reply_text("❌ Chat ID 須為數字。")
            return
        added = self.store.add_member(cid)
        await update.message.reply_text(
            f"✅ 已加入授權名單：<code>{cid}</code>" if added else f"ℹ️ <code>{cid}</code> 已在名單中。",
            parse_mode=ParseMode.HTML,
        )

    @_authorized_only
    async def cmd_removemember(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message or not context.args:
            if update.message:
                await update.message.reply_text("用法：<code>/removemember 數字ChatID</code>", parse_mode=ParseMode.HTML)
            return
        try:
            cid = int(context.args[0].strip())
        except ValueError:
            await update.message.reply_text("❌ Chat ID 須為數字。")
            return
        ok = self.store.remove_member(cid)
        await update.message.reply_text(
            f"✅ 已移除 <code>{cid}</code>" if ok else "⚠️ 無法移除（找不到或為主管理員）。",
            parse_mode=ParseMode.HTML,
        )

    @_authorized_only
    async def cmd_setzone(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        if len(context.args) < 2 or ":" not in context.args[0]:
            await update.message.reply_text(
                "📍 <b>自訂監控區域（百分比座標 x1,y1,x2,y2）</b>\n"
                "範例：<code>/setzone litter_box:貓砂盆 0,50,40,100</code>\n"
                "（代表畫面左下角：X 從 0%~40%、Y 從 50%~100%）",
                parse_mode=ParseMode.HTML,
            )
            return
        key, name = context.args[0].split(":", 1)
        try:
            x1, y1, x2, y2 = [float(v.strip()) / 100.0 for v in context.args[1].split(",")]
        except Exception:
            await update.message.reply_text("❌ 座標格式錯誤，請輸入 4 個 0~100 數字，例如 `0,50,40,100`")
            return
        zr = ZoneRect(key.strip().lower(), name.strip(), x1, y1, x2, y2)
        self.store.upsert_zone(zr)
        await update.message.reply_text(
            f"✅ 已儲存區域 <b>{html.escape(zr.name)}</b>（<code>{html.escape(zr.key)}</code>），可至 /settings → 監控區域勾選啟用！",
            parse_mode=ParseMode.HTML,
        )

    @_authorized_only
    async def cmd_setpets(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        raw_arg = " ".join(context.args).strip()
        if not raw_arg:
            lines = ["🐶 <b>目前鎖定辨識的目標寵物：</b>"]
            for name, desc in self.cfg.pet_profiles.items():
                lines.append(f"• <b>{html.escape(name)}</b>：{html.escape(desc)}")
            lines.append(
                "\n修改範例：<code>/setpets Natasha:白色毛色的狗狗,Wanda:黃色或米黃色毛色的狗狗</code>\n"
                "重設預設：<code>/setpets reset</code>"
            )
            await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)
            return

        if raw_arg.lower() == "reset":
            self.store.set_pet_profiles(dict(DEFAULT_PET_PROFILES))
            self.presence.sync_profiles(list(self.cfg.pet_profiles.keys()))
            await update.message.reply_text("✅ 已重設鎖定目標為：<b>Natasha</b>、<b>Wanda</b>。", parse_mode=ParseMode.HTML)
            return

        parsed: dict[str, str] = {}
        for item in raw_arg.replace("，", ",").split(","):
            item = item.strip()
            if not item:
                continue
            sep = "：" if "：" in item and ":" not in item else ":"
            if sep not in item:
                await update.message.reply_text(
                    "❌ 格式錯誤，請用 <code>名稱:特徵</code> 並以逗號分隔，例如：\n"
                    "<code>/setpets Natasha:白色毛色的狗狗,Wanda:黃色或米黃色毛色的狗狗</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            name, desc = item.split(sep, 1)
            if name.strip() and desc.strip():
                parsed[name.strip()] = desc.strip()

        if not parsed:
            await update.message.reply_text("❌ 未解析到有效的寵物名稱與特徵。")
            return

        self.store.set_pet_profiles(parsed)
        self.presence.sync_profiles(list(self.cfg.pet_profiles.keys()))
        summary = "、".join(f"<b>{html.escape(k)}</b>（{html.escape(v)}）" for k, v in parsed.items())
        await update.message.reply_text(
            f"✅ 已更新鎖定辨識目標並立即生效：{summary}",
            parse_mode=ParseMode.HTML,
        )

    @_authorized_only
    async def cmd_setkey(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        try:
            await update.message.delete()
        except Exception:
            pass
        if not context.args:
            await update.effective_chat.send_message(  # type: ignore[union-attr]
                "用法：<code>/setkey 你的GEMINI_API_KEY</code> 或 <code>/setkey off</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        val = context.args[0].strip()
        if val.lower() in {"off", "none", "clear"}:
            self.cfg.gemini_api_key = ""
            self.analyzer.api_key = ""
            self.store.save()
            await update.effective_chat.send_message("⚪ 已關閉 Gemini AI 行為判讀。")  # type: ignore[union-attr]
            return
        self.cfg.gemini_api_key = val
        self.analyzer.api_key = val
        self._missing_key_warned = False
        self.store.save()
        await update.effective_chat.send_message("✅ 已更新 Gemini API Key 並啟用純寵物偵測與行為辨識（原訊息已自動刪除保護）。")  # type: ignore[union-attr]

    def _render_cameras(self) -> tuple[str, InlineKeyboardMarkup]:
        now_ts = time.time()
        lines = [f"📷 <b>已設定的 Tapo 攝影機清單（共 {len(self._cams)} 台）</b>", ""]
        for key, cam in self._cams.items():
            if cam.stream_connected and cam.last_frame_ts > 0:
                age = max(0, int(now_ts - cam.last_frame_ts))
                state_str = f"🟢 作動中（{cam.frames_received:,} 幀，{age} 秒前）"
            elif cam.stream_connected:
                state_str = "🟢 連線正常"
            else:
                state_str = "🟡 連線中 / 重連中"
            acct_str = "獨立帳密" if cam.entry.user else "共用主帳密"
            lines.append(
                f"• <b>{html.escape(cam.entry.name)}</b>（<code>{html.escape(key)}</code>）\n"
                f"  IP：<code>{html.escape(cam.media.current_ip)}</code> ｜ {acct_str} ｜ {state_str}"
            )
        lines.extend(
            [
                "",
                "👇 直接點下方<b>按鍵</b>即可自動掃描區網 C200、按鍵輸入新 IP、修改 IP、改名或移除（免打指令）！",
            ]
        )
        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton("🔍 自動掃描區網 C200", callback_data="cams:scan_lan"),
                InlineKeyboardButton("🔢 按鍵加入新 IP", callback_data="cams:add_kp"),
            ],
            [
                InlineKeyboardButton("📡 按鍵修改 IP", callback_data="cams:ip_menu"),
                InlineKeyboardButton("✏️ 鏡頭改名", callback_data="cams:ren_menu"),
            ],
        ]
        if len(self._cams) > 1:
            rows.append(
                [
                    InlineKeyboardButton("📸 全部拍一張", callback_data="snap"),
                    InlineKeyboardButton("🗑️ 移除鏡頭", callback_data="cams:del_menu"),
                ]
            )
        else:
            rows.append(
                [
                    InlineKeyboardButton("📸 拍一張", callback_data="snap"),
                    InlineKeyboardButton("🕹️ 轉動鏡頭", callback_data="ptz_menu"),
                ]
            )
        rows.append(
            [
                InlineKeyboardButton("🔄 重新整理", callback_data="cams:list"),
                InlineKeyboardButton("⬅️ 返回設定", callback_data="cfg:main"),
            ]
        )
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    def _start_ip_keypad(
        self,
        chat_id: int,
        *,
        mode: str,
        target_key: str = "",
        initial_ip: str | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        prefix = self._default_subnet_prefix()
        self._ip_wizard[chat_id] = {
            "mode": mode,
            "target_key": target_key,
            "ip_buf": prefix if initial_ip is None else initial_ip,
            "stage": "keypad",
        }
        return self._render_ip_keypad(chat_id)

    def _render_ip_keypad(self, chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
        wiz = self._ip_wizard.get(chat_id)
        if not wiz:
            return self._render_cameras()
        buf = str(wiz.get("ip_buf", ""))
        mode = wiz.get("mode", "add")
        if mode == "setip":
            cam = self._get_cam(wiz.get("target_key")) or self._primary_cam()
            header = f"📡 <b>按鍵修改【{html.escape(cam.entry.name)}】的 IP</b>\n（原 IP：<code>{html.escape(cam.media.current_ip)}</code>）"
            ok_label = "✅ 確定修改 IP"
        else:
            header = "🔢 <b>按鍵輸入新攝影機 IP</b>\n（已自動預填網段，直接點最後幾碼即可！）"
            ok_label = "✅ 下一步：選名稱"

        valid_tag = "🟢 格式正確" if _is_valid_ipv4(buf) else "⌨️ 請繼續點數字"
        text = (
            f"{header}\n\n"
            f"目前輸入：<code>{html.escape(buf or '(空白)')}▌</code>　（{valid_tag}）\n"
            "💡 也可直接打最後一碼送出（例如輸入 <code>36</code>）"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("1", callback_data="kp:d:1"),
                    InlineKeyboardButton("2", callback_data="kp:d:2"),
                    InlineKeyboardButton("3", callback_data="kp:d:3"),
                ],
                [
                    InlineKeyboardButton("4", callback_data="kp:d:4"),
                    InlineKeyboardButton("5", callback_data="kp:d:5"),
                    InlineKeyboardButton("6", callback_data="kp:d:6"),
                ],
                [
                    InlineKeyboardButton("7", callback_data="kp:d:7"),
                    InlineKeyboardButton("8", callback_data="kp:d:8"),
                    InlineKeyboardButton("9", callback_data="kp:d:9"),
                ],
                [
                    InlineKeyboardButton(".", callback_data="kp:dot"),
                    InlineKeyboardButton("0", callback_data="kp:d:0"),
                    InlineKeyboardButton("⌫ 退格", callback_data="kp:bs"),
                ],
                [
                    InlineKeyboardButton("↩️ 重設網段", callback_data="kp:pfx"),
                    InlineKeyboardButton("🔄 清空全部", callback_data="kp:clr"),
                ],
                [
                    InlineKeyboardButton(ok_label, callback_data="kp:ok"),
                    InlineKeyboardButton("❌ 取消", callback_data="kp:cancel"),
                ],
            ]
        )
        return text, kb

    def _render_name_picker(
        self,
        *,
        mode: str,
        ip: str = "",
        target_key: str = "",
    ) -> tuple[str, InlineKeyboardMarkup]:
        if mode == "rename":
            cam = self._get_cam(target_key) or self._primary_cam()
            text = (
                f"✏️ <b>選擇【{html.escape(cam.entry.name)}】的新名稱</b>\n"
                f"📡 IP：<code>{html.escape(cam.media.current_ip)}</code>\n\n"
                "請直接點下方按鈕，或點「✏️ 自己打名稱」輸入自訂名字："
            )
        else:
            text = (
                "🏷️ <b>請選擇這台新攝影機的位置名稱</b>\n"
                f"📡 IP：<code>{html.escape(ip)}</code>\n\n"
                "請直接點下方按鈕，或點「✏️ 自己打名稱」輸入自訂名字："
            )
        rows: list[list[InlineKeyboardButton]] = []
        buf_row: list[InlineKeyboardButton] = []
        for idx, (icon, name) in enumerate(PRESET_CAMERA_NAMES):
            buf_row.append(InlineKeyboardButton(f"{icon} {name}", callback_data=f"camname:{idx}"))
            if len(buf_row) == 3:
                rows.append(buf_row)
                buf_row = []
        if buf_row:
            rows.append(buf_row)
        rows.append(
            [
                InlineKeyboardButton("✏️ 自己打名稱", callback_data="camname:custom"),
                InlineKeyboardButton("❌ 取消", callback_data="kp:cancel"),
            ]
        )
        return text, InlineKeyboardMarkup(rows)

    async def _upsert_and_test_camera(
        self,
        *,
        name: str,
        ip: str,
        key: str | None = None,
        user: str = "",
        password: str = "",
    ) -> tuple[CameraEntry, bool, str, bool]:
        existed = self.store.find_camera(key or name) is not None
        entry = self.store.upsert_camera(
            name=name, ip=ip, key=key, user=user, password=password
        )
        if entry.key in self._cams:
            cam = self._cams[entry.key]
            cam.entry = entry
            cam.media.camera = entry
            cam.ptz.camera = entry
            self._restart_camera_stream(cam)
        else:
            cam = self._build_camera_runtime(entry)
            self._cams[entry.key] = cam
            self._start_camera_monitor(entry.key)

        ok, err, _ = await cam.media.probe_rtsp_status("stream1", timeout=3.0)
        return entry, ok, err, existed

    def _format_camera_saved_result(
        self,
        entry: CameraEntry,
        ok: bool,
        err: str,
        *,
        existed: bool,
        password_deleted: bool = False,
    ) -> tuple[str, InlineKeyboardMarkup]:
        status_note = (
            "🟢 554 埠連線測試成功，已立即開始 1-FPS 背景純寵物監控！"
            if ok
            else f"⚠️ 已儲存並啟動重連，但 554 埠暫時連不上：{err}"
        )
        pwd_note = "\n🔒（含獨立密碼的原訊息已自動刪除保護）" if password_deleted else ""
        action_word = "更新" if existed else "新增"
        text = (
            f"✅ 已{action_word}攝影機 <b>【{html.escape(entry.name)}】</b>（<code>{html.escape(entry.key)}</code> / <code>{html.escape(entry.ip)}</code>）\n"
            f"{html.escape(status_note)}{pwd_note}\n\n"
            f"📷 目前共有 <b>{len(self._cams)} 台</b>攝影機同時監控中！"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(f"📸 拍【{entry.name}】畫面測試", callback_data=f"snap_cam:{entry.key}"),
                    InlineKeyboardButton("📸 全部拍一張", callback_data="snap"),
                ],
                [
                    InlineKeyboardButton("📷 攝影機清單", callback_data="cams:list"),
                    InlineKeyboardButton("🐾 查寵物現況", callback_data="pet:status_now"),
                ],
            ]
        )
        return text, kb

    async def _run_lan_scan_ui(
        self,
        chat_id: int,
        edit_msg: Any = None,
        *,
        target_key: str = "",
    ) -> None:
        if self._app is None:
            return
        prefix = self._default_subnet_prefix().rstrip(".")
        scanning_text = (
            f"🔍 <b>正在自動掃描區網 <code>{html.escape(prefix)}.1~254</code> 的 Tapo 攝影機...</b>\n"
            "約需 3 秒，掃描完成後會直接顯示可點選的 IP 按鍵！"
        )
        msg_obj = edit_msg
        if msg_obj is not None:
            try:
                await msg_obj.edit_text(scanning_text, parse_mode=ParseMode.HTML)
            except Exception:
                msg_obj = await self._app.bot.send_message(
                    chat_id=chat_id, text=scanning_text, parse_mode=ParseMode.HTML
                )
        else:
            msg_obj = await self._app.bot.send_message(
                chat_id=chat_id, text=scanning_text, parse_mode=ParseMode.HTML
            )

        found = await scan_lan_tapo_cameras(
            prefix,
            rtsp_port=self.settings.tapo_rtsp_port,
            onvif_port=self.settings.tapo_onvif_port,
        )
        existing_ips = {c.media.current_ip: c.entry.name for c in self._cams.values()}

        rows: list[list[InlineKeyboardButton]] = []
        if target_key:
            cam = self._get_cam(target_key) or self._primary_cam()
            lines = [
                f"🔍 <b>區網掃描完成（要套用至【{html.escape(cam.entry.name)}】）</b>",
                f"網段：<code>{html.escape(prefix)}.x</code>，共偵測到 <b>{len(found)}</b> 台攝影機裝置：",
                "",
            ]
            for ip, is_tapo in found:
                tag = "Tapo C200" if is_tapo else "RTSP"
                used_by = existing_ips.get(ip)
                note = f"（目前為 {used_by}）" if used_by else "（✨ 新裝置）"
                lines.append(f"• <code>{ip}</code> — {tag} {note}")
                rows.append(
                    [
                        InlineKeyboardButton(
                            f"📡 套用 {ip}（{tag}）",
                            callback_data=f"scan_set:{cam.entry.key}:{ip}",
                        )
                    ]
                )
            if not found:
                lines.append("⚠️ 未掃描到開放 554 埠的攝影機，請確認新 C200 已在 Tapo App 建立「攝影機帳號」並連上同一個 Wi-Fi。")
            rows.append(
                [
                    InlineKeyboardButton("🔢 改用按鍵輸入 IP", callback_data=f"cams:ip_kp:{cam.entry.key}"),
                    InlineKeyboardButton("🔄 重新掃描", callback_data=f"cams:scan_for:{cam.entry.key}"),
                ]
            )
        else:
            new_devices = [(ip, is_tapo) for ip, is_tapo in found if ip not in existing_ips]
            lines = [
                f"🔍 <b>區網掃描完成（<code>{html.escape(prefix)}.x</code>）</b>",
                f"共偵測到 <b>{len(found)}</b> 台攝影機（其中 <b>{len(new_devices)}</b> 台為新鏡頭）：",
                "",
            ]
            for ip, is_tapo in found:
                tag = "Tapo C200" if is_tapo else "RTSP"
                if ip in existing_ips:
                    lines.append(f"• <code>{ip}</code> — {tag}（✅ 已加入：{html.escape(existing_ips[ip])}）")
                else:
                    lines.append(f"• <code>{ip}</code> — {tag}（✨ <b>可一鍵加入</b>）")
                    rows.append(
                        [
                            InlineKeyboardButton(
                                f"➕ 一鍵加入 {ip}（{tag}）",
                                callback_data=f"scan_add:{ip}",
                            )
                        ]
                    )
            if not new_devices:
                lines.append("")
                lines.append("💡 若剛插電或還沒看到新鏡頭，可點「🔢 改用按鍵輸入 IP」直接按數字加入，或先在 Tapo App 設定好「攝影機帳號」後再重新掃描。")
            rows.append(
                [
                    InlineKeyboardButton("🔢 改用按鍵輸入 IP", callback_data="cams:add_kp"),
                    InlineKeyboardButton("🔄 重新掃描", callback_data="cams:scan_lan"),
                ]
            )
        rows.append([InlineKeyboardButton("⬅️ 返回攝影機清單", callback_data="cams:list")])
        kb = InlineKeyboardMarkup(rows)
        try:
            await msg_obj.edit_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=kb)
        except Exception:
            await self._app.bot.send_message(
                chat_id=chat_id, text="\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=kb
            )

    async def _handle_wizard_text(self, chat_id: int, raw_text: str, message: Any) -> None:
        wiz = self._ip_wizard.get(chat_id)
        if not wiz:
            return
        stage = wiz.get("stage", "")
        mode = wiz.get("mode", "add")

        if stage == "keypad":
            candidate = raw_text.strip()
            # 允許使用者直接只打最後一碼（例如「36」自動補成 192.168.0.36）
            if candidate.isdigit() and 1 <= int(candidate) <= 254:
                candidate = f"{self._default_subnet_prefix()}{int(candidate)}"
            if not _is_valid_ipv4(candidate):
                await message.reply_text(
                    "❌ IP 格式不正確，請直接按上方數字鍵盤，或輸入完整 IP（例如 <code>192.168.0.36</code>）或最後一碼（例如 <code>36</code>）。",
                    parse_mode=ParseMode.HTML,
                )
                return
            wiz["ip_buf"] = candidate
            if mode == "setip":
                target_key = wiz.get("target_key", "")
                cam = self._get_cam(target_key) or self._primary_cam()
                self._ip_wizard.pop(chat_id, None)
                entry, ok, err, _ = await self._upsert_and_test_camera(
                    name=cam.entry.name, ip=candidate, key=cam.entry.key
                )
                text, kb = self._format_camera_saved_result(entry, ok, err, existed=True)
                await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
                return

            wiz["stage"] = "name"
            text, kb = self._render_name_picker(mode="add", ip=candidate)
            await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        if stage in {"name", "custom_name"}:
            clean_name = raw_text.strip()[:20]
            if not clean_name:
                await message.reply_text("❌ 名稱不可空白，請重新輸入或點上方按鈕。")
                return
            self._ip_wizard.pop(chat_id, None)
            if mode == "rename":
                target_key = wiz.get("target_key", "")
                entry = self.store.rename_camera(target_key, clean_name)
                if entry is None:
                    await message.reply_text("❌ 找不到該台攝影機，請重新操作。")
                    return
                if entry.key in self._cams:
                    self._cams[entry.key].entry = entry
                    self._cams[entry.key].media.camera = entry
                    self._cams[entry.key].ptz.camera = entry
                t, kb = self._render_cameras()
                await message.reply_text(
                    f"✅ 已改名為 <b>【{html.escape(entry.name)}】</b>！\n\n{t}",
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                )
                return

            ip = str(wiz.get("ip_buf", "")).strip()
            entry, ok, err, existed = await self._upsert_and_test_camera(name=clean_name, ip=ip)
            text, kb = self._format_camera_saved_result(entry, ok, err, existed=existed)
            await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    @_authorized_only
    async def cmd_cams(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        text, kb = self._render_cameras()
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    @_authorized_only
    async def cmd_addcam(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message or not update.effective_chat:
            return
        chat = update.effective_chat
        if len(context.args) < 2:
            text, kb = self._start_ip_keypad(chat.id, mode="add")
            await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        name = context.args[0].strip()
        ip = context.args[1].strip()
        user = context.args[2].strip() if len(context.args) >= 4 else ""
        password = context.args[3].strip() if len(context.args) >= 4 else ""
        if password:
            try:
                await update.message.delete()
            except Exception:
                pass

        if not _is_valid_ipv4(ip):
            await chat.send_message(
                "❌ IP 格式不正確，範例：<code>/addcam 房間 192.168.0.36</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        entry, ok, err, existed = await self._upsert_and_test_camera(
            name=name, ip=ip, user=user, password=password
        )
        text, kb = self._format_camera_saved_result(
            entry, ok, err, existed=existed, password_deleted=bool(password)
        )
        await chat.send_message(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    @_authorized_only
    async def cmd_renamecam(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        if len(context.args) < 2:
            await update.message.reply_text(
                "用法：<code>/renamecam 舊名稱或key 新名稱</code>\n範例：<code>/renamecam cam1 客廳</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        old_q = context.args[0].strip()
        new_name = context.args[1].strip()
        entry = self.store.rename_camera(old_q, new_name)
        if entry is None:
            await update.message.reply_text(
                f"❌ 找不到攝影機「{html.escape(old_q)}」，請輸入 /cams 查看名單。",
                parse_mode=ParseMode.HTML,
            )
            return
        if entry.key in self._cams:
            self._cams[entry.key].entry = entry
            self._cams[entry.key].media.camera = entry
            self._cams[entry.key].ptz.camera = entry
        await update.message.reply_text(
            f"✅ 已將 <code>{html.escape(entry.key)}</code> 改名為 <b>【{html.escape(entry.name)}】</b>！",
            parse_mode=ParseMode.HTML,
        )

    @_authorized_only
    async def cmd_delcam(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        if not context.args:
            await update.message.reply_text(
                "用法：<code>/delcam 名稱或key</code>\n範例：<code>/delcam 房間</code>（至少會保留 1 台攝影機）",
                parse_mode=ParseMode.HTML,
            )
            return
        if len(self._cams) <= 1:
            await update.message.reply_text("⚠️ 至少需保留 1 台攝影機，無法刪除最後一台。")
            return
        q = context.args[0].strip()
        removed = self.store.remove_camera(q)
        if removed is None:
            await update.message.reply_text(
                f"❌ 找不到攝影機「{html.escape(q)}」，請輸入 /cams 查看名單。",
                parse_mode=ParseMode.HTML,
            )
            return
        self._stop_camera_monitor(removed.key)
        self._cams.pop(removed.key, None)
        await update.message.reply_text(
            f"✅ 已停止監控並移除攝影機 <b>【{html.escape(removed.name)}】</b>（<code>{html.escape(removed.key)}</code>）。",
            parse_mode=ParseMode.HTML,
        )

    @_authorized_only
    async def cmd_setip(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message or not update.effective_chat:
            return
        if not context.args:
            if len(self._cams) == 1:
                cam = self._primary_cam()
                text, kb = self._start_ip_keypad(
                    update.effective_chat.id, mode="setip", target_key=cam.entry.key
                )
                await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
                return
            rows = [
                [
                    InlineKeyboardButton(
                        f"📡 修改【{c.entry.name}】（{c.media.current_ip}）",
                        callback_data=f"cams:ip_kp:{k}",
                    )
                ]
                for k, c in self._cams.items()
            ]
            rows.append([InlineKeyboardButton("⬅️ 返回攝影機清單", callback_data="cams:list")])
            await update.message.reply_text(
                "📡 <b>請點選要修改 IP 的攝影機：</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(rows),
            )
            return

        if len(context.args) == 1:
            cam = self._primary_cam()
            new_ip = context.args[0].strip()
        else:
            cam = self._get_cam(context.args[0].strip())
            new_ip = context.args[1].strip()
            if cam is None:
                await update.message.reply_text(
                    f"❌ 找不到攝影機「{html.escape(context.args[0])}」，請輸入 /cams 查看名單。",
                    parse_mode=ParseMode.HTML,
                )
                return

        if not _is_valid_ipv4(new_ip):
            await update.message.reply_text(
                "❌ IP 格式不正確，範例：<code>/setip 192.168.0.35</code> 或 <code>/setip 房間 192.168.0.36</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        entry, ok, err, _ = await self._upsert_and_test_camera(
            name=cam.entry.name, ip=new_ip, key=cam.entry.key
        )
        text, kb = self._format_camera_saved_result(entry, ok, err, existed=True)
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    @_authorized_only
    async def cmd_update(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message:
            msg = await update.message.reply_text("🔍 正在連線 GitHub 檢查最新版...")
            await self._send_update_check(update.effective_chat.id, edit_msg=msg)  # type: ignore[union-attr]

    async def _send_update_check(self, chat_id: int, edit_msg: Any = None) -> None:
        if self._app is None:
            return
        try:
            info = await self.updater.check_update()
        except Exception as exc:
            err = (
                f"❌ 檢查版本失敗：<code>{html.escape(str(exc))}</code>\n\n"
                "💡 仍可點下方按鈕直接強制下載最新版並重啟："
            )
            fallback_kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🚀 直接下載最新版並自動重啟",
                            callback_data=f"upd:apply:{self.updater.branch}",
                        )
                    ],
                    [InlineKeyboardButton("🔄 重新檢查", callback_data="upd:check")],
                ]
            )
            if edit_msg:
                await edit_msg.edit_text(err, parse_mode=ParseMode.HTML, reply_markup=fallback_kb)
            else:
                await self._app.bot.send_message(
                    chat_id=chat_id, text=err, parse_mode=ParseMode.HTML, reply_markup=fallback_kb
                )
            return
        cur = info.current_sha[:7] if info.current_sha else "初始版"
        text = (
            f"🔄 <b>GitHub 線上更新（TS-131P 本機版）</b>\n"
            f"• 儲存庫：<code>{html.escape(info.repo)}</code>\n"
            f"• 目前版本：<code>{cur}</code>\n"
            f"• 最新版本：<code>{info.latest_sha[:7]}</code>\n"
            f"• 說明：{html.escape(info.commit_message or '(無)')}\n\n"
            f"{'🆕 <b>發現新版本！</b>' if info.has_update else '✅ 已是最新版本（可強制重新同步）。'}"
        )
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🚀 立即更新並自動重啟", callback_data=f"upd:apply:{info.latest_sha}")],
                [InlineKeyboardButton("⬅️ 返回設定中心", callback_data="cfg:main")],
            ]
        )
        if edit_msg:
            await edit_msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        else:
            await self._app.bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=kb)

    async def _apply_update(self, chat_id: int, sha: str) -> None:
        if self._app is None:
            return
        await self._app.bot.send_message(chat_id=chat_id, text="⬇️ 正在下載並進行語法安全驗證...")
        try:
            res = await self.updater.download_and_apply(sha)
        except Exception as exc:
            await self._app.bot.send_message(
                chat_id=chat_id,
                text=f"❌ 更新失敗（原程式未受影響）：<code>{html.escape(str(exc))}</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        await self._app.bot.send_message(
            chat_id=chat_id,
            text=f"✅ 已套用 {len(res.updated_files)} 個程式檔（<code>{res.new_sha[:7]}</code>），2 秒後自動重啟生效！",
            parse_mode=ParseMode.HTML,
        )
        await asyncio.sleep(2.0)
        os._exit(42)

    def _render_status(self) -> tuple[str, InlineKeyboardMarkup]:
        now_ts = time.time()
        cam_status_lines: list[str] = []
        for key, cam in self._cams.items():
            cache_note = ""
            if cam.latest_jpeg and cam.latest_jpeg_ts > 0:
                c_age = max(0, int(now_ts - cam.latest_jpeg_ts))
                if c_age <= 30:
                    cache_note = f"・⚡快取{c_age}s"
            if cam.stream_connected and cam.last_frame_ts > 0:
                age = max(0, int(now_ts - cam.last_frame_ts))
                s_str = f"🟢 作動中（{cam.frames_received:,} 幀，{age}秒前，變動 {cam.last_motion_ratio * 100:.1f}%{cache_note}）"
            elif cam.stream_connected:
                s_str = f"🟢 連線正常{cache_note}"
            else:
                s_str = "🟡 連線中 / 重連中"
            cam_status_lines.append(
                f"• 📷 <b>{html.escape(cam.entry.name)}</b>（<code>{html.escape(cam.media.current_ip)}</code>）：{s_str}"
            )

        ai_str = f"🟢 已啟用 ({self.analyzer.model})" if self.analyzer.enabled else "⚪ 未啟用"
        used_today = self.store.get_today_ai_usage(self._today_str())
        unit_cost = estimate_call_cost_ntd(self.analyzer.model)
        est_today = used_today * unit_cost
        ai_budget_str = (
            f"<b>{used_today} / {self.cfg.daily_ai_limit} 次</b>（若付費今日約 NT${est_today:.1f}）"
            if self.cfg.daily_ai_limit > 0
            else f"<b>{used_today} 次 / 無上限</b>（若付費今日約 NT${est_today:.1f}）"
        )
        pets_str = "、".join(self.cfg.pet_profiles.keys()) if self.cfg.pet_profiles else "全部寵物"
        person_str = (
            "🟢 嚴格略過（有人入鏡不拍不錄）"
            if self.cfg.ignore_when_person_present
            else "🟡 僅濾純人影／人走過"
        )
        checkin_str = (
            f"每 {self.cfg.checkin_interval_minutes} 分鐘（離鏡逾 {self.cfg.out_of_view_alert_minutes} 分提醒）"
            if self.cfg.checkin_interval_minutes > 0
            else "⚪ 關閉"
        )
        presence_html = self.presence.format_html(now_ts=now_ts, tz=self.tz)
        lines = [
            f"🩺 <b>QNAP TS-131P 本機直跑系統狀態（{len(self._cams)} 台鏡頭）</b>",
            *cam_status_lines,
            f"• 動態門檻：<b>{self.cfg.motion_threshold * 100:.1f}%</b> ｜ 最高變動 {self._peak_motion_ratio * 100:.1f}%",
            f"• 本次啟動統計：觸發 <b>{self._motion_triggers}</b> 次 ｜ ✅ 推播 <b>{self._pet_alerts_sent}</b> 次 ｜ ⏭️ 略過 <b>{self._skipped_count}</b> 次",
            f"• 最近一次判讀：{html.escape(self._last_event_summary)}",
            "",
            "<b>🐾 目前在鏡現況：</b>",
            presence_html,
            "",
            f"• Gemini 行為判讀：{ai_str}",
            f"• 今日 AI 用量防爆鎖：{ai_budget_str}",
            f"• 鎖定辨識目標：<b>{html.escape(pets_str)}</b>",
            f"• 定時巡檢／離鏡：{checkin_str}",
            f"• 防拍人保護：{person_str}",
            f"• 錄影儲存目錄：<code>{html.escape(self.settings.clips_dir)}</code>",
            f"• 錄影保留天數：{self.settings.retention_days} 天",
            f"• 每日定時日報：{self.cfg.daily_report_time or '關閉'}",
        ]
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🐾 立即查寵物現況", callback_data="pet:status_now"),
                    InlineKeyboardButton("🔍 左右掃描找狗狗", callback_data="ptz:scan_pets"),
                ],
                [
                    InlineKeyboardButton("🧪 立即測試 AI 偵測", callback_data="diag:test_ai"),
                    InlineKeyboardButton(f"📷 攝影機管理（{len(self._cams)}台）", callback_data="cams:list"),
                ],
                [
                    InlineKeyboardButton("🔄 重新整理狀態", callback_data="diag:refresh"),
                    InlineKeyboardButton("⚙️ 設定中心", callback_data="cfg:main"),
                ],
            ]
        )
        return "\n".join(lines), kb

    async def _run_live_ai_test(self, chat_id: int) -> None:
        if self._app is None:
            return
        for cam in list(self._cams.values()):
            try:
                img = await self._capture_snapshot_resilient(cam.entry.key, prefer_fast=True)
            except Exception as exc:
                await self._app.bot.send_message(
                    chat_id=chat_id,
                    text=f"❌ <b>【{html.escape(cam.entry.name)}】即時測試失敗（無法擷取畫面）</b>\n原因：<code>{html.escape(str(exc))}</code>",
                    parse_mode=ParseMode.HTML,
                )
                continue

            vision = None
            if self.analyzer.enabled:
                vision = await self.analyzer.analyze(
                    [img],
                    zone_hint=f"【{cam.entry.name}】手動即時測試",
                    pet_profiles=self.cfg.pet_profiles,
                    pet_ref_images=self._load_pet_ref_images(),
                    fast_mode=True,
                )

            accepted, reject_reason = evaluate_pet_only_filter(
                vision,
                analyzer_enabled=self.analyzer.enabled,
                filter_pets_only=self.cfg.gemini_filter_pets_only,
                ignore_when_person_present=self.cfg.ignore_when_person_present,
                pet_profiles=self.cfg.pet_profiles,
            )

            lines = [f"🔍 <b>【{html.escape(cam.entry.name)}】即時寵物偵測測試結果</b>"]
            if not self.analyzer.enabled:
                lines.append("• Gemini AI：⚪ 未啟用（請先輸入 <code>/setkey</code>）")
            elif vision is None:
                err = self.analyzer.last_error or "未知錯誤"
                lines.append(f"• Gemini AI：❌ 呼叫失敗（<code>{html.escape(err)}</code>）")
            else:
                lines.append(f"• 使用模型：<code>{html.escape(self.analyzer.model)}</code>")
                lines.append(
                    f"• 偵測到目標寵物：<b>{'是（' + html.escape(vision.pet_type) + '）' if vision.has_pet else '否'}</b>"
                )
                lines.append(f"• 偵測到人類入鏡：<b>{'是' if vision.has_person else '否'}</b>")
                if vision.activity or vision.summary:
                    desc = " — ".join(p for p in [vision.activity, vision.summary] if p)
                    lines.append(f"• AI 判讀：{html.escape(desc)}")

            if accepted:
                lines.append("• 過濾判定：✅ <b>符合條件，若動態達標會正常推播並錄影</b>")
            else:
                detail = reject_reason
                if vision is None and self.analyzer.last_error:
                    detail = f"{reject_reason}（{self.analyzer.last_error}）"
                lines.append(f"• 過濾判定：⏭️ <b>會被略過</b>（{html.escape(detail)}）")

            buf = io.BytesIO(img)
            buf.name = f"diag_test_{cam.entry.key}.jpg"
            await self._app.bot.send_photo(
                chat_id=chat_id,
                photo=buf,
                caption="\n".join(lines),
                parse_mode=ParseMode.HTML,
            )

    @_authorized_only
    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        text, kb = self._render_status()
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    @_authorized_only
    async def handle_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        if q is None or q.data is None or update.effective_chat is None:
            return
        cid = update.effective_chat.id
        data = q.data

        if data == "snap":
            await q.answer("擷取即時畫面中...")
            asyncio.create_task(self._send_snap(cid))
        elif data.startswith("snap_cam:"):
            cam_key = data.split(":", 1)[1]
            await q.answer("擷取即時畫面中...")
            asyncio.create_task(self._send_snap(cid, cam_key=cam_key))
        elif data == "rec_now":
            cam = self._primary_cam()
            await q.answer("開始錄製短片...")
            await self._app.bot.send_message(  # type: ignore[union-attr]
                chat_id=cid,
                text=f"🎬 正在錄製【{cam.entry.name}】{self.cfg.clip_duration_seconds} 秒短片...",
            )
            asyncio.create_task(
                self._record_and_send_clip(
                    None, "手動錄製", cam.entry.name, target_chat_id=cid, cam_key=cam.entry.key
                )
            )
        elif data.startswith("rec_cam:"):
            cam_key = data.split(":", 1)[1]
            cam = self._get_cam(cam_key) or self._primary_cam()
            await q.answer(f"開始錄製【{cam.entry.name}】短片...")
            await self._app.bot.send_message(  # type: ignore[union-attr]
                chat_id=cid,
                text=f"🎬 正在錄製【{cam.entry.name}】{self.cfg.clip_duration_seconds} 秒短片...",
            )
            asyncio.create_task(
                self._record_and_send_clip(
                    None, "手動錄製", cam.entry.name, target_chat_id=cid, cam_key=cam.entry.key
                )
            )
        elif data == "last_clip":
            await q.answer("查詢最新短片...")
            latest = self.storage.get_latest_clip()
            if not latest or not Path(latest.clip_path).exists():
                await self._app.bot.send_message(chat_id=cid, text="📭 目前還沒有已存的短片，點「🎥 立即錄新短片」即可現拍一段！")  # type: ignore[union-attr]
            else:
                p = Path(latest.clip_path)
                await self._send_video_safe(
                    recipients=[cid],
                    video_path=p,
                    caption=f"🎬 最近一次短片：<code>{html.escape(p.name)}</code>",
                )
        elif data == "today":
            await q.answer()
            await self._app.bot.send_message(  # type: ignore[union-attr]
                chat_id=cid, text=self._format_today(self.storage.get_today_events()), parse_mode=ParseMode.HTML
            )
        elif data.startswith("mute:"):
            mins = int(data.split(":", 1)[1])
            self._muted_until = time.time() + mins * 60
            await q.answer(f"已靜音 {mins} 分鐘", show_alert=True)
        elif data == "pet:status_now":
            names_lbl = "／".join(self.cfg.pet_profiles.keys()) if self.cfg.pet_profiles else "寵物"
            await q.answer(f"正在查看 {names_lbl} 即時狀態...")
            asyncio.create_task(self._send_live_pet_status(cid))
        elif data == "cams:list":
            self._ip_wizard.pop(cid, None)
            await q.answer("已重新整理攝影機清單")
            t, kb = self._render_cameras()
            try:
                await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
            except Exception:
                await self._app.bot.send_message(chat_id=cid, text=t, parse_mode=ParseMode.HTML, reply_markup=kb)  # type: ignore[union-attr]
        elif data == "cams:scan_lan":
            await q.answer("正在掃描區網攝影機...")
            asyncio.create_task(self._run_lan_scan_ui(cid, edit_msg=q.message))
        elif data.startswith("cams:scan_for:"):
            cam_key = data.split(":", 2)[2]
            await q.answer("正在掃描區網攝影機...")
            asyncio.create_task(self._run_lan_scan_ui(cid, edit_msg=q.message, target_key=cam_key))
        elif data == "cams:add_kp":
            await q.answer()
            t, kb = self._start_ip_keypad(cid, mode="add")
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cams:ip_menu":
            await q.answer()
            rows = []
            for k, c in self._cams.items():
                rows.append(
                    [
                        InlineKeyboardButton(
                            f"🔢 按鍵改【{c.entry.name}】({c.media.current_ip})",
                            callback_data=f"cams:ip_kp:{k}",
                        ),
                        InlineKeyboardButton("🔍 掃描", callback_data=f"cams:scan_for:{k}"),
                    ]
                )
            rows.append([InlineKeyboardButton("⬅️ 返回攝影機清單", callback_data="cams:list")])
            await q.edit_message_text(
                "📡 <b>選擇要修改 IP 的攝影機</b>\n（可點左邊按鍵輸入新 IP，或點右邊自動掃描區網套用）",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(rows),
            )
        elif data.startswith("cams:ip_kp:"):
            cam_key = data.split(":", 2)[2]
            await q.answer()
            t, kb = self._start_ip_keypad(cid, mode="setip", target_key=cam_key)
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cams:ren_menu":
            await q.answer()
            rows = [
                [
                    InlineKeyboardButton(
                        f"✏️ 改名【{c.entry.name}】（{c.media.current_ip}）",
                        callback_data=f"cams:ren_pick:{k}",
                    )
                ]
                for k, c in self._cams.items()
            ]
            rows.append([InlineKeyboardButton("⬅️ 返回攝影機清單", callback_data="cams:list")])
            await q.edit_message_text(
                "✏️ <b>請點選要更改名稱的攝影機：</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(rows),
            )
        elif data.startswith("cams:ren_pick:"):
            cam_key = data.split(":", 2)[2]
            await q.answer()
            self._ip_wizard[cid] = {
                "mode": "rename",
                "target_key": cam_key,
                "ip_buf": "",
                "stage": "name",
            }
            t, kb = self._render_name_picker(mode="rename", target_key=cam_key)
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cams:del_menu":
            if len(self._cams) <= 1:
                await q.answer("至少需保留 1 台攝影機", show_alert=True)
                return
            await q.answer()
            rows = [
                [
                    InlineKeyboardButton(
                        f"🗑️ 移除【{c.entry.name}】（{c.media.current_ip}）",
                        callback_data=f"cams:del_ask:{k}",
                    )
                ]
                for k, c in self._cams.items()
            ]
            rows.append([InlineKeyboardButton("⬅️ 返回攝影機清單", callback_data="cams:list")])
            await q.edit_message_text(
                "🗑️ <b>請點選要移除的攝影機：</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(rows),
            )
        elif data.startswith("cams:del_ask:"):
            cam_key = data.split(":", 2)[2]
            cam = self._get_cam(cam_key)
            await q.answer()
            if cam is None or len(self._cams) <= 1:
                t, kb = self._render_cameras()
                await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
                return
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("✅ 確定移除", callback_data=f"cams:del_yes:{cam.entry.key}"),
                        InlineKeyboardButton("❌ 取消", callback_data="cams:list"),
                    ]
                ]
            )
            await q.edit_message_text(
                f"⚠️ 確定要停止監控並移除 <b>【{html.escape(cam.entry.name)}】</b>（<code>{html.escape(cam.media.current_ip)}</code>）嗎？",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
        elif data.startswith("cams:del_yes:"):
            cam_key = data.split(":", 2)[2]
            removed = self.store.remove_camera(cam_key)
            if removed is None:
                await q.answer("無法移除（至少保留 1 台）", show_alert=True)
            else:
                self._stop_camera_monitor(removed.key)
                self._cams.pop(removed.key, None)
                await q.answer(f"已移除【{removed.name}】")
            t, kb = self._render_cameras()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data.startswith("scan_add:"):
            ip = data.split(":", 1)[1].strip()
            await q.answer(f"已選擇 {ip}")
            self._ip_wizard[cid] = {
                "mode": "add",
                "target_key": "",
                "ip_buf": ip,
                "stage": "name",
            }
            t, kb = self._render_name_picker(mode="add", ip=ip)
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data.startswith("scan_set:"):
            _, cam_key, ip = data.split(":", 2)
            cam = self._get_cam(cam_key) or self._primary_cam()
            await q.answer(f"正在套用 {ip} 並測試連線...")
            self._ip_wizard.pop(cid, None)
            entry, ok, err, _ = await self._upsert_and_test_camera(
                name=cam.entry.name, ip=ip, key=cam.entry.key
            )
            t, kb = self._format_camera_saved_result(entry, ok, err, existed=True)
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data.startswith("kp:"):
            wiz = self._ip_wizard.get(cid)
            if data == "kp:cancel":
                self._ip_wizard.pop(cid, None)
                await q.answer("已取消")
                t, kb = self._render_cameras()
                await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
            elif wiz is None:
                await q.answer("操作已逾時，請重新開啟", show_alert=True)
                t, kb = self._render_cameras()
                await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
            elif data.startswith("kp:d:"):
                digit = data.split(":", 2)[2]
                buf = str(wiz.get("ip_buf", ""))
                last_seg = buf.rsplit(".", 1)[-1]
                if len(buf) >= 15 or len(last_seg) >= 3:
                    await q.answer("已達此段位數上限，請按「.」或「確定」")
                else:
                    wiz["ip_buf"] = buf + digit
                    await q.answer()
                    t, kb = self._render_ip_keypad(cid)
                    try:
                        await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
                    except Exception:
                        pass
            elif data == "kp:dot":
                buf = str(wiz.get("ip_buf", ""))
                if not buf or buf.endswith(".") or buf.count(".") >= 3:
                    await q.answer("目前不能輸入小數點")
                else:
                    wiz["ip_buf"] = buf + "."
                    await q.answer()
                    t, kb = self._render_ip_keypad(cid)
                    try:
                        await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
                    except Exception:
                        pass
            elif data == "kp:bs":
                buf = str(wiz.get("ip_buf", ""))
                if buf:
                    wiz["ip_buf"] = buf[:-1]
                await q.answer()
                t, kb = self._render_ip_keypad(cid)
                try:
                    await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
                except Exception:
                    pass
            elif data == "kp:clr":
                wiz["ip_buf"] = ""
                await q.answer("已清空")
                t, kb = self._render_ip_keypad(cid)
                try:
                    await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
                except Exception:
                    pass
            elif data == "kp:pfx":
                wiz["ip_buf"] = self._default_subnet_prefix()
                await q.answer("已重設網段")
                t, kb = self._render_ip_keypad(cid)
                try:
                    await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
                except Exception:
                    pass
            elif data == "kp:ok":
                ip = str(wiz.get("ip_buf", "")).strip()
                if not _is_valid_ipv4(ip):
                    await q.answer("IP 格式尚未完整（需 4 組 0~255 數字）", show_alert=True)
                    return
                if wiz.get("mode") == "setip":
                    cam = self._get_cam(wiz.get("target_key")) or self._primary_cam()
                    self._ip_wizard.pop(cid, None)
                    await q.answer(f"正在更新為 {ip}...")
                    entry, ok, err, _ = await self._upsert_and_test_camera(
                        name=cam.entry.name, ip=ip, key=cam.entry.key
                    )
                    t, kb = self._format_camera_saved_result(entry, ok, err, existed=True)
                    await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
                else:
                    wiz["stage"] = "name"
                    await q.answer(f"IP 已選：{ip}")
                    t, kb = self._render_name_picker(mode="add", ip=ip)
                    await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data.startswith("camname:"):
            wiz = self._ip_wizard.get(cid)
            if wiz is None:
                await q.answer("操作已逾時，請重新開啟", show_alert=True)
                t, kb = self._render_cameras()
                await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
                return
            choice = data.split(":", 1)[1]
            if choice == "custom":
                wiz["stage"] = "custom_name"
                await q.answer("請在聊天室輸入名稱")
                kb = InlineKeyboardMarkup(
                    [[InlineKeyboardButton("❌ 取消", callback_data="kp:cancel")]]
                )
                await q.edit_message_text(
                    "✏️ <b>請直接在下方聊天室輸入這台攝影機的名稱並送出</b>（例如：<code>主臥室</code>、<code>二樓陽台</code>）：",
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                )
                return
            try:
                chosen_name = PRESET_CAMERA_NAMES[int(choice)][1]
            except Exception:
                await q.answer("選項無效", show_alert=True)
                return
            mode = wiz.get("mode", "add")
            self._ip_wizard.pop(cid, None)
            if mode == "rename":
                entry = self.store.rename_camera(str(wiz.get("target_key", "")), chosen_name)
                if entry is None:
                    await q.answer("改名失敗", show_alert=True)
                    return
                if entry.key in self._cams:
                    self._cams[entry.key].entry = entry
                    self._cams[entry.key].media.camera = entry
                    self._cams[entry.key].ptz.camera = entry
                await q.answer(f"已改名為【{entry.name}】")
                t, kb = self._render_cameras()
                await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
            else:
                ip = str(wiz.get("ip_buf", "")).strip()
                await q.answer(f"正在加入【{chosen_name}】({ip})...")
                entry, ok, err, existed = await self._upsert_and_test_camera(name=chosen_name, ip=ip)
                t, kb = self._format_camera_saved_result(entry, ok, err, existed=existed)
                await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "ptz_menu":
            await q.answer()
            cam = self._primary_cam()
            await self._app.bot.send_message(  # type: ignore[union-attr]
                chat_id=cid,
                text=self._ptz_header(cam),
                parse_mode=ParseMode.HTML,
                reply_markup=self._ptz_kb(cam.entry.key),
            )
        elif data.startswith("ptz_sel:"):
            cam_key = data.split(":", 1)[1]
            cam = self._get_cam(cam_key) or self._primary_cam()
            await q.answer(f"已切換至【{cam.entry.name}】")
            try:
                await q.edit_message_text(
                    self._ptz_header(cam),
                    parse_mode=ParseMode.HTML,
                    reply_markup=self._ptz_kb(cam.entry.key),
                )
            except Exception:
                if self._app is not None:
                    await self._app.bot.send_message(
                        chat_id=cid,
                        text=self._ptz_header(cam),
                        parse_mode=ParseMode.HTML,
                        reply_markup=self._ptz_kb(cam.entry.key),
                    )
        elif data == "clip:menu":
            await q.answer()
            t, kb = self._render_clip_menu()
            try:
                await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
            except Exception:
                if self._app is not None:
                    await self._app.bot.send_message(chat_id=cid, text=t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "ptz:scan_pets":
            await q.answer("正在左右掃描找狗狗...")
            asyncio.create_task(self._run_ptz_find_pets(cid))
        elif data.startswith("ptz_cam:"):
            _, cam_key, sx, sy = data.split(":")
            cam = self._get_cam(cam_key) or self._primary_cam()
            ok = await cam.ptz.move_step(float(sx), float(sy))
            await q.answer(
                f"已微調【{cam.entry.name}】鏡頭"
                if ok
                else f"【{cam.entry.name}】ONVIF 控制失敗，請確認帳密與 2020 埠"
            )
        elif data.startswith("ptz:"):
            _, sx, sy = data.split(":")
            ok = await self.ptz.move_step(float(sx), float(sy))
            await q.answer("已微調鏡頭" if ok else "ONVIF 控制失敗，請確認 Tapo 帳密與 2020 埠")
        elif data == "cfg:main":
            self._pending_pet_ref.pop(cid, None)
            await q.answer()
            t, kb = self._render_settings()
            try:
                await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
            except Exception:
                if self._app is not None:
                    await self._app.bot.send_message(chat_id=cid, text=t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:cat_guard":
            await q.answer()
            t, kb = self._render_settings_guard()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:cat_pets":
            self._pending_pet_ref.pop(cid, None)
            await q.answer()
            t, kb = self._render_settings_pets()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:cat_cams":
            await q.answer()
            t, kb = self._render_settings_cams()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:cat_home":
            await q.answer()
            t, kb = self._render_settings_home()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:toggle_mode":
            new_mode = "home" if self.cfg.presence_mode == "away" else "away"
            self.store.set_presence_mode(new_mode)
            label = "🏡 已切換「在家靜音中」（省額度不打擾，保留危險圍籬）" if new_mode == "home" else "🍃 已切換「外出守護中」（全自動守望啟動）"
            await q.answer(label, show_alert=True)
            t, kb = self._render_settings()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
            if self._app:
                try:
                    await self._app.bot.send_message(
                        chat_id=cid,
                        text=label,
                        reply_markup=self._main_icon_keyboard(),
                    )
                except Exception:
                    pass
        elif data == "health:show":
            await q.answer()
            t, kb = self._render_health_report_html()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "highlight:now":
            await q.answer("🎬 正在為你剪輯今日毛孩精華短片（約 15~30 秒）...", show_alert=True)
            asyncio.create_task(self._send_daily_highlight(chat_id=cid, notify_empty=True))
        elif data == "bark:menu":
            await q.answer()
            t, kb = self._render_bark_menu()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:toggle_bark":
            self.cfg.bark_detect_enabled = not self.cfg.bark_detect_enabled
            self.store.save()
            for cam in self._cams.values():
                if self.cfg.bark_detect_enabled:
                    cam.audio_unsupported = False
                self._restart_camera_stream(cam)
            await q.answer(
                "🔊 已開啟吠叫／哀鳴聲響偵測" if self.cfg.bark_detect_enabled else "⚪ 已關閉吠叫偵測"
            )
            t, kb = self._render_bark_menu()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data.startswith("bark:db:"):
            self.cfg.bark_db_threshold = float(data.split(":", 2)[2])
            self.store.save()
            await q.answer(f"已調整吠叫音量門檻為 {self.cfg.bark_db_threshold:.0f} dB")
            t, kb = self._render_bark_menu()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data.startswith("bark:sec:"):
            self.cfg.bark_sustained_seconds = int(data.split(":", 2)[2])
            self.store.save()
            await q.answer(f"已調整吠叫持續秒數門檻為 {self.cfg.bark_sustained_seconds} 秒")
            t, kb = self._render_bark_menu()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "danger:menu":
            await q.answer()
            t, kb = self._render_danger_menu()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data.startswith("danger:cam:"):
            ck = data.split(":", 2)[2]
            enabled = self.store.toggle_danger_camera(ck)
            cam_obj = self._cams.get(ck)
            cname = cam_obj.entry.name if cam_obj else ck
            await q.answer(f"{'🚨 已將【' + cname + '】設為危險電子圍籬' if enabled else '已解除【' + cname + '】危險圍籬'}")
            t, kb = self._render_danger_menu()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data.startswith("danger:zone:"):
            zk = data.split(":", 2)[2]
            enabled = self.store.toggle_danger_zone(zk)
            zname = self.cfg.zones[zk].name if zk in self.cfg.zones else zk
            await q.answer(f"{'🚨 已將【' + zname + '】設為危險圍籬' if enabled else '已解除【' + zname + '】危險圍籬'}")
            t, kb = self._render_danger_menu()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:toggle_highlight":
            self.cfg.daily_highlight_enabled = not self.cfg.daily_highlight_enabled
            self.store.save()
            await q.answer(
                "🎬 已開啟每日精華短片（隨日報自動剪輯）"
                if self.cfg.daily_highlight_enabled
                else "⚪ 已關閉每日精華短片"
            )
            t, kb = self._render_settings_cams()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:cycle_offline":
            cycle = [0, 3, 5, 10]
            cur_val = self.cfg.offline_alert_minutes
            nxt = cycle[(cycle.index(cur_val) + 1) % len(cycle)] if cur_val in cycle else 3
            self.cfg.offline_alert_minutes = nxt
            self.store.save()
            await q.answer(
                f"📡 鏡頭斷線告警：{nxt} 分鐘未回傳畫面即通知" if nxt > 0 else "⚪ 已關閉鏡頭斷線告警"
            )
            t, kb = self._render_settings_cams()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:menu_model":
            await q.answer()
            t, kb = self._render_model_menu()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data.startswith("cfg:set_model:"):
            model_id = data.split(":", 2)[2].strip()
            self.store.set_gemini_model(model_id)
            self.analyzer.model = model_id
            self.analyzer._dead_models.discard(model_id)
            self.analyzer._model_429_until.pop(model_id, None)
            self.analyzer.quota_backoff_until = 0.0
            await q.answer(f"已切換 AI 模型為 {model_id}", show_alert=True)
            t, kb = self._render_settings_guard()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:menu_budget":
            await q.answer()
            t, kb = self._render_budget_menu()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data.startswith("cfg:set_budget:"):
            try:
                new_limit = max(0, int(data.split(":", 2)[2].strip()))
            except ValueError:
                await q.answer("數值無效", show_alert=True)
                return
            self.store.set_daily_ai_limit(new_limit)
            used_today = self.store.get_today_ai_usage(self._today_str())
            if new_limit == 0 or used_today < new_limit:
                self._daily_limit_notified_date = ""
            await q.answer(
                f"已設定每日 AI 背景上限為 {new_limit} 次/天" if new_limit > 0 else "已取消每日上限（請留意額度）",
                show_alert=True,
            )
            t, kb = self._render_budget_menu()
            try:
                await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
            except Exception:
                pass
        elif data == "cfg:preset_budget_safe":
            self.store.set_gemini_model("gemini-2.5-flash-lite")
            self.analyzer.model = "gemini-2.5-flash-lite"
            self.analyzer._dead_models.discard("gemini-2.5-flash-lite")
            self.analyzer._model_429_until.pop("gemini-2.5-flash-lite", None)
            self.analyzer.quota_backoff_until = 0.0
            self.cfg.daily_ai_limit = 200
            self.cfg.burst_analysis_enabled = False
            self.cfg.checkin_interval_minutes = 120
            self.cfg.out_of_view_alert_minutes = 180
            self.cfg.checkin_send_periodic_photo = False
            self.cfg.cooldown_seconds = 180
            self.cfg.motion_threshold = 0.045
            self.store.save()
            if self.store.get_today_ai_usage(self._today_str()) < 200:
                self._daily_limit_notified_date = ""
            await q.answer(
                "💰 已套用省錢耐撐組：2.5 Lite ＋ 2h巡檢 ＋ 3分冷卻 ＋ 4.5%抗雜訊 ＋ 24H智能配速！",
                show_alert=True,
            )
            t, kb = self._render_budget_menu()
            try:
                await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
            except Exception:
                pass
        elif data == "petref:menu":
            self._pending_pet_ref.pop(cid, None)
            await q.answer()
            t, kb = self._render_pet_refs_menu()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data.startswith("petref:ask:"):
            pet_names = list(self.cfg.pet_profiles.keys())
            try:
                pet_name = pet_names[int(data.split(":", 2)[2])]
            except Exception:
                await q.answer("找不到該寵物", show_alert=True)
                return
            self._pending_pet_ref[cid] = pet_name
            await q.answer(f"請直接傳送【{pet_name}】的照片")
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ 取消上傳", callback_data="petref:menu")]]
            )
            await q.edit_message_text(
                f"📸 <b>請直接從手機相簿傳送一張清楚的【{html.escape(pet_name)}】照片</b>\n"
                "（建議光線明亮、能看清楚毛色與臉部的正面或側面照，傳送後即自動保存並啟用比對！）",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
        elif data == "petref:view":
            loaded = self._load_pet_ref_images()
            if not loaded:
                await q.answer("尚未設定任何參考照", show_alert=True)
                return
            await q.answer(f"傳送 {len(loaded)} 張參考照中...")
            for p_name, p_bytes in loaded.items():
                try:
                    await self._send_photo_safe(
                        chat_id=cid,
                        image_bytes=p_bytes,
                        filename=f"ref_{p_name}.jpg",
                        caption=f"🐶 <b>【{html.escape(p_name)}】目前認狗參考照</b>",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass
        elif data == "petref:clear":
            self._clear_pet_ref_files()
            await q.answer("已清除全部參考照")
            t, kb = self._render_pet_refs_menu()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:preset_realtime":
            self.cfg.checkin_interval_minutes = 10
            self.cfg.out_of_view_alert_minutes = 30
            self.cfg.checkin_send_periodic_photo = True
            self.cfg.cooldown_seconds = 15
            self.cfg.motion_threshold = 0.025
            self.cfg.auto_record_clip = True
            self.cfg.gemini_filter_pets_only = True
            self.store.save()
            await q.answer("⚡ 已套用高頻即時追蹤（10分巡檢＋15秒冷卻＋自動錄影）！", show_alert=True)
            t, kb = self._render_settings_guard()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:toggle_rec":
            self.cfg.auto_record_clip = not self.cfg.auto_record_clip
            self.store.save()
            await q.answer("已更新自動錄影")
            t, kb = self._render_settings_cams()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:toggle_ai":
            self.cfg.gemini_filter_pets_only = not self.cfg.gemini_filter_pets_only
            self.store.save()
            await q.answer(
                "已開啟「只測寵物」模式" if self.cfg.gemini_filter_pets_only else "已關閉「只測寵物」過濾"
            )
            t, kb = self._render_settings_pets()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:toggle_no_person":
            self.cfg.ignore_when_person_present = not self.cfg.ignore_when_person_present
            self.store.save()
            await q.answer(
                "已開啟「有人入鏡略過」（絕不拍人）"
                if self.cfg.ignore_when_person_present
                else "已切換為僅過濾純人影／人走過"
            )
            t, kb = self._render_settings_pets()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:toggle_checkin_photo":
            self.cfg.checkin_send_periodic_photo = not self.cfg.checkin_send_periodic_photo
            self.store.save()
            await q.answer(
                "已開啟定時平安報照片與短片"
                if self.cfg.checkin_send_periodic_photo
                else "已改為安靜巡檢（僅離鏡或異常才提醒）"
            )
            t, kb = self._render_settings_pets()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:menu_checkin":
            await q.answer()
            cur_ci = int(self.cfg.checkin_interval_minutes)
            cam_cnt = max(1, len(self._cams))
            opts = [
                ("關閉（最省）", 0),
                ("15分", 15),
                ("30分", 30),
                ("60分(1h)", 60),
                ("120分(2h)", 120),
                ("180分(3h)", 180),
            ]
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            f"{'✅ ' if cur_ci == v else ''}{lbl}",
                            callback_data=f"cfg:set_checkin:{v}",
                        )
                        for lbl, v in opts[:3]
                    ],
                    [
                        InlineKeyboardButton(
                            f"{'✅ ' if cur_ci == v else ''}{lbl}",
                            callback_data=f"cfg:set_checkin:{v}",
                        )
                        for lbl, v in opts[3:]
                    ],
                    [
                        InlineKeyboardButton("💰 防爆上限", callback_data="cfg:menu_budget"),
                        InlineKeyboardButton("‹ 返回守護設定", callback_data="cfg:cat_guard"),
                    ],
                ]
            )
            cur_calls = int((1440 / cur_ci) * cam_cnt) if cur_ci > 0 else 0
            cur_desc = f"每 {cur_ci} 分鐘（每日純巡檢約 {cur_calls} 次）" if cur_ci > 0 else "關閉（0 次）"
            await q.edit_message_text(
                "⏱️ <b>選擇定時在鏡巡檢頻率</b>\n"
                f"目前：<b>{cur_desc}</b>（共 {cam_cnt} 台鏡頭）\n\n"
                f"• 每 <b>60 分</b>：{cam_cnt * 24} 次/天（推薦，留足額度給動態）\n"
                f"• 每 <b>120 分</b>：{cam_cnt * 12} 次/天（超省）\n"
                f"• 每 <b>180 分</b>：{cam_cnt * 8} 次/天（極省）\n"
                "• <b>關閉</b>：0 次/天（完全靠動態偵測＋隨時手動點「🌿 看毛孩」）",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
        elif data.startswith("cfg:set_checkin:"):
            self.cfg.checkin_interval_minutes = int(data.split(":", 2)[2])
            self.store.save()
            await q.answer("已更新定時巡檢頻率")
            t, kb = self._render_settings_guard()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:menu_oov":
            await q.answer()
            cur_oov = int(self.cfg.out_of_view_alert_minutes)
            opts = [
                ("關閉", 0),
                ("30分", 30),
                ("60分", 60),
                ("120分(2h)", 120),
                ("180分(3h)", 180),
                ("240分(4h)", 240),
            ]
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            f"{'✅ ' if cur_oov == v else ''}{lbl}",
                            callback_data=f"cfg:set_oov:{v}",
                        )
                        for lbl, v in opts[:3]
                    ],
                    [
                        InlineKeyboardButton(
                            f"{'✅ ' if cur_oov == v else ''}{lbl}",
                            callback_data=f"cfg:set_oov:{v}",
                        )
                        for lbl, v in opts[3:]
                    ],
                    [InlineKeyboardButton("‹ 返回毛孩與安全", callback_data="cfg:cat_pets")],
                ]
            )
            await q.edit_message_text(
                "👀 <b>選擇離鏡提醒門檻</b>\n（超過設定時間未出現在鏡頭內即主動提醒你找狗狗；建議大於巡檢頻率）",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
        elif data.startswith("cfg:set_oov:"):
            self.cfg.out_of_view_alert_minutes = int(data.split(":", 2)[2])
            self.store.save()
            await q.answer("已更新離鏡提醒時間")
            t, kb = self._render_settings_pets()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:toggle_burst":
            self.cfg.burst_analysis_enabled = not self.cfg.burst_analysis_enabled
            self.store.save()
            await q.answer(
                "已切換為 3 連拍動作判斷" if self.cfg.burst_analysis_enabled else "已切換為單張快速判斷"
            )
            t, kb = self._render_settings_guard()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:menu_sens":
            await q.answer()
            cur_th = round(self.cfg.motion_threshold, 3)
            opts = [
                ("極靈敏 1.5%", "0.015"),
                ("標準 3.5%", "0.035"),
                ("省額度 4.5%", "0.045"),
                ("抗雜訊 6.0%", "0.060"),
            ]
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            f"{'✅ ' if abs(cur_th - float(v)) < 0.001 else ''}{lbl}",
                            callback_data=f"cfg:set_sens:{v}",
                        )
                        for lbl, v in opts[:2]
                    ],
                    [
                        InlineKeyboardButton(
                            f"{'✅ ' if abs(cur_th - float(v)) < 0.001 else ''}{lbl}",
                            callback_data=f"cfg:set_sens:{v}",
                        )
                        for lbl, v in opts[2:]
                    ],
                    [InlineKeyboardButton("‹ 返回守護設定", callback_data="cfg:cat_guard")],
                ]
            )
            await q.edit_message_text(
                "🎚️ <b>選擇動態偵測靈敏度</b>（數值越高越省額度、越抗光影／電視雜訊）",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
        elif data.startswith("cfg:set_sens:"):
            self.cfg.motion_threshold = float(data.split(":", 2)[2])
            self.store.save()
            await q.answer("已更新靈敏度")
            t, kb = self._render_settings_guard()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:menu_cd":
            await q.answer()
            cur_cd = int(self.cfg.cooldown_seconds)
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            f"{'✅ ' if cur_cd == s else ''}{s}秒",
                            callback_data=f"cfg:set_cd:{s}",
                        )
                        for s in (15, 30, 60)
                    ],
                    [
                        InlineKeyboardButton(
                            f"{'✅ ' if cur_cd == s else ''}{s}秒",
                            callback_data=f"cfg:set_cd:{s}",
                        )
                        for s in (120, 180, 300)
                    ],
                    [InlineKeyboardButton("‹ 返回守護設定", callback_data="cfg:cat_guard")],
                ]
            )
            await q.edit_message_text(
                "⏱️ <b>選擇通知冷卻秒數</b>（同台鏡頭拍到狗狗後多久才再叫一次 AI；推薦 180~300 秒最省額度）",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
        elif data.startswith("cfg:set_cd:"):
            self.cfg.cooldown_seconds = int(data.split(":", 2)[2])
            self.store.save()
            await q.answer("已更新冷卻秒數")
            t, kb = self._render_settings_guard()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:menu_len":
            await q.answer()
            cur_len = int(self.cfg.clip_duration_seconds)
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            f"{'✅ ' if cur_len == s else ''}{s}秒",
                            callback_data=f"cfg:set_len:{s}",
                        )
                        for s in (8, 12, 18, 25)
                    ],
                    [InlineKeyboardButton("‹ 返回鏡頭與錄影", callback_data="cfg:cat_cams")],
                ]
            )
            await q.edit_message_text("🎞️ <b>選擇自動錄影短片長度</b>", parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data.startswith("cfg:set_len:"):
            self.cfg.clip_duration_seconds = int(data.split(":", 2)[2])
            self.store.save()
            await q.answer("已更新短片長度")
            t, kb = self._render_settings_cams()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:menu_zones":
            await q.answer()
            rows = [
                [
                    InlineKeyboardButton(
                        f"{'✅ ' if not self.cfg.watch_zones else '⬜ '}全畫面偵測",
                        callback_data="cfg:tz:_all_",
                    )
                ]
            ]
            for k, zr in self.cfg.zones.items():
                rows.append(
                    [
                        InlineKeyboardButton(
                            f"{'✅ ' if k in self.cfg.watch_zones else '⬜ '}{zr.name}",
                            callback_data=f"cfg:tz:{k}",
                        )
                    ]
                )
            rows.append([InlineKeyboardButton("‹ 返回毛孩與安全", callback_data="cfg:cat_pets")])
            await q.edit_message_text(
                "📍 <b>選擇要監控的區域</b>\n（可用 <code>/setzone key:中文 x1,y1,x2,y2</code> 新增自訂區域）",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(rows),
            )
        elif data.startswith("cfg:tz:"):
            self.store.toggle_watch_zone(data.split(":", 2)[2])
            await q.answer("已更新區域設定")
            t, kb = self._render_settings_pets()
            await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "diag:refresh":
            await q.answer("已重新整理即時狀態")
            t, kb = self._render_status()
            try:
                await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
            except Exception:
                pass
        elif data == "diag:test_ai":
            await q.answer("正在截圖並呼叫 Gemini AI 測試...")
            asyncio.create_task(self._run_live_ai_test(cid))
        elif data == "upd:check":
            await q.answer("檢查 GitHub 更新中...")
            await self._send_update_check(cid, edit_msg=q.message)
        elif data.startswith("upd:apply:"):
            sha = data.split(":", 2)[2]
            await q.answer("開始線上更新...")
            asyncio.create_task(self._apply_update(cid, sha))
        elif data == "mem:list":
            await q.answer("已重新整理家庭成員名單")
            t, kb = self._render_members(cid)
            try:
                await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
            except Exception:
                pass
        elif data.startswith("mem:approve:"):
            if cid != self.settings.telegram_chat_id:
                await q.answer("⛔ 僅主管理員可核准新成員加入", show_alert=True)
                return
            try:
                target_id = int(data.split(":", 2)[2].strip())
            except ValueError:
                await q.answer("無效的 Chat ID", show_alert=True)
                return
            req_info = self._pending_join_requests.pop(target_id, None) or {}
            req_name = str(req_info.get("name") or target_id)
            self.store.add_member(target_id)
            await q.answer(f"✅ 已核准 {req_name} 加入！", show_alert=True)
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("👨‍👩‍👧 查看家庭成員名單", callback_data="mem:list"),
                        InlineKeyboardButton("⚙️ 設定中心", callback_data="cfg:main"),
                    ]
                ]
            )
            try:
                await q.edit_message_text(
                    f"✅ <b>已核准【{html.escape(req_name)}】</b>（<code>{target_id}</code>）加入寵物監控家庭名單！\n"
                    "系統已同步傳送歡迎訊息與底部快捷選單到對方手機。",
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                )
            except Exception:
                pass
            if self._app is not None:
                try:
                    await self._send_ghibli_welcome(
                        target_id,
                        headline="🎉 <b>歡迎加入陽光毛孩小屋！</b>",
                        extra_note="✨ 管理員已為你開通權限，一起隨時守護毛孩吧 🐾",
                    )
                except Exception:
                    logger.warning("傳送核准歡迎訊息給 target_id=%s 失敗", target_id)
        elif data.startswith("mem:deny:"):
            if cid != self.settings.telegram_chat_id:
                await q.answer("⛔ 僅主管理員可處理加入申請", show_alert=True)
                return
            try:
                target_id = int(data.split(":", 2)[2].strip())
            except ValueError:
                await q.answer("無效的 Chat ID", show_alert=True)
                return
            req_info = self._pending_join_requests.pop(target_id, None) or {}
            req_name = str(req_info.get("name") or target_id)
            await q.answer(f"已拒絕 {req_name} 的申請")
            try:
                await q.edit_message_text(
                    f"❌ 已拒絕 <b>{html.escape(req_name)}</b>（<code>{target_id}</code>）的加入申請。",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton("👨‍👩‍👧 查看家庭成員名單", callback_data="mem:list")]]
                    ),
                )
            except Exception:
                pass
        elif data.startswith("mem:del:"):
            if cid != self.settings.telegram_chat_id:
                await q.answer("⛔ 僅主管理員可移除家庭成員", show_alert=True)
                return
            try:
                target_id = int(data.split(":", 2)[2].strip())
            except ValueError:
                await q.answer("無效的 Chat ID", show_alert=True)
                return
            ok = self.store.remove_member(target_id)
            await q.answer(
                f"🗑️ 已移除成員 {target_id}" if ok else "⚠️ 無法移除（找不到或為主管理員）",
                show_alert=True,
            )
            t, kb = self._render_members(cid)
            try:
                await q.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
            except Exception:
                pass

    async def _post_init(self, app: Application) -> None:
        await app.bot.set_my_commands(
            [
                BotCommand("start", "🏡 開啟吉卜力陽光小屋選單"),
                BotCommand("where", "🌿 馬上看看 Natasha / Wanda 現況"),
                BotCommand("snap", "📸 拍下即時窗邊畫面"),
                BotCommand("clip", "🎬 開啟毛孩小影廳／錄短片"),
                BotCommand("today", "📖 翻開毛孩今日成長日記"),
                BotCommand("health", "🩺 7 天看診用健康本"),
                BotCommand("home", "🏡 切換「在家靜音中」"),
                BotCommand("away", "🍃 切換「外出守護中」"),
                BotCommand("find", "🔍 全部鏡頭左右掃描找毛孩"),
                BotCommand("highlight", "✨ 剪輯今日毛孩精華縮時"),
                BotCommand("ptz", "🕹️ 轉動 Tapo 雲台鏡頭"),
                BotCommand("cams", "📷 管理多台攝影機"),
                BotCommand("settings", "⚙️ 開啟 iPhone 風小屋設定"),
                BotCommand("members", "👨‍👩‍👧 家人共用與一鍵核准"),
                BotCommand("status", "📡 檢查小屋系統狀態"),
                BotCommand("update", "🔄 從 GitHub 一鍵更新"),
                BotCommand("daily", "📅 設定每日溫馨日報時間"),
                BotCommand("setpets", "🏷️ 更改鎖定辨識的狗狗名稱"),
                BotCommand("addcam", "➕ 新增 Tapo 攝影機"),
                BotCommand("renamecam", "✏️ 更改攝影機名稱"),
                BotCommand("delcam", "🗑️ 移除攝影機"),
                BotCommand("setzone", "📍 新增自訂監控區域"),
                BotCommand("setkey", "🤖 設定 Gemini API Key"),
                BotCommand("setip", "📡 更改攝影機區網 IP"),
                BotCommand("mute", "🔕 暫停推播通知"),
                BotCommand("unmute", "🔔 恢復推播通知"),
            ]
        )
        for cam_key in list(self._cams.keys()):
            self._start_camera_monitor(cam_key)
        self._daily_task = asyncio.create_task(self._daily_report_loop())
        self._checkin_task = asyncio.create_task(self._checkin_loop())
        self._watchdog_task = asyncio.create_task(self._camera_watchdog_loop())

        just_updated = self.updater.consume_just_updated_notice()
        icon_flag = Path(self.settings.data_dir) / ".icon_menu_v3_ghibli_sent"
        if not icon_flag.exists():
            icon_flag.parent.mkdir(parents=True, exist_ok=True)
            icon_flag.write_text("ok", encoding="utf-8")
            ver_note = f"✨ 已更新至版本 <code>{html.escape(just_updated)}</code>，全新吉卜力 × iPhone 直覺介面啟用！" if just_updated else "✨ 全新吉卜力 × iPhone 精簡 6 鍵介面已啟用！"
            for cid in list(self.cfg.allowed_chat_ids):
                try:
                    await self._send_ghibli_welcome(
                        cid,
                        headline="🏡 <b>陽光毛孩小屋・全新吉卜力介面登場！</b>",
                        extra_note=ver_note,
                    )
                except Exception:
                    pass
        elif just_updated:
            for cid in list(self.cfg.allowed_chat_ids):
                try:
                    await app.bot.send_message(
                        chat_id=cid,
                        text=f"✨ <b>陽光毛孩小屋已更新完成！</b>（版本 <code>{html.escape(just_updated)}</code>）",
                        parse_mode=ParseMode.HTML,
                        reply_markup=self._main_icon_keyboard(),
                    )
                except Exception:
                    pass

    async def _post_shutdown(self, app: Application) -> None:
        for cam_key in list(self._cams.keys()):
            self._stop_camera_monitor(cam_key)
        if self._daily_task:
            self._daily_task.cancel()
        if self._checkin_task:
            self._checkin_task.cancel()
        if self._watchdog_task:
            self._watchdog_task.cancel()
        self.storage.close()

    def run(self) -> None:
        app = (
            Application.builder()
            .token(self.settings.telegram_bot_token)
            .concurrent_updates(True)
            .connect_timeout(15.0)
            .read_timeout(30.0)
            .write_timeout(60.0)
            .media_write_timeout(90.0)
            .pool_timeout(20.0)
            .connection_pool_size(16)
            .post_init(self._post_init)
            .post_shutdown(self._post_shutdown)
            .build()
        )
        self._app = app
        for name, handler in [
            ("start", self.cmd_start),
            ("help", self.cmd_start),
            ("where", self.cmd_where),
            ("health", self.cmd_health),
            ("home", self.cmd_home),
            ("away", self.cmd_away),
            ("highlight", self.cmd_highlight),
            ("find", self.cmd_find),
            ("settings", self.cmd_settings),
            ("snap", self.cmd_snap),
            ("clip", self.cmd_clip),
            ("today", self.cmd_today),
            ("cams", self.cmd_cams),
            ("addcam", self.cmd_addcam),
            ("renamecam", self.cmd_renamecam),
            ("delcam", self.cmd_delcam),
            ("ptz", self.cmd_ptz),
            ("mute", self.cmd_mute),
            ("unmute", self.cmd_unmute),
            ("daily", self.cmd_daily),
            ("members", self.cmd_members),
            ("addmember", self.cmd_addmember),
            ("removemember", self.cmd_removemember),
            ("setzone", self.cmd_setzone),
            ("setpets", self.cmd_setpets),
            ("setkey", self.cmd_setkey),
            ("setip", self.cmd_setip),
            ("update", self.cmd_update),
            ("status", self.cmd_status),
        ]:
            app.add_handler(CommandHandler(name, handler))
        app.add_handler(CallbackQueryHandler(self.handle_callback))
        app.add_handler(MessageHandler(filters.PHOTO, self.handle_photo_upload))
        app.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_icon_menu)
        )
        app.run_polling(allowed_updates=Update.ALL_TYPES)
