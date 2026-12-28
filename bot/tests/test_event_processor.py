"""PetEventProcessor 與 EventStorage 的單元測試。"""

from __future__ import annotations

import unittest
from datetime import datetime

from app.config import Settings, resolve_tz
from app.event_processor import PetEventProcessor
from app.gemini_analyzer import GeminiPetAnalyzer
from app.storage import EventStorage


class FakeClock:
    def __init__(self, start: float = 1_750_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_settings(**overrides) -> Settings:
    base = dict(
        telegram_bot_token="test-token",
        telegram_chat_id=10001,
        allowed_chat_ids={10001},
        pet_labels={"cat", "dog"},
        min_confidence=0.60,
        watch_zones=set(),
        zone_display_names={
            "litter_box": "貓砂盆",
            "food_bowl": "飯碗區",
            "sofa": "沙發區",
        },
        label_display_names={"cat": "貓咪", "dog": "狗狗"},
        notify_cooldown_seconds=60,
        auto_send_clip=True,
        min_clip_duration_seconds=2.0,
        db_path=":memory:",
        tz="Asia/Taipei",
    )
    base.update(overrides)
    return Settings(**base)


def _frigate_payload(
    *,
    event_type: str = "new",
    event_id: str = "evt-001",
    label: str = "cat",
    score: float = 0.88,
    zones: list[str] | None = None,
    start_time: float = 1_750_000_000.0,
    end_time: float | None = None,
    has_clip: bool = True,
    false_positive: bool = False,
    camera: str = "living_room_cam",
) -> dict:
    return {
        "type": event_type,
        "after": {
            "id": event_id,
            "camera": camera,
            "label": label,
            "top_score": score,
            "score": score,
            "false_positive": false_positive,
            "start_time": start_time,
            "end_time": end_time,
            "entered_zones": zones or [],
            "current_zones": zones or [],
            "has_clip": has_clip,
        },
    }


class TestPetEventProcessor(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.storage = EventStorage(":memory:", tz_name="Asia/Taipei")

    def tearDown(self) -> None:
        self.storage.close()

    def test_ignores_non_pet_low_score_and_false_positive(self) -> None:
        processor = PetEventProcessor(_make_settings(), self.storage, clock=self.clock)

        self.assertEqual(processor.process_payload(_frigate_payload(label="person")), [])
        self.assertEqual(processor.process_payload(_frigate_payload(score=0.45)), [])
        self.assertEqual(processor.process_payload(_frigate_payload(false_positive=True)), [])
        self.assertEqual(self.storage.get_today_events(datetime.fromtimestamp(self.clock.now, tz=resolve_tz("Asia/Taipei"))), [])

    def test_snapshot_then_zone_entry_then_clip_on_end(self) -> None:
        processor = PetEventProcessor(_make_settings(), self.storage, clock=self.clock)

        # 1. 貓咪剛出現（尚未進區域）-> 推播截圖
        actions1 = processor.process_payload(
            _frigate_payload(event_type="new", event_id="cat-1", zones=[], start_time=self.clock.now)
        )
        self.assertEqual(len(actions1), 1)
        self.assertEqual(actions1[0].kind, "snapshot")
        self.assertIn("偵測到貓咪出現", actions1[0].caption_html)

        # 2. 同一事件中，貓咪走進貓砂盆 -> 補推區域進入截圖
        self.clock.advance(5)
        actions2 = processor.process_payload(
            _frigate_payload(
                event_type="update",
                event_id="cat-1",
                zones=["litter_box"],
                start_time=self.clock.now - 5,
            )
        )
        self.assertEqual(len(actions2), 1)
        self.assertEqual(actions2[0].kind, "snapshot")
        self.assertIn("進入【貓砂盆】", actions2[0].caption_html)

        # 3. 持續停留在貓砂盆 -> 不重複洗版
        self.clock.advance(5)
        actions3 = processor.process_payload(
            _frigate_payload(
                event_type="update",
                event_id="cat-1",
                zones=["litter_box"],
                start_time=self.clock.now - 10,
            )
        )
        self.assertEqual(actions3, [])

        # 4. 事件結束（停留 15 秒）-> 推播短片
        self.clock.advance(5)
        actions4 = processor.process_payload(
            _frigate_payload(
                event_type="end",
                event_id="cat-1",
                zones=["litter_box"],
                start_time=self.clock.now - 15,
                end_time=self.clock.now,
                has_clip=True,
            )
        )
        self.assertEqual(len(actions4), 1)
        self.assertEqual(actions4[0].kind, "clip")
        self.assertIn("貓砂盆", actions4[0].caption_html)
        self.assertIn("停留約 15 秒", actions4[0].caption_html)

    def test_watch_zones_filter_only_notifies_target_zones(self) -> None:
        settings = _make_settings(watch_zones={"litter_box", "food_bowl"})
        processor = PetEventProcessor(settings, self.storage, clock=self.clock)

        # 進入 sofa 不在 WATCH_ZONES，不推播
        actions = processor.process_payload(
            _frigate_payload(event_type="new", event_id="cat-2", zones=["sofa"], start_time=self.clock.now)
        )
        self.assertEqual(actions, [])

        # 改進入 food_bowl，觸發推播
        self.clock.advance(3)
        actions = processor.process_payload(
            _frigate_payload(
                event_type="update",
                event_id="cat-2",
                zones=["sofa", "food_bowl"],
                start_time=self.clock.now - 3,
            )
        )
        self.assertEqual(len(actions), 1)
        self.assertIn("飯碗區", actions[0].caption_html)

    def test_cooldown_prevents_spam_for_repeated_events(self) -> None:
        processor = PetEventProcessor(
            _make_settings(notify_cooldown_seconds=60), self.storage, clock=self.clock
        )

        a1 = processor.process_payload(
            _frigate_payload(event_type="new", event_id="e1", zones=["food_bowl"], start_time=self.clock.now)
        )
        self.assertEqual(len(a1), 1)

        # 20 秒後新事件在同一區域 -> 冷卻中，不推播
        self.clock.advance(20)
        a2 = processor.process_payload(
            _frigate_payload(event_type="new", event_id="e2", zones=["food_bowl"], start_time=self.clock.now)
        )
        self.assertEqual(a2, [])

        # 再過 45 秒（總計 65 秒 > 60 秒冷卻）-> 可再次推播
        self.clock.advance(45)
        a3 = processor.process_payload(
            _frigate_payload(event_type="new", event_id="e3", zones=["food_bowl"], start_time=self.clock.now)
        )
        self.assertEqual(len(a3), 1)

    def test_mute_suppresses_push_but_still_logs_for_today_summary(self) -> None:
        processor = PetEventProcessor(_make_settings(), self.storage, clock=self.clock)
        processor.mute(30)
        self.assertTrue(processor.is_muted())

        actions = processor.process_payload(
            _frigate_payload(
                event_type="new",
                event_id="muted-1",
                label="dog",
                zones=["sofa"],
                start_time=self.clock.now,
            )
        )
        self.assertEqual(actions, [])

        now_dt = datetime.fromtimestamp(self.clock.now, tz=resolve_tz("Asia/Taipei"))
        events = self.storage.get_today_events(now=now_dt)
        self.assertEqual(len(events), 1)
        summary = processor.format_today_summary(events, now=now_dt)
        self.assertIn("狗狗：1 次", summary)
        self.assertIn("沙發區：1 次", summary)

    def test_ai_rejected_event_suppresses_clip_on_end(self) -> None:
        processor = PetEventProcessor(_make_settings(), self.storage, clock=self.clock)

        a1 = processor.process_payload(
            _frigate_payload(event_type="new", event_id="fp-1", zones=["sofa"], start_time=self.clock.now)
        )
        self.assertEqual(len(a1), 1)

        # Gemini 二次判定非真實寵物（例如抱枕）
        processor.mark_ai_rejected("fp-1")

        self.clock.advance(10)
        a2 = processor.process_payload(
            _frigate_payload(
                event_type="end",
                event_id="fp-1",
                zones=["sofa"],
                start_time=self.clock.now - 10,
                end_time=self.clock.now,
                has_clip=True,
            )
        )
        self.assertEqual(a2, [])

    def test_ai_activity_appears_in_today_summary_and_parser_handles_json(self) -> None:
        parsed = GeminiPetAnalyzer.parse_response_text(
            '```json\n{"has_pet": true, "activity": "正在吃飯", "summary": "貓咪正在飯碗前低頭吃飼料"}\n```'
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertTrue(parsed.has_pet)
        self.assertEqual(parsed.activity, "正在吃飯")

        self.assertIsNone(GeminiPetAnalyzer.parse_response_text("not-json"))

        processor = PetEventProcessor(_make_settings(), self.storage, clock=self.clock)
        processor.process_payload(
            _frigate_payload(event_type="new", event_id="eat-1", zones=["food_bowl"], start_time=self.clock.now)
        )
        self.storage.update_ai_analysis("eat-1", parsed.activity, parsed.summary)

        now_dt = datetime.fromtimestamp(self.clock.now, tz=resolve_tz("Asia/Taipei"))
        summary = processor.format_today_summary(self.storage.get_today_events(now=now_dt), now=now_dt)
        self.assertIn("正在吃飯", summary)


if __name__ == "__main__":
    unittest.main()
