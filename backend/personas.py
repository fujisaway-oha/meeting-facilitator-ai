from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Literal

ResponseMode = Literal["name_only", "name_or_request", "always"]


@dataclass(frozen=True)
class VoiceOption:
    speaker_id: int
    label: str
    description: str


@dataclass(frozen=True)
class FacilitatorPersona:
    id: str
    surname: str
    reading: str
    role_tag: str
    description: str
    style_instruction: str
    aliases: tuple[str, ...]
    greeting_template: str
    default_speaker_id: int
    voice_options: tuple[VoiceOption, ...]

    def build_greeting(self) -> str:
        return self.greeting_template


PERSONAS: dict[str, FacilitatorPersona] = {
    "hinata": FacilitatorPersona(
        id="hinata",
        surname="日向",
        reading="ひなた",
        role_tag="アクティブ進行",
        description="ブレスト・意見出し向き",
        style_instruction="明るく前向きでテンポよく、参加者の意見を引き出すアクティブな進行トーンで話してください。",
        aliases=(
            "日向",
            "ひなた",
            "ヒナタ",
            "陽向",
            "日向さん",
            "ひなたさん",
            "ヒナタさん",
            "日向ちゃん",
            "ひなたちゃん",
        ),
        greeting_template=(
            "こんにちは、進行を担当する日向です。"
            "会議の発言を記録しながら、論点整理と最後のまとめをサポートします。"
            "ご用の際は「日向さん」と声をかけてくださいね。"
        ),
        default_speaker_id=8,
        voice_options=(
            VoiceOption(8, "春日部つむぎ（ノーマル）", "明るく親しみやすい"),
            VoiceOption(70, "満別花丸（元気）", "ハキハキ・アクティブ"),
            VoiceOption(2, "四国めたん（ノーマル）", "はっきり明瞭"),
        ),
    ),
    "asakura": FacilitatorPersona(
        id="asakura",
        surname="朝倉",
        reading="あさくら",
        role_tag="モーニング・定番",
        description="爽やか・定例会議向き",
        style_instruction="爽やかで落ち着きがあり、安心感のある丁寧な進行トーンで話してください。",
        aliases=(
            "朝倉",
            "あさくら",
            "アサクラ",
            "浅倉",
            "麻倉",
            "朝倉さん",
            "あさくらさん",
            "アサクラさん",
        ),
        greeting_template=(
            "こんにちは、進行を担当する朝倉です。"
            "会議の発言を記録しながら、論点整理と最後のまとめをサポートします。"
            "ご用の際は「朝倉さん」と声をかけてくださいね。"
        ),
        default_speaker_id=20,
        voice_options=(
            VoiceOption(20, "もち子さん（ノーマル）", "柔らかく親しみやすい"),
            VoiceOption(46, "小夜/SAYO（ノーマル）", "透明感があり自然"),
            VoiceOption(10, "雨晴はう（ノーマル）", "明るく爽やか"),
        ),
    ),
    "minase": FacilitatorPersona(
        id="minase",
        surname="水瀬",
        reading="みなせ",
        role_tag="スマート進行",
        description="商談・クライアント向け",
        style_instruction="簡潔で洗練された、商談やクライアント対応に適したスマートで丁寧な進行トーンで話してください。",
        aliases=(
            "水瀬",
            "みなせ",
            "ミナセ",
            "皆瀬",
            "水瀬さん",
            "みなせさん",
            "ミナセさん",
        ),
        greeting_template=(
            "こんにちは、進行を担当する水瀬です。"
            "会議の発言を記録しながら、論点整理と最後のまとめをサポートします。"
            "ご用の際は「水瀬さん」と声をかけてくださいね。"
        ),
        default_speaker_id=14,
        voice_options=(
            VoiceOption(14, "冥鳴ひまり（ノーマル）", "落ち着いた知的トーン"),
            VoiceOption(29, "No.7（ノーマル）", "クールでスマート"),
            VoiceOption(23, "WhiteCUL（ノーマル）", "凛として明瞭"),
        ),
    ),
}

DEFAULT_FACILITATOR_ID = "hinata"

GENERIC_FACILITATOR_CALLS: tuple[str, ...] = (
    "ファシリテーター",
    "ファシリテータ",
    "ファシリ",
    "走りテータ",
    "進行役",
    "司会",
    "aiさん",
    "エーアイさん",
    "アバターさん",
)

DIRECT_FACILITATOR_REQUEST_MARKERS: tuple[str, ...] = (
    "論点整理",
    "論点を整理",
    "ボードを整理",
    "ボード整理",
    "整理して",
    "未決定事項を教えて",
    "未決事項を教えて",
    "素材待ちを教えて",
    "ここまでのまとめ",
    "まとめてください",
    "まとめをお願い",
    "総括して",
    "会議を締めて",
    "会議を閉めて",
    "会議を終わ",
    "会議を始め",
    "会議を開始",
    "次の議題",
    "次のテーマ",
    "延長して",
    "進めてください",
    "自己紹介",
    "名前を教えて",
    "お名前は",
    "聞こえますか",
    "聞こえてますか",
)

_FOLLOWUP_REPLY_MARKERS: tuple[str, ...] = (
    "はい",
    "ええ",
    "うん",
    "いいえ",
    "お願い",
    "延長",
    "次へ",
    "次に",
    "進めて",
    "進んで",
    "大丈夫",
    "不要",
    "そのまま",
    "続けて",
    "締め",
    "終わ",
)

_WHITESPACE_RE = re.compile(r"[\s　]+")
_NON_NAME_COMPOUNDS_RE = re.compile(r"(日向ぼっこ|日向水|日向臭[いく]?)")
_OTHER_NAMED_ENTITY_RE = re.compile(
    r"(サービス|商品|製品|案件|プロジェクト|サイト|アプリ|会社|機能|プラン|イベント|メニュー|ファイル|ボタン|ページ|ブランド|チーム|担当者|画面|ロゴ|カラー|色|名称|タイトル|ドメイン|ツール|システム)の?お?名前"
)
_DECLARATIVE_DECISION_RE = re.compile(
    r"(決定|決まり|決まった|確定|合意|採用|にします|にしました|とする|とします)"
)
_QUESTION_OR_REQUEST_RE = re.compile(
    r"(？|\?|教えて|何ですか|なんですか|何です|なんです|ですか|でしょうか|ますか|だれ|誰|ください|お願い)"
)


def normalize_facilitator_id(facilitator_id: str | None) -> str:
    key = (facilitator_id or "").strip().lower()
    if key in PERSONAS:
        return key
    return DEFAULT_FACILITATOR_ID


def get_persona(facilitator_id: str | None = None) -> FacilitatorPersona:
    return PERSONAS[normalize_facilitator_id(facilitator_id)]


def resolve_speaker_id(
    facilitator_id: str | None = None,
    speaker_id: int | None = None,
) -> int:
    """アバターごとに許可された話者ID、またはそのアバターの標準話者IDを返す。"""
    persona = get_persona(facilitator_id)
    if speaker_id is not None:
        allowed_ids = {opt.speaker_id for opt in persona.voice_options}
        if speaker_id in allowed_ids:
            return speaker_id
    return persona.default_speaker_id


def list_persona_voice_presets() -> dict[str, dict[str, Any]]:
    return {
        pid: {
            "default_speaker_id": persona.default_speaker_id,
            "options": [
                {
                    "speaker_id": opt.speaker_id,
                    "label": opt.label,
                    "description": opt.description,
                }
                for opt in persona.voice_options
            ],
        }
        for pid, persona in PERSONAS.items()
    }


def normalize_response_mode(mode: str | None) -> ResponseMode:
    val = (mode or "").strip().lower()
    if val in ("name_only", "name_or_request", "always"):
        return val  # type: ignore[return-value]
    return "name_only"


def build_identity_prompt(facilitator_id: str | None = None) -> str:
    persona = get_persona(facilitator_id)
    return (
        f"あなたの名前は「{persona.surname}（{persona.reading}）」です。"
        f"会議室のモニターから参加している『進行役（AIファシリテーター）』で、担当スタイルは「{persona.role_tag}（{persona.description}）」です。\n"
        f"{persona.style_instruction}\n"
        f"参加者から「{persona.surname}」「{persona.surname}さん」「{persona.reading}」「ファシリテーター」などと呼ばれた場合は、"
        f"あなた自身への呼びかけとして認識し、名前を尋ねられた場合や自己紹介を求められた場合は自分が「{persona.surname}」であることを自然に答えてください。"
    )


def build_whisper_initial_prompt(facilitator_id: str | None = None) -> str:
    active = get_persona(facilitator_id)
    other_names = [
        f"{p.surname}さん、{p.reading}"
        for pid, p in PERSONAS.items()
        if pid != active.id
    ]
    names_hint = f"{active.surname}さん、{active.surname}、{active.reading}、" + "、".join(other_names)
    return (
        f"Web制作の打ち合わせ会議。ファシリテーター、{names_hint}、"
        "議事録、アジェンダ、決定事項、クライアント要望、素材待ち、未決定事項、"
        "論点整理、本日のまとめ、会議を締めてください。"
    )


def _normalize_for_match(text: str) -> str:
    return _WHITESPACE_RE.sub("", text.strip()).lower()


def is_followup_reply(text: str) -> bool:
    """アバターの問いかけ直後の返答待ちウィンドウで、返答・進行指示らしい発話かを判定する。"""
    normalized = _normalize_for_match(text)
    if not normalized:
        return False
    if any(marker.lower() in normalized for marker in DIRECT_FACILITATOR_REQUEST_MARKERS):
        return True
    return any(marker.lower() in normalized for marker in _FOLLOWUP_REPLY_MARKERS)


def is_addressed_to_facilitator(
    text: str,
    facilitator_id: str | None = None,
    mode: str | None = "name_only",
    expect_reply: bool = False,
) -> tuple[bool, str]:
    """発話がファシリテーターへの呼びかけ／指示かどうかを判定する。"""
    resolved_mode = normalize_response_mode(mode)
    if resolved_mode == "always":
        return True, "always"

    normalized = _normalize_for_match(text)
    if not normalized:
        return False, "empty"

    persona = get_persona(facilitator_id)
    alias_target = _NON_NAME_COMPOUNDS_RE.sub("", normalized)
    for alias in persona.aliases:
        if alias.lower() in alias_target:
            return True, "name_match"

    for generic in GENERIC_FACILITATOR_CALLS:
        if generic.lower() in normalized:
            return True, "role_match"

    if resolved_mode == "name_or_request":
        for marker in DIRECT_FACILITATOR_REQUEST_MARKERS:
            if marker.lower() in normalized:
                return True, "direct_request"

    if expect_reply and is_followup_reply(text):
        return True, "followup_reply"

    return False, "not_addressed"


def is_identity_question(text: str) -> bool:
    """発話がファシリテーター自身の名前・自己紹介を尋ねているかを判定する。"""
    normalized = _normalize_for_match(text)
    if not normalized:
        return False

    explicit_identity_markers = (
        "自己紹介",
        "あなたは誰",
        "あなたはだれ",
        "君は誰",
        "きみはだれ",
        "誰ですか",
        "だれですか",
        "何者",
        "名前を認識して",
    )
    if any(m in normalized for m in explicit_identity_markers):
        return True

    if "自分の名前" in normalized and (
        _QUESTION_OR_REQUEST_RE.search(normalized) or not _DECLARATIVE_DECISION_RE.search(normalized)
    ):
        return True

    # サービス名・商品名など他対象の名前、または決定事項の平叙文は除外する
    if _OTHER_NAMED_ENTITY_RE.search(normalized):
        return False
    if _DECLARATIVE_DECISION_RE.search(normalized) and not _QUESTION_OR_REQUEST_RE.search(normalized):
        return False

    name_question_markers = (
        "名前を教えて",
        "名前教えて",
        "お名前を教えて",
        "お名前教えて",
        "名前は何",
        "名前はなん",
        "名前ですか",
        "お名前は",
        "あなたの名前",
        "ファシリテーターの名前",
        "進行役の名前",
        "司会の名前",
    )
    if any(m in normalized for m in name_question_markers):
        return True

    if "名前は" in normalized and (
        _QUESTION_OR_REQUEST_RE.search(normalized) or normalized.endswith(("名前は", "名前は？", "名前は?"))
    ):
        return True

    return False
