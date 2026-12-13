export interface ScribeStatusInfo {
  pending_count?: number;
  failed_count?: number;
  last_error?: string;
}

export interface SummaryMetaInfo {
  strategy?: string;
  chunked?: boolean;
  chunk_count?: number;
  input_chars?: number;
  max_input_chars?: number;
  utterance_count?: number;
  notice?: string | null;
}

export interface ScribeRecoveryNotice {
  variant: "info" | "error";
  message: string;
}

export function resolveReportNextActions(
  nextActions: string[] | undefined,
  fallbackActions: string[],
): string[] {
  if (nextActions !== undefined) {
    return nextActions;
  }
  return fallbackActions;
}

export function extractSummaryNotice(
  summaryMeta?: SummaryMetaInfo | null,
): string | null {
  const notice = typeof summaryMeta?.notice === "string" ? summaryMeta.notice.trim() : "";
  return notice || null;
}

export function buildScribeRecoveryNotice(
  scribeStatus?: ScribeStatusInfo | null,
): ScribeRecoveryNotice | null {
  if (!scribeStatus) return null;
  const failedCount = Number(scribeStatus.failed_count || 0);
  const pendingCount = Number(scribeStatus.pending_count || 0);
  const lastError =
    typeof scribeStatus.last_error === "string" ? scribeStatus.last_error.trim() : "";

  if (failedCount > 0) {
    const errSuffix = lastError ? `（${lastError}）` : "";
    return {
      variant: "error",
      message: `未反映の書記処理が ${failedCount} 件失敗状態で残っています${errSuffix}。「会議を締める」実行前に再試行されます。`,
    };
  }
  if (pendingCount > 0) {
    return {
      variant: "info",
      message: `未処理の書記（${pendingCount}件）をバックグラウンドで復元して処理中です。`,
    };
  }
  return null;
}
