export interface PreviewAudioElementLike {
  onended: (() => void) | null;
  onerror: (() => void) | null;
  src?: string;
  pause(): void;
  play(): Promise<void> | void;
}

export interface PreviewSpeechSynthesisLike {
  cancel(): void;
  speak(utterance: { lang: string; onend: (() => void) | null; onerror: (() => void) | null }): void;
}

export interface VoicePreviewControllerDeps {
  createAudio?: (url: string) => PreviewAudioElementLike;
  getSpeechSynthesis?: () => PreviewSpeechSynthesisLike | null;
  createUtterance?: (text: string) => {
    lang: string;
    onend: (() => void) | null;
    onerror: (() => void) | null;
  };
}

/**
 * 設定ドロワー内のアバター音声試聴の再生・中断・Promise完了待ちを一元管理する（#29）。
 * 退室・会議切替時に cancel() が呼ばれると、再生停止と同時に待機中の play() Promise を必ず解消する。
 */
export class VoicePreviewController {
  private activeAudio: PreviewAudioElementLike | null = null;
  private activeResolve: (() => void) | null = null;
  private activeGeneration = 0;
  private readonly deps: VoicePreviewControllerDeps;

  constructor(deps: VoicePreviewControllerDeps = {}) {
    this.deps = deps;
  }

  get isPlaying(): boolean {
    return this.activeResolve !== null;
  }

  cancel(): void {
    this.activeGeneration += 1;

    if (this.activeAudio) {
      this.activeAudio.onended = null;
      this.activeAudio.onerror = null;
      try {
        this.activeAudio.pause();
      } catch {
        // ignore pause errors
      }
      if ("src" in this.activeAudio) {
        this.activeAudio.src = "";
      }
      this.activeAudio = null;
    }

    const speech = this.resolveSpeechSynthesis();
    if (speech) {
      try {
        speech.cancel();
      } catch {
        // ignore speech cancel errors
      }
    }

    if (this.activeResolve) {
      const resolve = this.activeResolve;
      this.activeResolve = null;
      resolve();
    }
  }

  async play(audioUrl: string | null, text: string): Promise<void> {
    this.cancel();
    const generation = this.activeGeneration;

    if (audioUrl) {
      const createAudio =
        this.deps.createAudio ?? ((url: string) => new Audio(url) as unknown as PreviewAudioElementLike);
      const audioEl = createAudio(audioUrl);
      this.activeAudio = audioEl;

      await new Promise<void>((resolve) => {
        let settled = false;
        const finish = () => {
          if (settled) return;
          settled = true;
          if (this.activeGeneration === generation) {
            if (this.activeAudio === audioEl) {
              audioEl.onended = null;
              audioEl.onerror = null;
              this.activeAudio = null;
            }
            if (this.activeResolve === finish) {
              this.activeResolve = null;
            }
          }
          resolve();
        };

        this.activeResolve = finish;
        audioEl.onended = finish;
        audioEl.onerror = finish;
        try {
          const maybePromise = audioEl.play();
          if (maybePromise && typeof maybePromise.catch === "function") {
            maybePromise.catch(finish);
          }
        } catch {
          finish();
        }
      });
      return;
    }

    const speech = this.resolveSpeechSynthesis();
    if (speech) {
      try {
        speech.cancel();
      } catch {
        // ignore
      }
      const createUtterance =
        this.deps.createUtterance ??
        ((msg: string) => new SpeechSynthesisUtterance(msg) as unknown as {
          lang: string;
          onend: (() => void) | null;
          onerror: (() => void) | null;
        });
      const uttr = createUtterance(text);
      uttr.lang = "ja-JP";

      await new Promise<void>((resolve) => {
        let settled = false;
        const finish = () => {
          if (settled) return;
          settled = true;
          uttr.onend = null;
          uttr.onerror = null;
          if (this.activeGeneration === generation && this.activeResolve === finish) {
            this.activeResolve = null;
          }
          resolve();
        };
        this.activeResolve = finish;
        uttr.onend = finish;
        uttr.onerror = finish;
        try {
          speech.speak(uttr);
        } catch {
          finish();
        }
      });
    }
  }

  private resolveSpeechSynthesis(): PreviewSpeechSynthesisLike | null {
    if (this.deps.getSpeechSynthesis) {
      return this.deps.getSpeechSynthesis();
    }
    if (typeof window !== "undefined" && "speechSynthesis" in window) {
      return window.speechSynthesis as unknown as PreviewSpeechSynthesisLike;
    }
    return null;
  }
}
