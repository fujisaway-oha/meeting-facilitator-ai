import assert from "node:assert/strict";
import test from "node:test";
import {
  canResendAfterSummarizeFailure,
  computeMeetingEditUiState,
} from "../src/session/meetingEditState.ts";

test("computeMeetingEditUiState reflects active, summarizing, failure recovery, and completed transitions", () => {
  // 1. 進行中（編集可能）
  const active = computeMeetingEditUiState(false, false);
  assert.deepEqual(active, {
    inputsLocked: false,
    showCompletedBanner: false,
    showSummarizingBanner: false,
    summarizeButtonLabel: "📝 会議を締める",
    submitGuardMessage: null,
  });
  assert.equal(canResendAfterSummarizeFailure(false, false), true);

  // 2. 締め開始後（確定中案内表示・新規入力ロック・再送はまだ不可）
  const summarizing = computeMeetingEditUiState(false, true);
  assert.deepEqual(summarizing, {
    inputsLocked: true,
    showCompletedBanner: false,
    showSummarizingBanner: true,
    summarizeButtonLabel: "⏳ 議事録を確定中...",
    submitGuardMessage:
      "現在、議事録を確定中です。確定完了までお待ちください（失敗時はこのまま再送できます）。",
  });
  assert.equal(canResendAfterSummarizeFailure(false, true), false);

  // 3. 締め失敗で進行中へ戻った場合（ロック解除・そのまま再送可能）
  const recovered = computeMeetingEditUiState(false, false);
  assert.equal(recovered.inputsLocked, false);
  assert.equal(recovered.showSummarizingBanner, false);
  assert.equal(recovered.submitGuardMessage, null);
  assert.equal(canResendAfterSummarizeFailure(false, false), true);

  // 4. 完了済み（完了バナー優先・確定中バナー非表示）
  const completed = computeMeetingEditUiState(true, true);
  assert.deepEqual(completed, {
    inputsLocked: true,
    showCompletedBanner: true,
    showSummarizingBanner: false,
    summarizeButtonLabel: "⏳ 議事録を確定中...",
    submitGuardMessage: "完了済みの会議は編集できません。",
  });
  assert.equal(canResendAfterSummarizeFailure(true, false), false);
});
