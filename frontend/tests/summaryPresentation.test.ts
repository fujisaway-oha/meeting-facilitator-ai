import assert from "node:assert/strict";
import test from "node:test";
import { ApiError } from "../src/api/client.ts";
import {
  buildScribeRecoveryNotice,
  extractSummaryNotice,
  resolveReportNextActions,
  resolveSummarizeHoldError,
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

test("resolveSummarizeHoldError extracts suspected omissions and draft actions on 409 hold", () => {
  const omissionErr = new ApiError(
    "区間要約で検出したアクションが最終ネクストアクションで確認できませんでした。",
    409,
    "summarizer_omission_suspected",
    {
      detail: "区間要約で検出したアクションが最終ネクストアクションで確認できませんでした。",
      error_code: "summarizer_omission_suspected",
      suspected_omissions: [
        {
          chunk_label: "パート 2/3（発言 55〜108）",
          action_item: "【鈴木】ワイヤーフレームを提出（6月18日）",
          reason: "担当「鈴木」・期限「6月18日」が確認できませんでした。",
        },
      ],
      draft_id: "draft-123",
      draft_summary: {
        draft_id: "draft-123",
        spoken_closing: "まとめます。",
        next_actions: ["【佐藤】トップ画面仕様書を共有（6月10日）"],
        markdown_report: "# 議事録",
      },
    },
  );
  const res = resolveSummarizeHoldError(omissionErr);
  assert.equal(res.isOmissionHold, true);
  assert.equal(res.isDraftStaleHold, false);
  assert.equal(res.isInputLimitHold, false);
  assert.equal(res.draftId, "draft-123");
  assert.equal(res.suspectedOmissions.length, 1);
  assert.equal(res.suspectedOmissions[0].action_item, "【鈴木】ワイヤーフレームを提出（6月18日）");
  assert.deepEqual(res.draftNextActions, ["【佐藤】トップ画面仕様書を共有（6月10日）"]);
  assert.equal(res.draftMarkdown, "# 議事録");

  const staleErr = new ApiError(
    "確認待ち中に会議内容または下書きが更新されたため、古い確定指示を無効にしました。",
    409,
    "summarizer_draft_stale",
    {
      detail: "確認待ち中に会議内容または下書きが更新されたため、古い確定指示を無効にしました。",
      error_code: "summarizer_draft_stale",
      draft_id: "draft-456",
      suspected_omissions: [],
      draft_summary: {
        draft_id: "draft-456",
        spoken_closing: "最新のまとめです。",
        next_actions: ["【佐藤】トップ画面仕様書を共有（6月10日）", "【鈴木】ワイヤーフレームを提出（6月18日）"],
        markdown_report: "# 最新議事録",
      },
    },
  );
  const resStale = resolveSummarizeHoldError(staleErr);
  assert.equal(resStale.isOmissionHold, false);
  assert.equal(resStale.isDraftStaleHold, true);
  assert.equal(resStale.isInputLimitHold, false);
  assert.equal(resStale.draftId, "draft-456");
  assert.equal(resStale.draftNextActions.length, 2);

  const limitErr = new ApiError(
    "まとめ役への送信文字数が上限を超過しました。",
    409,
    "summarizer_input_limit_exceeded",
    { error_code: "summarizer_input_limit_exceeded" },
  );
  const resLimit = resolveSummarizeHoldError(limitErr);
  assert.equal(resLimit.isOmissionHold, false);
  assert.equal(resLimit.isDraftStaleHold, false);
  assert.equal(resLimit.isInputLimitHold, true);
  assert.equal(resLimit.draftId, null);

  const genericErr = new Error("Ollama 502");
  const resGeneric = resolveSummarizeHoldError(genericErr);
  assert.equal(resGeneric.isOmissionHold, false);
  assert.equal(resGeneric.isDraftStaleHold, false);
  assert.equal(resGeneric.isInputLimitHold, false);
  assert.equal(resGeneric.draftId, null);
  assert.equal(resGeneric.toastMessage, "Ollama 502");
});
