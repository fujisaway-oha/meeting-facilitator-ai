export type AvatarStatusKey = "idle" | "listening" | "thinking" | "speaking" | "completed";

export interface AvatarStatusBadge {
  state: AvatarStatusKey;
  label: string;
  pulsing: boolean;
}

export const AVATAR_STATUS_DEFAULT_LABELS: Record<AvatarStatusKey, string> = {
  idle: "⏸️ 待機中",
  listening: "🎙️ 聞き取り中...",
  thinking: "🧠 論点整理・回答準備中...",
  speaking: "🔊 発話中",
  completed: "🔒 会議完了（閲覧専用）",
};

export interface ContextualThinkingStatus {
  badge: string;
  hint: string;
}

export const CONTEXTUAL_THINKING_STATUS = {
  openingGreeting: {
    badge: "💬 開会挨拶を準備中...",
    hint: "💬 開会挨拶と会議開始の案内を準備しています（AI応答まで少しお待ちください）...",
  },
  agendaNext: {
    badge: "🗓️ 次の議題案内を準備中...",
    hint: "🗓️ 次の議題への切り替え案内を準備しています...",
  },
  voiceProcessing: {
    badge: "🎧 音声認識・内容確認中...",
    hint: "🎧 音声を認識し、内容を確認しています...",
  },
  facilitate: {
    badge: "⏰ 進行コメントを準備中...",
    hint: "⏰ 残り時間と論点の整理コメントを準備しています...",
  },
  summarize: {
    badge: "📝 議事録をまとめ中...",
    hint: "📝 確定議事録と締めコメントを作成しています...",
  },
} as const satisfies Record<string, ContextualThinkingStatus>;

export function resolveAvatarStatusBadge(
  state: "idle" | "listening" | "thinking" | "speaking",
  options: { completed?: boolean; customLabel?: string } = {},
): AvatarStatusBadge {
  if (options.completed) {
    return {
      state: "completed",
      label: AVATAR_STATUS_DEFAULT_LABELS.completed,
      pulsing: false,
    };
  }
  const trimmed = options.customLabel?.trim();
  return {
    state,
    label: trimmed || AVATAR_STATUS_DEFAULT_LABELS[state],
    pulsing: state !== "idle",
  };
}
