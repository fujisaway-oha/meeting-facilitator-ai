from __future__ import annotations

import json
import re
import time
import urllib.request
from typing import Any, Callable

from backend import config, db, personas


class InvalidSummarizerResponseError(RuntimeError):
    """まとめ役LLMの応答が必須項目（spoken_closing / next_actions）を満たさない場合のエラー（#42）。"""


class InvalidScribeResponseError(RuntimeError):
    """書記LLMの応答が必須4配列差分スキーマ（add/move/update/remove）を満たさない場合のエラー（#40）。"""


class SummarizerInputLimitExceededError(RuntimeError):
    """分割・圧縮後もまとめ役LLMへの入力文字数が設定上限を超過し、確定を保留すべき場合のエラー（#47）。"""

    def __init__(self, message: str, *, input_chars: int, max_input_chars: int) -> None:
        super().__init__(message)
        self.input_chars = input_chars
        self.max_input_chars = max_input_chars


class SummarizerOmissionSuspectedError(RuntimeError):
    """区間要約で検出した担当・作業・期限が最終統合結果から欠落している疑いがある場合のエラー（#47）。"""

    def __init__(
        self,
        message: str,
        *,
        suspected_omissions: list[dict[str, str]],
        draft_result: dict[str, Any],
    ) -> None:
        super().__init__(message)
        self.suspected_omissions = suspected_omissions
        self.draft_result = draft_result


class ScribeBoardResult(dict):
    """書記の出力4分類dictに、推論時DB項目ID付きの適用差分情報を付帯するコンテナ（#40）。"""

    def __init__(
        self,
        mapping: dict[str, list[str]],
        *,
        scribe_ops: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(mapping)
        self.scribe_ops = scribe_ops


def check_ollama() -> dict[str, Any]:
    url = f"{config.OLLAMA_BASE_URL}/api/tags"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=2.5) as res:
            data = json.loads(res.read().decode("utf-8"))
            models = [m.get("name", "") for m in data.get("models", []) if m.get("name")]
            return {"connected": True, "models": models, "base_url": config.OLLAMA_BASE_URL}
    except Exception as exc:
        return {"connected": False, "models": [], "reason": str(exc), "base_url": config.OLLAMA_BASE_URL}


ACTIVE_AGENT_ROLES: tuple[str, ...] = ("facilitator", "scribe", "summarizer")


def _is_ollama_model_installed(target: str, installed_models: list[str]) -> bool:
    name = target.strip()
    if not name:
        return False
    installed_set = {m.strip() for m in installed_models if m.strip()}
    if name in installed_set:
        return True
    if ":" not in name and f"{name}:latest" in installed_set:
        return True
    if name.endswith(":latest") and name[:-7] in installed_set:
        return True
    return False


def check_configured_models(
    ollama_models: list[str],
    ollama_connected: bool = True,
) -> dict[str, Any]:
    """config/models.yaml の3役割モデル設定と Ollama 側の導入状況を照合して返す。"""
    cfg, cfg_status = config.load_models_config_with_status()
    agents_cfg = cfg.get("agents", {})
    fallback_roles = set(cfg_status.get("fallback_roles", []))
    roles: dict[str, dict[str, Any]] = {}
    missing_models: list[str] = []

    for role in ACTIVE_AGENT_ROLES:
        role_cfg = agents_cfg.get(role, {}) if isinstance(agents_cfg, dict) else {}
        model_name = str(role_cfg.get("model", "llama3.1:latest")).strip() or "llama3.1:latest"
        if ollama_connected:
            available: bool | None = _is_ollama_model_installed(model_name, ollama_models)
            if not available and model_name not in missing_models:
                missing_models.append(model_name)
        else:
            available = None
        roles[role] = {
            "model": model_name,
            "available": available,
            "using_default": role in fallback_roles,
        }

    return {
        "roles": roles,
        "missing_models": missing_models,
        "config_status": cfg_status,
    }


def _resolve_agent_params(role: str, model_override: str | None = None) -> tuple[str, float, int, int]:
    cfg = config.load_models_config()
    ollama_cfg = cfg.get("ollama", {})
    role_cfg = cfg.get("agents", {}).get(role, {})
    model = (model_override or "").strip() or str(role_cfg.get("model", "llama3.1:latest"))
    temp = float(role_cfg.get("temperature", 0.2))
    timeout = int(ollama_cfg.get("request_timeout_sec", 90))
    keep_alive = int(ollama_cfg.get("keep_alive", -1))
    return model, temp, timeout, keep_alive


def _call_ollama_json_with_retry(
    meeting_id: str,
    role: str,
    messages: list[dict[str, str]],
    model_override: str | None = None,
    max_retries: int = 2,
    validator: Callable[[Any], Any] | None = None,
    options_override: dict[str, Any] | None = None,
    retry_feedback_builder: Callable[[Any, Exception], list[dict[str, str]]] | None = None,
) -> tuple[dict[str, Any], str]:
    model, temp, timeout, keep_alive = _resolve_agent_params(role, model_override)
    url = f"{config.OLLAMA_BASE_URL}/api/chat"
    last_err: Exception | None = None
    options: dict[str, Any] = {"temperature": temp}
    if options_override:
        options.update(options_override)
    attempt_messages = list(messages)

    for attempt in range(max_retries + 1):
        started = time.perf_counter()
        payload = {
            "model": model,
            "stream": False,
            "format": "json",
            "keep_alive": keep_alive,
            "options": options,
            "messages": attempt_messages,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        raw_content: Any = None
        parsed: Any = None
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                raw = json.loads(res.read().decode("utf-8"))
            raw_content = raw.get("message", {}).get("content", "{}")
            parsed = json.loads(raw_content)
            if validator is not None:
                validator(parsed)
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            db.log_agent_run(meeting_id, role, model, elapsed_ms, True)
            return parsed, model
        except Exception as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            db.log_agent_run(meeting_id, role, model, elapsed_ms, False)
            last_err = exc
            if retry_feedback_builder is not None and attempt < max_retries:
                prev_output = parsed if parsed is not None else raw_content
                attempt_messages = list(messages) + list(retry_feedback_builder(prev_output, exc))

    if isinstance(last_err, InvalidScribeResponseError):
        raise InvalidScribeResponseError(f"Ollama ({model}) の書記応答が不正です: {last_err}") from last_err
    raise RuntimeError(f"Ollama ({model}) 呼び出しに失敗しました: {last_err}")


def _plain_board(board: dict[str, list[dict[str, Any]]]) -> dict[str, list[str]]:
    return {
        cat: [item["content"] for item in board.get(cat, [])]
        for cat in db.CATEGORIES
    }


def _format_utterances(utterances: list[dict[str, Any]]) -> str:
    if not utterances:
        return "（まだ発言はありません）"
    return "\n".join(
        f"[{u.get('seq_no', '')}] {u.get('speaker', '参加者')}: {u.get('text', '')}"
        for u in utterances
    )


def _format_duration_jp(seconds: int) -> str:
    sec = max(0, int(seconds))
    mins, rem = divmod(sec, 60)
    if mins > 0 and rem > 0:
        return f"{mins}分{rem}秒"
    if mins > 0:
        return f"{mins}分"
    return f"{rem}秒"


def _format_agenda_context(agenda: str, agenda_state: dict[str, Any] | None) -> str:
    items = (agenda_state or {}).get("items") or []
    if not items:
        return agenda.strip() or "（アジェンダ未設定）"

    status_labels = {
        "pending": "未開始",
        "in_progress": "★現在進行中",
        "done": "完了",
        "skipped": "スキップ",
    }
    lines: list[str] = []
    for idx, it in enumerate(items, start=1):
        st = status_labels.get(str(it.get("status", "pending")), "未開始")
        alloc = int(it.get("allocated_minutes", 10))
        rem_sec = int(it.get("remaining_seconds", alloc * 60))
        if it.get("status") == "in_progress":
            if rem_sec >= 0:
                time_info = f"予定{alloc}分 / 残り{_format_duration_jp(rem_sec)}"
            else:
                time_info = f"予定{alloc}分 / {_format_duration_jp(abs(rem_sec))}超過"
        elif it.get("status") in ("done", "skipped"):
            time_info = f"予定{alloc}分 / 実績{_format_duration_jp(int(it.get('actual_seconds', 0)))}"
        else:
            time_info = f"予定{alloc}分"
        goal = str(it.get("goal", "")).strip()
        goal_suffix = f"（ゴール: {goal}）" if goal else ""
        lines.append(f"{idx}. [{st}] {it.get('title', '')}（{time_info}）{goal_suffix}")

    if agenda.strip():
        lines.append(f"補足メモ（会議作成時の当初予定・メモ）: {agenda.strip()}")
    return "\n".join(lines)


_KANJI_MINUTES = {
    "一分": 1,
    "二分": 2,
    "三分": 3,
    "四分": 4,
    "五分": 5,
    "六分": 6,
    "七分": 7,
    "八分": 8,
    "九分": 9,
    "十分": 10,
    "十五分": 15,
    "二十分": 20,
    "三十分": 30,
}


def detect_agenda_voice_command(text: str) -> tuple[str | None, int | None]:
    """音声発話からアジェンダ進行コマンド（開始・次の議題・延長）を検出する。"""
    t = text.strip()
    if not t:
        return None, None

    extend_markers = ("延長", "延ばし", "伸ばし", "あと", "もう")
    if any(k in t for k in extend_markers) and ("分" in t or "延長" in t or "延ば" in t or "伸ば" in t):
        m = re.search(r"(\d+)\s*分", t)
        if m:
            mins = max(1, min(120, int(m.group(1))))
            return "extend_agenda", mins
        for k_str, val in _KANJI_MINUTES.items():
            if k_str in t:
                return "extend_agenda", val
        if any(k in t for k in ("延長", "延ばし", "伸ばし")):
            return "extend_agenda", 5

    next_markers = (
        "次の議題",
        "次のテーマ",
        "次の項目",
        "次へ進",
        "次に進",
        "次に行",
        "次にい",
        "次いこ",
        "アジェンダを進",
    )
    if any(k in t for k in next_markers):
        return "next_agenda", None

    start_markers = (
        "会議を始め",
        "会議を開始",
        "打ち合わせを始め",
        "打ち合わせを開始",
        "アジェンダを始め",
        "スタートして",
    )
    if any(k in t for k in start_markers):
        return "start_agenda", None

    return None, None


_TRIVIAL_ACK_PHRASES: frozenset[str] = frozenset(
    {
        "はい",
        "ええ",
        "うん",
        "なるほど",
        "そうですね",
        "そうしましょう",
        "了解",
        "了解です",
        "了解しました",
        "承知しました",
        "承知です",
        "わかりました",
        "分かりました",
        "ありがとう",
        "ありがとうございます",
        "ありがとうございました",
        "お疲れ様です",
        "お疲れさまです",
        "お願いします",
        "よろしくお願いします",
        "失礼します",
        "すみません",
        "ごめんなさい",
    }
)

_SEMANTIC_STOPWORDS: frozenset[str] = frozenset(
    {
        "決定",
        "事項",
        "確認",
        "予定",
        "対応",
        "依頼",
        "要望",
        "検討",
        "相談",
        "内容",
        "今回",
        "次回",
        "会議",
        "進行",
        "変更",
        "追加",
        "削除",
        "修正",
        "完了",
        "開始",
        "終了",
        "合意",
        "採用",
        "提出",
        "支給",
        "送付",
        "共有",
        "未定",
        "未決",
        "保留",
        "現在",
        "以上",
        "全体",
        "方向",
        "方針",
        "案件",
        "本日",
        "今日",
        "明日",
        "来週",
        "先週",
        "今週",
        "後日",
        "担当",
        "担当者",
        "部分",
        "状況",
        "結果",
        "方法",
        "問題",
        "必要",
        "不要",
        "可能",
        "承知",
        "了解",
    }
)

_EXPLICIT_BOARD_CHANGE_INTENT_MARKERS: tuple[str, ...] = (
    "決定",
    "決まり",
    "決まった",
    "確定",
    "合意",
    "採用",
    "変更",
    "修正",
    "撤回",
    "中止",
    "取り下げ",
    "不要",
    "解決",
    "完了",
    "届いた",
    "届きまし",
    "支給済",
    "受領",
    "送付済",
    "にします",
    "にしました",
    "にしましょう",
    "としました",
    "で進め",
    "で行き",
    "でいき",
    "でok",
    "でオッケー",
    "お願いし",
    "見送り",
    "保留",
    "未定",
    "未決定",
    "確認後",
    "支給",
    "送付",
)

_DEMONSTRATIVE_MARKERS: tuple[str, ...] = (
    "それ",
    "その件",
    "その案",
    "そちら",
    "さっきの",
    "先ほどの",
    "今の件",
    "この件",
)


def _is_trivial_chitchat_or_ack(text: str) -> bool:
    t = re.sub(r"[\s　、。,.!！?？]+", "", text.strip())
    if not t:
        return True
    return t in _TRIVIAL_ACK_PHRASES


def _extract_semantic_tokens(text: str) -> set[str]:
    """日本語テキストから意味のある名詞・キーワード片を抽出する。"""
    raw_chunks = re.findall(r"[\u4e00-\u9fff]{2,}|[ァ-ヶー]{2,}|[A-Za-z0-9]{2,}", text)
    tokens: set[str] = set()
    for chunk in raw_chunks:
        norm = chunk.lower()
        if norm not in _SEMANTIC_STOPWORDS:
            tokens.add(norm)
        # 複合漢字語（例: 紹介動画, 字幕付き, 必須項目）の先頭2文字・末尾2文字も補助トークンとして抽出
        if re.fullmatch(r"[\u4e00-\u9fff]{3,}", chunk):
            head = chunk[:2]
            tail = chunk[-2:]
            if head not in _SEMANTIC_STOPWORDS:
                tokens.add(head)
            if tail not in _SEMANTIC_STOPWORDS:
                tokens.add(tail)
    return tokens


def _has_explicit_board_change_intent(text: str) -> bool:
    low = text.strip().lower()
    return any(m in low for m in _EXPLICIT_BOARD_CHANGE_INTENT_MARKERS)


def _tokens_overlap(
    text_a: str,
    tokens_a: set[str],
    text_b: str,
    tokens_b: set[str],
) -> bool:
    if tokens_a & tokens_b:
        return True
    low_a = text_a.lower()
    low_b = text_b.lower()
    if any(tok in low_b for tok in tokens_a if len(tok) >= 2):
        return True
    if any(tok in low_a for tok in tokens_b if len(tok) >= 2):
        return True
    return False


def _is_utterance_related_to_item(
    latest_text: str,
    item_content: str,
    prev_utterances: list[dict[str, Any]],
) -> bool:
    """最新発話が既存の議事ボード項目に直接関連しているか判定する。"""
    item_tokens = _extract_semantic_tokens(item_content)
    latest_tokens = _extract_semantic_tokens(latest_text)
    if _tokens_overlap(latest_text, latest_tokens, item_content, item_tokens):
        return True

    # 「それで決定しましょう」等の指示語発話は、直近2発言が当該項目に言及している場合のみ関連扱いとする
    if any(d in latest_text for d in _DEMONSTRATIVE_MARKERS) and _has_explicit_board_change_intent(latest_text):
        for prev in prev_utterances[-2:]:
            prev_text = str(prev.get("text", "")).strip()
            if not prev_text:
                continue
            prev_tokens = _extract_semantic_tokens(prev_text)
            if _tokens_overlap(prev_text, prev_tokens, item_content, item_tokens):
                return True
    return False


def _norm_board_text(text: str) -> str:
    return re.sub(r"[\s　]+", "", text.strip())


def _flatten_board_with_ids(
    current_board: dict[str, list[dict[str, Any]]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    entries: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    seq = 1
    for cat in db.CATEGORIES:
        for raw_item in current_board.get(cat, []):
            if isinstance(raw_item, dict):
                item_id = raw_item.get("id")
                raw_version = raw_item.get("version")
                content = str(raw_item.get("content", "")).strip()
                is_locked = bool(raw_item.get("is_locked", False))
            else:
                item_id = None
                raw_version = None
                content = str(raw_item).strip()
                is_locked = False
            if not content:
                continue
            bid = f"B{seq}"
            seq += 1
            entry = {
                "bid": bid,
                "item_id": str(item_id) if item_id else None,
                "version": int(raw_version) if raw_version is not None else None,
                "orig_category": cat,
                "orig_content": content,
                "category": cat,
                "content": content,
                "is_locked": is_locked,
            }
            entries.append(entry)
            by_id[bid] = entry
    return entries, by_id


def _apply_scribe_delta(
    current_board: dict[str, list[dict[str, Any]]],
    parsed: dict[str, Any],
    latest_text: str,
    prev_utterances: list[dict[str, Any]],
) -> ScribeBoardResult:
    """LLMの差分JSONを検証付きで適用し、無関係な既存項目の分類変更や削除を遮断する。"""
    entries, by_id = _flatten_board_with_ids(current_board)
    has_change_intent = _has_explicit_board_change_intent(latest_text)

    # remove の適用（非ロックかつ最新発言が当該項目に関連し変更意図がある場合のみ）
    remove_ids: set[str] = set()
    raw_removes = parsed.get("remove", [])
    if isinstance(raw_removes, list):
        for rem in raw_removes:
            bid = str(rem.get("id", "") if isinstance(rem, dict) else rem).strip()
            target = by_id.get(bid)
            if target is None or target["is_locked"]:
                continue
            if has_change_intent and _is_utterance_related_to_item(
                latest_text, target["content"], prev_utterances
            ):
                remove_ids.add(bid)

    # move の適用（非ロックかつ最新発言が当該項目に関連し変更意図がある場合のみ）
    mutated_ids: set[str] = set()
    raw_moves = parsed.get("move", [])
    if isinstance(raw_moves, list):
        for mv in raw_moves:
            if not isinstance(mv, dict):
                continue
            bid = str(mv.get("id", "")).strip()
            to_cat = str(mv.get("to_category", mv.get("category", ""))).strip()
            target = by_id.get(bid)
            if target is None or target["is_locked"] or bid in remove_ids:
                continue
            if to_cat not in db.CATEGORIES:
                continue
            if has_change_intent and _is_utterance_related_to_item(
                latest_text, target["content"], prev_utterances
            ):
                target["category"] = to_cat
                new_content = str(mv.get("content", "")).strip()
                if new_content:
                    target["content"] = new_content
                mutated_ids.add(bid)

    # update の適用（非ロックかつ最新発言が当該項目に関連する場合のみ）
    raw_updates = parsed.get("update", [])
    if isinstance(raw_updates, list):
        for upd in raw_updates:
            if not isinstance(upd, dict):
                continue
            bid = str(upd.get("id", "")).strip()
            new_content = str(upd.get("content", "")).strip()
            target = by_id.get(bid)
            if target is None or target["is_locked"] or bid in remove_ids or not new_content:
                continue
            if _is_utterance_related_to_item(latest_text, target["content"], prev_utterances):
                target["content"] = new_content
                mutated_ids.add(bid)

    unmutated_norms_by_cat: dict[str, set[str]] = {c: set() for c in db.CATEGORIES}
    for entry in entries:
        if entry["bid"] in remove_ids or entry["bid"] in mutated_ids:
            continue
        unmutated_norms_by_cat[entry["category"]].add(_norm_board_text(entry["content"]))

    out: dict[str, list[str]] = {c: [] for c in db.CATEGORIES}
    seen_norms_by_cat: dict[str, set[str]] = {c: set() for c in db.CATEGORIES}
    existing_norms: set[str] = set()
    kept_entries: list[dict[str, Any]] = []
    op_removes: list[dict[str, Any]] = []
    op_mutations: list[dict[str, Any]] = []
    for entry in entries:
        bid = entry["bid"]
        if bid in remove_ids:
            op_removes.append(
                {
                    "item_id": entry["item_id"],
                    "item_version": entry["version"],
                    "category": entry["orig_category"],
                    "content": entry["orig_content"],
                }
            )
            continue
        cat = entry["category"]
        norm = _norm_board_text(entry["content"])
        if bid in mutated_ids and (
            norm in seen_norms_by_cat[cat] or norm in unmutated_norms_by_cat[cat]
        ):
            op_removes.append(
                {
                    "item_id": entry["item_id"],
                    "item_version": entry["version"],
                    "category": entry["orig_category"],
                    "content": entry["orig_content"],
                }
            )
            continue
        if bid in mutated_ids:
            op_mutations.append(
                {
                    "op": "move" if cat != entry["orig_category"] else "update",
                    "item_id": entry["item_id"],
                    "item_version": entry["version"],
                    "from_category": entry["orig_category"],
                    "orig_content": entry["orig_content"],
                    "to_category": cat,
                    "new_content": entry["content"],
                }
            )
        seen_norms_by_cat[cat].add(norm)
        existing_norms.add(norm)
        kept_entries.append(entry)
        out[cat].append(entry["content"])

    # add の適用（既存項目の重複・無関係な既存項目の言い換え複製を防止）
    op_adds: list[dict[str, str]] = []
    raw_adds = parsed.get("add", [])
    if isinstance(raw_adds, list):
        for add_item in raw_adds:
            if not isinstance(add_item, dict):
                continue
            cat = str(add_item.get("category", "")).strip()
            content = str(add_item.get("content", "")).strip()
            if cat not in db.CATEGORIES or not content:
                continue
            norm = _norm_board_text(content)
            if norm in existing_norms:
                continue

            add_tokens = _extract_semantic_tokens(content)
            # 既存項目と言い換え重複しているのに最新発言がその既存項目と無関係なら複製とみなして抑止
            is_unrelated_clone = False
            for ex in kept_entries:
                ex_tokens = _extract_semantic_tokens(ex["content"])
                if _tokens_overlap(content, add_tokens, ex["content"], ex_tokens):
                    if not _is_utterance_related_to_item(latest_text, ex["content"], prev_utterances):
                        is_unrelated_clone = True
                        break
            if is_unrelated_clone:
                continue

            existing_norms.add(norm)
            out[cat].append(content)
            op_adds.append({"category": cat, "content": content})

    return ScribeBoardResult(
        out,
        scribe_ops={
            "removes": op_removes,
            "mutations": op_mutations,
            "adds": op_adds,
        },
    )


_SCRIBE_DELTA_KEYS: tuple[str, ...] = ("add", "move", "update", "remove")


def _validate_scribe_delta_response(
    parsed: Any,
    valid_bids: set[str],
) -> dict[str, list[dict[str, Any]]]:
    """書記LLMの応答が必須4配列差分スキーマ（add/move/update/remove）に厳密準拠しているか検証する（#40）。"""
    if not isinstance(parsed, dict):
        raise InvalidScribeResponseError("書記応答が JSON オブジェクトではありません。")

    if any(cat in parsed for cat in db.CATEGORIES):
        raise InvalidScribeResponseError(
            "旧形式の4分類全量JSON（decisions/requests/waiting_materials/undecided）は使用できません。"
            "必ず add/move/update/remove の4配列差分JSONで返してください。"
        )

    missing_keys = [k for k in _SCRIBE_DELTA_KEYS if k not in parsed]
    if missing_keys:
        raise InvalidScribeResponseError(
            f"必須キー {', '.join(missing_keys)} が不足しています。"
            "add / move / update / remove の4配列すべてを含めてください。"
        )

    unknown_keys = [k for k in parsed.keys() if k not in _SCRIBE_DELTA_KEYS]
    if unknown_keys:
        raise InvalidScribeResponseError(
            f"未定義のキー {', '.join(str(k) for k in unknown_keys)} が含まれています。"
            "add / move / update / remove の4キーのみを使用してください。"
        )

    for key in _SCRIBE_DELTA_KEYS:
        if not isinstance(parsed.get(key), list):
            raise InvalidScribeResponseError(
                f"'{key}' は配列（list）である必要があります。"
            )

    validated_adds: list[dict[str, Any]] = []
    for idx, item in enumerate(parsed["add"]):
        if not isinstance(item, dict):
            raise InvalidScribeResponseError(f"add[{idx}] はオブジェクトである必要があります。")
        raw_cat = item.get("category")
        if not isinstance(raw_cat, str) or raw_cat.strip() not in db.CATEGORIES:
            raise InvalidScribeResponseError(
                f"add[{idx}].category は {' / '.join(db.CATEGORIES)} のいずれかを指定してください。"
            )
        raw_content = item.get("content")
        if not isinstance(raw_content, str) or not raw_content.strip():
            raise InvalidScribeResponseError(
                f"add[{idx}].content は空でない文字列で指定してください。"
            )
        validated_adds.append({"category": raw_cat.strip(), "content": raw_content.strip()})

    validated_moves: list[dict[str, Any]] = []
    for idx, item in enumerate(parsed["move"]):
        if not isinstance(item, dict):
            raise InvalidScribeResponseError(f"move[{idx}] はオブジェクトである必要があります。")
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise InvalidScribeResponseError(f"move[{idx}].id は有効な項目ID文字列で指定してください。")
        bid = raw_id.strip()
        if bid not in valid_bids:
            raise InvalidScribeResponseError(
                f"move[{idx}].id '{bid}' は現在の議事ボードに存在しません。"
            )
        raw_to_cat = item.get("to_category")
        if not isinstance(raw_to_cat, str) or raw_to_cat.strip() not in db.CATEGORIES:
            raise InvalidScribeResponseError(
                f"move[{idx}].to_category は {' / '.join(db.CATEGORIES)} のいずれかを指定してください。"
            )
        normalized_move: dict[str, Any] = {
            "id": bid,
            "to_category": raw_to_cat.strip(),
        }
        if "content" in item and item["content"] is not None:
            raw_content = item["content"]
            if not isinstance(raw_content, str) or not raw_content.strip():
                raise InvalidScribeResponseError(
                    f"move[{idx}].content を指定する場合は空でない文字列にしてください。"
                )
            normalized_move["content"] = raw_content.strip()
        validated_moves.append(normalized_move)

    validated_updates: list[dict[str, Any]] = []
    for idx, item in enumerate(parsed["update"]):
        if not isinstance(item, dict):
            raise InvalidScribeResponseError(f"update[{idx}] はオブジェクトである必要があります。")
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise InvalidScribeResponseError(f"update[{idx}].id は有効な項目ID文字列で指定してください。")
        bid = raw_id.strip()
        if bid not in valid_bids:
            raise InvalidScribeResponseError(
                f"update[{idx}].id '{bid}' は現在の議事ボードに存在しません。"
            )
        raw_content = item.get("content")
        if not isinstance(raw_content, str) or not raw_content.strip():
            raise InvalidScribeResponseError(
                f"update[{idx}].content は空でない文字列で指定してください。"
            )
        validated_updates.append({"id": bid, "content": raw_content.strip()})

    validated_removes: list[dict[str, Any]] = []
    for idx, item in enumerate(parsed["remove"]):
        if not isinstance(item, dict):
            raise InvalidScribeResponseError(
                f"remove[{idx}] は {{\"id\":\"B1\"}} 形式のオブジェクトである必要があります。"
            )
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise InvalidScribeResponseError(f"remove[{idx}].id は有効な項目ID文字列で指定してください。")
        bid = raw_id.strip()
        if bid not in valid_bids:
            raise InvalidScribeResponseError(
                f"remove[{idx}].id '{bid}' は現在の議事ボードに存在しません。"
            )
        validated_removes.append({"id": bid})

    return {
        "add": validated_adds,
        "move": validated_moves,
        "update": validated_updates,
        "remove": validated_removes,
    }


def _build_scribe_retry_feedback(
    prev_output: Any,
    exc: Exception,
    valid_bids: set[str],
) -> list[dict[str, str]]:
    if isinstance(prev_output, str):
        prev_preview = prev_output.strip()[:500]
    else:
        try:
            prev_preview = json.dumps(prev_output, ensure_ascii=False)[:500]
        except Exception:
            prev_preview = str(prev_output)[:500]
    valid_ids_text = ", ".join(sorted(valid_bids)) if valid_bids else "なし（既存項目はありません）"
    feedback = (
        f"前回の応答は次の理由で受理できませんでした: {exc}\n"
        "旧形式（decisions/requests/waiting_materials/undecided の全量JSON）や空オブジェクトは禁止です。\n"
        f"使用可能な既存項目ID: {valid_ids_text}\n"
        "必ず次の4配列キーすべてを含むJSONオブジェクトのみで再回答してください（変更なしの場合はすべて空配列）:\n"
        '{"add":[{"category":"decisions|requests|waiting_materials|undecided","content":"新規追加内容"}],'
        '"move":[{"id":"B1","to_category":"decisions|requests|waiting_materials|undecided","content":"変更後の文言(省略可)"}],'
        '"update":[{"id":"B2","content":"更新後の文言"}],'
        '"remove":[{"id":"B3"}]}'
    )
    return [
        {"role": "assistant", "content": prev_preview or "{}"},
        {"role": "user", "content": feedback},
    ]


def _slice_utterances_before(
    utterances: list[dict[str, Any]],
    target_utterance: dict[str, Any],
) -> list[dict[str, Any]]:
    """対象発言より時系列的に前に位置する発言のみを昇順で返す（#28 後続文脈の混入防止）。"""
    target_id = target_utterance.get("id")
    raw_target_seq = target_utterance.get("seq_no")
    try:
        target_seq = (
            int(raw_target_seq)
            if raw_target_seq is not None and str(raw_target_seq).strip() != ""
            else None
        )
    except (TypeError, ValueError):
        target_seq = None

    if target_seq is not None:
        earlier: list[tuple[int, dict[str, Any]]] = []
        for u in utterances:
            if target_id is not None and u.get("id") == target_id:
                continue
            raw_seq = u.get("seq_no")
            try:
                u_seq = (
                    int(raw_seq)
                    if raw_seq is not None and str(raw_seq).strip() != ""
                    else None
                )
            except (TypeError, ValueError):
                u_seq = None
            if u_seq is not None and u_seq < target_seq:
                earlier.append((u_seq, u))
        earlier.sort(key=lambda pair: pair[0])
        return [u for _, u in earlier]

    for idx, u in enumerate(utterances):
        if (target_id is not None and u.get("id") == target_id) or u is target_utterance:
            return list(utterances[:idx])
    return list(utterances[:-1])


def is_skippable_scribe_utterance(text: str, speaker: str = "") -> bool:
    """書記LLMを呼ばずにスキップ可能な雑談・相槌・進行指示等を判定する。"""
    return _is_non_board_utterance(text, speaker) or _is_trivial_chitchat_or_ack(text)


def run_scribe(
    meeting_id: str,
    agenda: str,
    utterances: list[dict[str, Any]],
    current_board: dict[str, list[dict[str, Any]]],
    model_override: str | None = None,
    use_mock: bool = False,
    agenda_state: dict[str, Any] | None = None,
    latest_utterance: dict[str, Any] | None = None,
) -> dict[str, list[str]]:
    plain = _plain_board(current_board)
    noop_result = ScribeBoardResult(
        plain, scribe_ops={"removes": [], "mutations": [], "adds": []}
    )
    target_utterance = latest_utterance or (utterances[-1] if utterances else None)
    if target_utterance is None:
        return noop_result

    if latest_utterance is not None:
        prev_utterances = _slice_utterances_before(utterances, target_utterance)
    else:
        prev_utterances = list(utterances[:-1])

    if use_mock:
        scoped_utterances = (
            prev_utterances + [target_utterance]
            if latest_utterance is not None
            else utterances
        )
        return _mock_scribe(scoped_utterances, plain)

    latest_text = str(target_utterance.get("text", "")).strip()
    latest_speaker = str(target_utterance.get("speaker", "参加者")).strip() or "参加者"
    if is_skippable_scribe_utterance(latest_text, latest_speaker):
        return noop_result

    entries, by_id = _flatten_board_with_ids(current_board)
    valid_bids = set(by_id.keys())
    if entries:
        board_lines = "\n".join(
            f"- [{e['bid']}] ({e['category']}){' [LOCKED]' if e['is_locked'] else ''} {e['content']}"
            for e in entries
        )
    else:
        board_lines = "（まだボード項目はありません）"

    system_prompt = (
        "あなたは対面会議に同席している優秀な『書記エージェント』です。\n"
        "【重要ルール】\n"
        "1. 評価対象は『今回評価する最新発言』の1件だけです。過去のボード項目を勝手に再分類・削除・書き換えしてはいけません。\n"
        "2. 出力JSONは必ず add・move・update・remove の4配列キーのみで構成してください。"
        "旧形式の4分類全量キー（decisions / requests / waiting_materials / undecided）をトップレベルに出力することは禁止です。\n"
        "3. 最新発言が雑談・挨拶・相槌・質問・進行上のやり取りで議事ボードに記録すべき内容を含まない場合は、"
        '必ず空の4配列差分 {"add":[],"move":[],"update":[],"remove":[]} を返してください。\n'
        "4. 既存項目（B1, B2...）のカテゴリ移動（move）・文言更新（update）・削除（remove）は、"
        "【現在の議事ボード】に存在する有効なIDのみを指定し、"
        "最新発言がその既存項目を直接指して明示的に決定・変更・撤回している場合のみ行ってください。"
        "無関係な最新発言のときに既存項目を move / update / remove することは禁止です。\n"
        "5. [LOCKED] の項目は変更・移動・削除しないでください。\n\n"
        "出力スキーマ（JSONのみ・4キー必須）:\n"
        '{"add":[{"category":"decisions|requests|waiting_materials|undecided","content":"新規追加内容"}],'
        '"move":[{"id":"B1","to_category":"decisions|requests|waiting_materials|undecided","content":"変更後の文言(省略可)"}],'
        '"update":[{"id":"B2","content":"更新後の文言"}],'
        '"remove":[{"id":"B3"}]}'
    )
    user_prompt = (
        f"【アジェンダ】\n{_format_agenda_context(agenda, agenda_state)}\n\n"
        f"【現在の議事ボード（ID付き・無関係な項目は原則そのまま維持）】\n{board_lines}\n\n"
        f"【直前の参考文脈（再分類禁止・指示語解決の参考のみ）】\n{_format_utterances(prev_utterances[-5:])}\n\n"
        f"【今回評価する最新発言（この1件のみを反映対象にする）】\n"
        f"[{target_utterance.get('seq_no', '')}] {latest_speaker}: {latest_text}"
    )

    def _validate_for_scribe(resp: Any) -> None:
        _validate_scribe_delta_response(resp, valid_bids)

    def _feedback_for_scribe(prev_resp: Any, exc: Exception) -> list[dict[str, str]]:
        return _build_scribe_retry_feedback(prev_resp, exc, valid_bids)

    parsed, _ = _call_ollama_json_with_retry(
        meeting_id,
        "scribe",
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        model_override=model_override,
        max_retries=2,
        validator=_validate_for_scribe,
        retry_feedback_builder=_feedback_for_scribe,
    )
    validated_delta = _validate_scribe_delta_response(parsed, valid_bids)
    return _apply_scribe_delta(current_board, validated_delta, latest_text, prev_utterances)


def _build_facilitator_trigger(
    remaining_minutes: int,
    question: str,
    agenda_state: dict[str, Any] | None,
    agenda_event: str,
    event_meta: dict[str, Any] | None,
    facilitator_id: str | None = None,
) -> str:
    persona = personas.get_persona(facilitator_id)
    meta = event_meta or {}
    state = agenda_state or {}
    current = meta.get("item") or state.get("current_item")
    prev_item = meta.get("previous_item")
    next_item = state.get("next_item")

    if agenda_event == "start" and current:
        total_cnt = int(state.get("total_count", 1))
        total_mins = int(state.get("total_allocated_minutes", remaining_minutes))
        goal_note = f"（ゴール: {current.get('goal')}）" if current.get("goal") else ""
        return (
            f"会議の開会宣言と自己紹介です。冒頭で必ず自分が進行役（ファシリテーター）の「{persona.surname}」であることを挨拶・自己紹介し、"
            f"論点整理や進行サポートが必要なときは「{persona.surname}さん」と呼びかけてほしいことも一言添えてください。"
            f"続けて、本日は全{total_cnt}議題・合計予定{total_mins}分であることと、"
            f"第1議題「{current.get('title', '')}」（目安{current.get('allocated_minutes', 10)}分）{goal_note}の議論開始を自然な流れで案内してください。"
        )
    if agenda_event == "warning" and current:
        rem_sec = max(1, int(current.get("remaining_seconds", 60)))
        rem_label = _format_duration_jp(rem_sec)
        return (
            f"現在進行中の議題「{current.get('title', '')}」の残り時間が約{rem_label}となりました。"
            "未決定事項や合意ラインを時間内にまとめるよう、会話を優しく促してください。"
        )
    if agenda_event == "overtime" and current:
        next_hint = (
            f"次の議題「{next_item.get('title', '')}」へ移るか、5分延長するか"
            if next_item
            else "本日のまとめ・締めに進むか、5分延長するか"
        )
        return (
            f"現在進行中の議題「{current.get('title', '')}」が予定時間（{current.get('allocated_minutes', 10)}分）に達しました。"
            f"{next_hint}参加者に確認・提案してください。"
        )
    if agenda_event == "transition" and current:
        prev_title = prev_item.get("title", "") if prev_item else ""
        prefix = f"前の議題「{prev_title}」から切り替えて、" if prev_title else ""
        goal_note = f"（ゴール: {current.get('goal')}）" if current.get("goal") else ""
        return (
            f"{prefix}次の議題「{current.get('title', '')}」（目安{current.get('allocated_minutes', 10)}分）{goal_note}へ移る進行コメントをしてください。"
        )
    if agenda_event == "all_done":
        return (
            "登録されていた全てのアジェンダが完了しました。"
            "残りの未決定事項があれば軽く確認しつつ、会議の締め・議事録まとめに進むか尋ねてください。"
        )
    if agenda_event == "extend" and current:
        add_mins = int(meta.get("add_minutes", 5))
        return (
            f"議題「{current.get('title', '')}」を{add_mins}分延長しました。"
            "延長した時間内で結論を出せるよう前向きに進行してください。"
        )

    if question.strip():
        return f"参加者からの呼びかけ: {question}"

    if current:
        rem_sec = int(current.get("remaining_seconds", 0))
        if rem_sec >= 0:
            cur_time = f"残り{_format_duration_jp(rem_sec)}"
        else:
            cur_time = f"{_format_duration_jp(abs(rem_sec))}超過"
        return (
            f"現在進行中の議題「{current.get('title', '')}」（{cur_time}）、"
            f"全体残り約{remaining_minutes}分の進行チェックです。"
        )
    return f"残り時間 {remaining_minutes} 分の進行チェック"


def run_facilitator(
    meeting_id: str,
    agenda: str,
    utterances: list[dict[str, Any]],
    current_board: dict[str, list[dict[str, Any]]],
    remaining_minutes: int = 15,
    question: str = "",
    model_override: str | None = None,
    use_mock: bool = False,
    agenda_state: dict[str, Any] | None = None,
    agenda_event: str = "",
    event_meta: dict[str, Any] | None = None,
    facilitator_id: str | None = None,
) -> dict[str, str]:
    plain = _plain_board(current_board)
    persona = personas.get_persona(facilitator_id)
    if use_mock:
        return _mock_facilitator(
            plain,
            remaining_minutes,
            question,
            agenda_state=agenda_state,
            agenda_event=agenda_event,
            event_meta=event_meta,
            facilitator_id=persona.id,
        )

    identity_prompt = personas.build_identity_prompt(persona.id)
    length_rule = (
        "3〜4文以内（180文字以内）"
        if agenda_event == "start"
        else "2〜3文以内（120文字以内）"
    )
    system_prompt = (
        f"{identity_prompt}\n"
        "spoken_message はVOICEVOXでそのまま音声読み上げされるため、"
        f"箇条書き記号やアスタリスク(*)を絶対に使わず、丁寧で自然な話し言葉で{length_rule}にしてください。\n"
        "出力スキーマ:\n"
        '{"spoken_message":"音声で話す進行コメント","next_focus":"次に決めるべき短い論点見出し(30文字以内)"}'
    )
    trigger = _build_facilitator_trigger(
        remaining_minutes,
        question,
        agenda_state,
        agenda_event,
        event_meta,
        facilitator_id=persona.id,
    )
    user_prompt = (
        f"【アジェンダ】\n{_format_agenda_context(agenda, agenda_state)}\n\n"
        f"【状況】{trigger}\n\n"
        f"【現在のボード】\n{json.dumps(plain, ensure_ascii=False)}\n\n"
        f"【直近の発言】\n{_format_utterances(utterances[-10:])}"
    )
    parsed, used_model = _call_ollama_json_with_retry(
        meeting_id,
        "facilitator",
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        model_override=model_override,
        max_retries=1,
    )
    return {
        "spoken_message": str(
            parsed.get("spoken_message", "ここまでの論点を整理しました。未決定事項の確認を進めましょう。")
        ).strip(),
        "next_focus": str(parsed.get("next_focus", "未決定事項の確認")).strip(),
        "model": used_model,
    }


_CLOSE_NEGATION_OR_DEFER_MARKERS: tuple[str, ...] = (
    "ないで",
    "なくて",
    "ません",
    "しない",
    "やめて",
    "やめよう",
    "じゃなく",
    "ではなく",
    "まだ",
    "続け",
    "継続",
    "終わらない",
    "終わらせない",
    "終わりにしない",
    "締めない",
    "閉めない",
    "まとめない",
    "終了しない",
    "終わる前",
    "終わりにする前",
    "締める前",
    "閉める前",
    "まとめる前",
    "終了する前",
    "終了の前",
    "終わるかどうか",
    "締めるかどうか",
    "終了するかどうか",
    "終わりにすべきか",
    "あとでまとめ",
    "後でまとめ",
    "別途まとめ",
)

_NON_MEETING_CLOSE_OBJECT_MARKERS: tuple[str, ...] = (
    "資料をまとめ",
    "資料にまとめ",
    "メモをまとめ",
    "メールでまとめ",
    "メールにまとめ",
    "スライドにまとめ",
    "表にまとめ",
    "ドキュメントにまとめ",
    "一覧にまとめ",
    "議事録にまとめ",
    "窓を閉め",
    "ドアを閉め",
    "扉を閉め",
    "画面を閉め",
    "タブを閉め",
    "アプリを閉め",
    "ブラウザを閉め",
    "カーテンを閉め",
    "シャッターを閉め",
    "予算を締め",
    "ネジを締め",
    "帯を締め",
)

_PARTIAL_SUMMARY_MARKERS: tuple[str, ...] = (
    "ここまで",
    "これまで",
    "一旦",
    "いったん",
    "途中",
    "中間",
    "今の議題",
    "この議題",
    "前の議題",
    "先ほど",
    "さっき",
    "現在",
    "いまの",
    "今の話",
    "この話",
    "要望をまとめ",
    "決定事項をまとめ",
    "未決",
    "論点をまとめ",
    "意見をまとめ",
    "ポイントだけ",
    "部分",
    "だけまとめ",
    "だけ整理",
    "要点だけ",
    "箇条書きでまとめ",
    "簡単にまとめ",
    "軽くまとめ",
)

_PARTIAL_AGENDA_NUM_RE = re.compile(r"第[0-9０-９一二三四五六七八九十]+議題")
_EXPLICIT_MEETING_CLOSE_RE = re.compile(
    r"(?:(?:本日|今日)の)?(?:会議|打ち合わせ|打合せ|ミーティング|mtg|mt)(?:を|は|も)?(?:終わ|終了|締め|閉め|お開き)"
    r"|(?:会議|打ち合わせ|打合せ|ミーティング)終了"
    r"|議事録(?:を確定|を出して終わ|を作って終わ|を作成して終わ)"
)
_EXPLICIT_WHOLE_SUMMARY_CLOSE_RE = re.compile(
    r"(?:本日|今日|会議|打ち合わせ|打合せ|ミーティング|全体|最後|最終)(?:の|を)?.{0,6}(?:まとめて|まとめをお願い|まとめを作成|まとめを出して|総括して|総括をお願い)"
    r"|(?:まとめて|総括して).{0,6}(?:終わ|終了|締め|閉め)"
)
_EXPLICIT_END_COMMANDS: tuple[str, ...] = (
    "終わりにしましょう",
    "終わりにします",
    "終わりにして",
    "終わりにする",
    "終わらせましょう",
    "終わらせます",
    "終わらせて",
    "終わらして",
    "終了しましょう",
    "終了します",
    "終了して",
    "終了お願い",
    "終了です",
    "お開きに",
    "締めましょう",
    "締めます",
    "締めてください",
    "締めてお願い",
    "締めをお願い",
    "締めくくって",
    "締めくくりをお願い",
    "締めくくりましょう",
)
_MEETING_CONTEXT_WORDS: tuple[str, ...] = (
    "会議",
    "打ち合わせ",
    "打合せ",
    "ミーティング",
    "本日",
    "今日",
    "そろそろ",
    "これで",
    "以上",
)


def is_close_meeting_request(text: str) -> bool:
    """発話が『会議全体の明示的な締め・終了依頼』かどうかを判定する。"""
    t = re.sub(r"[\s　]+", "", text.strip()).lower()
    if not t:
        return False

    # 1. 否定・継続・事前確認・物理対象などの誤判定を最優先で除外
    if any(k in t for k in _CLOSE_NEGATION_OR_DEFER_MARKERS):
        return False
    if any(k in t for k in _NON_MEETING_CLOSE_OBJECT_MARKERS):
        return False

    has_explicit_meeting_close = bool(_EXPLICIT_MEETING_CLOSE_RE.search(t))

    # 2. 部分要約・途中整理（「ここまでまとめて」「今の議題をまとめて」等）は会議終了とみなさない
    if not has_explicit_meeting_close and (
        any(k in t for k in _PARTIAL_SUMMARY_MARKERS) or _PARTIAL_AGENDA_NUM_RE.search(t)
    ):
        return False

    # 3. 明示的な会議終了・締め指示のみ True
    if has_explicit_meeting_close:
        return True
    if any(k in t for k in _EXPLICIT_END_COMMANDS):
        return True
    if "閉めて" in t and any(ctx in t for ctx in _MEETING_CONTEXT_WORDS):
        return True
    if _EXPLICIT_WHOLE_SUMMARY_CLOSE_RE.search(t):
        return True
    return False


def run_voice_turn(
    meeting_id: str,
    user_text: str,
    agenda: str,
    utterances: list[dict[str, Any]],
    current_board: dict[str, list[dict[str, Any]]],
    remaining_minutes: int = 15,
    model_override: str | None = None,
    use_mock: bool = False,
    agenda_state: dict[str, Any] | None = None,
    facilitator_id: str | None = None,
    defer_scribe: bool = False,
) -> dict[str, Any]:
    """音声で話しかけられた際、必要なら議事ボードも更新しつつ自然な音声返答を返す。"""
    plain = _plain_board(current_board)
    persona = personas.get_persona(facilitator_id)
    if use_mock:
        return _mock_voice_turn(
            user_text,
            utterances,
            plain,
            remaining_minutes,
            agenda_state=agenda_state,
            facilitator_id=persona.id,
            defer_scribe=defer_scribe,
        )

    identity_prompt = personas.build_identity_prompt(persona.id)
    system_prompt = (
        f"{identity_prompt}\n"
        "参加者からあなた（ファシリテーター）宛てに声で話しかけられました。相手の発言意図に応じて action を判定し、自然な話し言葉で返答してください。\n"
        "- 会議全体の明示的な終了・締めを求められた場合のみ（『会議を終了して』『本日の打ち合わせを締めて』等）: action を \"summarize\" にする。ここまでの部分要約・途中整理・否定表現（『まだ終わらないで』等）・名前への言及・通常会話では絶対に \"summarize\" にしないこと\n"
        "- アジェンダの開始（会議を始める）を求められた場合: action を \"start_agenda\" にする\n"
        "- 次の議題へ進むよう求められた場合: action を \"next_agenda\" にする\n"
        "- 現在の議題の時間延長を求められた場合: action を \"extend_agenda\" にし、extend_minutes に分数(整数、標準5)を入れる\n"
        "- 進行・論点整理・質問への回答・自己紹介・話題振り・雑談などボード記録不要の呼びかけの場合: action を \"facilitate\" にする\n"
        "- 会議の決定事項・要望・素材予定・未決課題の発言が含まれる場合: action を \"record_and_reply\" にする\n"
        "spoken_message はVOICEVOXで音声合成されるため、箇条書き記号やアスタリスク(*)は使わず、"
        "自然な話し言葉で2〜3文以内（120文字以内）にしてください。\n"
        "出力スキーマ:\n"
        '{"action":"summarize または start_agenda または next_agenda または extend_agenda または facilitate または record_and_reply",'
        '"extend_minutes":5,"spoken_message":"相手への自然な音声返答","next_focus":"現在の注目論点(30文字以内)"}'
    )
    user_prompt = (
        f"【アジェンダ】\n{_format_agenda_context(agenda, agenda_state)}\n"
        f"【全体残り時間】{remaining_minutes}分\n"
        f"【現在の議事ボード】\n{json.dumps(plain, ensure_ascii=False)}\n"
        f"【直近の会話ログ】\n{_format_utterances(utterances[-8:])}\n\n"
        f"【今の相手の発言】\n{user_text}"
    )
    parsed, used_model = _call_ollama_json_with_retry(
        meeting_id,
        "facilitator",
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        model_override=model_override,
        max_retries=1,
    )
    action = str(parsed.get("action", "facilitate")).strip()
    new_board = plain
    if action == "record_and_reply" and not defer_scribe:
        new_board = run_scribe(
            meeting_id=meeting_id,
            agenda=agenda,
            utterances=utterances,
            current_board=current_board,
            model_override=model_override,
            use_mock=False,
            agenda_state=agenda_state,
        )

    raw_extend = parsed.get("extend_minutes", 5)
    try:
        extend_minutes = max(1, min(120, int(raw_extend)))
    except (TypeError, ValueError):
        extend_minutes = 5

    return {
        "action": action,
        "extend_minutes": extend_minutes,
        "board": new_board,
        "spoken_message": str(parsed.get("spoken_message", "承知しました。")).strip(),
        "next_focus": str(parsed.get("next_focus", "議論の継続")).strip(),
        "model": used_model,
    }


def _validate_summarizer_response(parsed: Any) -> tuple[str, list[str]]:
    """まとめ役応答の必須項目（spoken_closing, next_actions）の有無・型・内容を検証する（#42）。"""
    if not isinstance(parsed, dict):
        raise ValueError("まとめ役の応答がJSONオブジェクトではありません。")

    if "spoken_closing" not in parsed:
        raise ValueError("まとめ役の応答に必須項目 'spoken_closing' がありません。")
    raw_closing = parsed.get("spoken_closing")
    if not isinstance(raw_closing, str) or not raw_closing.strip():
        raise ValueError("まとめ役の 'spoken_closing' は空でない文字列である必要があります。")

    if "next_actions" not in parsed:
        raise ValueError("まとめ役の応答に必須項目 'next_actions' がありません。")
    raw_actions = parsed.get("next_actions")
    if not isinstance(raw_actions, list):
        raise ValueError("まとめ役の 'next_actions' は文字列の配列である必要があります。")

    cleaned_actions: list[str] = []
    for idx, item in enumerate(raw_actions):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(
                f"まとめ役の 'next_actions[{idx}]' は空でない文字列である必要があります。"
            )
        cleaned_actions.append(item.strip())

    return raw_closing.strip(), cleaned_actions


def _validate_chunk_summary_response(parsed: Any) -> dict[str, list[str]]:
    """長時間会議の分割要約応答（decisions / action_items / key_points）を検証する（#47）。"""
    if not isinstance(parsed, dict):
        raise ValueError("分割要約の応答がJSONオブジェクトではありません。")

    out: dict[str, list[str]] = {}
    for field_name in ("decisions", "action_items", "key_points"):
        if field_name not in parsed:
            raise ValueError(f"分割要約の応答に必須項目 '{field_name}' がありません。")
        raw_list = parsed.get(field_name)
        if not isinstance(raw_list, list):
            raise ValueError(f"分割要約の '{field_name}' は文字列の配列である必要があります。")
        cleaned: list[str] = []
        for idx, item in enumerate(raw_list):
            if not isinstance(item, str) or not item.strip():
                raise ValueError(
                    f"分割要約の '{field_name}[{idx}]' は空でない文字列である必要があります。"
                )
            cleaned.append(item.strip())
        out[field_name] = cleaned
    return out


def _resolve_summarizer_limits() -> dict[str, int]:
    cfg = config.load_models_config()
    role_cfg = cfg.get("agents", {}).get("summarizer", {})
    if not isinstance(role_cfg, dict):
        role_cfg = {}

    def _pos_int(key: str, default_val: int, min_val: int) -> int:
        try:
            return max(min_val, int(role_cfg.get(key, default_val)))
        except (TypeError, ValueError):
            return default_val

    return {
        "num_ctx": _pos_int("num_ctx", 8192, 512),
        "max_input_chars": _pos_int("max_input_chars", 12000, 500),
        "chunk_chars": _pos_int("chunk_chars", 4500, 300),
    }


_GENERIC_ACTION_OWNERS: frozenset[str] = frozenset(
    {"参加者", "全員", "全体", "担当", "担当者", "対象", "未定", "未決", "なし", "特になし", "各自"}
)
_ACTION_META_STOPWORDS: frozenset[str] = frozenset(
    {
        "担当",
        "担当者",
        "期限",
        "目安",
        "予定",
        "完了",
        "作業",
        "対応",
        "進行",
        "まで",
        "までに",
    }
)
_ACTION_VERB_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"共有", "配布", "送付", "提示", "展開"}),
    frozenset({"提出", "納品", "送付", "共有"}),
    frozenset({"作成", "設計", "用意", "準備", "整理"}),
    frozenset({"構築", "整備", "準備", "セットアップ"}),
    frozenset({"報告", "連絡", "共有"}),
    frozenset({"実施", "実行", "開催", "検証", "テスト"}),
    frozenset({"確認", "チェック", "精査", "レビュー"}),
    frozenset({"調整", "相談", "合意", "依頼"}),
    frozenset({"修正", "更新", "変更", "反映"}),
    frozenset({"公開", "リリース", "反映"}),
    frozenset({"廃止", "削除", "中止", "撤回", "却下", "見送り"}),
)
_ALL_ACTION_VERBS: frozenset[str] = frozenset().union(*_ACTION_VERB_GROUPS)
_DESTRUCTIVE_ACTION_VERBS: frozenset[str] = frozenset(
    {"廃止", "削除", "中止", "撤回", "却下", "見送り"}
)


def _split_long_text(text: str, max_chars: int) -> list[str]:
    """単一の長大テキストを文・改行・句読点または文字数境界で max_chars 以内に安全分割する（#47）。"""
    cleaned = text.strip()
    if not cleaned:
        return []
    limit = max(20, int(max_chars))
    if len(cleaned) <= limit:
        return [cleaned]

    pieces: list[str] = []
    remaining = cleaned
    delimiters = ("\n", "。", "！", "？", "、", "；", ";", "／", "/", "　", " ")
    while remaining:
        if len(remaining) <= limit:
            pieces.append(remaining)
            break
        window = remaining[:limit]
        min_break = limit // 2
        split_at = -1
        for delim in delimiters:
            pos = window.rfind(delim)
            if pos >= min_break:
                split_at = max(split_at, pos + len(delim))
        if split_at <= 0:
            split_at = limit
        piece = remaining[:split_at].strip()
        if piece:
            pieces.append(piece)
        remaining = remaining[split_at:].strip()
    return pieces


def _split_utterances_into_chunks(
    utterances: list[dict[str, Any]],
    max_chunk_chars: int,
) -> list[list[dict[str, Any]]]:
    """発言ログを時系列順のまま文字数上限以内のチャンクへ分割する（単一長大発言も再分割、#47）。"""
    if not utterances:
        return []
    limit = max(80, int(max_chunk_chars))

    normalized_utterances: list[dict[str, Any]] = []
    for u in utterances:
        line = _format_utterances([u])
        if len(line) <= limit:
            normalized_utterances.append(u)
            continue
        seq = u.get("seq_no", "")
        base_speaker = str(u.get("speaker", "参加者")).strip() or "参加者"
        raw_text = str(u.get("text", "")).strip()
        prefix_budget = len(f"[{seq}] {base_speaker}(分割99/99): ") + 4
        piece_limit = max(20, limit - prefix_budget)
        pieces = _split_long_text(raw_text, piece_limit)
        total_pieces = len(pieces)
        for p_idx, piece in enumerate(pieces, start=1):
            sub_u = dict(u)
            if total_pieces > 1:
                sub_u["speaker"] = f"{base_speaker}(分割{p_idx}/{total_pieces})"
            sub_u["text"] = piece
            # 万一プレフィックスが長く limit を超える場合はテキスト側を切り詰めて分割し直す
            sub_line = _format_utterances([sub_u])
            if len(sub_line) > limit:
                overflow = len(sub_line) - limit
                tight_limit = max(10, len(piece) - overflow - 2)
                for sub_piece in _split_long_text(piece, tight_limit):
                    tight_u = dict(sub_u)
                    tight_u["text"] = sub_piece
                    normalized_utterances.append(tight_u)
            else:
                normalized_utterances.append(sub_u)

    chunks: list[list[dict[str, Any]]] = []
    current_chunk: list[dict[str, Any]] = []
    current_chars = 0

    for u in normalized_utterances:
        line = _format_utterances([u])
        line_len = len(line) + (1 if current_chunk else 0)
        if current_chunk and current_chars + line_len > limit:
            chunks.append(current_chunk)
            current_chunk = [u]
            current_chars = len(line)
        else:
            current_chunk.append(u)
            current_chars += line_len

    if current_chunk:
        chunks.append(current_chunk)
    return chunks


def _split_board_into_chunks(
    plain_board: dict[str, list[str]],
    max_chunk_chars: int,
) -> list[str]:
    """長大な議事ボード項目を文字数上限以内のテキストチャンクへ分割する（#47）。"""
    limit = max(80, int(max_chunk_chars))
    cat_labels = {
        "decisions": "決定事項",
        "requests": "クライアント要望",
        "waiting_materials": "素材待ち",
        "undecided": "未決定事項",
    }
    lines: list[str] = []
    for cat in db.CATEGORIES:
        label = cat_labels.get(cat, cat)
        for item in plain_board.get(cat, []):
            cleaned = str(item).strip()
            if not cleaned:
                continue
            entry = f"- [{label}] {cleaned}"
            if len(entry) <= limit:
                lines.append(entry)
            else:
                prefix_budget = len(f"- [{label}](分割99/99) ") + 4
                piece_limit = max(20, limit - prefix_budget)
                pieces = _split_long_text(cleaned, piece_limit)
                total = len(pieces)
                for p_idx, piece in enumerate(pieces, start=1):
                    suffix = f"(分割{p_idx}/{total})" if total > 1 else ""
                    lines.append(f"- [{label}]{suffix} {piece}"[:limit])

    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for line in lines:
        add_len = len(line) + (1 if cur else 0)
        if cur and cur_len + add_len > limit:
            chunks.append("\n".join(cur))
            cur = [line]
            cur_len = len(line)
        else:
            cur.append(line)
            cur_len += add_len
    if cur:
        chunks.append("\n".join(cur))
    return chunks


def _invoke_summarizer_json(
    meeting_id: str,
    messages: list[dict[str, str]],
    *,
    model_override: str | None,
    validator: Callable[[Any], Any],
    num_ctx: int,
    max_input_chars: int | None = None,
    max_validation_retries: int = 2,
) -> tuple[dict[str, Any], str]:
    if max_input_chars is not None:
        total_chars = sum(len(str(m.get("content", ""))) for m in messages)
        if total_chars > max_input_chars:
            raise SummarizerInputLimitExceededError(
                f"まとめ役への送信文字数（{total_chars}文字）が設定上限（{max_input_chars}文字）を超えるため、"
                "欠落防止のため議事録の確定を保留しました。",
                input_chars=total_chars,
                max_input_chars=max_input_chars,
            )

    options_override = {"num_ctx": num_ctx}
    last_err: Exception | None = None
    for _ in range(max_validation_retries + 1):
        parsed, used_model = _call_ollama_json_with_retry(
            meeting_id,
            "summarizer",
            messages,
            model_override=model_override,
            validator=validator,
            options_override=options_override,
        )
        try:
            validator(parsed)
            return parsed, used_model
        except Exception as exc:
            last_err = exc
    raise InvalidSummarizerResponseError(
        f"まとめ役の応答形式が不正なため確定できませんでした: {last_err}"
    )


def _format_digest_block(
    label: str,
    digest: dict[str, list[str]],
) -> str:
    def _join(items: list[str]) -> str:
        return "\n".join(f"  - {x}" for x in items) if items else "  - なし"

    return (
        f"### {label}\n"
        f"- 決定事項:\n{_join(digest.get('decisions', []))}\n"
        f"- アクション・担当・期限:\n{_join(digest.get('action_items', []))}\n"
        f"- 要点:\n{_join(digest.get('key_points', []))}"
    )


def _split_oversized_digest_block(block: str, max_block_chars: int) -> list[str]:
    """単一の中間要約ブロックが上限を超える場合にヘッダを維持してサブブロックへ分割する（#47）。"""
    limit = max(100, int(max_block_chars))
    if len(block) <= limit:
        return [block]

    raw_lines = block.splitlines()
    header = raw_lines[0] if raw_lines and raw_lines[0].startswith("### ") else "### 区間要約"
    body_lines = raw_lines[1:] if raw_lines and raw_lines[0].startswith("### ") else raw_lines

    header_budget = min(limit // 2, len(header) + 18)
    body_limit = max(40, limit - header_budget)

    expanded_lines: list[str] = []
    for line in body_lines:
        if len(line) <= body_limit:
            expanded_lines.append(line)
        else:
            for piece in _split_long_text(line, body_limit - 4):
                expanded_lines.append(f"  - {piece}" if not piece.startswith("-") else piece)

    raw_chunks: list[list[str]] = []
    cur: list[str] = []
    cur_len = 0
    for line in expanded_lines:
        add_len = len(line) + (1 if cur else 0)
        if cur and cur_len + add_len > body_limit:
            raw_chunks.append(cur)
            cur = [line]
            cur_len = len(line)
        else:
            cur.append(line)
            cur_len += add_len
    if cur:
        raw_chunks.append(cur)

    total = len(raw_chunks)
    out: list[str] = []
    for idx, lines_part in enumerate(raw_chunks, start=1):
        part_header = f"{header}（分割{idx}/{total}）" if total > 1 else header
        combined = f"{part_header}\n" + "\n".join(lines_part)
        out.append(combined[:limit])
    return out


def _condense_digest_blocks_if_needed(
    meeting_id: str,
    digest_blocks: list[str],
    *,
    max_digest_chars: int,
    max_input_chars: int,
    model_override: str | None,
    num_ctx: int,
    max_rounds: int = 4,
) -> tuple[list[str], str | None]:
    """中間要約の結合結果が上限を超える場合に段階的に分割・圧縮統合する（収まらない場合は確定保留、#47）。"""
    batch_system = (
        "あなたは長時間会議の『まとめ統合補助』です。"
        "複数の区間メモを統合し、決定事項・担当・期限・要点を1つも落とさずJSONで整理してください。\n"
        "出力スキーマ:\n"
        '{"decisions":["決定事項"],"action_items":["【担当者名】作業内容（期限）"],"key_points":["要点"]}'
    )
    batch_header_reserve = 48
    max_batch_body_chars = max_input_chars - len(batch_system) - batch_header_reserve
    if max_batch_body_chars < 140 or max_digest_chars < 140:
        total_now = sum(len(b) for b in digest_blocks)
        raise SummarizerInputLimitExceededError(
            f"まとめ役の設定上限（{max_input_chars}文字）が小さすぎるため中間要約を統合できません。確定を保留しました。",
            input_chars=total_now + len(batch_system),
            max_input_chars=max_input_chars,
        )

    current_blocks = list(digest_blocks)
    last_model: str | None = None
    round_num = 1

    while len("\n\n".join(current_blocks)) > max_digest_chars:
        if round_num > max_rounds:
            projected = len("\n\n".join(current_blocks))
            raise SummarizerInputLimitExceededError(
                f"中間要約の圧縮後も統合入力（約{projected}文字）が上限（{max_digest_chars}文字）を超過するため、"
                "欠落防止のため議事録の確定を保留しました。",
                input_chars=projected,
                max_input_chars=max_input_chars,
            )

        piece_limit = max(120, min(max_batch_body_chars // 2, max_digest_chars))
        split_blocks: list[str] = []
        for block in current_blocks:
            if len(block) > piece_limit:
                split_blocks.extend(_split_oversized_digest_block(block, piece_limit))
            else:
                split_blocks.append(block)

        batches: list[list[str]] = []
        cur_batch: list[str] = []
        cur_len = 0
        for block in split_blocks:
            add_len = len(block) + (2 if cur_batch else 0)
            if cur_batch and cur_len + add_len > max_batch_body_chars:
                batches.append(cur_batch)
                cur_batch = [block]
                cur_len = len(block)
            else:
                cur_batch.append(block)
                cur_len += add_len
        if cur_batch:
            batches.append(cur_batch)

        next_blocks: list[str] = []
        for idx, batch in enumerate(batches, start=1):
            batch_prefix = f"【対象区間】中間要約統合 ラウンド{round_num}-{idx}\n"
            batch_user = batch_prefix + "\n\n".join(batch)
            parsed, used_model = _invoke_summarizer_json(
                meeting_id,
                [
                    {"role": "system", "content": batch_system},
                    {"role": "user", "content": batch_user},
                ],
                model_override=model_override,
                validator=_validate_chunk_summary_response,
                num_ctx=num_ctx,
                max_input_chars=max_input_chars,
            )
            last_model = used_model
            validated = _validate_chunk_summary_response(parsed)
            next_blocks.append(_format_digest_block(f"統合ラウンド{round_num}-{idx}", validated))

        current_blocks = next_blocks
        round_num += 1

    return current_blocks, last_model


def _normalize_action_date_tokens(text: str) -> set[str]:
    dates: set[str] = set()
    for m in re.finditer(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", text):
        dates.add(f"{int(m.group(1))}月{int(m.group(2))}日")
    for m in re.finditer(r"(?<!\d)(\d{1,2})/(\d{1,2})(?!\d)", text):
        month = int(m.group(1))
        day = int(m.group(2))
        if 1 <= month <= 12 and 1 <= day <= 31:
            dates.add(f"{month}月{day}日")
    if not dates:
        for m in re.finditer(
            r"(今週|来週|再来週|今月|来月|明日|明後日|本日|今日)(?:中|末|[月火水木金土日]曜(?:日)?)?",
            text,
        ):
            dates.add(m.group(0))
    return dates


def _clean_owner_candidate(raw: str) -> str | None:
    cand = raw.strip()
    cand = re.split(r"[/／・、,，\s（(]", cand)[0].strip()
    cand = re.sub(r"(?:担当者|担当|さん|氏|様|殿)$", "", cand).strip()
    cand = re.sub(r"^(?:担当[:：]?)", "", cand).strip()
    if len(cand) < 1 or len(cand) > 16 or cand in _GENERIC_ACTION_OWNERS:
        return None
    if re.fullmatch(r"\d+[月日/]*", cand):
        return None
    return cand


def _extract_action_owner(text: str) -> str | None:
    bracket_match = re.search(r"【([^】]{1,24})】", text)
    if bracket_match:
        cleaned = _clean_owner_candidate(bracket_match.group(1))
        if cleaned:
            return cleaned

    explicit_match = re.search(
        r"担当(?:者)?\s*[:：はが]\s*([^\s、。/／（()）]{1,16})",
        text,
    )
    if explicit_match:
        cleaned_raw = re.sub(r"(?:で|が|は|にて)$", "", explicit_match.group(1))
        cleaned = _clean_owner_candidate(cleaned_raw)
        if cleaned:
            return cleaned

    colon_match = re.match(r"^\s*([一-龥ァ-ヶーA-Za-z]{2,10})(?:さん|氏|様)?\s*[:：]", text)
    if colon_match:
        cleaned = _clean_owner_candidate(colon_match.group(1))
        if cleaned:
            return cleaned
    return None


_ACTION_SCOPE_BRIDGE_RE = (
    r"(?:"
    r"する(?:の|こと|予定|つもり)?"
    r"|して(?:は|も)?"
    r"|の?(?:件|予定|作業|対応|実施)"
    r")?"
    r"(?:\s*(?:[をはもがの]|について(?:は|も)?|に関して(?:は|も)?))?"
    r"(?:\s*(?:今回|一旦|いったん|今後|当面|原則|すべて|全て|完全に|全面的に|一切|全く|まったく|やはり|やっぱり|結局|既に|すでに|もう|特段|特に)(?:[はも])?)*"
    r"\s*"
)
_ACTION_NEGATION_AFTER_VERB_RE = re.compile(
    r"^"
    + _ACTION_SCOPE_BRIDGE_RE
    + r"(?:"
    r"しない|しません|せず|せずに|しないで|"
    r"しなくて(?:も)?(?:よい|いい|良い|問題ない|構わない|かまわない|大丈夫|済む|すむ|OK|ok)|"
    r"する必要(?:は|が|も)?(?:ない|なし|無し|ありません|なくなった|なくなる)|"
    r"行わない|行いません|行わず|やらない|やりません|やらず|"
    r"実施しない|実施しません|対応しない|対応しません|"
    r"できな(?:い|く)|できません|できかね|"
    r"不要|無用|必要(?:は|が|も)?(?:ない|なし|無し|ありません|なくなった|なくなる)|"
    r"なし|無し|不可|禁止|"
    r"取り?消[しすさっ]|取り?消し|取消|キャンセル|"
    r"取り?[や止]め|中止|見送[りるらっ]|見送り|見合わ[せす]|"
    r"撤回|却下|廃止|削除|白紙|保留|断念|除外|割愛|スキップ|省略|先送り|延期|凍結|"
    r"やめ[るたて]|辞め[るたて]|止め[るたて]"
    r")"
)
_OBLIGATION_DOUBLE_NEG_FOLLOW_RE = re.compile(
    r"^と(?:いけない|いけません|だめ|ダメ|いかん|まずい)"
)
_ADNOMINAL_AFTER_NEG_RE = re.compile(
    r"^(?:(?:な|の|した|された)[一-龥ァ-ヶーA-Za-z]|済み)"
)
_OBLIGATION_DOUBLE_NEG_END_RE = re.compile(
    r"(?:なければ|なくては|ないと|なきゃ|ねば)"
    r"(?:ならない|なりません|いけない|いけません|だめ|ダメ|いかん|まずい)"
    r"(?:\s*(?:こと|予定|方針|です|だ))?$"
)
_PREDICATE_TAIL_RE = (
    r"(?:\s*(?:こと(?:にした|になった|とする|とした|にする|です|だ)?|"
    r"予定|方針|方向|判断|決定|見込み|扱い|です|だ))?$"
)
_PREDICATE_NEGATION_END_RE = re.compile(
    r"(?:"
    r"しない|しません|せず|せずに|しないで|"
    r"行わない|行いません|行わず|やらない|やりません|やらず|"
    r"実施しない|実施しません|対応しない|対応しません|"
    r"できない|できません|できかねる|できかねます|"
    r"(?<![少危幼切拙儚汚必題])[一-龥][ぁ-ん]{0,2}(?:ない|ません|ず|ずに)|"
    r"なくて(?:も)?(?:よい|いい|良い|問題ない|構わない|かまわない|大丈夫|済む|すむ|OK|ok)|"
    r"必要(?:は|が|も)?(?:ない|なし|無し|ありません|なくなった|なくなる)|"
    r"(?:予定|つもり|見込み)(?:は|が|も)?(?:ない|なし|無し|ありません)"
    r")"
    + _PREDICATE_TAIL_RE
)
_PREDICATE_CANCELLATION_END_RE = re.compile(
    r"(?:"
    r"取り?消[しすさっ](?:た|ます|ました|れ(?:る|た|ます|ました))?|"
    r"取り?消し|取消|キャンセル|"
    r"取り?[や止]め(?:る|た|ます|ました|られ(?:る|た|ます|ました))?|"
    r"中止|見送[りるらっ](?:た|ます|ました|れ(?:る|た|ます|ました))?|見送り|"
    r"見合わ[せす](?:る|た|ます|ました)?|"
    r"撤回|却下|白紙|保留|断念|先送り|延期|凍結|"
    r"やめ(?:る|た|ます|ました)|辞め(?:る|た|ます|ました)|止め(?:る|た|ます|ました)|"
    r"不要|無用|不可|禁止|なし|無し"
    r")"
    r"(?:する|します|した|しました|され(?:る|た|ます|ました)|"
    r"とする|とした|にする|にした|となる|となった|になった|になる|"
    r"予定|方針|決定|判断|扱い|です|だ)?$"
)
_CANCELLATION_TAG_RE = re.compile(
    r"^(?:(?:状態|対応|予定|ステータス)[:：]\s*)?"
    r"(?:中止|取り?消し|取消|キャンセル|取り?[や止]め|見送[りる]?|"
    r"不要|無用|撤回|却下|廃止|白紙|無効|対象外|"
    r"実施しない|行わない|やらない|対応しない|共有しない|提出しない|なし|無し|不可|禁止)"
    r"(?:済み|予定|決定)?$"
)
_TRAILING_DEADLINE_OUTSIDE_PARENS_RE = re.compile(
    r"(?:\s*(?:期限|締切|〆切|納期)?[:：]?\s*"
    r"(?:\d{4}\s*年\s*)?"
    r"(?:\d{1,2}\s*月\s*\d{1,2}\s*日|(?<!\d)\d{1,2}/\d{1,2}(?!\d)|"
    r"(?:今週|来週|再来週|今月|来月|明日|明後日|本日|今日)(?:中|末|[月火水木金土日]曜(?:日)?)?)"
    r"(?:まで|までに)?\s*)+$"
)
_PREDICATE_DESTRUCTIVE_MAP: tuple[tuple[str, str], ...] = (
    ("廃止", "廃止"),
    ("削除", "削除"),
    ("中止", "中止"),
    ("撤回", "撤回"),
    ("却下", "却下"),
    ("見送り", "見送り"),
    ("見送る", "見送り"),
    ("見送った", "見送り"),
    ("見送られ", "見送り"),
)
_PREDICATE_DESTRUCTIVE_SUFFIX_RE = re.compile(
    r"^(?:る|た|ます|ました|"
    r"(?:こと(?:にした|になった|とする|とした|にする)|"
    r"する|します|した|しました|しない|しません|せず|"
    r"され(?:る|た|ます|ました)|"
    r"とする|とした|にする|にした|となる|となった|になった|になる|"
    r"を決定|を決めた|予定|方針|決定|判断|扱い|です|だ))?$"
)


def _extract_action_core_clause(text: str) -> str:
    """担当者・括弧・末尾期限・句読点を除き、主述語が末尾に来る本文を取り出す。"""
    core = re.sub(r"【[^】]*】", " ", text)
    core = re.sub(r"（[^）]*）", " ", core)
    core = re.sub(r"\([^)]*\)", " ", core)
    while True:
        prev = core
        core = core.strip().rstrip("。、.,!！?？:：;；・")
        core = _TRAILING_DEADLINE_OUTSIDE_PARENS_RE.sub("", core)
        core = core.strip().rstrip("。、.,!！?？:：;；・")
        if core == prev:
            break
    return re.sub(r"\s+", " ", core).strip()


def _has_cancellation_tag(text: str) -> bool:
    """【中止】【取消】（取り消し）（不要）等、括弧内の単独取消タグのみを検知する。"""
    for m in re.finditer(r"【([^】]+)】|（([^）]+)）|\(([^)]+)\)", text):
        raw_tag = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        if not raw_tag:
            continue
        for part in re.split(r"[/／・,，\s]+", raw_tag):
            if part and _CANCELLATION_TAG_RE.fullmatch(part.strip()):
                return True
    return False


def _extract_predicate_destructive_verbs(text: str) -> set[str]:
    """主述語位置（文末）が破壊的動作で終わる場合のみ抽出し、連体修飾内の語は無視する。"""
    core = _extract_action_core_clause(text)
    if not core:
        return set()
    found: set[str] = set()
    for token, canonical in _PREDICATE_DESTRUCTIVE_MAP:
        for m in re.finditer(re.escape(token), core):
            if _PREDICATE_DESTRUCTIVE_SUFFIX_RE.fullmatch(core[m.end() :]):
                found.add(canonical)
                break
    return found


def _extract_all_action_owners(
    text: str,
    *,
    known_owners: set[str] | None = None,
) -> set[str]:
    owners: set[str] = set()
    known = known_owners or set()
    for m in re.finditer(r"【([^】]{1,24})】", text):
        slash_parts = [p.strip() for p in re.split(r"[/／]+", m.group(1)) if p.strip()]
        if not slash_parts:
            continue
        # 先頭セグメントは常に担当者欄（その中の「・」「、」区切りも複数人として抽出）
        for sub in re.split(r"[・、,，\s]+", slash_parts[0]):
            cleaned = _clean_owner_candidate(sub)
            if cleaned:
                owners.add(cleaned)
        # スラッシュ後半（例: 【佐藤/設計】）は既知担当者または敬称付きの場合のみ担当者として扱う（#47/#55）
        for extra_part in slash_parts[1:]:
            for sub in re.split(r"[・、,，\s]+", extra_part):
                has_honorific = bool(re.search(r"(?:さん|氏|様|殿)$", sub))
                cleaned = _clean_owner_candidate(sub)
                if cleaned and (cleaned in known or has_honorific):
                    owners.add(cleaned)

    for m in re.finditer(r"担当(?:者)?\s*[:：はが]\s*([^\s、。/／（()）]{1,16})", text):
        cleaned_raw = re.sub(r"(?:で|が|は|にて)$", "", m.group(1))
        cleaned = _clean_owner_candidate(cleaned_raw)
        if cleaned:
            owners.add(cleaned)

    for m in re.finditer(
        r"(?:^|[、。・,，\s/／])([一-龥ァ-ヶーA-Za-z]{2,10})(?:さん|氏|様)?\s*[:：]",
        text,
    ):
        cleaned = _clean_owner_candidate(m.group(1))
        if cleaned:
            owners.add(cleaned)
    return owners


def _extract_action_verbs(text: str) -> set[str]:
    low = text.lower()
    return {v for v in _ALL_ACTION_VERBS if v in low}


def _is_action_negated(text: str, verbs: set[str] | None = None) -> bool:
    if _has_cancellation_tag(text):
        return True
    core = _extract_action_core_clause(text)
    if not core:
        return False

    target_verbs = verbs if verbs is not None else _extract_action_verbs(core)
    for verb in target_verbs:
        escaped = re.escape(verb)
        for m in re.finditer(rf"(?:未|非|不){escaped}", core):
            after = core[m.end() :]
            if not re.match(
                r"^(?:(?:な|の|した)[一-龥ァ-ヶーA-Za-z]|(?:事項|項目|点|部分|箇所|資料|ファイル|作業|タスク))",
                after,
            ):
                return True
        for vm in re.finditer(escaped, core):
            after = core[vm.end() :]
            nm = _ACTION_NEGATION_AFTER_VERB_RE.match(after)
            if not nm:
                continue
            rest = after[nm.end() :]
            if _OBLIGATION_DOUBLE_NEG_FOLLOW_RE.match(rest):
                continue
            if _ADNOMINAL_AFTER_NEG_RE.match(rest):
                continue
            return True

    if not _OBLIGATION_DOUBLE_NEG_END_RE.search(core):
        if _PREDICATE_NEGATION_END_RE.search(core) or _PREDICATE_CANCELLATION_END_RE.search(core):
            return True
    return False


def _verbs_compatible(
    expected_verbs: set[str],
    candidate_verbs: set[str],
    *,
    expected_text: str = "",
    candidate_text: str = "",
) -> bool:
    if expected_text and candidate_text:
        if expected_verbs:
            related_groups = [g for g in _ACTION_VERB_GROUPS if expected_verbs & g]
            relevant_candidate_verbs = {
                cv
                for cv in candidate_verbs
                if cv in expected_verbs or any(cv in g for g in related_groups)
            }
            if not relevant_candidate_verbs:
                relevant_candidate_verbs = expected_verbs
        else:
            relevant_candidate_verbs = candidate_verbs
        if _is_action_negated(expected_text, expected_verbs) != _is_action_negated(
            candidate_text, relevant_candidate_verbs
        ):
            return False
        if _extract_predicate_destructive_verbs(candidate_text) - _extract_predicate_destructive_verbs(
            expected_text
        ):
            return False
    elif (candidate_verbs & _DESTRUCTIVE_ACTION_VERBS) - expected_verbs:
        return False
    if not expected_verbs:
        return True
    if expected_verbs & candidate_verbs:
        return True
    for group in _ACTION_VERB_GROUPS:
        if (expected_verbs & group) and (candidate_verbs & group):
            return True
    return False


def _strip_action_affixes(chunk: str) -> str:
    cur = chunk
    changed = True
    strip_words = sorted(_ALL_ACTION_VERBS | _ACTION_META_STOPWORDS, key=len, reverse=True)
    while changed and len(cur) >= 3:
        changed = False
        for word in strip_words:
            if len(cur) > len(word) + 1 and cur.endswith(word):
                cur = cur[: -len(word)]
                changed = True
                break
            if len(cur) > len(word) + 1 and cur.startswith(word):
                cur = cur[len(word) :]
                changed = True
                break
    return cur


def _extract_action_target_chunks(text: str, owner: str | None) -> list[str]:
    stripped = re.sub(r"【[^】]*】", " ", text)
    stripped = re.sub(r"担当(?:者)?\s*[:：はが]\s*[^\s、。/／（()）]{1,16}", " ", stripped)
    stripped = re.sub(r"\d{4}\s*年", " ", stripped)
    stripped = re.sub(r"\d{1,2}\s*月\s*\d{1,2}\s*日", " ", stripped)
    stripped = re.sub(r"(?<!\d)\d{1,2}/\d{1,2}(?!\d)", " ", stripped)
    stripped = re.sub(
        r"(今週|来週|再来週|今月|来月|明日|明後日|本日|今日)(?:中|末|[月火水木金土日]曜(?:日)?)?",
        " ",
        stripped,
    )
    excluded = set(_ACTION_META_STOPWORDS) | set(_ALL_ACTION_VERBS) | set(_SEMANTIC_STOPWORDS)
    if owner:
        excluded.add(owner.lower())
        excluded.update(_extract_semantic_tokens(owner))

    raw_phrases = re.findall(r"[ァ-ヶーA-Za-z0-9\u4e00-\u9fff]{2,}", stripped)
    chunks: list[str] = []
    seen: set[str] = set()
    for phrase in raw_phrases:
        cleaned = _strip_action_affixes(phrase)
        low = cleaned.lower()
        if len(cleaned) < 2 or low in excluded:
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            chunks.append(cleaned)
    return chunks


def _target_chunk_matches(expected_chunk: str, candidate_text: str) -> bool:
    if expected_chunk in candidate_text:
        return True
    if len(expected_chunk) >= 5 and expected_chunk[-3:] in candidate_text:
        return True
    return False


def _targets_compatible(expected_chunks: list[str], candidate_text: str) -> bool:
    if not expected_chunks:
        return True
    if len(expected_chunks) == 1:
        return _target_chunk_matches(expected_chunks[0], candidate_text)
    return any(_target_chunk_matches(c, candidate_text) for c in expected_chunks)


def _action_line_matches_expected(
    *,
    expected_text: str = "",
    fa_text: str,
    fa_dates: set[str],
    expected_owner: str | None,
    known_owners: set[str],
    other_owners: set[str],
    expected_deadlines: set[str],
    expected_chunks: list[str],
    expected_verbs: set[str],
) -> bool:
    line_owners = _extract_all_action_owners(fa_text, known_owners=known_owners)
    if len(line_owners) > 1:
        return False
    if expected_owner:
        if line_owners and line_owners != {expected_owner}:
            return False
        if expected_owner not in fa_text:
            return False
        if any(other in fa_text for other in other_owners if other not in expected_owner):
            return False

    if expected_deadlines and fa_dates != expected_deadlines:
        return False

    if not _targets_compatible(expected_chunks, fa_text):
        return False

    candidate_verbs = _extract_action_verbs(fa_text)
    if not _verbs_compatible(
        expected_verbs,
        candidate_verbs,
        expected_text=expected_text,
        candidate_text=fa_text,
    ):
        return False

    return True


def _find_suspected_omitted_chunk_actions(
    chunk_digests: list[dict[str, Any]],
    final_actions: list[str],
) -> list[dict[str, str]]:
    """区間要約で検出した担当・作業・期限の組み合わせが最終 next_actions に含まれているか1作業ごとに照合する（#47）。"""
    suspected: list[dict[str, str]] = []
    seen_norms: set[str] = set()

    prepared_finals = [
        {
            "text": fa.strip(),
            "dates": _normalize_action_date_tokens(fa),
        }
        for fa in final_actions
        if isinstance(fa, str) and fa.strip()
    ]

    known_owners: set[str] = set()
    for chunk_entry in chunk_digests:
        for raw_item in chunk_entry.get("action_items", []):
            if isinstance(raw_item, str) and raw_item.strip():
                single = _extract_action_owner(raw_item)
                if single:
                    known_owners.add(single)
    for chunk_entry in chunk_digests:
        for raw_item in chunk_entry.get("action_items", []):
            if isinstance(raw_item, str) and raw_item.strip():
                known_owners.update(_extract_all_action_owners(raw_item, known_owners=known_owners))

    for chunk_entry in chunk_digests:
        label = str(chunk_entry.get("label") or f"パート {chunk_entry.get('part', '?')}")
        for raw_item in chunk_entry.get("action_items", []):
            action_item = str(raw_item).strip()
            if not action_item:
                continue
            norm = _norm_board_text(action_item)
            if not norm or norm in seen_norms:
                continue
            seen_norms.add(norm)

            owner = _extract_action_owner(action_item)
            deadlines = _normalize_action_date_tokens(action_item)
            target_chunks = _extract_action_target_chunks(action_item, owner)
            expected_verbs = _extract_action_verbs(action_item)
            if not owner and not deadlines and not target_chunks:
                continue

            other_owners = {o for o in known_owners if o != owner}
            matched = any(
                _action_line_matches_expected(
                    expected_text=action_item,
                    fa_text=pf["text"],
                    fa_dates=pf["dates"],
                    expected_owner=owner,
                    known_owners=known_owners,
                    other_owners=other_owners,
                    expected_deadlines=deadlines,
                    expected_chunks=target_chunks,
                    expected_verbs=expected_verbs,
                )
                for pf in prepared_finals
            )

            if not matched:
                missing_parts: list[str] = []
                if owner:
                    missing_parts.append(f"担当「{owner}」")
                if deadlines:
                    missing_parts.append(f"期限「{'・'.join(sorted(deadlines))}」")
                anchor_desc = "・".join(missing_parts) if missing_parts else "該当作業内容"
                suspected.append(
                    {
                        "chunk_label": label,
                        "action_item": action_item,
                        "reason": f"{anchor_desc}と作業内容の組み合わせが最終ネクストアクションで確認できませんでした。",
                    }
                )
    return suspected


def run_summarizer(
    meeting_id: str,
    title: str,
    agenda: str,
    utterances: list[dict[str, Any]],
    current_board: dict[str, list[dict[str, Any]]],
    model_override: str | None = None,
    use_mock: bool = False,
    agenda_state: dict[str, Any] | None = None,
    facilitator_id: str | None = None,
    allow_omissions: bool = False,
) -> dict[str, Any]:
    plain = _plain_board(current_board)
    persona = personas.get_persona(facilitator_id)
    if use_mock:
        closing, actions = _mock_summarizer(plain, facilitator_id=persona.id)
        used_model = "mock"
        summary_meta: dict[str, Any] = {
            "strategy": "mock",
            "chunked": False,
            "chunk_count": 1,
            "input_chars": 0,
            "max_input_chars": 0,
            "utterance_count": len(utterances),
            "chunk_digests": [],
            "suspected_omissions": [],
            "auto_retried_omissions": False,
            "notice": None,
        }
    else:
        limits = _resolve_summarizer_limits()
        num_ctx = limits["num_ctx"]
        max_input_chars = limits["max_input_chars"]
        chunk_chars = limits["chunk_chars"]

        identity_prompt = personas.build_identity_prompt(persona.id)
        system_prompt = (
            f"{identity_prompt}\n"
            "あなたは会議の『まとめ役エージェント』として締めのコメントとネクストアクションを作成します。"
            "spoken_closing は音声合成で読み上げるため、記号を使わず3文以内の自然な話し言葉にしてください。"
            "会議の冒頭・中盤・終盤で合意された決定事項・担当・期限を漏らさず next_actions に含めてください。\n"
            "出力スキーマ（角括弧内は担当者名のみ、対象は作業本文に含める）:\n"
            '{"spoken_closing":"会議締めの口頭コメント","next_actions":["【担当者名】作業内容（期限）"]}'
        )
        agenda_context = _format_agenda_context(agenda, agenda_state)
        board_json = json.dumps(plain, ensure_ascii=False)
        user_prompt = (
            f"【会議名】{title}\n【アジェンダ】\n{agenda_context}\n\n"
            f"【最終ボード】\n{board_json}\n\n"
            f"【発言ログ】\n{_format_utterances(utterances)}"
        )
        input_chars = len(system_prompt) + len(user_prompt)

        if input_chars <= max_input_chars:
            parsed, used_model = _invoke_summarizer_json(
                meeting_id,
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                model_override=model_override,
                validator=_validate_summarizer_response,
                num_ctx=num_ctx,
                max_input_chars=max_input_chars,
            )
            closing, actions = _validate_summarizer_response(parsed)
            summary_meta = {
                "strategy": "single_pass",
                "chunked": False,
                "chunk_count": 1,
                "input_chars": input_chars,
                "max_input_chars": max_input_chars,
                "utterance_count": len(utterances),
                "chunk_digests": [],
                "suspected_omissions": [],
                "auto_retried_omissions": False,
                "notice": None,
            }
        else:
            chunk_system = (
                "あなたは長時間会議の『まとめ抽出エージェント』です。"
                "割り当てられた区間から、決定事項・アクション（担当と期限）・重要論点を1件も漏らさずJSONで抽出してください。"
                "該当がない配列は空配列 [] にしてください。\n"
                "出力スキーマ（角括弧内は担当者名のみ、対象は作業本文に含める）:\n"
                '{"decisions":["決定事項"],"action_items":["【担当者名】作業内容（期限）"],"key_points":["要点"]}'
            )
            prompt_title = title
            prompt_agenda = agenda_context
            fixed_meta_reserve = len(system_prompt) + 320
            if fixed_meta_reserve >= max_input_chars:
                raise SummarizerInputLimitExceededError(
                    f"まとめ役の設定上限（{max_input_chars}文字）が指示文より短いため確定を保留しました。",
                    input_chars=input_chars,
                    max_input_chars=max_input_chars,
                )
            max_meta_chars = max(120, (max_input_chars - fixed_meta_reserve) // 3)
            if len(prompt_title) + len(prompt_agenda) > max_meta_chars:
                title_keep = min(len(prompt_title), max(40, max_meta_chars // 3))
                prompt_title = prompt_title[:title_keep]
                agenda_keep = max(40, max_meta_chars - len(prompt_title))
                prompt_agenda = prompt_agenda[:agenda_keep]

            digest_blocks: list[str] = []
            chunk_digests_meta: list[dict[str, Any]] = []
            used_model = ""

            # ボード自体が長大な場合は分割抽出へ回し、最終統合プロンプトの超過を防ぐ
            reduce_base_without_board = (
                len(system_prompt)
                + len(prompt_title)
                + len(prompt_agenda)
                + 240
            )
            board_inline_budget = max(200, (max_input_chars - reduce_base_without_board) // 3)
            if len(board_json) <= board_inline_budget:
                board_for_reduce = board_json
            else:
                board_chunk_header_len = (
                    len(chunk_system) + len(prompt_title) + 140
                )
                avail_board_chunk = max_input_chars - board_chunk_header_len
                if avail_board_chunk < 120:
                    raise SummarizerInputLimitExceededError(
                        f"議事ボード項目が設定上限（{max_input_chars}文字）内に分割できないため確定を保留しました。",
                        input_chars=input_chars,
                        max_input_chars=max_input_chars,
                    )
                board_chunks = _split_board_into_chunks(
                    plain, min(chunk_chars, avail_board_chunk)
                )
                for b_idx, b_chunk in enumerate(board_chunks, start=1):
                    b_label = f"ボード整理 {b_idx}/{len(board_chunks)}"
                    b_user = (
                        f"【会議名】{prompt_title}\n"
                        f"【対象区間】{b_label}\n"
                        f"【議事ボード区間内容】\n{b_chunk}"
                    )
                    b_parsed, used_model = _invoke_summarizer_json(
                        meeting_id,
                        [
                            {"role": "system", "content": chunk_system},
                            {"role": "user", "content": b_user},
                        ],
                        model_override=model_override,
                        validator=_validate_chunk_summary_response,
                        num_ctx=num_ctx,
                        max_input_chars=max_input_chars,
                    )
                    b_digest = _validate_chunk_summary_response(b_parsed)
                    digest_blocks.append(_format_digest_block(b_label, b_digest))
                    chunk_digests_meta.append(
                        {
                            "part": b_idx,
                            "label": b_label,
                            "source": "board",
                            "seq_start": None,
                            "seq_end": None,
                            "decisions": b_digest["decisions"],
                            "action_items": b_digest["action_items"],
                            "key_points": b_digest["key_points"],
                        }
                    )
                board_for_reduce = "（長大ボードのため分割抽出サマリーに統合済み）"

            chunk_header_len = len(chunk_system) + len(prompt_title) + 160
            avail_utt_chunk = max_input_chars - chunk_header_len
            if utterances and avail_utt_chunk < 120:
                raise SummarizerInputLimitExceededError(
                    f"発言ログを設定上限（{max_input_chars}文字）内に分割できないため確定を保留しました。",
                    input_chars=input_chars,
                    max_input_chars=max_input_chars,
                )
            effective_chunk_chars = min(chunk_chars, max(120, avail_utt_chunk))
            chunks = _split_utterances_into_chunks(utterances, effective_chunk_chars)

            for idx, chunk in enumerate(chunks, start=1):
                seq_start = chunk[0].get("seq_no", idx)
                seq_end = chunk[-1].get("seq_no", seq_start)
                part_label = f"パート {idx}/{len(chunks)}（発言 {seq_start}〜{seq_end}）"
                chunk_user = (
                    f"【会議名】{prompt_title}\n"
                    f"【対象区間】{part_label}\n"
                    f"【区間発言ログ】\n{_format_utterances(chunk)}"
                )
                chunk_parsed, used_model = _invoke_summarizer_json(
                    meeting_id,
                    [
                        {"role": "system", "content": chunk_system},
                        {"role": "user", "content": chunk_user},
                    ],
                    model_override=model_override,
                    validator=_validate_chunk_summary_response,
                    num_ctx=num_ctx,
                    max_input_chars=max_input_chars,
                )
                chunk_digest = _validate_chunk_summary_response(chunk_parsed)
                digest_blocks.append(_format_digest_block(part_label, chunk_digest))
                chunk_digests_meta.append(
                    {
                        "part": idx,
                        "label": part_label,
                        "source": "utterances",
                        "seq_start": seq_start,
                        "seq_end": seq_end,
                        "decisions": chunk_digest["decisions"],
                        "action_items": chunk_digest["action_items"],
                        "key_points": chunk_digest["key_points"],
                    }
                )

            total_segments = len(digest_blocks)
            reduce_prefix = (
                f"【会議名】{prompt_title}\n【アジェンダ】\n{prompt_agenda}\n\n"
                f"【最終ボード】\n{board_for_reduce}\n\n"
                f"【分割抽出サマリー（全{total_segments}区間・冒頭〜終盤）】\n"
            )
            max_digest_chars = max_input_chars - len(system_prompt) - len(reduce_prefix) - 16
            condensed_blocks, condensed_model = _condense_digest_blocks_if_needed(
                meeting_id,
                digest_blocks,
                max_digest_chars=max_digest_chars,
                max_input_chars=max_input_chars,
                model_override=model_override,
                num_ctx=num_ctx,
            )
            if condensed_model:
                used_model = condensed_model

            reduce_user_prompt = reduce_prefix + "\n\n".join(condensed_blocks)
            parsed, used_model = _invoke_summarizer_json(
                meeting_id,
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": reduce_user_prompt},
                ],
                model_override=model_override,
                validator=_validate_summarizer_response,
                num_ctx=num_ctx,
                max_input_chars=max_input_chars,
            )
            closing, actions = _validate_summarizer_response(parsed)

            suspected_omissions = _find_suspected_omitted_chunk_actions(
                chunk_digests_meta, actions
            )
            auto_retried_omissions = False
            if suspected_omissions:
                omission_lines = "\n".join(
                    f"- [{item['chunk_label']}] {item['action_item']}"
                    for item in suspected_omissions
                )
                retry_appendix = (
                    "\n\n【欠落補完の再確認依頼】\n"
                    "前回の統合出力（next_actions）で、以下の区間抽出アクション（担当・作業・期限の組み合わせ）が確認できませんでした。"
                    "既存のアクションを維持したまま、欠落項目も各1行内に担当・作業・期限を揃えて漏れなく含めて再出力してください:\n"
                    f"{omission_lines}"
                )
                retry_user_prompt = reduce_user_prompt + retry_appendix
                if len(system_prompt) + len(retry_user_prompt) <= max_input_chars:
                    auto_retried_omissions = True
                    retry_parsed, used_model = _invoke_summarizer_json(
                        meeting_id,
                        [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": retry_user_prompt},
                        ],
                        model_override=model_override,
                        validator=_validate_summarizer_response,
                        num_ctx=num_ctx,
                        max_input_chars=max_input_chars,
                    )
                    closing, actions = _validate_summarizer_response(retry_parsed)
                    suspected_omissions = _find_suspected_omitted_chunk_actions(
                        chunk_digests_meta, actions
                    )

            chunk_count_for_meta = len(chunks) if chunks else total_segments
            notice_text = (
                f"発言ログまたはボードが長いため（発言{len(utterances)}件・約{input_chars}文字）、"
                f"{total_segments}区間に分割して決定事項・担当・期限を抽出・統合しました。"
                "確定議事録の内容に漏れがないかご確認ください。"
            )
            if suspected_omissions and allow_omissions:
                notice_text += (
                    f"（利用者確認の上、未照合アクション候補 {len(suspected_omissions)} 件を含む状態で確定しました）"
                )
            summary_meta = {
                "strategy": "chunked",
                "chunked": True,
                "chunk_count": chunk_count_for_meta,
                "input_chars": input_chars,
                "max_input_chars": max_input_chars,
                "utterance_count": len(utterances),
                "chunk_digests": chunk_digests_meta,
                "suspected_omissions": suspected_omissions,
                "auto_retried_omissions": auto_retried_omissions,
                "notice": notice_text,
            }

            if suspected_omissions and not allow_omissions:
                md_draft = build_markdown(
                    title, agenda, plain, actions, utterances, agenda_state=agenda_state
                )
                draft_result = {
                    "spoken_closing": closing,
                    "next_actions": actions,
                    "markdown_report": md_draft,
                    "model": used_model,
                    "summary_meta": summary_meta,
                }
                missing_preview = " / ".join(
                    f"{o['chunk_label']}: {o['action_item']}"
                    for o in suspected_omissions[:3]
                )
                raise SummarizerOmissionSuspectedError(
                    f"区間要約で検出したアクション（{len(suspected_omissions)}件: {missing_preview}）が"
                    "最終ネクストアクションで確認できなかったため、議事録の確定を保留しました。"
                    "該当箇所をご確認の上、ボード修正後に再実行するか、内容に問題なければそのまま確定してください。",
                    suspected_omissions=suspected_omissions,
                    draft_result=draft_result,
                )

    md = build_markdown(title, agenda, plain, actions, utterances, agenda_state=agenda_state)
    return {
        "spoken_closing": closing,
        "next_actions": actions,
        "markdown_report": md,
        "model": used_model,
        "summary_meta": summary_meta,
    }


def build_markdown(
    title: str,
    agenda: str,
    board: dict[str, list[str]],
    next_actions: list[str],
    utterances: list[dict[str, Any]],
    agenda_state: dict[str, Any] | None = None,
) -> str:
    def _b(items: list[str]) -> str:
        return "\n".join(f"- {x}" for x in items) if items else "- なし"

    agenda_items = (agenda_state or {}).get("items") or []
    agenda_lines: list[str] = []
    if agenda_items:
        for idx, it in enumerate(agenda_items, start=1):
            status = str(it.get("status", "pending"))
            mark = "[x]" if status == "done" else ("[-]" if status == "skipped" else "[ ]")
            alloc = int(it.get("allocated_minutes", 10))
            actual_sec = int(it.get("actual_seconds", 0))
            actual_label = _format_duration_jp(actual_sec) if actual_sec > 0 else "0分"
            status_suffix = "（スキップ）" if status == "skipped" else ""
            goal = str(it.get("goal", "")).strip()
            goal_suffix = f" / ゴール: {goal}" if goal else ""
            agenda_lines.append(
                f"- {mark} {idx}. {it.get('title', '')}（予定 {alloc}分 / 実績 {actual_label}{status_suffix}{goal_suffix}）"
            )
        if agenda.strip():
            agenda_lines.append(f"\n補足メモ（会議作成時の当初予定・メモ）: {agenda.strip()}")
        agenda_heading = "## アジェンダ・進行実績"
        agenda_body = "\n".join(agenda_lines)
    else:
        agenda_heading = "## アジェンダ"
        agenda_body = agenda.strip() or "（未設定）"

    return "\n".join(
        [
            f"# {title}",
            "",
            agenda_heading,
            agenda_body,
            "",
            "## 決定事項",
            _b(board.get("decisions", [])),
            "",
            "## クライアント要望",
            _b(board.get("requests", [])),
            "",
            "## 素材待ち・支給予定（次回引き継ぎ対象）",
            _b(board.get("waiting_materials", [])),
            "",
            "## 未決定事項・要確認（次回引き継ぎ対象）",
            _b(board.get("undecided", [])),
            "",
            "## ネクストアクション",
            _b(next_actions),
            "",
            "## 発言ログ",
            _format_utterances(utterances),
            "",
        ]
    )


def _is_non_board_utterance(text: str, speaker: str = "") -> bool:
    """疑問文・進行指示・挨拶など、議事ボード4分類へ登録すべきでない発話を判定する。"""
    t = text.strip()
    if not t:
        return True
    if speaker == "進行指示" or is_close_meeting_request(t):
        return True
    cmd, _ = detect_agenda_voice_command(t)
    if cmd is not None:
        return True

    concrete_board_keywords = ("確認後", "未定", "支給", "送付")
    question_markers = ("？", "?", "教えてください", "教えて", "整理して", "読み上げて", "どうなっ", "何があ")
    if any(k in t for k in question_markers) and not any(k in t for k in concrete_board_keywords):
        return True

    partial_summary_request_markers = (
        "まとめてください",
        "まとめてお願い",
        "まとめてほし",
        "まとめてもら",
        "要約して",
        "総括して",
        "ここまでのまとめ",
        "まとめを教えて",
    )
    if any(k in t for k in partial_summary_request_markers) or t.endswith(("まとめて", "まとめてね", "まとめてよ")):
        return True

    greeting_markers = ("こんにちは", "おはよう", "こんばんは", "聞こえますか", "聞こえてますか", "マイクテスト")
    if any(k in t for k in greeting_markers) and len(t) <= 25:
        return True

    if personas.is_identity_question(t):
        return True

    return False


_WAITING_MATERIAL_EXPLICIT_MARKERS: tuple[str, ...] = (
    "支給",
    "送付",
    "入稿",
    "提出",
    "共有予定",
    "ご用意",
    "用意して",
    "待ち",
    "届き次第",
    "届く予定",
    "来週送",
    "明日送",
    "後日送",
    "データをもらう",
    "素材をもらう",
)
_STRONG_UNDECIDED_MARKERS: tuple[str, ...] = (
    "未定",
    "未決定",
    "決まっていない",
    "決まってない",
    "決まらない",
    "保留",
    "持ち帰り",
    "要確認",
    "確認後",
    "確認中",
    "どうするか",
)
_WEAK_UNDECIDED_MARKERS: tuple[str, ...] = ("検討", "相談")
_EXPLICIT_DECISION_MARKERS: tuple[str, ...] = (
    "決定",
    "確定",
    "合意",
    "決まり",
    "決まった",
    "採用",
    "進めます",
    "OK",
    "オッケー",
    "にしました",
    "にしましょう",
    "としました",
)
_MATERIAL_NOUN_MARKERS: tuple[str, ...] = ("素材", "写真", "ロゴ", "データ", "画像", "動画素材")
_MATERIAL_PENDING_CONTEXT_MARKERS: tuple[str, ...] = (
    "予定",
    "もらう",
    "いただく",
    "必要",
    "まだ",
    "準備",
    "用意",
    "共有",
)


def _classify_mock_board_category(text: str) -> str:
    """デモモード（use_mock=True）の発話を議事ボード4分類へ判定する。"""
    t = text.strip()
    if any(k in t for k in _WAITING_MATERIAL_EXPLICIT_MARKERS):
        return "waiting_materials"
    if any(k in t for k in _STRONG_UNDECIDED_MARKERS):
        return "undecided"
    has_decision = any(k in t for k in _EXPLICIT_DECISION_MARKERS)
    if any(k in t for k in _WEAK_UNDECIDED_MARKERS) and not has_decision:
        return "undecided"
    if has_decision:
        return "decisions"
    if any(n in t for n in _MATERIAL_NOUN_MARKERS) and any(c in t for c in _MATERIAL_PENDING_CONTEXT_MARKERS):
        return "waiting_materials"
    return "requests"


def _mock_scribe(utterances: list[dict[str, Any]], base: dict[str, list[str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {c: list(base.get(c, [])) for c in db.CATEGORIES}
    seen = {x for items in out.values() for x in items}
    for u in utterances:
        t = str(u.get("text", "")).strip()
        speaker = str(u.get("speaker", "")).strip()
        if _is_non_board_utterance(t, speaker) or t in seen:
            continue
        seen.add(t)
        cat = _classify_mock_board_category(t)
        out[cat].append(t)
    return out


def _mock_facilitator(
    board: dict[str, list[str]],
    remaining: int,
    question: str,
    agenda_state: dict[str, Any] | None = None,
    agenda_event: str = "",
    event_meta: dict[str, Any] | None = None,
    facilitator_id: str | None = None,
) -> dict[str, str]:
    persona = personas.get_persona(facilitator_id)
    state = agenda_state or {}
    meta = event_meta or {}
    current = meta.get("item") or state.get("current_item")
    prev_item = meta.get("previous_item")
    next_item = state.get("next_item")

    if question.strip() and personas.is_identity_question(question):
        return {
            "spoken_message": f"進行を担当している{persona.surname}です。会議の論点整理やタイムキープをお手伝いしますね。",
            "next_focus": f"担当ファシリテーター：{persona.surname}",
            "model": "mock",
        }

    if agenda_event == "start" and current:
        total_cnt = int(state.get("total_count", 1))
        total_mins = int(state.get("total_allocated_minutes", remaining))
        title = str(current.get("title", "第1議題"))
        alloc = int(current.get("allocated_minutes", 10))
        goal = str(current.get("goal", "")).strip()
        goal_part = f"ゴールは{goal}です。" if goal else ""
        msg = (
            f"こんにちは、本日進行を担当する{persona.surname}です。ご用の際は「{persona.surname}さん」と声をかけてくださいね。"
            f"本日は全{total_cnt}議題、合計{total_mins}分の予定です。まずは{title}を{alloc}分で進めましょう。{goal_part}"
        )
        return {"spoken_message": msg, "next_focus": f"議題1：{title}"[:30], "model": "mock"}

    if agenda_event == "warning" and current:
        title = str(current.get("title", "現在の議題"))
        rem_sec = max(1, int(current.get("remaining_seconds", 60)))
        rem_label = _format_duration_jp(rem_sec)
        msg = f"{title}の残り時間がおよそ{rem_label}となりました。ここまでの結論や確認事項を整理しておきましょう。"
        return {"spoken_message": msg, "next_focus": f"残り{rem_label}：{title}"[:30], "model": "mock"}

    if agenda_event == "overtime" and current:
        title = str(current.get("title", "現在の議題"))
        if next_item:
            next_title = str(next_item.get("title", "次の議題"))
            msg = f"{title}の予定時間になりました。5分延長しますか、それとも次の{next_title}へ移りますか？"
        else:
            msg = f"{title}の予定時間になりました。5分延長しますか、それとも本日のまとめに進みますか？"
        return {"spoken_message": msg, "next_focus": f"時間超過：{title}"[:30], "model": "mock"}

    if agenda_event == "transition" and current:
        title = str(current.get("title", "次の議題"))
        alloc = int(current.get("allocated_minutes", 10))
        prev_title = str(prev_item.get("title", "")) if prev_item else ""
        prefix = f"{prev_title}を終えて、" if prev_title else ""
        goal = str(current.get("goal", "")).strip()
        goal_part = f"目標は{goal}です。" if goal else ""
        msg = f"{prefix}次の議題、{title}に移ります。目安は{alloc}分です。{goal_part}ご意見をお願いします。"
        return {"spoken_message": msg, "next_focus": title[:30], "model": "mock"}

    if agenda_event == "all_done":
        msg = "予定していた全てのアジェンダが完了しました。追加の確認事項がなければ、会議を締めて議事録を作成しましょうか？"
        return {"spoken_message": msg, "next_focus": "全議題完了・まとめ確認", "model": "mock"}

    if agenda_event == "extend" and current:
        title = str(current.get("title", "現在の議題"))
        add_mins = int(meta.get("add_minutes", 5))
        msg = f"{title}を{add_mins}分延長しました。この時間で合意ラインを固めていきましょう。"
        return {"spoken_message": msg, "next_focus": f"延長中：{title}"[:30], "model": "mock"}

    u = board.get("undecided", [])
    w = board.get("waiting_materials", [])
    if question.strip():
        msg = f"ここまでの整理をお伝えします。要望が{len(board.get('requests', []))}件、素材待ちが{len(w)}件、未決定事項が{len(u)}件です。"
        if u:
            msg += f"特に、{u[0]}について確認担当を決めておくとスムーズです。"
        focus = u[0][:28] if u else (str(current.get("title", ""))[:28] if current else "全体スケジュールの確認")
    elif current:
        title = str(current.get("title", ""))
        rem_sec = int(current.get("remaining_seconds", 0))
        time_msg = f"残り約{_format_duration_jp(rem_sec)}" if rem_sec >= 0 else f"予定を{_format_duration_jp(abs(rem_sec))}超過"
        if u:
            msg = f"現在は{title}で{time_msg}、全体では残り{remaining}分です。未決定の{u[0]}から決めておきませんか？"
        else:
            msg = f"現在は{title}で{time_msg}、全体では残り{remaining}分です。このまま論点の合意を進めましょう。"
        focus = f"{title}（{time_msg}）"[:30]
    elif u:
        msg = f"残り{remaining}分となりました。未決定事項が{len(u)}件あります。先に{u[0]}の期限と担当だけ決めておきませんか？"
        focus = f"未決定事項の解消（残り{len(u)}件）"
    else:
        msg = f"残り{remaining}分です。主要な論点は整理できていますので、素材支給スケジュールの最終確認に進みましょう。"
        focus = "素材支給スケジュールの最終確認"
    return {"spoken_message": msg, "next_focus": focus, "model": "mock"}


def _mock_summarizer(
    board: dict[str, list[str]],
    facilitator_id: str | None = None,
) -> tuple[str, list[str]]:
    persona = personas.get_persona(facilitator_id)
    closing = (
        f"本日の打ち合わせお疲れ様でした。進行を担当した{persona.surname}です。"
        f"決定事項{len(board.get('decisions', []))}件、"
        f"ご要望{len(board.get('requests', []))}件、次回へ引き継ぐ確認事項・素材待ちは"
        f"{len(board.get('waiting_materials', [])) + len(board.get('undecided', []))}件です。"
    )
    actions = [f"【素材支給】{x}" for x in board.get("waiting_materials", [])] + [
        f"【要確認】{x}" for x in board.get("undecided", [])
    ]
    if not actions:
        actions.append("【制作担当】決定事項をもとに画面構成案を作成")
    return closing, actions


def _mock_voice_turn(
    user_text: str,
    utterances: list[dict[str, Any]],
    base_board: dict[str, list[str]],
    remaining: int,
    agenda_state: dict[str, Any] | None = None,
    facilitator_id: str | None = None,
    defer_scribe: bool = False,
) -> dict[str, Any]:
    persona = personas.get_persona(facilitator_id)
    t = user_text.strip()
    if is_close_meeting_request(t):
        return {
            "action": "summarize",
            "board": base_board,
            "spoken_message": "",
            "next_focus": "会議の締め・まとめ出力",
            "model": "mock",
        }

    cmd, mins = detect_agenda_voice_command(t)
    if cmd is not None and (agenda_state or {}).get("total_count", 0) > 0:
        return {
            "action": cmd,
            "extend_minutes": mins or 5,
            "board": base_board,
            "spoken_message": "",
            "next_focus": "アジェンダ進行操作",
            "model": "mock",
        }

    if personas.is_identity_question(t):
        return {
            "action": "facilitate",
            "board": base_board,
            "spoken_message": f"はい、進行を担当している{persona.surname}です。論点の整理や記録をお手伝いしますので、いつでも声をかけてくださいね。",
            "next_focus": f"担当ファシリテーター：{persona.surname}",
            "model": "mock",
        }

    is_greeting = any(k in t for k in ("こんにちは", "おはよう", "こんばんは", "よろしく", "聞こえ", "テスト"))
    is_facilitation = any(k in t for k in ("進めて", "進行", "振って", "ファシリ", "走りテータ", "アジェンダ"))
    is_question = any(
        k in t
        for k in (
            "教えて",
            "何があ",
            "どうなっ",
            "整理して",
            "状況",
            "？",
            "?",
            "まとめて",
            "まとめを",
            "ここまでのまとめ",
            "要約して",
            "総括して",
        )
    )

    if is_greeting:
        return {
            "action": "facilitate",
            "board": base_board,
            "spoken_message": f"こんにちは、{persona.surname}です！しっかり聞こえていますよ。本日の打ち合わせの進行と記録を担当しますので、何でも話しかけてくださいね。",
            "next_focus": "議題の確認・ヒアリング開始",
            "model": "mock",
        }

    if is_facilitation:
        current = (agenda_state or {}).get("current_item")
        undecided = base_board.get("undecided", [])
        if current:
            msg = f"承知しました。現在は議題「{current.get('title')}」の時間です。こちらについてご意見を伺えますでしょうか？"
            focus = str(current.get("title", ""))[:30]
        elif undecided:
            msg = f"承知しました。現在、{undecided[0]}が未決定になっていますので、こちらについてご担当者様からご意見を伺えますでしょうか？"
            focus = "アジェンダに沿った意見ヒアリング"
        else:
            msg = "承知しました。それではアジェンダに沿って、順番に確認を進めていきましょう。"
            focus = "アジェンダに沿った意見ヒアリング"
        return {
            "action": "facilitate",
            "board": base_board,
            "spoken_message": msg,
            "next_focus": focus,
            "model": "mock",
        }

    if is_question:
        if "未決" in t or "確認" in t:
            items = base_board.get("undecided", [])
            msg = (
                f"現在の未決定事項は{len(items)}件です。{items[0]}などが残っています。"
                if items
                else "現在、未決定事項はまだ登録されていません。"
            )
        elif "素材" in t or "写真" in t:
            items = base_board.get("waiting_materials", [])
            msg = (
                f"素材待ちは{len(items)}件です。{items[0]}を予定しています。"
                if items
                else "現在、素材待ちの項目はありません。"
            )
        else:
            res = _mock_facilitator(
                base_board,
                remaining,
                t,
                agenda_state=agenda_state,
                facilitator_id=persona.id,
            )
            msg = res["spoken_message"]
        return {
            "action": "facilitate",
            "board": base_board,
            "spoken_message": msg,
            "next_focus": "論点の整理・確認",
            "model": "mock",
        }

    if _is_non_board_utterance(t):
        res = _mock_facilitator(
            base_board,
            remaining,
            t,
            agenda_state=agenda_state,
            facilitator_id=persona.id,
        )
        return {
            "action": "facilitate",
            "board": base_board,
            "spoken_message": res["spoken_message"],
            "next_focus": res["next_focus"],
            "model": "mock",
        }

    # 会議の具体的な発言だった場合はボードへ追加して復唱返答する
    updated = base_board if defer_scribe else _mock_scribe(utterances, base_board)
    cat_labels = {
        "waiting_materials": "素材待ち",
        "undecided": "未決定事項",
        "decisions": "決定事項",
        "requests": "クライアント要望",
    }
    cat_label = cat_labels[_classify_mock_board_category(t)]

    return {
        "action": "record_and_reply",
        "board": updated,
        "spoken_message": f"承知しました。今の内容を{cat_label}として議事ボードに記録しました。続けてどうぞお話しください。",
        "next_focus": f"{cat_label}を記録済み（議論継続）",
        "model": "mock",
    }
