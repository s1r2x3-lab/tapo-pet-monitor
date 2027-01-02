"""nas-lite（QNAP TS-131P 直跑版）單元測試。"""

from __future__ import annotations

import io
import tarfile
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app.config import BaseSettings, LiteConfigStore, ZoneRect, resolve_tz
from app.media import LiteGeminiAnalyzer, VisionAnalysis, evaluate_pet_only_filter
from app.motion import FRAME_BYTES, FRAME_HEIGHT, FRAME_WIDTH, evaluate_motion
from app.storage import LiteEventStorage
from app.updater import LiteGitHubUpdater


def _make_frame(fill: int = 20, box: tuple[int, int, int, int] | None = None, box_val: int = 220) -> bytes:
    buf = bytearray([fill] * FRAME_BYTES)
    if box is not None:
        x1, y1, x2, y2 = box
        for y in range(y1, y2):
            for x in range(x1, x2):
                buf[y * FRAME_WIDTH + x] = box_val
    return bytes(buf)


def _make_tarball(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel_path, content in files.items():
            raw = content.encode("utf-8")
            info = tarfile.TarInfo(name=f"owner-repo-sha1234/{rel_path}")
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


class TestNasLite(unittest.TestCase):
    def test_motion_detection_full_frame_and_specific_zone(self) -> None:
        base_frame = _make_frame(fill=20)
        # 在畫面左側放置一塊明顯變動（模擬貓咪走進左側貓砂盆）
        moved_left = _make_frame(fill=20, box=(10, 20, 60, 80), box_val=220)

        zones = {
            "litter_box": ZoneRect("litter_box", "貓砂盆", 0.0, 0.0, 0.5, 1.0),
            "food_bowl": ZoneRect("food_bowl", "飯碗區", 0.5, 0.0, 1.0, 1.0),
        }

        # 無變動 -> None
        self.assertIsNone(
            evaluate_motion(base_frame, base_frame, threshold=0.05, zones=zones, watch_zones=set())
        )

        # 全畫面模式下，觸發並標出 litter_box
        match = evaluate_motion(
            base_frame, moved_left, threshold=0.05, zones=zones, watch_zones=set()
        )
        self.assertIsNotNone(match)
        assert match is not None
        self.assertIn("litter_box", match.triggered_zones)

        # 若只監控右側 food_bowl，左側變動不應觸發
        self.assertIsNone(
            evaluate_motion(
                base_frame, moved_left, threshold=0.05, zones=zones, watch_zones={"food_bowl"}
            )
        )

        # 若監控左側 litter_box，應該觸發
        match_zone = evaluate_motion(
            base_frame, moved_left, threshold=0.05, zones=zones, watch_zones={"litter_box"}
        )
        self.assertIsNotNone(match_zone)
        assert match_zone is not None
        self.assertEqual(match_zone.triggered_zones, ["litter_box"])

    def test_lite_config_storage_and_gemini_parser(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = BaseSettings(
                tapo_ip="192.168.1.100",
                tapo_user="cam",
                tapo_password="p@ss/word",
                telegram_bot_token="tok",
                telegram_chat_id=1001,
                allowed_chat_ids={1001},
                data_dir=tmp,
                clips_dir=tmp,
            )
            # 驗證 RTSP 特殊字元自動 URL 編碼
            self.assertIn("p%40ss%2Fword", base.rtsp_url("stream1"))

            store = LiteConfigStore(base)
            self.assertIn("Natasha", store.config.pet_profiles)
            self.assertIn("Wanda", store.config.pet_profiles)

            # 驗證舊設定檔內的「白狗／黃狗」會自動升級為 Natasha／Wanda
            store.set_pet_profiles({"白狗": "白色毛色的狗狗", "黃狗": "黃色或米黃色毛色的狗狗"})
            migrated_store = LiteConfigStore(base)
            self.assertIn("Natasha", migrated_store.config.pet_profiles)
            self.assertIn("Wanda", migrated_store.config.pet_profiles)
            self.assertNotIn("白狗", migrated_store.config.pet_profiles)
            self.assertNotIn("黃狗", migrated_store.config.pet_profiles)

            store.set_pet_profiles({"Natasha": "白色狗狗", "Wanda": "黃色狗狗"})
            self.assertTrue(store.add_member(2002))
            store.upsert_zone(ZoneRect("sofa", "沙發區", 0.2, 0.2, 0.8, 0.6))
            store.toggle_watch_zone("sofa")

            reloaded = LiteConfigStore(base)
            self.assertEqual(reloaded.config.allowed_chat_ids, {1001, 2002})
            self.assertEqual(reloaded.config.pet_profiles, {"Natasha": "白色狗狗", "Wanda": "黃色狗狗"})
            self.assertIn("sofa", reloaded.config.zones)
            self.assertEqual(reloaded.config.watch_zones, {"sofa"})

            parsed = LiteGeminiAnalyzer.parse_response(
                '{"has_pet": true, "matched_pets": ["natasha", "WANDA"], "pet_type": "Natasha、Wanda", '
                '"posture": "奔跑打鬧", "emotion": "焦慮", "activity": "互相追逐咬沙發", '
                '"is_anomaly": true, "anomaly_reason": "疑似咬沙發邊角", "summary": "Natasha和Wanda正在客廳追逐並啃咬沙發"}',
                allowed_pets={"Natasha", "Wanda"},
            )
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertTrue(parsed.has_pet)
            self.assertEqual(parsed.matched_pets, ["Natasha", "Wanda"])
            self.assertEqual(parsed.pet_type, "Natasha、Wanda")
            self.assertEqual(parsed.posture, "奔跑打鬧")
            self.assertEqual(parsed.emotion, "焦慮")
            self.assertTrue(parsed.is_anomaly)
            self.assertEqual(parsed.anomaly_reason, "疑似咬沙發邊角")

            storage = LiteEventStorage(":memory:")
            try:
                now_ts = 1_750_000_000.0
                eid = storage.add_event(
                    timestamp=now_ts,
                    pet_type=parsed.pet_type,
                    zones=["沙發區"],
                    activity=parsed.activity,
                    summary=parsed.summary,
                    posture=parsed.posture,
                    emotion=parsed.emotion,
                    is_anomaly=parsed.is_anomaly,
                    anomaly_reason=parsed.anomaly_reason,
                )
                storage.update_clip_path(eid, "/share/PetMonitor/clips/pet.mp4")
                events = storage.get_today_events(datetime.fromtimestamp(now_ts, tz=resolve_tz("Asia/Taipei")))
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].clip_path, "/share/PetMonitor/clips/pet.mp4")
                self.assertEqual(events[0].posture, "奔跑打鬧")
                self.assertEqual(events[0].emotion, "焦慮")
                self.assertTrue(events[0].is_anomaly)
            finally:
                storage.close()

    def test_lite_updater_validates_syntax_before_applying(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "app"
            app_dir.mkdir()
            (app_dir / "bot.py").write_text("X = 1\n", encoding="utf-8")

            updater = LiteGitHubUpdater(
                repo="s1r2x3-lab/tapo-pet-monitor",
                app_dir=app_dir,
                state_file=root / "data" / "update_state.json",
            )

            bad = _make_tarball({"nas-lite/app/bot.py": "def broken(:\n"})
            with self.assertRaises(Exception):
                updater.apply_tarball_bytes(bad, new_sha="badsha")
            self.assertEqual((app_dir / "bot.py").read_text(encoding="utf-8"), "X = 1\n")

            good = _make_tarball({"nas-lite/app/bot.py": "X = 2\n"})
            res = updater.apply_tarball_bytes(good, new_sha="abcdef123456")
            self.assertEqual(res.updated_files, ["bot.py"])
            self.assertEqual((app_dir / "bot.py").read_text(encoding="utf-8"), "X = 2\n")
            self.assertEqual(updater.consume_just_updated_notice(), "abcdef1")
            self.assertIsNone(updater.consume_just_updated_notice())

    def test_strict_pet_only_filter_blocks_humans_and_fail_closed(self) -> None:
        profiles = {"白狗": "白色狗狗", "黃狗": "黃色狗狗"}

        # 1. 僅人類入鏡 -> 必須過濾
        person_only = LiteGeminiAnalyzer.parse_response(
            '{"has_pet": false, "has_person": true, "pet_is_moving": false, '
            '"matched_pets": [], "pet_type": "人", "summary": "有人經過客廳"}',
            allowed_pets=set(profiles.keys()),
        )
        self.assertIsNotNone(person_only)
        assert person_only is not None
        self.assertFalse(person_only.has_pet)
        self.assertTrue(person_only.has_person)
        ok, _ = evaluate_pet_only_filter(
            person_only,
            analyzer_enabled=True,
            filter_pets_only=True,
            ignore_when_person_present=True,
            pet_profiles=profiles,
        )
        self.assertFalse(ok)

        # 2. Gemini 誤把「人」填進 matched_pets / pet_type -> 解析器應強制踢除
        bad_human_match = LiteGeminiAnalyzer.parse_response(
            '{"has_pet": true, "has_person": true, "matched_pets": ["人"], "pet_type": "person"}',
            allowed_pets=set(profiles.keys()),
        )
        self.assertIsNotNone(bad_human_match)
        assert bad_human_match is not None
        self.assertFalse(bad_human_match.has_pet)
        self.assertEqual(bad_human_match.matched_pets, [])

        # 3. 有人在畫面 + 狗狗也在畫面：開啟 ignore_when_person_present 時必須略過
        dog_with_person = VisionAnalysis(
            has_pet=True,
            pet_type="白狗",
            activity="客廳走動",
            summary="白狗正在客廳走動",
            matched_pets=["白狗"],
            has_person=True,
            pet_is_moving=True,
        )
        ok_strict, _ = evaluate_pet_only_filter(
            dog_with_person,
            analyzer_enabled=True,
            filter_pets_only=True,
            ignore_when_person_present=True,
            pet_profiles=profiles,
        )
        self.assertFalse(ok_strict)

        # 若關閉 ignore_when_person_present，寵物真的有動才放行；人走過但狗靜止仍略過
        ok_relaxed_moving, _ = evaluate_pet_only_filter(
            dog_with_person,
            analyzer_enabled=True,
            filter_pets_only=True,
            ignore_when_person_present=False,
            pet_profiles=profiles,
        )
        self.assertTrue(ok_relaxed_moving)

        person_walkby_dog_sleeping = VisionAnalysis(
            has_pet=True,
            pet_type="白狗",
            activity="趴著睡覺",
            summary="白狗在角落趴睡",
            matched_pets=["白狗"],
            has_person=True,
            pet_is_moving=False,
        )
        ok_walkby, _ = evaluate_pet_only_filter(
            person_walkby_dog_sleeping,
            analyzer_enabled=True,
            filter_pets_only=True,
            ignore_when_person_present=False,
            pet_profiles=profiles,
        )
        self.assertFalse(ok_walkby)

        # 4. Fail-closed：未設定 API Key 或 Gemini API 呼叫失敗時，不可退回純動態通知拍到人
        ok_no_key, _ = evaluate_pet_only_filter(
            None,
            analyzer_enabled=False,
            filter_pets_only=True,
            ignore_when_person_present=True,
            pet_profiles=profiles,
        )
        self.assertFalse(ok_no_key)

        ok_api_fail, _ = evaluate_pet_only_filter(
            None,
            analyzer_enabled=True,
            filter_pets_only=True,
            ignore_when_person_present=True,
            pet_profiles=profiles,
        )
        self.assertFalse(ok_api_fail)

        # 5. 純目標寵物（無人）-> 正常放行
        pure_dog = LiteGeminiAnalyzer.parse_response(
            '{"has_pet": true, "has_person": false, "pet_is_moving": true, '
            '"matched_pets": ["黃狗"], "pet_type": "黃狗", "posture": "低頭進食/喝水", '
            '"emotion": "開心", "activity": "正在吃飯", "summary": "黃狗正在碗前開心地吃飯"}',
            allowed_pets=set(profiles.keys()),
        )
        self.assertIsNotNone(pure_dog)
        ok_pure, _ = evaluate_pet_only_filter(
            pure_dog,
            analyzer_enabled=True,
            filter_pets_only=True,
            ignore_when_person_present=True,
            pet_profiles=profiles,
        )
        self.assertTrue(ok_pure)

        # 6. 模糊/多隻名稱解析（例如「白色的白狗」或 matched_pets 為空但 pet_type 為「白狗、黃狗」）
        fuzzy_multi = LiteGeminiAnalyzer.parse_response(
            '{"has_pet": true, "has_person": false, "matched_pets": [], "pet_type": "白狗、黃狗"}',
            allowed_pets=set(profiles.keys()),
        )
        self.assertIsNotNone(fuzzy_multi)
        assert fuzzy_multi is not None
        self.assertTrue(fuzzy_multi.has_pet)
        self.assertEqual(fuzzy_multi.matched_pets, ["白狗", "黃狗"])

        fuzzy_desc = LiteGeminiAnalyzer.parse_response(
            '{"has_pet": true, "has_person": false, "matched_pets": ["白色的白狗"]}',
            allowed_pets=set(profiles.keys()),
        )
        self.assertIsNotNone(fuzzy_desc)
        assert fuzzy_desc is not None
        self.assertEqual(fuzzy_desc.matched_pets, ["白狗"])

        # 7. 舊 .env 殘留的 gemini-2.5-flash 自動升級為最新預設模型，並具備備援候選清單
        legacy_analyzer = LiteGeminiAnalyzer("dummy-key", "gemini-2.5-flash")
        self.assertEqual(legacy_analyzer.model, "gemini-3.5-flash-lite")
        self.assertIn("gemini-3.8-flash", legacy_analyzer._candidate_models())
        self.assertIn("gemini-flash-latest", legacy_analyzer._candidate_models())

    def test_pet_presence_tracker_and_out_of_view_alerts(self) -> None:
        from app.presence import PetPresenceTracker

        t0 = 1_750_000_000.0
        tracker = PetPresenceTracker(["白狗", "黃狗"], started_ts=t0)

        # 只有白狗出現在鏡頭內，黃狗沒出現
        tracker.record_observation(
            matched_pets=["白狗"],
            now_ts=t0 + 60,
            mark_missing_out_of_view=True,
            posture="趴睡",
            emotion="放鬆",
            location_hint="正前方",
        )
        # 尚未超過 60 分鐘 -> 不提醒
        self.assertEqual(
            tracker.find_out_of_view_alerts(now_ts=t0 + 30 * 60, threshold_minutes=60),
            [],
        )

        # 超過 65 分鐘 -> 只有黃狗觸發離鏡提醒
        alerts = tracker.find_out_of_view_alerts(now_ts=t0 + 65 * 60, threshold_minutes=60)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0][0].name, "黃狗")
        self.assertEqual(alerts[0][1], 65)

        # 標記已提醒後不再重複洗版
        tracker.mark_alerted(["黃狗"])
        self.assertEqual(
            tracker.find_out_of_view_alerts(now_ts=t0 + 80 * 60, threshold_minutes=60),
            [],
        )

        # 黃狗重新出現後，離鏡狀態重置
        tracker.record_observation(
            matched_pets=["白狗", "黃狗"],
            now_ts=t0 + 85 * 60,
            mark_missing_out_of_view=True,
            posture="走動",
            emotion="開心",
            location_hint="右側",
        )
        html_out = tracker.format_html(now_ts=t0 + 86 * 60, tz=resolve_tz("Asia/Taipei"))
        self.assertIn("白狗", html_out)
        self.assertIn("黃狗", html_out)
        self.assertIn("右側", html_out)
        self.assertIn("🟢 在鏡頭內", html_out)

    def test_multi_camera_config_and_media_clients(self) -> None:
        from app.media import TapoMediaClient, TapoOnvifPtzClient

        with tempfile.TemporaryDirectory() as tmp:
            base = BaseSettings(
                tapo_ip="192.168.0.35",
                tapo_user="shared_user",
                tapo_password="shared_pass",
                telegram_bot_token="tok",
                telegram_chat_id=1001,
                allowed_chat_ids={1001},
                data_dir=tmp,
                clips_dir=tmp,
            )
            store = LiteConfigStore(base)
            self.assertIn("cam1", store.config.cameras)
            self.assertEqual(store.config.cameras["cam1"].ip, "192.168.0.35")

            # 新增第二台共用帳密的攝影機
            cam2 = store.upsert_camera(name="房間", ip="192.168.0.36")
            self.assertEqual(cam2.key, "cam2")
            self.assertEqual(cam2.user, "")
            self.assertEqual(cam2.password, "")

            # 新增第三台獨立帳密的攝影機
            cam3 = store.upsert_camera(name="陽台", ip="192.168.0.37", user="u3", password="p/3")
            self.assertEqual(cam3.key, "cam3")

            # 改名與查找
            renamed = store.rename_camera("cam1", "客廳主鏡頭")
            self.assertIsNotNone(renamed)
            self.assertEqual(store.find_camera("客廳主鏡頭").key, "cam1")  # type: ignore[union-attr]
            self.assertEqual(store.find_camera("房間").ip, "192.168.0.36")  # type: ignore[union-attr]

            # 持久化重載驗證
            reloaded = LiteConfigStore(base)
            self.assertEqual(set(reloaded.config.cameras.keys()), {"cam1", "cam2", "cam3"})
            self.assertEqual(reloaded.config.cameras["cam1"].name, "客廳主鏡頭")
            self.assertEqual(reloaded.config.cameras["cam2"].ip, "192.168.0.36")
            self.assertEqual(reloaded.config.cameras["cam3"].user, "u3")

            # 驗證媒體與 ONVIF 用戶端依各台攝影機解析 IP 與帳密
            m2 = TapoMediaClient(base, camera=reloaded.config.cameras["cam2"])
            self.assertEqual(
                m2.rtsp_url("stream2"),
                "rtsp://shared_user:shared_pass@192.168.0.36:554/stream2",
            )
            m3 = TapoMediaClient(base, camera=reloaded.config.cameras["cam3"])
            self.assertEqual(
                m3.rtsp_url("stream1"),
                "rtsp://u3:p%2F3@192.168.0.37:554/stream1",
            )
            ptz2 = TapoOnvifPtzClient(base, camera=reloaded.config.cameras["cam2"])
            self.assertEqual(ptz2.ptz_url, "http://192.168.0.36:2020/onvif/service")
            self.assertIn("<Username>shared_user</Username>", ptz2._wsse_header())
            ptz3 = TapoOnvifPtzClient(base, camera=reloaded.config.cameras["cam3"])
            self.assertEqual(ptz3.ptz_url, "http://192.168.0.37:2020/onvif/service")
            self.assertIn("<Username>u3</Username>", ptz3._wsse_header())

            # 刪除攝影機，並確認最後一台受保護不可刪除
            self.assertIsNotNone(reloaded.remove_camera("陽台"))
            self.assertIsNotNone(reloaded.remove_camera("房間"))
            self.assertEqual(len(reloaded.config.cameras), 1)
            self.assertIsNone(reloaded.remove_camera("cam1"))

    def test_gemini_model_and_pet_ref_photos_support(self) -> None:
        import base64
        from app.media import SELECTABLE_GEMINI_MODELS

        with tempfile.TemporaryDirectory() as tmp:
            base = BaseSettings(
                tapo_ip="192.168.0.35",
                tapo_user="cam",
                tapo_password="pw",
                telegram_bot_token="tok",
                telegram_chat_id=1001,
                allowed_chat_ids={1001},
                data_dir=tmp,
                clips_dir=tmp,
            )
            store = LiteConfigStore(base)
            self.assertEqual(store.config.gemini_model, base.gemini_model)
            self.assertEqual(store.config.pet_ref_photos, {})

            # 切換模型與儲存參考照並重載驗證持久化
            store.set_gemini_model("gemini-3.8-flash")
            store.set_pet_ref_photo("Natasha", "ref_natasha.jpg")
            store.set_pet_ref_photo("Wanda", "ref_wanda.jpg")

            reloaded = LiteConfigStore(base)
            self.assertEqual(reloaded.config.gemini_model, "gemini-3.8-flash")
            self.assertEqual(
                reloaded.config.pet_ref_photos,
                {"Natasha": "ref_natasha.jpg", "Wanda": "ref_wanda.jpg"},
            )

            # 單筆與全部清除參考照
            removed_one = reloaded.clear_pet_ref_photos("Natasha")
            self.assertEqual(removed_one, ["ref_natasha.jpg"])
            self.assertEqual(reloaded.config.pet_ref_photos, {"Wanda": "ref_wanda.jpg"})

            removed_all = reloaded.clear_pet_ref_photos()
            self.assertEqual(removed_all, ["ref_wanda.jpg"])
            self.assertEqual(reloaded.config.pet_ref_photos, {})
            self.assertEqual(LiteConfigStore(base).config.pet_ref_photos, {})

        # 可選模型清單與自動備援順序驗證
        model_ids = [m_id for m_id, _ in SELECTABLE_GEMINI_MODELS]
        self.assertEqual(
            model_ids,
            [
                "gemini-2.5-flash-lite",
                "gemini-3.5-flash-lite",
                "gemini-3.8-flash",
                "gemini-4-hydrogen",
            ],
        )
        analyzer = LiteGeminiAnalyzer("dummy-key", "gemini-4-hydrogen")
        candidates = analyzer._candidate_models()
        self.assertEqual(candidates[0], "gemini-4-hydrogen")
        self.assertIn("gemini-2.5-flash-lite", candidates)
        self.assertIn("gemini-3.8-flash", candidates)
        self.assertIn("gemini-3.5-flash-lite", candidates)
        # 省錢優先：Flash-Lite 系列必排在昂貴的 3.8 Flash 備援之前
        self.assertLess(
            candidates.index("gemini-2.5-flash-lite"),
            candidates.index("gemini-3.8-flash"),
        )

        # build_content_parts：無參考照時只包含提示詞與即時畫面
        live_frame = b"\xff\xd8LIVE_FRAME"
        parts_no_ref = LiteGeminiAnalyzer.build_content_parts(
            prompt="BASE_PROMPT",
            frame_list=[live_frame],
        )
        self.assertEqual(len(parts_no_ref), 2)
        self.assertEqual(parts_no_ref[0]["text"], "BASE_PROMPT")
        self.assertEqual(
            base64.b64decode(parts_no_ref[1]["inline_data"]["data"]),
            live_frame,
        )

        # build_content_parts：有參考照時明確區隔「標準參考照」與「即時監視器畫面」
        natasha_ref = b"\xff\xd8NATASHA_REF"
        wanda_ref = b"\xff\xd8WANDA_REF"
        parts_with_ref = LiteGeminiAnalyzer.build_content_parts(
            prompt="BASE_PROMPT",
            frame_list=[live_frame],
            pet_ref_images={"Natasha": natasha_ref, "Wanda": wanda_ref},
        )
        texts = [p["text"] for p in parts_with_ref if "text" in p]
        joined_text = "\n".join(texts)
        self.assertIn("標準參考照", joined_text)
        self.assertIn("has_pet 也必須為 false", joined_text)
        self.assertIn("這是「Natasha」", joined_text)
        self.assertIn("這是「Wanda」", joined_text)
        self.assertIn("以下才是現在的監視器即時畫面", joined_text)

        # 驗證圖片順序：Natasha 參考照 -> Wanda 參考照 -> 即時監視器畫面（在最後）
        decoded_images = [
            base64.b64decode(p["inline_data"]["data"])
            for p in parts_with_ref
            if "inline_data" in p
        ]
        self.assertEqual(decoded_images, [natasha_ref, wanda_ref, live_frame])
        self.assertEqual(
            base64.b64decode(parts_with_ref[-1]["inline_data"]["data"]),
            live_frame,
        )

    def test_pro_features_health_bark_danger_and_timeout_fallback(self) -> None:
        import asyncio
        import sys
        import types
        from datetime import timedelta
        from unittest.mock import AsyncMock, MagicMock, patch
        from app.media import parse_ffmpeg_rms_db
        from app.storage import classify_behavior_tag

        # 1. Config persistence for Home/Away, Bark, Danger Fence, Highlight, Offline Alert
        with tempfile.TemporaryDirectory() as tmp:
            base = BaseSettings(
                tapo_ip="192.168.0.35",
                tapo_user="cam",
                tapo_password="pw",
                telegram_bot_token="tok",
                telegram_chat_id=1001,
                allowed_chat_ids={1001},
                data_dir=tmp,
                clips_dir=tmp,
            )
            store = LiteConfigStore(base)
            cam2 = store.upsert_camera(name="陽台", ip="192.168.0.36")
            store.set_presence_mode("home")
            self.assertTrue(store.toggle_danger_camera(cam2.key))
            self.assertTrue(store.toggle_danger_zone("left_area"))
            store.config.bark_db_threshold = -28.0
            store.config.bark_sustained_seconds = 5
            store.config.daily_highlight_enabled = False
            store.config.offline_alert_minutes = 5
            store.save()

            reloaded = LiteConfigStore(base)
            self.assertEqual(reloaded.config.presence_mode, "home")
            self.assertEqual(reloaded.config.danger_cameras, {cam2.key})
            self.assertEqual(reloaded.config.danger_zones, {"left_area"})
            self.assertEqual(reloaded.config.bark_db_threshold, -28.0)
            self.assertEqual(reloaded.config.bark_sustained_seconds, 5)
            self.assertFalse(reloaded.config.daily_highlight_enabled)
            self.assertEqual(reloaded.config.offline_alert_minutes, 5)

            # Removing camera cleans up danger_cameras
            reloaded.remove_camera(cam2.key)
            self.assertEqual(reloaded.config.danger_cameras, set())

        # 2. FFmpeg audio RMS dB parser
        self.assertAlmostEqual(
            parse_ffmpeg_rms_db("lavfi.astats.Overall.RMS_level=-18.45") or 0.0,
            -18.45,
        )
        self.assertIsNone(parse_ffmpeg_rms_db("lavfi.astats.Overall.RMS_level=-inf"))
        self.assertIsNone(parse_ffmpeg_rms_db("frame:12 pts:12000"))

        # 3. Behavior classification & VisionAnalysis anomaly_severity parsing
        self.assertEqual(classify_behavior_tag(activity="正在喝水", zones=["水碗"]), "drink")
        self.assertEqual(classify_behavior_tag(activity="疑似嘔吐", is_anomaly=True), "vomit")
        parsed_urgent = LiteGeminiAnalyzer.parse_response(
            '{"has_pet": true, "has_person": false, "matched_pets": ["Natasha"], '
            '"pet_type": "Natasha", "behavior_tag": "vomit", "activity": "疑似嘔吐", '
            '"is_anomaly": true, "anomaly_severity": "urgent", "anomaly_reason": "疑似乾嘔"}',
            allowed_pets={"Natasha", "Wanda"},
        )
        self.assertIsNotNone(parsed_urgent)
        assert parsed_urgent is not None
        self.assertEqual(parsed_urgent.behavior_tag, "vomit")
        self.assertEqual(parsed_urgent.anomaly_severity, "urgent")

        # 4. 7-day veterinary health baseline anomaly warnings
        storage = LiteEventStorage(":memory:", tz_name="Asia/Taipei")
        try:
            tz = resolve_tz("Asia/Taipei")
            now = datetime(2026, 12, 31, 20, 0, tzinfo=tz)
            # 過去 3 天基準：Natasha 每天喝水 1 次、吃飯 2 次；Wanda 每天吃飯 2 次
            for d in (1, 2, 3):
                day_dt = now - timedelta(days=d)
                storage.add_event(
                    timestamp=day_dt.timestamp(),
                    pet_type="Natasha",
                    zones=["客廳"],
                    activity="喝水中",
                    behavior_tag="drink",
                )
                for h in (9, 18):
                    t_eat = day_dt.replace(hour=h).timestamp()
                    storage.add_event(
                        timestamp=t_eat,
                        pet_type="Natasha、Wanda",
                        zones=["餐廳"],
                        activity="吃飯中",
                        behavior_tag="eat",
                    )
            # 今日：Natasha 喝水 5 次（遠超 7 日均 1.0）＋ Wanda 今日 0 進食（晚上 20:00 應觸發提醒）
            for i in range(5):
                storage.add_event(
                    timestamp=(now - timedelta(hours=i + 1)).timestamp(),
                    pet_type="Natasha",
                    zones=["客廳"],
                    activity="喝水中",
                    behavior_tag="drink",
                )
            storage.add_event(
                timestamp=(now - timedelta(minutes=30)).timestamp(),
                pet_type="Natasha",
                zones=["客廳"],
                activity="吃飯",
                behavior_tag="eat",
            )
            summary = storage.compute_health_summary(["Natasha", "Wanda"], now=now, days=7)
            self.assertEqual(summary["baseline_days"], 3)
            warnings_joined = "\n".join(summary["warnings"])  # type: ignore[arg-type]
            self.assertIn("Natasha", warnings_joined)
            self.assertIn("飲水明顯偏多", warnings_joined)
            self.assertIn("Wanda", warnings_joined)
            self.assertIn("尚未紀錄到進食", warnings_joined)
        finally:
            storage.close()

        # 5. Gemini ReadTimeout automatic fallback without overwriting user's saved model
        fake_httpx = types.ModuleType("httpx")

        class _TimeoutException(Exception):
            pass

        class _ReadTimeout(_TimeoutException):
            pass

        class _HTTPStatusError(Exception):
            def __init__(self, response):
                self.response = response

        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.raise_for_status = MagicMock()
        ok_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": '{"has_pet": true, "has_person": false, "matched_pets": ["Wanda"], "pet_type": "Wanda", "behavior_tag": "sleep", "activity": "趴睡", "summary": "Wanda在客廳趴睡"}'
                            }
                        ]
                    }
                }
            ]
        }
        fake_client = MagicMock()
        fake_client.__aenter__ = AsyncMock(return_value=fake_client)
        fake_client.__aexit__ = AsyncMock(return_value=False)
        fake_client.post = AsyncMock(side_effect=[_ReadTimeout("timed out"), ok_resp])

        fake_httpx.TimeoutException = _TimeoutException  # type: ignore[attr-defined]
        fake_httpx.ReadTimeout = _ReadTimeout  # type: ignore[attr-defined]
        fake_httpx.HTTPStatusError = _HTTPStatusError  # type: ignore[attr-defined]
        fake_httpx.Timeout = lambda **kw: kw  # type: ignore[attr-defined]
        fake_httpx.AsyncClient = lambda **kw: fake_client  # type: ignore[attr-defined]

        analyzer = LiteGeminiAnalyzer("dummy-key", "gemini-3.8-flash")
        with patch.dict(sys.modules, {"httpx": fake_httpx}):
            res = asyncio.run(
                analyzer.analyze([b"\xff\xd8LIVE"], pet_profiles={"Natasha": "白", "Wanda": "黃"})
            )
        self.assertIsNotNone(res)
        assert res is not None
        self.assertTrue(res.has_pet)
        self.assertEqual(res.matched_pets, ["Wanda"])
        # 暫時逾時備援不應蓋掉使用者選好的模型
        self.assertEqual(analyzer.model, "gemini-3.8-flash")
        self.assertEqual(fake_client.post.await_count, 2)

        # 6. HTTP 429 多模型完整輪替（不因第 2 次 429 提前中止）＋冷卻排序＋背景自動退避
        resp_429 = MagicMock()
        resp_429.status_code = 429
        resp_429.json.return_value = {"error": {"message": "You exceeded your current quota"}}

        fake_client_429 = MagicMock()
        fake_client_429.__aenter__ = AsyncMock(return_value=fake_client_429)
        fake_client_429.__aexit__ = AsyncMock(return_value=False)
        fake_client_429.post = AsyncMock(side_effect=[resp_429, resp_429, resp_429, ok_resp])
        fake_client_429.get = AsyncMock(return_value=MagicMock(raise_for_status=MagicMock(), json=lambda: {"models": []}))
        fake_httpx.AsyncClient = lambda **kw: fake_client_429  # type: ignore[attr-defined]

        analyzer_q = LiteGeminiAnalyzer("dummy-key", "gemini-3.8-flash")
        with patch.dict(sys.modules, {"httpx": fake_httpx}):
            res2 = asyncio.run(
                analyzer_q.analyze([b"\xff\xd8LIVE"], pet_profiles={"Natasha": "白", "Wanda": "黃"})
            )
        self.assertIsNotNone(res2)
        self.assertEqual(fake_client_429.post.await_count, 4)
        # 被 429 的前 3 個模型應被移到候選清單尾端，避免下次再撞牆
        ordered_after = analyzer_q._candidate_models()
        self.assertNotEqual(ordered_after[0], "gemini-3.8-flash")

        # 若全部模型都 429 -> 觸發 quota_backoff_until，後續背景呼叫直接跳過不再打 API
        fake_client_all429 = MagicMock()
        fake_client_all429.__aenter__ = AsyncMock(return_value=fake_client_all429)
        fake_client_all429.__aexit__ = AsyncMock(return_value=False)
        fake_client_all429.post = AsyncMock(return_value=resp_429)
        fake_client_all429.get = AsyncMock(return_value=MagicMock(raise_for_status=MagicMock(), json=lambda: {"models": []}))
        fake_httpx.AsyncClient = lambda **kw: fake_client_all429  # type: ignore[attr-defined]

        analyzer_all429 = LiteGeminiAnalyzer("dummy-key", "gemini-3.5-flash-lite")
        with patch.dict(sys.modules, {"httpx": fake_httpx}):
            self.assertIsNone(asyncio.run(analyzer_all429.analyze([b"\xff\xd8LIVE"])))
            self.assertGreater(analyzer_all429.quota_backoff_until, 0.0)
            calls_before = fake_client_all429.post.await_count
            bg_res = asyncio.run(analyzer_all429.analyze([b"\xff\xd8LIVE"], is_background=True))
            self.assertIsNone(bg_res)
            self.assertEqual(fake_client_all429.post.await_count, calls_before)

    def test_media_jpeg_validation_and_graceful_teardown(self) -> None:
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        from app.media import is_valid_jpeg, terminate_ffmpeg_gracefully

        good_jpg = b"\xff\xd8" + (b"\x00" * 3000) + b"\xff\xd9"
        truncated_jpg = b"\xff\xd8" + (b"\x00" * 3000)
        tiny_jpg = b"\xff\xd8\xff\xd9"
        self.assertTrue(is_valid_jpeg(good_jpg))
        self.assertFalse(is_valid_jpeg(truncated_jpg))
        self.assertFalse(is_valid_jpeg(tiny_jpg))
        self.assertFalse(is_valid_jpeg(b""))

        # 正常 SIGTERM 即退出 -> 不可呼叫 SIGKILL
        proc_clean = MagicMock()
        proc_clean.returncode = None
        proc_clean.terminate = MagicMock()
        proc_clean.kill = MagicMock()

        async def _finish_on_wait():
            proc_clean.returncode = 0
            return 0

        proc_clean.wait = AsyncMock(side_effect=_finish_on_wait)
        asyncio.run(terminate_ffmpeg_gracefully(proc_clean, term_timeout=1.0))
        proc_clean.terminate.assert_called_once()
        proc_clean.kill.assert_not_called()

        # SIGTERM 逾時卡住 -> 才升級 SIGKILL
        proc_stuck = MagicMock()
        proc_stuck.returncode = None
        proc_stuck.terminate = MagicMock()
        proc_stuck.kill = MagicMock()

        async def _hang_then_exit():
            if not proc_stuck.kill.called:
                await asyncio.sleep(5.0)
            proc_stuck.returncode = -9
            return -9

        proc_stuck.wait = AsyncMock(side_effect=_hang_then_exit)
        asyncio.run(terminate_ffmpeg_gracefully(proc_stuck, term_timeout=0.05))
        proc_stuck.terminate.assert_called_once()
        proc_stuck.kill.assert_called_once()

    def test_daily_ai_budget_guard_and_cost_estimator(self) -> None:
        import asyncio
        import json
        import sys
        import types
        from unittest.mock import AsyncMock, MagicMock, patch
        from app.media import estimate_call_cost_ntd

        # 1. 費用預估正確區分 2.5 Flash-Lite < 3.5 Flash-Lite < 3.8 Flash
        c_25 = estimate_call_cost_ntd("gemini-2.5-flash-lite")
        c_35 = estimate_call_cost_ntd("gemini-3.5-flash-lite")
        c_38 = estimate_call_cost_ntd("gemini-3.8-flash")
        c_4h = estimate_call_cost_ntd("gemini-4-hydrogen")
        self.assertLess(c_25, c_35)
        self.assertLess(c_35, c_38)
        self.assertEqual(c_38, c_4h)

        # 2. 每日 AI 上限與計數器持久化 + 跨日自動歸零
        with tempfile.TemporaryDirectory() as tmp:
            base = BaseSettings(
                tapo_ip="192.168.0.35",
                tapo_user="cam",
                tapo_password="pw",
                telegram_bot_token="tok",
                telegram_chat_id=1001,
                allowed_chat_ids={1001},
                data_dir=tmp,
                clips_dir=tmp,
            )
            store = LiteConfigStore(base)
            self.assertEqual(store.config.daily_ai_limit, 200)
            self.assertEqual(store.get_today_ai_usage("2027-01-01"), 0)
            self.assertEqual(store.increment_ai_usage("2027-01-01"), 1)
            self.assertEqual(store.increment_ai_usage("2027-01-01"), 2)
            store.set_daily_ai_limit(2)

            reloaded = LiteConfigStore(base)
            self.assertEqual(reloaded.config.daily_ai_limit, 2)
            self.assertEqual(reloaded.get_today_ai_usage("2027-01-01"), 2)
            # 跨日歸零
            self.assertEqual(reloaded.get_today_ai_usage("2027-01-02"), 0)

            # 3. LiteGeminiAnalyzer 背景達上限擋下、手動查詢仍放行且累計
            fake_httpx = types.ModuleType("httpx")

            class _FakeTimeout:
                def __init__(self, **kw):
                    pass

            class _FakeTimeoutExc(Exception):
                pass

            class _FakeHTTPStatusError(Exception):
                def __init__(self, resp):
                    self.response = resp

            fake_httpx.Timeout = _FakeTimeout  # type: ignore[attr-defined]
            fake_httpx.TimeoutException = _FakeTimeoutExc  # type: ignore[attr-defined]
            fake_httpx.HTTPStatusError = _FakeHTTPStatusError  # type: ignore[attr-defined]

            resp_200 = MagicMock()
            resp_200.status_code = 200
            resp_200.raise_for_status = MagicMock()
            resp_200.json = lambda: {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "has_pet": True,
                                            "has_person": False,
                                            "matched_pets": ["Wanda"],
                                            "pet_type": "Wanda",
                                            "activity": "睡覺",
                                            "summary": "Wanda 正在睡覺",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            }
            fake_client = MagicMock()
            fake_client.__aenter__ = AsyncMock(return_value=fake_client)
            fake_client.__aexit__ = AsyncMock(return_value=False)
            fake_client.post = AsyncMock(return_value=resp_200)
            fake_httpx.AsyncClient = lambda **kw: fake_client  # type: ignore[attr-defined]

            def _budget_check(is_bg: bool) -> tuple[bool, str]:
                if not is_bg or reloaded.config.daily_ai_limit <= 0:
                    return True, ""
                used = reloaded.get_today_ai_usage("2027-01-01")
                if used >= reloaded.config.daily_ai_limit:
                    return False, "已達今日上限"
                return True, ""

            analyzer = LiteGeminiAnalyzer(
                "dummy-key",
                "gemini-2.5-flash-lite",
                daily_limit_check=_budget_check,
                on_api_call=lambda: reloaded.increment_ai_usage("2027-01-01"),
            )
            with patch.dict(sys.modules, {"httpx": fake_httpx}):
                # 已 2/2 -> 背景呼叫必須被擋下、完全不打網路
                bg_res = asyncio.run(analyzer.analyze([b"\xff\xd8LIVE"], is_background=True))
                self.assertIsNone(bg_res)
                self.assertIn("上限", analyzer.last_error)
                self.assertEqual(fake_client.post.await_count, 0)

                # 手動查詢 (is_background=False) 必須放行並把用量記為 3
                manual_res = asyncio.run(analyzer.analyze([b"\xff\xd8LIVE"], is_background=False))
                self.assertIsNotNone(manual_res)
                self.assertEqual(fake_client.post.await_count, 1)
                self.assertEqual(reloaded.get_today_ai_usage("2027-01-01"), 3)

    def test_dog_urination_prompt_and_classification(self) -> None:
        import json
        from app.media import PET_VISION_PROMPT
        from app.storage import classify_behavior_tag

        # 1. Prompt 必須明確包含公狗抬腳、母狗低蹲、水漬與定點/亂尿區分指引
        for cue in ("抬腳尿尿", "低蹲尿尿", "弓背大便", "反光水漬", "疑似地板亂尿尿"):
            self.assertIn(cue, PET_VISION_PROMPT)

        # 2. 關鍵字分類涵蓋各種常見尿尿／大便說法
        self.assertEqual(classify_behavior_tag(activity="抬腳尿尿", posture="抬腳尿尿"), "toilet")
        self.assertEqual(classify_behavior_tag(activity="疑似地板亂尿尿", is_anomaly=True), "toilet")
        self.assertEqual(classify_behavior_tag(summary="Wanda 在桌腳旁小便並留下尿漬"), "toilet")
        self.assertEqual(classify_behavior_tag(activity="弓背大便"), "toilet")

        # 3. Gemini 回傳亂尿尿 JSON 正確解析為 toilet + warning anomaly
        raw = json.dumps(
            {
                "has_pet": True,
                "has_person": False,
                "pet_is_moving": True,
                "matched_pets": ["Wanda"],
                "pet_type": "Wanda",
                "posture": "抬腳尿尿",
                "emotion": "放鬆",
                "behavior_tag": "toilet",
                "activity": "抬腳亂尿尿",
                "is_anomaly": True,
                "anomaly_severity": "warning",
                "anomaly_reason": "疑似在客廳桌腳旁抬腳亂尿尿，建議查看清理",
                "summary": "Wanda 在客廳桌腳旁抬腳尿尿，非尿布墊區域",
            },
            ensure_ascii=False,
        )
        parsed = LiteGeminiAnalyzer.parse_response(raw, allowed_pets={"Natasha", "Wanda"})
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.behavior_tag, "toilet")
        self.assertTrue(parsed.is_anomaly)
        self.assertEqual(parsed.anomaly_severity, "warning")
        self.assertEqual(parsed.posture, "抬腳尿尿")


if __name__ == "__main__":
    unittest.main()




