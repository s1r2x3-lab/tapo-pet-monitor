"""選配 Gemini Vision 寵物行為辨識模組（使用輕量 httpx 直接呼叫 REST API）。"""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

PET_VISION_PROMPT = (
    "你是居家寵物監控分析助手。請觀察這張監視器截圖，判斷畫面中是否真的有寵物（貓、狗、鳥等），"
    "以及寵物目前正在做什麼行為（例如：吃飯、喝水、上貓砂盆、睡覺、玩耍、散步、看鏡頭）。\n"
    "重要：只偵測寵物，絕對不要追蹤、回報或描述人類；若畫面中只有人或人影，務必將 has_pet 設為 false。\n"
    "請嚴格只回傳 JSON 格式，不要加上 markdown 程式碼區塊，欄位如下：\n"
    '{"has_pet": true或false, "activity": "簡短動作(2~6字)", "summary": "一句自然親切的繁體中文描述(25字內，勿提及人類)"}'
)


@dataclass(frozen=True)
class PetVisionResult:
    has_pet: bool
    activity: str
    summary: str


class GeminiPetAnalyzer:
    """呼叫 Gemini Vision API 驗證寵物並判讀具體行為（吃飯／如廁／睡覺等）。"""

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-3.5-flash-lite",
        timeout: float = 15.0,
    ) -> None:
        self.api_key = api_key.strip()
        raw_model = model.strip() or "gemini-3.5-flash-lite"
        if raw_model in {"gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash"}:
            raw_model = "gemini-3.5-flash-lite"
        self.model = raw_model
        self._timeout = timeout
        self._client: Any = None

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def _get_client(self) -> Any:
        if self._client is None:
            import httpx

            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def analyze_snapshot(
        self,
        image_bytes: bytes,
        *,
        pet_hint: str = "寵物",
        zone_hint: str = "",
    ) -> PetVisionResult | None:
        if not self.enabled:
            return None

        extra_context = f"\n參考資訊：偵測系統認為可能是「{pet_hint}」"
        if zone_hint:
            extra_context += f"，所在區域為「{zone_hint}」"
        extra_context += "。若畫面中其實是抱枕、衣服、陰影或人而非寵物，請將 has_pet 設為 false。"

        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": PET_VISION_PROMPT + extra_context},
                        {
                            "inline_data": {
                                "mime_type": "image/jpeg",
                                "data": base64.b64encode(image_bytes).decode("ascii"),
                            }
                        },
                    ]
                }
            ],
            "generationConfig": {
                "responseMimeType": "application/json",
            },
        }

        url = f"{GEMINI_API_BASE}/{self.model}:generateContent"
        try:
            client = self._get_client()
            resp = await client.post(
                url,
                params={"key": self.api_key},
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
            text = (
                data["candidates"][0]["content"]["parts"][0]["text"].strip()
            )
            return self.parse_response_text(text)
        except Exception as exc:
            logger.warning("Gemini 行為辨識呼叫失敗（將退回純 Frigate 通知）：%s", exc)
            return None

    @staticmethod
    def parse_response_text(raw_text: str) -> PetVisionResult | None:
        cleaned = raw_text.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`")
            if cleaned.lower().startswith("json"):
                cleaned = cleaned[4:].strip()
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError:
            logger.warning("無法解析 Gemini 回傳的 JSON：%s", raw_text[:120])
            return None

        has_pet = bool(parsed.get("has_pet", False))
        activity = str(parsed.get("activity", "")).strip()
        summary = str(parsed.get("summary", "")).strip()
        return PetVisionResult(has_pet=has_pet, activity=activity, summary=summary)
