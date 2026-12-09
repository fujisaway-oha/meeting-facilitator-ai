import assert from "node:assert/strict";
import test from "node:test";
import {
  ContinuousListeningController,
  buildVoiceFollowUpHint,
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

  assert.match(buildVoiceFollowUpHint(), /名前を呼ばずに/);
});

test("Issue #22: interrupting auto-notify preserves processing phase and resumes listening after speech", () => {
  const ctrl = new ContinuousListeningController();
  ctrl.beginListeningSession();

  // /voice-chat リクエスト処理中に自動通知の音声が終了して setEchoGate(false) が起きても idle に上書きしない
  ctrl.setInFlightVoiceRequest(true);
  ctrl.setEchoGateActive(true);
  assert.equal(ctrl.computePhase(), "speaking");
  ctrl.setEchoGateActive(false);
  assert.equal(ctrl.computePhase(), "processing");
  assert.equal(ctrl.shouldAutoRestart(), false);

  // 処理と再生が完了したら自動再開可能に戻る
  ctrl.setInFlightVoiceRequest(false);
  assert.equal(ctrl.computePhase(), "idle");
  assert.equal(ctrl.shouldAutoRestart(), true);
});

test("Issue #22 comment: manual stop suppresses auto-restart even after in-flight response and playback finish", () => {
  const ctrl = new ContinuousListeningController();
  ctrl.beginListeningSession();
  ctrl.setRecording(true);
  assert.equal(ctrl.computePhase(), "listening");

  // ユーザーが「⏹ 聴取を停止」を押下した後に、直前の音声処理・AI再生が完了しても再開しないこと
  ctrl.requestManualStop();
  ctrl.setRecording(false);
  ctrl.setInFlightVoiceRequest(true);
  assert.equal(ctrl.shouldAutoRestart(), false);

  ctrl.setInFlightVoiceRequest(false);
  ctrl.setEchoGateActive(true);
  assert.equal(ctrl.shouldAutoRestart(), false);

  ctrl.setEchoGateActive(false);
  assert.equal(ctrl.computePhase(), "idle");
  assert.equal(ctrl.shouldAutoRestart(), false);

  // 明示的に開始ボタンを押すまで再開しない
  ctrl.beginListeningSession();
  assert.equal(ctrl.shouldAutoRestart(), true);
});

test("Issue #25: hands-free activation and follow-up reply window obey completion and manual stop guards", () => {
  const ctrl = new ContinuousListeningController();
  ctrl.enableHandsFreeSession();
  assert.equal(ctrl.shouldAutoRestart(), true);

  // 返答待ちウィンドウの開閉と消費
  ctrl.openFollowUpWindow(1000, 25_000);
  assert.equal(ctrl.isFollowUpWindowActive(10_000), true);
  assert.equal(ctrl.isFollowUpWindowActive(27_000), false);

  ctrl.openFollowUpWindow(30_000, 25_000);
  assert.equal(ctrl.isFollowUpWindowActive(35_000), true);
  ctrl.consumeFollowUpWindow();
  assert.equal(ctrl.isFollowUpWindowActive(35_000), false);

  // 手動停止後は hands-free 呼び出しでも復帰しない
  ctrl.requestManualStop();
  ctrl.enableHandsFreeSession();
  assert.equal(ctrl.shouldAutoRestart(), false);

  // 完了済み会議では completed になり自動再開しない
  ctrl.resetForSession(true);
  ctrl.setCompleted(true);
  ctrl.enableHandsFreeSession();
  assert.equal(ctrl.computePhase(), "completed");
  assert.equal(ctrl.shouldAutoRestart(), false);
});
