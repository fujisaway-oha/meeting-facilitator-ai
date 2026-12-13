import { ApiError, type BoardMap } from "../api/client.ts";

export interface BoardSubmitErrorResolution {
  isBoardItemConflict: boolean;
  nextEditingItemId: string | null;
  dialogTitle: string | null;
  submitButtonLabel: string | null;
  conflictNotice: string | null;
  refreshedBoard: BoardMap | null;
  toastMessage: string;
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

export function resolveBoardItemSubmitError(
  err: unknown,
  currentEditingItemId: string | null,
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
    errorCode === "board_item_conflict"
  ) {
    return {
      isBoardItemConflict: true,
      nextEditingItemId: null,
      dialogTitle: "議事ボード項目の再保存",
      submitButtonLabel: "新規項目として追加",
      conflictNotice:
        "元の項目はすでに削除されたため更新できませんでした。入力内容は保持されています。必要に応じて修正し「新規項目として追加」を押してください。",
      refreshedBoard: isBoardMap(data.board) ? data.board : null,
      toastMessage: fallbackMessage,
    };
  }

  return {
    isBoardItemConflict: false,
    nextEditingItemId: currentEditingItemId,
    dialogTitle: null,
    submitButtonLabel: null,
    conflictNotice: null,
    refreshedBoard: null,
    toastMessage: fallbackMessage,
  };
}
