import {
  ANNOUNCER_PRESETS,
  Announcer25DLayer,
  type AnnouncerPresetId,
  type AnnouncerPresetInfo,
} from "./Announcer25DLayer";
import type { ThreeAvatarScene } from "./ThreeAvatarScene";

export { ANNOUNCER_PRESETS, type AnnouncerPresetId, type AnnouncerPresetInfo };

export type AvatarState = "idle" | "listening" | "thinking" | "speaking";
export type AvatarRenderMode =
  | "auto"
  | "announcer-25d"
  | "3d-vrm"
  | "3d-builtin"
  | "video"
  | "svg";
export type ActiveAvatarMode =
  | "announcer-25d"
  | "3d-vrm"
  | "3d-builtin"
  | "video"
  | "svg";

export interface AvatarRenderer {
  mount(container: HTMLElement): Promise<void>;
  setState(state: AvatarState, customLabel?: string): void;
  setUseCustomVideos(enabled: boolean): void;
  setVrmModelUrl?(url: string | null): void;
  setPreferredMode?(mode: AvatarRenderMode): void;
  setAnnouncerPreset?(preset: AnnouncerPresetId): void;
  setActive?(active: boolean): void;
  bindAudioSource?(audioContext: AudioContext, sourceNode: AudioNode): void;
  dispose(): void;
}

export const AVATAR_STATE_LABELS: Record<AvatarState, string> = {
  idle: "待機中（傾聴モード）",
  listening: "🎤 聞き取り中...",
  thinking: "🧠 論点を整理中...",
  speaking: "🔊 AIファシリテーター発話中",
};

export const ACTIVE_AVATAR_MODE_LABELS: Record<ActiveAvatarMode, string> = {
  "announcer-25d": "女性アナウンサー（2.5D・標準）",
  "3d-vrm": "VRM 3D キャラクター",
  "3d-builtin": "ビルトイン 3D モデル（Three.js）",
  video: "カスタムループ動画（MP4）",
  svg: "軽量 2D SVG（フォールバック）",
};

function createSvgFallbackElement(): HTMLDivElement {
  const svgWrap = document.createElement("div");
  svgWrap.className = "avatar-stage-figure";

  const aura = document.createElement("div");
  aura.className = "avatar-aura";

  const svgNS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(svgNS, "svg");
  svg.setAttribute("viewBox", "0 0 640 480");
  svg.setAttribute("width", "640");
  svg.setAttribute("height", "480");
  svg.setAttribute("aria-hidden", "true");
  svg.classList.add("avatar-svg");

  const mk = <K extends keyof SVGElementTagNameMap>(
    tag: K,
    attrs: Record<string, string>,
  ): SVGElementTagNameMap[K] => {
    const el = document.createElementNS(svgNS, tag);
    for (const [k, v] of Object.entries(attrs)) {
      el.setAttribute(k, v);
    }
    return el;
  };

  const jacket = mk("path", {
    d: "M130 480 C142 356, 224 318, 320 318 C416 318, 498 356, 510 480 Z",
    fill: "#335c81",
  });
  const shirt = mk("polygon", {
    points: "282,320 358,320 338,430 302,430",
    fill: "#fffdf9",
  });
  const tie = mk("polygon", {
    points: "312,338 328,338 336,426 320,446 304,426",
    fill: "#f97316",
  });
  const neck = mk("rect", {
    x: "294",
    y: "272",
    width: "52",
    height: "60",
    rx: "20",
    fill: "#fbd38d",
  });

  const earL = mk("circle", { cx: "208", cy: "198", r: "18", fill: "#fbd38d" });
  const earR = mk("circle", { cx: "432", cy: "198", r: "18", fill: "#fbd38d" });
  const head = mk("rect", {
    x: "212",
    y: "86",
    width: "216",
    height: "214",
    rx: "98",
    fill: "#fde68a",
  });
  const hair = mk("path", {
    d: "M206 178 C206 82, 434 82, 434 178 C408 128, 356 116, 316 118 C268 120, 228 138, 206 178 Z",
    fill: "#3b2f2f",
  });

  const browL = mk("rect", { x: "254", y: "162", width: "36", height: "6", rx: "3", fill: "#334155" });
  const browR = mk("rect", { x: "350", y: "162", width: "36", height: "6", rx: "3", fill: "#334155" });

  const eyeL = mk("circle", { cx: "272", cy: "190", r: "10", fill: "#0f172a" });
  eyeL.classList.add("avatar-eye");
  const eyeR = mk("circle", { cx: "368", cy: "190", r: "10", fill: "#0f172a" });
  eyeR.classList.add("avatar-eye");

  const cheekL = mk("ellipse", { cx: "248", cy: "218", rx: "16", ry: "9", fill: "#fca5a5", opacity: "0.45" });
  const cheekR = mk("ellipse", { cx: "392", cy: "218", rx: "16", ry: "9", fill: "#fca5a5", opacity: "0.45" });

  const mouth = mk("rect", {
    x: "294",
    y: "242",
    width: "52",
    height: "11",
    rx: "6",
    fill: "#be123c",
  });
  mouth.classList.add("avatar-mouth");

  svg.append(
    jacket,
    shirt,
    tie,
    neck,
    earL,
    earR,
    head,
    hair,
    browL,
    browR,
    eyeL,
    eyeR,
    cheekL,
    cheekR,
    mouth,
  );
  svgWrap.append(aura, svg);
  return svgWrap;
}

/**
 * 既存の動画＋2D SVGアバターレンダラー（互換・軽量フォールバック用）
 */
export class HybridVideoSvgAvatarRenderer implements AvatarRenderer {
  private container: HTMLElement | null = null;
  private videoIdle: HTMLVideoElement | null = null;
  private videoTalk: HTMLVideoElement | null = null;
  private svgWrap: HTMLDivElement | null = null;
  private onStateChange?: (label: string, state: AvatarState) => void;
  private useVideos = false;

  constructor(onStateChange?: (label: string, state: AvatarState) => void) {
    this.onStateChange = onStateChange;
  }

  async mount(container: HTMLElement): Promise<void> {
    this.container = container;
    container.replaceChildren();
    container.dataset.state = "idle";

    const vIdle = document.createElement("video");
    vIdle.className = "avatar-video";
    vIdle.width = 1920;
    vIdle.height = 1080;
    vIdle.muted = true;
    vIdle.loop = true;
    vIdle.playsInline = true;
    vIdle.hidden = true;
    vIdle.setAttribute("aria-hidden", "true");

    const vTalk = document.createElement("video");
    vTalk.className = "avatar-video";
    vTalk.width = 1920;
    vTalk.height = 1080;
    vTalk.muted = true;
    vTalk.loop = true;
    vTalk.playsInline = true;
    vTalk.hidden = true;
    vTalk.setAttribute("aria-hidden", "true");

    const svgWrap = createSvgFallbackElement();

    container.append(vIdle, vTalk, svgWrap);
    this.videoIdle = vIdle;
    this.videoTalk = vTalk;
    this.svgWrap = svgWrap;
  }

  setUseCustomVideos(enabled: boolean): void {
    this.useVideos = enabled;
    if (!this.svgWrap || !this.videoIdle || !this.videoTalk) return;
    if (enabled) {
      if (!this.videoIdle.src) this.videoIdle.src = "/videos/idle.mp4";
      if (!this.videoTalk.src) this.videoTalk.src = "/videos/talk.mp4";
      this.svgWrap.hidden = true;
      this.videoIdle.hidden = false;
      this.videoIdle.play().catch(() => {});
    } else {
      this.svgWrap.hidden = false;
      this.videoIdle.hidden = true;
      this.videoTalk.hidden = true;
    }
  }

  setState(state: AvatarState, customLabel?: string): void {
    if (!this.container) return;
    this.container.dataset.state = state;
    const label = customLabel || AVATAR_STATE_LABELS[state];
    if (this.onStateChange) {
      this.onStateChange(label, state);
    }

    if (!this.useVideos || !this.videoIdle || !this.videoTalk) return;

    if (state === "speaking") {
      this.videoIdle.hidden = true;
      this.videoTalk.hidden = false;
      this.videoTalk.play().catch(() => {});
    } else {
      this.videoTalk.hidden = true;
      this.videoIdle.hidden = false;
      this.videoIdle.play().catch(() => {});
    }
  }

  dispose(): void {
    if (this.container) {
      this.container.replaceChildren();
    }
  }
}

/**
 * ハイブリッドアバターレンダラー
 * - 標準では 3人の女性アナウンサー（日向 / 朝倉 / 水瀬）の 2.5D アニメーションを描画
 * - static/models/*.vrm 配置時は自動で VRM 3D キャラクターへ切替（遅延ロード）
 * - static/videos/idle.mp4 & talk.mp4 配置時はカスタム動画へ自動切替
 * - ビルトイン 3D モデル（Three.js）や軽量 2D SVG への明示切替にも対応
 */
export class Hybrid3DAvatarRenderer implements AvatarRenderer {
  private container: HTMLElement | null = null;
  private announcerLayer: Announcer25DLayer | null = null;
  private threeLayer: HTMLDivElement | null = null;
  private threeScene: ThreeAvatarScene | null = null;
  private videoIdle: HTMLVideoElement | null = null;
  private videoTalk: HTMLVideoElement | null = null;
  private svgWrap: HTMLDivElement | null = null;

  private readonly onStateChange?: (label: string, state: AvatarState) => void;
  private readonly onModeChange?: (activeMode: ActiveAvatarMode) => void;

  private state: AvatarState = "idle";
  private preferredMode: AvatarRenderMode = "auto";
  private activeMode: ActiveAvatarMode = "announcer-25d";
  private announcerPreset: AnnouncerPresetId = "hinata";
  private useVideos = false;
  private vrmModelUrl: string | null = null;
  private vrmLoadFailedUrl: string | null = null;
  private webglAvailable = true;
  private stageActive = true;
  private modeApplyToken = 0;

  private lastAudioCtx: AudioContext | null = null;
  private lastSourceNode: AudioNode | null = null;

  constructor(
    onStateChange?: (label: string, state: AvatarState) => void,
    onModeChange?: (activeMode: ActiveAvatarMode) => void,
  ) {
    this.onStateChange = onStateChange;
    this.onModeChange = onModeChange;
  }

  async mount(container: HTMLElement): Promise<void> {
    this.disposeLayersOnly();
    this.container = container;
    container.replaceChildren();
    container.dataset.state = this.state;

    const announcerLayer = new Announcer25DLayer();
    announcerLayer.setPreset(this.announcerPreset);
    announcerLayer.setState(this.state);

    const threeLayer = document.createElement("div");
    threeLayer.className = "avatar-3d-layer";
    threeLayer.hidden = true;
    const glow = document.createElement("div");
    glow.className = "avatar-3d-ambient";
    threeLayer.appendChild(glow);

    const vIdle = document.createElement("video");
    vIdle.className = "avatar-video";
    vIdle.width = 1920;
    vIdle.height = 1080;
    vIdle.muted = true;
    vIdle.loop = true;
    vIdle.playsInline = true;
    vIdle.hidden = true;
    vIdle.setAttribute("aria-hidden", "true");

    const vTalk = document.createElement("video");
    vTalk.className = "avatar-video";
    vTalk.width = 1920;
    vTalk.height = 1080;
    vTalk.muted = true;
    vTalk.loop = true;
    vTalk.playsInline = true;
    vTalk.hidden = true;
    vTalk.setAttribute("aria-hidden", "true");

    const svgWrap = createSvgFallbackElement();
    svgWrap.hidden = true;

    container.append(announcerLayer.element, threeLayer, vIdle, vTalk, svgWrap);
    this.announcerLayer = announcerLayer;
    this.threeLayer = threeLayer;
    this.videoIdle = vIdle;
    this.videoTalk = vTalk;
    this.svgWrap = svgWrap;

    await this.applyResolvedMode();
  }

  setUseCustomVideos(enabled: boolean): void {
    this.useVideos = enabled;
    void this.applyResolvedMode();
  }

  setVrmModelUrl(url: string | null): void {
    if (this.vrmModelUrl !== url) {
      this.vrmLoadFailedUrl = null;
    }
    this.vrmModelUrl = url;
    void this.applyResolvedMode();
  }

  setPreferredMode(mode: AvatarRenderMode): void {
    this.preferredMode = mode;
    void this.applyResolvedMode();
  }

  setAnnouncerPreset(preset: AnnouncerPresetId): void {
    this.announcerPreset = preset;
    this.announcerLayer?.setPreset(preset);
  }

  setActive(active: boolean): void {
    this.stageActive = active;
    if (this.announcerLayer) {
      this.announcerLayer.setActive(active && this.activeMode === "announcer-25d");
    }
    if (this.threeScene) {
      const shouldRun3D =
        active && (this.activeMode === "3d-builtin" || this.activeMode === "3d-vrm");
      this.threeScene.setActive(shouldRun3D);
    }
  }

  bindAudioSource(audioContext: AudioContext, sourceNode: AudioNode): void {
    this.lastAudioCtx = audioContext;
    this.lastSourceNode = sourceNode;
    this.announcerLayer?.bindAudioSource(audioContext, sourceNode);
    this.threeScene?.bindAudioSource(audioContext, sourceNode);
  }

  setState(state: AvatarState, customLabel?: string): void {
    this.state = state;
    if (this.container) {
      this.container.dataset.state = state;
    }
    this.announcerLayer?.setState(state);
    this.threeScene?.setState(state);

    const label = customLabel || AVATAR_STATE_LABELS[state];
    if (this.onStateChange) {
      this.onStateChange(label, state);
    }

    if (this.activeMode === "video" && this.videoIdle && this.videoTalk) {
      this.syncVideoPlayback();
    }
  }

  private async ensureThreeScene(): Promise<ThreeAvatarScene | null> {
    if (this.threeScene) return this.threeScene;
    if (!this.webglAvailable || !this.threeLayer) return null;

    try {
      const { ThreeAvatarScene: SceneClass } = await import("./ThreeAvatarScene");
      if (!this.threeLayer) return null;
      const scene = new SceneClass(this.threeLayer, () => {
        this.webglAvailable = false;
        void this.applyResolvedMode();
      });
      scene.setState(this.state);
      if (this.lastAudioCtx && this.lastSourceNode) {
        scene.bindAudioSource(this.lastAudioCtx, this.lastSourceNode);
      }
      this.threeScene = scene;
      return scene;
    } catch {
      this.webglAvailable = false;
      this.threeScene = null;
      return null;
    }
  }

  private resolveTargetMode(): ActiveAvatarMode {
    const can3D = this.webglAvailable;
    const hasUsableVrm =
      can3D && Boolean(this.vrmModelUrl) && this.vrmLoadFailedUrl !== this.vrmModelUrl;

    switch (this.preferredMode) {
      case "svg":
        return "svg";
      case "announcer-25d":
        return "announcer-25d";
      case "video":
        if (this.useVideos) return "video";
        return "announcer-25d";
      case "3d-vrm":
        if (hasUsableVrm) return "3d-vrm";
        return "announcer-25d";
      case "3d-builtin":
        if (can3D) return "3d-builtin";
        return "announcer-25d";
      case "auto":
      default:
        if (hasUsableVrm) return "3d-vrm";
        if (this.useVideos) return "video";
        return "announcer-25d";
    }
  }

  private async applyResolvedMode(): Promise<void> {
    if (
      !this.container ||
      !this.announcerLayer ||
      !this.threeLayer ||
      !this.videoIdle ||
      !this.videoTalk ||
      !this.svgWrap
    ) {
      return;
    }

    const token = ++this.modeApplyToken;
    let resolved = this.resolveTargetMode();

    if (resolved === "3d-vrm" && this.vrmModelUrl) {
      const scene = await this.ensureThreeScene();
      if (token !== this.modeApplyToken) return;
      if (scene) {
        try {
          await scene.useVrm(this.vrmModelUrl);
        } catch {
          this.vrmLoadFailedUrl = this.vrmModelUrl;
          resolved = this.resolveTargetMode();
        }
      } else {
        resolved = this.resolveTargetMode();
      }
      if (token !== this.modeApplyToken) return;
    }

    if (resolved === "3d-builtin") {
      const scene = await this.ensureThreeScene();
      if (token !== this.modeApplyToken) return;
      if (scene) {
        scene.useBuiltIn();
      } else {
        resolved = this.resolveTargetMode();
      }
    }

    this.activeMode = resolved;
    this.container.dataset.avatarMode = resolved;

    const show25D = resolved === "announcer-25d";
    const show3D = resolved === "3d-builtin" || resolved === "3d-vrm";
    const showVideo = resolved === "video";
    const showSvg = resolved === "svg";

    this.announcerLayer.element.hidden = !show25D;
    this.threeLayer.hidden = !show3D;
    this.svgWrap.hidden = !showSvg;

    this.announcerLayer.setActive(this.stageActive && show25D);

    if (showVideo) {
      if (!this.videoIdle.src) this.videoIdle.src = "/videos/idle.mp4";
      if (!this.videoTalk.src) this.videoTalk.src = "/videos/talk.mp4";
      this.syncVideoPlayback();
    } else {
      this.videoIdle.pause();
      this.videoTalk.pause();
      this.videoIdle.hidden = true;
      this.videoTalk.hidden = true;
    }

    if (this.threeScene) {
      this.threeScene.setActive(this.stageActive && show3D);
    }

    if (this.onModeChange) {
      this.onModeChange(resolved);
    }
  }

  private syncVideoPlayback(): void {
    if (!this.videoIdle || !this.videoTalk) return;
    if (this.state === "speaking") {
      this.videoIdle.hidden = true;
      this.videoTalk.hidden = false;
      this.videoTalk.play().catch(() => {});
    } else {
      this.videoTalk.hidden = true;
      this.videoIdle.hidden = false;
      this.videoIdle.play().catch(() => {});
    }
  }

  private disposeLayersOnly(): void {
    if (this.announcerLayer) {
      this.announcerLayer.dispose();
      this.announcerLayer = null;
    }
    if (this.threeScene) {
      this.threeScene.dispose();
      this.threeScene = null;
    }
  }

  dispose(): void {
    this.modeApplyToken += 1;
    this.disposeLayersOnly();
    if (this.container) {
      this.container.replaceChildren();
    }
    this.container = null;
    this.threeLayer = null;
    this.videoIdle = null;
    this.videoTalk = null;
    this.svgWrap = null;
  }
}
