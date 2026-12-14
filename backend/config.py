from __future__ import annotations

import logging
import math
import os
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore
except ImportError:
    yaml = None

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
VIDEOS_DIR = Path(os.getenv("VIDEOS_DIR", str(BASE_DIR / "videos")))
MODELS_DIR = Path(os.getenv("MODELS_DIR", str(BASE_DIR / "models")))
FRONTEND_DIST_DIR = Path(os.getenv("FRONTEND_DIST_DIR", str(BASE_DIR / "frontend_dist")))
CONFIG_PATH = Path(os.getenv("CONFIG_PATH", str(BASE_DIR / "config" / "models.yaml")))

APP_PASSCODE = os.getenv("APP_PASSCODE", "1234")
APP_SECRET_KEY = os.getenv("APP_SECRET_KEY", "local-meeting-facilitator-dev-secret")

OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
VOICEVOX_BASE_URL = os.getenv("VOICEVOX_BASE_URL", "http://127.0.0.1:50021").rstrip("/")
VOICEVOX_SPEAKER_ID = int(os.getenv("VOICEVOX_SPEAKER_ID", "3"))

WHISPER_MODEL = os.getenv("WHISPER_MODEL", "small")
WHISPER_DEVICE = os.getenv("WHISPER_DEVICE", "cpu")
WHISPER_COMPUTE_TYPE = os.getenv("WHISPER_COMPUTE_TYPE", "int8")

REQUIRED_AGENT_ROLES: tuple[str, ...] = ("facilitator", "scribe", "summarizer")
_LAST_CONFIG_WARNING_KEY: str | None = None


def _default_models_config() -> dict[str, Any]:
    return {
        "ollama": {"request_timeout_sec": 90, "keep_alive": -1},
        "agents": {
            "facilitator": {
                "model": "llama3.1:latest",
                "temperature": 0.4,
                "cooldown_sec": 300,
                "silence_wait_ms": 2500,
            },
            "scribe": {"model": "llama3.1:latest", "temperature": 0.1},
            "summarizer": {
                "model": "llama3.1:latest",
                "temperature": 0.2,
                "num_ctx": 8192,
                "max_input_chars": 12000,
                "chunk_chars": 4500,
            },
        },
    }


# 数値設定項目の許容型・範囲・既定値仕様: (kind, min_val, max_val, default_val, label)
_OLLAMA_NUMERIC_SPECS: dict[str, tuple[str, int | float, int | float, int | float, str]] = {
    "request_timeout_sec": ("int", 1, 86400, 90, "1〜86400 の整数"),
    "keep_alive": ("int", -1, 31536000, -1, "-1〜31536000 の整数"),
}

_AGENT_NUMERIC_SPECS: dict[str, tuple[str, int | float, int | float, int | float, str]] = {
    "temperature": ("float", 0.0, 2.0, 0.2, "0.0〜2.0 の数値"),
    "cooldown_sec": ("int", 0, 86400, 300, "0〜86400 の整数"),
    "silence_wait_ms": ("int", 0, 600000, 2500, "0〜600000 の整数"),
    "num_ctx": ("int", 512, 1048576, 8192, "512〜1048576 の整数"),
    "max_input_chars": ("int", 500, 2000000, 12000, "500〜2000000 の整数"),
    "chunk_chars": ("int", 300, 2000000, 4500, "300〜2000000 の整数"),
}


def _validate_numeric_value(
    raw_val: Any,
    *,
    kind: str,
    min_val: int | float,
    max_val: int | float,
    range_label: str,
) -> tuple[bool, int | float | None, str | None]:
    if isinstance(raw_val, bool):
        return False, None, f"{range_label}である必要があります（真偽値は指定不可）"

    if kind == "int":
        if not isinstance(raw_val, int):
            return False, None, f"{range_label}である必要があります"
        if raw_val < min_val or raw_val > max_val:
            return False, None, f"{range_label}の範囲外です"
        return True, raw_val, None

    if not isinstance(raw_val, (int, float)):
        return False, None, f"{range_label}である必要があります"
    num = float(raw_val)
    if not math.isfinite(num):
        return False, None, f"{range_label}である必要があります（有限数値のみ）"
    if num < float(min_val) or num > float(max_val):
        return False, None, f"{range_label}の範囲外です"
    return True, num, None


def _validate_numeric_section(
    raw_section: dict[str, Any],
    merged_section: dict[str, Any],
    *,
    section_prefix: str,
    specs: dict[str, tuple[str, int | float, int | float, int | float, str]],
    base_defaults: dict[str, Any] | None,
    errors: list[str],
    fallback_params: dict[str, int | float],
) -> None:
    for key, (kind, min_val, max_val, spec_default, range_label) in specs.items():
        if key not in raw_section:
            continue
        raw_val = raw_section[key]
        default_val = (
            base_defaults[key]
            if isinstance(base_defaults, dict) and key in base_defaults
            else spec_default
        )
        ok, normalized, reason = _validate_numeric_value(
            raw_val,
            kind=kind,
            min_val=min_val,
            max_val=max_val,
            range_label=range_label,
        )
        full_key = f"{section_prefix}.{key}"
        if ok and normalized is not None:
            merged_section[key] = normalized
        else:
            merged_section[key] = default_val
            fallback_params[full_key] = default_val
            errors.append(
                f"設定項目 '{full_key}' が不正です（{reason} / 指定値: {raw_val!r}）。"
                f"既定値 {default_val} を使用します。"
            )


def load_models_config_with_status() -> tuple[dict[str, Any], dict[str, Any]]:
    """config/models.yaml を検証付きで読み込み、実効設定と異常/フォールバック状態を返す（#45）。"""
    global _LAST_CONFIG_WARNING_KEY
    default_cfg = _default_models_config()
    errors: list[str] = []
    fallback_roles: set[str] = set()
    fallback_params: dict[str, int | float] = {}

    if yaml is None:
        errors.append("PyYAML が未導入のため設定ファイルを読み込めません。")
        fallback_roles.update(REQUIRED_AGENT_ROLES)
    elif not CONFIG_PATH.is_file():
        errors.append(f"設定ファイルが見つかりません: {CONFIG_PATH}")
        fallback_roles.update(REQUIRED_AGENT_ROLES)
    else:
        try:
            raw_text = CONFIG_PATH.read_text(encoding="utf-8")
            loaded = yaml.safe_load(raw_text)
        except Exception as exc:
            errors.append(f"設定ファイルの読み込み・YAML構文解析に失敗しました: {exc}")
            fallback_roles.update(REQUIRED_AGENT_ROLES)
        else:
            if loaded is None:
                errors.append(f"設定ファイルが空です: {CONFIG_PATH}")
                fallback_roles.update(REQUIRED_AGENT_ROLES)
            elif not isinstance(loaded, dict):
                errors.append("設定ファイルのルート要素がマッピング（辞書）形式ではありません。")
                fallback_roles.update(REQUIRED_AGENT_ROLES)
            else:
                if "ollama" in loaded:
                    ollama_loaded = loaded.get("ollama")
                    if isinstance(ollama_loaded, dict):
                        merged_ollama = {**default_cfg["ollama"], **ollama_loaded}
                        _validate_numeric_section(
                            ollama_loaded,
                            merged_ollama,
                            section_prefix="ollama",
                            specs=_OLLAMA_NUMERIC_SPECS,
                            base_defaults=default_cfg["ollama"],
                            errors=errors,
                            fallback_params=fallback_params,
                        )
                        default_cfg["ollama"] = merged_ollama
                    else:
                        errors.append("'ollama' セクションがマッピング形式ではありません。")

                agents_loaded = loaded.get("agents")
                if agents_loaded is None:
                    errors.append("必須セクション 'agents' がありません。")
                    fallback_roles.update(REQUIRED_AGENT_ROLES)
                elif not isinstance(agents_loaded, dict):
                    errors.append("必須セクション 'agents' がマッピング形式ではありません。")
                    fallback_roles.update(REQUIRED_AGENT_ROLES)
                else:
                    merged_agents = dict(default_cfg["agents"])
                    for role, role_cfg in agents_loaded.items():
                        if role not in REQUIRED_AGENT_ROLES and isinstance(role_cfg, dict):
                            base_role = merged_agents.get(role)
                            merged_role = (
                                {**base_role, **role_cfg}
                                if isinstance(base_role, dict)
                                else dict(role_cfg)
                            )
                            _validate_numeric_section(
                                role_cfg,
                                merged_role,
                                section_prefix=f"agents.{role}",
                                specs=_AGENT_NUMERIC_SPECS,
                                base_defaults=base_role if isinstance(base_role, dict) else None,
                                errors=errors,
                                fallback_params=fallback_params,
                            )
                            merged_agents[role] = merged_role

                    for role in REQUIRED_AGENT_ROLES:
                        base_role = dict(default_cfg["agents"][role])
                        role_cfg = agents_loaded.get(role)
                        if not isinstance(role_cfg, dict):
                            errors.append(
                                f"必須項目 'agents.{role}' が未定義またはマッピング形式ではありません。"
                            )
                            fallback_roles.add(role)
                            merged_agents[role] = base_role
                            continue

                        raw_model = role_cfg.get("model")
                        if not isinstance(raw_model, str) or not raw_model.strip():
                            errors.append(
                                f"必須項目 'agents.{role}.model' が未設定または空文字列です。"
                            )
                            fallback_roles.add(role)
                            non_model = {k: v for k, v in role_cfg.items() if k != "model"}
                            merged_role = {**base_role, **non_model}
                        else:
                            merged_role = {
                                **base_role,
                                **role_cfg,
                                "model": raw_model.strip(),
                            }
                        _validate_numeric_section(
                            role_cfg,
                            merged_role,
                            section_prefix=f"agents.{role}",
                            specs=_AGENT_NUMERIC_SPECS,
                            base_defaults=base_role,
                            errors=errors,
                            fallback_params=fallback_params,
                        )
                        merged_agents[role] = merged_role
                    default_cfg["agents"] = merged_agents

                for key, val in loaded.items():
                    if key not in ("ollama", "agents"):
                        default_cfg[key] = val

    effective_models = {
        role: str(default_cfg["agents"][role]["model"])
        for role in REQUIRED_AGENT_ROLES
    }
    used_fallback = bool(errors or fallback_roles or fallback_params)
    ordered_fallback_roles = [r for r in REQUIRED_AGENT_ROLES if r in fallback_roles]
    status: dict[str, Any] = {
        "ok": not used_fallback,
        "used_fallback": used_fallback,
        "fallback_roles": ordered_fallback_roles,
        "fallback_params": fallback_params,
        "config_path": str(CONFIG_PATH),
        "errors": errors,
        "effective_models": effective_models,
    }

    if used_fallback:
        warn_key = (
            f"{CONFIG_PATH}|{'|'.join(errors)}|{','.join(ordered_fallback_roles)}"
            f"|{','.join(sorted(fallback_params))}"
        )
        if warn_key != _LAST_CONFIG_WARNING_KEY:
            _LAST_CONFIG_WARNING_KEY = warn_key
            logger.warning(
                "モデル設定 (%s) の読み込み不備により既定設定へフォールバックしました: %s "
                "(effective_models=%s, fallback_params=%s)",
                CONFIG_PATH,
                "; ".join(errors),
                effective_models,
                fallback_params,
            )
    else:
        _LAST_CONFIG_WARNING_KEY = None

    return default_cfg, status


def load_models_config() -> dict[str, Any]:
    cfg, _ = load_models_config_with_status()
    return cfg
