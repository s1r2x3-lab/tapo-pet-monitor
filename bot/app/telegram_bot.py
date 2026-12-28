"""Telegram Bot 全功能互動介面、動態設定中心、每日日報與 GitHub 一鍵更新。"""

from __future__ import annotations

import asyncio
import html
import io
import json
import logging
import os
import re
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Coroutine

import paho.mqtt.client as mqtt
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from app.config import Settings, resolve_tz
from app.event_processor import NotificationAction, PetEventProcessor
from app.frigate_client import ClipTooLargeError, FrigateClient
from app.gemini_analyzer import GeminiPetAnalyzer
from app.runtime_config import RuntimeConfigStore
from app.storage import EventStorage
from app.updater import GitHubUpdater

logger = logging.getLogger(__name__)

HHMM_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _authorized_only(
    func: Callable[..., Coroutine[Any, Any, None]],
) -> Callable[..., Coroutine[Any, Any, None]]:
    """限制僅允許授權名單中的聊天室操作監視器，保護居家隱私。"""

    @wraps(func)
    async def wrapper(
        self: "PetMonitorBot", update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        chat = update.effective_chat
        if chat is None or chat.id not in self.runtime_store.config.allowed_chat_ids:
            logger.warning("拒絕未授權 Chat ID 的請求：%s", chat.id if chat else "unknown")
            if update.message:
                await update.message.reply_text("⛔ 權限不足：此機器人僅限授權家庭成員使用。")
            elif update.callback_query:
                await update.callback_query.answer("⛔ 權限不足", show_alert=True)
            return
        await func(self, update, context)

    return wrapper


class PetMonitorBot:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.tz = resolve_tz(settings.tz)
        self.runtime_store = RuntimeConfigStore(settings)
        self.storage = EventStorage(settings.db_path, settings.tz)
        self.frigate = FrigateClient(settings.frigate_url)
        self.analyzer = GeminiPetAnalyzer(
            self.runtime_store.config.gemini_api_key,
            self.runtime_store.config.gemini_model,
        )
        self.processor = PetEventProcessor(
            settings, self.storage, runtime_store=self.runtime_store
        )
        data_dir = (
            Path(settings.db_path).parent
            if settings.db_path != ":memory:"
            else Path("/app/data")
        )
        self.updater = GitHubUpdater(
            repo=settings.github_repo,
            branch=settings.github_branch,
            token=settings.github_token,
            state_file=data_dir / "update_state.json",
        )

        self._loop: asyncio.AbstractEventLoop | None = None
        self._app: Application | None = None
        self._mqtt_connected = False
        self._daily_task: asyncio.Task[None] | None = None
        self._last_daily_sent_date: str = ""
        self._mqtt_client = self._build_mqtt_client()

    @property
    def cfg(self):
        return self.runtime_store.config

    def _build_mqtt_client(self) -> mqtt.Client:
        client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id="pet-telegram-bot",
            protocol=mqtt.MQTTv311,
        )
        client.on_connect = self._on_mqtt_connect
        client.on_disconnect = self._on_mqtt_disconnect
        client.on_message = self._on_mqtt_message
        client.reconnect_delay_set(min_delay=2, max_delay=30)
        return client

    def _on_mqtt_connect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: Any,
        reason_code: Any,
        properties: Any,
    ) -> None:
        if reason_code == 0:
            self._mqtt_connected = True
            client.subscribe(self.settings.mqtt_topic)
            logger.info(
                "已連線至 MQTT (%s:%s) 並訂閱 %s",
                self.settings.mqtt_host,
                self.settings.mqtt_port,
                self.settings.mqtt_topic,
            )
        else:
            logger.error("MQTT 連線失敗，reason_code=%s", reason_code)

    def _on_mqtt_disconnect(
        self,
        client: mqtt.Client,
        userdata: Any,
        disconnect_flags: Any,
        reason_code: Any,
        properties: Any,
    ) -> None:
        self._mqtt_connected = False
        logger.warning("MQTT 連線中斷（reason_code=%s），將自動重連...", reason_code)

    def _on_mqtt_message(
        self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage
    ) -> None:
        if self._loop is None:
            return
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
        except Exception as exc:
            logger.debug("略過非 JSON MQTT 訊息：%s", exc)
            return
        asyncio.run_coroutine_threadsafe(self._handle_frigate_event(payload), self._loop)

    async def _handle_frigate_event(self, payload: dict[str, Any]) -> None:
        try:
            actions = self.processor.process_payload(payload)
            for action in actions:
                if action.kind == "snapshot":
                    await self._dispatch_snapshot(action)
                elif action.kind == "clip":
                    asyncio.create_task(self._dispatch_clip_with_delay(action))
        except Exception:
            logger.exception("處理 Frigate 事件時發生錯誤")

    async def _dispatch_snapshot(self, action: NotificationAction) -> None:
        if self._app is None:
            return
        try:
            image_bytes = await self.frigate.get_event_snapshot(action.event_id)
        except Exception as exc:
            logger.warning("抓取事件截圖失敗 (%s)，改抓即時畫面：%s", action.event_id, exc)
            try:
                image_bytes = await self.frigate.get_live_snapshot(action.camera)
            except Exception as live_exc:
                logger.error("抓取即時畫面也失敗：%s", live_exc)
                return

        caption = action.caption_html
        if self.analyzer.enabled:
            pet_hint = self.cfg.display_label(action.label)
            zone_hint = "、".join(self.cfg.display_zone(z) for z in action.zones)
            vision = await self.analyzer.analyze_snapshot(
                image_bytes,
                pet_hint=pet_hint,
                zone_hint=zone_hint,
            )
            if vision is not None:
                if not vision.has_pet and self.cfg.gemini_filter_false_positives:
                    logger.info(
                        "Gemini AI 二次判定非真實寵物（event_id=%s，說明：%s），略過推播。",
                        action.event_id,
                        vision.summary,
                    )
                    self.processor.mark_ai_rejected(action.event_id)
                    return
                if vision.activity or vision.summary:
                    self.storage.update_ai_analysis(
                        action.event_id, vision.activity, vision.summary
                    )
                    ai_parts = []
                    if vision.activity:
                        ai_parts.append(f"<b>{html.escape(vision.activity)}</b>")
                    if vision.summary:
                        ai_parts.append(html.escape(vision.summary))
                    caption = f"{caption}\n🤖 AI 行為：{' — '.join(ai_parts)}"

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🎬 取得短片", callback_data=f"clip:{action.event_id}"),
                    InlineKeyboardButton("📸 即時畫面", callback_data=f"snap:{action.camera}"),
                ],
                [
                    InlineKeyboardButton("🔕 靜音 30 分鐘", callback_data="mute:30"),
                    InlineKeyboardButton("⚙️ 設定", callback_data="cfg:main"),
                ],
            ]
        )

        for chat_id in list(self.cfg.allowed_chat_ids):
            buf = io.BytesIO(image_bytes)
            buf.name = f"{action.event_id}.jpg"
            try:
                await self._app.bot.send_photo(
                    chat_id=chat_id,
                    photo=buf,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                )
            except Exception:
                logger.exception("傳送截圖至 Telegram chat_id=%s 失敗", chat_id)

    async def _dispatch_clip_with_delay(self, action: NotificationAction) -> None:
        if self._app is None:
            return
        await asyncio.sleep(self.settings.clip_fetch_delay_seconds)
        try:
            clip_bytes = await self.frigate.get_event_clip(action.event_id)
        except ClipTooLargeError as exc:
            for chat_id in list(self.cfg.allowed_chat_ids):
                await self._app.bot.send_message(
                    chat_id=chat_id,
                    text=f"{action.caption_html}\n\n⚠️ {html.escape(str(exc))}",
                    parse_mode=ParseMode.HTML,
                )
            return
        except Exception as exc:
            logger.warning("下載事件短片失敗 (%s)：%s", action.event_id, exc)
            return

        for chat_id in list(self.cfg.allowed_chat_ids):
            buf = io.BytesIO(clip_bytes)
            buf.name = f"{action.event_id}.mp4"
            try:
                await self._app.bot.send_video(
                    chat_id=chat_id,
                    video=buf,
                    caption=action.caption_html,
                    parse_mode=ParseMode.HTML,
                    supports_streaming=True,
                )
            except Exception:
                logger.exception("傳送短片至 Telegram chat_id=%s 失敗", chat_id)

    # ------------------------------------------------------------------
    # 每日定時寵物日報排程
    # ------------------------------------------------------------------

    async def _daily_report_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(30)
                target = self.cfg.daily_report_time
                if not target or not self._app:
                    continue
                now = datetime.now(self.tz)
                today_key = now.strftime("%Y-%m-%d")
                if now.strftime("%H:%M") == target and self._last_daily_sent_date != today_key:
                    self._last_daily_sent_date = today_key
                    events = self.storage.get_today_events(now=now)
                    summary = "🌙 <b>每日定時寵物日報</b>\n\n" + self.processor.format_today_summary(
                        events, now=now
                    )
                    for chat_id in list(self.cfg.allowed_chat_ids):
                        try:
                            await self._app.bot.send_message(
                                chat_id=chat_id,
                                text=summary,
                                parse_mode=ParseMode.HTML,
                            )
                        except Exception:
                            logger.exception("發送每日日報至 chat_id=%s 失敗", chat_id)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("每日日報排程迴圈發生錯誤")

    # ------------------------------------------------------------------
    # Telegram 互動設定面板（/settings）
    # ------------------------------------------------------------------

    def _render_settings_panel(self) -> tuple[str, InlineKeyboardMarkup]:
        c = self.cfg
        pets = "、".join(c.display_label(p) for p in sorted(c.pet_labels))
        zones = (
            "、".join(c.display_zone(z) for z in sorted(c.watch_zones))
            if c.watch_zones
            else "全部畫面（所有區域）"
        )
        muted_until = self.processor.muted_until_datetime()
        notify_str = f"🔕 靜音至 {muted_until.strftime('%H:%M')}" if muted_until else "🔔 開啟中"
        daily_str = f"每天 {c.daily_report_time}" if c.daily_report_time else "關閉"
        ai_str = (
            f"🟢 已啟用（防誤報：{'開' if c.gemini_filter_false_positives else '關'}）"
            if self.analyzer.enabled
            else "⚪ 未啟用（可用 /setkey 設定）"
        )

        text = (
            "⚙️ <b>寵物監控設定中心</b>（所有調整皆立即生效並自動保存）\n\n"
            f"• 推播通知：{notify_str}\n"
            f"• 自動補發短片：{'🟢 開啟' if c.auto_send_clip else '⚪ 關閉'}\n"
            f"• 防洗版冷卻：<b>{c.notify_cooldown_seconds} 秒</b>\n"
            f"• 偵測信心度門檻：<b>{int(round(c.min_confidence * 100))}%</b>\n"
            f"• 追蹤對象：{html.escape(pets)}\n"
            f"• 監控區域：{html.escape(zones)}\n"
            f"• Gemini 行為判讀：{ai_str}\n"
            f"• 每日定時日報：{daily_str}\n"
            f"• 已授權 iPhone/群組數：<b>{len(c.allowed_chat_ids)}</b>\n\n"
            "💡 進階文字指令：<code>/daily 21:00</code>、<code>/addmember ID</code>、"
            "<code>/setzone key:中文</code>、<code>/setkey API_KEY</code>"
        )

        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        f"🎬 自動短片：{'開' if c.auto_send_clip else '關'}",
                        callback_data="cfg:toggle_clip",
                    ),
                    InlineKeyboardButton(
                        f"🤖 AI防誤報：{'開' if c.gemini_filter_false_positives else '關'}",
                        callback_data="cfg:toggle_ai_fp",
                    ),
                ],
                [
                    InlineKeyboardButton("⏱️ 冷卻秒數", callback_data="cfg:menu_cooldown"),
                    InlineKeyboardButton("🎯 信心度門檻", callback_data="cfg:menu_conf"),
                ],
                [
                    InlineKeyboardButton("🐾 追蹤寵物", callback_data="cfg:menu_pets"),
                    InlineKeyboardButton("📍 監控區域", callback_data="cfg:menu_zones"),
                ],
                [
                    InlineKeyboardButton("🔄 檢查 GitHub 更新", callback_data="upd:check"),
                    InlineKeyboardButton("♻️ 重啟 Frigate", callback_data="cfg:restart_frigate"),
                ],
            ]
        )
        return text, kb

    def _render_cooldown_menu(self) -> tuple[str, InlineKeyboardMarkup]:
        cur = self.cfg.notify_cooldown_seconds
        options = [15, 30, 60, 180, 300]
        row = [
            InlineKeyboardButton(
                f"{'✅ ' if sec == cur else ''}{sec}秒",
                callback_data=f"cfg:set_cd:{sec}",
            )
            for sec in options
        ]
        kb = InlineKeyboardMarkup(
            [row[:3], row[3:], [InlineKeyboardButton("⬅️ 返回設定中心", callback_data="cfg:main")]]
        )
        return f"⏱️ <b>選擇通知冷卻時間</b>（目前：{cur} 秒）\n同一區域在此秒數內不會重複洗版通知。", kb

    def _render_conf_menu(self) -> tuple[str, InlineKeyboardMarkup]:
        cur = int(round(self.cfg.min_confidence * 100))
        options = [50, 60, 70, 80]
        row = [
            InlineKeyboardButton(
                f"{'✅ ' if pct == cur else ''}{pct}%",
                callback_data=f"cfg:set_conf:{pct}",
            )
            for pct in options
        ]
        kb = InlineKeyboardMarkup(
            [row, [InlineKeyboardButton("⬅️ 返回設定中心", callback_data="cfg:main")]]
        )
        return (
            f"🎯 <b>選擇 AI 偵測最低信心度</b>（目前：{cur}%）\n"
            "數值越高越不容易誤判，數值越低越靈敏。",
            kb,
        )

    def _render_pets_menu(self) -> tuple[str, InlineKeyboardMarkup]:
        cur = self.cfg.pet_labels
        choices = [("cat", "🐱 貓咪"), ("dog", "🐶 狗狗"), ("bird", "🐦 鳥寶")]
        row = [
            InlineKeyboardButton(
                f"{'✅ ' if key in cur else '⬜ '}{label}",
                callback_data=f"cfg:toggle_pet:{key}",
            )
            for key, label in choices
        ]
        kb = InlineKeyboardMarkup(
            [row, [InlineKeyboardButton("⬅️ 返回設定中心", callback_data="cfg:main")]]
        )
        return "🐾 <b>選擇要追蹤的寵物類型</b>（可複選，至少保留一項）", kb

    def _render_zones_menu(self) -> tuple[str, InlineKeyboardMarkup]:
        watch = self.cfg.watch_zones
        known_zones = sorted(set(self.cfg.zone_display_names.keys()) | watch)
        rows = [
            [
                InlineKeyboardButton(
                    f"{'✅ ' if not watch else '⬜ '}全部畫面（不限區域）",
                    callback_data="cfg:toggle_zone:_all_",
                )
            ]
        ]
        buf: list[InlineKeyboardButton] = []
        for z in known_zones:
            label = self.cfg.display_zone(z)
            buf.append(
                InlineKeyboardButton(
                    f"{'✅ ' if z in watch else '⬜ '}{label}",
                    callback_data=f"cfg:toggle_zone:{z}",
                )
            )
            if len(buf) == 2:
                rows.append(buf)
                buf = []
        if buf:
            rows.append(buf)
        rows.append([InlineKeyboardButton("⬅️ 返回設定中心", callback_data="cfg:main")])

        text = (
            "📍 <b>選擇要推播通知的區域</b>\n"
            "• 選「全部畫面」：只要拍到寵物就推播\n"
            "• 勾選特定區域：只有寵物進入這些區域才推播\n"
            "• 新增自訂區域名稱：輸入 <code>/setzone balcony:陽台</code>"
        )
        return text, InlineKeyboardMarkup(rows)

    # ------------------------------------------------------------------
    # Telegram 指令處理
    # ------------------------------------------------------------------

    @_authorized_only
    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        text = (
            "🐾 <b>Tapo 寵物監控系統已就緒</b>\n\n"
            "常用指令（所有設定與更新皆可在 Telegram 完成）：\n"
            "• /snap — 立即查看監視器即時畫面\n"
            "• /clip — 取得最近一次寵物活動短片\n"
            "• /today — 查看今日寵物活動與 AI 行為統計\n"
            "• /ptz — 控制 Tapo 雲台鏡頭旋轉\n"
            "• /settings — 開啟互動式設定中心（全按鈕操作）\n"
            "• /update — 檢查並一鍵套用 GitHub 最新版\n"
            "• /daily — 設定每日定時日報（例：<code>/daily 21:00</code>）\n"
            "• /members — 管理授權 iPhone／家人共用名單\n"
            "• /mute / /unmute — 暫停或恢復通知\n"
            "• /status — 檢查系統連線狀態"
        )
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "📸 即時畫面", callback_data=f"snap:{self.settings.default_camera}"
                    ),
                    InlineKeyboardButton("📊 今日統計", callback_data="today"),
                ],
                [
                    InlineKeyboardButton("🎬 最新短片", callback_data="latest_clip"),
                    InlineKeyboardButton("🕹️ 旋轉鏡頭", callback_data="ptz_menu"),
                ],
                [
                    InlineKeyboardButton("⚙️ 設定中心", callback_data="cfg:main"),
                    InlineKeyboardButton("🔄 檢查更新", callback_data="upd:check"),
                ],
            ]
        )
        if update.message:
            await update.message.reply_text(
                text, parse_mode=ParseMode.HTML, reply_markup=keyboard
            )

    @_authorized_only
    async def cmd_settings(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        text, kb = self._render_settings_panel()
        if update.message:
            await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    @_authorized_only
    async def cmd_update(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message:
            msg = await update.message.reply_text("🔍 正在連線 GitHub 檢查最新版本...")
            await self._send_update_check(update.effective_chat.id, edit_message=msg)  # type: ignore[union-attr]

    async def _send_update_check(self, chat_id: int, edit_message: Any = None) -> None:
        if self._app is None:
            return
        try:
            info = await self.updater.check_update()
        except Exception as exc:
            err_text = (
                f"❌ 檢查 GitHub 更新失敗：<code>{html.escape(str(exc))}</code>\n\n"
                "💡 若你的儲存庫為 Private，請在 `.env` 填入具 Contents 唯讀權限的 `GITHUB_TOKEN`，"
                "或將儲存庫設為 Public。"
            )
            if edit_message is not None:
                await edit_message.edit_text(err_text, parse_mode=ParseMode.HTML)
            else:
                await self._app.bot.send_message(
                    chat_id=chat_id, text=err_text, parse_mode=ParseMode.HTML
                )
            return

        cur_short = info.current_sha[:7] if info.current_sha else "初始版本"
        latest_short = info.latest_sha[:7]
        status_line = "🆕 <b>發現新版本！</b>" if info.has_update else "✅ 目前已是最新版本（仍可強制重新同步）。"
        text = (
            f"🔄 <b>GitHub 線上更新中心</b>\n"
            f"• 儲存庫：<code>{html.escape(info.repo)}</code>（{html.escape(info.branch)}）\n"
            f"• 目前版本：<code>{cur_short}</code>\n"
            f"• 最新版本：<code>{latest_short}</code>\n"
            f"• 更新說明：{html.escape(info.commit_message or '(無)')}\n\n"
            f"{status_line}"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "🚀 立即拉取最新版並自動重啟",
                        callback_data=f"upd:apply:{info.latest_sha}",
                    )
                ],
                [InlineKeyboardButton("⬅️ 返回設定中心", callback_data="cfg:main")],
            ]
        )
        if edit_message is not None:
            await edit_message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        else:
            await self._app.bot.send_message(
                chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=kb
            )

    async def _apply_github_update(self, chat_id: int, target_sha: str) -> None:
        if self._app is None:
            return
        await self._app.bot.send_message(
            chat_id=chat_id,
            text="⬇️ 正在從 GitHub 下載更新並進行 Python 語法安全驗證，請稍候...",
        )
        try:
            result = await self.updater.download_and_apply_update(target_sha=target_sha)
        except Exception as exc:
            await self._app.bot.send_message(
                chat_id=chat_id,
                text=f"❌ 更新失敗（原有程式完全未受影響）：<code>{html.escape(str(exc))}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        req_notice = (
            "\n⚠️ 偵測到 <code>requirements.txt</code> 有套件變動，建議有空時在主機點兩下 <code>update.bat</code>（或執行 <code>./update.sh</code>）重建映像。"
            if result.requirements_changed
            else ""
        )
        await self._app.bot.send_message(
            chat_id=chat_id,
            text=(
                f"✅ 已驗證並套用 <b>{len(result.updated_files)}</b> 個程式檔（版本 <code>{result.new_sha[:7]}</code>）！"
                f"{req_notice}\n\n"
                "♻️ 機器人將在 2 秒後自動重啟生效，重啟完成會再發通知給你！"
            ),
            parse_mode=ParseMode.HTML,
        )
        await asyncio.sleep(2.0)
        # 搭配 Docker restart: unless-stopped，以非零碼安全結束讓容器秒級重啟載入新程式碼
        os._exit(42)

    @_authorized_only
    async def cmd_daily(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        if not context.args:
            cur = self.cfg.daily_report_time or "關閉"
            await update.message.reply_text(
                f"📅 目前每日定時日報：<b>{html.escape(cur)}</b>\n"
                "設定範例：<code>/daily 21:00</code>（每天晚上 9 點推播）\n"
                "關閉範例：<code>/daily off</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        arg = context.args[0].strip().lower()
        if arg in {"off", "0", "none", "關閉"}:
            self.runtime_store.set_daily_report_time("")
            await update.message.reply_text("🔕 已關閉每日定時寵物日報。")
            return

        if not HHMM_PATTERN.match(arg):
            await update.message.reply_text(
                "❌ 時間格式錯誤，請使用 24 小時制 <code>HH:MM</code>，例如 <code>/daily 21:30</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        self.runtime_store.set_daily_report_time(arg)
        await update.message.reply_text(
            f"✅ 已設定每天 <b>{arg}</b> 自動發送今日寵物活動日報！",
            parse_mode=ParseMode.HTML,
        )

    @_authorized_only
    async def cmd_members(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        items = []
        for cid in sorted(self.cfg.allowed_chat_ids):
            tag = "（主管理員）" if cid == self.settings.telegram_chat_id else ""
            items.append(f"• <code>{cid}</code>{tag}")
        text = (
            "👨‍👩‍👧‍👦 <b>已授權的 iPhone / 家庭群組名單</b>\n"
            + "\n".join(items)
            + "\n\n新增成員：<code>/addmember 數字ID</code>\n移除成員：<code>/removemember 數字ID</code>"
        )
        await update.message.reply_text(text, parse_mode=ParseMode.HTML)

    @_authorized_only
    async def cmd_addmember(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        if not context.args:
            await update.message.reply_text(
                "請輸入家人或群組的 Chat ID，例如：<code>/addmember 987654321</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        try:
            cid = int(context.args[0].strip())
        except ValueError:
            await update.message.reply_text("❌ Chat ID 必須是數字（群組 ID 可能是負數）。")
            return
        added = self.runtime_store.add_member(cid)
        msg = (
            f"✅ 已將 <code>{cid}</code> 加入授權名單！對方現在可直接收到通知與使用 Bot（記得讓對方先對 Bot 按 Start）。"
            if added
            else f"ℹ️ <code>{cid}</code> 已經在授權名單中。"
        )
        await update.message.reply_text(msg, parse_mode=ParseMode.HTML)

    @_authorized_only
    async def cmd_removemember(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        if not context.args:
            await update.message.reply_text(
                "請輸入要移除的 Chat ID，例如：<code>/removemember 987654321</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        try:
            cid = int(context.args[0].strip())
        except ValueError:
            await update.message.reply_text("❌ Chat ID 必須是數字。")
            return
        if cid == self.settings.telegram_chat_id:
            await update.message.reply_text("⚠️ 不能移除主管理員 Chat ID。")
            return
        removed = self.runtime_store.remove_member(cid)
        msg = (
            f"✅ 已將 <code>{cid}</code> 移出授權名單。"
            if removed
            else f"ℹ️ 名單中找不到 <code>{cid}</code>。"
        )
        await update.message.reply_text(msg, parse_mode=ParseMode.HTML)

    @_authorized_only
    async def cmd_setzone(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        if not context.args or ":" not in context.args[0]:
            await update.message.reply_text(
                "請使用格式 <code>/setzone 區域英文:中文名稱</code>\n例如：<code>/setzone balcony:陽台區</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        key, name = context.args[0].split(":", 1)
        key = key.strip().lower()
        name = name.strip()
        if not key or not name:
            await update.message.reply_text("❌ 區域代號與中文名稱不可為空。")
            return
        self.runtime_store.set_zone_display_name(key, name)
        await update.message.reply_text(
            f"✅ 已儲存區域名稱對應：<code>{html.escape(key)}</code> → <b>{html.escape(name)}</b>",
            parse_mode=ParseMode.HTML,
        )

    @_authorized_only
    async def cmd_setkey(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        # 嘗試刪除使用者傳送含 API Key 的訊息以維護安全
        try:
            await update.message.delete()
        except Exception:
            pass

        if not context.args:
            await update.effective_chat.send_message(  # type: ignore[union-attr]
                "請輸入 <code>/setkey 你的GEMINI_API_KEY</code> 開啟 AI 行為辨識，或 <code>/setkey off</code> 關閉。",
                parse_mode=ParseMode.HTML,
            )
            return

        val = context.args[0].strip()
        if val.lower() in {"off", "none", "clear"}:
            self.runtime_store.set_gemini_api_key("")
            self.analyzer.api_key = ""
            await update.effective_chat.send_message("⚪ 已清除並關閉 Gemini AI 行為判讀。")  # type: ignore[union-attr]
            return

        self.runtime_store.set_gemini_api_key(val)
        self.analyzer.api_key = val
        await update.effective_chat.send_message(  # type: ignore[union-attr]
            "✅ 已更新 Gemini API Key 並立即啟用寵物行為判讀（你剛才傳送的金鑰訊息已自動清除保護）。"
        )

    @_authorized_only
    async def cmd_snap(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        camera = context.args[0].strip() if context.args else self.settings.default_camera
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        await self._send_live_snapshot(chat_id, camera)

    async def _send_live_snapshot(self, chat_id: int, camera: str) -> None:
        if self._app is None:
            return
        try:
            image_bytes = await self.frigate.get_live_snapshot(camera)
            buf = io.BytesIO(image_bytes)
            buf.name = f"{camera}_latest.jpg"
            await self._app.bot.send_photo(
                chat_id=chat_id,
                photo=buf,
                caption=f"📸 即時畫面：<code>{html.escape(camera)}</code>",
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            await self._app.bot.send_message(
                chat_id=chat_id,
                text=f"❌ 無法取得鏡頭 <code>{html.escape(camera)}</code> 即時畫面：{html.escape(str(exc))}",
                parse_mode=ParseMode.HTML,
            )

    @_authorized_only
    async def cmd_clip(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id  # type: ignore[union-attr]
        event_id = context.args[0].strip() if context.args else None
        if not event_id:
            latest = self.storage.get_latest_clip_event()
            if not latest:
                if update.message:
                    await update.message.reply_text("📭 目前尚無可回放的寵物活動短片。")
                return
            event_id = latest.event_id
        await self._send_event_clip(chat_id, event_id)

    async def _send_event_clip(self, chat_id: int, event_id: str) -> None:
        if self._app is None:
            return
        await self._app.bot.send_message(chat_id=chat_id, text="⏳ 正在下載活動短片，請稍候...")
        try:
            clip_bytes = await self.frigate.get_event_clip(event_id)
            buf = io.BytesIO(clip_bytes)
            buf.name = f"{event_id}.mp4"
            await self._app.bot.send_video(
                chat_id=chat_id,
                video=buf,
                caption=f"🎬 寵物活動短片（事件 ID：<code>{html.escape(event_id)}</code>）",
                parse_mode=ParseMode.HTML,
                supports_streaming=True,
            )
        except ClipTooLargeError as exc:
            await self._app.bot.send_message(chat_id=chat_id, text=f"⚠️ {exc}")
        except Exception as exc:
            await self._app.bot.send_message(
                chat_id=chat_id,
                text=f"❌ 取得短片失敗（可能事件仍在錄製中或已過期）：{html.escape(str(exc))}",
                parse_mode=ParseMode.HTML,
            )

    @_authorized_only
    async def cmd_today(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        events = self.storage.get_today_events()
        summary = self.processor.format_today_summary(events)
        if update.message:
            await update.message.reply_text(summary, parse_mode=ParseMode.HTML)

    @_authorized_only
    async def cmd_mute(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        minutes = 30
        if context.args:
            try:
                minutes = max(1, min(1440, int(context.args[0])))
            except ValueError:
                if update.message:
                    await update.message.reply_text(
                        "請輸入正確分鐘數，例如：<code>/mute 60</code>",
                        parse_mode=ParseMode.HTML,
                    )
                return
        until = self.processor.mute(minutes)
        if update.message:
            await update.message.reply_text(
                f"🔕 已暫停寵物推播通知 <b>{minutes} 分鐘</b>（至 {until.strftime('%H:%M')}）。\n"
                "期間活動仍會記錄於 /today 統計，隨時可輸入 /unmute 恢復通知。",
                parse_mode=ParseMode.HTML,
            )

    @_authorized_only
    async def cmd_unmute(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self.processor.unmute()
        if update.message:
            await update.message.reply_text("🔔 已恢復寵物即時推播通知！")

    @_authorized_only
    async def cmd_ptz(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if context.args:
            preset = context.args[0].strip()
            ok = await self._publish_ptz_preset(self.settings.default_camera, preset)
            if update.message:
                msg = (
                    f"🕹️ 已送出指令：移動鏡頭至預設點 <code>{html.escape(preset)}</code>"
                    if ok
                    else "❌ MQTT 尚未連線，無法送出 PTZ 指令。"
                )
                await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
            return

        if update.message:
            await update.message.reply_text(
                "🕹️ <b>Tapo 雲台旋轉控制</b>\n"
                "（需先在 <code>frigate/config/config.yml</code> 取消 <code>onvif</code> 區塊註解）\n"
                "也可以輸入 <code>/ptz 預設點名稱</code> 切換到 Tapo 內建預設點。",
                parse_mode=ParseMode.HTML,
                reply_markup=self._ptz_keyboard(),
            )

    def _ptz_keyboard(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("⬆️ 上", callback_data="ptz:MOVE_UP")],
                [
                    InlineKeyboardButton("⬅️ 左", callback_data="ptz:MOVE_LEFT"),
                    InlineKeyboardButton(
                        "📸 拍一張", callback_data=f"snap:{self.settings.default_camera}"
                    ),
                    InlineKeyboardButton("➡️ 右", callback_data="ptz:MOVE_RIGHT"),
                ],
                [InlineKeyboardButton("⬇️ 下", callback_data="ptz:MOVE_DOWN")],
            ]
        )

    async def _publish_ptz_step(self, camera: str, direction: str) -> bool:
        if not self._mqtt_connected:
            return False
        topic = f"frigate/{camera}/ptz"
        self._mqtt_client.publish(topic, direction)
        await asyncio.sleep(0.45)
        self._mqtt_client.publish(topic, "STOP")
        return True

    async def _publish_ptz_preset(self, camera: str, preset: str) -> bool:
        if not self._mqtt_connected:
            return False
        topic = f"frigate/{camera}/ptz"
        self._mqtt_client.publish(topic, f"preset_{preset}")
        return True

    @_authorized_only
    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        frigate_status = await self.frigate.get_status()
        mqtt_icon = "🟢 已連線" if self._mqtt_connected else "🔴 未連線"
        frigate_icon = "🟢 正常" if frigate_status.reachable else "🔴 無法連線"

        muted_until = self.processor.muted_until_datetime()
        notify_state = (
            f"🔕 靜音至 {muted_until.strftime('%H:%M')}" if muted_until else "🔔 推播開啟中"
        )
        watch_zones = (
            "、".join(self.cfg.display_zone(z) for z in sorted(self.cfg.watch_zones))
            if self.cfg.watch_zones
            else "全部畫面（含所有已設定區域）"
        )
        pet_labels = "、".join(self.cfg.display_label(l) for l in sorted(self.cfg.pet_labels))
        gemini_state = (
            f"🟢 已啟用（<code>{html.escape(self.cfg.gemini_model)}</code>）"
            if self.analyzer.enabled
            else "⚪ 未啟用（可用 /setkey 啟用）"
        )

        lines = [
            "🩺 <b>系統狀態總覽</b>",
            f"• Frigate NVR：{frigate_icon}",
            f"• MQTT 事件串流：{mqtt_icon}",
            f"• Gemini 行為判讀：{gemini_state}",
            f"• 推播狀態：{notify_state}",
            f"• 追蹤對象：{html.escape(pet_labels)}",
            f"• 監控區域：{html.escape(watch_zones)}",
            f"• 自動補發短片：{'開啟' if self.cfg.auto_send_clip else '關閉'}",
            f"• 每日定時日報：{self.cfg.daily_report_time or '關閉'}",
        ]
        if frigate_status.cameras:
            cams = ", ".join(f"<code>{html.escape(c)}</code>" for c in frigate_status.cameras)
            lines.append(f"• 線上鏡頭：{cams}")
        if frigate_status.detectors:
            det_text = ", ".join(
                f"{html.escape(k)} ({v:.1f}ms)" for k, v in frigate_status.detectors.items()
            )
            lines.append(f"• AI 推論速度：{det_text}")
        if frigate_status.error:
            lines.append(f"• 錯誤訊息：<code>{html.escape(frigate_status.error)}</code>")

        if update.message:
            await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

    @_authorized_only
    async def handle_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None or query.data is None or update.effective_chat is None:
            return
        chat_id = update.effective_chat.id
        data = query.data

        if data.startswith("snap:"):
            camera = data.split(":", 1)[1] or self.settings.default_camera
            await query.answer("正在擷取即時畫面...")
            await self._send_live_snapshot(chat_id, camera)
        elif data.startswith("clip:"):
            event_id = data.split(":", 1)[1]
            await query.answer("正在抓取活動短片...")
            await self._send_event_clip(chat_id, event_id)
        elif data == "latest_clip":
            await query.answer("查詢最新短片...")
            latest = self.storage.get_latest_clip_event()
            if latest:
                await self._send_event_clip(chat_id, latest.event_id)
            else:
                await self._app.bot.send_message(chat_id=chat_id, text="📭 目前尚無寵物活動短片。")  # type: ignore[union-attr]
        elif data == "today":
            await query.answer()
            events = self.storage.get_today_events()
            summary = self.processor.format_today_summary(events)
            await self._app.bot.send_message(chat_id=chat_id, text=summary, parse_mode=ParseMode.HTML)  # type: ignore[union-attr]
        elif data.startswith("mute:"):
            minutes = int(data.split(":", 1)[1])
            until = self.processor.mute(minutes)
            await query.answer(f"已靜音 {minutes} 分鐘（至 {until.strftime('%H:%M')}）", show_alert=True)
        elif data == "ptz_menu":
            await query.answer()
            await self._app.bot.send_message(  # type: ignore[union-attr]
                chat_id=chat_id,
                text="🕹️ <b>Tapo 雲台旋轉控制</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=self._ptz_keyboard(),
            )
        elif data.startswith("ptz:"):
            direction = data.split(":", 1)[1]
            ok = await self._publish_ptz_step(self.settings.default_camera, direction)
            await query.answer("已微調鏡頭方向" if ok else "MQTT 未連線")

        # --- 設定中心互動按鈕 ---
        elif data == "cfg:main":
            await query.answer()
            text, kb = self._render_settings_panel()
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:toggle_clip":
            state = self.runtime_store.toggle_auto_send_clip()
            await query.answer(f"自動短片已{'開啟' if state else '關閉'}")
            text, kb = self._render_settings_panel()
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:toggle_ai_fp":
            state = self.runtime_store.toggle_gemini_filter()
            await query.answer(f"AI 防誤報已{'開啟' if state else '關閉'}")
            text, kb = self._render_settings_panel()
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:menu_cooldown":
            await query.answer()
            text, kb = self._render_cooldown_menu()
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data.startswith("cfg:set_cd:"):
            sec = int(data.split(":", 2)[2])
            self.runtime_store.set_cooldown(sec)
            await query.answer(f"已設定冷卻時間為 {sec} 秒")
            text, kb = self._render_cooldown_menu()
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:menu_conf":
            await query.answer()
            text, kb = self._render_conf_menu()
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data.startswith("cfg:set_conf:"):
            pct = int(data.split(":", 2)[2])
            self.runtime_store.set_min_confidence(pct / 100.0)
            await query.answer(f"已設定最低信心度為 {pct}%")
            text, kb = self._render_conf_menu()
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:menu_pets":
            await query.answer()
            text, kb = self._render_pets_menu()
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data.startswith("cfg:toggle_pet:"):
            pet = data.split(":", 2)[2]
            ok = self.runtime_store.toggle_pet_label(pet)
            await query.answer("已更新追蹤對象" if ok else "至少須保留一種寵物", show_alert=not ok)
            text, kb = self._render_pets_menu()
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:menu_zones":
            await query.answer()
            text, kb = self._render_zones_menu()
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data.startswith("cfg:toggle_zone:"):
            zone = data.split(":", 2)[2]
            self.runtime_store.toggle_watch_zone(zone)
            await query.answer("已更新監控區域設定")
            text, kb = self._render_zones_menu()
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data == "cfg:restart_frigate":
            await query.answer("正在送出 Frigate 重啟指令...")
            try:
                await self.frigate.restart()
                await self._app.bot.send_message(  # type: ignore[union-attr]
                    chat_id=chat_id,
                    text="♻️ 已觸發 Frigate 重新啟動，約 10~20 秒後恢復連線。",
                )
            except Exception as exc:
                await self._app.bot.send_message(  # type: ignore[union-attr]
                    chat_id=chat_id,
                    text=f"❌ 重啟 Frigate 失敗：{html.escape(str(exc))}",
                    parse_mode=ParseMode.HTML,
                )

        # --- GitHub 雲端一鍵更新 ---
        elif data == "upd:check":
            await query.answer("正在檢查 GitHub 最新版本...")
            await self._send_update_check(chat_id, edit_message=query.message)
        elif data.startswith("upd:apply:"):
            sha = data.split(":", 2)[2]
            await query.answer("開始下載並套用更新...")
            asyncio.create_task(self._apply_github_update(chat_id, sha))
        else:
            await query.answer()

    # ------------------------------------------------------------------
    # 生命週期管理
    # ------------------------------------------------------------------

    async def _post_init(self, app: Application) -> None:
        self._loop = asyncio.get_running_loop()
        await app.bot.set_my_commands(
            [
                BotCommand("snap", "立即查看監視器即時畫面"),
                BotCommand("clip", "取得最近一次寵物活動短片"),
                BotCommand("today", "查看今日寵物活動統計"),
                BotCommand("settings", "開啟設定中心（免重啟調整）"),
                BotCommand("update", "從 GitHub 一鍵檢查與更新系統"),
                BotCommand("daily", "設定每日定時寵物日報"),
                BotCommand("members", "管理 iPhone 家人共用名單"),
                BotCommand("ptz", "控制 Tapo 雲台鏡頭旋轉"),
                BotCommand("mute", "暫停推播通知"),
                BotCommand("unmute", "恢復推播通知"),
                BotCommand("status", "檢查系統連線狀態"),
            ]
        )

        self._mqtt_client.connect_async(
            self.settings.mqtt_host, self.settings.mqtt_port, keepalive=60
        )
        self._mqtt_client.loop_start()
        self._daily_task = asyncio.create_task(self._daily_report_loop())

        just_updated_sha = self.updater.consume_just_updated_notice()
        if just_updated_sha:
            for chat_id in list(self.cfg.allowed_chat_ids):
                try:
                    await app.bot.send_message(
                        chat_id=chat_id,
                        text=f"🎉 <b>寵物監控機器人已更新並重新啟動完成！</b>\n目前版本：<code>{html.escape(just_updated_sha)}</code>",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    logger.exception("發送更新完成通知失敗")

        logger.info("PetMonitorBot 已啟動，開始監聽 Frigate 事件。")

    async def _post_shutdown(self, app: Application) -> None:
        logger.info("正在關閉 PetMonitorBot...")
        if self._daily_task:
            self._daily_task.cancel()
        self._mqtt_client.loop_stop()
        self._mqtt_client.disconnect()
        await self.frigate.close()
        await self.analyzer.close()
        self.storage.close()

    def run(self) -> None:
        app = (
            Application.builder()
            .token(self.settings.telegram_bot_token)
            .post_init(self._post_init)
            .post_shutdown(self._post_shutdown)
            .build()
        )
        self._app = app

        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("help", self.cmd_start))
        app.add_handler(CommandHandler("settings", self.cmd_settings))
        app.add_handler(CommandHandler("update", self.cmd_update))
        app.add_handler(CommandHandler("daily", self.cmd_daily))
        app.add_handler(CommandHandler("members", self.cmd_members))
        app.add_handler(CommandHandler("addmember", self.cmd_addmember))
        app.add_handler(CommandHandler("removemember", self.cmd_removemember))
        app.add_handler(CommandHandler("setzone", self.cmd_setzone))
        app.add_handler(CommandHandler("setkey", self.cmd_setkey))
        app.add_handler(CommandHandler("snap", self.cmd_snap))
        app.add_handler(CommandHandler("clip", self.cmd_clip))
        app.add_handler(CommandHandler("today", self.cmd_today))
        app.add_handler(CommandHandler("mute", self.cmd_mute))
        app.add_handler(CommandHandler("unmute", self.cmd_unmute))
        app.add_handler(CommandHandler("ptz", self.cmd_ptz))
        app.add_handler(CommandHandler("status", self.cmd_status))
        app.add_handler(CallbackQueryHandler(self.handle_callback))

        app.run_polling(allowed_updates=Update.ALL_TYPES)
