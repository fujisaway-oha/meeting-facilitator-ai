import assert from "node:assert/strict";
import test from "node:test";
import {
  VoicePreviewController,
  type PreviewAudioElementLike,
} from "../src/voice/voicePreviewController.ts";

class FakePreviewAudio implements PreviewAudioElementLike {
  onended: (() => void) | null = null;
  onerror: (() => void) | null = null;
  src = "";
  paused = false;
  playCalls = 0;

  constructor(url: string) {
    this.src = url;
  }

  pause(): void {
    this.paused = true;
  }

  play(): Promise<void> {
    this.playCalls += 1;
    return Promise.resolve();
  }

  triggerEnded(): void {
    this.onended?.();
  }
}

test("Issue #29: cancel during preview playback stops audio, settles promise, and allows next preview", async () => {
  const created: FakePreviewAudio[] = [];
  const controller = new VoicePreviewController({
    createAudio: (url) => {
      const audio = new FakePreviewAudio(url);
      created.push(audio);
      return audio;
    },
  });

  // 1回目の試聴中に退室操作（cancel）が発生するケース
  const firstPlay = controller.play("/api/audio/first.wav", "こんにちは");
  assert.equal(controller.isPlaying, true);
  assert.equal(created.length, 1);
  assert.equal(created[0].playCalls, 1);

  controller.cancel();
  await firstPlay;

  assert.equal(created[0].paused, true);
  assert.equal(controller.isPlaying, false);

  // 再入室後に2回目の試聴を正常に開始・終了できること
  const secondPlay = controller.play("/api/audio/second.wav", "こんにちは");
  assert.equal(controller.isPlaying, true);
  assert.equal(created.length, 2);
  assert.equal(created[1].playCalls, 1);

  created[1].triggerEnded();
  await secondPlay;
  assert.equal(controller.isPlaying, false);
});

test("Issue #29: cancel during speechSynthesis preview cancels synthesis and settles promise", async () => {
  let cancelCount = 0;
  let speakCount = 0;
  let lastUtterance: { lang: string; onend: (() => void) | null; onerror: (() => void) | null } | null = null;

  const controller = new VoicePreviewController({
    getSpeechSynthesis: () => ({
      cancel: () => {
        cancelCount += 1;
      },
      speak: (uttr) => {
        speakCount += 1;
        lastUtterance = uttr;
      },
    }),
    createUtterance: () => ({
      lang: "",
      onend: null,
      onerror: null,
    }),
  });

  const first = controller.play(null, "ブラウザ音声試聴");
  assert.equal(speakCount, 1);
  assert.equal(controller.isPlaying, true);

  controller.cancel();
  await first;
  assert.equal(controller.isPlaying, false);
  assert.ok(cancelCount >= 2);

  const second = controller.play(null, "再入室後の試聴");
  assert.equal(speakCount, 2);
  lastUtterance?.onend?.();
  await second;
  assert.equal(controller.isPlaying, false);
});
