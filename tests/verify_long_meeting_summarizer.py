from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend import agents, config, db

SINGLE_PASS_UTTERANCES = 90
CHUNKED_UTTERANCES = 160


def build_synthetic_long_meeting(total_utterances: int = CHUNKED_UTTERANCES) -> dict[str, Any]:
    """15〜30分規模の架空長時間会議データを生成する（冒頭・中盤・終盤に決定事項/担当/作業/期限を配置）。"""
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
            {
                "id": "d-1",
                "category": "decisions",
                "content": "新ポータル名称は「ミドリポータル」に決定（担当: 佐藤 / 期限: 6月10日）",
                "is_locked": True,
                "carried_over": False,
            },
            {
                "id": "d-2",
                "category": "decisions",
                "content": "お問い合わせフォームはメール通知＋管理画面一覧で決定（担当: 鈴木 / 期限: 6月18日）",
                "is_locked": True,
                "carried_over": False,
            },
            {
                "id": "d-3",
                "category": "decisions",
                "content": "本番リハーサル・負荷テスト実施を決定（担当: 高橋 / 期限: 6月25日）",
                "is_locked": True,
                "carried_over": False,
            },
        ],
        "requests": [],
        "waiting_materials": [],
        "undecided": [],
    }

    expected_markers = [
        {
            "segment": "冒頭",
            "decision": "ミドリポータル",
            "decision_aliases": ("ミドリポータル",),
            "owner": "佐藤",
            "task_target_keywords": ("トップ画面仕様書", "仕様書"),
            "task_action_keywords": ("共有", "配布", "送付", "提示"),
            "deadline": "6月10日",
        },
        {
            "segment": "中盤",
            "decision": "お問い合わせフォーム",
            "decision_aliases": ("お問い合わせフォーム", "メール通知", "管理画面一覧"),
            "owner": "鈴木",
            "task_target_keywords": ("ワイヤーフレーム",),
            "task_action_keywords": ("提出", "納品", "送付", "共有"),
            "deadline": "6月18日",
        },
        {
            "segment": "終盤",
            "decision": "本番リハーサル",
            "decision_aliases": ("本番リハーサル", "負荷テスト"),
            "owner": "高橋",
            "task_target_keywords": ("検証環境", "本番リハーサル", "リハーサル", "負荷テスト"),
            "task_action_keywords": ("構築", "整備", "報告", "実施", "実行"),
            "deadline": "6月25日",
        },
    ]

    return {
        "title": "架空長時間会議（15〜30分相当・網羅性検証）",
        "agenda": "1. ポータル名称と仕様決定 / 2. フォーム設計 / 3. 公開前リハーサル",
        "utterances": utterances,
        "board": board,
        "expected_markers": expected_markers,
    }


def _deadline_matches_action(deadline: str, action_text: str) -> bool:
    if deadline in action_text:
        return True
    normalized = agents._normalize_action_date_tokens(action_text)
    return deadline in normalized


def evaluate_summarizer_output(
    res: dict[str, Any],
    expected_markers: list[dict[str, Any]],
    *,
    expect_chunked: bool,
) -> list[str]:
    """元の発言ログ・ボードを含む markdown_report を採点対象から外し、生成結果のみを厳格検証する（#55）。"""
    errors: list[str] = []
    meta = res.get("summary_meta")
    if not isinstance(meta, dict):
        errors.append("summary_meta が存在しません。")
        meta = {}

    actual_chunked = bool(meta.get("chunked"))
    actual_chunk_count = int(meta.get("chunk_count") or 0)
    if expect_chunked:
        if not actual_chunked or actual_chunk_count < 2:
            errors.append(
                f"分割試験で summary_meta.chunked=True かつ chunk_count>=2 が必要ですが、"
                f"chunked={actual_chunked}, chunk_count={actual_chunk_count} でした。"
            )
    else:
        if actual_chunked or actual_chunk_count != 1:
            errors.append(
                f"一括試験で summary_meta.chunked=False かつ chunk_count=1 が必要ですが、"
                f"chunked={actual_chunked}, chunk_count={actual_chunk_count} でした。"
            )

    if expect_chunked:
        raw_digests = meta.get("chunk_digests")
        chunk_decisions: list[str] = []
        if isinstance(raw_digests, list):
            for entry in raw_digests:
                if isinstance(entry, dict):
                    for dec in entry.get("decisions", []):
                        if isinstance(dec, str) and dec.strip():
                            chunk_decisions.append(dec.strip())
        for marker in expected_markers:
            aliases = tuple(marker.get("decision_aliases") or (marker["decision"],))
            if not any(
                any(alias in dec for alias in aliases)
                for dec in chunk_decisions
            ):
                errors.append(
                    f"{marker['segment']}:区間要約の決定事項欠落({marker['decision']})"
                )

    raw_actions = res.get("next_actions")
    if not isinstance(raw_actions, list) or not raw_actions:
        errors.append("next_actions が空または配列ではありません。")
        return errors

    action_lines = [str(a).strip() for a in raw_actions if isinstance(a, str) and str(a).strip()]
    all_expected_owners = {str(m["owner"]) for m in expected_markers if m.get("owner")}
    for marker in expected_markers:
        owner = str(marker["owner"])
        other_owners = all_expected_owners - {owner}
        deadline = str(marker["deadline"])
        target_keywords = tuple(
            marker.get("task_target_keywords") or marker.get("task_keywords") or (marker["decision"],)
        )
        action_keywords = tuple(marker.get("task_action_keywords") or ())

        def _line_matches_marker(line: str) -> bool:
            line_owners = agents._extract_all_action_owners(
                line, known_owners=all_expected_owners
            )
            if len(line_owners) > 1:
                return False
            if line_owners and line_owners != {owner}:
                return False
            if owner not in line:
                return False
            if any(other in line for other in other_owners if other not in owner):
                return False

            line_dates = agents._normalize_action_date_tokens(line)
            if line_dates != {deadline}:
                return False

            if not any(kw in line for kw in target_keywords):
                return False

            line_verbs = agents._extract_action_verbs(line)
            if agents._extract_predicate_destructive_verbs(line):
                return False
            if agents._is_action_negated(
                line, set(action_keywords) if action_keywords else line_verbs
            ):
                return False
            if action_keywords and not any(ak in line for ak in action_keywords):
                return False
            return True

        matched_line = any(_line_matches_marker(line) for line in action_lines)
        if not matched_line:
            errors.append(
                f"{marker['segment']}:最終アクション不一致(担当={owner}, 作業={target_keywords[0]}, 期限={deadline})"
            )

    return errors


def run_verification_scenario(
    *,
    total_utterances: int,
    expect_chunked: bool,
) -> tuple[bool, list[str], dict[str, Any] | None]:
    scenario = build_synthetic_long_meeting(total_utterances=total_utterances)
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
            try:
                res = agents.run_summarizer(
                    meeting_id=meeting_id,
                    title=scenario["title"],
                    agenda=scenario["agenda"],
                    utterances=scenario["utterances"],
                    current_board=scenario["board"],
                    use_mock=False,
                )
            except Exception as exc:
                draft = getattr(exc, "draft_result", None)
                return False, [str(exc)], draft
        finally:
            config.DATA_DIR = orig_data_dir

    errors = evaluate_summarizer_output(
        res,
        scenario["expected_markers"],
        expect_chunked=expect_chunked,
    )
    return (len(errors) == 0), errors, res


def main() -> int:
    health = agents.check_ollama()
    if not health.get("connected"):
        print(f"[SKIP] Ollama未接続のため実機検証をスキップしました: {health.get('reason')}")
        return 2

    cases = [
        ("一括要約ケース", SINGLE_PASS_UTTERANCES, False),
        ("分割統合ケース", CHUNKED_UTTERANCES, True),
    ]
    all_ok = True
    for label, utt_count, expect_chunked in cases:
        ok, errors, res = run_verification_scenario(
            total_utterances=utt_count,
            expect_chunked=expect_chunked,
        )
        meta = (res or {}).get("summary_meta") if isinstance(res, dict) else None
        print(f"[{label}] utterances={utt_count} summary_meta={meta}")
        if not ok:
            print(f"[FAIL] {label} で不備を検出しました: {errors}")
            all_ok = False
        else:
            print(f"[OK] {label}: 決定事項および担当・作業・期限の組み合わせを確認しました。")

    if not all_ok:
        return 1
    print("[OK] 一括・分割の両ケースで冒頭・中盤・終盤の網羅性を確認しました。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
