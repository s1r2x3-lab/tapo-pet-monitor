"""Telegram Bot 互動介面與 Frigate MQTT 事件監聽橋接。"""

from __future__ import annotations

import asyncio
import html
import io
import json
import logging
from functools import wraps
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

from app.config import Settings
from app.event_processor import NotificationAction, PetEventProcessor
from app.frigate_client import ClipTooLargeError, FrigateClient
from app.gemini_analyzer import GeminiPetAnalyzer
from app.storage import EventStorage

logger = logging.getLogger(__name__)


def _authorized_only(
    func: Callable[..., Coroutine[Any, Any, None]],
) -> Callable[..., Coroutine[Any, Any, None]]:
    """限制僅允許設定於 TELEGRAM_ALLOWED_CHAT_IDS 的聊天室操作監視器，保護居家隱私。"""

    @wraps(func)
    async def wrapper(self: "PetMonitorBot", update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat
        if chat is None or chat.id not in self.settings.allowed_chat_ids:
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
        self.storage = EventStorage(settings.db_path, settings.tz)
        self.frigate = FrigateClient(settings.frigate_url)
        self.analyzer = GeminiPetAnalyzer(settings.gemini_api_key, settings.gemini_model)
        self.processor = PetEventProcessor(settings, self.storage)

        self._loop: asyncio.AbstractEventLoop | None = None
        self._app: Application | None = None
        self._mqtt_connected = False
        self._mqtt_client = self._build_mqtt_client()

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
            logger.info("已連線至 MQTT (%s:%s) 並訂閱 %s", self.settings.mqtt_host, self.settings.mqtt_port, self.settings.mqtt_topic)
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

    def _on_mqtt_message(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:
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
            pet_hint = self.settings.display_label(action.label)
            zone_hint = "、".join(self.settings.display_zone(z) for z in action.zones)
            vision = await self.analyzer.analyze_snapshot(
                image_bytes,
                pet_hint=pet_hint,
                zone_hint=zone_hint,
            )
            if vision is not None:
                if not vision.has_pet and self.settings.gemini_filter_false_positives:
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
                ],
            ]
        )

        for chat_id in self.settings.allowed_chat_ids:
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
            for chat_id in self.settings.allowed_chat_ids:
                await self._app.bot.send_message(
                    chat_id=chat_id,
                    text=f"{action.caption_html}\n\n⚠️ {html.escape(str(exc))}",
                    parse_mode=ParseMode.HTML,
                )
            return
        except Exception as exc:
            logger.warning("下載事件短片失敗 (%s)：%s", action.event_id, exc)
            return

        for chat_id in self.settings.allowed_chat_ids:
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
    # Telegram 指令處理
    # ------------------------------------------------------------------

    @_authorized_only
    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        text = (
            "🐾 <b>Tapo 寵物監控系統已就緒</b>\n\n"
            "可用指令：\n"
            "• /snap — 立即查看監視器即時畫面\n"
            "• /clip — 取得最近一次寵物活動短片\n"
            "• /today — 查看今日各區域寵物活動統計\n"
            "• /ptz — 旋轉 Tapo 雲台鏡頭（需開啟 ONVIF）\n"
            "• /mute [分鐘] — 暫停推播通知（預設 30 分鐘）\n"
            "• /unmute — 恢復推播通知\n"
            "• /status — 檢查 Frigate、MQTT 與鏡頭狀態"
        )
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("📸 即時畫面", callback_data=f"snap:{self.settings.default_camera}"),
                    InlineKeyboardButton("📊 今日統計", callback_data="today"),
                ],
                [
                    InlineKeyboardButton("🎬 最新短片", callback_data="latest_clip"),
                    InlineKeyboardButton("🕹️ 旋轉鏡頭", callback_data="ptz_menu"),
                ],
            ]
        )
        if update.message:
            await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)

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
        await self._app.bot.send_message(chat_id=chat_id, text="⏳ 正在從 NAS 下載活動短片，請稍候...")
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
                    await update.message.reply_text("請輸入正確分鐘數，例如：`/mute 60`", parse_mode=ParseMode.MARKDOWN)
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
                    InlineKeyboardButton("📸 拍一張", callback_data=f"snap:{self.settings.default_camera}"),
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
            "、".join(self.settings.display_zone(z) for z in sorted(self.settings.watch_zones))
            if self.settings.watch_zones
            else "全部畫面（含所有已設定區域）"
        )
        pet_labels = "、".join(self.settings.display_label(l) for l in sorted(self.settings.pet_labels))

        gemini_state = (
            f"🟢 已啟用（<code>{html.escape(self.settings.gemini_model)}</code>）"
            if self.analyzer.enabled
            else "⚪ 未啟用（可於 .env 填入 GEMINI_API_KEY 開啟行為判讀）"
        )

        lines = [
            "🩺 <b>系統狀態總覽</b>",
            f"• Frigate NVR：{frigate_icon}",
            f"• MQTT 事件串流：{mqtt_icon}",
            f"• Gemini 行為判讀：{gemini_state}",
            f"• 推播狀態：{notify_state}",
            f"• 追蹤對象：{html.escape(pet_labels)}",
            f"• 監控區域：{html.escape(watch_zones)}",
            f"• 自動補發短片：{'開啟' if self.settings.auto_send_clip else '關閉'}",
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
                BotCommand("today", "查看今日各區域寵物活動統計"),
                BotCommand("ptz", "控制 Tapo 雲台鏡頭旋轉"),
                BotCommand("mute", "暫停推播通知（預設 30 分鐘）"),
                BotCommand("unmute", "恢復推播通知"),
                BotCommand("status", "檢查 Frigate、MQTT 與鏡頭狀態"),
                BotCommand("help", "顯示指令說明"),
            ]
        )

        self._mqtt_client.connect_async(self.settings.mqtt_host, self.settings.mqtt_port, keepalive=60)
        self._mqtt_client.loop_start()
        logger.info("PetMonitorBot 已啟動，開始監聽 Frigate 事件。")

    async def _post_shutdown(self, app: Application) -> None:
        logger.info("正在關閉 PetMonitorBot...")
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
        app.add_handler(CommandHandler("snap", self.cmd_snap))
        app.add_handler(CommandHandler("clip", self.cmd_clip))
        app.add_handler(CommandHandler("today", self.cmd_today))
        app.add_handler(CommandHandler("mute", self.cmd_mute))
        app.add_handler(CommandHandler("unmute", self.cmd_unmute))
        app.add_handler(CommandHandler("ptz", self.cmd_ptz))
        app.add_handler(CommandHandler("status", self.cmd_status))
        app.add_handler(CallbackQueryHandler(self.handle_callback))

        app.run_polling(allowed_updates=Update.ALL_TYPES)
