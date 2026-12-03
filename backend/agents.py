from __future__ import annotations

import json
import re
import time
import urllib.request
from typing import Any

from backend import config, db, personas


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
    cfg = config.load_models_config()
    agents_cfg = cfg.get("agents", {})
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
        }

    return {
        "roles": roles,
        "missing_models": missing_models,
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
) -> tuple[dict[str, Any], str]:
    model, temp, timeout, keep_alive = _resolve_agent_params(role, model_override)
    url = f"{config.OLLAMA_BASE_URL}/api/chat"
    last_err: Exception | None = None

    for _ in range(max_retries + 1):
        started = time.perf_counter()
        payload = {
            "model": model,
            "stream": False,
            "format": "json",
            "keep_alive": keep_alive,
            "options": {"temperature": temp},
            "messages": messages,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                raw = json.loads(res.read().decode("utf-8"))
            parsed = json.loads(raw.get("message", {}).get("content", "{}"))
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            db.log_agent_run(meeting_id, role, model, elapsed_ms, True)
            return parsed, model
        except Exception as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            db.log_agent_run(meeting_id, role, model, elapsed_ms, False)
            last_err = exc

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
        lines.append(f"補足メモ: {agenda.strip()}")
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


def run_scribe(
    meeting_id: str,
    agenda: str,
    utterances: list[dict[str, Any]],
    current_board: dict[str, list[dict[str, Any]]],
    model_override: str | None = None,
    use_mock: bool = False,
    agenda_state: dict[str, Any] | None = None,
) -> dict[str, list[str]]:
    plain = _plain_board(current_board)
    if use_mock:
        return _mock_scribe(utterances, plain)

    system_prompt = (
        "あなたは対面会議に同席している優秀な『書記エージェント』です。"
        "会議アジェンダ・現在の議事ボード（前回からの引き継ぎ項目を含む）・発言ログを読み、"
        "最新状態の4分類ボードをJSONのみで出力してください。\n"
        "出力スキーマ:\n"
        '{"decisions":["決定・合意事項"],"requests":["クライアント要望"],'
        '"waiting_materials":["素材待ち・支給予定"],"undecided":["未決定事項・確認待ち"]}\n'
        "※未決定だった項目が合意された場合は undecided から外し decisions へ移動してください。"
    )
    user_prompt = (
        f"【アジェンダ】\n{_format_agenda_context(agenda, agenda_state)}\n\n"
        f"【現在のボード】\n{json.dumps(plain, ensure_ascii=False)}\n\n"
        f"【発言ログ】\n{_format_utterances(utterances)}"
    )
    parsed, _ = _call_ollama_json_with_retry(
        meeting_id,
        "scribe",
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        model_override=model_override,
    )
    normalized: dict[str, list[str]] = {c: [] for c in db.CATEGORIES}
    for cat in db.CATEGORIES:
        val = parsed.get(cat, plain.get(cat, []))
        if isinstance(val, list):
            normalized[cat] = [str(x).strip() for x in val if str(x).strip()]
    return normalized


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
    )
    return {
        "spoken_message": str(
            parsed.get("spoken_message", "ここまでの論点を整理しました。未決定事項の確認を進めましょう。")
        ).strip(),
        "next_focus": str(parsed.get("next_focus", "未決定事項の確認")).strip(),
        "model": used_model,
    }


def is_close_meeting_request(text: str) -> bool:
    """発話が『会議の締め・終了・まとめ依頼』かどうかを判定する（同音異義語の『閉めて』も考慮）。"""
    t = text.strip()
    close_keywords = (
        "締めて",
        "閉めて",
        "締めくく",
        "終わりにし",
        "終わらし",
        "会議を終わ",
        "会議終了",
        "まとめて",
        "まとめをお願い",
        "総括して",
    )
    return any(k in t for k in close_keywords)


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
        )

    identity_prompt = personas.build_identity_prompt(persona.id)
    system_prompt = (
        f"{identity_prompt}\n"
        "参加者からあなた（ファシリテーター）宛てに声で話しかけられました。相手の発言意図に応じて action を判定し、自然な話し言葉で返答してください。\n"
        "- 会議を終了・締める・全体まとめを求められた場合: action を \"summarize\" にする\n"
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
    )
    action = str(parsed.get("action", "facilitate")).strip()
    new_board = plain
    if action == "record_and_reply":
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
) -> dict[str, Any]:
    plain = _plain_board(current_board)
    persona = personas.get_persona(facilitator_id)
    if use_mock:
        closing, actions = _mock_summarizer(plain, facilitator_id=persona.id)
        used_model = "mock"
    else:
        identity_prompt = personas.build_identity_prompt(persona.id)
        system_prompt = (
            f"{identity_prompt}\n"
            "あなたは会議の『まとめ役エージェント』として締めのコメントとネクストアクションを作成します。"
            "spoken_closing は音声合成で読み上げるため、記号を使わず3文以内の自然な話し言葉にしてください。\n"
            "出力スキーマ:\n"
            '{"spoken_closing":"会議締めの口頭コメント","next_actions":["【担当/対象】やること（期限目安）"]}'
        )
        user_prompt = (
            f"【会議名】{title}\n【アジェンダ】\n{_format_agenda_context(agenda, agenda_state)}\n\n"
            f"【最終ボード】\n{json.dumps(plain, ensure_ascii=False)}\n\n"
            f"【発言ログ】\n{_format_utterances(utterances)}"
        )
        parsed, used_model = _call_ollama_json_with_retry(
            meeting_id,
            "summarizer",
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            model_override=model_override,
        )
        closing = str(
            parsed.get("spoken_closing", "本日の打ち合わせ内容を整理しました。議事録をご確認ください。")
        ).strip()
        raw_actions = parsed.get("next_actions", [])
        actions = [str(a).strip() for a in raw_actions if str(a).strip()] if isinstance(raw_actions, list) else []

    md = build_markdown(title, agenda, plain, actions, utterances, agenda_state=agenda_state)
    return {
        "spoken_closing": closing,
        "next_actions": actions,
        "markdown_report": md,
        "model": used_model,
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
            agenda_lines.append(f"\n補足メモ: {agenda.strip()}")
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

    greeting_markers = ("こんにちは", "おはよう", "こんばんは", "聞こえますか", "聞こえてますか", "マイクテスト")
    if any(k in t for k in greeting_markers) and len(t) <= 25:
        return True

    if personas.is_identity_question(t):
        return True

    return False


def _mock_scribe(utterances: list[dict[str, Any]], base: dict[str, list[str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {c: list(base.get(c, [])) for c in db.CATEGORIES}
    seen = {x for items in out.values() for x in items}
    for u in utterances:
        t = str(u.get("text", "")).strip()
        speaker = str(u.get("speaker", "")).strip()
        if _is_non_board_utterance(t, speaker) or t in seen:
            continue
        seen.add(t)
        if any(k in t for k in ("支給", "送付", "素材", "写真", "ロゴ", "待ち")):
            out["waiting_materials"].append(t)
        elif any(k in t for k in ("未定", "確認後", "検討", "どうするか", "相談")):
            out["undecided"].append(t)
        elif any(k in t for k in ("決定", "決まり", "合意", "進めます", "OK")):
            out["decisions"].append(t)
        else:
            out["requests"].append(t)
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
    is_question = any(k in t for k in ("教えて", "何があ", "どうなっ", "整理して", "状況", "？", "?"))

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

    # 会議の具体的な発言だった場合はボードへ追加して復唱返答する
    updated = _mock_scribe(utterances, base_board)
    if any(k in t for k in ("支給", "送付", "素材", "写真", "ロゴ", "待ち")):
        cat_label = "素材待ち"
    elif any(k in t for k in ("未定", "確認後", "検討", "どうするか", "相談")):
        cat_label = "未決定事項"
    elif any(k in t for k in ("決定", "決まり", "合意", "進めます", "OK")):
        cat_label = "決定事項"
    else:
        cat_label = "クライアント要望"

    return {
        "action": "record_and_reply",
        "board": updated,
        "spoken_message": f"承知しました。今の内容を{cat_label}として議事ボードに記録しました。続けてどうぞお話しください。",
        "next_focus": f"{cat_label}を記録済み（議論継続）",
        "model": "mock",
    }
