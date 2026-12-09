export interface MeetingEditUiState {
  inputsLocked: boolean;
  showCompletedBanner: boolean;
  showSummarizingBanner: boolean;
  summarizeButtonLabel: string;
  submitGuardMessage: string | null;
}

export function computeMeetingEditUiState(
  completed: boolean,
  summarizing: boolean,
): MeetingEditUiState {
  const inputsLocked = completed || summarizing;
  const showCompletedBanner = completed;
  const showSummarizingBanner = !completed && summarizing;
  const summarizeButtonLabel = summarizing ? "⏳ 議事録を確定中..." : "📝 会議を締める";

  let submitGuardMessage: string | null = null;
  if (completed) {
    submitGuardMessage = "完了済みの会議は編集できません。";
  } else if (summarizing) {
    submitGuardMessage =
      "現在、議事録を確定中です。確定完了までお待ちください（失敗時はこのまま再送できます）。";
  }

  return {
    inputsLocked,
    showCompletedBanner,
    showSummarizingBanner,
    summarizeButtonLabel,
    submitGuardMessage,
  };
}

export function canResendAfterSummarizeFailure(
  completed: boolean,
  summarizing: boolean,
): boolean {
  return !completed && !summarizing;
}
