import * as THREE from "three";
import { RoomEnvironment } from "three/examples/jsm/environments/RoomEnvironment.js";
import type { AvatarState } from "./AvatarRenderer";
import { AudioLipSyncAnalyzer } from "./AudioLipSyncAnalyzer";
import { BuiltIn3DAvatar } from "./BuiltIn3DAvatar";
import { VrmAvatarController } from "./VrmAvatarController";

const RIM_COLORS: Record<AvatarState, number> = {
  idle: 0xf59e0b,
  listening: 0xfb7185,
  thinking: 0xf97316,
  speaking: 0x14b8a6,
};

export type ThreeAvatarVariant = "builtin" | "vrm";

export class ThreeAvatarScene {
  private readonly container: HTMLElement;
  private readonly renderer: THREE.WebGLRenderer;
  private readonly scene: THREE.Scene;
  private readonly camera: THREE.PerspectiveCamera;
  private readonly pmremTarget: THREE.WebGLRenderTarget;
  private readonly rimLight: THREE.DirectionalLight;
  private readonly lipSync = new AudioLipSyncAnalyzer();
  private readonly builtIn = new BuiltIn3DAvatar();
  private readonly vrmController = new VrmAvatarController();

  private readonly resizeObserver: ResizeObserver;
  private readonly reducedMotionQuery: MediaQueryList;
  private readonly onContextLostCallback?: () => void;

  private variant: ThreeAvatarVariant = "builtin";
  private state: AvatarState = "idle";
  private active = false;
  private disposed = false;
  private rafId = 0;
  private lastTimestamp = 0;
  private loadedVrmUrl: string | null = null;
  private currentRimColor = new THREE.Color(RIM_COLORS.idle);
  private targetRimColor = new THREE.Color(RIM_COLORS.idle);

  constructor(container: HTMLElement, onContextLost?: () => void) {
    this.container = container;
    this.onContextLostCallback = onContextLost;

    const width = Math.max(container.clientWidth, 640);
    const height = Math.max(container.clientHeight, 360);

    this.renderer = new THREE.WebGLRenderer({
      antialias: true,
      alpha: true,
      powerPreference: "high-performance",
    });
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    this.renderer.setSize(width, height, false);
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
    this.renderer.toneMappingExposure = 1.12;
    this.renderer.outputColorSpace = THREE.SRGBColorSpace;
    this.renderer.domElement.className = "avatar-3d-canvas";
    this.renderer.domElement.setAttribute("aria-hidden", "true");
    container.appendChild(this.renderer.domElement);

    this.scene = new THREE.Scene();

    // オフライン完結の明るい昼光スタジオ環境マップ
    const pmremGenerator = new THREE.PMREMGenerator(this.renderer);
    const roomEnv = new RoomEnvironment();
    this.pmremTarget = pmremGenerator.fromScene(roomEnv, 0.04);
    this.scene.environment = this.pmremTarget.texture;
    this.scene.environmentIntensity = 0.85;
    roomEnv.dispose();
    pmremGenerator.dispose();

    // 明るい3点スタジオライティング（昼光＋温かなバウンス光）
    const hemiLight = new THREE.HemisphereLight(0xfffdf8, 0xf3e4d3, 1.35);
    this.scene.add(hemiLight);

    const keyLight = new THREE.DirectionalLight(0xfff5e4, 1.85);
    keyLight.position.set(1.4, 2.2, 2.0);
    this.scene.add(keyLight);

    const fillLight = new THREE.DirectionalLight(0xe0f2fe, 0.95);
    fillLight.position.set(-1.6, 1.5, 1.3);
    this.scene.add(fillLight);

    this.rimLight = new THREE.DirectionalLight(RIM_COLORS.idle, 1.15);
    this.rimLight.position.set(-1.1, 1.9, -1.6);
    this.scene.add(this.rimLight);

    this.camera = new THREE.PerspectiveCamera(30, width / height, 0.1, 30);
    this.scene.add(this.builtIn.root);
    this.applyBuiltInFraming();

    this.reducedMotionQuery = window.matchMedia("(prefers-reduced-motion: reduce)");

    this.resizeObserver = new ResizeObserver(() => this.handleResize());
    this.resizeObserver.observe(container);

    document.addEventListener("visibilitychange", this.handleVisibilityChange);
    this.renderer.domElement.addEventListener("webglcontextlost", this.handleContextLost);
    this.renderer.domElement.addEventListener("webglcontextrestored", this.handleContextRestored);
  }

  private applyBuiltInFraming(): void {
    const framing = this.builtIn.getCameraFraming();
    this.camera.position.copy(framing.position);
    this.camera.lookAt(framing.target);
  }

  private applyVrmFraming(): void {
    const framing = this.vrmController.getCameraFraming();
    this.camera.position.copy(framing.position);
    this.camera.lookAt(framing.target);
  }

  useBuiltIn(): void {
    this.variant = "builtin";
    this.builtIn.root.visible = true;
    this.vrmController.dispose(this.scene);
    this.loadedVrmUrl = null;
    this.applyBuiltInFraming();
    this.renderOnce();
  }

  async useVrm(url: string): Promise<void> {
    if (this.variant === "vrm" && this.loadedVrmUrl === url) {
      return;
    }
    await this.vrmController.load(url, this.scene);
    if (this.disposed) {
      this.vrmController.dispose(this.scene);
      return;
    }
    this.loadedVrmUrl = url;
    this.variant = "vrm";
    this.builtIn.root.visible = false;
    this.applyVrmFraming();
    this.renderOnce();
  }

  setState(state: AvatarState): void {
    this.state = state;
    this.targetRimColor.setHex(RIM_COLORS[state]);
  }

  bindAudioSource(audioContext: AudioContext, sourceNode: AudioNode): void {
    this.lipSync.bindAudioSource(audioContext, sourceNode);
  }

  setActive(active: boolean): void {
    this.active = active;
    if (active && !document.hidden) {
      this.startLoop();
    } else {
      this.stopLoop();
    }
  }

  private handleResize(): void {
    if (this.disposed) return;
    const width = this.container.clientWidth;
    const height = this.container.clientHeight;
    if (width <= 0 || height <= 0) return;

    this.camera.aspect = width / height;
    this.camera.updateProjectionMatrix();
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    this.renderer.setSize(width, height, false);
    this.renderOnce();
  }

  private handleVisibilityChange = (): void => {
    if (document.hidden) {
      this.stopLoop();
    } else if (this.active && !this.disposed) {
      this.startLoop();
    }
  };

  private handleContextLost = (event: Event): void => {
    event.preventDefault();
    this.stopLoop();
    if (this.onContextLostCallback) {
      this.onContextLostCallback();
    }
  };

  private handleContextRestored = (): void => {
    if (this.active && !this.disposed) {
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

    this.updateScene(dt);
    this.renderer.render(this.scene, this.camera);
    this.rafId = window.requestAnimationFrame(this.tick);
  };

  private renderOnce(): void {
    if (this.disposed) return;
    this.updateScene(0.016);
    this.renderer.render(this.scene, this.camera);
  }

  private updateScene(dt: number): void {
    const reducedMotion = this.reducedMotionQuery.matches;
    const lipFrame = this.lipSync.sample(dt, this.state === "speaking");

    this.currentRimColor.lerp(this.targetRimColor, 1 - Math.exp(-dt * 6));
    this.rimLight.color.copy(this.currentRimColor);
    this.rimLight.intensity = THREE.MathUtils.damp(
      this.rimLight.intensity,
      this.state === "speaking" ? 1.5 + lipFrame.volume * 0.45 : 1.3,
      8,
      dt,
    );

    if (this.variant === "vrm") {
      this.vrmController.update(dt, this.state, lipFrame, this.camera.position, reducedMotion);
    } else {
      this.builtIn.update(dt, this.state, lipFrame, reducedMotion);
    }
  }

  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.stopLoop();
    this.lipSync.unbind();

    this.resizeObserver.disconnect();
    document.removeEventListener("visibilitychange", this.handleVisibilityChange);
    this.renderer.domElement.removeEventListener("webglcontextlost", this.handleContextLost);
    this.renderer.domElement.removeEventListener("webglcontextrestored", this.handleContextRestored);

    this.vrmController.dispose(this.scene);
    this.builtIn.dispose();
    this.pmremTarget.dispose();
    this.renderer.dispose();
    this.renderer.domElement.remove();
  }
}
