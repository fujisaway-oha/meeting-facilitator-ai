import { ApiError, type BoardItem, type BoardMap } from "../api/client.ts";

export interface BoardSubmitErrorResolution {
  isBoardItemConflict: boolean;
  conflictType: "deleted" | "version_conflict" | null;
  nextEditingItemId: string | null;
  nextEditingItemVersion: number | null;
  dialogTitle: string | null;
  submitButtonLabel: string | null;
  conflictNotice: string | null;
  refreshedBoard: BoardMap | null;
  latestItem: BoardItem | null;
  toastMessage: string;
}

export interface BoardDeleteErrorResolution {
  isBoardItemConflict: boolean;
  conflictType: "deleted" | "version_conflict" | null;
  refreshedBoard: BoardMap | null;
  latestItem: BoardItem | null;
  attemptedDisplayText: string;
  latestDisplayText: string | null;
  confirmMessage: string | null;
  toastMessage: string;
  toastKind: "error" | "info";
}

const CATEGORY_LABELS: Record<BoardItem["category"], string> = {
  decisions: "決定事項",
  requests: "クライアント要望",
  waiting_materials: "素材待ち・支給予定",
  undecided: "未決定事項（要確認）",
};

function formatBoardItemSummary(item: Pick<BoardItem, "category" | "content">): string {
  const catLabel = CATEGORY_LABELS[item.category] || item.category;
  return `[${catLabel}] ${item.content}`;
}

export function buildDeleteBoardItemPath(
  meetingId: string,
  item: Pick<BoardItem, "id" | "version">,
): string {
  const basePath = `/api/meetings/${encodeURIComponent(meetingId)}/board-items/${encodeURIComponent(item.id)}`;
  if (typeof item.version === "number" && Number.isInteger(item.version) && item.version >= 1) {
    return `${basePath}?expected_version=${encodeURIComponent(String(item.version))}`;
  }
  return basePath;
}

function isBoardMap(value: unknown): value is BoardMap {
  if (!value || typeof value !== "object") return false;
  const obj = value as Record<string, unknown>;
  return (
    Array.isArray(obj.decisions) &&
    Array.isArray(obj.requests) &&
    Array.isArray(obj.waiting_materials) &&
    Array.isArray(obj.undecided)
  );
}

function isBoardItem(value: unknown): value is BoardItem {
  if (!value || typeof value !== "object") return false;
  const obj = value as Record<string, unknown>;
  return (
    typeof obj.id === "string" &&
    typeof obj.category === "string" &&
    typeof obj.content === "string"
  );
}

export function resolveBoardItemSubmitError(
  err: unknown,
  currentEditingItemId: string | null,
  currentEditingItemVersion: number | null = null,
): BoardSubmitErrorResolution {
  const fallbackMessage =
    err instanceof Error && err.message ? err.message : "ボード項目の保存に失敗しました。";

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
    currentEditingItemId &&
    status === 409 &&
    errorCode === "board_item_version_conflict"
  ) {
    const latestItem = isBoardItem(data.current_item) ? data.current_item : null;
    const latestVersion =
      latestItem && typeof latestItem.version === "number"
        ? latestItem.version
        : currentEditingItemVersion;
    const latestCatLabel = latestItem
      ? CATEGORY_LABELS[latestItem.category] || latestItem.category
      : "";
    const latestDetail = latestItem
      ? `（最新保存内容: [${latestCatLabel}] ${latestItem.content}）`
      : "";

    return {
      isBoardItemConflict: true,
      conflictType: "version_conflict",
      nextEditingItemId: currentEditingItemId,
      nextEditingItemVersion: latestVersion,
      dialogTitle: "議事ボード項目の編集（競合あり）",
      submitButtonLabel: "最新内容を確認して上書き保存",
      conflictNotice:
        `他の端末でこの項目が先に更新されました${latestDetail}。入力内容は保持されていますので、最新内容と比較・調整してから「最新内容を確認して上書き保存」を押してください。`,
      refreshedBoard: isBoardMap(data.board) ? data.board : null,
      latestItem,
      toastMessage: fallbackMessage,
    };
  }

  if (
    currentEditingItemId &&
    status === 409 &&
    errorCode === "board_item_conflict"
  ) {
    return {
      isBoardItemConflict: true,
      conflictType: "deleted",
      nextEditingItemId: null,
      nextEditingItemVersion: null,
      dialogTitle: "議事ボード項目の再保存",
      submitButtonLabel: "新規項目として追加",
      conflictNotice:
        "元の項目はすでに削除されたため更新できませんでした。入力内容は保持されています。必要に応じて修正し「新規項目として追加」を押してください。",
      refreshedBoard: isBoardMap(data.board) ? data.board : null,
      latestItem: null,
      toastMessage: fallbackMessage,
    };
  }

  return {
    isBoardItemConflict: false,
    conflictType: null,
    nextEditingItemId: currentEditingItemId,
    nextEditingItemVersion: currentEditingItemVersion,
    dialogTitle: null,
    submitButtonLabel: null,
    conflictNotice: null,
    refreshedBoard: null,
    latestItem: null,
    toastMessage: fallbackMessage,
  };
}

export function resolveBoardItemDeleteError(
  err: unknown,
  attemptedItem: BoardItem,
): BoardDeleteErrorResolution {
  const fallbackMessage =
    err instanceof Error && err.message ? err.message : "ボード項目の削除に失敗しました。";
  const attemptedDisplayText = formatBoardItemSummary(attemptedItem);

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

  if (status === 409 && errorCode === "board_item_version_conflict") {
    const latestItem = isBoardItem(data.current_item) ? data.current_item : null;
    const latestDisplayText = latestItem ? formatBoardItemSummary(latestItem) : null;
    return {
      isBoardItemConflict: true,
      conflictType: "version_conflict",
      refreshedBoard: isBoardMap(data.board) ? data.board : null,
      latestItem,
      attemptedDisplayText,
      latestDisplayText,
      confirmMessage:
        "他の操作によりこの項目が先に更新されたため削除を中止しました。最新の内容を確認した上で、それでも削除するか選択してください。",
      toastMessage: fallbackMessage,
      toastKind: "error",
    };
  }

  if (status === 409 && errorCode === "board_item_conflict") {
    return {
      isBoardItemConflict: true,
      conflictType: "deleted",
      refreshedBoard: isBoardMap(data.board) ? data.board : null,
      latestItem: null,
      attemptedDisplayText,
      latestDisplayText: null,
      confirmMessage: null,
      toastMessage:
        "対象の議事項目は他の操作ですでに削除されています。最新のボードを反映しました。",
      toastKind: "info",
    };
  }

  return {
    isBoardItemConflict: false,
    conflictType: null,
    refreshedBoard: null,
    latestItem: null,
    attemptedDisplayText,
    latestDisplayText: null,
    confirmMessage: null,
    toastMessage: fallbackMessage,
    toastKind: "error",
  };
}
