from __future__ import annotations

import asyncio
import builtins
import importlib.util
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from backend import agents, audio, config, db, personas, scribe_queue


def _board_dict(
    decisions: list[str] | None = None,
    requests: list[str] | None = None,
    waiting_materials: list[str] | None = None,
    undecided: list[str] | None = None,
    locked_contents: set[str] | None = None,
) -> dict[str, list[dict]]:
    locked = locked_contents or set()

    def _pack(cat: str, items: list[str] | None) -> list[dict]:
        return [
            {
                "id": f"{cat}-{i}",
                "category": cat,
                "content": text,
                "is_locked": text in locked,
                "carried_over": False,
            }
            for i, text in enumerate(items or [])
        ]

    return {
        "decisions": _pack("decisions", decisions),
        "requests": _pack("requests", requests),
        "waiting_materials": _pack("waiting_materials", waiting_materials),
        "undecided": _pack("undecided", undecided),
    }


class TestIssue13DemoModeClassification(unittest.TestCase):
    def test_identity_question_excludes_service_name_decision(self) -> None:
        self.assertFalse(personas.is_identity_question("架空サービスの名前はミドリに決定しました"))
        self.assertFalse(personas.is_identity_question("サービスのお名前はミドリに決まりました"))
        self.assertFalse(personas.is_identity_question("ロゴは青で決定しました"))

        self.assertTrue(personas.is_identity_question("日向さん、自己紹介してください"))
        self.assertTrue(personas.is_identity_question("あなたの名前を教えてください"))
        self.assertTrue(personas.is_identity_question("お名前は？"))
        self.assertTrue(personas.is_identity_question("自分の名前を認識していますか？"))

    def test_mock_scribe_and_markdown_keep_explicit_decisions(self) -> None:
        utterances = [
            {"seq_no": 1, "speaker": "参加者", "text": "ロゴは青で決定しました"},
            {"seq_no": 2, "speaker": "参加者", "text": "架空サービスの名前はミドリに決定しました"},
            {"seq_no": 3, "speaker": "参加者", "text": "ロゴ素材の支給は来週金曜予定です"},
            {"seq_no": 4, "speaker": "参加者", "text": "日向さん、自己紹介してください"},
            {"seq_no": 5, "speaker": "参加者", "text": "あなたの名前を教えてください"},
        ]
        board = agents.run_scribe(
            meeting_id="m-demo",
            agenda="テスト会議",
            utterances=utterances,
            current_board=_board_dict(),
            use_mock=True,
        )
        self.assertEqual(
            board["decisions"],
            ["ロゴは青で決定しました", "架空サービスの名前はミドリに決定しました"],
        )
        self.assertEqual(board["waiting_materials"], ["ロゴ素材の支給は来週金曜予定です"])
        self.assertEqual(board["requests"], [])
        self.assertEqual(board["undecided"], [])

        md = agents.build_markdown(
            title="架空会議",
            agenda="1. テスト",
            board=board,
            next_actions=[],
            utterances=utterances,
        )
        self.assertIn("- ロゴは青で決定しました", md)
        self.assertIn("- 架空サービスの名前はミドリに決定しました", md)

    def test_mock_voice_turn_records_decisions_correctly(self) -> None:
        res = agents.run_voice_turn(
            meeting_id="m-demo",
            user_text="ロゴは青で決定しました",
            agenda="",
            utterances=[{"seq_no": 1, "speaker": "音声対話", "text": "ロゴは青で決定しました"}],
            current_board=_board_dict(),
            use_mock=True,
        )
        self.assertEqual(res["action"], "record_and_reply")
        self.assertIn("ロゴは青で決定しました", res["board"]["decisions"])
        self.assertIn("決定事項", res["spoken_message"])


class TestIssue10CloseMeetingDetection(unittest.TestCase):
    def test_non_close_utterances_return_false(self) -> None:
        false_cases = [
            "日向さんの資料をまとめておきます",
            "日向さん、ここまでの話をまとめて",
            "ここまでのまとめを教えてください",
            "今の議題をまとめて",
            "第1議題をまとめてください",
            "一旦まとめてください",
            "要望をまとめておいて",
            "まだ終わりにしないで",
            "まだ会議を終わらせないで",
            "まだ締めないで",
            "終わる前に確認したいことがあります",
            "画面を閉めてください",
            "窓を閉めてください",
            "日向さん、こんにちは",
            "日向ぼっこしたい",
        ]
        for text in false_cases:
            with self.subTest(text=text):
                self.assertFalse(agents.is_close_meeting_request(text))

    def test_explicit_close_utterances_return_true(self) -> None:
        true_cases = [
            "日向さん、会議を終了してください",
            "本日の打ち合わせを締めてください",
            "会議を終わりにしましょう",
            "そろそろ会議を閉めてください",
            "本日の会議をまとめて終了してください",
            "今日はこれでお開きにしましょう",
            "本日の打ち合わせを総括してください",
        ]
        for text in true_cases:
            with self.subTest(text=text):
                self.assertTrue(agents.is_close_meeting_request(text))

    def test_name_addressing_ignores_generic_compounds(self) -> None:
        addressed, _ = personas.is_addressed_to_facilitator("今日は日向ぼっこしたいですね", "hinata", "name_only")
        self.assertFalse(addressed)
        addressed_ok, reason = personas.is_addressed_to_facilitator("日向さん、論点整理して", "hinata", "name_only")
        self.assertTrue(addressed_ok)
        self.assertEqual(reason, "name_match")

    def test_mock_voice_turn_does_not_close_on_partial_summary_or_negation(self) -> None:
        for text in ("日向さん、ここまでの話をまとめて", "まだ終わりにしないで"):
            res = agents.run_voice_turn(
                meeting_id="m-1",
                user_text=text,
                agenda="",
                utterances=[{"seq_no": 1, "speaker": "音声対話", "text": text}],
                current_board=_board_dict(undecided=["配色案"]),
                use_mock=True,
            )
            self.assertNotEqual(res["action"], "summarize")

        res_close = agents.run_voice_turn(
            meeting_id="m-1",
            user_text="日向さん、会議を終了してください",
            agenda="",
            utterances=[{"seq_no": 1, "speaker": "音声対話", "text": "日向さん、会議を終了してください"}],
            current_board=_board_dict(),
            use_mock=True,
        )
        self.assertEqual(res_close["action"], "summarize")


class TestIssue11AtomicSummarizeAndAgenda(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.orig_data_dir = config.DATA_DIR
        config.DATA_DIR = Path(self.tmpdir.name)
        db.init_db()

        projects = db.list_projects()
        self.project_id = projects[0]["id"]
        created = db.create_meeting(
            project_id=self.project_id,
            title="原子性テスト会議",
            agenda="",
            duration_minutes=20,
            carry_over=False,
            agenda_items=[
                {"title": "議題A", "allocated_minutes": 10, "goal": "合意"},
                {"title": "議題B", "allocated_minutes": 10, "goal": "決定"},
            ],
        )
        self.meeting_id = created["meeting"]["id"]
        db.start_agenda(self.meeting_id, None)

    def tearDown(self) -> None:
        config.DATA_DIR = self.orig_data_dir
        self.tmpdir.cleanup()

    def test_preview_does_not_mutate_db_and_failure_keeps_retryable_state(self) -> None:
        preview_state, snapshot_dt = db.preview_finalized_agenda_state(self.meeting_id)
        self.assertEqual(preview_state["items"][0]["status"], "done")
        self.assertIsNone(preview_state["current_item"])

        # preview 呼び出し後も DB 上は in_progress かつ active のままであること
        detail_before = db.get_meeting_detail(self.meeting_id)
        self.assertEqual(detail_before["meeting"]["status"], "active")
        self.assertEqual(detail_before["meeting"]["summary_markdown"], "")
        self.assertEqual(detail_before["agenda_state"]["items"][0]["status"], "in_progress")
        self.assertIsNone(detail_before["agenda_state"]["items"][0]["ended_at"])

        # run_summarizer が失敗した場合を模擬
        with mock.patch.object(
            agents,
            "_call_ollama_json_with_retry",
            side_effect=RuntimeError("Ollama接続失敗"),
        ):
            with self.assertRaises(RuntimeError):
                agents.run_summarizer(
                    meeting_id=self.meeting_id,
                    title=detail_before["meeting"]["title"],
                    agenda=detail_before["meeting"]["agenda"],
                    utterances=detail_before["utterances"],
                    current_board=detail_before["board"],
                    use_mock=False,
                    agenda_state=preview_state,
                )

        # 失敗後も状態は確定前を維持しており再試行可能
        detail_after_fail = db.get_meeting_detail(self.meeting_id)
        self.assertEqual(detail_after_fail["meeting"]["status"], "active")
        self.assertEqual(detail_after_fail["meeting"]["summary_markdown"], "")
        self.assertEqual(detail_after_fail["agenda_state"]["items"][0]["status"], "in_progress")

        # 再試行成功時は議題終了と議事録・完了状態が同時に確定する
        sum_res = agents.run_summarizer(
            meeting_id=self.meeting_id,
            title=detail_after_fail["meeting"]["title"],
            agenda=detail_after_fail["meeting"]["agenda"],
            utterances=detail_after_fail["utterances"],
            current_board=detail_after_fail["board"],
            use_mock=True,
            agenda_state=preview_state,
        )
        final_state = db.complete_meeting_summary(
            self.meeting_id,
            sum_res["markdown_report"],
            completed_at=snapshot_dt,
        )
        self.assertEqual(final_state["items"][0]["status"], "done")
        detail_done = db.get_meeting_detail(self.meeting_id)
        self.assertEqual(detail_done["meeting"]["status"], "completed")
        self.assertEqual(detail_done["meeting"]["summary_markdown"], sum_res["markdown_report"])
        self.assertEqual(detail_done["agenda_state"]["items"][0]["status"], "done")


class TestIssue12WhisperErrorDistinction(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.orig_data_dir = config.DATA_DIR
        self.orig_device = config.WHISPER_DEVICE
        self.orig_compute = config.WHISPER_COMPUTE_TYPE
        self.orig_model = config.WHISPER_MODEL
        self.orig_instance = audio._whisper_instance
        config.DATA_DIR = Path(self.tmpdir.name)
        audio._whisper_instance = None

    def tearDown(self) -> None:
        config.DATA_DIR = self.orig_data_dir
        config.WHISPER_DEVICE = self.orig_device
        config.WHISPER_COMPUTE_TYPE = self.orig_compute
        config.WHISPER_MODEL = self.orig_model
        audio._whisper_instance = self.orig_instance
        self.tmpdir.cleanup()

    def _fake_faster_whisper_modules(
        self,
        *,
        download_side_effect=None,
        model_init_side_effect=None,
    ):
        utils_mod = types.ModuleType("faster_whisper.utils")
        if download_side_effect is not None:
            utils_mod.download_model = mock.Mock(side_effect=download_side_effect)
        else:
            utils_mod.download_model = mock.Mock(return_value=str(self.tmpdir.name))

        fw_mod = types.ModuleType("faster_whisper")
        if model_init_side_effect is not None:
            fw_mod.WhisperModel = mock.Mock(side_effect=model_init_side_effect)
        else:
            fw_mod.WhisperModel = mock.Mock()
        fw_mod.utils = utils_mod
        return {"faster_whisper": fw_mod, "faster_whisper.utils": utils_mod}

    def test_empty_or_corrupt_audio_raises_decode_error(self) -> None:
        with self.assertRaises(audio.AudioDecodeError) as ctx:
            audio.transcribe_audio_bytes(b"")
        self.assertEqual(ctx.exception.error_type, "audio_input_error")

        fake_proc = mock.Mock(returncode=1, stderr=b"Invalid data found")
        with mock.patch("subprocess.run", return_value=fake_proc):
            with self.assertRaises(audio.AudioDecodeError):
                audio.transcribe_audio_bytes(b"bad-bytes")

    def test_missing_ffmpeg_raises_runtime_error(self) -> None:
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("ffmpeg not found")):
            with self.assertRaises(audio.WhisperRuntimeError) as ctx:
                audio.transcribe_audio_bytes(b"some-audio")
        self.assertEqual(ctx.exception.error_type, "runtime_error")
        self.assertIn("ffmpeg", str(ctx.exception))

    def test_missing_model_cache_and_offline_download_fail_raises_model_unavailable(self) -> None:
        fake_mods = self._fake_faster_whisper_modules(
            download_side_effect=RuntimeError("offline: cannot download")
        )
        ok_proc = mock.Mock(returncode=0, stderr=b"")

        def _fake_run(cmd, capture_output=True):
            Path(cmd[-1]).write_bytes(b"RIFF" + b"\x00" * 100)
            return ok_proc

        with (
            mock.patch.dict(sys.modules, fake_mods),
            mock.patch("shutil.which", return_value="/usr/bin/ffmpeg"),
            mock.patch("subprocess.run", side_effect=_fake_run),
        ):
            with self.assertRaises(audio.WhisperModelUnavailableError) as ctx:
                audio.transcribe_audio_bytes(b"valid-bytes")
        self.assertEqual(ctx.exception.error_type, "model_unavailable")
        self.assertIn("--download", str(ctx.exception))

    def test_cached_model_with_runtime_init_failure_raises_runtime_error(self) -> None:
        fake_mods = self._fake_faster_whisper_modules(
            download_side_effect=None,
            model_init_side_effect=ValueError("Requested float16 compute type, but device does not support"),
        )
        ok_proc = mock.Mock(returncode=0, stderr=b"")

        def _fake_run(cmd, capture_output=True):
            Path(cmd[-1]).write_bytes(b"RIFF" + b"\x00" * 100)
            return ok_proc

        with (
            mock.patch.dict(sys.modules, fake_mods),
            mock.patch("shutil.which", return_value="/usr/bin/ffmpeg"),
            mock.patch("subprocess.run", side_effect=_fake_run),
        ):
            with self.assertRaises(audio.WhisperRuntimeError) as ctx:
                audio.transcribe_audio_bytes(b"valid-bytes")
        self.assertEqual(ctx.exception.error_type, "runtime_error")
        self.assertIn("WHISPER_DEVICE", str(ctx.exception))

    def test_check_whisper_distinguishes_runtime_and_model_unavailable(self) -> None:
        with mock.patch("shutil.which", return_value=None):
            res_no_ffmpeg = audio.check_whisper()
        self.assertFalse(res_no_ffmpeg["ready"])
        self.assertEqual(res_no_ffmpeg["status"], "runtime_error")
        self.assertIn("ffmpeg", res_no_ffmpeg["message"])

        config.WHISPER_DEVICE = "cpu"
        config.WHISPER_COMPUTE_TYPE = "float16"
        fake_mods = self._fake_faster_whisper_modules()
        with (
            mock.patch.dict(sys.modules, fake_mods),
            mock.patch("shutil.which", return_value="/usr/bin/ffmpeg"),
        ):
            res_bad_cfg = audio.check_whisper()
        self.assertFalse(res_bad_cfg["ready"])
        self.assertEqual(res_bad_cfg["status"], "runtime_error")
        self.assertIn("float16", res_bad_cfg["message"])

        config.WHISPER_COMPUTE_TYPE = "int8"
        fake_mods_missing = self._fake_faster_whisper_modules(
            download_side_effect=FileNotFoundError("not cached")
        )
        with (
            mock.patch.dict(sys.modules, fake_mods_missing),
            mock.patch("shutil.which", return_value="/usr/bin/ffmpeg"),
        ):
            res_missing = audio.check_whisper()
        self.assertFalse(res_missing["ready"])
        self.assertEqual(res_missing["status"], "model_unavailable")
        self.assertIn("--download", res_missing["recovery_hint"])

        fake_mods_ready = self._fake_faster_whisper_modules(download_side_effect=None)
        with (
            mock.patch.dict(sys.modules, fake_mods_ready),
            mock.patch("shutil.which", return_value="/usr/bin/ffmpeg"),
        ):
            res_ready = audio.check_whisper()
        self.assertTrue(res_ready["ready"])
        self.assertEqual(res_ready["status"], "ready")
        self.assertIsNone(res_ready["error_type"])


class TestIssue14ScribeDeltaPreservesUnrelatedItems(unittest.TestCase):
    def setUp(self) -> None:
        self.initial_board = _board_dict(
            decisions=["ターゲットは20代〜30代の女性向け"],
            requests=["字幕付きの紹介動画を入れたい"],
            waiting_materials=["社員写真は来週支給予定"],
            undecided=["お問い合わせフォームの必須項目"],
        )

    def test_chitchat_never_reclassifies_existing_items_even_if_llm_hallucinates_moves(self) -> None:
        utterances = [
            {"id": "u1", "seq_no": 1, "speaker": "参加者", "text": "字幕付きの紹介動画を入れたいです"},
            {"id": "u2", "seq_no": 2, "speaker": "参加者", "text": "社員写真は来週支給予定です"},
            {"id": "u3", "seq_no": 3, "speaker": "参加者", "text": "お問い合わせフォームの必須項目はどうしますか"},
            {"id": "u4", "seq_no": 4, "speaker": "参加者", "text": "今日は外が雨で寒いですね"},
        ]

        # 1) LLMが誤って既存項目全部の移動・書き換えを delta で返した場合でも遮断されること
        hallucinated_delta = {
            "add": [
                {"category": "decisions", "content": "字幕付きの案内動画は採用する"},
            ],
            "move": [
                {"id": "B2", "to_category": "decisions"},
                {"id": "B3", "to_category": "requests"},
                {"id": "B4", "to_category": "waiting_materials"},
            ],
            "update": [
                {"id": "B1", "content": "書き換えられた内容"},
            ],
            "remove": [{"id": "B2"}],
        }
        with mock.patch.object(
            agents,
            "_call_ollama_json_with_retry",
            return_value=(hallucinated_delta, "llama3.1:latest"),
        ):
            board_after = agents.run_scribe(
                meeting_id="m-14",
                agenda="Web制作会議",
                utterances=utterances,
                current_board=self.initial_board,
                use_mock=False,
            )

        self.assertEqual(board_after["decisions"], ["ターゲットは20代〜30代の女性向け"])
        self.assertEqual(board_after["requests"], ["字幕付きの紹介動画を入れたい"])
        self.assertEqual(board_after["waiting_materials"], ["社員写真は来週支給予定"])
        self.assertEqual(board_after["undecided"], ["お問い合わせフォームの必須項目"])

        # 保存済みMarkdownでも元の分類がそのまま保たれること
        md = agents.build_markdown("架空会議1", "1. 構成", board_after, [], utterances)
        self.assertIn("## クライアント要望\n- 字幕付きの紹介動画を入れたい", md)
        self.assertIn("## 素材待ち・支給予定（次回引き継ぎ対象）\n- 社員写真は来週支給予定", md)

        # 2) LLMが旧形式の全量ボードを返した場合はInvalidScribeResponseErrorで拒否されること（#40）
        hallucinated_full = {
            "decisions": ["ターゲットは20代〜30代の女性向け", "字幕付きの紹介動画を入れたい"],
            "requests": ["社員写真は来週支給予定"],
            "waiting_materials": ["お問い合わせフォームの必須項目"],
            "undecided": [],
        }
        with mock.patch.object(
            agents,
            "_call_ollama_json_with_retry",
            return_value=(hallucinated_full, "llama3.1:latest"),
        ):
            with self.assertRaises(agents.InvalidScribeResponseError):
                agents.run_scribe(
                    meeting_id="m-14",
                    agenda="Web制作会議",
                    utterances=utterances,
                    current_board=self.initial_board,
                    use_mock=False,
                )

    def test_explicit_decision_and_demonstrative_decision_do_update_target_item(self) -> None:
        utterances_direct = [
            {"id": "u1", "seq_no": 1, "speaker": "参加者", "text": "字幕付きの紹介動画は採用で決定しました"},
        ]
        delta_move = {
            "add": [],
            "move": [
                {
                    "id": "B2",
                    "to_category": "decisions",
                    "content": "字幕付きの紹介動画を採用",
                },
                # 無関係なB3の移動が混ざってもB3は保護されること
                {"id": "B3", "to_category": "decisions"},
            ],
            "update": [],
            "remove": [],
        }
        with mock.patch.object(
            agents,
            "_call_ollama_json_with_retry",
            return_value=(delta_move, "llama3.1:latest"),
        ):
            board_direct = agents.run_scribe(
                meeting_id="m-14",
                agenda="Web制作会議",
                utterances=utterances_direct,
                current_board=self.initial_board,
                use_mock=False,
            )

        self.assertEqual(
            board_direct["decisions"],
            ["ターゲットは20代〜30代の女性向け", "字幕付きの紹介動画を採用"],
        )
        self.assertEqual(board_direct["requests"], [])
        self.assertEqual(board_direct["waiting_materials"], ["社員写真は来週支給予定"])
        self.assertEqual(board_direct["undecided"], ["お問い合わせフォームの必須項目"])

        # 指示語による決定（「それで決定しましょう」）
        utterances_demo = [
            {"id": "u1", "seq_no": 1, "speaker": "参加者", "text": "お問い合わせフォームの必須項目は名前とメールでどうですか？"},
            {"id": "u2", "seq_no": 2, "speaker": "参加者", "text": "それで決定しましょう"},
        ]
        delta_demo = {
            "add": [],
            "move": [
                {
                    "id": "B4",
                    "to_category": "decisions",
                    "content": "お問い合わせフォームの必須項目は名前とメールに決定",
                }
            ],
            "update": [],
            "remove": [],
        }
        with mock.patch.object(
            agents,
            "_call_ollama_json_with_retry",
            return_value=(delta_demo, "llama3.1:latest"),
        ):
            board_demo = agents.run_scribe(
                meeting_id="m-14",
                agenda="Web制作会議",
                utterances=utterances_demo,
                current_board=self.initial_board,
                use_mock=False,
            )
        self.assertIn(
            "お問い合わせフォームの必須項目は名前とメールに決定",
            board_demo["decisions"],
        )
        self.assertEqual(board_demo["undecided"], [])
        self.assertEqual(board_demo["requests"], ["字幕付きの紹介動画を入れたい"])

    def test_unrelated_new_item_is_added_without_touching_existing_items(self) -> None:
        utterances = [
            {"id": "u1", "seq_no": 1, "speaker": "参加者", "text": "ロゴデータは来週水曜に支給予定です"},
        ]
        delta_add = {
            "add": [{"category": "waiting_materials", "content": "ロゴデータは来週水曜に支給予定"}],
            "move": [],
            "update": [],
            "remove": [],
        }
        with mock.patch.object(
            agents,
            "_call_ollama_json_with_retry",
            return_value=(delta_add, "llama3.1:latest"),
        ):
            board_added = agents.run_scribe(
                meeting_id="m-14",
                agenda="Web制作会議",
                utterances=utterances,
                current_board=self.initial_board,
                use_mock=False,
            )
        self.assertEqual(
            board_added["waiting_materials"],
            ["社員写真は来週支給予定", "ロゴデータは来週水曜に支給予定"],
        )
        self.assertEqual(board_added["requests"], ["字幕付きの紹介動画を入れたい"])
        self.assertEqual(board_added["decisions"], ["ターゲットは20代〜30代の女性向け"])

    def test_cross_category_whitespace_variant_and_same_text_preserved_in_board_and_markdown(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        orig_data_dir = config.DATA_DIR
        config.DATA_DIR = Path(tmpdir.name)
        try:
            db.init_db()
            project_id = db.list_projects()[0]["id"]
            created = db.create_meeting(
                project_id=project_id,
                title="別カテゴリ同文言保持テスト",
                agenda="1. 確認",
                duration_minutes=30,
                carry_over=False,
            )
            meeting_id = created["meeting"]["id"]

            # 決定事項に未ロック「紹介 動画」、要望に未ロック「紹介動画」を配置
            db.upsert_manual_board_item(
                meeting_id=meeting_id,
                category="decisions",
                content="紹介 動画",
                is_locked=False,
            )
            db.upsert_manual_board_item(
                meeting_id=meeting_id,
                category="requests",
                content="紹介動画",
                is_locked=False,
            )
            # さらに別カテゴリに完全同一文言（片方ロック・片方未ロック）があるケースも同時検証
            db.upsert_manual_board_item(
                meeting_id=meeting_id,
                category="decisions",
                content="ロゴ案",
                is_locked=True,
            )
            db.upsert_manual_board_item(
                meeting_id=meeting_id,
                category="waiting_materials",
                content="ロゴ案",
                is_locked=False,
            )

            utt = db.add_utterance(meeting_id, text="今日は天気が良くて暖かいですね", speaker="参加者")
            detail = db.get_meeting_detail(meeting_id)

            # 1) 書記モデルが差分形式の「変更なし」を返した場合
            no_change_delta = {"add": [], "move": [], "update": [], "remove": []}
            with mock.patch.object(
                agents,
                "_call_ollama_json_with_retry",
                return_value=(no_change_delta, "llama3.1:latest"),
            ):
                new_plain = agents.run_scribe(
                    meeting_id=meeting_id,
                    agenda=detail["meeting"]["agenda"],
                    utterances=detail["utterances"],
                    current_board=detail["board"],
                    use_mock=False,
                    latest_utterance=utt,
                )

            self.assertEqual(new_plain["decisions"], ["紹介 動画", "ロゴ案"])
            self.assertEqual(new_plain["requests"], ["紹介動画"])
            self.assertEqual(new_plain["waiting_materials"], ["ロゴ案"])

            synced_board = db.sync_board_from_scribe(meeting_id, new_plain)
            self.assertEqual(
                {it["content"] for it in synced_board["decisions"]},
                {"紹介 動画", "ロゴ案"},
            )
            self.assertEqual([it["content"] for it in synced_board["requests"]], ["紹介動画"])
            self.assertEqual([it["content"] for it in synced_board["waiting_materials"]], ["ロゴ案"])

            # 2) 書記モデルが旧形式の「変更なし」を返した場合は拒否され、既存ボードがそのまま維持されること（#40）
            detail2 = db.get_meeting_detail(meeting_id)
            no_change_full = {
                "decisions": ["紹介 動画", "ロゴ案"],
                "requests": ["紹介動画"],
                "waiting_materials": ["ロゴ案"],
                "undecided": [],
            }
            with mock.patch.object(
                agents,
                "_call_ollama_json_with_retry",
                return_value=(no_change_full, "llama3.1:latest"),
            ):
                with self.assertRaises(agents.InvalidScribeResponseError):
                    agents.run_scribe(
                        meeting_id=meeting_id,
                        agenda=detail2["meeting"]["agenda"],
                        utterances=detail2["utterances"],
                        current_board=detail2["board"],
                        use_mock=False,
                        latest_utterance=utt,
                    )
            detail_after_reject = db.get_meeting_detail(meeting_id)
            self.assertEqual(
                {it["content"] for it in detail_after_reject["board"]["decisions"]},
                {"紹介 動画", "ロゴ案"},
            )
            self.assertEqual(
                [it["content"] for it in detail_after_reject["board"]["requests"]],
                ["紹介動画"],
            )
            self.assertEqual(
                [it["content"] for it in detail_after_reject["board"]["waiting_materials"]],
                ["ロゴ案"],
            )

            # 保存済みMarkdown（complete_meeting_summary 後の summary_markdown）にも両方が残ること
            detail_final = db.get_meeting_detail(meeting_id)
            sum_res = agents.run_summarizer(
                meeting_id=meeting_id,
                title=detail_final["meeting"]["title"],
                agenda=detail_final["meeting"]["agenda"],
                utterances=detail_final["utterances"],
                current_board=detail_final["board"],
                use_mock=True,
                agenda_state=detail_final["agenda_state"],
            )
            db.complete_meeting_summary(meeting_id, sum_res["markdown_report"])
            saved_md = db.get_meeting_detail(meeting_id)["meeting"]["summary_markdown"]
            decisions_section = saved_md.split("## 決定事項\n", 1)[1].split("\n\n## ", 1)[0]
            self.assertIn("- 紹介 動画", decisions_section)
            self.assertIn("- ロゴ案", decisions_section)
            self.assertIn("## クライアント要望\n- 紹介動画", saved_md)
            self.assertIn("## 素材待ち・支給予定（次回引き継ぎ対象）\n- ロゴ案", saved_md)
        finally:
            config.DATA_DIR = orig_data_dir
            tmpdir.cleanup()


class TestPersonaVoicesAndSynthesis(unittest.TestCase):
    def test_persona_voice_presets_and_resolution(self) -> None:
        presets = personas.list_persona_voice_presets()
        self.assertEqual(set(presets.keys()), {"hinata", "asakura", "minase"})
        self.assertEqual(personas.resolve_speaker_id("hinata"), 8)
        self.assertEqual(personas.resolve_speaker_id("asakura"), 20)
        self.assertEqual(personas.resolve_speaker_id("minase"), 14)

        # 各アバターで許可された選択肢はそのまま採用される
        self.assertEqual(personas.resolve_speaker_id("hinata", 70), 70)
        self.assertEqual(personas.resolve_speaker_id("asakura", 46), 46)
        self.assertEqual(personas.resolve_speaker_id("asakura", 10), 10)
        self.assertEqual(personas.resolve_speaker_id("minase", 23), 23)

        # 別アバター用の話者IDや未定義IDは当該アバターの標準話者IDへフォールバック
        self.assertEqual(personas.resolve_speaker_id("hinata", 20), 8)
        self.assertEqual(personas.resolve_speaker_id("asakura", 30), 20)
        self.assertEqual(personas.resolve_speaker_id("minase", 9999), 14)

    def test_synthesize_voicevox_uses_speaker_id_cache_and_fallback(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        orig_data_dir = config.DATA_DIR
        config.DATA_DIR = Path(tmpdir.name)
        try:
            with mock.patch.object(
                audio,
                "_request_voicevox_wav",
                side_effect=[b"RIFF-HINATA", b"RIFF-ASAKURA"],
            ) as mock_req:
                f1 = audio.synthesize_voicevox("こんにちは", cache_key="greet", speaker_id=8)
                f2 = audio.synthesize_voicevox("こんにちは", cache_key="greet", speaker_id=30)
                # 同じ話者・キャッシュキーならキャッシュヒットして再リクエストしない
                f1_cached = audio.synthesize_voicevox("こんにちは", cache_key="greet", speaker_id=8)

            self.assertIsNotNone(f1)
            self.assertIsNotNone(f2)
            self.assertNotEqual(f1, f2)
            self.assertEqual(f1, f1_cached)
            self.assertEqual(mock_req.call_count, 2)
            self.assertEqual(mock_req.call_args_list[0].args, ("こんにちは", 8))
            self.assertEqual(mock_req.call_args_list[1].args, ("こんにちは", 30))

            # 指定話者で失敗した場合は config.VOICEVOX_SPEAKER_ID へフォールバックすること
            with mock.patch.object(
                audio,
                "_request_voicevox_wav",
                side_effect=[None, b"RIFF-DEFAULT"],
            ) as mock_fb:
                f_fb = audio.synthesize_voicevox("フォールバック確認", speaker_id=999)
            self.assertIsNotNone(f_fb)
            self.assertEqual(mock_fb.call_count, 2)
            self.assertEqual(mock_fb.call_args_list[0].args, ("フォールバック確認", 999))
            self.assertEqual(mock_fb.call_args_list[1].args, ("フォールバック確認", config.VOICEVOX_SPEAKER_ID))
        finally:
            config.DATA_DIR = orig_data_dir
            tmpdir.cleanup()


class TestIssue17AsyncScribeCoordinator(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        db.init_db()
        project = db.create_project("Issue17検証案件", "テスト社")
        self.meeting = db.create_meeting(
            project_id=project["id"],
            title="非同期書記テスト会議",
            agenda="アジェンダ",
            duration_minutes=30,
            carry_over=False,
        )
        self.meeting_id = self.meeting["meeting"]["id"]
        self.events: list[tuple[str, str, dict]] = []

        async def _fake_broadcast(mid: str, event: str, payload: dict) -> None:
            self.events.append((mid, event, payload))

        self.coordinator = scribe_queue.MeetingScribeCoordinator(broadcast_fn=_fake_broadcast)

    async def asyncTearDown(self) -> None:
        await self.coordinator.wait_for_meeting(self.meeting_id, timeout=2.0)
        config.DATA_DIR = self._orig_data_dir
        self._tmpdir.cleanup()

    async def test_enqueue_returns_immediately_and_updates_board_in_background(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def _slow_scribe(meeting_id, agenda, utterances, current_board, model, use_mock, agenda_state, latest_utterance):
            started.set()
            release.wait(timeout=2.0)
            return {
                "decisions": ["非同期で記録した決定事項"],
                "requests": [],
                "waiting_materials": [],
                "undecided": [],
            }

        u = db.add_utterance(self.meeting_id, "決定事項です", "参加者", "stt")
        with mock.patch.object(agents, "run_scribe", side_effect=_slow_scribe):
            task = self.coordinator.enqueue(
                meeting_id=self.meeting_id,
                utterance=u,
                model=None,
                use_mock=False,
            )
            self.assertFalse(task.done())
            self.assertEqual(self.coordinator.pending_count(self.meeting_id), 1)

            while not started.is_set():
                await asyncio.sleep(0.01)

            # 書記完了前はボードに未反映
            before_board = db.get_meeting_detail(self.meeting_id)["board"]
            self.assertEqual(before_board["decisions"], [])

            release.set()
            done_ok = await self.coordinator.wait_for_meeting(self.meeting_id, timeout=2.0)

        self.assertTrue(done_ok)
        self.assertEqual(self.coordinator.pending_count(self.meeting_id), 0)
        after_board = db.get_meeting_detail(self.meeting_id)["board"]
        self.assertEqual([it["content"] for it in after_board["decisions"]], ["非同期で記録した決定事項"])
        event_names = [ev[1] for ev in self.events]
        self.assertEqual(event_names, ["board.updated"])

    async def test_concurrent_utterances_serialize_scribe_per_meeting(self) -> None:
        concurrency_lock = threading.Lock()
        active_count = 0
        max_active = 0
        call_texts: list[str] = []

        def _serialized_scribe(meeting_id, agenda, utterances, current_board, model, use_mock, agenda_state, latest_utterance):
            nonlocal active_count, max_active
            with concurrency_lock:
                active_count += 1
                max_active = max(max_active, active_count)
            try:
                threading.Event().wait(0.03)
                latest_text = str((latest_utterance or {}).get("text", ""))
                call_texts.append(latest_text)
                existing = [item["content"] for item in current_board.get("decisions", [])]
                return {
                    "decisions": existing + [f"記録:{latest_text}"],
                    "requests": [],
                    "waiting_materials": [],
                    "undecided": [],
                }
            finally:
                with concurrency_lock:
                    active_count -= 1

        u1 = db.add_utterance(self.meeting_id, "発言1", "参加者", "stt")
        u2 = db.add_utterance(self.meeting_id, "発言2", "参加者", "stt")

        with mock.patch.object(agents, "run_scribe", side_effect=_serialized_scribe):
            self.coordinator.enqueue(meeting_id=self.meeting_id, utterance=u1, model=None, use_mock=False)
            self.coordinator.enqueue(meeting_id=self.meeting_id, utterance=u2, model=None, use_mock=False)
            done_ok = await self.coordinator.wait_for_meeting(self.meeting_id, timeout=3.0)

        self.assertTrue(done_ok)
        self.assertEqual(max_active, 1)
        self.assertEqual(call_texts, ["発言1", "発言2"])
        final_board = db.get_meeting_detail(self.meeting_id)["board"]
        self.assertEqual(
            [it["content"] for it in final_board["decisions"]],
            ["記録:発言1", "記録:発言2"],
        )

    async def test_completed_meeting_blocks_delayed_scribe_write(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def _delayed_scribe(meeting_id, agenda, utterances, current_board, model, use_mock, agenda_state, latest_utterance):
            started.set()
            release.wait(timeout=2.0)
            return {
                "decisions": ["完了後に遅れて届いた項目"],
                "requests": [],
                "waiting_materials": [],
                "undecided": [],
            }

        u = db.add_utterance(self.meeting_id, "終了前の発言", "参加者", "stt")
        with mock.patch.object(agents, "run_scribe", side_effect=_delayed_scribe):
            self.coordinator.enqueue(meeting_id=self.meeting_id, utterance=u, model=None, use_mock=False)
            while not started.is_set():
                await asyncio.sleep(0.01)

            db.complete_meeting_summary(self.meeting_id, "# 確定議事録")
            release.set()
            done_ok = await self.coordinator.wait_for_meeting(self.meeting_id, timeout=2.0)

        self.assertTrue(done_ok)
        final_board = db.get_meeting_detail(self.meeting_id)["board"]
        self.assertEqual(final_board["decisions"], [])
        self.assertEqual(self.events, [])

    async def test_wait_for_meeting_flushes_pending_scribe_before_summarize(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def _scribe_with_delay(meeting_id, agenda, utterances, current_board, model, use_mock, agenda_state, latest_utterance):
            started.set()
            release.wait(timeout=2.0)
            return {
                "decisions": ["締め直前に反映される決定事項"],
                "requests": [],
                "waiting_materials": [],
                "undecided": [],
            }

        u = db.add_utterance(self.meeting_id, "最後の決定", "参加者", "stt")
        with mock.patch.object(agents, "run_scribe", side_effect=_scribe_with_delay):
            self.coordinator.enqueue(meeting_id=self.meeting_id, utterance=u, model=None, use_mock=False)
            while not started.is_set():
                await asyncio.sleep(0.01)

            timer = threading.Timer(0.03, release.set)
            timer.start()
            try:
                done_ok = await self.coordinator.wait_for_meeting(self.meeting_id, timeout=2.0)
            finally:
                timer.cancel()

        self.assertTrue(done_ok)
        detail = db.get_meeting_detail(self.meeting_id)
        self.assertEqual(
            [it["content"] for it in detail["board"]["decisions"]],
            ["締め直前に反映される決定事項"],
        )

    async def test_scribe_error_is_isolated_and_does_not_block_subsequent_utterances(self) -> None:
        def _flaky_scribe(meeting_id, agenda, utterances, current_board, model, use_mock, agenda_state, latest_utterance):
            latest_text = str((latest_utterance or {}).get("text", ""))
            if latest_text == "失敗する発言":
                raise RuntimeError("ollama timeout")
            return {
                "decisions": ["正常に回復した決定事項"],
                "requests": [],
                "waiting_materials": [],
                "undecided": [],
            }

        u1 = db.add_utterance(self.meeting_id, "失敗する発言", "参加者", "stt")
        u2 = db.add_utterance(self.meeting_id, "成功する発言", "参加者", "stt")

        with mock.patch.object(agents, "run_scribe", side_effect=_flaky_scribe):
            self.coordinator.enqueue(meeting_id=self.meeting_id, utterance=u1, model=None, use_mock=False)
            self.coordinator.enqueue(meeting_id=self.meeting_id, utterance=u2, model=None, use_mock=False)
            done_ok = await self.coordinator.wait_for_meeting(self.meeting_id, timeout=2.0)

        self.assertTrue(done_ok)
        final_board = db.get_meeting_detail(self.meeting_id)["board"]
        self.assertEqual([it["content"] for it in final_board["decisions"]], ["正常に回復した決定事項"])
        self.assertEqual([ev[1] for ev in self.events], ["scribe.error", "board.updated"])
        self.assertIn("ollama timeout", self.events[0][2]["message"])


class TestIssue28ChronologicalScribeContext(unittest.TestCase):
    def test_delayed_scribe_ignores_subsequent_utterances_for_demonstrative_context(self) -> None:
        board = _board_dict(
            undecided=["料金プランの確定", "ロゴ案の方向性"],
        )
        # 発言1: 料金プランの言及 / 発言2: 指示語で決定 / 発言3: 後続の別話題（ロゴ案）
        utterances = [
            {"id": "u1", "seq_no": 1, "speaker": "参加者", "text": "料金プランについて整理したいです"},
            {"id": "u2", "seq_no": 2, "speaker": "参加者", "text": "それで決定しましょう"},
            {"id": "u3", "seq_no": 3, "speaker": "参加者", "text": "あとロゴ案の方向性も検討します"},
        ]

        captured_contexts: list[str] = []

        def _fake_ollama(meeting_id, role, messages, model_override=None, max_retries=2, **kwargs):
            captured_contexts.append(messages[1]["content"])
            # モデルが誤って後続のロゴ案(B2)まで決定移動を返しても、後続文脈が除外されているため B2 は拒否され B1 のみ許可される
            return (
                {
                    "add": [],
                    "move": [
                        {"id": "B1", "to_category": "decisions"},
                        {"id": "B2", "to_category": "decisions"},
                    ],
                    "update": [],
                    "remove": [],
                },
                "mock-llm",
            )

        with mock.patch.object(agents, "_call_ollama_json_with_retry", side_effect=_fake_ollama):
            result = agents.run_scribe(
                meeting_id="m-28",
                agenda="テスト",
                utterances=utterances,
                current_board=board,
                use_mock=False,
                latest_utterance=utterances[1],  # 発言2(seq_no=2)を遅延処理
            )

        # 後続の発言3は直前文脈に含まれないこと
        self.assertEqual(len(captured_contexts), 1)
        self.assertIn("料金プランについて整理したいです", captured_contexts[0])
        self.assertNotIn("あとロゴ案の方向性も検討します", captured_contexts[0])

        # 直前の発言1に対応する「料金プランの確定」のみ決定へ移り、「ロゴ案の方向性」は未決定に残ること
        self.assertEqual(result["decisions"], ["料金プランの確定"])
        self.assertEqual(result["undecided"], ["ロゴ案の方向性"])

        md = agents.build_markdown(
            title="時系列検証会議",
            agenda="テスト",
            board=result,
            next_actions=[],
            utterances=utterances,
        )
        self.assertIn("## 決定事項\n- 料金プランの確定", md)
        self.assertIn("## 未決定事項・要確認（次回引き継ぎ対象）\n- ロゴ案の方向性", md)


class TestIssue27VoiceTurnScribeConcurrency(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        db.init_db()
        project = db.create_project("Issue27検証案件", "テスト社")
        self.meeting = db.create_meeting(
            project_id=project["id"],
            title="ボード競合防止テスト会議",
            agenda="1. 確認",
            duration_minutes=30,
            carry_over=False,
        )
        self.meeting_id = self.meeting["meeting"]["id"]
        self.coordinator = scribe_queue.MeetingScribeCoordinator()

    async def asyncTearDown(self) -> None:
        await self.coordinator.wait_for_meeting(self.meeting_id, timeout=2.0)
        config.DATA_DIR = self._orig_data_dir
        self._tmpdir.cleanup()

    async def test_voice_turn_defer_scribe_and_async_scribe_preserve_both_decisions(self) -> None:
        u1 = db.add_utterance(self.meeting_id, "ドメインはexample.jpで決定しました", "参加者", "stt")
        u2 = db.add_utterance(self.meeting_id, "日向さん、ロゴは青で決定しました", "音声対話", "stt")

        detail_snapshot = db.get_meeting_detail(self.meeting_id)

        # 音声対話の run_voice_turn(defer_scribe=True) は呼び出し時の古いボードスナップショットを受け取る
        voice_turn = agents.run_voice_turn(
            meeting_id=self.meeting_id,
            user_text=u2["text"],
            agenda=detail_snapshot["meeting"]["agenda"],
            utterances=detail_snapshot["utterances"],
            current_board=detail_snapshot["board"],
            use_mock=True,
            agenda_state=detail_snapshot["agenda_state"],
            facilitator_id="hinata",
            defer_scribe=True,
        )
        self.assertEqual(voice_turn["action"], "record_and_reply")

        # 先に別発言 u1 の非同期書記が完了して未ロック決定事項を保存したケース
        self.coordinator.enqueue(meeting_id=self.meeting_id, utterance=u1, model=None, use_mock=True)
        await self.coordinator.wait_for_meeting(self.meeting_id, timeout=2.0)

        # その後、音声対話側がロック内で最新ボードを読み戻して u2 の書記を適用しても u1 の決定事項が消えないこと
        async with self.coordinator.get_lock(self.meeting_id):
            fresh = db.get_meeting_detail(self.meeting_id)
            updated_plain = agents.run_scribe(
                meeting_id=self.meeting_id,
                agenda=fresh["meeting"]["agenda"],
                utterances=fresh["utterances"],
                current_board=fresh["board"],
                use_mock=True,
                agenda_state=fresh["agenda_state"],
                latest_utterance=u2,
            )
            saved_board = db.sync_board_from_scribe(self.meeting_id, updated_plain)

        decisions = [it["content"] for it in saved_board["decisions"]]
        self.assertIn("ドメインはexample.jpで決定しました", decisions)
        self.assertIn("日向さん、ロゴは青で決定しました", decisions)

        md = agents.build_markdown(
            title=fresh["meeting"]["title"],
            agenda=fresh["meeting"]["agenda"],
            board={cat: [it["content"] for it in saved_board[cat]] for cat in db.CATEGORIES},
            next_actions=[],
            utterances=fresh["utterances"],
        )
        self.assertIn("ドメインはexample.jpで決定しました", md)
        self.assertIn("日向さん、ロゴは青で決定しました", md)


class TestIssue26SummarizeBlocksOnPendingOrFailedScribe(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        db.init_db()
        project = db.create_project("Issue26検証案件", "テスト社")
        self.meeting = db.create_meeting(
            project_id=project["id"],
            title="締め前書記待機テスト",
            agenda="",
            duration_minutes=30,
            carry_over=False,
            agenda_items=[{"title": "議題1", "allocated_minutes": 10, "goal": "決定"}],
        )
        self.meeting_id = self.meeting["meeting"]["id"]
        db.start_agenda(self.meeting_id)
        self.coordinator = scribe_queue.MeetingScribeCoordinator()

    async def asyncTearDown(self) -> None:
        config.DATA_DIR = self._orig_data_dir
        self._tmpdir.cleanup()

    async def test_ensure_ready_blocks_on_timeout_and_succeeds_after_completion(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def _slow_scribe(meeting_id, agenda, utterances, current_board, model, use_mock, agenda_state, latest_utterance):
            started.set()
            release.wait(timeout=3.0)
            return {
                "decisions": ["最後に確定した重要事項"],
                "requests": [],
                "waiting_materials": [],
                "undecided": [],
            }

        u = db.add_utterance(self.meeting_id, "最後に重要事項を決定しました", "参加者", "stt")
        with mock.patch.object(agents, "run_scribe", side_effect=_slow_scribe):
            self.coordinator.enqueue(meeting_id=self.meeting_id, utterance=u, model=None, use_mock=False)
            while not started.is_set():
                await asyncio.sleep(0.01)

            with self.assertRaises(scribe_queue.ScribeNotReadyError) as ctx:
                await self.coordinator.ensure_ready_for_summarize(self.meeting_id, timeout=0.05)
            self.assertEqual(ctx.exception.reason, "timeout")

            # 確定前状態が維持されていること
            mid_detail = db.get_meeting_detail(self.meeting_id)
            self.assertEqual(mid_detail["meeting"]["status"], "active")
            self.assertEqual(mid_detail["agenda_state"]["current_item"]["status"], "in_progress")

            release.set()
            await self.coordinator.ensure_ready_for_summarize(self.meeting_id, timeout=2.0)

        ready_detail = db.get_meeting_detail(self.meeting_id)
        self.assertEqual(
            [it["content"] for it in ready_detail["board"]["decisions"]],
            ["最後に確定した重要事項"],
        )

    async def test_ensure_ready_blocks_when_scribe_continues_failing(self) -> None:
        u = db.add_utterance(self.meeting_id, "大事な決定事項です", "参加者", "stt")
        with mock.patch.object(agents, "run_scribe", side_effect=RuntimeError("ollama down")):
            self.coordinator.enqueue(meeting_id=self.meeting_id, utterance=u, model=None, use_mock=False)
            await self.coordinator.wait_for_meeting(self.meeting_id, timeout=2.0)

            with self.assertRaises(scribe_queue.ScribeNotReadyError) as ctx:
                await self.coordinator.ensure_ready_for_summarize(self.meeting_id, timeout=1.0)
            self.assertEqual(ctx.exception.reason, "failed")
            self.assertGreaterEqual(ctx.exception.failed_count, 1)


class TestIssue23ForegroundPriorityAndDebounce(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        db.init_db()
        project = db.create_project("Issue23検証案件", "テスト社")
        self.meeting = db.create_meeting(
            project_id=project["id"],
            title="優先制御テスト会議",
            agenda="テスト",
            duration_minutes=30,
            carry_over=False,
        )
        self.meeting_id = self.meeting["meeting"]["id"]
        self.coordinator = scribe_queue.MeetingScribeCoordinator(debounce_seconds=5.0)

    async def asyncTearDown(self) -> None:
        await self.coordinator.wait_for_meeting(self.meeting_id, timeout=2.0)
        config.DATA_DIR = self._orig_data_dir
        self._tmpdir.cleanup()

    async def test_foreground_priority_delays_background_scribe_and_wait_flushes_debounce(self) -> None:
        scribe_called = threading.Event()

        def _fast_scribe(meeting_id, agenda, utterances, current_board, model, use_mock, agenda_state, latest_utterance):
            scribe_called.set()
            return {
                "decisions": ["優先制御後の記録"],
                "requests": [],
                "waiting_materials": [],
                "undecided": [],
            }

        u_skip = db.add_utterance(self.meeting_id, "こんにちは", "参加者", "stt")
        u_real = db.add_utterance(self.meeting_id, "仕様をA案で決定します", "参加者", "stt")

        with mock.patch.object(agents, "run_scribe", side_effect=_fast_scribe) as mock_scribe:
            async with self.coordinator.foreground_priority():
                skip_task = self.coordinator.enqueue(meeting_id=self.meeting_id, utterance=u_skip, model=None, use_mock=False)
                await skip_task
                self.coordinator.enqueue(meeting_id=self.meeting_id, utterance=u_real, model=None, use_mock=False)
                # 5秒デバウンスを即フラッシュしても、表の foreground_priority 解放までは書記が開始しない
                done_while_fg = await self.coordinator.wait_for_meeting(self.meeting_id, timeout=0.05)
                self.assertFalse(done_while_fg)
                self.assertFalse(scribe_called.is_set())

            done_after_fg = await self.coordinator.wait_for_meeting(self.meeting_id, timeout=2.0)
            self.assertTrue(done_after_fg)
            self.assertTrue(scribe_called.is_set())
            self.assertEqual(mock_scribe.call_count, 1)


class TestIssue25FollowupReplyAddressing(unittest.TestCase):
    def test_expect_reply_accepts_followup_without_name(self) -> None:
        addressed_off, _ = personas.is_addressed_to_facilitator(
            "はい、5分延長してください", "hinata", "name_only", expect_reply=False
        )
        self.assertFalse(addressed_off)

        addressed_on, reason = personas.is_addressed_to_facilitator(
            "はい、5分延長してください", "hinata", "name_only", expect_reply=True
        )
        self.assertTrue(addressed_on)
        self.assertEqual(reason, "followup_reply")

        addressed_next, reason_next = personas.is_addressed_to_facilitator(
            "次の議題へお願いします", "hinata", "name_only", expect_reply=True
        )
        self.assertTrue(addressed_next)
        self.assertEqual(reason_next, "followup_reply")

        # 返答ではない通常の雑談は expect_reply=True でも誤って呼びかけにしない
        addressed_chat, _ = personas.is_addressed_to_facilitator(
            "ドローンの導入を考えています", "hinata", "name_only", expect_reply=True
        )
        self.assertFalse(addressed_chat)


class TestIssue32SyncScribeSummarizeGuard(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        db.init_db()
        project = db.create_project("Issue32検証案件", "テスト社")
        self.meeting = db.create_meeting(
            project_id=project["id"],
            title="同期書記と締め競合テスト会議",
            agenda="公開日決定",
            duration_minutes=30,
            carry_over=False,
        )
        self.meeting_id = self.meeting["meeting"]["id"]
        self.events: list[tuple[str, str, dict]] = []

        async def _fake_broadcast(mid: str, event: str, payload: dict) -> None:
            self.events.append((mid, event, payload))

        self.coordinator = scribe_queue.MeetingScribeCoordinator(broadcast_fn=_fake_broadcast)

    async def asyncTearDown(self) -> None:
        await self.coordinator.wait_for_meeting(self.meeting_id, timeout=2.0)
        config.DATA_DIR = self._orig_data_dir
        self._tmpdir.cleanup()

    async def test_sync_scribe_blocks_summarize_on_timeout_and_reflects_in_board_and_markdown_after_completion(
        self,
    ) -> None:
        started = threading.Event()
        release = threading.Event()
        orig_run_scribe = agents.run_scribe

        def _held_mock_scribe(
            meeting_id,
            agenda,
            utterances,
            current_board,
            model,
            use_mock,
            agenda_state,
            latest_utterance,
        ):
            started.set()
            release.wait(timeout=3.0)
            return orig_run_scribe(
                meeting_id,
                agenda,
                utterances,
                current_board,
                model,
                True,
                agenda_state,
                latest_utterance,
            )

        u = db.add_utterance(self.meeting_id, "公開日は六月三日に決定", "参加者", "manual")
        with mock.patch.object(agents, "run_scribe", side_effect=_held_mock_scribe):
            sync_task = asyncio.create_task(
                self.coordinator.run_sync_scribe(
                    meeting_id=self.meeting_id,
                    utterance=u,
                    model=None,
                    use_mock=True,
                )
            )
            while not started.is_set():
                await asyncio.sleep(0.01)

            self.assertEqual(self.coordinator.pending_count(self.meeting_id), 1)
            with self.assertRaises(scribe_queue.ScribeNotReadyError) as ctx:
                await self.coordinator.ensure_ready_for_summarize(self.meeting_id, timeout=0.05)
            self.assertEqual(ctx.exception.reason, "timeout")
            self.assertEqual(ctx.exception.pending_count, 1)

            # タイムアウト時は進行中のまま維持されること
            mid_detail = db.get_meeting_detail(self.meeting_id)
            self.assertEqual(mid_detail["meeting"]["status"], "active")

            # 締め待機と解放を重ねたとき、書記反映後に待機が完了すること
            ready_task = asyncio.create_task(
                self.coordinator.ensure_ready_for_summarize(self.meeting_id, timeout=5.0)
            )
            await asyncio.sleep(0.02)
            self.assertFalse(ready_task.done())

            release.set()
            await sync_task
            await ready_task

        detail_after_ready = db.get_meeting_detail(self.meeting_id)
        preview_agenda_state, snapshot_dt = db.preview_finalized_agenda_state(self.meeting_id)
        sum_res = agents.run_summarizer(
            self.meeting_id,
            detail_after_ready["meeting"]["title"],
            detail_after_ready["meeting"]["agenda"],
            detail_after_ready["utterances"],
            detail_after_ready["board"],
            None,
            True,
            preview_agenda_state,
            "hinata",
        )
        db.complete_meeting_summary(
            self.meeting_id,
            sum_res["markdown_report"],
            completed_at=snapshot_dt,
        )

        final_detail = db.get_meeting_detail(self.meeting_id)
        self.assertEqual(final_detail["meeting"]["status"], "completed")
        self.assertEqual(
            [it["content"] for it in final_detail["board"]["decisions"]],
            ["公開日は六月三日に決定"],
        )
        decisions_section = (
            final_detail["meeting"]["summary_markdown"]
            .split("## 決定事項", 1)[1]
            .split("## ", 1)[0]
        )
        self.assertIn("公開日は六月三日に決定", decisions_section)

    async def test_completed_meeting_ignores_delayed_sync_scribe_board_update(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def _held_scribe(
            meeting_id,
            agenda,
            utterances,
            current_board,
            model,
            use_mock,
            agenda_state,
            latest_utterance,
        ):
            started.set()
            release.wait(timeout=3.0)
            return {
                "decisions": ["完了後に上書きしてはならない決定事項"],
                "requests": [],
                "waiting_materials": [],
                "undecided": [],
            }

        u = db.add_utterance(self.meeting_id, "公開日は六月三日に決定", "参加者", "manual")
        with mock.patch.object(agents, "run_scribe", side_effect=_held_scribe):
            sync_task = asyncio.create_task(
                self.coordinator.run_sync_scribe(
                    meeting_id=self.meeting_id,
                    utterance=u,
                    model=None,
                    use_mock=False,
                )
            )
            while not started.is_set():
                await asyncio.sleep(0.01)

            db.complete_meeting_summary(self.meeting_id, "# 確定済み議事録\n")
            self.events.clear()
            release.set()
            await sync_task

        final_detail = db.get_meeting_detail(self.meeting_id)
        self.assertEqual(final_detail["meeting"]["status"], "completed")
        self.assertEqual(final_detail["board"]["decisions"], [])
        board_updated_events = [ev for ev in self.events if ev[1] == "board.updated"]
        self.assertEqual(board_updated_events, [])

    async def test_sync_scribe_failure_is_tracked_and_retried_by_ensure_ready(self) -> None:
        u = db.add_utterance(self.meeting_id, "公開日は六月三日に決定", "参加者", "manual")
        with mock.patch.object(agents, "run_scribe", side_effect=RuntimeError("ollama down")):
            with self.assertRaises(RuntimeError):
                await self.coordinator.run_sync_scribe(
                    meeting_id=self.meeting_id,
                    utterance=u,
                    model=None,
                    use_mock=True,
                )
        self.assertEqual(self.coordinator.failed_count(self.meeting_id), 1)

        await self.coordinator.ensure_ready_for_summarize(self.meeting_id, timeout=2.0)
        self.assertEqual(self.coordinator.failed_count(self.meeting_id), 0)
        detail = db.get_meeting_detail(self.meeting_id)
        self.assertEqual(
            [it["content"] for it in detail["board"]["decisions"]],
            ["公開日は六月三日に決定"],
        )


class TestIssue34RejectInputDuringSummarize(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        db.init_db()
        project = db.create_project("Issue34検証案件", "テスト社")
        self.meeting = db.create_meeting(
            project_id=project["id"],
            title="締め中入力拒否テスト会議",
            agenda="確定中ガード",
            duration_minutes=30,
            carry_over=False,
        )
        self.meeting_id = self.meeting["meeting"]["id"]
        self.coordinator = scribe_queue.MeetingScribeCoordinator()

    async def asyncTearDown(self) -> None:
        await self.coordinator.wait_for_meeting(self.meeting_id, timeout=2.0)
        config.DATA_DIR = self._orig_data_dir
        self._tmpdir.cleanup()

    async def test_summarizing_context_tracks_state_rejects_duplicate_and_always_resets(self) -> None:
        self.assertFalse(self.coordinator.is_summarizing(self.meeting_id))

        async with self.coordinator.summarizing(self.meeting_id):
            self.assertTrue(self.coordinator.is_summarizing(self.meeting_id))
            with self.assertRaises(scribe_queue.MeetingSummarizingError):
                async with self.coordinator.summarizing(self.meeting_id):
                    pass
            # 重複が拒否された後も外側の締め中状態は維持されること
            self.assertTrue(self.coordinator.is_summarizing(self.meeting_id))

        self.assertFalse(self.coordinator.is_summarizing(self.meeting_id))

        # 例外終了時も finally で必ず解除されること
        with self.assertRaises(RuntimeError):
            async with self.coordinator.summarizing(self.meeting_id):
                self.assertTrue(self.coordinator.is_summarizing(self.meeting_id))
                raise RuntimeError("summarizer failed")

        self.assertFalse(self.coordinator.is_summarizing(self.meeting_id))

    async def test_prior_sync_scribe_still_waits_and_completes_while_summarizing_active(self) -> None:
        started = threading.Event()
        release = threading.Event()
        orig_run_scribe = agents.run_scribe

        def _held_mock_scribe(
            meeting_id,
            agenda,
            utterances,
            current_board,
            model,
            use_mock,
            agenda_state,
            latest_utterance,
        ):
            started.set()
            release.wait(timeout=3.0)
            return orig_run_scribe(
                meeting_id,
                agenda,
                utterances,
                current_board,
                model,
                True,
                agenda_state,
                latest_utterance,
            )

        u = db.add_utterance(self.meeting_id, "公開日は六月三日に決定", "参加者", "manual")
        with mock.patch.object(agents, "run_scribe", side_effect=_held_mock_scribe):
            sync_task = asyncio.create_task(
                self.coordinator.run_sync_scribe(
                    meeting_id=self.meeting_id,
                    utterance=u,
                    model=None,
                    use_mock=True,
                )
            )
            while not started.is_set():
                await asyncio.sleep(0.01)

            async def _wait_in_summarize() -> None:
                async with self.coordinator.summarizing(self.meeting_id):
                    self.assertTrue(self.coordinator.is_summarizing(self.meeting_id))
                    await self.coordinator.ensure_ready_for_summarize(self.meeting_id, timeout=5.0)

            wait_task = asyncio.create_task(_wait_in_summarize())
            await asyncio.sleep(0.02)
            self.assertFalse(wait_task.done())
            self.assertTrue(self.coordinator.is_summarizing(self.meeting_id))

            release.set()
            await sync_task
            await wait_task

        self.assertFalse(self.coordinator.is_summarizing(self.meeting_id))
        detail = db.get_meeting_detail(self.meeting_id)
        self.assertEqual(
            [it["content"] for it in detail["board"]["decisions"]],
            ["公開日は六月三日に決定"],
        )


class TestIssue36AudioEnqueueBeforeBroadcast(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        db.init_db()
        project = db.create_project("Issue36検証案件", "テスト社")
        self.meeting = db.create_meeting(
            project_id=project["id"],
            title="音声保存とキュー登録競合テスト会議",
            agenda="音声保存後締め検証",
            duration_minutes=30,
            carry_over=False,
        )
        self.meeting_id = self.meeting["meeting"]["id"]
        self.coordinator = scribe_queue.MeetingScribeCoordinator()

    async def asyncTearDown(self) -> None:
        await self.coordinator.wait_for_meeting(self.meeting_id, timeout=2.0)
        config.DATA_DIR = self._orig_data_dir
        self._tmpdir.cleanup()

    async def test_pending_token_blocks_summarize_until_released_and_resets_count(self) -> None:
        token = self.coordinator.begin_pending_scribe(self.meeting_id)
        self.assertEqual(self.coordinator.pending_count(self.meeting_id), 1)

        with self.assertRaises(scribe_queue.ScribeNotReadyError) as ctx:
            await self.coordinator.ensure_ready_for_summarize(self.meeting_id, timeout=0.05)
        self.assertEqual(ctx.exception.reason, "timeout")
        self.assertEqual(ctx.exception.pending_count, 1)

        wait_task = asyncio.create_task(
            self.coordinator.ensure_ready_for_summarize(self.meeting_id, timeout=2.0)
        )
        await asyncio.sleep(0.02)
        self.assertFalse(wait_task.done())

        self.coordinator.end_pending_scribe(self.meeting_id, token)
        await wait_task
        self.assertEqual(self.coordinator.pending_count(self.meeting_id), 0)

    async def test_enqueued_audio_utterance_waits_for_scribe_and_appears_in_board_and_markdown(self) -> None:
        started = threading.Event()
        release = threading.Event()
        orig_run_scribe = agents.run_scribe

        def _held_mock_scribe(
            meeting_id,
            agenda,
            utterances,
            current_board,
            model,
            use_mock,
            agenda_state,
            latest_utterance,
        ):
            started.set()
            release.wait(timeout=3.0)
            return orig_run_scribe(
                meeting_id,
                agenda,
                utterances,
                current_board,
                model,
                True,
                agenda_state,
                latest_utterance,
            )

        utterance = db.add_utterance(
            self.meeting_id,
            text="公開日は六月三日に決定",
            speaker="参加者",
            source="stt",
        )
        with mock.patch.object(agents, "run_scribe", side_effect=_held_mock_scribe):
            self.coordinator.enqueue(
                meeting_id=self.meeting_id,
                utterance=utterance,
                model=None,
                use_mock=True,
            )
            while not started.is_set():
                await asyncio.sleep(0.01)

            with self.assertRaises(scribe_queue.ScribeNotReadyError) as ctx:
                await self.coordinator.ensure_ready_for_summarize(self.meeting_id, timeout=0.05)
            self.assertEqual(ctx.exception.reason, "timeout")
            self.assertEqual(db.get_meeting_detail(self.meeting_id)["meeting"]["status"], "active")

            release.set()
            await self.coordinator.ensure_ready_for_summarize(self.meeting_id, timeout=2.0)

        ready_detail = db.get_meeting_detail(self.meeting_id)
        preview_agenda_state, snapshot_dt = db.preview_finalized_agenda_state(self.meeting_id)
        sum_res = agents.run_summarizer(
            self.meeting_id,
            ready_detail["meeting"]["title"],
            ready_detail["meeting"]["agenda"],
            ready_detail["utterances"],
            ready_detail["board"],
            None,
            True,
            preview_agenda_state,
            "hinata",
        )
        db.complete_meeting_summary(
            self.meeting_id,
            sum_res["markdown_report"],
            completed_at=snapshot_dt,
        )

        final_detail = db.get_meeting_detail(self.meeting_id)
        self.assertEqual(final_detail["meeting"]["status"], "completed")
        self.assertEqual(
            [it["content"] for it in final_detail["board"]["decisions"]],
            ["公開日は六月三日に決定"],
        )
        decisions_section = (
            final_detail["meeting"]["summary_markdown"]
            .split("## 決定事項", 1)[1]
            .split("## ", 1)[0]
        )
        self.assertIn("公開日は六月三日に決定", decisions_section)


class TestActiveMeetingDiscardAndCompletedHistory(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        db.init_db()
        self.project = db.create_project("未完了破棄検証案件", "テスト社")
        self.coordinator = scribe_queue.MeetingScribeCoordinator()

    async def asyncTearDown(self) -> None:
        config.DATA_DIR = self._orig_data_dir
        self._tmpdir.cleanup()

    async def test_delete_active_meeting_cascades_and_blocks_completed_meeting(self) -> None:
        completed_meeting = db.create_meeting(
            project_id=self.project["id"],
            title="確定済み会議",
            agenda="議題1",
            duration_minutes=30,
            carry_over=False,
        )
        completed_id = completed_meeting["meeting"]["id"]
        db.upsert_manual_board_item(
            meeting_id=completed_id,
            category="undecided",
            content="確定済みの持ち越し課題",
            is_locked=True,
        )
        db.complete_meeting_summary(completed_id, "# 確定議事録\n")

        active_meeting = db.create_meeting(
            project_id=self.project["id"],
            title="途中破棄対象会議",
            agenda="1. 確認",
            duration_minutes=30,
            carry_over=False,
            agenda_items=[{"title": "確認", "allocated_minutes": 10, "goal": "合意"}],
        )
        active_id = active_meeting["meeting"]["id"]
        u = db.add_utterance(active_id, "テスト発言", "参加者", "manual")
        db.upsert_manual_board_item(
            meeting_id=active_id,
            category="undecided",
            content="未完了会議の一時項目",
            is_locked=True,
        )

        # list_meetings(status="completed") は完了済みのみ返す
        completed_list = db.list_meetings(status="completed")
        self.assertEqual([m["id"] for m in completed_list], [completed_id])

        # 新規会議作成の carry_over は未完了会議を無視し、最新の完了済み会議から引き継ぐ
        next_meeting = db.create_meeting(
            project_id=self.project["id"],
            title="次回打ち合わせ",
            agenda="",
            duration_minutes=30,
            carry_over=True,
        )
        next_id = next_meeting["meeting"]["id"]
        next_detail = db.get_meeting_detail(next_id)
        self.assertEqual(
            [it["content"] for it in next_detail["board"]["undecided"]],
            ["確定済みの持ち越し課題"],
        )

        # discard_meeting ＋ delete_active_meeting で進行中会議とその関連データが削除される
        self.coordinator._failed_items[active_id].append(
            scribe_queue._QueuedScribeItem(utterance=u, model=None, use_mock=True)
        )
        self.coordinator._last_errors[active_id] = "dummy error"
        self.coordinator.discard_meeting(active_id)
        self.assertEqual(self.coordinator.failed_count(active_id), 0)

        self.assertTrue(db.delete_active_meeting(active_id))
        with self.assertRaises(KeyError):
            db.get_meeting_detail(active_id)
        with self.assertRaises(KeyError):
            db.delete_active_meeting(active_id)

        # 完了済み会議は削除できない
        with self.assertRaises(ValueError):
            db.delete_active_meeting(completed_id)


class TestIssue40BoardConcurrency(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        db.init_db()
        project = db.create_project("Issue40検証案件", "テスト社")
        self.meeting = db.create_meeting(
            project_id=project["id"],
            title="ボード競合防止テスト会議",
            agenda="同時編集の安全性確認",
            duration_minutes=30,
            carry_over=False,
        )
        self.meeting_id = self.meeting["meeting"]["id"]
        self.coordinator = scribe_queue.MeetingScribeCoordinator()

    async def asyncTearDown(self) -> None:
        await self.coordinator.wait_for_meeting(self.meeting_id, timeout=2.0)
        config.DATA_DIR = self._orig_data_dir
        self._tmpdir.cleanup()

    async def test_sync_board_from_scribe_rejects_stale_version_and_prevents_resurrection(self) -> None:
        db.sync_board_from_scribe(
            self.meeting_id,
            {"decisions": ["手動削除予定の決定"], "requests": [], "waiting_materials": [], "undecided": []},
        )
        detail = db.get_meeting_detail(self.meeting_id)
        stale_version = int(detail["meeting"]["board_version"])
        target_id = detail["board"]["decisions"][0]["id"]

        db.delete_board_item(self.meeting_id, target_id, expected_version=1)

        with self.assertRaises(db.BoardVersionConflictError):
            db.sync_board_from_scribe(
                self.meeting_id,
                {"decisions": ["手動削除予定の決定"], "requests": [], "waiting_materials": [], "undecided": []},
                expected_version=stale_version,
            )

        after = db.get_meeting_detail(self.meeting_id)
        self.assertEqual(after["board"]["decisions"], [])

    async def test_async_scribe_preserves_manual_delete_edit_and_lock_while_applying_new_decisions(self) -> None:
        db.sync_board_from_scribe(
            self.meeting_id,
            {
                "decisions": ["削除対象項目", "修正対象項目"],
                "requests": [],
                "waiting_materials": [],
                "undecided": ["保護対象未決項目"],
            },
        )
        initial = db.get_meeting_detail(self.meeting_id)
        delete_id = next(it["id"] for it in initial["board"]["decisions"] if it["content"] == "削除対象項目")
        edit_id = next(it["id"] for it in initial["board"]["decisions"] if it["content"] == "修正対象項目")
        lock_id = initial["board"]["undecided"][0]["id"]

        u = db.add_utterance(self.meeting_id, "リリース日は7月1日に決定しました", "参加者", "stt")
        started = threading.Event()
        release = threading.Event()

        def _fake_run_scribe(
            meeting_id,
            agenda,
            utterances,
            current_board,
            model,
            use_mock,
            agenda_state,
            latest_utterance,
        ):
            started.set()
            release.wait(timeout=3.0)
            # 推論前に取得したボードを基準に、保護対象未決項目を決定へ移し新規決定も追加した提案を返す
            return {
                "decisions": ["削除対象項目", "修正対象項目", "保護対象未決項目", "リリース日は7月1日に決定"],
                "requests": [],
                "waiting_materials": [],
                "undecided": [],
            }

        with mock.patch.object(agents, "run_scribe", side_effect=_fake_run_scribe):
            self.coordinator.enqueue(
                meeting_id=self.meeting_id,
                utterance=u,
                model=None,
                use_mock=False,
            )
            while not started.is_set():
                await asyncio.sleep(0.01)

            # 書記推論中に手動で削除・修正・保護を実行する
            db.delete_board_item(self.meeting_id, delete_id, expected_version=1)
            db.upsert_manual_board_item(
                self.meeting_id,
                category="decisions",
                content="手動で修正済みの項目",
                item_id=edit_id,
                is_locked=True,
                expected_version=1,
            )
            db.upsert_manual_board_item(
                self.meeting_id,
                category="undecided",
                content="保護対象未決項目",
                item_id=lock_id,
                is_locked=True,
                expected_version=1,
            )

            release.set()
            done = await self.coordinator.wait_for_meeting(self.meeting_id, timeout=3.0)
            self.assertTrue(done)

        final_detail = db.get_meeting_detail(self.meeting_id)
        final_decisions = [it["content"] for it in final_detail["board"]["decisions"]]
        final_undecided = [it["content"] for it in final_detail["board"]["undecided"]]

        self.assertEqual(final_decisions, ["手動で修正済みの項目", "リリース日は7月1日に決定"])
        self.assertNotIn("削除対象項目", final_decisions)
        self.assertNotIn("修正対象項目", final_decisions)
        self.assertEqual(final_undecided, ["保護対象未決項目"])
        self.assertTrue(final_detail["board"]["undecided"][0]["is_locked"])

    async def test_sync_scribe_preserves_manual_delete_and_applies_new_decision(self) -> None:
        db.sync_board_from_scribe(
            self.meeting_id,
            {"decisions": ["削除予定項目"], "requests": [], "waiting_materials": [], "undecided": []},
        )
        delete_id = db.get_meeting_detail(self.meeting_id)["board"]["decisions"][0]["id"]
        u = db.add_utterance(self.meeting_id, "ロゴ色は緑に決定しました", "音声対話", "stt")

        started = threading.Event()
        release = threading.Event()

        def _fake_sync_scribe(
            meeting_id,
            agenda,
            utterances,
            current_board,
            model,
            use_mock,
            agenda_state,
            latest_utterance,
        ):
            started.set()
            release.wait(timeout=3.0)
            return {
                "decisions": ["削除予定項目", "ロゴ色は緑に決定"],
                "requests": [],
                "waiting_materials": [],
                "undecided": [],
            }

        with mock.patch.object(agents, "run_scribe", side_effect=_fake_sync_scribe):
            task = asyncio.create_task(
                self.coordinator.run_sync_scribe(
                    meeting_id=self.meeting_id,
                    utterance=u,
                    model=None,
                    use_mock=False,
                    broadcast_board=False,
                )
            )
            while not started.is_set():
                await asyncio.sleep(0.01)

            db.delete_board_item(self.meeting_id, delete_id, expected_version=1)
            release.set()
            updated = await task

        self.assertEqual([it["content"] for it in updated["decisions"]], ["ロゴ色は緑に決定"])

    async def test_update_during_inference_respects_manual_delete_edit_and_lock_in_async_and_sync(
        self,
    ) -> None:
        """#40 再検証指摘：書記がupdateで文言変更を返しても、推論中の削除・修正・保護を維持し新規追加のみ反映する。"""
        project_id = self.meeting["meeting"]["project_id"]

        for mode in ("async", "sync"):
            for manual_action in ("delete", "edit_and_lock", "lock_only"):
                with self.subTest(mode=mode, manual_action=manual_action):
                    created = db.create_meeting(
                        project_id=project_id,
                        title=f"再検証-{mode}-{manual_action}",
                        agenda="公開日確認",
                        duration_minutes=30,
                        carry_over=False,
                    )
                    mid = created["meeting"]["id"]
                    board = db.sync_board_from_scribe(
                        mid,
                        {
                            "decisions": ["公開日 15日"],
                            "requests": [],
                            "waiting_materials": [],
                            "undecided": [],
                        },
                    )
                    target_id = board["decisions"][0]["id"]
                    utt = db.add_utterance(
                        mid,
                        "公開日 16日に更新し、担当は田中さんに決定しました",
                        "参加者",
                        "stt",
                    )

                    started = threading.Event()
                    release = threading.Event()

                    def _fake_ollama(*args, **kwargs):
                        started.set()
                        release.wait(timeout=3.0)
                        return (
                            {
                                "add": [{"category": "decisions", "content": "担当は田中"}],
                                "move": [],
                                "update": [{"id": "B1", "content": "公開日 16日"}],
                                "remove": [],
                            },
                            "qwen2.5:14b",
                        )

                    with mock.patch.object(
                        agents, "_call_ollama_json_with_retry", side_effect=_fake_ollama
                    ):
                        if mode == "async":
                            self.coordinator.enqueue(
                                meeting_id=mid,
                                utterance=utt,
                                model=None,
                                use_mock=False,
                            )
                            task = None
                        else:
                            task = asyncio.create_task(
                                self.coordinator.run_sync_scribe(
                                    meeting_id=mid,
                                    utterance=utt,
                                    model=None,
                                    use_mock=False,
                                    broadcast_board=False,
                                )
                            )

                        while not started.is_set():
                            await asyncio.sleep(0.01)

                        if manual_action == "delete":
                            db.delete_board_item(mid, target_id, expected_version=1)
                        elif manual_action == "edit_and_lock":
                            db.upsert_manual_board_item(
                                mid,
                                category="decisions",
                                content="公開日 17日",
                                item_id=target_id,
                                is_locked=True,
                                expected_version=1,
                            )
                        else:
                            db.upsert_manual_board_item(
                                mid,
                                category="decisions",
                                content="公開日 15日",
                                item_id=target_id,
                                is_locked=True,
                                expected_version=1,
                            )

                        release.set()
                        if mode == "async":
                            self.assertTrue(
                                await self.coordinator.wait_for_meeting(mid, timeout=3.0)
                            )
                        else:
                            assert task is not None
                            await task

                    final_decisions = [
                        it["content"]
                        for it in db.get_meeting_detail(mid)["board"]["decisions"]
                    ]
                    if manual_action == "delete":
                        self.assertEqual(final_decisions, ["担当は田中"])
                    elif manual_action == "edit_and_lock":
                        self.assertEqual(final_decisions, ["公開日 17日", "担当は田中"])
                    else:
                        self.assertEqual(final_decisions, ["公開日 15日", "担当は田中"])


class TestIssue41BoardItemIdStabilityAndConflict(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        self._orig_videos_dir = config.VIDEOS_DIR
        self._orig_models_dir = config.MODELS_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        config.VIDEOS_DIR = Path(self._tmpdir.name) / "videos"
        config.MODELS_DIR = Path(self._tmpdir.name) / "models"
        db.init_db()
        project = db.create_project("Issue41検証案件", "テスト社")
        self.meeting = db.create_meeting(
            project_id=project["id"],
            title="ボードID維持・競合検知テスト会議",
            agenda="ID維持確認",
            duration_minutes=30,
            carry_over=False,
        )
        self.meeting_id = self.meeting["meeting"]["id"]

    async def asyncTearDown(self) -> None:
        config.DATA_DIR = self._orig_data_dir
        config.VIDEOS_DIR = self._orig_videos_dir
        config.MODELS_DIR = self._orig_models_dir
        self._tmpdir.cleanup()

    async def test_sync_board_preserves_item_ids_across_resync_and_move(self) -> None:
        board1 = db.sync_board_from_scribe(
            self.meeting_id,
            {
                "decisions": [],
                "requests": ["デザイン案A"],
                "waiting_materials": [],
                "undecided": ["未決X"],
            },
        )
        id_a = board1["requests"][0]["id"]
        id_x = board1["undecided"][0]["id"]

        # 同一内容＋新規項目で再同期しても既存項目のIDが変わらないこと
        board2 = db.sync_board_from_scribe(
            self.meeting_id,
            {
                "decisions": [],
                "requests": ["デザイン案A", "新規要望B"],
                "waiting_materials": [],
                "undecided": ["未決X"],
            },
        )
        req_by_content = {it["content"]: it["id"] for it in board2["requests"]}
        self.assertEqual(req_by_content["デザイン案A"], id_a)
        self.assertEqual(board2["undecided"][0]["id"], id_x)

        # 元のIDで手動編集が正しく反映され、変更前項目が残らないこと（並び順に依存せずIDキーで照合: #63）
        board3 = db.upsert_manual_board_item(
            self.meeting_id,
            category="requests",
            content="デザイン案A（確定）",
            item_id=id_a,
            is_locked=True,
            expected_version=1,
        )
        self.assertEqual(len(board3["requests"]), 2)
        by_id3 = {it["id"]: (it["content"], it["is_locked"]) for it in board3["requests"]}
        self.assertEqual(
            by_id3,
            {
                id_a: ("デザイン案A（確定）", True),
                req_by_content["新規要望B"]: ("新規要望B", False),
            },
        )

        # カテゴリ移動時も既存IDを維持すること
        board4 = db.sync_board_from_scribe(
            self.meeting_id,
            {
                "decisions": ["未決X"],
                "requests": ["新規要望B"],
                "waiting_materials": [],
                "undecided": [],
            },
        )
        self.assertEqual(board4["decisions"][0]["id"], id_x)
        self.assertEqual(board4["decisions"][0]["content"], "未決X")

    async def test_sync_board_preserves_item_ids_across_same_second_and_next_second_updates(
        self,
    ) -> None:
        """更新時刻が同一秒のケースと秒をまたぐケースの両方で並び順に依存せずID・内容・保護状態が維持されること（#63）。"""
        for scenario_label, edit_ts in (
            ("same_second", "2026-12-14T12:00:00+00:00"),
            ("next_second", "2026-12-14T12:00:01+00:00"),
        ):
            with self.subTest(scenario=scenario_label):
                created = db.create_meeting(
                    project_id=self.meeting["meeting"]["project_id"],
                    title=f"秒境界検証-{scenario_label}",
                    agenda="ID維持確認",
                    duration_minutes=30,
                    carry_over=False,
                )
                mid = created["meeting"]["id"]
                with mock.patch.object(db, "_now_iso", return_value="2026-12-14T12:00:00+00:00"):
                    b1 = db.sync_board_from_scribe(
                        mid,
                        {
                            "decisions": [],
                            "requests": ["項目A", "項目B"],
                            "waiting_materials": [],
                            "undecided": [],
                        },
                    )
                id_by_content = {it["content"]: it["id"] for it in b1["requests"]}
                id_a = id_by_content["項目A"]
                id_b = id_by_content["項目B"]

                with mock.patch.object(db, "_now_iso", return_value=edit_ts):
                    b2 = db.upsert_manual_board_item(
                        mid,
                        category="requests",
                        content="項目A（編集後）",
                        item_id=id_a,
                        is_locked=True,
                        expected_version=1,
                    )
                self.assertEqual(len(b2["requests"]), 2)
                self.assertEqual(len({it["id"] for it in b2["requests"]}), 2)
                after_by_id = {
                    it["id"]: (it["content"], it["is_locked"], it["version"])
                    for it in b2["requests"]
                }
                self.assertEqual(
                    after_by_id,
                    {
                        id_a: ("項目A（編集後）", True, 2),
                        id_b: ("項目B", False, 1),
                    },
                )

    async def test_upsert_manual_board_item_raises_not_found_for_deleted_item(self) -> None:
        board = db.sync_board_from_scribe(
            self.meeting_id,
            {"decisions": ["一時項目"], "requests": [], "waiting_materials": [], "undecided": []},
        )
        item_id = board["decisions"][0]["id"]
        db.delete_board_item(self.meeting_id, item_id, expected_version=1)

        with self.assertRaises(db.BoardItemNotFoundError):
            db.upsert_manual_board_item(
                self.meeting_id,
                category="decisions",
                content="更新後の項目",
                item_id=item_id,
                is_locked=True,
                expected_version=1,
            )

    async def test_api_patch_board_item_returns_409_conflict_with_latest_board(self) -> None:
        board = db.sync_board_from_scribe(
            self.meeting_id,
            {"decisions": ["残存項目"], "requests": ["削除予定項目"], "waiting_materials": [], "undecided": []},
        )
        deleted_id = board["requests"][0]["id"]
        db.delete_board_item(self.meeting_id, deleted_id, expected_version=1)

        def _make_stub_modules() -> dict[str, types.ModuleType]:
            fastapi_mod = types.ModuleType("fastapi")

            class _FakeHTTPException(Exception):
                def __init__(self, status_code: int, detail: str = "") -> None:
                    super().__init__(detail)
                    self.status_code = status_code
                    self.detail = detail

            class _FakeFastAPI:
                def __init__(self, *args, **kwargs) -> None:
                    pass

                def on_event(self, *args, **kwargs):
                    return lambda fn: fn

                def middleware(self, *args, **kwargs):
                    return lambda fn: fn

                def get(self, *args, **kwargs):
                    return lambda fn: fn

                def post(self, *args, **kwargs):
                    return lambda fn: fn

                def patch(self, *args, **kwargs):
                    return lambda fn: fn

                def delete(self, *args, **kwargs):
                    return lambda fn: fn

                def websocket(self, *args, **kwargs):
                    return lambda fn: fn

                def mount(self, *args, **kwargs) -> None:
                    pass

            for name in (
                "Cookie",
                "Depends",
                "File",
                "Form",
                "Request",
                "Response",
                "UploadFile",
                "WebSocket",
                "WebSocketDisconnect",
            ):
                setattr(fastapi_mod, name, lambda *a, **kw: None)
            fastapi_mod.FastAPI = _FakeFastAPI
            fastapi_mod.HTTPException = _FakeHTTPException
            fastapi_mod.status = types.SimpleNamespace(HTTP_401_UNAUTHORIZED=401)

            responses_mod = types.ModuleType("fastapi.responses")

            class _FakeJSONResponse:
                def __init__(self, content, status_code: int = 200) -> None:
                    self.status_code = status_code
                    self.body = json.dumps(content, ensure_ascii=False).encode("utf-8")

            responses_mod.FileResponse = object
            responses_mod.JSONResponse = _FakeJSONResponse

            staticfiles_mod = types.ModuleType("fastapi.staticfiles")
            staticfiles_mod.StaticFiles = lambda *a, **kw: None

            pydantic_mod = types.ModuleType("pydantic")

            class _FakeBaseModel:
                def __init__(self, **kwargs) -> None:
                    for k, v in kwargs.items():
                        setattr(self, k, v)

            pydantic_mod.BaseModel = _FakeBaseModel
            return {
                "fastapi": fastapi_mod,
                "fastapi.responses": responses_mod,
                "fastapi.staticfiles": staticfiles_mod,
                "pydantic": pydantic_mod,
            }

        try:
            import fastapi  # type: ignore  # noqa: F401
            patch_ctx = mock.patch.dict(sys.modules, {})
        except ModuleNotFoundError:
            patch_ctx = mock.patch.dict(sys.modules, _make_stub_modules())

        with patch_ctx:
            sys.modules.pop("backend.main", None)
            from backend import main as backend_main

            try:
                body = backend_main.BoardItemPatchRequest(
                    item_id=deleted_id,
                    category="requests",
                    content="編集し直した内容",
                    is_locked=True,
                    expected_version=1,
                )
                res = await backend_main.api_patch_board_item(self.meeting_id, body)
                self.assertEqual(res.status_code, 409)
                payload = json.loads(res.body.decode("utf-8"))
                self.assertEqual(payload["error_code"], "board_item_conflict")
                self.assertIn("削除", payload["detail"])
                self.assertEqual(
                    [it["content"] for it in payload["board"]["decisions"]],
                    ["残存項目"],
                )
                self.assertEqual(payload["board"]["requests"], [])
            finally:
                sys.modules.pop("backend.main", None)


class TestIssue42SummarizerValidation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        db.init_db()
        project = db.create_project("Issue42検証案件", "テスト社")
        created = db.create_meeting(
            project_id=project["id"],
            title="まとめ検証会議",
            agenda="1. 確認",
            duration_minutes=30,
            carry_over=False,
        )
        self.meeting_id = created["meeting"]["id"]
        db.add_utterance(self.meeting_id, "テスト発言です", "参加者", "manual")

    def tearDown(self) -> None:
        config.DATA_DIR = self._orig_data_dir
        self._tmpdir.cleanup()

    def test_empty_or_invalid_ollama_response_retries_and_blocks_completion(self) -> None:
        detail = db.get_meeting_detail(self.meeting_id)
        invalid_payloads = [
            {},
            {"spoken_closing": "お疲れ様でした"},
            {"spoken_closing": "", "next_actions": []},
            {"spoken_closing": "お疲れ様でした", "next_actions": "なし"},
            {"spoken_closing": "お疲れ様でした", "next_actions": ["valid", ""]},
        ]

        for bad in invalid_payloads:
            with self.subTest(bad=bad):
                with mock.patch.object(
                    agents,
                    "_call_ollama_json_with_retry",
                    return_value=(bad, "gemma3:12b"),
                ) as mocked:
                    with self.assertRaises(agents.InvalidSummarizerResponseError):
                        agents.run_summarizer(
                            meeting_id=self.meeting_id,
                            title=detail["meeting"]["title"],
                            agenda=detail["meeting"]["agenda"],
                            utterances=detail["utterances"],
                            current_board=detail["board"],
                            use_mock=False,
                        )
                self.assertEqual(mocked.call_count, 3)

        # 不正応答後は会議が active のまま残っており、再実行で確定できること
        after_fail = db.get_meeting_detail(self.meeting_id)
        self.assertEqual(after_fail["meeting"]["status"], "active")

        valid_response = {
            "spoken_closing": "本日の会議を終了します。",
            "next_actions": ["【佐藤】6月10日までに資料共有"],
        }
        with mock.patch.object(
            agents,
            "_call_ollama_json_with_retry",
            side_effect=[({}, "gemma3:12b"), (valid_response, "gemma3:12b")],
        ) as mocked_retry:
            res = agents.run_summarizer(
                meeting_id=self.meeting_id,
                title=after_fail["meeting"]["title"],
                agenda=after_fail["meeting"]["agenda"],
                utterances=after_fail["utterances"],
                current_board=after_fail["board"],
                use_mock=False,
            )
        self.assertEqual(mocked_retry.call_count, 2)
        self.assertEqual(res["spoken_closing"], "本日の会議を終了します。")
        self.assertEqual(res["next_actions"], ["【佐藤】6月10日までに資料共有"])

    def test_urlopen_retry_logs_failure_on_invalid_json_schema(self) -> None:
        detail = db.get_meeting_detail(self.meeting_id)

        class _FakeResp:
            def __init__(self, body: dict) -> None:
                self._raw = json.dumps({"message": {"content": json.dumps(body)}}).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args) -> None:
                return None

        with mock.patch("urllib.request.urlopen", side_effect=[_FakeResp({}), _FakeResp({})]):
            with self.assertRaises(RuntimeError):
                agents._call_ollama_json_with_retry(
                    self.meeting_id,
                    "summarizer",
                    [{"role": "user", "content": "hi"}],
                    max_retries=1,
                    validator=agents._validate_summarizer_response,
                )

        # 1回目が {} でも 2回目が正常なら成功すること
        good_body = {"spoken_closing": "終了します。", "next_actions": []}
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=[_FakeResp({}), _FakeResp(good_body)],
        ):
            parsed, _ = agents._call_ollama_json_with_retry(
                self.meeting_id,
                "summarizer",
                [{"role": "user", "content": "hi"}],
                max_retries=1,
                validator=agents._validate_summarizer_response,
            )
        self.assertEqual(parsed, good_body)

    def test_explicit_empty_next_actions_is_accepted(self) -> None:
        detail = db.get_meeting_detail(self.meeting_id)
        with mock.patch.object(
            agents,
            "_call_ollama_json_with_retry",
            return_value=(
                {"spoken_closing": "本日は確認事項のみで終了します。", "next_actions": []},
                "gemma3:12b",
            ),
        ):
            res = agents.run_summarizer(
                meeting_id=self.meeting_id,
                title=detail["meeting"]["title"],
                agenda=detail["meeting"]["agenda"],
                utterances=detail["utterances"],
                current_board=detail["board"],
                use_mock=False,
            )
        self.assertEqual(res["spoken_closing"], "本日は確認事項のみで終了します。")
        self.assertEqual(res["next_actions"], [])
        self.assertIn("## ネクストアクション\n- なし", res["markdown_report"])


class TestIssue43ScribeRestartRecovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        db.init_db()
        project = db.create_project("Issue43検証案件", "テスト社")
        created = db.create_meeting(
            project_id=project["id"],
            title="再起動復元テスト会議",
            agenda="1. 進行",
            duration_minutes=30,
            carry_over=False,
        )
        self.meeting_id = created["meeting"]["id"]

    async def asyncTearDown(self) -> None:
        config.DATA_DIR = self._orig_data_dir
        self._tmpdir.cleanup()

    async def test_recover_pending_and_processing_jobs_without_duplicates_after_restart(self) -> None:
        u1 = db.add_utterance(self.meeting_id, "ロゴは青に決定しました", "参加者", "stt")
        u2 = db.add_utterance(self.meeting_id, "こんにちは", "参加者", "stt")
        u3 = db.add_utterance(self.meeting_id, "公開日は7月5日に決定しました", "参加者", "stt")
        u4 = db.add_utterance(self.meeting_id, "素材は来週送付予定です", "参加者", "stt")

        # 再起動前の状態を模擬：u1=done, u2=skipped, u3=processing(処理中強制終了), u4=pending(待機中)
        db.upsert_scribe_job(
            meeting_id=self.meeting_id,
            utterance_id=u1["id"],
            seq_no=u1["seq_no"],
            status="done",
            use_mock=True,
        )
        db.sync_board_from_scribe(
            self.meeting_id,
            {"decisions": ["ロゴは青に決定しました"], "requests": [], "waiting_materials": [], "undecided": []},
        )
        db.upsert_scribe_job(
            meeting_id=self.meeting_id,
            utterance_id=u2["id"],
            seq_no=u2["seq_no"],
            status="skipped",
            use_mock=False,
        )
        db.upsert_scribe_job(
            meeting_id=self.meeting_id,
            utterance_id=u3["id"],
            seq_no=u3["seq_no"],
            status="processing",
            use_mock=True,
        )
        db.upsert_scribe_job(
            meeting_id=self.meeting_id,
            utterance_id=u4["id"],
            seq_no=u4["seq_no"],
            status="pending",
            use_mock=True,
        )

        # 新しい Coordinator インスタンスでプロセス再起動を模擬
        new_coordinator = scribe_queue.MeetingScribeCoordinator()
        processed_ids: list[str] = []
        orig_run_scribe = agents.run_scribe

        def _spy_run_scribe(
            meeting_id,
            agenda,
            utterances,
            current_board,
            model,
            use_mock,
            agenda_state,
            latest_utterance,
        ):
            if latest_utterance:
                processed_ids.append(latest_utterance["id"])
            return orig_run_scribe(
                meeting_id,
                agenda,
                utterances,
                current_board,
                model,
                True,
                agenda_state,
                latest_utterance,
            )

        with mock.patch.object(agents, "run_scribe", side_effect=_spy_run_scribe):
            recovered = new_coordinator.recover_pending_jobs(start_workers=True)
            self.assertEqual(recovered, {"pending": 2, "failed": 0})
            done = await new_coordinator.wait_for_meeting(self.meeting_id, timeout=3.0)
            self.assertTrue(done)

        # done(u1) と skipped(u2) は再実行されず、u3 -> u4 の順で1回ずつ処理されること
        self.assertEqual(processed_ids, [u3["id"], u4["id"]])
        summary = db.get_scribe_job_summary(self.meeting_id)
        self.assertEqual(summary["pending_count"], 0)
        self.assertEqual(summary["failed_count"], 0)

        detail = db.get_meeting_detail(self.meeting_id)
        self.assertEqual(
            [it["content"] for it in detail["board"]["decisions"]],
            ["ロゴは青に決定しました", "公開日は7月5日に決定しました"],
        )
        self.assertEqual(
            [it["content"] for it in detail["board"]["waiting_materials"]],
            ["素材は来週送付予定です"],
        )

    async def test_failed_job_persisted_across_restart_blocks_summarize_until_resolved(self) -> None:
        u1 = db.add_utterance(self.meeting_id, "予算は500万円で決定しました", "参加者", "stt")
        db.upsert_scribe_job(
            meeting_id=self.meeting_id,
            utterance_id=u1["id"],
            seq_no=u1["seq_no"],
            status="failed",
            use_mock=True,
            last_error="Ollama接続エラー",
        )

        # 再起動後、failed ジョブが検知・復元され、依然失敗する場合は確定を止めて通知すること
        coord_after_restart = scribe_queue.MeetingScribeCoordinator()
        recovered = coord_after_restart.recover_pending_jobs(start_workers=True)
        self.assertEqual(recovered, {"pending": 0, "failed": 1})
        self.assertEqual(coord_after_restart.failed_count(self.meeting_id), 1)
        summary = db.get_scribe_job_summary(self.meeting_id)
        self.assertEqual(summary["failed_count"], 1)
        self.assertEqual(summary["last_error"], "Ollama接続エラー")

        with mock.patch.object(agents, "run_scribe", side_effect=RuntimeError("Ollama依然停止中")):
            with self.assertRaises(scribe_queue.ScribeNotReadyError) as ctx:
                await coord_after_restart.ensure_ready_for_summarize(self.meeting_id, timeout=2.0)
        self.assertEqual(ctx.exception.reason, "failed")
        self.assertEqual(ctx.exception.failed_count, 1)
        self.assertIn("Ollama依然停止中", str(ctx.exception))

        # 復旧後に再実行すると確定可能になり、ボードへも反映されること
        await coord_after_restart.ensure_ready_for_summarize(self.meeting_id, timeout=2.0)
        detail = db.get_meeting_detail(self.meeting_id)
        self.assertEqual(
            [it["content"] for it in detail["board"]["decisions"]],
            ["予算は500万円で決定しました"],
        )
        self.assertEqual(db.get_scribe_job_summary(self.meeting_id)["failed_count"], 0)


class TestIssue47LongMeetingSummarizer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        self._orig_config_path = config.CONFIG_PATH
        config.DATA_DIR = Path(self._tmpdir.name)
        db.init_db()
        project = db.create_project("Issue47検証案件", "テスト社")
        created = db.create_meeting(
            project_id=project["id"],
            title="長時間会議検証",
            agenda="1. 冒頭 / 2. 中盤 / 3. 終盤",
            duration_minutes=30,
            carry_over=False,
        )
        self.meeting_id = created["meeting"]["id"]

    def tearDown(self) -> None:
        config.DATA_DIR = self._orig_data_dir
        config.CONFIG_PATH = self._orig_config_path
        self._tmpdir.cleanup()

    def test_long_meeting_chunks_and_preserves_opening_middle_closing_decisions(self) -> None:
        from tests.verify_long_meeting_summarizer import build_synthetic_long_meeting

        scenario = build_synthetic_long_meeting(total_utterances=60)
        seen_calls: list[dict] = []

        def _fake_ollama(
            meeting_id,
            role,
            messages,
            model_override=None,
            max_retries=2,
            validator=None,
            options_override=None,
        ):
            user_content = messages[-1]["content"]
            seen_calls.append({"user_content": user_content, "options_override": options_override})
            if "【対象区間】" in user_content:
                decisions: list[str] = []
                actions: list[str] = []
                if "ミドリポータル" in user_content:
                    decisions.append("新ポータル名称はミドリポータルに決定")
                    actions.append("【佐藤】6月10日までにトップ画面仕様書を共有")
                if "お問い合わせフォーム" in user_content:
                    decisions.append("お問い合わせフォームはメール通知＋管理画面一覧で決定")
                    actions.append("【鈴木】6月18日までにワイヤーフレームを提出")
                if "負荷テスト" in user_content:
                    decisions.append("公開前の負荷テストと本番リハーサル実施を決定")
                    actions.append("【高橋】6月25日までに検証環境を構築して報告")
                return (
                    {
                        "decisions": decisions,
                        "action_items": actions,
                        "key_points": ["区間確認済み"],
                    },
                    "gemma3:12b",
                )

            # 最終統合（Reduce）は中間サマリーの内容を引き継いで返す
            integrated_actions: list[str] = []
            for name, line in (
                ("佐藤", "【佐藤】6月10日までにトップ画面仕様書を共有"),
                ("鈴木", "【鈴木】6月18日までにワイヤーフレームを提出"),
                ("高橋", "【高橋】6月25日までに検証環境を構築して報告"),
            ):
                if name in user_content:
                    integrated_actions.append(line)
            return (
                {
                    "spoken_closing": "冒頭から終盤までの決定事項と担当・期限を整理しました。",
                    "next_actions": integrated_actions,
                },
                "gemma3:12b",
            )

        with mock.patch.object(
            agents,
            "_resolve_summarizer_limits",
            return_value={"num_ctx": 8192, "max_input_chars": 2200, "chunk_chars": 1200},
        ), mock.patch.object(agents, "_call_ollama_json_with_retry", side_effect=_fake_ollama):
            res = agents.run_summarizer(
                meeting_id=self.meeting_id,
                title=scenario["title"],
                agenda=scenario["agenda"],
                utterances=scenario["utterances"],
                current_board=scenario["board"],
                use_mock=False,
            )

        meta = res["summary_meta"]
        self.assertTrue(meta["chunked"])
        self.assertEqual(meta["strategy"], "chunked")
        self.assertGreaterEqual(meta["chunk_count"], 2)
        self.assertIn("分割", meta["notice"])
        self.assertTrue(all((c["options_override"] or {}).get("num_ctx") == 8192 for c in seen_calls))

        joined_actions = "\n".join(res["next_actions"])
        for marker in scenario["expected_markers"]:
            self.assertIn(marker["owner"], joined_actions)
            self.assertIn(marker["deadline"], joined_actions)
            self.assertIn(marker["decision"], res["markdown_report"])

    def test_chunk_failure_blocks_completion_without_silent_omission(self) -> None:
        from tests.verify_long_meeting_summarizer import build_synthetic_long_meeting

        scenario = build_synthetic_long_meeting(total_utterances=40)
        with mock.patch.object(
            agents,
            "_resolve_summarizer_limits",
            return_value={"num_ctx": 8192, "max_input_chars": 1500, "chunk_chars": 900},
        ), mock.patch.object(
            agents,
            "_call_ollama_json_with_retry",
            side_effect=RuntimeError("chunk timeout"),
        ):
            with self.assertRaises(RuntimeError):
                agents.run_summarizer(
                    meeting_id=self.meeting_id,
                    title=scenario["title"],
                    agenda=scenario["agenda"],
                    utterances=scenario["utterances"],
                    current_board=scenario["board"],
                    use_mock=False,
                )

    def test_short_meeting_uses_single_pass_with_num_ctx(self) -> None:
        captured_options: list[dict | None] = []

        def _fake_single(
            meeting_id,
            role,
            messages,
            model_override=None,
            max_retries=2,
            validator=None,
            options_override=None,
        ):
            captured_options.append(options_override)
            return (
                {"spoken_closing": "短時間会議を完了しました。", "next_actions": ["【佐藤】確認"]},
                "gemma3:12b",
            )

        with mock.patch.object(agents, "_call_ollama_json_with_retry", side_effect=_fake_single):
            res = agents.run_summarizer(
                meeting_id=self.meeting_id,
                title="短時間会議",
                agenda="1. 確認",
                utterances=[{"seq_no": 1, "speaker": "佐藤", "text": "問題ありません"}],
                current_board={"decisions": [], "requests": [], "waiting_materials": [], "undecided": []},
                use_mock=False,
            )
        self.assertFalse(res["summary_meta"]["chunked"])
        self.assertEqual(res["summary_meta"]["strategy"], "single_pass")
        self.assertIsNone(res["summary_meta"]["notice"])
        self.assertEqual(captured_options, [{"num_ctx": 8192}])


class TestIssue51BoardItemOptimisticLock(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        self._orig_videos_dir = config.VIDEOS_DIR
        self._orig_models_dir = config.MODELS_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        config.VIDEOS_DIR = Path(self._tmpdir.name) / "videos"
        config.MODELS_DIR = Path(self._tmpdir.name) / "models"
        db.init_db()
        project = db.create_project("Issue51検証案件", "テスト社")
        created = db.create_meeting(
            project_id=project["id"],
            title="複数端末同時編集テスト会議",
            agenda="項目版数管理",
            duration_minutes=30,
            carry_over=False,
        )
        self.meeting_id = created["meeting"]["id"]

    async def asyncTearDown(self) -> None:
        config.DATA_DIR = self._orig_data_dir
        config.VIDEOS_DIR = self._orig_videos_dir
        config.MODELS_DIR = self._orig_models_dir
        self._tmpdir.cleanup()

    async def test_concurrent_edit_conflict_returns_409_with_current_item_and_allows_other_item(
        self,
    ) -> None:
        board0 = db.sync_board_from_scribe(
            self.meeting_id,
            {
                "decisions": ["公開日 15日", "ロゴは青"],
                "requests": [],
                "waiting_materials": [],
                "undecided": [],
            },
        )
        item_a = next(it for it in board0["decisions"] if it["content"] == "公開日 15日")
        other_item = next(it for it in board0["decisions"] if it["content"] == "ロゴは青")
        self.assertEqual(item_a["version"], 1)
        self.assertEqual(other_item["version"], 1)

        # 端末Aが先に更新（version: 1 -> 2）
        board_after_a = db.upsert_manual_board_item(
            self.meeting_id,
            category="decisions",
            content="公開日 17日",
            item_id=item_a["id"],
            is_locked=True,
            expected_version=item_a["version"],
        )
        updated_a = next(it for it in board_after_a["decisions"] if it["id"] == item_a["id"])
        self.assertEqual(updated_a["content"], "公開日 17日")
        self.assertEqual(updated_a["version"], 2)

        # 端末Bが古い version=1 のまま保存すると BoardItemVersionConflictError が起き、Aの変更が維持される
        with self.assertRaises(db.BoardItemVersionConflictError) as ctx:
            db.upsert_manual_board_item(
                self.meeting_id,
                category="decisions",
                content="公開日 18日",
                item_id=item_a["id"],
                is_locked=True,
                expected_version=1,
            )
        self.assertEqual(ctx.exception.current_item["content"], "公開日 17日")
        self.assertEqual(ctx.exception.current_item["version"], 2)

        # 別の項目は引き続き version=1 で正常保存できる
        board_after_other = db.upsert_manual_board_item(
            self.meeting_id,
            category="decisions",
            content="ロゴは緑",
            item_id=other_item["id"],
            is_locked=True,
            expected_version=other_item["version"],
        )
        updated_other = next(
            it for it in board_after_other["decisions"] if it["id"] == other_item["id"]
        )
        self.assertEqual(updated_other["content"], "ロゴは緑")
        self.assertEqual(updated_other["version"], 2)

        # API経由でも 409 board_item_version_conflict と最新 current_item が返り、最新versionで再保存できる
        def _make_stub_modules() -> dict[str, types.ModuleType]:
            fastapi_mod = types.ModuleType("fastapi")

            class _FakeHTTPException(Exception):
                def __init__(self, status_code: int, detail: str = "") -> None:
                    super().__init__(detail)
                    self.status_code = status_code
                    self.detail = detail

            class _FakeFastAPI:
                def __init__(self, *args, **kwargs) -> None:
                    pass

                def on_event(self, *args, **kwargs):
                    return lambda fn: fn

                def middleware(self, *args, **kwargs):
                    return lambda fn: fn

                def get(self, *args, **kwargs):
                    return lambda fn: fn

                def post(self, *args, **kwargs):
                    return lambda fn: fn

                def patch(self, *args, **kwargs):
                    return lambda fn: fn

                def delete(self, *args, **kwargs):
                    return lambda fn: fn

                def websocket(self, *args, **kwargs):
                    return lambda fn: fn

                def mount(self, *args, **kwargs) -> None:
                    pass

            for name in (
                "Cookie",
                "Depends",
                "File",
                "Form",
                "Request",
                "Response",
                "UploadFile",
                "WebSocket",
                "WebSocketDisconnect",
            ):
                setattr(fastapi_mod, name, lambda *a, **kw: None)
            fastapi_mod.FastAPI = _FakeFastAPI
            fastapi_mod.HTTPException = _FakeHTTPException
            fastapi_mod.status = types.SimpleNamespace(HTTP_401_UNAUTHORIZED=401)

            responses_mod = types.ModuleType("fastapi.responses")

            class _FakeJSONResponse:
                def __init__(self, content, status_code: int = 200) -> None:
                    self.status_code = status_code
                    self.body = json.dumps(content, ensure_ascii=False).encode("utf-8")

            responses_mod.FileResponse = object
            responses_mod.JSONResponse = _FakeJSONResponse

            staticfiles_mod = types.ModuleType("fastapi.staticfiles")
            staticfiles_mod.StaticFiles = lambda *a, **kw: None

            pydantic_mod = types.ModuleType("pydantic")

            class _FakeBaseModel:
                def __init__(self, **kwargs) -> None:
                    for k, v in kwargs.items():
                        setattr(self, k, v)

            pydantic_mod.BaseModel = _FakeBaseModel
            return {
                "fastapi": fastapi_mod,
                "fastapi.responses": responses_mod,
                "fastapi.staticfiles": staticfiles_mod,
                "pydantic": pydantic_mod,
            }

        try:
            import fastapi  # type: ignore  # noqa: F401
            patch_ctx = mock.patch.dict(sys.modules, {})
        except ModuleNotFoundError:
            patch_ctx = mock.patch.dict(sys.modules, _make_stub_modules())

        with patch_ctx:
            sys.modules.pop("backend.main", None)
            from backend import main as backend_main

            try:
                stale_req = backend_main.BoardItemPatchRequest(
                    item_id=item_a["id"],
                    category="decisions",
                    content="公開日 18日",
                    is_locked=True,
                    expected_version=1,
                )
                res_conflict = await backend_main.api_patch_board_item(self.meeting_id, stale_req)
                self.assertEqual(res_conflict.status_code, 409)
                conflict_payload = json.loads(res_conflict.body.decode("utf-8"))
                self.assertEqual(conflict_payload["error_code"], "board_item_version_conflict")
                self.assertEqual(conflict_payload["current_item"]["id"], item_a["id"])
                self.assertEqual(conflict_payload["current_item"]["content"], "公開日 17日")
                self.assertEqual(conflict_payload["current_item"]["version"], 2)

                # Aの変更が維持されていること
                after_conflict = db.get_meeting_detail(self.meeting_id)
                cur_a = next(it for it in after_conflict["board"]["decisions"] if it["id"] == item_a["id"])
                self.assertEqual(cur_a["content"], "公開日 17日")

                # 返却された最新version=2を使って再保存すれば同一IDのまま更新できる
                retry_req = backend_main.BoardItemPatchRequest(
                    item_id=item_a["id"],
                    category="decisions",
                    content="公開日 18日（合意済み）",
                    is_locked=True,
                    expected_version=conflict_payload["current_item"]["version"],
                )
                res_ok = await backend_main.api_patch_board_item(self.meeting_id, retry_req)
                self.assertIsInstance(res_ok, dict)
                saved_a = next(it for it in res_ok["board"]["decisions"] if it["id"] == item_a["id"])
                self.assertEqual(saved_a["content"], "公開日 18日（合意済み）")
                self.assertEqual(saved_a["version"], 3)
            finally:
                sys.modules.pop("backend.main", None)


class TestIssue45ModelsConfigValidation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_config_path = config.CONFIG_PATH
        self._orig_yaml = config.yaml
        self._orig_warn_key = config._LAST_CONFIG_WARNING_KEY

    def tearDown(self) -> None:
        config.CONFIG_PATH = self._orig_config_path
        config.yaml = self._orig_yaml
        config._LAST_CONFIG_WARNING_KEY = self._orig_warn_key
        self._tmpdir.cleanup()

    def test_missing_file_syntax_error_missing_fields_and_valid_config(self) -> None:
        fake_yaml = types.SimpleNamespace()

        def _fake_safe_load(text: str):
            if "INVALID_YAML" in text:
                raise ValueError("syntax error at line 1")
            return json.loads(text)

        fake_yaml.safe_load = _fake_safe_load
        config.yaml = fake_yaml

        # 1. 設定ファイル欠落
        config.CONFIG_PATH = Path(self._tmpdir.name) / "missing.yaml"
        cfg_missing, st_missing = config.load_models_config_with_status()
        self.assertFalse(st_missing["ok"])
        self.assertTrue(st_missing["used_fallback"])
        self.assertEqual(st_missing["fallback_roles"], ["facilitator", "scribe", "summarizer"])
        self.assertTrue(any("見つかりません" in e for e in st_missing["errors"]))
        self.assertEqual(cfg_missing["agents"]["scribe"]["model"], "llama3.1:latest")

        # 2. 構文エラー
        bad_path = Path(self._tmpdir.name) / "broken.yaml"
        bad_path.write_text("INVALID_YAML: [", encoding="utf-8")
        config.CONFIG_PATH = bad_path
        _, st_syntax = config.load_models_config_with_status()
        self.assertFalse(st_syntax["ok"])
        self.assertTrue(st_syntax["used_fallback"])
        self.assertTrue(any("構文解析" in e for e in st_syntax["errors"]))

        # 3. 必須項目の一部欠落（scribe.model のみ未設定）
        partial_path = Path(self._tmpdir.name) / "partial.yaml"
        partial_path.write_text(
            json.dumps(
                {
                    "agents": {
                        "facilitator": {"model": "llama3.1:8b"},
                        "scribe": {"temperature": 0.1},
                        "summarizer": {"model": "gemma3:12b"},
                    }
                }
            ),
            encoding="utf-8",
        )
        config.CONFIG_PATH = partial_path
        checked_partial = agents.check_configured_models(
            ["llama3.1:8b", "llama3.1:latest", "gemma3:12b"],
            ollama_connected=True,
        )
        self.assertTrue(checked_partial["config_status"]["used_fallback"])
        self.assertEqual(checked_partial["config_status"]["fallback_roles"], ["scribe"])
        self.assertTrue(checked_partial["roles"]["scribe"]["using_default"])
        self.assertEqual(checked_partial["roles"]["scribe"]["model"], "llama3.1:latest")
        self.assertFalse(checked_partial["roles"]["facilitator"]["using_default"])
        self.assertEqual(checked_partial["roles"]["facilitator"]["model"], "llama3.1:8b")

        # 4. 正常系
        valid_path = Path(self._tmpdir.name) / "valid.yaml"
        valid_path.write_text(
            json.dumps(
                {
                    "agents": {
                        "facilitator": {"model": "llama3.1:latest"},
                        "scribe": {"model": "qwen2.5:14b"},
                        "summarizer": {"model": "gemma3:12b"},
                    }
                }
            ),
            encoding="utf-8",
        )
        config.CONFIG_PATH = valid_path
        checked_valid = agents.check_configured_models(
            ["llama3.1:latest", "qwen2.5:14b", "gemma3:12b"],
            ollama_connected=True,
        )
        self.assertTrue(checked_valid["config_status"]["ok"])
        self.assertFalse(checked_valid["config_status"]["used_fallback"])
        self.assertEqual(checked_valid["config_status"]["fallback_roles"], [])
        self.assertEqual(checked_valid["config_status"]["errors"], [])
        self.assertFalse(checked_valid["roles"]["scribe"]["using_default"])
        self.assertEqual(checked_valid["roles"]["scribe"]["model"], "qwen2.5:14b")

        # 5. PyYAML 未導入
        config.yaml = None
        _, st_no_yaml = config.load_models_config_with_status()
        self.assertTrue(st_no_yaml["used_fallback"])
        self.assertTrue(any("PyYAML" in e for e in st_no_yaml["errors"]))


def _build_fastapi_stubs_for_main_tests() -> dict[str, types.ModuleType]:
    fastapi_mod = types.ModuleType("fastapi")

    class _FakeHTTPException(Exception):
        def __init__(self, status_code: int, detail: str = "") -> None:
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

    class _FakeFastAPI:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def on_event(self, *args, **kwargs):
            return lambda fn: fn

        def middleware(self, *args, **kwargs):
            return lambda fn: fn

        def get(self, *args, **kwargs):
            return lambda fn: fn

        def post(self, *args, **kwargs):
            return lambda fn: fn

        def patch(self, *args, **kwargs):
            return lambda fn: fn

        def delete(self, *args, **kwargs):
            return lambda fn: fn

        def websocket(self, *args, **kwargs):
            return lambda fn: fn

        def mount(self, *args, **kwargs) -> None:
            pass

    for name in (
        "Cookie",
        "Depends",
        "File",
        "Form",
        "Request",
        "Response",
        "UploadFile",
        "WebSocket",
        "WebSocketDisconnect",
    ):
        setattr(fastapi_mod, name, lambda *a, **kw: None)
    fastapi_mod.FastAPI = _FakeFastAPI
    fastapi_mod.HTTPException = _FakeHTTPException
    fastapi_mod.status = types.SimpleNamespace(HTTP_401_UNAUTHORIZED=401)

    responses_mod = types.ModuleType("fastapi.responses")

    class _FakeJSONResponse:
        def __init__(self, content, status_code: int = 200) -> None:
            self.status_code = status_code
            self.body = json.dumps(content, ensure_ascii=False).encode("utf-8")

    responses_mod.FileResponse = object
    responses_mod.JSONResponse = _FakeJSONResponse

    staticfiles_mod = types.ModuleType("fastapi.staticfiles")
    staticfiles_mod.StaticFiles = lambda *a, **kw: None

    pydantic_mod = types.ModuleType("pydantic")

    class _FakeBaseModel:
        def __init__(self, **kwargs) -> None:
            for cls_attr in dir(self.__class__):
                if not cls_attr.startswith("_"):
                    setattr(self, cls_attr, getattr(self.__class__, cls_attr))
            for k, v in kwargs.items():
                setattr(self, k, v)

    pydantic_mod.BaseModel = _FakeBaseModel
    return {
        "fastapi": fastapi_mod,
        "fastapi.responses": responses_mod,
        "fastapi.staticfiles": staticfiles_mod,
        "pydantic": pydantic_mod,
    }


class TestIssue43TransactionBoundariesAndFailClosed(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        self._orig_videos_dir = config.VIDEOS_DIR
        self._orig_models_dir = config.MODELS_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        config.VIDEOS_DIR = Path(self._tmpdir.name) / "videos"
        config.MODELS_DIR = Path(self._tmpdir.name) / "models"
        db.init_db()
        project = db.create_project("Issue43境界検証案件", "テスト社")
        self.project_id = project["id"]

    async def asyncTearDown(self) -> None:
        config.DATA_DIR = self._orig_data_dir
        config.VIDEOS_DIR = self._orig_videos_dir
        config.MODELS_DIR = self._orig_models_dir
        self._tmpdir.cleanup()

    def _new_meeting(self, title: str) -> str:
        created = db.create_meeting(
            project_id=self.project_id,
            title=title,
            agenda="1. 公開日決定",
            duration_minutes=30,
            carry_over=False,
        )
        return created["meeting"]["id"]

    async def test_utterance_and_scribe_job_commit_atomically_across_sync_and_async_kills(self) -> None:
        """発言保存直後（キュー投入・同期書記実行前）に停止しても未処理ジョブが残り、再起動後に漏れなく反映される。"""
        try:
            import fastapi  # type: ignore  # noqa: F401
            patch_ctx = mock.patch.dict(sys.modules, {})
        except ModuleNotFoundError:
            patch_ctx = mock.patch.dict(sys.modules, _build_fastapi_stubs_for_main_tests())

        with patch_ctx:
            sys.modules.pop("backend.main", None)
            from backend import main as backend_main

            try:
                for path_mode in ("sync", "async"):
                    with self.subTest(path_mode=path_mode):
                        mid = self._new_meeting(f"発言直後停止-{path_mode}")
                        if path_mode == "sync":
                            with mock.patch.object(
                                backend_main.scribe_coordinator,
                                "run_sync_scribe",
                                side_effect=SystemExit("killed-before-sync-scribe"),
                            ):
                                with self.assertRaises(SystemExit):
                                    await backend_main._process_utterance_and_scribe(
                                        meeting_id=mid,
                                        text="公開日は15日に決定しました",
                                        speaker="参加者",
                                        source="manual",
                                        model=None,
                                        use_mock=True,
                                    )
                        else:
                            with mock.patch.object(
                                backend_main.scribe_coordinator,
                                "enqueue",
                                side_effect=SystemExit("killed-before-enqueue"),
                            ):
                                with self.assertRaises(SystemExit):
                                    await backend_main._record_utterance_and_enqueue_scribe(
                                        meeting_id=mid,
                                        text="公開日は15日に決定しました",
                                        speaker="参加者",
                                        source="stt",
                                        model=None,
                                        use_mock=True,
                                    )

                        # 発言保存時点で同一トランザクションにより pending ジョブが記録されていること
                        pre_summary = db.get_scribe_job_summary(mid)
                        self.assertEqual(pre_summary["pending_count"], 1)
                        self.assertEqual(pre_summary["failed_count"], 0)

                        # 別プロセス（新Coordinator）での再起動＋締め処理で漏れなく1回だけ反映されること
                        restarted_coord = scribe_queue.MeetingScribeCoordinator()
                        recovered = restarted_coord.recover_pending_jobs(
                            meeting_id=mid, start_workers=True
                        )
                        self.assertEqual(recovered, {"pending": 1, "failed": 0})
                        await restarted_coord.ensure_ready_for_summarize(mid, timeout=3.0)

                        detail = db.get_meeting_detail(mid)
                        self.assertEqual(len(detail["utterances"]), 1)
                        self.assertEqual(
                            [it["content"] for it in detail["board"]["decisions"]],
                            ["公開日は15日に決定しました"],
                        )
                        self.assertEqual(int(detail["meeting"]["board_version"]), 1)
                        self.assertEqual(db.get_scribe_job_summary(mid)["pending_count"], 0)
            finally:
                sys.modules.pop("backend.main", None)

    async def test_utterance_insert_rolls_back_if_scribe_job_insert_fails(self) -> None:
        """同一トランザクション内の scribe_jobs 登録が失敗した場合、発言自体もロールバックされ孤立発言が残らない。"""
        mid = self._new_meeting("トランザクションロールバック確認")
        with self.assertRaises(Exception):
            # CHECK または NOT NULL 違反を起こす不正値を渡して同一トランザクションのロールバックを確認
            orig_get_conn = db.get_conn

            class _FailingJobConnWrapper:
                def __init__(self, conn):
                    self._conn = conn

                def __enter__(self):
                    self._conn.__enter__()
                    return self

                def __exit__(self, exc_type, exc_val, exc_tb):
                    return self._conn.__exit__(exc_type, exc_val, exc_tb)

                def execute(self, sql: str, params=()):
                    if "INSERT INTO scribe_jobs" in sql:
                        raise RuntimeError("simulated scribe_jobs write failure")
                    return self._conn.execute(sql, params)

            with mock.patch.object(
                db, "get_conn", side_effect=lambda: _FailingJobConnWrapper(orig_get_conn())
            ):
                db.add_utterance(
                    mid,
                    text="公開日は15日に決定しました",
                    speaker="参加者",
                    source="stt",
                    scribe_job_status="pending",
                    scribe_use_mock=True,
                )

        detail = db.get_meeting_detail(mid)
        self.assertEqual(detail["utterances"], [])
        self.assertEqual(db.get_scribe_job_summary(mid)["pending_count"], 0)

    async def test_board_sync_and_job_done_commit_atomically_without_reprocessing_after_restart(
        self,
    ) -> None:
        """ボード保存とジョブ完了記録が同一トランザクションで確定し、保存直後に停止しても再起動時に再処理されない。"""
        for mode in ("async", "sync"):
            with self.subTest(mode=mode):
                mid = self._new_meeting(f"ボード保存直後停止-{mode}")
                utt = db.add_utterance(
                    mid,
                    text="公開日は15日に決定しました",
                    speaker="参加者",
                    source="stt",
                    scribe_job_status="pending",
                    scribe_use_mock=True,
                )

                async def _kill_on_broadcast(meeting_id: str, event: str, payload: dict):
                    if event == "board.updated":
                        raise SystemExit("killed-immediately-after-board-commit")

                coord1 = scribe_queue.MeetingScribeCoordinator(broadcast_fn=_kill_on_broadcast)
                if mode == "async":
                    orig_sync = coord1._sync_scribe_board_with_rebase

                    def _sync_then_crash(**kwargs):
                        res = orig_sync(**kwargs)
                        raise BaseException("killed-right-after-board-sync")

                    with mock.patch.object(
                        coord1, "_sync_scribe_board_with_rebase", side_effect=_sync_then_crash
                    ):
                        coord1.enqueue(
                            meeting_id=mid,
                            utterance=utt,
                            model=None,
                            use_mock=True,
                            job_persisted=True,
                        )
                        worker = coord1._workers.get(mid)
                        assert worker is not None
                        with self.assertRaises(BaseException):
                            await worker
                else:
                    orig_sync = coord1._sync_scribe_board_with_rebase

                    def _sync_then_crash(**kwargs):
                        orig_sync(**kwargs)
                        raise BaseException("killed-right-after-sync-board-save")

                    with mock.patch.object(
                        coord1, "_sync_scribe_board_with_rebase", side_effect=_sync_then_crash
                    ):
                        with self.assertRaises(BaseException):
                            await coord1.run_sync_scribe(
                                meeting_id=mid,
                                utterance=utt,
                                model=None,
                                use_mock=True,
                            )

                # ボード保存時点で既に scribe_jobs も done になっており、board_version=1 であること
                after_crash = db.get_meeting_detail(mid)
                self.assertEqual(int(after_crash["meeting"]["board_version"]), 1)
                self.assertEqual(
                    [it["content"] for it in after_crash["board"]["decisions"]],
                    ["公開日は15日に決定しました"],
                )
                self.assertEqual(db.get_scribe_job_summary(mid)["pending_count"], 0)

                # 再起動しても再処理は一切走らず board_version=1 のまま維持されること
                reprocess_calls = 0
                orig_run_scribe = agents.run_scribe

                def _spy_scribe(*args, **kwargs):
                    nonlocal reprocess_calls
                    reprocess_calls += 1
                    return orig_run_scribe(*args, **kwargs)

                coord2 = scribe_queue.MeetingScribeCoordinator()
                with mock.patch.object(agents, "run_scribe", side_effect=_spy_scribe):
                    recovered = coord2.recover_pending_jobs(meeting_id=mid, start_workers=True)
                    self.assertEqual(recovered, {"pending": 0, "failed": 0})
                    await coord2.ensure_ready_for_summarize(mid, timeout=2.0)

                self.assertEqual(reprocess_calls, 0)
                final_detail = db.get_meeting_detail(mid)
                self.assertEqual(int(final_detail["meeting"]["board_version"]), 1)
                self.assertEqual(
                    [it["content"] for it in final_detail["board"]["decisions"]],
                    ["公開日は15日に決定しました"],
                )

    async def test_fail_closed_blocks_summarize_when_job_persistence_or_status_query_fails(
        self,
    ) -> None:
        """ジョブ永続化または確定前のジョブ状態取得でDB例外が発生した場合は空扱いせず確定を保留する。"""
        mid = self._new_meeting("DB障害時フェイルクローズ")
        utt = db.add_utterance(mid, "公開日は15日に決定しました", "参加者", "stt")
        coord = scribe_queue.MeetingScribeCoordinator()

        # 1. enqueue 時のジョブ永続化失敗は握りつぶさず送出すること
        with mock.patch.object(
            db, "upsert_scribe_job", side_effect=RuntimeError("SQLite disk I/O error")
        ):
            with self.assertRaises(RuntimeError):
                coord.enqueue(
                    meeting_id=mid,
                    utterance=utt,
                    model=None,
                    use_mock=True,
                    job_persisted=False,
                )

        # 2. 確定前のジョブ一覧取得失敗・最終サマリ取得失敗はいずれも ScribeNotReadyError(state_unknown) で確定保留
        with mock.patch.object(
            db, "list_scribe_jobs", side_effect=RuntimeError("SQLite read failure")
        ):
            with self.assertRaises(scribe_queue.ScribeNotReadyError) as ctx1:
                await coord.ensure_ready_for_summarize(mid, timeout=1.0)
        self.assertEqual(ctx1.exception.reason, "state_unknown")

        with mock.patch.object(
            db, "get_scribe_job_summary", side_effect=RuntimeError("SQLite summary failure")
        ):
            with self.assertRaises(scribe_queue.ScribeNotReadyError) as ctx2:
                await coord.ensure_ready_for_summarize(mid, timeout=1.0)
        self.assertEqual(ctx2.exception.reason, "state_unknown")
        self.assertEqual(db.get_meeting_detail(mid)["meeting"]["status"], "active")


class TestIssue56BoardVersionEnforcement(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        self._orig_videos_dir = config.VIDEOS_DIR
        self._orig_models_dir = config.MODELS_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        config.VIDEOS_DIR = Path(self._tmpdir.name) / "videos"
        config.MODELS_DIR = Path(self._tmpdir.name) / "models"
        db.init_db()
        project = db.create_project("Issue56検証案件", "テスト社")
        created = db.create_meeting(
            project_id=project["id"],
            title="ボード更新削除版検証会議",
            agenda="版管理必須化",
            duration_minutes=30,
            carry_over=False,
        )
        self.meeting_id = created["meeting"]["id"]

    async def asyncTearDown(self) -> None:
        config.DATA_DIR = self._orig_data_dir
        config.VIDEOS_DIR = self._orig_videos_dir
        config.MODELS_DIR = self._orig_models_dir
        self._tmpdir.cleanup()

    async def test_update_and_delete_require_version_and_prevent_stale_overwrite_or_delete(
        self,
    ) -> None:
        try:
            import fastapi  # type: ignore  # noqa: F401
            patch_ctx = mock.patch.dict(sys.modules, {})
        except ModuleNotFoundError:
            patch_ctx = mock.patch.dict(sys.modules, _build_fastapi_stubs_for_main_tests())

        with patch_ctx:
            sys.modules.pop("backend.main", None)
            from backend import main as backend_main

            try:
                # 1. 新規追加は expected_version 省略で登録できる（version=1）
                add_res = await backend_main.api_patch_board_item(
                    self.meeting_id,
                    backend_main.BoardItemPatchRequest(
                        item_id=None,
                        category="decisions",
                        content="公開日 15日",
                        is_locked=True,
                        expected_version=None,
                    ),
                )
                add_other = await backend_main.api_patch_board_item(
                    self.meeting_id,
                    backend_main.BoardItemPatchRequest(
                        item_id=None,
                        category="requests",
                        content="ロゴは青系",
                        is_locked=True,
                    ),
                )
                item_main = add_other["board"]["decisions"][0]
                item_other = add_other["board"]["requests"][0]
                self.assertEqual(item_main["version"], 1)
                self.assertEqual(item_other["version"], 1)

                # 2. Aが版1を指定して更新（version: 1 -> 2）
                res_a = await backend_main.api_patch_board_item(
                    self.meeting_id,
                    backend_main.BoardItemPatchRequest(
                        item_id=item_main["id"],
                        category="decisions",
                        content="公開日 17日",
                        is_locked=True,
                        expected_version=1,
                    ),
                )
                self.assertEqual(res_a["board"]["decisions"][0]["content"], "公開日 17日")
                self.assertEqual(res_a["board"]["decisions"][0]["version"], 2)

                # 3. Bが版を省略して既存項目を更新しようとすると拒否され変更されない（DB・API両方）
                with self.assertRaises(ValueError):
                    db.upsert_manual_board_item(
                        self.meeting_id,
                        category="decisions",
                        content="版省略上書き",
                        item_id=item_main["id"],
                        is_locked=True,
                        expected_version=None,
                    )
                with self.assertRaises(backend_main.HTTPException) as patch_omit_exc:
                    await backend_main.api_patch_board_item(
                        self.meeting_id,
                        backend_main.BoardItemPatchRequest(
                            item_id=item_main["id"],
                            category="decisions",
                            content="版省略上書き",
                            is_locked=True,
                            expected_version=None,
                        ),
                    )
                self.assertEqual(patch_omit_exc.exception.status_code, 400)
                self.assertEqual(
                    db.get_meeting_detail(self.meeting_id)["board"]["decisions"][0]["content"],
                    "公開日 17日",
                )

                # 4. Bが古い版1を指定して更新すると 409 で拒否され変更されない
                stale_patch_res = await backend_main.api_patch_board_item(
                    self.meeting_id,
                    backend_main.BoardItemPatchRequest(
                        item_id=item_main["id"],
                        category="decisions",
                        content="公開日 18日",
                        is_locked=True,
                        expected_version=1,
                    ),
                )
                self.assertEqual(stale_patch_res.status_code, 409)
                stale_patch_body = json.loads(stale_patch_res.body.decode("utf-8"))
                self.assertEqual(stale_patch_body["error_code"], "board_item_version_conflict")
                self.assertEqual(stale_patch_body["current_item"]["version"], 2)

                # 5. 別項目のみ更新・削除する場合は各自の version=1 で正常に操作できる
                other_upd = await backend_main.api_patch_board_item(
                    self.meeting_id,
                    backend_main.BoardItemPatchRequest(
                        item_id=item_other["id"],
                        category="requests",
                        content="ロゴは緑系",
                        is_locked=True,
                        expected_version=1,
                    ),
                )
                self.assertEqual(other_upd["board"]["requests"][0]["content"], "ロゴは緑系")
                self.assertEqual(other_upd["board"]["requests"][0]["version"], 2)

                # 6. 削除時に版を省略すると拒否され削除されない（DB・API両方）
                with self.assertRaises(ValueError):
                    db.delete_board_item(self.meeting_id, item_main["id"], expected_version=None)
                with self.assertRaises(backend_main.HTTPException) as del_omit_exc:
                    await backend_main.api_delete_board_item(
                        self.meeting_id, item_main["id"], expected_version=None
                    )
                self.assertEqual(del_omit_exc.exception.status_code, 400)
                self.assertEqual(
                    len(db.get_meeting_detail(self.meeting_id)["board"]["decisions"]), 1
                )

                # 7. Bが古い版1で削除しようとすると 409 で拒否され最新内容が返り、項目は削除されない
                stale_del_res = await backend_main.api_delete_board_item(
                    self.meeting_id, item_main["id"], expected_version=1
                )
                self.assertEqual(stale_del_res.status_code, 409)
                stale_del_body = json.loads(stale_del_res.body.decode("utf-8"))
                self.assertEqual(stale_del_body["error_code"], "board_item_version_conflict")
                self.assertEqual(stale_del_body["current_item"]["content"], "公開日 17日")
                self.assertEqual(stale_del_body["current_item"]["version"], 2)
                self.assertEqual(
                    len(db.get_meeting_detail(self.meeting_id)["board"]["decisions"]), 1
                )

                # 8. 最新版（version=2）を指定すれば削除でき、再削除は 409 board_item_conflict になる
                ok_del_res = await backend_main.api_delete_board_item(
                    self.meeting_id, item_main["id"], expected_version=2
                )
                self.assertEqual(ok_del_res["board"]["decisions"], [])
                self.assertEqual(ok_del_res["board"]["requests"][0]["content"], "ロゴは緑系")

                already_del_res = await backend_main.api_delete_board_item(
                    self.meeting_id, item_main["id"], expected_version=2
                )
                self.assertEqual(already_del_res.status_code, 409)
                already_del_body = json.loads(already_del_res.body.decode("utf-8"))
                self.assertEqual(already_del_body["error_code"], "board_item_conflict")
                self.assertEqual(already_del_body["board"]["decisions"], [])
            finally:
                sys.modules.pop("backend.main", None)


class TestIssue47InputBoundsAndOmissionHold(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        self._orig_videos_dir = config.VIDEOS_DIR
        self._orig_models_dir = config.MODELS_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        config.VIDEOS_DIR = Path(self._tmpdir.name) / "videos"
        config.MODELS_DIR = Path(self._tmpdir.name) / "models"
        db.init_db()
        project = db.create_project("Issue47再検証案件", "テスト社")
        self.project_id = project["id"]

    async def asyncTearDown(self) -> None:
        config.DATA_DIR = self._orig_data_dir
        config.VIDEOS_DIR = self._orig_videos_dir
        config.MODELS_DIR = self._orig_models_dir
        self._tmpdir.cleanup()

    def _new_meeting(self, title: str) -> str:
        created = db.create_meeting(
            project_id=self.project_id,
            title=title,
            agenda="1. ポータル仕様 / 2. フォーム設計 / 3. リハーサル",
            duration_minutes=30,
            carry_over=False,
        )
        return created["meeting"]["id"]

    async def test_oversized_single_utterance_board_item_and_digests_never_exceed_max_input_chars(
        self,
    ) -> None:
        """1発言15,000文字・ボード1項目13,000文字・中間要約6,200文字×3のいずれも送信上限(12,000文字)を超過しない。"""
        max_limit = 12000
        limits_cfg = {"num_ctx": 8192, "max_input_chars": max_limit, "chunk_chars": 4500}

        # 1. 1発言が 15,000 文字
        mid_utt = self._new_meeting("15000文字単一発言試験")
        sent_lengths_utt: list[int] = []

        def _fake_for_huge_utt(meeting_id, role, messages, **kwargs):
            total_len = sum(len(m["content"]) for m in messages)
            sent_lengths_utt.append(total_len)
            user_c = messages[-1]["content"]
            if "【対象区間】" in user_c:
                return ({"decisions": ["長文確認"], "action_items": [], "key_points": ["要点"]}, "gemma3:12b")
            return ({"spoken_closing": "完了しました。", "next_actions": ["【佐藤】仕様確認（6月10日）"]}, "gemma3:12b")

        huge_utterance = [
            {
                "id": "u-huge",
                "seq_no": 1,
                "speaker": "佐藤",
                "text": "仕様詳細の検討メモです。" * 1250,  # 15,000 chars
                "source": "stt",
            }
        ]
        with mock.patch.object(
            agents, "_resolve_summarizer_limits", return_value=limits_cfg
        ), mock.patch.object(agents, "_call_ollama_json_with_retry", side_effect=_fake_for_huge_utt):
            res_utt = agents.run_summarizer(
                meeting_id=mid_utt,
                title="長大1発言会議",
                agenda="仕様確認",
                utterances=huge_utterance,
                current_board={"decisions": [], "requests": [], "waiting_materials": [], "undecided": []},
                use_mock=False,
            )
        self.assertTrue(res_utt["summary_meta"]["chunked"])
        self.assertGreaterEqual(len(sent_lengths_utt), 3)
        self.assertTrue(all(n <= max_limit for n in sent_lengths_utt), f"exceeded: {sent_lengths_utt}")

        # 2. ボードの1項目が 13,000 文字（発言が空でも分割・制限内送信になること）
        mid_board = self._new_meeting("13000文字ボード項目試験")
        sent_lengths_board: list[int] = []

        def _fake_for_huge_board(meeting_id, role, messages, **kwargs):
            total_len = sum(len(m["content"]) for m in messages)
            sent_lengths_board.append(total_len)
            user_c = messages[-1]["content"]
            if "【対象区間】" in user_c:
                return ({"decisions": ["ボード要点"], "action_items": [], "key_points": ["整理済み"]}, "gemma3:12b")
            return ({"spoken_closing": "ボードを整理しました。", "next_actions": []}, "gemma3:12b")

        huge_board = {
            "decisions": [
                {
                    "id": "b-huge",
                    "category": "decisions",
                    "content": "詳細合意事項の記録。" * 1300,  # 13,000 chars
                    "is_locked": True,
                    "carried_over": False,
                }
            ],
            "requests": [],
            "waiting_materials": [],
            "undecided": [],
        }
        with mock.patch.object(
            agents, "_resolve_summarizer_limits", return_value=limits_cfg
        ), mock.patch.object(agents, "_call_ollama_json_with_retry", side_effect=_fake_for_huge_board):
            res_board = agents.run_summarizer(
                meeting_id=mid_board,
                title="長大ボード会議",
                agenda="合意整理",
                utterances=[],
                current_board=huge_board,
                use_mock=False,
            )
        self.assertTrue(res_board["summary_meta"]["chunked"])
        self.assertGreaterEqual(len(sent_lengths_board), 3)
        self.assertTrue(all(n <= max_limit for n in sent_lengths_board), f"exceeded: {sent_lengths_board}")

        # 3a. 各区間の中間要約が 6,200 文字の要点を返した場合（統合補助で圧縮されるケース）
        from tests.verify_long_meeting_summarizer import build_synthetic_long_meeting

        scenario_160 = build_synthetic_long_meeting(total_utterances=160)
        mid_digest_ok = self._new_meeting("6200文字中間要約圧縮成功試験")
        sent_lengths_digest_ok: list[int] = []

        def _fake_digest_condensable(meeting_id, role, messages, **kwargs):
            total_len = sum(len(m["content"]) for m in messages)
            sent_lengths_digest_ok.append(total_len)
            user_c = messages[-1]["content"]
            if "【対象区間】中間要約統合" in user_c:
                return (
                    {
                        "decisions": ["統合決定事項"],
                        "action_items": [],
                        "key_points": ["圧縮済み要点"],
                    },
                    "gemma3:12b",
                )
            if "【対象区間】" in user_c:
                return (
                    {
                        "decisions": ["区間決定"],
                        "action_items": [],
                        "key_points": ["要" * 6200],
                    },
                    "gemma3:12b",
                )
            return ({"spoken_closing": "統合完了しました。", "next_actions": []}, "gemma3:12b")

        with mock.patch.object(
            agents, "_resolve_summarizer_limits", return_value=limits_cfg
        ), mock.patch.object(
            agents, "_call_ollama_json_with_retry", side_effect=_fake_digest_condensable
        ):
            res_digest_ok = agents.run_summarizer(
                meeting_id=mid_digest_ok,
                title=scenario_160["title"],
                agenda=scenario_160["agenda"],
                utterances=scenario_160["utterances"],
                current_board=scenario_160["board"],
                use_mock=False,
            )
        self.assertTrue(res_digest_ok["summary_meta"]["chunked"])
        self.assertTrue(
            all(n <= max_limit for n in sent_lengths_digest_ok),
            f"exceeded: {sent_lengths_digest_ok}",
        )

        # 3b. 統合補助も毎回 6,200 文字×2 を返し続けて収まらない場合は、上限超過送信せず確定保留になること
        mid_digest_hold = self._new_meeting("6200文字中間要約圧縮不能時の確定保留試験")
        sent_lengths_digest_hold: list[int] = []

        def _fake_digest_unshrinkable(meeting_id, role, messages, **kwargs):
            total_len = sum(len(m["content"]) for m in messages)
            sent_lengths_digest_hold.append(total_len)
            return (
                {
                    "decisions": ["区間決定"],
                    "action_items": [],
                    "key_points": ["要" * 6200],
                },
                "gemma3:12b",
            )

        with mock.patch.object(
            agents, "_resolve_summarizer_limits", return_value=limits_cfg
        ), mock.patch.object(
            agents, "_call_ollama_json_with_retry", side_effect=_fake_digest_unshrinkable
        ):
            with self.assertRaises(agents.SummarizerInputLimitExceededError):
                agents.run_summarizer(
                    meeting_id=mid_digest_hold,
                    title=scenario_160["title"],
                    agenda=scenario_160["agenda"],
                    utterances=scenario_160["utterances"],
                    current_board=scenario_160["board"],
                    use_mock=False,
                )
        self.assertTrue(
            all(n <= max_limit for n in sent_lengths_digest_hold),
            f"exceeded: {sent_lengths_digest_hold}",
        )

    async def test_omitted_chunk_action_holds_meeting_active_with_409_until_force_confirmed(
        self,
    ) -> None:
        """最終統合で鈴木・6月18日が欠落した場合、補完リトライ後も残れば409でactiveのまま確定保留し、確認後に確定できる。"""
        from tests.verify_long_meeting_summarizer import build_synthetic_long_meeting

        scenario = build_synthetic_long_meeting(total_utterances=160)
        mid = self._new_meeting("最終統合欠落保留テスト")
        for u in scenario["utterances"]:
            db.add_utterance(mid, u["text"], u["speaker"], u["source"])
        db.sync_board_from_scribe(
            mid,
            {
                "decisions": [it["content"] for it in scenario["board"]["decisions"]],
                "requests": [],
                "waiting_materials": [],
                "undecided": [],
            },
        )

        reduce_attempts = 0

        def _fake_ollama_dropping_suzuki(meeting_id, role, messages, **kwargs):
            nonlocal reduce_attempts
            user_c = messages[-1]["content"]
            if "【対象区間】" in user_c:
                decisions: list[str] = []
                actions: list[str] = []
                if "ミドリポータル" in user_c:
                    decisions.append("新ポータル名称はミドリポータルに決定")
                    actions.append("【佐藤】トップ画面仕様書を共有（6月10日）")
                if "お問い合わせフォーム" in user_c:
                    decisions.append("お問い合わせフォームは2系統で決定")
                    actions.append("【鈴木】ワイヤーフレームを提出（6月18日）")
                if "負荷テスト" in user_c:
                    decisions.append("公開前の負荷テスト・本番リハーサル実施を決定")
                    actions.append("【高橋】検証環境を構築して報告（6月25日）")
                return (
                    {"decisions": decisions, "action_items": actions, "key_points": ["確認済み"]},
                    "gemma3:12b",
                )

            reduce_attempts += 1
            # 鈴木・6月18日だけを意図的に欠落させる
            return (
                {
                    "spoken_closing": "本日の会議をまとめます。",
                    "next_actions": [
                        "【佐藤】トップ画面仕様書を共有（6月10日）",
                        "【高橋】検証環境を構築して報告（6月25日）",
                    ],
                },
                "gemma3:12b",
            )

        try:
            import fastapi  # type: ignore  # noqa: F401
            patch_ctx = mock.patch.dict(sys.modules, {})
        except ModuleNotFoundError:
            patch_ctx = mock.patch.dict(sys.modules, _build_fastapi_stubs_for_main_tests())

        with patch_ctx:
            sys.modules.pop("backend.main", None)
            from backend import main as backend_main

            try:
                with mock.patch.object(
                    agents, "_call_ollama_json_with_retry", side_effect=_fake_ollama_dropping_suzuki
                ), mock.patch.object(
                    backend_main.audio, "synthesize_voicevox", return_value=None
                ):
                    hold_res = await backend_main.api_summarize(
                        mid,
                        backend_main.SummarizeRequest(use_mock=False, force_complete=False),
                    )
                    self.assertEqual(hold_res.status_code, 409)
                    hold_body = json.loads(hold_res.body.decode("utf-8"))
                    self.assertEqual(hold_body["error_code"], "summarizer_omission_suspected")
                    self.assertEqual(reduce_attempts, 2)  # 初回統合 + 自動補完リトライ1回
                    self.assertEqual(len(hold_body["suspected_omissions"]), 1)
                    self.assertIn("鈴木", hold_body["suspected_omissions"][0]["action_item"])
                    self.assertIn("6月18日", hold_body["suspected_omissions"][0]["action_item"])

                    # 会議が completed にならず active のまま保留され、一意の draft_id が返ること
                    still_active = db.get_meeting_detail(mid)
                    self.assertEqual(still_active["meeting"]["status"], "active")
                    draft_id = hold_body.get("draft_id")
                    self.assertTrue(isinstance(draft_id, str) and len(draft_id) > 0)

                    # 利用者が確認後に一致する draft_id を添えて force_complete=True で確定すると、再推論なしで即座に completed になること
                    calls_before_force = reduce_attempts
                    done_res = await backend_main.api_summarize(
                        mid,
                        backend_main.SummarizeRequest(
                            use_mock=False,
                            force_complete=True,
                            draft_id=draft_id,
                        ),
                    )
                    self.assertEqual(reduce_attempts, calls_before_force)
                    self.assertTrue(done_res["is_summary"])
                    self.assertIn("利用者確認の上", done_res["summary_meta"]["notice"])
                    completed_detail = db.get_meeting_detail(mid)
                    self.assertEqual(completed_detail["meeting"]["status"], "completed")
            finally:
                sys.modules.pop("backend.main", None)

    async def test_force_complete_rejects_stale_draft_when_state_changes_or_draft_missing(
        self,
    ) -> None:
        """確認待ち中のボード変更・発言追加・別端末下書き差し替え・再起動消失時は古い確定指示を無効にし再確認を求める（#47）。"""
        from tests import verify_long_meeting_summarizer as verifier

        scenario = verifier.build_synthetic_long_meeting(
            total_utterances=verifier.CHUNKED_UTTERANCES
        )
        try:
            import fastapi  # type: ignore  # noqa: F401
            patch_ctx = mock.patch.dict(sys.modules, {})
        except ModuleNotFoundError:
            patch_ctx = mock.patch.dict(sys.modules, _build_fastapi_stubs_for_main_tests())

        with patch_ctx:
            sys.modules.pop("backend.main", None)
            from backend import main as backend_main

            try:
                async def _setup_pending_hold() -> tuple[str, str, dict]:
                    mid = self._new_meeting("確定状態一致検証")
                    for u in scenario["utterances"]:
                        db.add_utterance(mid, text=u["text"], speaker=u["speaker"], source="stt")
                    db.sync_board_from_scribe(
                        mid,
                        {
                            "decisions": [it["content"] for it in scenario["board"]["decisions"]],
                            "requests": [],
                            "waiting_materials": [],
                            "undecided": [],
                        },
                    )
                    drop_mode = {"drop": "suzuki"}

                    def _fake_ollama(meeting_id, role, messages, **kwargs):
                        user_c = messages[-1]["content"]
                        if "【対象区間】" in user_c:
                            decisions: list[str] = []
                            actions: list[str] = []
                            if "ミドリポータル" in user_c:
                                decisions.append("ミドリポータルに決定")
                                actions.append("【佐藤】トップ画面仕様書を共有（6月10日）")
                            if "お問い合わせフォーム" in user_c:
                                decisions.append("お問い合わせフォームは2系統で決定")
                                actions.append("【鈴木】ワイヤーフレームを提出（6月18日）")
                            if "負荷テスト" in user_c:
                                decisions.append("本番リハーサル実施を決定")
                                actions.append("【高橋】検証環境を構築して報告（6月25日）")
                            return ({"decisions": decisions, "action_items": actions, "key_points": ["要点"]}, "gemma3:12b")

                        if drop_mode["drop"] == "suzuki":
                            acts = [
                                "【佐藤】トップ画面仕様書を共有（6月10日）",
                                "【高橋】検証環境を構築して報告（6月25日）",
                            ]
                        elif drop_mode["drop"] == "takahashi":
                            acts = [
                                "【佐藤】トップ画面仕様書を共有（6月10日）",
                                "【鈴木】ワイヤーフレームを提出（6月18日）",
                            ]
                        else:
                            acts = [
                                "【佐藤】トップ画面仕様書を共有（6月10日）",
                                "【鈴木】ワイヤーフレームを提出（6月18日）",
                                "【高橋】検証環境を構築して報告（6月25日）",
                            ]
                        return ({"spoken_closing": "まとめます。", "next_actions": acts}, "gemma3:12b")

                    with mock.patch.object(
                        agents, "_call_ollama_json_with_retry", side_effect=_fake_ollama
                    ), mock.patch.object(
                        backend_main.audio, "synthesize_voicevox", return_value=None
                    ):
                        hold_res = await backend_main.api_summarize(
                            mid,
                            backend_main.SummarizeRequest(use_mock=False, force_complete=False),
                        )
                    self.assertEqual(hold_res.status_code, 409)
                    hold_body = json.loads(hold_res.body.decode("utf-8"))
                    return mid, hold_body["draft_id"], drop_mode

                # 1. ボード変更後に古い draft_id で force_complete=True -> 別の欠落内容で確定せず 409 で再確認
                mid1, draft_id1, drop_mode1 = await _setup_pending_hold()
                db.upsert_manual_board_item(
                    mid1, category="decisions", content="別端末で追加した決定", is_locked=True
                )
                drop_mode1["drop"] = "takahashi"

                def _fake_regen_takahashi(meeting_id, role, messages, **kwargs):
                    user_c = messages[-1]["content"]
                    if "【対象区間】" in user_c:
                        decisions, actions = [], []
                        if "ミドリポータル" in user_c:
                            decisions.append("ミドリポータルに決定")
                            actions.append("【佐藤】トップ画面仕様書を共有（6月10日）")
                        if "お問い合わせフォーム" in user_c:
                            decisions.append("お問い合わせフォーム2系統")
                            actions.append("【鈴木】ワイヤーフレームを提出（6月18日）")
                        if "負荷テスト" in user_c:
                            decisions.append("本番リハーサル実施")
                            actions.append("【高橋】検証環境を構築して報告（6月25日）")
                        return ({"decisions": decisions, "action_items": actions, "key_points": ["要点"]}, "gemma3:12b")
                    return (
                        {
                            "spoken_closing": "再生成まとめ",
                            "next_actions": [
                                "【佐藤】トップ画面仕様書を共有（6月10日）",
                                "【鈴木】ワイヤーフレームを提出（6月18日）",
                            ],
                        },
                        "gemma3:12b",
                    )

                with mock.patch.object(
                    agents, "_call_ollama_json_with_retry", side_effect=_fake_regen_takahashi
                ), mock.patch.object(
                    backend_main.audio, "synthesize_voicevox", return_value=None
                ):
                    stale_res1 = await backend_main.api_summarize(
                        mid1,
                        backend_main.SummarizeRequest(
                            use_mock=False,
                            force_complete=True,
                            draft_id=draft_id1,
                        ),
                    )
                self.assertEqual(stale_res1.status_code, 409)
                stale_body1 = json.loads(stale_res1.body.decode("utf-8"))
                self.assertEqual(stale_body1["error_code"], "summarizer_omission_suspected")
                self.assertNotEqual(stale_body1["draft_id"], draft_id1)
                self.assertEqual(db.get_meeting_detail(mid1)["meeting"]["status"], "active")

                # 新しい draft_id でなら再生成なしで確定できる
                with mock.patch.object(
                    backend_main.audio, "synthesize_voicevox", return_value=None
                ):
                    ok_res1 = await backend_main.api_summarize(
                        mid1,
                        backend_main.SummarizeRequest(
                            use_mock=False,
                            force_complete=True,
                            draft_id=stale_body1["draft_id"],
                        ),
                    )
                self.assertTrue(ok_res1["is_summary"])
                self.assertEqual(db.get_meeting_detail(mid1)["meeting"]["status"], "completed")

                # 2. 発言追加後に再生成が完全出力を返しても即確定せず summarizer_draft_stale (409) で再確認を求める
                mid2, draft_id2, _ = await _setup_pending_hold()
                db.add_utterance(mid2, text="追加の発言です", speaker="田中", source="stt")

                def _fake_regen_complete(meeting_id, role, messages, **kwargs):
                    user_c = messages[-1]["content"]
                    if "【対象区間】" in user_c:
                        decisions, actions = [], []
                        if "ミドリポータル" in user_c:
                            decisions.append("ミドリポータルに決定")
                            actions.append("【佐藤】トップ画面仕様書を共有（6月10日）")
                        if "お問い合わせフォーム" in user_c:
                            decisions.append("お問い合わせフォーム2系統")
                            actions.append("【鈴木】ワイヤーフレームを提出（6月18日）")
                        if "負荷テスト" in user_c:
                            decisions.append("本番リハーサル実施")
                            actions.append("【高橋】検証環境を構築して報告（6月25日）")
                        return ({"decisions": decisions, "action_items": actions, "key_points": ["要点"]}, "gemma3:12b")
                    return (
                        {
                            "spoken_closing": "最新の完全まとめ",
                            "next_actions": [
                                "【佐藤】トップ画面仕様書を共有（6月10日）",
                                "【鈴木】ワイヤーフレームを提出（6月18日）",
                                "【高橋】検証環境を構築して報告（6月25日）",
                            ],
                        },
                        "gemma3:12b",
                    )

                with mock.patch.object(
                    agents, "_call_ollama_json_with_retry", side_effect=_fake_regen_complete
                ), mock.patch.object(
                    backend_main.audio, "synthesize_voicevox", return_value=None
                ):
                    stale_res2 = await backend_main.api_summarize(
                        mid2,
                        backend_main.SummarizeRequest(
                            use_mock=False,
                            force_complete=True,
                            draft_id=draft_id2,
                        ),
                    )
                self.assertEqual(stale_res2.status_code, 409)
                stale_body2 = json.loads(stale_res2.body.decode("utf-8"))
                self.assertEqual(stale_body2["error_code"], "summarizer_draft_stale")
                self.assertNotEqual(stale_body2["draft_id"], draft_id2)
                self.assertEqual(len(stale_body2["draft_summary"]["next_actions"]), 3)
                self.assertEqual(db.get_meeting_detail(mid2)["meeting"]["status"], "active")

                # 3. 別端末による下書き差し替え・再起動消失・draft_id不一致でも古い指示を無効にする
                mid3, draft_id3, _ = await _setup_pending_hold()
                # 別端末が再要約して別の draft_id に差し替えたケース
                backend_main._pending_summary_drafts[mid3]["draft_id"] = "other-terminal-draft-id"
                with mock.patch.object(
                    agents, "_call_ollama_json_with_retry", side_effect=_fake_regen_complete
                ), mock.patch.object(
                    backend_main.audio, "synthesize_voicevox", return_value=None
                ):
                    stale_res3 = await backend_main.api_summarize(
                        mid3,
                        backend_main.SummarizeRequest(
                            use_mock=False,
                            force_complete=True,
                            draft_id=draft_id3,
                        ),
                    )
                self.assertEqual(stale_res3.status_code, 409)
                self.assertEqual(db.get_meeting_detail(mid3)["meeting"]["status"], "active")

                # 再起動による下書き消失時
                backend_main._pending_summary_drafts.pop(mid3, None)
                with mock.patch.object(
                    agents, "_call_ollama_json_with_retry", side_effect=_fake_regen_complete
                ), mock.patch.object(
                    backend_main.audio, "synthesize_voicevox", return_value=None
                ):
                    stale_res4 = await backend_main.api_summarize(
                        mid3,
                        backend_main.SummarizeRequest(
                            use_mock=False,
                            force_complete=True,
                            draft_id=draft_id3,
                        ),
                    )
                self.assertEqual(stale_res4.status_code, 409)
                self.assertEqual(db.get_meeting_detail(mid3)["meeting"]["status"], "active")
            finally:
                sys.modules.pop("backend.main", None)

    def test_omission_detector_rejects_same_line_swap_and_changed_task_action(self) -> None:
        """本体側の欠落判定でも同一行期限入れ替えと作業内容変更を検出し、正しい3件は見逃さない（#47）。"""
        digests = [
            {"label": "パート 1/3", "action_items": ["【佐藤】トップ画面仕様書を共有（6月10日）"]},
            {"label": "パート 2/3", "action_items": ["【鈴木】ワイヤーフレームを提出（6月18日）"]},
            {"label": "パート 3/3", "action_items": ["【高橋】検証環境を構築して本番リハーサル報告（6月25日）"]},
        ]

        # 1. 同一行で期限が入れ替わったケース -> 佐藤・鈴木とも欠落候補に挙がる
        swapped_same_line = [
            "【佐藤】トップ画面仕様書を共有（6月18日）、【鈴木】ワイヤーフレームを提出（6月10日）",
            "【高橋】検証環境を構築して本番リハーサル報告（6月25日）",
        ]
        omitted_swap = agents._find_suspected_omitted_chunk_actions(digests, swapped_same_line)
        omitted_swap_items = {it["action_item"] for it in omitted_swap}
        self.assertIn("【佐藤】トップ画面仕様書を共有（6月10日）", omitted_swap_items)
        self.assertIn("【鈴木】ワイヤーフレームを提出（6月18日）", omitted_swap_items)

        # 2. 作業対象・動作が「トップ画面を廃止」に変わったケース -> 佐藤が欠落候補に挙がる
        changed_action = [
            "【佐藤】トップ画面を廃止（6月10日）",
            "【鈴木】ワイヤーフレームを提出（6月18日）",
            "【高橋】検証環境を構築して本番リハーサル報告（6月25日）",
        ]
        omitted_changed = agents._find_suspected_omitted_chunk_actions(digests, changed_action)
        self.assertEqual(len(omitted_changed), 1)
        self.assertIn("佐藤", omitted_changed[0]["action_item"])

        # 3. 正しい3件は欠落候補0件
        valid = [
            "【佐藤】トップ画面仕様書を共有（6月10日）",
            "【鈴木】ワイヤーフレームを提出（6月18日）",
            "【高橋】検証環境を構築して本番リハーサル報告（6月25日）",
        ]
        self.assertEqual(agents._find_suspected_omitted_chunk_actions(digests, valid), [])

    async def test_negated_action_is_rejected_and_blocks_completion_while_normal_forms_pass(
        self,
    ) -> None:
        """否定文で作業意味が反転した場合は本体・api_summarizeともに保留し、意味不変の正常例は通過する（PR#64 ①）。"""
        digests = [
            {"label": "パート 1/3", "action_items": ["【佐藤】トップ画面仕様書を共有（6月10日）"]},
            {"label": "パート 2/3", "action_items": ["【鈴木】ワイヤーフレームを提出（6月18日）"]},
            {"label": "パート 3/3", "action_items": ["【高橋】検証環境を構築して報告（6月25日）"]},
        ]

        # 否定反転例: 共有しない/共有しなくてよい/共有を取り消す/提出しない/提出は不要/提出しなくてよい/提出を取り消す/削除する
        negated_cases = [
            (
                "佐藤",
                [
                    "【佐藤】トップ画面仕様書を共有しない（6月10日）",
                    "【鈴木】ワイヤーフレームを提出（6月18日）",
                    "【高橋】検証環境を構築して報告（6月25日）",
                ],
            ),
            (
                "佐藤",
                [
                    "【佐藤】トップ画面仕様書を共有しなくてよい（6月10日）",
                    "【鈴木】ワイヤーフレームを提出（6月18日）",
                    "【高橋】検証環境を構築して報告（6月25日）",
                ],
            ),
            (
                "佐藤",
                [
                    "【佐藤】トップ画面仕様書の共有を取り消す（6月10日）",
                    "【鈴木】ワイヤーフレームを提出（6月18日）",
                    "【高橋】検証環境を構築して報告（6月25日）",
                ],
            ),
            (
                "佐藤",
                [
                    "【佐藤】共有予定のトップ画面仕様書を削除する（6月10日）",
                    "【鈴木】ワイヤーフレームを提出（6月18日）",
                    "【高橋】検証環境を構築して報告（6月25日）",
                ],
            ),
            (
                "鈴木",
                [
                    "【佐藤】トップ画面仕様書を共有（6月10日）",
                    "【鈴木】ワイヤーフレームを提出しない（6月18日）",
                    "【高橋】検証環境を構築して報告（6月25日）",
                ],
            ),
            (
                "鈴木",
                [
                    "【佐藤】トップ画面仕様書を共有（6月10日）",
                    "【鈴木】ワイヤーフレームの提出は不要（6月18日）",
                    "【高橋】検証環境を構築して報告（6月25日）",
                ],
            ),
            (
                "鈴木",
                [
                    "【佐藤】トップ画面仕様書を共有（6月10日）",
                    "【鈴木】ワイヤーフレームを提出しなくてよい（6月18日）",
                    "【高橋】検証環境を構築して報告（6月25日）",
                ],
            ),
            (
                "鈴木",
                [
                    "【佐藤】トップ画面仕様書を共有（6月10日）",
                    "【鈴木】ワイヤーフレームの提出を取り消す（6月18日）",
                    "【高橋】検証環境を構築して報告（6月25日）",
                ],
            ),
        ]
        for expected_owner, candidate_actions in negated_cases:
            with self.subTest(expected_owner=expected_owner, actions=candidate_actions):
                omitted = agents._find_suspected_omitted_chunk_actions(digests, candidate_actions)
                self.assertTrue(
                    any(expected_owner in it["action_item"] for it in omitted),
                    msg=f"expected omission for {expected_owner}, got {omitted}",
                )

        # 意味が変わらない正常例（連体修飾に「不要」「削除」を含む肯定共有、敬体、義務表現など）
        for normal_actions in (
            [
                "【佐藤】不要な項目を削除したトップ画面仕様書を共有する（6月10日）",
                "【鈴木】ワイヤーフレームを提出する（6月18日）",
                "【高橋】検証環境を構築して報告（6月25日）",
            ],
            [
                "【佐藤】トップ画面仕様書を共有します（6月10日）",
                "【鈴木】ワイヤーフレームを提出する（6月18日）",
                "【高橋】抜け漏れがないか確認し検証環境を構築して報告（6月25日）",
            ],
            [
                "【佐藤】トップ画面仕様書を共有しなければならない（6月10日）",
                "【鈴木】ワイヤーフレームを提出する（6月18日）",
                "【高橋】検証環境を構築して報告（6月25日）",
            ],
        ):
            with self.subTest(normal_actions=normal_actions):
                self.assertEqual(
                    agents._find_suspected_omitted_chunk_actions(digests, normal_actions),
                    [],
                )

        # api_summarize 経由で160発言・固定LLM応答を使い、見逃し2例を含む否定反転が409保留・連体修飾肯定は200確定となること
        from tests import verify_long_meeting_summarizer as verifier

        scenario = verifier.build_synthetic_long_meeting(
            total_utterances=verifier.CHUNKED_UTTERANCES
        )

        def _create_160_meeting(title: str) -> str:
            mid = self._new_meeting(title)
            for u in scenario["utterances"]:
                db.add_utterance(mid, text=u["text"], speaker=u["speaker"], source="stt")
            db.sync_board_from_scribe(
                mid,
                {
                    "decisions": [it["content"] for it in scenario["board"]["decisions"]],
                    "requests": [],
                    "waiting_materials": [],
                    "undecided": [],
                },
            )
            return mid

        def _make_fixed_ollama(sato_final_action: str):
            def _fake_ollama(meeting_id, role, messages, **kwargs):
                user_c = messages[-1]["content"]
                if "【対象区間】" in user_c:
                    decisions, actions = [], []
                    if "ミドリポータル" in user_c:
                        decisions.append("ミドリポータルに決定")
                        actions.append("【佐藤】トップ画面仕様書を共有（6月10日）")
                    if "お問い合わせフォーム" in user_c:
                        decisions.append("お問い合わせフォーム2系統")
                        actions.append("【鈴木】ワイヤーフレームを提出（6月18日）")
                    if "負荷テスト" in user_c:
                        decisions.append("本番リハーサル実施")
                        actions.append("【高橋】検証環境を構築して報告（6月25日）")
                    return (
                        {"decisions": decisions, "action_items": actions, "key_points": ["要点"]},
                        "gemma3:12b",
                    )
                return (
                    {
                        "spoken_closing": "まとめます。",
                        "next_actions": [
                            sato_final_action,
                            "【鈴木】ワイヤーフレームを提出（6月18日）",
                            "【高橋】検証環境を構築して報告（6月25日）",
                        ],
                    },
                    "gemma3:12b",
                )

            return _fake_ollama

        try:
            import fastapi  # type: ignore  # noqa: F401
            patch_ctx = mock.patch.dict(sys.modules, {})
        except ModuleNotFoundError:
            patch_ctx = mock.patch.dict(sys.modules, _build_fastapi_stubs_for_main_tests())

        with patch_ctx:
            sys.modules.pop("backend.main", None)
            from backend import main as backend_main

            try:
                for hold_action in (
                    "【佐藤】トップ画面仕様書を共有しない（6月10日）",
                    "【佐藤】トップ画面仕様書を共有しなくてよい（6月10日）",
                    "【佐藤】トップ画面仕様書の共有を取り消す（6月10日）",
                ):
                    with self.subTest(hold_action=hold_action):
                        mid = _create_160_meeting(f"否定反転保留テスト:{hold_action}")
                        with mock.patch.object(
                            agents,
                            "_call_ollama_json_with_retry",
                            side_effect=_make_fixed_ollama(hold_action),
                        ), mock.patch.object(
                            backend_main.audio, "synthesize_voicevox", return_value=None
                        ):
                            res = await backend_main.api_summarize(
                                mid,
                                backend_main.SummarizeRequest(use_mock=False, force_complete=False),
                            )
                        self.assertEqual(res.status_code, 409)
                        body = json.loads(res.body.decode("utf-8"))
                        self.assertEqual(body["error_code"], "summarizer_omission_suspected")
                        self.assertEqual(db.get_meeting_detail(mid)["meeting"]["status"], "active")

                ok_mid = _create_160_meeting("連体修飾肯定確定テスト")
                with mock.patch.object(
                    agents,
                    "_call_ollama_json_with_retry",
                    side_effect=_make_fixed_ollama(
                        "【佐藤】不要な項目を削除したトップ画面仕様書を共有する（6月10日）"
                    ),
                ), mock.patch.object(
                    backend_main.audio, "synthesize_voicevox", return_value=None
                ):
                    ok_res = await backend_main.api_summarize(
                        ok_mid,
                        backend_main.SummarizeRequest(use_mock=False, force_complete=False),
                    )
                self.assertTrue(ok_res["is_summary"])
                self.assertEqual(db.get_meeting_detail(ok_mid)["meeting"]["status"], "completed")
            finally:
                sys.modules.pop("backend.main", None)

    def test_owner_target_slash_format_allowed_while_multi_owner_mix_still_rejected(
        self,
    ) -> None:
        """旧「【佐藤/設計】」形式を複数担当と誤認せず、実際の2人混在（【佐藤/鈴木】等）は検出し続ける（PR#64 ②）。"""
        digests = [
            {"label": "パート 1/3", "action_items": ["【佐藤/設計】トップ画面仕様書を共有（6月10日）"]},
            {"label": "パート 2/3", "action_items": ["【鈴木】ワイヤーフレームを提出（6月18日）"]},
            {"label": "パート 3/3", "action_items": ["【高橋】検証環境を構築して報告（6月25日）"]},
        ]
        # 1. 【佐藤/設計】形式でも【佐藤】統一形式でも欠落候補0件
        for ok_first in (
            "【佐藤/設計】トップ画面仕様書を共有（6月10日）",
            "【佐藤】トップ画面仕様書を共有（6月10日）",
        ):
            self.assertEqual(
                agents._find_suspected_omitted_chunk_actions(
                    digests,
                    [
                        ok_first,
                        "【鈴木】ワイヤーフレームを提出（6月18日）",
                        "【高橋】検証環境を構築して報告（6月25日）",
                    ],
                ),
                [],
            )

        # 2. 実際に2人の担当者が混在する場合は引き続き欠落検出されること
        mixed = [
            "【佐藤/鈴木】トップ画面仕様書を共有（6月10日）",
            "【高橋】検証環境を構築して報告（6月25日）",
        ]
        omitted = agents._find_suspected_omitted_chunk_actions(digests, mixed)
        self.assertGreaterEqual(len(omitted), 2)

    async def test_agenda_extend_or_switch_invalidates_draft_while_elapsed_time_alone_commits(
        self,
    ) -> None:
        """確認待ち中に議題延長・切替時は再確認を求め、時間経過のみなら同じ draft_id で確定できる（PR#64 ③）。"""
        from datetime import datetime, timezone
        from tests import verify_long_meeting_summarizer as verifier

        scenario = verifier.build_synthetic_long_meeting(
            total_utterances=verifier.CHUNKED_UTTERANCES
        )

        def _create_meeting_with_agenda(title: str) -> tuple[str, str, str]:
            created = db.create_meeting(
                project_id=self.project_id,
                title=title,
                agenda="当初10分で進捗確認予定",
                duration_minutes=30,
                carry_over=False,
                agenda_items=[
                    {"title": "進捗確認", "allocated_minutes": 10, "goal": "課題整理"},
                    {"title": "次期計画", "allocated_minutes": 20, "goal": "合意形成"},
                ],
            )
            mid = created["meeting"]["id"]
            items = created["agenda_state"]["items"]
            db.start_agenda(mid, items[0]["id"])
            for u in scenario["utterances"]:
                db.add_utterance(mid, text=u["text"], speaker=u["speaker"], source="stt")
            db.sync_board_from_scribe(
                mid,
                {
                    "decisions": [it["content"] for it in scenario["board"]["decisions"]],
                    "requests": [],
                    "waiting_materials": [],
                    "undecided": [],
                },
            )
            return mid, items[0]["id"], items[1]["id"]

        def _fake_dropping_suzuki(meeting_id, role, messages, **kwargs):
            user_c = messages[-1]["content"]
            if "【対象区間】" in user_c:
                decisions, actions = [], []
                if "ミドリポータル" in user_c:
                    decisions.append("ミドリポータルに決定")
                    actions.append("【佐藤】トップ画面仕様書を共有（6月10日）")
                if "お問い合わせフォーム" in user_c:
                    decisions.append("お問い合わせフォーム2系統")
                    actions.append("【鈴木】ワイヤーフレームを提出（6月18日）")
                if "負荷テスト" in user_c:
                    decisions.append("本番リハーサル実施")
                    actions.append("【高橋】検証環境を構築して報告（6月25日）")
                return ({"decisions": decisions, "action_items": actions, "key_points": ["要点"]}, "gemma3:12b")
            return (
                {
                    "spoken_closing": "まとめます。",
                    "next_actions": [
                        "【佐藤】トップ画面仕様書を共有（6月10日）",
                        "【高橋】検証環境を構築して報告（6月25日）",
                    ],
                },
                "gemma3:12b",
            )

        try:
            import fastapi  # type: ignore  # noqa: F401
            patch_ctx = mock.patch.dict(sys.modules, {})
        except ModuleNotFoundError:
            patch_ctx = mock.patch.dict(sys.modules, _build_fastapi_stubs_for_main_tests())

        with patch_ctx:
            sys.modules.pop("backend.main", None)
            from backend import main as backend_main

            try:
                # 1. 議題延長（10分 -> 15分）時は古い draft_id を無効化して再確認(409)にする
                mid_ext, item1_ext, _ = _create_meeting_with_agenda("延長検知テスト")
                with mock.patch.object(
                    agents, "_call_ollama_json_with_retry", side_effect=_fake_dropping_suzuki
                ), mock.patch.object(
                    backend_main.audio, "synthesize_voicevox", return_value=None
                ):
                    hold_ext = await backend_main.api_summarize(
                        mid_ext,
                        backend_main.SummarizeRequest(use_mock=False, force_complete=False),
                    )
                self.assertEqual(hold_ext.status_code, 409)
                draft_ext = json.loads(hold_ext.body.decode("utf-8"))["draft_id"]

                db.extend_agenda_item(mid_ext, item1_ext, 5)
                with mock.patch.object(
                    agents, "_call_ollama_json_with_retry", side_effect=_fake_dropping_suzuki
                ), mock.patch.object(
                    backend_main.audio, "synthesize_voicevox", return_value=None
                ):
                    retry_ext = await backend_main.api_summarize(
                        mid_ext,
                        backend_main.SummarizeRequest(
                            use_mock=False, force_complete=True, draft_id=draft_ext
                        ),
                    )
                self.assertEqual(retry_ext.status_code, 409)
                retry_ext_body = json.loads(retry_ext.body.decode("utf-8"))
                self.assertNotEqual(retry_ext_body["draft_id"], draft_ext)
                self.assertEqual(db.get_meeting_detail(mid_ext)["meeting"]["status"], "active")
                self.assertIn("予定 15分", retry_ext_body["draft_summary"]["markdown_report"])
                self.assertIn(
                    "補足メモ（会議作成時の当初予定・メモ）",
                    retry_ext_body["draft_summary"]["markdown_report"],
                )

                # 2. 議題切り替え時も古い draft_id を無効化して再確認(409)にする
                mid_adv, _, _ = _create_meeting_with_agenda("議題切替検知テスト")
                with mock.patch.object(
                    agents, "_call_ollama_json_with_retry", side_effect=_fake_dropping_suzuki
                ), mock.patch.object(
                    backend_main.audio, "synthesize_voicevox", return_value=None
                ):
                    hold_adv = await backend_main.api_summarize(
                        mid_adv,
                        backend_main.SummarizeRequest(use_mock=False, force_complete=False),
                    )
                draft_adv = json.loads(hold_adv.body.decode("utf-8"))["draft_id"]

                db.advance_agenda(mid_adv)
                with mock.patch.object(
                    agents, "_call_ollama_json_with_retry", side_effect=_fake_dropping_suzuki
                ), mock.patch.object(
                    backend_main.audio, "synthesize_voicevox", return_value=None
                ):
                    retry_adv = await backend_main.api_summarize(
                        mid_adv,
                        backend_main.SummarizeRequest(
                            use_mock=False, force_complete=True, draft_id=draft_adv
                        ),
                    )
                self.assertEqual(retry_adv.status_code, 409)
                self.assertEqual(db.get_meeting_detail(mid_adv)["meeting"]["status"], "active")

                # 3. 操作なしで時間だけが経過した場合は、同じ draft_id で再生成なしに確定できる
                t0 = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
                t1 = datetime(2026, 12, 14, 12, 2, 30, tzinfo=timezone.utc)
                with mock.patch.object(db, "_now_dt", return_value=t0):
                    mid_time, _, _ = _create_meeting_with_agenda("時間経過のみ確定テスト")
                    with mock.patch.object(
                        agents, "_call_ollama_json_with_retry", side_effect=_fake_dropping_suzuki
                    ), mock.patch.object(
                        backend_main.audio, "synthesize_voicevox", return_value=None
                    ):
                        hold_time = await backend_main.api_summarize(
                            mid_time,
                            backend_main.SummarizeRequest(use_mock=False, force_complete=False),
                        )
                    draft_time = json.loads(hold_time.body.decode("utf-8"))["draft_id"]

                with mock.patch.object(db, "_now_dt", return_value=t1), mock.patch.object(
                    agents,
                    "_call_ollama_json_with_retry",
                    side_effect=AssertionError("再生成されてはいけません"),
                ), mock.patch.object(
                    backend_main.audio, "synthesize_voicevox", return_value=None
                ):
                    ok_time = await backend_main.api_summarize(
                        mid_time,
                        backend_main.SummarizeRequest(
                            use_mock=False, force_complete=True, draft_id=draft_time
                        ),
                    )
                self.assertTrue(ok_time["is_summary"])
                self.assertEqual(db.get_meeting_detail(mid_time)["meeting"]["status"], "completed")
            finally:
                sys.modules.pop("backend.main", None)


class TestIssue55LongMeetingVerifier(unittest.TestCase):
    def test_verifier_rejects_empty_missing_middle_and_swapped_pairs_and_passes_both_modes(
        self,
    ) -> None:
        from tests import verify_long_meeting_summarizer as verifier

        chunked_scenario = verifier.build_synthetic_long_meeting(
            total_utterances=verifier.CHUNKED_UTTERANCES
        )
        markers = chunked_scenario["expected_markers"]
        valid_chunk_digests = [
            {"decisions": ["新ポータル名称はミドリポータルに決定"], "action_items": []},
            {"decisions": ["お問い合わせフォームはメール通知と管理画面一覧で決定"], "action_items": []},
            {"decisions": ["本番リハーサル・負荷テストを実施することに決定"], "action_items": []},
        ]
        valid_actions = [
            "【佐藤】トップ画面仕様書を共有（6月10日）",
            "【鈴木】ワイヤーフレームを提出（6月18日）",
            "【高橋】検証環境を構築して本番リハーサル報告（6月25日）",
        ]
        # markdown_report に正解全文が含まれていても生成結果のみで厳格判定されることを確認
        full_md_with_answers = (
            "佐藤 6月10日 トップ画面仕様書 ミドリポータル\n"
            "鈴木 6月18日 ワイヤーフレーム お問い合わせフォーム\n"
            "高橋 6月25日 検証環境 本番リハーサル"
        )

        # 1. 空配列 -> 不合格
        err_empty = verifier.evaluate_summarizer_output(
            {
                "spoken_closing": "完了",
                "next_actions": [],
                "markdown_report": full_md_with_answers,
                "summary_meta": {
                    "chunked": True,
                    "chunk_count": 3,
                    "chunk_digests": valid_chunk_digests,
                },
            },
            markers,
            expect_chunked=True,
        )
        self.assertTrue(err_empty)

        # 2. 中盤の1件（鈴木・6月18日）欠落 -> 不合格
        err_missing_mid = verifier.evaluate_summarizer_output(
            {
                "spoken_closing": "完了",
                "next_actions": [valid_actions[0], valid_actions[2]],
                "markdown_report": full_md_with_answers,
                "summary_meta": {
                    "chunked": True,
                    "chunk_count": 3,
                    "chunk_digests": valid_chunk_digests,
                },
            },
            markers,
            expect_chunked=True,
        )
        self.assertTrue(any("中盤" in e for e in err_missing_mid))

        # 3. 担当と期限の入れ替わり（佐藤=6月18日, 鈴木=6月10日） -> 不合格
        err_swapped = verifier.evaluate_summarizer_output(
            {
                "spoken_closing": "完了",
                "next_actions": [
                    "【佐藤】トップ画面仕様書を共有（6月18日）",
                    "【鈴木】ワイヤーフレームを提出（6月10日）",
                    valid_actions[2],
                ],
                "markdown_report": full_md_with_answers,
                "summary_meta": {
                    "chunked": True,
                    "chunk_count": 3,
                    "chunk_digests": valid_chunk_digests,
                },
            },
            markers,
            expect_chunked=True,
        )
        self.assertTrue(any("冒頭" in e for e in err_swapped))
        self.assertTrue(any("中盤" in e for e in err_swapped))

        # 4. 区間要約の決定事項欠落 -> 不合格
        err_missing_dec = verifier.evaluate_summarizer_output(
            {
                "spoken_closing": "完了",
                "next_actions": valid_actions,
                "markdown_report": full_md_with_answers,
                "summary_meta": {
                    "chunked": True,
                    "chunk_count": 3,
                    "chunk_digests": [valid_chunk_digests[0], valid_chunk_digests[2]],
                },
            },
            markers,
            expect_chunked=True,
        )
        self.assertTrue(any("決定事項欠落" in e for e in err_missing_dec))

        # 5. main() で next_actions: [] を返した場合は終了コード 1（不合格）になること
        with mock.patch.object(
            agents, "check_ollama", return_value={"connected": True, "models": ["gemma3:12b"]}
        ), mock.patch.object(
            agents,
            "_call_ollama_json_with_retry",
            return_value=({"spoken_closing": "完了", "next_actions": []}, "gemma3:12b"),
        ):
            self.assertEqual(verifier.main(), 1)

        # 6. main() が一括(chunked=False)・分割(chunked=True, chunk_count>=2)の両ケースを実行し正しい応答で合格(0)すること
        observed_metas: list[dict] = []

        def _fake_valid_ollama(meeting_id, role, messages, **kwargs):
            user_c = messages[-1]["content"]
            if "【対象区間】" in user_c:
                decs: list[str] = []
                acts: list[str] = []
                if "ミドリポータル" in user_c:
                    decs.append("ミドリポータルに決定")
                    acts.append(valid_actions[0])
                if "お問い合わせフォーム" in user_c:
                    decs.append("お問い合わせフォーム2系統に決定")
                    acts.append(valid_actions[1])
                if "負荷テスト" in user_c:
                    decs.append("本番リハーサル実施に決定")
                    acts.append(valid_actions[2])
                return (
                    {"decisions": decs, "action_items": acts, "key_points": ["要点"]},
                    "gemma3:12b",
                )
            return (
                {"spoken_closing": "すべて整理しました。", "next_actions": valid_actions},
                "gemma3:12b",
            )

        orig_eval = verifier.evaluate_summarizer_output

        def _spy_eval(res, expected_markers, *, expect_chunked):
            observed_metas.append(dict(res.get("summary_meta") or {}))
            return orig_eval(res, expected_markers, expect_chunked=expect_chunked)

        with mock.patch.object(
            agents, "check_ollama", return_value={"connected": True, "models": ["gemma3:12b"]}
        ), mock.patch.object(
            agents, "_call_ollama_json_with_retry", side_effect=_fake_valid_ollama
        ), mock.patch.object(
            verifier, "evaluate_summarizer_output", side_effect=_spy_eval
        ):
            exit_code = verifier.main()

        self.assertEqual(exit_code, 0)
        self.assertEqual(len(observed_metas), 2)
        self.assertFalse(observed_metas[0]["chunked"])
        self.assertEqual(observed_metas[0]["chunk_count"], 1)
        self.assertTrue(observed_metas[1]["chunked"])
        self.assertGreaterEqual(observed_metas[1]["chunk_count"], 2)

    def test_verifier_rejects_same_line_swap_and_changed_task_and_continues_after_timeout(
        self,
    ) -> None:
        """同一行期限入れ替え・作業内容変更を不合格にし、1ケース目失敗時も後続ケースを実行して終了コード1を返す（#55）。"""
        from tests import verify_long_meeting_summarizer as verifier

        chunked_scenario = verifier.build_synthetic_long_meeting(
            total_utterances=verifier.CHUNKED_UTTERANCES
        )
        markers = chunked_scenario["expected_markers"]
        valid_chunk_digests = [
            {"decisions": ["新ポータル名称はミドリポータルに決定"], "action_items": []},
            {"decisions": ["お問い合わせフォームはメール通知と管理画面一覧で決定"], "action_items": []},
            {"decisions": ["本番リハーサル・負荷テストを実施することに決定"], "action_items": []},
        ]
        valid_actions = [
            "【佐藤】トップ画面仕様書を共有（6月10日）",
            "【鈴木】ワイヤーフレームを提出（6月18日）",
            "【高橋】検証環境を構築して本番リハーサル報告（6月25日）",
        ]

        # 1. 1つの配列要素に佐藤・6月18日と鈴木・6月10日が混在 -> 不合格
        err_same_line_swap = verifier.evaluate_summarizer_output(
            {
                "spoken_closing": "完了",
                "next_actions": [
                    "【佐藤】トップ画面仕様書を共有（6月18日）、【鈴木】ワイヤーフレームを提出（6月10日）",
                    valid_actions[2],
                ],
                "summary_meta": {
                    "chunked": True,
                    "chunk_count": 3,
                    "chunk_digests": valid_chunk_digests,
                },
            },
            markers,
            expect_chunked=True,
        )
        self.assertTrue(any("冒頭" in e for e in err_same_line_swap))
        self.assertTrue(any("中盤" in e for e in err_same_line_swap))

        # 2. 対象名の一部（トップ画面）のみで動作・成果物が「トップ画面を廃止」に変更 -> 不合格
        err_changed_task = verifier.evaluate_summarizer_output(
            {
                "spoken_closing": "完了",
                "next_actions": [
                    "【佐藤】トップ画面を廃止（6月10日）",
                    valid_actions[1],
                    valid_actions[2],
                ],
                "summary_meta": {
                    "chunked": True,
                    "chunk_count": 3,
                    "chunk_digests": valid_chunk_digests,
                },
            },
            markers,
            expect_chunked=True,
        )
        self.assertTrue(any("冒頭" in e for e in err_changed_task))

        # 3. 正しい3件は合格
        err_ok = verifier.evaluate_summarizer_output(
            {
                "spoken_closing": "完了",
                "next_actions": valid_actions,
                "summary_meta": {
                    "chunked": True,
                    "chunk_count": 3,
                    "chunk_digests": valid_chunk_digests,
                },
            },
            markers,
            expect_chunked=True,
        )
        self.assertEqual(err_ok, [])

        # 4. 1ケース目がタイムアウト（RuntimeError）で失敗しても2ケース目を実行し、全体は終了コード1を返すこと
        executed_cases: list[tuple[int, bool]] = []

        def _fake_scenario_runner(*, total_utterances: int, expect_chunked: bool):
            executed_cases.append((total_utterances, expect_chunked))
            if not expect_chunked:
                raise RuntimeError("Ollama timeout")
            return (
                True,
                [],
                {
                    "summary_meta": {"chunked": True, "chunk_count": 3},
                },
            )

        # run_verification_scenario の例外捕捉を直接テストする
        with mock.patch.object(
            agents, "check_ollama", return_value={"connected": True, "models": ["gemma3:12b"]}
        ), mock.patch.object(
            agents,
            "run_summarizer",
            side_effect=[
                RuntimeError("90秒タイムアウト"),
                {
                    "spoken_closing": "完了",
                    "next_actions": valid_actions,
                    "summary_meta": {
                        "chunked": True,
                        "chunk_count": 3,
                        "chunk_digests": valid_chunk_digests,
                    },
                },
            ],
        ) as mocked_summarizer:
            exit_after_timeout = verifier.main()

        self.assertEqual(exit_after_timeout, 1)
        self.assertEqual(mocked_summarizer.call_count, 2)

    def test_verifier_rejects_negated_actions_and_accepts_slash_owner_target_format(
        self,
    ) -> None:
        """検証スクリプトが否定反転を不合格にし、【佐藤/設計】形式と意味不変の正常例を合格にすること（PR#64 ①・②）。"""
        from tests import verify_long_meeting_summarizer as verifier

        chunked_scenario = verifier.build_synthetic_long_meeting(
            total_utterances=verifier.CHUNKED_UTTERANCES
        )
        markers = chunked_scenario["expected_markers"]
        valid_chunk_digests = [
            {"decisions": ["新ポータル名称はミドリポータルに決定"], "action_items": []},
            {"decisions": ["お問い合わせフォームはメール通知と管理画面一覧で決定"], "action_items": []},
            {"decisions": ["本番リハーサル・負荷テストを実施することに決定"], "action_items": []},
        ]

        # 1. 「共有しない」「共有しなくてよい」「共有を取り消す」「提出しない」「削除する」はいずれも不合格
        for neg_actions, expected_seg in (
            (
                [
                    "【佐藤】トップ画面仕様書を共有しない（6月10日）",
                    "【鈴木】ワイヤーフレームを提出（6月18日）",
                    "【高橋】検証環境を構築して報告（6月25日）",
                ],
                "冒頭",
            ),
            (
                [
                    "【佐藤】トップ画面仕様書を共有しなくてよい（6月10日）",
                    "【鈴木】ワイヤーフレームを提出（6月18日）",
                    "【高橋】検証環境を構築して報告（6月25日）",
                ],
                "冒頭",
            ),
            (
                [
                    "【佐藤】トップ画面仕様書の共有を取り消す（6月10日）",
                    "【鈴木】ワイヤーフレームを提出（6月18日）",
                    "【高橋】検証環境を構築して報告（6月25日）",
                ],
                "冒頭",
            ),
            (
                [
                    "【佐藤】共有予定のトップ画面仕様書を削除する（6月10日）",
                    "【鈴木】ワイヤーフレームを提出（6月18日）",
                    "【高橋】検証環境を構築して報告（6月25日）",
                ],
                "冒頭",
            ),
            (
                [
                    "【佐藤】トップ画面仕様書を共有（6月10日）",
                    "【鈴木】ワイヤーフレームを提出しない（6月18日）",
                    "【高橋】検証環境を構築して報告（6月25日）",
                ],
                "中盤",
            ),
        ):
            errs = verifier.evaluate_summarizer_output(
                {
                    "spoken_closing": "完了",
                    "next_actions": neg_actions,
                    "summary_meta": {
                        "chunked": True,
                        "chunk_count": 3,
                        "chunk_digests": valid_chunk_digests,
                    },
                },
                markers,
                expect_chunked=True,
            )
            self.assertTrue(any(expected_seg in e for e in errs), msg=f"errs={errs}")

        # 2. 【佐藤/設計】形式や連体修飾内に「不要」「削除」を含む肯定共有などの正常表現は合格
        for ok_actions in (
            [
                "【佐藤/設計】トップ画面仕様書を共有します（6月10日）",
                "【鈴木】ワイヤーフレームを提出する（6月18日）",
                "【高橋】抜け漏れがないか確認し検証環境を構築して報告（6月25日）",
            ],
            [
                "【佐藤】不要な項目を削除したトップ画面仕様書を共有する（6月10日）",
                "【鈴木】ワイヤーフレームを提出する（6月18日）",
                "【高橋】検証環境を構築して報告（6月25日）",
            ],
        ):
            ok_errs = verifier.evaluate_summarizer_output(
                {
                    "spoken_closing": "完了",
                    "next_actions": ok_actions,
                    "summary_meta": {
                        "chunked": True,
                        "chunk_count": 3,
                        "chunk_digests": valid_chunk_digests,
                    },
                },
                markers,
                expect_chunked=True,
            )
            self.assertEqual(ok_errs, [])

        # 3. 2人の担当者（佐藤・鈴木）が混在する誤答は引き続き不合格
        mixed_errs = verifier.evaluate_summarizer_output(
            {
                "spoken_closing": "完了",
                "next_actions": [
                    "【佐藤/鈴木】トップ画面仕様書を共有（6月10日）",
                    "【高橋】検証環境を構築して報告（6月25日）",
                ],
                "summary_meta": {
                    "chunked": True,
                    "chunk_count": 3,
                    "chunk_digests": valid_chunk_digests,
                },
            },
            markers,
            expect_chunked=True,
        )
        self.assertTrue(any("冒頭" in e for e in mixed_errs))
        self.assertTrue(any("中盤" in e for e in mixed_errs))


class TestIssue57ModelsConfigNumericValidation(unittest.TestCase):
    def setUp(self) -> None:
        if config.yaml is None:
            self.skipTest("PyYAML is not installed")
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_config_path = config.CONFIG_PATH
        self._orig_warn_key = config._LAST_CONFIG_WARNING_KEY
        config._LAST_CONFIG_WARNING_KEY = None

    def tearDown(self) -> None:
        config.CONFIG_PATH = self._orig_config_path
        config._LAST_CONFIG_WARNING_KEY = self._orig_warn_key
        self._tmpdir.cleanup()

    def _load_base_models_yaml(self) -> dict:
        base_path = config.BASE_DIR / "config" / "models.yaml"
        return config.yaml.safe_load(base_path.read_text(encoding="utf-8"))

    def _write_temp_yaml(self, name: str, data: dict) -> Path:
        path = Path(self._tmpdir.name) / name
        path.write_text(
            config.yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        config.CONFIG_PATH = path
        config._LAST_CONFIG_WARNING_KEY = None
        return path

    def test_invalid_timeout_and_temperature_fallback_safely_without_runtime_exception(self) -> None:
        # 1. ollama.request_timeout_sec: bad
        cfg_bad_timeout = self._load_base_models_yaml()
        cfg_bad_timeout["ollama"]["request_timeout_sec"] = "bad"
        self._write_temp_yaml("bad_timeout.yaml", cfg_bad_timeout)

        loaded, status = config.load_models_config_with_status()
        self.assertFalse(status["ok"])
        self.assertTrue(status["used_fallback"])
        self.assertEqual(status["fallback_roles"], [])
        self.assertEqual(status["fallback_params"], {"ollama.request_timeout_sec": 90})
        self.assertTrue(
            any("ollama.request_timeout_sec" in e and "90" in e for e in status["errors"])
        )
        self.assertEqual(loaded["ollama"]["request_timeout_sec"], 90)

        model, temp, timeout, keep_alive = agents._resolve_agent_params("scribe")
        self.assertEqual(model, "qwen2.5:14b")
        self.assertEqual(temp, 0.1)
        self.assertEqual(timeout, 90)
        self.assertEqual(keep_alive, -1)

        checked = agents.check_configured_models(
            ["llama3.1:latest", "qwen2.5:14b", "gemma3:12b"],
            ollama_connected=True,
        )
        self.assertFalse(checked["roles"]["scribe"]["using_default"])
        self.assertEqual(checked["roles"]["scribe"]["model"], "qwen2.5:14b")

        # 2. agents.scribe.temperature: invalid
        cfg_bad_temp = self._load_base_models_yaml()
        cfg_bad_temp["agents"]["scribe"]["temperature"] = "invalid"
        self._write_temp_yaml("bad_temp.yaml", cfg_bad_temp)

        loaded_t, status_t = config.load_models_config_with_status()
        self.assertFalse(status_t["ok"])
        self.assertTrue(status_t["used_fallback"])
        self.assertEqual(status_t["fallback_roles"], [])
        self.assertEqual(status_t["fallback_params"], {"agents.scribe.temperature": 0.1})
        self.assertTrue(
            any("agents.scribe.temperature" in e and "0.1" in e for e in status_t["errors"])
        )
        self.assertEqual(loaded_t["agents"]["scribe"]["temperature"], 0.1)

        model_t, temp_t, timeout_t, keep_alive_t = agents._resolve_agent_params("scribe")
        self.assertEqual(model_t, "qwen2.5:14b")
        self.assertEqual(temp_t, 0.1)
        self.assertEqual(timeout_t, 90)
        self.assertEqual(keep_alive_t, -1)

    def test_numeric_boundary_values_valid_and_invalid(self) -> None:
        # 有効な境界値（keep_alive=-1/0, timeout=1/86400, temp=0/2.0 等）
        valid_cases = [
            {
                "ollama": {"request_timeout_sec": 1, "keep_alive": -1},
                "facilitator": {"temperature": 0, "cooldown_sec": 0, "silence_wait_ms": 0},
                "summarizer": {"temperature": 2.0, "num_ctx": 512, "max_input_chars": 500, "chunk_chars": 300},
            },
            {
                "ollama": {"request_timeout_sec": 86400, "keep_alive": 0},
                "facilitator": {"temperature": 2.0, "cooldown_sec": 86400, "silence_wait_ms": 600000},
                "summarizer": {"temperature": 0.0, "num_ctx": 1048576, "max_input_chars": 2000000, "chunk_chars": 2000000},
            },
        ]
        for idx, case in enumerate(valid_cases):
            data = self._load_base_models_yaml()
            data["ollama"].update(case["ollama"])
            data["agents"]["facilitator"].update(case["facilitator"])
            data["agents"]["summarizer"].update(case["summarizer"])
            self._write_temp_yaml(f"valid_boundary_{idx}.yaml", data)

            _, status = config.load_models_config_with_status()
            self.assertTrue(status["ok"], msg=f"case {idx} errors={status['errors']}")
            self.assertFalse(status["used_fallback"])
            self.assertEqual(status["fallback_params"], {})

            _, fac_temp, timeout, keep_alive = agents._resolve_agent_params("facilitator")
            self.assertEqual(timeout, case["ollama"]["request_timeout_sec"])
            self.assertEqual(keep_alive, case["ollama"]["keep_alive"])
            self.assertEqual(fac_temp, float(case["facilitator"]["temperature"]))
            limits = agents._resolve_summarizer_limits()
            self.assertEqual(limits["num_ctx"], case["summarizer"]["num_ctx"])
            self.assertEqual(limits["max_input_chars"], case["summarizer"]["max_input_chars"])
            self.assertEqual(limits["chunk_chars"], case["summarizer"]["chunk_chars"])

        # 不正な境界値（既定値へフォールバックし、推論パラメータ取得で例外が出ない）
        invalid_cases = [
            ("ollama", "keep_alive", -2, -1),
            ("ollama", "keep_alive", "5m", -1),
            ("ollama", "keep_alive", False, -1),
            ("ollama", "request_timeout_sec", 0, 90),
            ("ollama", "request_timeout_sec", True, 90),
            ("ollama", "request_timeout_sec", 1.5, 90),
            ("agents.facilitator", "temperature", -0.1, 0.4),
            ("agents.facilitator", "temperature", 2.1, 0.4),
            ("agents.facilitator", "temperature", True, 0.4),
            ("agents.facilitator", "temperature", None, 0.4),
            ("agents.facilitator", "cooldown_sec", -1, 300),
            ("agents.facilitator", "silence_wait_ms", "fast", 2500),
            ("agents.summarizer", "num_ctx", 511, 8192),
            ("agents.summarizer", "num_ctx", "8192", 8192),
            ("agents.summarizer", "max_input_chars", 499, 12000),
            ("agents.summarizer", "chunk_chars", 299, 4500),
        ]
        for idx, (section, key, bad_val, expected_default) in enumerate(invalid_cases):
            data = self._load_base_models_yaml()
            if section == "ollama":
                data["ollama"][key] = bad_val
                full_key = f"ollama.{key}"
            else:
                role = section.split(".", 1)[1]
                data["agents"][role][key] = bad_val
                full_key = f"agents.{role}.{key}"

            self._write_temp_yaml(f"invalid_boundary_{idx}.yaml", data)
            loaded, status = config.load_models_config_with_status()
            self.assertFalse(status["ok"], msg=f"{full_key}={bad_val!r} should fail")
            self.assertTrue(status["used_fallback"])
            self.assertEqual(status["fallback_params"].get(full_key), expected_default)
            self.assertTrue(any(full_key in e for e in status["errors"]))

            # どのケースでも推論パラメータ取得で ValueError / TypeError が出ないこと
            for role in ("facilitator", "scribe", "summarizer"):
                model, temp, timeout, keep_alive = agents._resolve_agent_params(role)
                self.assertTrue(model)
                self.assertIsInstance(temp, float)
                self.assertIsInstance(timeout, int)
                self.assertIsInstance(keep_alive, int)
            limits = agents._resolve_summarizer_limits()
            self.assertGreaterEqual(limits["num_ctx"], 512)
            self.assertGreaterEqual(limits["max_input_chars"], 500)
            self.assertGreaterEqual(limits["chunk_chars"], 300)
            if section == "ollama":
                self.assertEqual(loaded["ollama"][key], expected_default)
            else:
                role = section.split(".", 1)[1]
                self.assertEqual(loaded["agents"][role][key], expected_default)

    def test_huge_integer_temperature_does_not_raise_overflow_error(self) -> None:
        """temperature に350桁の正負整数を指定しても OverflowError を出さず安全に既定値へ戻す（#61）。"""
        huge_pos = int("9" * 350)
        huge_neg = -huge_pos
        for label, bad_temp in (("huge_pos", huge_pos), ("huge_neg", huge_neg)):
            with self.subTest(case=label):
                data = self._load_base_models_yaml()
                data["agents"]["scribe"]["temperature"] = bad_temp
                self._write_temp_yaml(f"{label}_temp.yaml", data)

                loaded, status = config.load_models_config_with_status()
                self.assertFalse(status["ok"])
                self.assertTrue(status["used_fallback"])
                self.assertEqual(status["fallback_roles"], [])
                self.assertEqual(status["fallback_params"], {"agents.scribe.temperature": 0.1})
                self.assertTrue(
                    any("agents.scribe.temperature" in e and "0.1" in e for e in status["errors"])
                )
                self.assertEqual(loaded["agents"]["scribe"]["model"], "qwen2.5:14b")
                self.assertEqual(loaded["agents"]["scribe"]["temperature"], 0.1)

                model, temp, timeout, keep_alive = agents._resolve_agent_params("scribe")
                self.assertEqual(model, "qwen2.5:14b")
                self.assertEqual(temp, 0.1)
                self.assertEqual(timeout, 90)
                self.assertEqual(keep_alive, -1)

        # 有効な境界値（0, 0.0, 2, 2.0）は引き続き正常扱い
        for valid_temp in (0, 0.0, 2, 2.0):
            data = self._load_base_models_yaml()
            data["agents"]["scribe"]["temperature"] = valid_temp
            self._write_temp_yaml(f"valid_edge_{valid_temp}.yaml", data)
            loaded_ok, status_ok = config.load_models_config_with_status()
            self.assertTrue(status_ok["ok"])
            self.assertEqual(loaded_ok["agents"]["scribe"]["temperature"], float(valid_temp))


class TestIssue59BoardVersionStrictValidation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        self._orig_videos_dir = config.VIDEOS_DIR
        self._orig_models_dir = config.MODELS_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        config.VIDEOS_DIR = Path(self._tmpdir.name) / "videos"
        config.MODELS_DIR = Path(self._tmpdir.name) / "models"
        db.init_db()
        project = db.create_project("Issue59検証案件", "テスト社")
        created = db.create_meeting(
            project_id=project["id"],
            title="Issue59会議",
            agenda="版型厳格化検証",
            duration_minutes=30,
            carry_over=False,
        )
        self.meeting_id = created["meeting"]["id"]

    async def asyncTearDown(self) -> None:
        config.DATA_DIR = self._orig_data_dir
        config.VIDEOS_DIR = self._orig_videos_dir
        config.MODELS_DIR = self._orig_models_dir
        self._tmpdir.cleanup()

    async def test_db_and_endpoint_handlers_reject_non_positive_or_non_int_expected_version(self) -> None:
        db.upsert_manual_board_item(
            self.meeting_id,
            category="decisions",
            content="公開日は15日",
            is_locked=True,
            expected_version=None,
        )
        item = db.get_meeting_detail(self.meeting_id)["board"]["decisions"][0]
        self.assertEqual(item["version"], 1)

        invalid_values = [
            True,
            False,
            1.0,
            1.5,
            "1",
            "true",
            "false",
            0,
            -1,
            db.MAX_EXPECTED_VERSION + 1,
        ]
        for bad in invalid_values:
            with self.assertRaises(ValueError):
                db.upsert_manual_board_item(
                    self.meeting_id,
                    category="decisions",
                    content="不正更新",
                    item_id=item["id"],
                    expected_version=bad,  # type: ignore[arg-type]
                )
            with self.assertRaises(ValueError):
                db.delete_board_item(
                    self.meeting_id,
                    item["id"],
                    expected_version=bad,  # type: ignore[arg-type]
                )

        stubs = _build_fastapi_stubs_for_main_tests()
        patch_ctx = mock.patch.dict(sys.modules, stubs)
        with patch_ctx:
            sys.modules.pop("backend.main", None)
            sys.modules.pop("backend.auth", None)
            from backend import main as backend_main

            try:
                for bad in invalid_values:
                    with self.assertRaises(backend_main.HTTPException) as patch_exc:
                        await backend_main.api_patch_board_item(
                            self.meeting_id,
                            backend_main.BoardItemPatchRequest(
                                item_id=item["id"],
                                category="decisions",
                                content="公開日は17日",
                                is_locked=True,
                                expected_version=bad,
                            ),
                        )
                    self.assertEqual(patch_exc.exception.status_code, 400)

                invalid_delete_values = [
                    True,
                    False,
                    1.0,
                    1.5,
                    "1.0",
                    "1.5",
                    "true",
                    "false",
                    "0",
                    "-1",
                    0,
                    -1,
                    db.MAX_EXPECTED_VERSION + 1,
                    str(db.MAX_EXPECTED_VERSION + 1),
                ]
                for bad_del in invalid_delete_values:
                    with self.assertRaises(backend_main.HTTPException) as del_exc:
                        await backend_main.api_delete_board_item(
                            self.meeting_id,
                            item["id"],
                            expected_version=bad_del,  # type: ignore[arg-type]
                        )
                    self.assertEqual(del_exc.exception.status_code, 400)

                current = db.get_meeting_detail(self.meeting_id)["board"]["decisions"][0]
                self.assertEqual(current["content"], "公開日は15日")
                self.assertEqual(current["version"], 1)
            finally:
                sys.modules.pop("backend.main", None)
                sys.modules.pop("backend.auth", None)

    async def test_real_fastapi_http_patch_and_delete_expected_version_validation(self) -> None:
        has_real_fastapi = (
            importlib.util.find_spec("fastapi") is not None
            and importlib.util.find_spec("pydantic") is not None
        )
        if not has_real_fastapi:
            self.skipTest("fastapi/pydantic not installed in host Python")

        orig_dist_dir = config.FRONTEND_DIST_DIR
        config.FRONTEND_DIST_DIR = Path(self._tmpdir.name) / "missing_dist"
        sys.modules.pop("backend.main", None)
        sys.modules.pop("backend.auth", None)

        from backend import auth as real_auth, main as real_main

        try:
            token = real_auth.create_session_token()
            cookie_hdr = (
                b"cookie",
                f"{real_auth.COOKIE_NAME}={token}".encode("utf-8"),
            )

            async def _call_asgi(
                method: str,
                path: str,
                *,
                query: str = "",
                raw_body: bytes = b"",
            ) -> tuple[int, dict]:
                sent: list[dict] = []
                req_sent = False

                async def receive() -> dict:
                    nonlocal req_sent
                    if not req_sent:
                        req_sent = True
                        return {"type": "http.request", "body": raw_body, "more_body": False}
                    return {"type": "http.disconnect"}

                async def send(msg: dict) -> None:
                    sent.append(msg)

                scope = {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": method,
                    "scheme": "http",
                    "path": path,
                    "raw_path": path.encode("utf-8"),
                    "query_string": query.encode("utf-8"),
                    "headers": [
                        cookie_hdr,
                        (b"content-type", b"application/json"),
                    ],
                }
                await real_main.app(scope, receive, send)
                status = next(
                    m["status"] for m in sent if m["type"] == "http.response.start"
                )
                body_bytes = b"".join(
                    m.get("body", b"") for m in sent if m["type"] == "http.response.body"
                )
                return status, json.loads(body_bytes.decode("utf-8"))

            patch_path = f"/api/meetings/{self.meeting_id}/board-items"

            # 1. 新規追加は expected_version 省略で登録でき、version=1
            st_add, body_add = await _call_asgi(
                "PATCH",
                patch_path,
                raw_body=json.dumps(
                    {
                        "category": "decisions",
                        "content": "公開日は15日",
                        "is_locked": True,
                    }
                ).encode("utf-8"),
            )
            self.assertEqual(st_add, 200)
            item = body_add["board"]["decisions"][0]
            item_id = item["id"]
            self.assertEqual(item["version"], 1)

            # 2. 既存項目更新で true / false / 小数 / 数値文字列 / 0 / 負数 / 64bit上限+1 を拒否し内容・版を維持
            for bad_raw in (
                "true",
                "false",
                "1.0",
                "1.5",
                '"1"',
                "0",
                "-1",
                str(db.MAX_EXPECTED_VERSION + 1),
            ):
                payload = (
                    f'{{"item_id": {json.dumps(item_id)}, '
                    f'"category": "decisions", '
                    f'"content": "公開日は17日", '
                    f'"is_locked": true, '
                    f'"expected_version": {bad_raw}}}'
                ).encode("utf-8")
                st_bad, _ = await _call_asgi("PATCH", patch_path, raw_body=payload)
                self.assertEqual(st_bad, 400, msg=f"expected_version={bad_raw} should be 400")
                cur_item = db.get_meeting_detail(self.meeting_id)["board"]["decisions"][0]
                self.assertEqual(cur_item["content"], "公開日は15日")
                self.assertEqual(cur_item["version"], 1)

            # 2b. 有効範囲の上限値（9223372036854775807）で版不一致なら HTTP 409 を返しデータを変更しない（#62）
            st_max_patch, body_max_patch = await _call_asgi(
                "PATCH",
                patch_path,
                raw_body=json.dumps(
                    {
                        "item_id": item_id,
                        "category": "decisions",
                        "content": "公開日は17日",
                        "is_locked": True,
                        "expected_version": db.MAX_EXPECTED_VERSION,
                    }
                ).encode("utf-8"),
            )
            self.assertEqual(st_max_patch, 409)
            self.assertEqual(body_max_patch["error_code"], "board_item_version_conflict")

            # 3. 最新版 1 の更新は成功し version=2 になる
            st_ok, body_ok = await _call_asgi(
                "PATCH",
                patch_path,
                raw_body=json.dumps(
                    {
                        "item_id": item_id,
                        "category": "decisions",
                        "content": "公開日は17日",
                        "is_locked": True,
                        "expected_version": 1,
                    }
                ).encode("utf-8"),
            )
            self.assertEqual(st_ok, 200)
            self.assertEqual(body_ok["board"]["decisions"][0]["content"], "公開日は17日")
            self.assertEqual(body_ok["board"]["decisions"][0]["version"], 2)

            # 4. 古い版 1 の再更新は従来どおり HTTP 409
            st_stale, body_stale = await _call_asgi(
                "PATCH",
                patch_path,
                raw_body=json.dumps(
                    {
                        "item_id": item_id,
                        "category": "decisions",
                        "content": "公開日は18日",
                        "is_locked": True,
                        "expected_version": 1,
                    }
                ).encode("utf-8"),
            )
            self.assertEqual(st_stale, 409)
            self.assertEqual(body_stale["error_code"], "board_item_version_conflict")

            # 5. DELETE のクエリパラメータも真偽値・小数・64bit上限超過等を拒否し、上限値不一致は409、最新版 2 では成功する
            del_path = f"/api/meetings/{self.meeting_id}/board-items/{item_id}"
            for bad_q in (
                "expected_version=true",
                "expected_version=false",
                "expected_version=1.0",
                "expected_version=1.5",
                "expected_version=0",
                f"expected_version={db.MAX_EXPECTED_VERSION + 1}",
            ):
                st_del_bad, _ = await _call_asgi("DELETE", del_path, query=bad_q)
                self.assertEqual(st_del_bad, 400, msg=f"{bad_q} should be 400")
                self.assertEqual(
                    len(db.get_meeting_detail(self.meeting_id)["board"]["decisions"]),
                    1,
                )

            st_del_max, body_del_max = await _call_asgi(
                "DELETE", del_path, query=f"expected_version={db.MAX_EXPECTED_VERSION}"
            )
            self.assertEqual(st_del_max, 409)
            self.assertEqual(body_del_max["error_code"], "board_item_version_conflict")

            st_del_ok, body_del_ok = await _call_asgi(
                "DELETE", del_path, query="expected_version=2"
            )
            self.assertEqual(st_del_ok, 200)
            self.assertEqual(body_del_ok["board"]["decisions"], [])
        finally:
            config.FRONTEND_DIST_DIR = orig_dist_dir
            sys.modules.pop("backend.main", None)
            sys.modules.pop("backend.auth", None)


class _FakeUrllibResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeUrllibResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class TestIssue40StrictScribeDeltaAndRetry(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        self._orig_videos_dir = config.VIDEOS_DIR
        self._orig_models_dir = config.MODELS_DIR
        config.DATA_DIR = Path(self._tmpdir.name)
        config.VIDEOS_DIR = Path(self._tmpdir.name) / "videos"
        config.MODELS_DIR = Path(self._tmpdir.name) / "models"
        db.init_db()
        project = db.create_project("Issue40厳格検証案件", "テスト社")
        self.project_id = project["id"]
        self.events: list[tuple[str, str, dict]] = []

        async def _capture_broadcast(mid: str, event: str, payload: dict) -> None:
            self.events.append((mid, event, payload))

        self.coordinator = scribe_queue.MeetingScribeCoordinator(
            broadcast_fn=_capture_broadcast,
            debounce_seconds=0.0,
        )

    async def asyncTearDown(self) -> None:
        for m in db.list_meetings(self.project_id):
            await self.coordinator.wait_for_meeting(m["id"], timeout=2.0)
        config.DATA_DIR = self._orig_data_dir
        config.VIDEOS_DIR = self._orig_videos_dir
        config.MODELS_DIR = self._orig_models_dir
        self._tmpdir.cleanup()

    async def test_legacy_response_retries_to_valid_delta_and_preserves_manual_operations(
        self,
    ) -> None:
        """旧形式応答後に再試行で有効4配列を受理し、推論中の手動削除・修正保護・保護を維持しつつ新規項目を1回だけ追加する。"""
        for mode in ("async", "sync"):
            for manual_action in ("delete", "edit_and_lock", "lock_only"):
                with self.subTest(mode=mode, manual_action=manual_action):
                    created = db.create_meeting(
                        project_id=self.project_id,
                        title=f"Issue40旧形式再試行-{mode}-{manual_action}",
                        agenda="公開日確認",
                        duration_minutes=30,
                        carry_over=False,
                    )
                    mid = created["meeting"]["id"]
                    board = db.sync_board_from_scribe(
                        mid,
                        {
                            "decisions": ["公開日 15日"],
                            "requests": [],
                            "waiting_materials": [],
                            "undecided": [],
                        },
                    )
                    target_id = board["decisions"][0]["id"]
                    utt = db.add_utterance(
                        mid,
                        "公開日 15日から16日へ変更、担当は田中で決定しました",
                        "参加者",
                        "stt",
                    )

                    started = threading.Event()
                    release = threading.Event()
                    seen_requests: list[dict] = []

                    def _fake_urlopen(req, timeout=None):
                        body = json.loads(req.data.decode("utf-8"))
                        seen_requests.append(body)
                        call_idx = len(seen_requests)
                        if call_idx == 1:
                            started.set()
                            release.wait(timeout=3.0)
                            return _FakeUrllibResponse(
                                {
                                    "message": {
                                        "content": json.dumps(
                                            {"decisions": ["公開日 16日", "担当は田中"]},
                                            ensure_ascii=False,
                                        )
                                    }
                                }
                            )
                        return _FakeUrllibResponse(
                            {
                                "message": {
                                    "content": json.dumps(
                                        {
                                            "add": [{"category": "decisions", "content": "担当は田中"}],
                                            "move": [],
                                            "update": [{"id": "B1", "content": "公開日 16日"}],
                                            "remove": [],
                                        },
                                        ensure_ascii=False,
                                    )
                                }
                            }
                        )

                    with mock.patch.object(urllib.request, "urlopen", side_effect=_fake_urlopen):
                        if mode == "async":
                            self.coordinator.enqueue(
                                meeting_id=mid,
                                utterance=utt,
                                model=None,
                                use_mock=False,
                            )
                            task = None
                        else:
                            task = asyncio.create_task(
                                self.coordinator.run_sync_scribe(
                                    meeting_id=mid,
                                    utterance=utt,
                                    model=None,
                                    use_mock=False,
                                    broadcast_board=True,
                                )
                            )

                        while not started.is_set():
                            await asyncio.sleep(0.01)

                        if manual_action == "delete":
                            db.delete_board_item(mid, target_id, expected_version=1)
                        elif manual_action == "edit_and_lock":
                            db.upsert_manual_board_item(
                                mid,
                                category="decisions",
                                content="公開日 17日",
                                item_id=target_id,
                                is_locked=True,
                                expected_version=1,
                            )
                        else:
                            db.upsert_manual_board_item(
                                mid,
                                category="decisions",
                                content="公開日 15日",
                                item_id=target_id,
                                is_locked=True,
                                expected_version=1,
                            )

                        release.set()
                        if mode == "async":
                            self.assertTrue(
                                await self.coordinator.wait_for_meeting(mid, timeout=3.0)
                            )
                        else:
                            assert task is not None
                            await task

                    # 初回(旧形式) + 再試行1回(有効4配列) = 2回呼び出し、2回目に再回答フィードバック付き
                    self.assertEqual(len(seen_requests), 2)
                    retry_feedback = seen_requests[1]["messages"][-1]["content"]
                    self.assertIn("旧形式", retry_feedback)
                    self.assertIn("add", retry_feedback)
                    self.assertIn("B1", retry_feedback)

                    final_decisions = [
                        it["content"]
                        for it in db.get_meeting_detail(mid)["board"]["decisions"]
                    ]
                    if manual_action == "delete":
                        self.assertEqual(final_decisions, ["担当は田中"])
                    elif manual_action == "edit_and_lock":
                        self.assertEqual(final_decisions, ["公開日 17日", "担当は田中"])
                    else:
                        self.assertEqual(final_decisions, ["公開日 15日", "担当は田中"])

    async def test_invalid_responses_max_three_attempts_persist_failure_block_and_recover(
        self,
    ) -> None:
        """不正応答が3回続くとボード無変更で失敗保存・通知・確定保留し、再起動後の再実行成功で確定できる（同期・非同期）。"""
        bad_payloads = [
            ("legacy", {"decisions": ["公開日 16日"]}),
            ("empty_object", {}),
            (
                "unknown_id",
                {"add": [], "move": [], "update": [{"id": "B99", "content": "不正"}], "remove": []},
            ),
            (
                "wrong_type",
                {"add": "bad", "move": [], "update": [], "remove": []},
            ),
        ]

        for mode in ("async", "sync"):
            for label, bad_payload in bad_payloads:
                with self.subTest(mode=mode, label=label):
                    self.events.clear()
                    created = db.create_meeting(
                        project_id=self.project_id,
                        title=f"Issue40失敗永続化-{mode}-{label}",
                        agenda="公開日確認",
                        duration_minutes=30,
                        carry_over=False,
                    )
                    mid = created["meeting"]["id"]
                    db.sync_board_from_scribe(
                        mid,
                        {
                            "decisions": ["公開日 15日"],
                            "requests": [],
                            "waiting_materials": [],
                            "undecided": [],
                        },
                    )
                    utt = db.add_utterance(
                        mid,
                        "担当は田中さんに決定しました",
                        "参加者",
                        "stt",
                    )

                    bad_calls = 0

                    def _fake_always_bad(req, timeout=None):
                        nonlocal bad_calls
                        bad_calls += 1
                        return _FakeUrllibResponse(
                            {"message": {"content": json.dumps(bad_payload, ensure_ascii=False)}}
                        )

                    with mock.patch.object(urllib.request, "urlopen", side_effect=_fake_always_bad):
                        if mode == "async":
                            self.coordinator.enqueue(
                                meeting_id=mid,
                                utterance=utt,
                                model=None,
                                use_mock=False,
                            )
                            self.assertTrue(
                                await self.coordinator.wait_for_meeting(mid, timeout=3.0)
                            )
                        else:
                            with self.assertRaises(agents.InvalidScribeResponseError):
                                await self.coordinator.run_sync_scribe(
                                    meeting_id=mid,
                                    utterance=utt,
                                    model=None,
                                    use_mock=False,
                                    broadcast_board=True,
                                )

                    # 初回を含め最大3回で打ち切られ、二重リトライしないこと
                    self.assertEqual(bad_calls, 3)

                    # ボード内容が変わらず、失敗ジョブが永続化され、scribe.error が通知されていること
                    detail_failed = db.get_meeting_detail(mid)
                    self.assertEqual(
                        [it["content"] for it in detail_failed["board"]["decisions"]],
                        ["公開日 15日"],
                    )
                    summary = db.get_scribe_job_summary(mid)
                    self.assertEqual(summary["failed_count"], 1)
                    self.assertTrue(
                        any(ev_mid == mid and ev_name == "scribe.error" for ev_mid, ev_name, _ in self.events)
                    )

                    # プロセス再起動を模擬しても未反映失敗を検知し、会議確定が保留されること
                    restarted = scribe_queue.MeetingScribeCoordinator(debounce_seconds=0.0)
                    self.assertEqual(restarted.failed_count(mid), 1)
                    with mock.patch.object(urllib.request, "urlopen", side_effect=_fake_always_bad):
                        with self.assertRaises(scribe_queue.ScribeNotReadyError) as not_ready:
                            await restarted.ensure_ready_for_summarize(mid, timeout=2.0)
                        self.assertEqual(not_ready.exception.reason, "failed")
                        self.assertEqual(db.get_meeting_detail(mid)["meeting"]["status"], "active")

                    # 再実行時に有効な4配列差分が返れば成功し、会議確定できること
                    recovery_calls = 0

                    def _fake_recover(req, timeout=None):
                        nonlocal recovery_calls
                        recovery_calls += 1
                        return _FakeUrllibResponse(
                            {
                                "message": {
                                    "content": json.dumps(
                                        {
                                            "add": [{"category": "decisions", "content": "担当は田中"}],
                                            "move": [],
                                            "update": [],
                                            "remove": [],
                                        },
                                        ensure_ascii=False,
                                    )
                                }
                            }
                        )

                    with mock.patch.object(urllib.request, "urlopen", side_effect=_fake_recover):
                        await restarted.ensure_ready_for_summarize(mid, timeout=2.0)

                    self.assertEqual(recovery_calls, 1)
                    self.assertEqual(db.get_scribe_job_summary(mid)["failed_count"], 0)
                    self.assertEqual(
                        [it["content"] for it in db.get_meeting_detail(mid)["board"]["decisions"]],
                        ["公開日 15日", "担当は田中"],
                    )
                    db.complete_meeting_summary(mid, "# 議事録\n完了")
                    self.assertEqual(db.get_meeting_detail(mid)["meeting"]["status"], "completed")

    async def test_valid_empty_four_arrays_completes_without_retry(self) -> None:
        """正常な空の4配列応答は再試行せず1回で完了すること。"""
        for mode in ("async", "sync"):
            with self.subTest(mode=mode):
                created = db.create_meeting(
                    project_id=self.project_id,
                    title=f"Issue40空差分-{mode}",
                    agenda="雑談スキップ確認",
                    duration_minutes=30,
                    carry_over=False,
                )
                mid = created["meeting"]["id"]
                db.sync_board_from_scribe(
                    mid,
                    {
                        "decisions": ["公開日 15日"],
                        "requests": [],
                        "waiting_materials": [],
                        "undecided": [],
                    },
                )
                utt = db.add_utterance(
                    mid,
                    "この議題の前提条件について補足意見を述べます",
                    "参加者",
                    "stt",
                )

                calls = 0

                def _fake_empty_delta(req, timeout=None):
                    nonlocal calls
                    calls += 1
                    return _FakeUrllibResponse(
                        {
                            "message": {
                                "content": json.dumps(
                                    {"add": [], "move": [], "update": [], "remove": []},
                                    ensure_ascii=False,
                                )
                            }
                        }
                    )

                with mock.patch.object(urllib.request, "urlopen", side_effect=_fake_empty_delta):
                    if mode == "async":
                        self.coordinator.enqueue(
                            meeting_id=mid,
                            utterance=utt,
                            model=None,
                            use_mock=False,
                        )
                        self.assertTrue(
                            await self.coordinator.wait_for_meeting(mid, timeout=2.0)
                        )
                    else:
                        await self.coordinator.run_sync_scribe(
                            meeting_id=mid,
                            utterance=utt,
                            model=None,
                            use_mock=False,
                            broadcast_board=False,
                        )

                self.assertEqual(calls, 1)
                self.assertEqual(db.get_scribe_job_summary(mid)["failed_count"], 0)
                self.assertEqual(
                    [it["content"] for it in db.get_meeting_detail(mid)["board"]["decisions"]],
                    ["公開日 15日"],
                )


class TestIssue46EnvironmentAndSecurityConfig(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_data_dir = config.DATA_DIR
        self._orig_videos_dir = config.VIDEOS_DIR
        self._orig_models_dir = config.MODELS_DIR
        self._orig_env = config.APP_ENV
        self._orig_passcode = config.APP_PASSCODE
        self._orig_secret = config.APP_SECRET_KEY
        self._orig_auto = config.APP_SECRET_KEY_AUTOGENERATED
        self._orig_cookie_secure = config.SESSION_COOKIE_SECURE

    async def asyncTearDown(self) -> None:
        config.DATA_DIR = self._orig_data_dir
        config.VIDEOS_DIR = self._orig_videos_dir
        config.MODELS_DIR = self._orig_models_dir
        config.APP_ENV = self._orig_env
        config.APP_PASSCODE = self._orig_passcode
        config.APP_SECRET_KEY = self._orig_secret
        config.APP_SECRET_KEY_AUTOGENERATED = self._orig_auto
        config.SESSION_COOKIE_SECURE = self._orig_cookie_secure
        self._tmpdir.cleanup()

    async def test_local_mode_defaults_autogenerates_random_secret_and_rejects_unknown_env(self) -> None:
        cfg_default = config.resolve_security_config({})
        cfg_local = config.resolve_security_config({"APP_ENV": "local"})
        self.assertEqual(cfg_default["app_env"], "local")
        self.assertEqual(cfg_default["passcode"], "1234")
        self.assertTrue(cfg_default["secret_key_autogenerated"])
        self.assertFalse(cfg_default["session_cookie_secure"])
        self.assertGreaterEqual(len(cfg_default["secret_key"]), 32)
        self.assertNotEqual(cfg_default["secret_key"], "local-meeting-facilitator-dev-secret")
        self.assertNotEqual(cfg_default["secret_key"], cfg_local["secret_key"])

        for bad_env in ("prod", "staging", "unknown"):
            with self.assertRaises(config.SecurityConfigError):
                config.resolve_security_config({"APP_ENV": bad_env})

    async def test_lan_mode_rejects_partial_or_default_credentials_without_leaking_secrets(self) -> None:
        valid_pass = "Nagaoka!2026"
        valid_secret = secrets.token_urlsafe(32)

        # パスコードのみ不正
        for bad_pass in ("", "   ", "1234", "admin", "short7"):
            with self.assertRaises(config.SecurityConfigError) as exc_ctx:
                config.resolve_security_config(
                    {
                        "APP_ENV": "lan",
                        "APP_PASSCODE": bad_pass,
                        "APP_SECRET_KEY": valid_secret,
                    }
                )
            msg = str(exc_ctx.exception)
            self.assertIn("APP_PASSCODE", msg)
            self.assertNotIn(valid_secret, msg)
            if bad_pass.strip():
                self.assertNotIn(bad_pass, msg)

        # 署名鍵のみ不正
        for bad_secret in (
            "",
            "   ",
            "local-meeting-facilitator-dev-secret",
            "change-me-in-production-meeting-ai",
            "please-change-this-secret-key",
            "too-short-secret-value-12345",
            "a" * 40,
        ):
            with self.assertRaises(config.SecurityConfigError) as exc_ctx:
                config.resolve_security_config(
                    {
                        "APP_ENV": "lan",
                        "APP_PASSCODE": valid_pass,
                        "APP_SECRET_KEY": bad_secret,
                    }
                )
            msg = str(exc_ctx.exception)
            self.assertIn("APP_SECRET_KEY", msg)
            self.assertNotIn(valid_pass, msg)
            if bad_secret.strip():
                self.assertNotIn(bad_secret, msg)

        # 正常な LAN 設定
        ok_cfg = config.resolve_security_config(
            {
                "APP_ENV": "lan",
                "APP_PASSCODE": valid_pass,
                "APP_SECRET_KEY": valid_secret,
            }
        )
        self.assertEqual(ok_cfg["app_env"], "lan")
        self.assertTrue(ok_cfg["session_cookie_secure"])
        self.assertFalse(ok_cfg["secret_key_autogenerated"])

    async def test_subprocess_startup_fails_closed_on_invalid_lan_config_without_secret_leak(self) -> None:
        probe_pass = "ProbePass12"
        probe_secret = "probe-short-secret-never-log"
        env = dict(os.environ)
        env["APP_ENV"] = "lan"
        env["APP_PASSCODE"] = probe_pass
        env["APP_SECRET_KEY"] = probe_secret
        proc = subprocess.run(
            [sys.executable, "-c", "from backend import config"],
            cwd=str(config.BASE_DIR),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        self.assertIn("SecurityConfigError", combined)
        self.assertIn("APP_SECRET_KEY", combined)
        self.assertNotIn(probe_pass, combined)
        self.assertNotIn(probe_secret, combined)

    async def test_real_fastapi_cookie_secure_and_auth_me_reflect_app_env(self) -> None:
        has_real_fastapi = (
            importlib.util.find_spec("fastapi") is not None
            and importlib.util.find_spec("pydantic") is not None
        )
        if not has_real_fastapi:
            self.skipTest("fastapi/pydantic not installed in host Python")

        config.DATA_DIR = Path(self._tmpdir.name)
        config.VIDEOS_DIR = Path(self._tmpdir.name) / "videos"
        config.MODELS_DIR = Path(self._tmpdir.name) / "models"
        orig_dist_dir = config.FRONTEND_DIST_DIR
        config.FRONTEND_DIST_DIR = Path(self._tmpdir.name) / "missing_dist"
        db.init_db()

        sys.modules.pop("backend.main", None)
        sys.modules.pop("backend.auth", None)
        from backend import main as real_main

        async def _call_asgi(
            method: str,
            path: str,
            *,
            raw_body: bytes = b"",
            headers: list[tuple[bytes, bytes]] | None = None,
        ) -> tuple[int, dict[str, list[str]], dict]:
            sent: list[dict] = []
            req_sent = False

            async def receive() -> dict:
                nonlocal req_sent
                if not req_sent:
                    req_sent = True
                    return {"type": "http.request", "body": raw_body, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(msg: dict) -> None:
                sent.append(msg)

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": method,
                "scheme": "http",
                "path": path,
                "raw_path": path.encode("utf-8"),
                "query_string": b"",
                "headers": headers or [(b"content-type", b"application/json")],
            }
            await real_main.app(scope, receive, send)
            start = next(m for m in sent if m["type"] == "http.response.start")
            resp_headers: dict[str, list[str]] = {}
            for k, v in start.get("headers", []):
                resp_headers.setdefault(k.decode("latin-1").lower(), []).append(
                    v.decode("latin-1")
                )
            body_bytes = b"".join(
                m.get("body", b"") for m in sent if m["type"] == "http.response.body"
            )
            return start["status"], resp_headers, json.loads(body_bytes.decode("utf-8"))

        try:
            # 1. local モード: Cookie に Secure を付けない
            config.apply_security_config({"APP_ENV": "local"})
            st_local, hdr_local, _ = await _call_asgi(
                "POST",
                "/api/auth/login",
                raw_body=json.dumps({"passcode": "1234"}).encode("utf-8"),
            )
            self.assertEqual(st_local, 200)
            cookie_local = "; ".join(hdr_local.get("set-cookie", []))
            self.assertIn("httponly", cookie_local.lower())
            self.assertIn("samesite=lax", cookie_local.lower())
            self.assertNotIn("; secure", cookie_local.lower())
            cookie_pair_local = cookie_local.split(";", 1)[0].encode("utf-8")
            st_me_local, _, body_me_local = await _call_asgi(
                "GET",
                "/api/auth/me",
                headers=[(b"cookie", cookie_pair_local)],
            )
            self.assertEqual(st_me_local, 200)
            self.assertTrue(body_me_local["authenticated"])
            self.assertEqual(body_me_local["app_env"], "local")

            # 2. lan モード: Cookie に Secure を付与し、app_env="lan" を返す
            lan_pass = "Nagaoka-IT-2026!"
            lan_secret = secrets.token_urlsafe(32)
            config.apply_security_config(
                {"APP_ENV": "lan", "APP_PASSCODE": lan_pass, "APP_SECRET_KEY": lan_secret}
            )
            st_lan, hdr_lan, _ = await _call_asgi(
                "POST",
                "/api/auth/login",
                raw_body=json.dumps({"passcode": lan_pass}).encode("utf-8"),
            )
            self.assertEqual(st_lan, 200)
            cookie_lan = "; ".join(hdr_lan.get("set-cookie", []))
            self.assertIn("httponly", cookie_lan.lower())
            self.assertIn("samesite=lax", cookie_lan.lower())
            self.assertIn("secure", cookie_lan.lower())
            cookie_pair_lan = cookie_lan.split(";", 1)[0].encode("utf-8")
            st_me_lan, _, body_me_lan = await _call_asgi(
                "GET",
                "/api/auth/me",
                headers=[(b"cookie", cookie_pair_lan)],
            )
            self.assertEqual(st_me_lan, 200)
            self.assertTrue(body_me_lan["authenticated"])
            self.assertEqual(body_me_lan["app_env"], "lan")
        finally:
            config.FRONTEND_DIST_DIR = orig_dist_dir
            sys.modules.pop("backend.main", None)
            sys.modules.pop("backend.auth", None)


if __name__ == "__main__":
    unittest.main()
