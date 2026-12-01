import type { AvatarState } from "./AvatarRenderer";
import { AudioLipSyncAnalyzer } from "./AudioLipSyncAnalyzer";

export type AnnouncerPresetId = "hinata" | "asakura" | "minase";

export interface NormalizedEllipse {
  cx: number;
  cy: number;
  rx: number;
  ry: number;
}

export interface AnnouncerPresetInfo {
  id: AnnouncerPresetId;
  surname: string;
  reading: string;
  roleTag: string;
  description: string;
  accentHex: string;
  idleUrl: string;
  talkUrl: string;
  blinkUrl: string;
  eyeRegion: NormalizedEllipse;
  mouthRegion: NormalizedEllipse;
}

export const ANNOUNCER_PRESETS: readonly AnnouncerPresetInfo[] = [
  {
    id: "hinata",
    surname: "日向",
    reading: "ひなた",
    roleTag: "アクティブ進行",
    description: "ブレスト・意見出し向き",
    accentHex: "#ea580c",
    idleUrl: "/avatars/hinata/idle.png",
    talkUrl: "/avatars/hinata/talk.jpg",
    blinkUrl: "/avatars/hinata/blink.jpg",
    eyeRegion: { cx: 0.5, cy: 0.345, rx: 0.21, ry: 0.068 },
    mouthRegion: { cx: 0.5, cy: 0.455, rx: 0.13, ry: 0.058 },
  },
  {
    id: "asakura",
    surname: "朝倉",
    reading: "あさくら",
    roleTag: "モーニング・定番",
    description: "爽やか・定例会議向き",
    accentHex: "#d97706",
    idleUrl: "/avatars/asakura/idle.png",
    talkUrl: "/avatars/asakura/talk.jpg",
    blinkUrl: "/avatars/asakura/blink.jpg",
    eyeRegion: { cx: 0.5, cy: 0.35, rx: 0.21, ry: 0.068 },
    mouthRegion: { cx: 0.5, cy: 0.46, rx: 0.13, ry: 0.058 },
  },
  {
    id: "minase",
    surname: "水瀬",
    reading: "みなせ",
    roleTag: "スマート進行",
    description: "商談・クライアント向け",
    accentHex: "#0d9488",
    idleUrl: "/avatars/minase/idle.png",
    talkUrl: "/avatars/minase/talk.jpg",
    blinkUrl: "/avatars/minase/blink.jpg",
    eyeRegion: { cx: 0.5, cy: 0.365, rx: 0.21, ry: 0.068 },
    mouthRegion: { cx: 0.5, cy: 0.472, rx: 0.13, ry: 0.058 },
  },
];

export function getAnnouncerPreset(id: AnnouncerPresetId): AnnouncerPresetInfo {
  return ANNOUNCER_PRESETS.find((p) => p.id === id) ?? ANNOUNCER_PRESETS[0];
}

interface LoadedSprites {
  idle: HTMLImageElement;
  talkPatch: HTMLCanvasElement;
  blinkPatch: HTMLCanvasElement;
  width: number;
  height: number;
}

function loadImage(url: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.decoding = "async";
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error(`Failed to load avatar sprite: ${url}`));
    img.src = url;
  });
}

function createFeatheredPatch(
  img: HTMLImageElement,
  region: NormalizedEllipse,
  width: number,
  height: number,
): HTMLCanvasElement {
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext("2d");
  if (!ctx) return canvas;

  ctx.drawImage(img, 0, 0, width, height);

  ctx.globalCompositeOperation = "destination-in";
  ctx.save();
  const cx = region.cx * width;
  const cy = region.cy * height;
  const rx = region.rx * width;
  const ry = region.ry * height;

  ctx.translate(cx, cy);
  ctx.scale(1, ry / Math.max(1, rx));
  const grad = ctx.createRadialGradient(0, 0, rx * 0.48, 0, 0, rx);
  grad.addColorStop(0, "rgba(0, 0, 0, 1)");
  grad.addColorStop(0.65, "rgba(0, 0, 0, 0.92)");
  grad.addColorStop(1, "rgba(0, 0, 0, 0)");
  ctx.fillStyle = grad;
  ctx.beginPath();
  ctx.arc(0, 0, rx, 0, Math.PI * 2);
  ctx.fill();
  ctx.restore();
  ctx.globalCompositeOperation = "source-over";

  return canvas;
}

function damp(current: number, target: number, lambda: number, dt: number): number {
  return current + (target - current) * (1 - Math.exp(-lambda * dt));
}

/**
 * 2.5D 女性アナウンサー描画レイヤー
 * - idle を安定したベースに、音声連動の口元パッチ合成・自然な瞬きパッチ合成・2.5Dモーションを実行
 */
export class Announcer25DLayer {
  readonly element: HTMLDivElement;

  private readonly auraEl: HTMLDivElement;
  private readonly stageEl: HTMLDivElement;
  private readonly canvas: HTMLCanvasElement;
  private readonly ctx: CanvasRenderingContext2D | null;
  private readonly lipSync = new AudioLipSyncAnalyzer();
  private readonly spriteCache = new Map<AnnouncerPresetId, Promise<LoadedSprites>>();
  private readonly reducedMotionQuery: MediaQueryList;

  private presetId: AnnouncerPresetId = "hinata";
  private loadedSprites: LoadedSprites | null = null;
  private state: AvatarState = "idle";
  private active = false;
  private disposed = false;
  private rafId = 0;
  private lastTimestamp = 0;
  private elapsed = 0;
  private blinkTimer = 2.6;
  private blinkProgress = -1;
  private loadSeq = 0;

  // 滑らかな 2.5D モーション補間値
  private curTx = 0;
  private curTy = 0;
  private curRot = 0;
  private curScale = 1;
  private curMouthOpen = 0;

  constructor() {
    this.element = document.createElement("div");
    this.element.className = "avatar-25d-layer";

    this.auraEl = document.createElement("div");
    this.auraEl.className = "avatar-25d-aura";

    const bokeh = document.createElement("div");
    bokeh.className = "avatar-25d-bokeh";
    bokeh.setAttribute("aria-hidden", "true");
    for (let i = 0; i < 6; i += 1) {
      const orb = document.createElement("span");
      orb.className = `bokeh-orb bokeh-orb-${i + 1}`;
      bokeh.appendChild(orb);
    }

    this.stageEl = document.createElement("div");
    this.stageEl.className = "avatar-25d-stage";

    this.canvas = document.createElement("canvas");
    this.canvas.className = "avatar-25d-canvas";
    this.canvas.width = 573;
    this.canvas.height = 768;
    this.canvas.setAttribute("aria-hidden", "true");
    this.ctx = this.canvas.getContext("2d");

    this.stageEl.appendChild(this.canvas);
    this.element.append(this.auraEl, bokeh, this.stageEl);

    this.reducedMotionQuery = window.matchMedia("(prefers-reduced-motion: reduce)");
    document.addEventListener("visibilitychange", this.handleVisibilityChange);

    void this.loadPreset(this.presetId);
  }

  setPreset(presetId: AnnouncerPresetId): void {
    if (this.presetId === presetId && this.loadedSprites) return;
    this.presetId = presetId;
    this.element.dataset.preset = presetId;
    void this.loadPreset(presetId);
  }

  setState(state: AvatarState): void {
    this.state = state;
    this.element.dataset.state = state;
  }

  setActive(active: boolean): void {
    this.active = active;
    if (active && !document.hidden) {
      this.startLoop();
    } else {
      this.stopLoop();
    }
  }

  bindAudioSource(audioContext: AudioContext, sourceNode: AudioNode): void {
    this.lipSync.bindAudioSource(audioContext, sourceNode);
  }

  private async loadPreset(id: AnnouncerPresetId): Promise<void> {
    const seq = ++this.loadSeq;
    const preset = getAnnouncerPreset(id);

    let promise = this.spriteCache.get(id);
    if (!promise) {
      promise = (async () => {
        const [idle, talk, blink] = await Promise.all([
          loadImage(preset.idleUrl),
          loadImage(preset.talkUrl),
          loadImage(preset.blinkUrl),
        ]);
        const width = idle.naturalWidth || 573;
        const height = idle.naturalHeight || 768;
        return {
          idle,
          talkPatch: createFeatheredPatch(talk, preset.mouthRegion, width, height),
          blinkPatch: createFeatheredPatch(blink, preset.eyeRegion, width, height),
          width,
          height,
        };
      })();
      this.spriteCache.set(id, promise);
    }

    try {
      const sprites = await promise;
      if (this.disposed || seq !== this.loadSeq) return;
      this.loadedSprites = sprites;
      if (this.canvas.width !== sprites.width || this.canvas.height !== sprites.height) {
        this.canvas.width = sprites.width;
        this.canvas.height = sprites.height;
      }
      this.drawFrame(0);
    } catch {
      this.spriteCache.delete(id);
    }
  }

  private handleVisibilityChange = (): void => {
    if (document.hidden) {
      this.stopLoop();
    } else if (this.active && !this.disposed) {
      this.startLoop();
    }
  };

  private startLoop(): void {
    if (this.rafId || this.disposed) return;
    this.lastTimestamp = performance.now();
    this.rafId = window.requestAnimationFrame(this.tick);
  }

  private stopLoop(): void {
    if (this.rafId) {
      window.cancelAnimationFrame(this.rafId);
      this.rafId = 0;
    }
  }

  private tick = (now: number): void => {
    if (this.disposed || !this.active || document.hidden) {
      this.rafId = 0;
      return;
    }

    const rawDt = (now - this.lastTimestamp) / 1000;
    this.lastTimestamp = now;
    const dt = Math.max(0.001, Math.min(0.05, rawDt || 0.016));

    this.update(dt);
    this.rafId = window.requestAnimationFrame(this.tick);
  };

  private update(dt: number): void {
    this.elapsed += dt;
    const reduced = this.reducedMotionQuery.matches;
    const motion = reduced ? 0.15 : 1;

    // 1. 瞬きタイマー
    this.blinkTimer -= dt;
    if (this.blinkTimer <= 0 && this.blinkProgress < 0) {
      this.blinkProgress = 0;
      // たまに自然な連続瞬きをする
      this.blinkTimer = Math.random() < 0.16 ? 0.28 : 2.7 + Math.random() * 2.9;
    }
    let blinkAmount = 0;
    if (this.blinkProgress >= 0) {
      this.blinkProgress += dt * 7.4;
      if (this.blinkProgress >= 1) {
        this.blinkProgress = -1;
      } else {
        blinkAmount = Math.sin(this.blinkProgress * Math.PI);
      }
    }

    // 2. 音声連動リップシンク
    const lip = this.lipSync.sample(dt, this.state === "speaking");
    const targetMouth =
      this.state === "speaking" ? Math.min(1, lip.volume * 1.18 + lip.aa * 0.25) : 0;
    this.curMouthOpen = damp(this.curMouthOpen, targetMouth, 22, dt);

    // 3. 状態別 2.5D モーション
    let targetTx = Math.sin(this.elapsed * 0.65) * 2.5 * motion;
    let targetTy = Math.sin(this.elapsed * 1.85) * 3.0 * motion;
    let targetRot = Math.sin(this.elapsed * 0.52) * 0.55 * motion;
    let targetScale = 1 + Math.sin(this.elapsed * 1.85) * 0.004 * motion;

    if (this.state === "listening") {
      targetTy = (2 + Math.max(0, Math.sin(this.elapsed * 2.9)) * 5.5) * motion;
      targetRot = Math.sin(this.elapsed * 0.8) * 0.8 * motion;
      targetScale = 1.018;
    } else if (this.state === "thinking") {
      targetTx = 4 * motion;
      targetTy = Math.sin(this.elapsed * 1.4) * 2.2 * motion;
      targetRot = -2.1 * motion;
      targetScale = 1.004;
    } else if (this.state === "speaking") {
      targetTx = Math.sin(this.elapsed * 1.7) * 3.5 * motion;
      targetTy = (Math.sin(this.elapsed * 3.8) * 2.8 - lip.volume * 5.2) * motion;
      targetRot = Math.sin(this.elapsed * 2.1) * 1.15 * motion;
      targetScale = 1.01 + lip.volume * 0.012 * motion;
    }

    this.curTx = damp(this.curTx, targetTx, 7, dt);
    this.curTy = damp(this.curTy, targetTy, 8, dt);
    this.curRot = damp(this.curRot, targetRot, 7, dt);
    this.curScale = damp(this.curScale, targetScale, 7, dt);

    this.stageEl.style.transform = `translate3d(${this.curTx.toFixed(2)}px, ${this.curTy.toFixed(2)}px, 0) rotate(${this.curRot.toFixed(2)}deg) scale(${this.curScale.toFixed(4)})`;

    this.drawFrame(blinkAmount);
  }

  private drawFrame(blinkAmount: number): void {
    const ctx = this.ctx;
    const sprites = this.loadedSprites;
    if (!ctx || !sprites) return;

    const { width, height } = this.canvas;
    ctx.clearRect(0, 0, width, height);
    ctx.globalAlpha = 1;
    ctx.drawImage(sprites.idle, 0, 0, width, height);

    if (this.curMouthOpen > 0.02) {
      ctx.save();
      ctx.globalCompositeOperation = "source-atop";
      ctx.globalAlpha = Math.min(1, this.curMouthOpen);
      ctx.drawImage(sprites.talkPatch, 0, 0, width, height);
      ctx.restore();
    }

    if (blinkAmount > 0.02) {
      ctx.save();
      ctx.globalCompositeOperation = "source-atop";
      ctx.globalAlpha = Math.min(1, blinkAmount);
      ctx.drawImage(sprites.blinkPatch, 0, 0, width, height);
      ctx.restore();
    }
  }

  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.stopLoop();
    this.lipSync.unbind();
    document.removeEventListener("visibilitychange", this.handleVisibilityChange);
    this.element.remove();
  }
}
