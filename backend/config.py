from __future__ import annotations

import logging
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
            "scribe": {"model": "llama3.1:latest", "temperature": 0.1},
            "auditor": {"model": "llama3.1:latest", "temperature": 0.2, "interval_utterances": 5},
            "facilitator": {"model": "llama3.1:latest", "temperature": 0.4, "cooldown_sec": 300},
            "summarizer": {
                "model": "llama3.1:latest",
                "temperature": 0.2,
                "num_ctx": 8192,
                "max_input_chars": 12000,
                "chunk_chars": 4500,
            },
        },
    }


def load_models_config_with_status() -> tuple[dict[str, Any], dict[str, Any]]:
    """config/models.yaml を検証付きで読み込み、実効設定と異常/フォールバック状態を返す（#45）。"""
    global _LAST_CONFIG_WARNING_KEY
    default_cfg = _default_models_config()
    errors: list[str] = []
    fallback_roles: set[str] = set()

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
                        default_cfg["ollama"] = {**default_cfg["ollama"], **ollama_loaded}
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
                            merged_agents[role] = (
                                {**base_role, **role_cfg}
                                if isinstance(base_role, dict)
                                else dict(role_cfg)
                            )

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
                            merged_agents[role] = {**base_role, **non_model}
                        else:
                            merged_agents[role] = {
                                **base_role,
                                **role_cfg,
                                "model": raw_model.strip(),
                            }
                    default_cfg["agents"] = merged_agents

                for key, val in loaded.items():
                    if key not in ("ollama", "agents"):
                        default_cfg[key] = val

    effective_models = {
        role: str(default_cfg["agents"][role]["model"])
        for role in REQUIRED_AGENT_ROLES
    }
    used_fallback = bool(errors or fallback_roles)
    ordered_fallback_roles = [r for r in REQUIRED_AGENT_ROLES if r in fallback_roles]
    status: dict[str, Any] = {
        "ok": not used_fallback,
        "used_fallback": used_fallback,
        "fallback_roles": ordered_fallback_roles,
        "config_path": str(CONFIG_PATH),
        "errors": errors,
        "effective_models": effective_models,
    }

    if used_fallback:
        warn_key = f"{CONFIG_PATH}|{'|'.join(errors)}|{','.join(ordered_fallback_roles)}"
        if warn_key != _LAST_CONFIG_WARNING_KEY:
            _LAST_CONFIG_WARNING_KEY = warn_key
            logger.warning(
                "モデル設定 (%s) の読み込み不備により既定設定へフォールバックしました: %s (effective_models=%s)",
                CONFIG_PATH,
                "; ".join(errors),
                effective_models,
            )
    else:
        _LAST_CONFIG_WARNING_KEY = None

    return default_cfg, status


def load_models_config() -> dict[str, Any]:
    cfg, _ = load_models_config_with_status()
    return cfg
