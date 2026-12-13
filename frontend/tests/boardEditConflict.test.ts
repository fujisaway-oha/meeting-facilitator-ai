import assert from "node:assert/strict";
import test from "node:test";
import { ApiError, type BoardMap } from "../src/api/client.ts";
import {
  buildDeleteBoardItemPath,
  resolveBoardItemDeleteError,
  resolveBoardItemSubmitError,
} from "../src/session/boardEditConflict.ts";

function sampleBoard(): BoardMap {
  return {
    decisions: [
      {
        id: "dec-1",
        category: "decisions",
        content: "リリース日は6月30日",
        is_locked: false,
        carried_over: false,
      },
    ],
    requests: [],
    waiting_materials: [],
    undecided: [],
  };
}

test("resolveBoardItemSubmitError switches deleted item edit to re-save mode and preserves latest board", () => {
  const latestBoard = sampleBoard();
  const err = new ApiError(
    "編集対象の議事項目はすでに削除または更新されたため保存できませんでした。",
    409,
    "board_item_conflict",
    { detail: "conflict", error_code: "board_item_conflict", board: latestBoard },
  );

  const res = resolveBoardItemSubmitError(err, "deleted-item-id");
  assert.equal(res.isBoardItemConflict, true);
  assert.equal(res.nextEditingItemId, null);
  assert.equal(res.dialogTitle, "議事ボード項目の再保存");
  assert.equal(res.submitButtonLabel, "新規項目として追加");
  assert.ok(res.conflictNotice?.includes("入力内容は保持されています"));
  assert.deepEqual(res.refreshedBoard, latestBoard);
  assert.equal(
    res.toastMessage,
    "編集対象の議事項目はすでに削除または更新されたため保存できませんでした。",
  );
});

test("resolveBoardItemSubmitError keeps editing state on non-item-conflict errors", () => {
  const summarizingErr = new ApiError(
    "現在、議事録を確定中です。",
    409,
    undefined,
    { detail: "現在、議事録を確定中です。" },
  );
  const res1 = resolveBoardItemSubmitError(summarizingErr, "item-123");
  assert.equal(res1.isBoardItemConflict, false);
  assert.equal(res1.nextEditingItemId, "item-123");
  assert.equal(res1.conflictNotice, null);
  assert.equal(res1.refreshedBoard, null);

  const networkErr = new Error("Network failure");
  const res2 = resolveBoardItemSubmitError(networkErr, "item-123");
  assert.equal(res2.isBoardItemConflict, false);
  assert.equal(res2.nextEditingItemId, "item-123");
  assert.equal(res2.toastMessage, "Network failure");

  const conflictWithoutEditingId = new ApiError("conflict", 409, "board_item_conflict", {
    board: sampleBoard(),
  });
  const res3 = resolveBoardItemSubmitError(conflictWithoutEditingId, null);
  assert.equal(res3.isBoardItemConflict, false);
  assert.equal(res3.nextEditingItemId, null);
});

test("resolveBoardItemSubmitError keeps item ID and updates version on multi-device version conflict", () => {
  const latestBoard = sampleBoard();
  const latestItem = {
    id: "dec-1",
    category: "decisions" as const,
    content: "公開日 17日",
    is_locked: true,
    carried_over: false,
    version: 2,
  };
  const err = new ApiError(
    "他の端末でこの議事項目が先に更新されました。",
    409,
    "board_item_version_conflict",
    {
      detail: "他の端末でこの議事項目が先に更新されました。",
      error_code: "board_item_version_conflict",
      current_item: latestItem,
      board: latestBoard,
    },
  );

  const res = resolveBoardItemSubmitError(err, "dec-1", 1);
  assert.equal(res.isBoardItemConflict, true);
  assert.equal(res.conflictType, "version_conflict");
  assert.equal(res.nextEditingItemId, "dec-1");
  assert.equal(res.nextEditingItemVersion, 2);
  assert.equal(res.submitButtonLabel, "最新内容を確認して上書き保存");
  assert.ok(res.conflictNotice?.includes("公開日 17日"));
  assert.deepEqual(res.refreshedBoard, latestBoard);
  assert.deepEqual(res.latestItem, latestItem);
});

test("buildDeleteBoardItemPath appends expected_version query parameter", () => {
  assert.equal(
    buildDeleteBoardItemPath("mtg-1", { id: "dec-1", version: 3 }),
    "/api/meetings/mtg-1/board-items/dec-1?expected_version=3",
  );
  assert.equal(
    buildDeleteBoardItemPath("mtg-1", { id: "dec-1" }),
    "/api/meetings/mtg-1/board-items/dec-1",
  );
});

test("resolveBoardItemDeleteError returns latest item and comparison summary on 409 version conflict", () => {
  const attempted = {
    id: "dec-1",
    category: "decisions" as const,
    content: "公開日 15日",
    is_locked: false,
    carried_over: false,
    version: 1,
  };
  const latestItem = {
    id: "dec-1",
    category: "decisions" as const,
    content: "公開日 17日",
    is_locked: true,
    carried_over: false,
    version: 2,
  };
  const latestBoard: BoardMap = {
    decisions: [latestItem],
    requests: [],
    waiting_materials: [],
    undecided: [],
  };
  const err = new ApiError(
    "他の端末でこの議事項目が先に更新されたため削除を中止しました。",
    409,
    "board_item_version_conflict",
    {
      detail: "他の端末でこの議事項目が先に更新されたため削除を中止しました。",
      error_code: "board_item_version_conflict",
      current_item: latestItem,
      board: latestBoard,
    },
  );

  const res = resolveBoardItemDeleteError(err, attempted);
  assert.equal(res.isBoardItemConflict, true);
  assert.equal(res.conflictType, "version_conflict");
  assert.deepEqual(res.latestItem, latestItem);
  assert.deepEqual(res.refreshedBoard, latestBoard);
  assert.equal(res.attemptedDisplayText, "[決定事項] 公開日 15日");
  assert.equal(res.latestDisplayText, "[決定事項] 公開日 17日");
  assert.ok(res.confirmMessage?.includes("最新の内容を確認"));
  assert.equal(res.toastKind, "error");
});

test("resolveBoardItemDeleteError handles already-deleted item and generic errors", () => {
  const attempted = {
    id: "dec-1",
    category: "decisions" as const,
    content: "公開日 15日",
    is_locked: false,
    carried_over: false,
    version: 1,
  };
  const emptyBoard: BoardMap = {
    decisions: [],
    requests: [],
    waiting_materials: [],
    undecided: [],
  };
  const alreadyDeletedErr = new ApiError(
    "削除対象の議事項目はすでに削除されています。",
    409,
    "board_item_conflict",
    {
      detail: "削除対象の議事項目はすでに削除されています。",
      error_code: "board_item_conflict",
      board: emptyBoard,
    },
  );
  const resDeleted = resolveBoardItemDeleteError(alreadyDeletedErr, attempted);
  assert.equal(resDeleted.isBoardItemConflict, true);
  assert.equal(resDeleted.conflictType, "deleted");
  assert.deepEqual(resDeleted.refreshedBoard, emptyBoard);
  assert.equal(resDeleted.latestItem, null);
  assert.equal(resDeleted.toastKind, "info");

  const genericErr = new ApiError("expected_version が必要です", 400);
  const resGeneric = resolveBoardItemDeleteError(genericErr, attempted);
  assert.equal(resGeneric.isBoardItemConflict, false);
  assert.equal(resGeneric.conflictType, null);
  assert.equal(resGeneric.toastKind, "error");
});
