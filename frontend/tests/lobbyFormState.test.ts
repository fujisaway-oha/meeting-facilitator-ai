import assert from "node:assert/strict";
import test from "node:test";
import {
  buildLobbyAgendaTemplate,
  computeLobbyAgendaTotalSummary,
  computeLobbyProjectFormHint,
  DEFAULT_TITLE_PLACEHOLDER,
  resolveSelectedProjectId,
} from "../src/lobby/lobbyFormState.ts";

test("resolveSelectedProjectId defaults to empty unless preferred project exists", () => {
  assert.equal(resolveSelectedProjectId(["p1", "p2"]), "");
  assert.equal(resolveSelectedProjectId(["p1", "p2"], ""), "");
  assert.equal(resolveSelectedProjectId(["p1", "p2"], "unknown"), "");
  assert.equal(resolveSelectedProjectId(["p1", "p2"], "p2"), "p2");
});

test("unselected project shows kick-off placeholder and hides carry-over controls", () => {
  const meetings = [
    {
      project_id: "p1",
      board_counts: { waiting_materials: 2, undecided: 1 },
    },
  ];
  const hint = computeLobbyProjectFormHint("", meetings, []);
  assert.equal(hint.titlePlaceholder, DEFAULT_TITLE_PLACEHOLDER);
  assert.equal(hint.showCarryOver, false);
  assert.equal(hint.defaultCarryOverChecked, false);
  assert.equal(hint.showInsertCarryOverAgendaBtn, false);
});

test("selected project with zero past meetings or zero unresolved items hides carry-over", () => {
  const firstMeetingHint = computeLobbyProjectFormHint("p-new", [], []);
  assert.equal(firstMeetingHint.titlePlaceholder, "例：第1回 打ち合わせ");
  assert.equal(firstMeetingHint.showCarryOver, false);
  assert.equal(firstMeetingHint.defaultCarryOverChecked, false);
  assert.equal(firstMeetingHint.showInsertCarryOverAgendaBtn, false);

  const zeroCarryHint = computeLobbyProjectFormHint(
    "p-clean",
    [
      { project_id: "p-clean", board_counts: { waiting_materials: 0, undecided: 0 } },
      { project_id: "p-clean", board_counts: { waiting_materials: 3, undecided: 2 } },
    ],
    [],
  );
  assert.equal(zeroCarryHint.titlePlaceholder, "例：第3回 打ち合わせ");
  assert.equal(zeroCarryHint.showCarryOver, false);
  assert.equal(zeroCarryHint.defaultCarryOverChecked, false);
  assert.equal(zeroCarryHint.showInsertCarryOverAgendaBtn, false);
});

test("selected project with unresolved items shows carry-over checked ON and updates placeholder", () => {
  const meetings = [
    { project_id: "p1", board_counts: { waiting_materials: 1, undecided: 2 } },
    { project_id: "p1", board_counts: { waiting_materials: 0, undecided: 0 } },
    { project_id: "p2", board_counts: { waiting_materials: 5, undecided: 5 } },
  ];
  const hint = computeLobbyProjectFormHint("p1", meetings, []);
  assert.equal(hint.titlePlaceholder, "例：第3回 打ち合わせ");
  assert.equal(hint.showCarryOver, true);
  assert.equal(hint.defaultCarryOverChecked, true);
  assert.equal(
    hint.carryOverLabel,
    "前回会議の「素材待ち（1件）」「未決定事項（2件）」を初期ボードへ自動引き継ぎする",
  );
  assert.equal(hint.showInsertCarryOverAgendaBtn, true);
  assert.equal(hint.insertCarryOverAgendaLabel, "＋ 前回持ち越し確認(3件)を先頭へ");

  const hintWithCarryAgenda = computeLobbyProjectFormHint("p1", meetings, [
    { title: "前回持ち越し事項の確認", allocated_minutes: 10, goal: "" },
  ]);
  assert.equal(hintWithCarryAgenda.showCarryOver, true);
  assert.equal(hintWithCarryAgenda.showInsertCarryOverAgendaBtn, false);
});

test("computeLobbyAgendaTotalSummary handles empty, match, under, and over states", () => {
  assert.deepEqual(computeLobbyAgendaTotalSummary([], 45), {
    totalMinutes: 0,
    state: "empty",
    label: "議題未登録（予定 45分）",
  });
  assert.deepEqual(
    computeLobbyAgendaTotalSummary([{ title: "A", allocated_minutes: 30, goal: "" }], 30),
    {
      totalMinutes: 30,
      state: "match",
      label: "合計 30分 / 予定 30分（一致）",
    },
  );
  assert.deepEqual(
    computeLobbyAgendaTotalSummary([{ title: "A", allocated_minutes: 20, goal: "" }], 30),
    {
      totalMinutes: 20,
      state: "under",
      label: "合計 20分 / 予定 30分（残り 10分）",
    },
  );
  assert.deepEqual(
    computeLobbyAgendaTotalSummary([{ title: "A", allocated_minutes: 40, goal: "" }], 30),
    {
      totalMinutes: 40,
      state: "over",
      label: "合計 40分 / 予定 30分（+10分超過）",
    },
  );
});

test("buildLobbyAgendaTemplate sums exactly to target duration and adapts to carry-over presence", () => {
  for (const duration of [30, 45, 60, 90]) {
    const withCarry = buildLobbyAgendaTemplate(duration, true);
    const withoutCarry = buildLobbyAgendaTemplate(duration, false);
    assert.equal(
      withCarry.reduce((s, it) => s + it.allocated_minutes, 0),
      duration,
    );
    assert.equal(
      withoutCarry.reduce((s, it) => s + it.allocated_minutes, 0),
      duration,
    );
    assert.match(withCarry[0].title, /前回持ち越し/);
    assert.doesNotMatch(withoutCarry[0].title, /前回持ち越し/);
  }
});
