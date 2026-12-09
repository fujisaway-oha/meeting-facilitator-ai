import assert from "node:assert/strict";
import test from "node:test";
import {
  AVATAR_STATUS_DEFAULT_LABELS,
  CONTEXTUAL_THINKING_STATUS,
  resolveAvatarStatusBadge,
} from "../src/avatar/avatarStatusPresentation.ts";

test("resolveAvatarStatusBadge maps states, custom labels, and completed priority", () => {
  assert.deepEqual(resolveAvatarStatusBadge("idle"), {
    state: "idle",
    label: AVATAR_STATUS_DEFAULT_LABELS.idle,
    pulsing: false,
  });

  assert.deepEqual(resolveAvatarStatusBadge("listening"), {
    state: "listening",
    label: AVATAR_STATUS_DEFAULT_LABELS.listening,
    pulsing: true,
  });

  assert.deepEqual(
    resolveAvatarStatusBadge("thinking", {
      customLabel: CONTEXTUAL_THINKING_STATUS.openingGreeting.badge,
    }),
    {
      state: "thinking",
      label: CONTEXTUAL_THINKING_STATUS.openingGreeting.badge,
      pulsing: true,
    },
  );

  assert.deepEqual(resolveAvatarStatusBadge("speaking"), {
    state: "speaking",
    label: AVATAR_STATUS_DEFAULT_LABELS.speaking,
    pulsing: true,
  });

  // 完了済み会議では待機中や思考中であっても完了ラベルを優先しパルスを止める
  assert.deepEqual(
    resolveAvatarStatusBadge("thinking", {
      completed: true,
      customLabel: CONTEXTUAL_THINKING_STATUS.summarize.badge,
    }),
    {
      state: "completed",
      label: AVATAR_STATUS_DEFAULT_LABELS.completed,
      pulsing: false,
    },
  );
});
