import assert from "node:assert/strict";
import test from "node:test";
import {
  buildVoiceIdleHint,
  buildVoiceListeningHint,
  getMicButtonPresentation,
} from "../src/voice/micControlState.ts";

test("getMicButtonPresentation returns expected label, pressed state, and disabled flag across all phases", () => {
  assert.deepEqual(getMicButtonPresentation("idle"), {
    label: "🎙️ 会議の聴取を開始",
    isListening: false,
    disabled: false,
    ariaPressed: "false",
  });
  assert.deepEqual(getMicButtonPresentation("listening"), {
    label: "⏹ 聴取を停止",
    isListening: true,
    disabled: false,
    ariaPressed: "true",
  });
  assert.deepEqual(getMicButtonPresentation("processing"), {
    label: "🧠 音声を認識中...",
    isListening: false,
    disabled: true,
    ariaPressed: "false",
  });
  assert.deepEqual(getMicButtonPresentation("speaking"), {
    label: "🔊 AIが発話中...",
    isListening: false,
    disabled: true,
    ariaPressed: "false",
  });
  assert.deepEqual(getMicButtonPresentation("completed"), {
    label: "🎙️ 会議の聴取を開始",
    isListening: false,
    disabled: true,
    ariaPressed: "false",
  });
});

test("buildVoiceIdleHint reflects response mode, continuous flag, and facilitator surname", () => {
  const continuousHint = buildVoiceIdleHint("日向", "name_only", true);
  assert.match(continuousHint, /会議の聴取を開始/);
  assert.match(continuousHint, /自動/);
  assert.match(continuousHint, /日向さん/);

  const singleHint = buildVoiceIdleHint("朝倉", "name_or_request", false);
  assert.match(singleHint, /1回ごとに停止/);
  assert.match(singleHint, /朝倉さん/);

  const alwaysHint = buildVoiceIdleHint("水瀬", "always", true);
  assert.match(alwaysHint, /話しかけた内容へ声で返事/);
});

test("buildVoiceListeningHint distinguishes always mode from wake-word modes", () => {
  const wakeHint = buildVoiceListeningHint("水瀬", "name_only");
  assert.match(wakeHint, /聴取中/);
  assert.match(wakeHint, /自動記録/);
  assert.match(wakeHint, /水瀬さん/);

  const alwaysHint = buildVoiceListeningHint("日向", "always");
  assert.match(alwaysHint, /聴取中/);
  assert.match(alwaysHint, /自動でAIが回答/);
});
