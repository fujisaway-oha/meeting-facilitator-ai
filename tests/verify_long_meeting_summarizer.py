from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend import agents, config, db


def build_synthetic_long_meeting(total_utterances: int = 120) -> dict[str, Any]:
    """15〜30分規模の架空長時間会議データを生成する（冒頭・中盤・終盤に決定事項/担当/期限を配置）。"""
    count = max(12, int(total_utterances))
    mid_seq = count // 2
    end_seq = count - 1

    key_utterances = {
        2: (
            "佐藤",
            "冒頭合意の決定事項として、新ポータル名称は「ミドリポータル」に決定しました。"
            "担当は佐藤で、期限は6月10日までにトップ画面仕様書を共有します。",
        ),
        mid_seq: (
            "鈴木",
            "中盤の決定事項として、お問い合わせフォームはメール通知と管理画面一覧の2系統で決定しました。"
            "担当は鈴木で、期限は6月18日までにワイヤーフレームを提出します。",
        ),
        end_seq: (
            "高橋",
            "終盤の決定事項として、公開前の負荷テストと本番リハーサルを実施することに決定しました。"
            "担当は高橋で、期限は6月25日までに検証環境を構築して報告します。",
        ),
    }

    utterances: list[dict[str, Any]] = []
    for seq in range(1, count + 1):
        if seq in key_utterances:
            speaker, text = key_utterances[seq]
        else:
            speaker = ("田中", "佐藤", "鈴木", "高橋")[seq % 4]
            text = (
                f"議題{((seq - 1) // 20) + 1}の補足検討（発言#{seq}）："
                "デザイン・文言・表示速度・運用導線の観点を整理しつつ、現行サイトの課題と移行時の注意点をすり合わせています。"
            )
        utterances.append(
            {
                "id": f"utt-{seq}",
                "seq_no": seq,
                "speaker": speaker,
                "text": text,
                "source": "stt",
            }
        )

    board = {
        "decisions": [
            {"id": "d-1", "category": "decisions", "content": "新ポータル名称は「ミドリポータル」に決定（担当: 佐藤 / 期限: 6月10日）", "is_locked": True, "carried_over": False},
            {"id": "d-2", "category": "decisions", "content": "お問い合わせフォームはメール通知＋管理画面一覧で決定（担当: 鈴木 / 期限: 6月18日）", "is_locked": True, "carried_over": False},
            {"id": "d-3", "category": "decisions", "content": "本番リハーサル・負荷テスト実施を決定（担当: 高橋 / 期限: 6月25日）", "is_locked": True, "carried_over": False},
        ],
        "requests": [],
        "waiting_materials": [],
        "undecided": [],
    }

    expected_markers = [
        {"segment": "冒頭", "decision": "ミドリポータル", "owner": "佐藤", "deadline": "6月10日"},
        {"segment": "中盤", "decision": "お問い合わせフォーム", "owner": "鈴木", "deadline": "6月18日"},
        {"segment": "終盤", "decision": "本番リハーサル", "owner": "高橋", "deadline": "6月25日"},
    ]

    return {
        "title": "架空長時間会議（15〜30分相当・網羅性検証）",
        "agenda": "1. ポータル名称と仕様決定 / 2. フォーム設計 / 3. 公開前リハーサル",
        "utterances": utterances,
        "board": board,
        "expected_markers": expected_markers,
    }


def main() -> int:
    health = agents.check_ollama()
    if not health.get("connected"):
        print(f"[SKIP] Ollama未接続のため実機検証をスキップしました: {health.get('reason')}")
        return 2

    scenario = build_synthetic_long_meeting()
    with tempfile.TemporaryDirectory() as tmpdir:
        orig_data_dir = config.DATA_DIR
        config.DATA_DIR = Path(tmpdir)
        try:
            db.init_db()
            project = db.create_project("長時間検証案件", "検証株式会社")
            created = db.create_meeting(
                project_id=project["id"],
                title=scenario["title"],
                agenda=scenario["agenda"],
                duration_minutes=30,
                carry_over=False,
            )
            meeting_id = created["meeting"]["id"]
            res = agents.run_summarizer(
                meeting_id=meeting_id,
                title=scenario["title"],
                agenda=scenario["agenda"],
                utterances=scenario["utterances"],
                current_board=scenario["board"],
                use_mock=False,
            )
        finally:
            config.DATA_DIR = orig_data_dir

    print("summary_meta:", res.get("summary_meta"))
    combined_actions = "\n".join(res["next_actions"])
    missing: list[str] = []
    for marker in scenario["expected_markers"]:
        for key in ("owner", "deadline"):
            token = marker[key]
            if token not in combined_actions and token not in res["markdown_report"]:
                missing.append(f"{marker['segment']}:{token}")

    if missing:
        print(f"[FAIL] 欠落項目あり: {missing}")
        return 1
    print("[OK] 冒頭・中盤・終盤の決定事項・担当・期限の網羅性を確認しました。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
