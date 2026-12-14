import { ApiError } from "../api/client.ts";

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

export interface SuspectedOmissionItem {
  chunk_label: string;
  action_item: string;
  reason: string;
}

export interface SummarizeHoldResolution {
  isOmissionHold: boolean;
  isDraftStaleHold: boolean;
  isInputLimitHold: boolean;
  draftId: string | null;
  suspectedOmissions: SuspectedOmissionItem[];
  draftNextActions: string[];
  draftMarkdown: string;
  toastMessage: string;
}

export function resolveSummarizeHoldError(err: unknown): SummarizeHoldResolution {
  const fallbackMessage =
    err instanceof Error && err.message ? err.message : "議事録の確定処理に失敗しました。";
  const status =
    err instanceof ApiError
      ? err.status
      : typeof (err as { status?: unknown } | null)?.status === "number"
        ? (err as { status: number }).status
        : undefined;
  const errorCode =
    err instanceof ApiError
      ? err.errorCode
      : typeof (err as { errorCode?: unknown } | null)?.errorCode === "string"
        ? (err as { errorCode: string }).errorCode
        : undefined;
  const data =
    err instanceof ApiError
      ? err.data
      : ((err as { data?: Record<string, unknown> } | null)?.data ?? {});

  if (
    status === 409 &&
    (errorCode === "summarizer_omission_suspected" || errorCode === "summarizer_draft_stale")
  ) {
    const rawOmissions = Array.isArray(data.suspected_omissions)
      ? data.suspected_omissions
      : [];
    const suspectedOmissions: SuspectedOmissionItem[] = [];
    for (const item of rawOmissions) {
      if (!item || typeof item !== "object") continue;
      const obj = item as Record<string, unknown>;
      const actionItem = typeof obj.action_item === "string" ? obj.action_item.trim() : "";
      if (!actionItem) continue;
      suspectedOmissions.push({
        chunk_label:
          typeof obj.chunk_label === "string" && obj.chunk_label.trim()
            ? obj.chunk_label.trim()
            : "区間要約",
        action_item: actionItem,
        reason:
          typeof obj.reason === "string" && obj.reason.trim()
            ? obj.reason.trim()
            : "最終ネクストアクションで一致を確認できませんでした。",
      });
    }

    const rawDraft =
      data.draft_summary && typeof data.draft_summary === "object"
        ? (data.draft_summary as Record<string, unknown>)
        : {};
    const draftIdRaw =
      typeof data.draft_id === "string"
        ? data.draft_id
        : typeof rawDraft.draft_id === "string"
          ? rawDraft.draft_id
          : "";
    const draftId = draftIdRaw.trim() || null;
    const draftNextActions = Array.isArray(rawDraft.next_actions)
      ? rawDraft.next_actions
          .filter((x): x is string => typeof x === "string" && x.trim().length > 0)
          .map((x) => x.trim())
      : [];
    const draftMarkdown =
      typeof rawDraft.markdown_report === "string" ? rawDraft.markdown_report : "";

    return {
      isOmissionHold: errorCode === "summarizer_omission_suspected",
      isDraftStaleHold: errorCode === "summarizer_draft_stale",
      isInputLimitHold: false,
      draftId,
      suspectedOmissions,
      draftNextActions,
      draftMarkdown,
      toastMessage: fallbackMessage,
    };
  }

  if (status === 409 && errorCode === "summarizer_input_limit_exceeded") {
    return {
      isOmissionHold: false,
      isDraftStaleHold: false,
      isInputLimitHold: true,
      draftId: null,
      suspectedOmissions: [],
      draftNextActions: [],
      draftMarkdown: "",
      toastMessage: fallbackMessage,
    };
  }

  return {
    isOmissionHold: false,
    isDraftStaleHold: false,
    isInputLimitHold: false,
    draftId: null,
    suspectedOmissions: [],
    draftNextActions: [],
    draftMarkdown: "",
    toastMessage: fallbackMessage,
  };
}
