import assert from "node:assert/strict";
import test from "node:test";
import {
  buildModelsConfigWarning,
  normalizeAiExecutionMode,
  resolveAiModeStatus,
} from "../src/session/aiModePresentation.ts";

test("resolveAiModeStatus distinguishes execution mode and Ollama connection across all 6 combinations", () => {
  // 1. 自動 × 接続あり
  const autoOn = resolveAiModeStatus("auto", true);
  assert.equal(autoOn.useMock, false);
  assert.equal(autoOn.badgeClass, "hud-chip badge-ok");
  assert.equal(autoOn.isConnectionError, false);
  assert.ok(autoOn.badgeText.includes("LLM接続中"));

  // 2. 自動 × 未接続
  const autoOff = resolveAiModeStatus("auto", false);
  assert.equal(autoOff.useMock, true);
  assert.equal(autoOff.badgeClass, "hud-chip badge-warn");
  assert.equal(autoOff.isConnectionError, false);
  assert.ok(autoOff.badgeText.includes("デモ動作"));

  // 3. Ollama固定 × 接続あり
  const ollamaOn = resolveAiModeStatus("ollama", true);
  assert.equal(ollamaOn.useMock, false);
  assert.equal(ollamaOn.badgeClass, "hud-chip badge-ok");
  assert.equal(ollamaOn.isConnectionError, false);
  assert.ok(ollamaOn.badgeText.includes("Ollama固定"));

  // 4. Ollama固定 × 未接続（接続エラーとして区別）
  const ollamaOff = resolveAiModeStatus("ollama", false);
  assert.equal(ollamaOff.useMock, false);
  assert.equal(ollamaOff.badgeClass, "hud-chip badge-error");
  assert.equal(ollamaOff.isConnectionError, true);
  assert.ok(ollamaOff.badgeText.includes("接続エラー"));

  // 5. デモ固定 × 接続あり（LLM接続中と誤認させない）
  const mockOn = resolveAiModeStatus("mock", true);
  assert.equal(mockOn.useMock, true);
  assert.equal(mockOn.badgeClass, "hud-chip badge-warn");
  assert.equal(mockOn.isConnectionError, false);
  assert.ok(mockOn.badgeText.includes("デモモード固定"));
  assert.ok(mockOn.badgeText.includes("Ollama接続済"));

  // 6. デモ固定 × 未接続
  const mockOff = resolveAiModeStatus("mock", false);
  assert.equal(mockOff.useMock, true);
  assert.equal(mockOff.badgeClass, "hud-chip badge-warn");
  assert.equal(mockOff.isConnectionError, false);
  assert.ok(mockOff.badgeText.includes("デモモード固定"));

  assert.equal(normalizeAiExecutionMode("unknown"), "auto");
});

test("buildModelsConfigWarning returns null when ok and warning details on fallback", () => {
  assert.equal(
    buildModelsConfigWarning({
      ok: true,
      used_fallback: false,
      fallback_roles: [],
      config_path: "config/models.yaml",
      errors: [],
      effective_models: {
        facilitator: "llama3.1:latest",
        scribe: "qwen2.5:14b",
        summarizer: "gemma3:12b",
      },
    }),
    null,
  );

  const warning = buildModelsConfigWarning({
    ok: false,
    used_fallback: true,
    fallback_roles: ["scribe"],
    config_path: "config/models.yaml",
    errors: ["必須項目 'agents.scribe.model' が未設定または空文字列です。"],
    effective_models: {
      facilitator: "llama3.1:latest",
      scribe: "llama3.1:latest",
      summarizer: "gemma3:12b",
    },
  });
  assert.ok(warning !== null);
  assert.ok(warning.title.includes("既定モデル"));
  assert.ok(warning.title.includes("scribe"));
  assert.ok(warning.toastMessage.includes("agents.scribe.model"));

  const paramWarning = buildModelsConfigWarning({
    ok: false,
    used_fallback: true,
    fallback_roles: [],
    fallback_params: { "ollama.request_timeout_sec": 90 },
    config_path: "config/models.yaml",
    errors: [
      "設定項目 'ollama.request_timeout_sec' が不正です（1〜86400 の整数である必要があります / 指定値: 'bad'）。既定値 90 を使用します。",
    ],
    effective_models: {
      facilitator: "llama3.1:latest",
      scribe: "qwen2.5:14b",
      summarizer: "gemma3:12b",
    },
  });
  assert.ok(paramWarning !== null);
  assert.ok(!paramWarning.title.includes("既定モデル"));
  assert.ok(paramWarning.title.includes("ollama.request_timeout_sec"));
  assert.ok(paramWarning.toastMessage.includes("90"));
});
