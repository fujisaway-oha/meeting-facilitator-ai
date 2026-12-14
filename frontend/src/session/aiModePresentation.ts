export type AiExecutionMode = "auto" | "ollama" | "mock";

export interface AiModePresentation {
  mode: AiExecutionMode;
  ollamaConnected: boolean;
  useMock: boolean;
  badgeText: string;
  badgeClass: "hud-chip badge-ok" | "hud-chip badge-warn" | "hud-chip badge-error";
  detailHint: string;
  isConnectionError: boolean;
}

export interface ModelsConfigStatusInfo {
  ok: boolean;
  used_fallback: boolean;
  fallback_roles: string[];
  fallback_params?: Record<string, number>;
  config_path: string;
  errors: string[];
  effective_models: Record<string, string>;
}

export interface ModelsConfigWarning {
  title: string;
  errors: string[];
  toastMessage: string;
}

export function normalizeAiExecutionMode(
  raw: string | null | undefined,
): AiExecutionMode {
  if (raw === "ollama" || raw === "mock") {
    return raw;
  }
  return "auto";
}

export function resolveAiModeStatus(
  rawMode: string | null | undefined,
  ollamaConnected: boolean,
): AiModePresentation {
  const mode = normalizeAiExecutionMode(rawMode);

  if (mode === "mock") {
    return {
      mode,
      ollamaConnected,
      useMock: true,
      badgeText: ollamaConnected
        ? "🟡 デモモード固定（Ollama接続済）"
        : "🟡 デモモード固定（Ollama未接続）",
      badgeClass: "hud-chip badge-warn",
      detailHint: ollamaConnected
        ? "デモモード固定：Ollama接続中ですがローカルLLMを使用せずデモ応答で動作します。"
        : "デモモード固定：Ollama未接続・デモ応答で動作します。",
      isConnectionError: false,
    };
  }

  if (mode === "ollama") {
    if (ollamaConnected) {
      return {
        mode,
        ollamaConnected,
        useMock: false,
        badgeText: "🟢 Ollama固定（接続中）",
        badgeClass: "hud-chip badge-ok",
        detailHint: "Ollama固定：ローカルLLMを使用します。",
        isConnectionError: false,
      };
    }
    return {
      mode,
      ollamaConnected,
      useMock: false,
      badgeText: "🔴 Ollama未接続（接続エラー）",
      badgeClass: "hud-chip badge-error",
      detailHint:
        "Ollama固定が選択されていますがOllamaへ接続できていません（デモ応答には切り替わりません）。",
      isConnectionError: true,
    };
  }

  if (ollamaConnected) {
    return {
      mode,
      ollamaConnected,
      useMock: false,
      badgeText: "🟢 LLM接続中（自動）",
      badgeClass: "hud-chip badge-ok",
      detailHint: "自動モード：Ollama接続中のためローカルLLMを使用します。",
      isConnectionError: false,
    };
  }

  return {
    mode,
    ollamaConnected,
    useMock: true,
    badgeText: "🟡 デモ動作（Ollama未接続）",
    badgeClass: "hud-chip badge-warn",
    detailHint: "自動モード：Ollama未接続のためデモ応答で動作します。",
    isConnectionError: false,
  };
}

export function buildModelsConfigWarning(
  status?: ModelsConfigStatusInfo | null,
): ModelsConfigWarning | null {
  if (!status || !status.used_fallback) {
    return null;
  }
  const errors = Array.isArray(status.errors)
    ? status.errors.map((e) => String(e).trim()).filter(Boolean)
    : [];
  const reasonText =
    errors.length > 0 ? errors.join(" / ") : "設定内容に不備があります。";
  const fallbackRoles = Array.isArray(status.fallback_roles)
    ? status.fallback_roles
    : [];
  if (fallbackRoles.length > 0) {
    const rolesText = `（対象: ${fallbackRoles.join(", ")}）`;
    return {
      title: `⚠️ モデル設定に不備があるため既定モデルへ切り替えました${rolesText}`,
      errors,
      toastMessage: `config/models.yaml の読み込みに失敗したため既定設定で動作します: ${reasonText}`,
    };
  }
  const fallbackParamKeys = status.fallback_params
    ? Object.keys(status.fallback_params)
    : [];
  const paramsText =
    fallbackParamKeys.length > 0 ? `（対象: ${fallbackParamKeys.join(", ")}）` : "";
  return {
    title: `⚠️ モデル設定の一部項目に不備があるため既定値を使用します${paramsText}`,
    errors,
    toastMessage: `config/models.yaml の一部項目が不正なため既定値を使用します: ${reasonText}`,
  };
}
