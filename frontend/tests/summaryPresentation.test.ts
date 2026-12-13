import assert from "node:assert/strict";
import test from "node:test";
import {
  buildScribeRecoveryNotice,
  extractSummaryNotice,
  resolveReportNextActions,
} from "../src/session/summaryPresentation.ts";

test("resolveReportNextActions preserves explicit empty array instead of falling back", () => {
  assert.deepEqual(resolveReportNextActions([], ["【要確認】フォールバック"]), []);
  assert.deepEqual(
    resolveReportNextActions(["【佐藤】6月10日までに共有"], ["【要確認】フォールバック"]),
    ["【佐藤】6月10日までに共有"],
  );
  assert.deepEqual(
    resolveReportNextActions(undefined, ["【要確認】フォールバック"]),
    ["【要確認】フォールバック"],
  );
});

test("buildScribeRecoveryNotice distinguishes failed, pending, and clean states", () => {
  const failed = buildScribeRecoveryNotice({
    pending_count: 1,
    failed_count: 2,
    last_error: "Ollama timeout",
  });
  assert.equal(failed?.variant, "error");
  assert.ok(failed?.message.includes("2 件失敗状態"));
  assert.ok(failed?.message.includes("Ollama timeout"));

  const pending = buildScribeRecoveryNotice({
    pending_count: 3,
    failed_count: 0,
    last_error: "",
  });
  assert.equal(pending?.variant, "info");
  assert.ok(pending?.message.includes("3件"));

  assert.equal(buildScribeRecoveryNotice({ pending_count: 0, failed_count: 0 }), null);
  assert.equal(buildScribeRecoveryNotice(null), null);
});

test("extractSummaryNotice returns chunked summarizer notice only when present", () => {
  assert.equal(
    extractSummaryNotice({
      strategy: "chunked",
      chunked: true,
      notice: "3分割で抽出して統合しました。",
    }),
    "3分割で抽出して統合しました。",
  );
  assert.equal(extractSummaryNotice({ strategy: "single_pass", chunked: false, notice: null }), null);
  assert.equal(extractSummaryNotice(undefined), null);
});
