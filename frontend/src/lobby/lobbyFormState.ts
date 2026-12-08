export interface LobbyProjectMeetingLike {
  project_id: string;
  board_counts?: {
    decisions?: number;
    requests?: number;
    waiting_materials?: number;
    undecided?: number;
  };
}

export interface LobbyAgendaItemLike {
  title: string;
  allocated_minutes: number;
  goal: string;
}

export interface LobbyProjectFormHint {
  titlePlaceholder: string;
  showCarryOver: boolean;
  defaultCarryOverChecked: boolean;
  carryOverLabel: string;
  showInsertCarryOverAgendaBtn: boolean;
  insertCarryOverAgendaLabel: string;
  waitingMaterialsCount: number;
  undecidedCount: number;
}

export interface LobbyAgendaTotalSummary {
  totalMinutes: number;
  state: "empty" | "match" | "under" | "over";
  label: string;
}

export const DEFAULT_TITLE_PLACEHOLDER = "例：キックオフ打ち合わせ";
export const DEFAULT_CARRY_OVER_LABEL =
  "前回会議の「素材待ち」「未決定事項」を初期ボードへ自動引き継ぎする";

export function resolveSelectedProjectId(
  projectIds: readonly string[],
  preferredProjectId?: string,
): string {
  const target = (preferredProjectId || "").trim();
  if (target && projectIds.includes(target)) {
    return target;
  }
  return "";
}

export function computeLobbyProjectFormHint(
  projectId: string,
  meetings: readonly LobbyProjectMeetingLike[],
  agendaDraft: readonly LobbyAgendaItemLike[],
): LobbyProjectFormHint {
  const normalizedProjectId = projectId.trim();
  if (!normalizedProjectId) {
    return {
      titlePlaceholder: DEFAULT_TITLE_PLACEHOLDER,
      showCarryOver: false,
      defaultCarryOverChecked: false,
      carryOverLabel: DEFAULT_CARRY_OVER_LABEL,
      showInsertCarryOverAgendaBtn: false,
      insertCarryOverAgendaLabel: "＋ 前回持ち越し確認を先頭へ",
      waitingMaterialsCount: 0,
      undecidedCount: 0,
    };
  }

  const projectMeetings = meetings.filter((m) => m.project_id === normalizedProjectId);
  const nextNo = projectMeetings.length + 1;
  const latest = projectMeetings[0];
  const mat = latest?.board_counts?.waiting_materials ?? 0;
  const und = latest?.board_counts?.undecided ?? 0;
  const carryTotal = mat + und;
  const hasCarryItems = Boolean(latest && carryTotal > 0);
  const alreadyExists = agendaDraft.some((it) => it.title.includes("前回持ち越し"));

  return {
    titlePlaceholder: `例：第${nextNo}回 打ち合わせ`,
    showCarryOver: hasCarryItems,
    defaultCarryOverChecked: hasCarryItems,
    carryOverLabel: hasCarryItems
      ? `前回会議の「素材待ち（${mat}件）」「未決定事項（${und}件）」を初期ボードへ自動引き継ぎする`
      : DEFAULT_CARRY_OVER_LABEL,
    showInsertCarryOverAgendaBtn: hasCarryItems && !alreadyExists,
    insertCarryOverAgendaLabel: `＋ 前回持ち越し確認(${carryTotal}件)を先頭へ`,
    waitingMaterialsCount: mat,
    undecidedCount: und,
  };
}

export function computeLobbyAgendaTotalSummary(
  agendaDraft: readonly LobbyAgendaItemLike[],
  targetMinutes: number,
): LobbyAgendaTotalSummary {
  if (agendaDraft.length === 0) {
    return {
      totalMinutes: 0,
      state: "empty",
      label: `議題未登録（予定 ${targetMinutes}分）`,
    };
  }

  const totalMinutes = agendaDraft.reduce(
    (sum, item) =>
      sum + (Number.isFinite(item.allocated_minutes) ? Math.max(0, item.allocated_minutes) : 0),
    0,
  );
  const diff = totalMinutes - targetMinutes;
  if (diff === 0) {
    return {
      totalMinutes,
      state: "match",
      label: `合計 ${totalMinutes}分 / 予定 ${targetMinutes}分（一致）`,
    };
  }
  if (diff < 0) {
    return {
      totalMinutes,
      state: "under",
      label: `合計 ${totalMinutes}分 / 予定 ${targetMinutes}分（残り ${Math.abs(diff)}分）`,
    };
  }
  return {
    totalMinutes,
    state: "over",
    label: `合計 ${totalMinutes}分 / 予定 ${targetMinutes}分（+${diff}分超過）`,
  };
}

export function buildLobbyAgendaTemplate(
  targetMinutes: number,
  hasCarryOverItems: boolean,
): LobbyAgendaItemLike[] {
  const presets: Record<number, number[]> = {
    30: [5, 15, 5, 5],
    45: [10, 20, 10, 5],
    60: [10, 28, 14, 8],
    90: [15, 45, 20, 10],
  };
  const mins = presets[targetMinutes] || [
    Math.max(5, Math.round(targetMinutes * 0.2)),
    Math.max(10, Math.round(targetMinutes * 0.45)),
    Math.max(5, Math.round(targetMinutes * 0.22)),
    Math.max(
      5,
      targetMinutes -
        Math.round(targetMinutes * 0.2) -
        Math.round(targetMinutes * 0.45) -
        Math.round(targetMinutes * 0.22),
    ),
  ];

  if (hasCarryOverItems) {
    return [
      {
        title: "前回持ち越し・課題の確認",
        allocated_minutes: mins[0],
        goal: "未決定事項と支給素材の状況確認",
      },
      {
        title: "本題（構成・デザイン確認）",
        allocated_minutes: mins[1],
        goal: "主要仕様と方針の合意",
      },
      {
        title: "素材・スケジュール調整",
        allocated_minutes: mins[2],
        goal: "支給期限と担当者の確定",
      },
      {
        title: "まとめ・次回日程の確認",
        allocated_minutes: mins[3],
        goal: "ネクストアクションと次回予定の共有",
      },
    ];
  }

  return [
    {
      title: "目的・前提の共有",
      allocated_minutes: mins[0],
      goal: "本日のゴールと背景を揃える",
    },
    {
      title: "本題の議論・確認",
      allocated_minutes: mins[1],
      goal: "主要方針と決定事項を合意する",
    },
    {
      title: "課題・スケジュール調整",
      allocated_minutes: mins[2],
      goal: "担当と期限を確定する",
    },
    {
      title: "まとめ・次回確認",
      allocated_minutes: mins[3],
      goal: "ネクストアクションを共有する",
    },
  ];
}
