import * as THREE from "three";
import { GLTFLoader } from "three/examples/jsm/loaders/GLTFLoader.js";
import {
  VRM,
  VRMExpressionPresetName,
  VRMHumanBoneName,
  VRMLoaderPlugin,
  VRMUtils,
} from "@pixiv/three-vrm";
import type { AvatarState } from "./AvatarRenderer";
import type { LipSyncFrame } from "./AudioLipSyncAnalyzer";

/**
 * 任意の VRM ファイル（static/models/avatar.vrm 等）を読み込み、
 * 16:9 バストアップ構図・自然な待機腕ポーズ・リップシンク・SpringBone 物理を自動適用する。
 */
export class VrmAvatarController {
  private vrm: VRM | null = null;
  private lookAtTarget = new THREE.Object3D();
  private elapsed = 0;
  private blinkTimer = 3.0;
  private blinkProgress = -1;
  private framingPosition = new THREE.Vector3(0, 1.44, 1.05);
  private framingTarget = new THREE.Vector3(0, 1.4, 0);

  async load(url: string, parentScene: THREE.Scene): Promise<void> {
    this.dispose(parentScene);

    const loader = new GLTFLoader();
    loader.register((parser) => new VRMLoaderPlugin(parser));

    const gltf = await loader.loadAsync(url);
    const vrm = gltf.userData.vrm as VRM | undefined;
    if (!vrm) {
      throw new Error(`Invalid VRM asset: ${url}`);
    }

    VRMUtils.removeUnnecessaryVertices(gltf.scene);
    VRMUtils.combineSkeletons(gltf.scene);
    VRMUtils.rotateVRM0(vrm);

    vrm.scene.traverse((obj) => {
      obj.frustumCulled = false;
    });

    this.applyRelaxedPose(vrm);
    parentScene.add(vrm.scene);
    parentScene.add(this.lookAtTarget);

    if (vrm.lookAt) {
      vrm.lookAt.target = this.lookAtTarget;
    }

    vrm.scene.updateMatrixWorld(true);
    this.computeFraming(vrm);
    this.vrm = vrm;
  }

  getCameraFraming(): { position: THREE.Vector3; target: THREE.Vector3 } {
    return {
      position: this.framingPosition.clone(),
      target: this.framingTarget.clone(),
    };
  }

  private applyRelaxedPose(vrm: VRM): void {
    const h = vrm.humanoid;
    if (!h) return;

    const leftUpper = h.getNormalizedBoneNode(VRMHumanBoneName.LeftUpperArm);
    const rightUpper = h.getNormalizedBoneNode(VRMHumanBoneName.RightUpperArm);
    const leftLower = h.getNormalizedBoneNode(VRMHumanBoneName.LeftLowerArm);
    const rightLower = h.getNormalizedBoneNode(VRMHumanBoneName.RightLowerArm);

    // Tポーズを解除して落ち着いた待機姿勢にする
    if (leftUpper) leftUpper.rotation.z = 1.18;
    if (rightUpper) rightUpper.rotation.z = -1.18;
    if (leftLower) {
      leftLower.rotation.z = 0.18;
      leftLower.rotation.y = 0.22;
    }
    if (rightLower) {
      rightLower.rotation.z = -0.18;
      rightLower.rotation.y = -0.22;
    }
  }

  private computeFraming(vrm: VRM): void {
    const headNode = vrm.humanoid?.getNormalizedBoneNode(VRMHumanBoneName.Head);
    const chestNode =
      vrm.humanoid?.getNormalizedBoneNode(VRMHumanBoneName.UpperChest) ??
      vrm.humanoid?.getNormalizedBoneNode(VRMHumanBoneName.Chest);

    if (headNode) {
      const headPos = new THREE.Vector3();
      headNode.getWorldPosition(headPos);
      const chestPos = new THREE.Vector3(headPos.x, headPos.y - 0.18, headPos.z);
      if (chestNode) {
        chestNode.getWorldPosition(chestPos);
      }
      const centerY = headPos.y * 0.65 + chestPos.y * 0.35;
      this.framingTarget.set(headPos.x, centerY - 0.02, headPos.z);
      this.framingPosition.set(headPos.x, headPos.y + 0.02, headPos.z + 0.98);
      return;
    }

    const box = new THREE.Box3().setFromObject(vrm.scene);
    const size = new THREE.Vector3();
    const center = new THREE.Vector3();
    box.getSize(size);
    box.getCenter(center);
    const focusY = box.min.y + size.y * 0.82;
    this.framingTarget.set(center.x, focusY - size.y * 0.04, center.z);
    this.framingPosition.set(center.x, focusY, center.z + Math.max(0.85, size.y * 0.62));
  }

  update(
    dt: number,
    state: AvatarState,
    lipSync: LipSyncFrame,
    cameraPosition: THREE.Vector3,
    reducedMotion: boolean,
  ): void {
    if (!this.vrm) return;

    const safeDt = Math.max(0.001, Math.min(0.05, dt));
    this.elapsed += safeDt;
    const motionScale = reducedMotion ? 0.2 : 1;

    // 1. 瞬きと表情
    this.blinkTimer -= safeDt;
    if (this.blinkTimer <= 0 && this.blinkProgress < 0) {
      this.blinkProgress = 0;
      this.blinkTimer = 2.8 + Math.random() * 2.6;
    }
    let blinkWeight = 0;
    if (this.blinkProgress >= 0) {
      this.blinkProgress += safeDt * 7.5;
      if (this.blinkProgress >= 1) {
        this.blinkProgress = -1;
      } else {
        blinkWeight = Math.sin(this.blinkProgress * Math.PI);
      }
    }

    const expr = this.vrm.expressionManager;
    if (expr) {
      expr.setValue(VRMExpressionPresetName.Blink, blinkWeight);
      expr.setValue(
        VRMExpressionPresetName.Relaxed,
        state === "idle" || state === "listening" ? 0.22 : 0.05,
      );
      expr.setValue(
        VRMExpressionPresetName.Happy,
        state === "speaking" ? 0.16 : 0,
      );

      if (state === "speaking") {
        expr.setValue(VRMExpressionPresetName.Aa, lipSync.aa);
        expr.setValue(VRMExpressionPresetName.Ih, lipSync.ih * 0.8);
        expr.setValue(VRMExpressionPresetName.Ou, lipSync.ou * 0.85);
        expr.setValue(VRMExpressionPresetName.Ee, lipSync.ee * 0.75);
        expr.setValue(VRMExpressionPresetName.Oh, lipSync.oh * 0.85);
      } else {
        expr.setValue(VRMExpressionPresetName.Aa, 0);
        expr.setValue(VRMExpressionPresetName.Ih, 0);
        expr.setValue(VRMExpressionPresetName.Ou, 0);
        expr.setValue(VRMExpressionPresetName.Ee, 0);
        expr.setValue(VRMExpressionPresetName.Oh, 0);
      }
    }

    // 2. ボーンの自然な揺らぎと状態モーション
    const h = this.vrm.humanoid;
    if (h) {
      const spine = h.getNormalizedBoneNode(VRMHumanBoneName.Spine);
      const neck = h.getNormalizedBoneNode(VRMHumanBoneName.Neck);
      const head = h.getNormalizedBoneNode(VRMHumanBoneName.Head);

      if (spine) {
        const targetSpineX =
          (state === "listening" ? 0.03 : 0) + Math.sin(this.elapsed * 1.8) * 0.012 * motionScale;
        spine.rotation.x = THREE.MathUtils.damp(spine.rotation.x, targetSpineX, 6, safeDt);
      }

      let neckRx = Math.sin(this.elapsed * 0.85) * 0.015 * motionScale;
      let headRy = Math.sin(this.elapsed * 0.55) * 0.03 * motionScale;
      let headRz = Math.cos(this.elapsed * 0.65) * 0.015 * motionScale;

      if (state === "listening") {
        neckRx = Math.max(0, Math.sin(this.elapsed * 2.8)) * 0.045 * motionScale;
      } else if (state === "thinking") {
        neckRx = -0.05 * motionScale;
        headRy = 0.08 * motionScale;
        headRz = -0.11 * motionScale;
      } else if (state === "speaking") {
        neckRx = (Math.sin(this.elapsed * 4.2) * 0.025 - lipSync.volume * 0.03) * motionScale;
        headRy = Math.sin(this.elapsed * 1.8) * 0.05 * motionScale;
        headRz = Math.sin(this.elapsed * 2.2) * 0.03 * motionScale;
      }

      if (neck) {
        neck.rotation.x = THREE.MathUtils.damp(neck.rotation.x, neckRx, 7, safeDt);
      }
      if (head) {
        head.rotation.y = THREE.MathUtils.damp(head.rotation.y, headRy, 7, safeDt);
        head.rotation.z = THREE.MathUtils.damp(head.rotation.z, headRz, 7, safeDt);
      }
    }

    // 3. 視線（思考時は少し斜め上を見る）
    const glanceX = state === "thinking" ? 0.32 : 0;
    const glanceY = state === "thinking" ? 0.25 : 0;
    this.lookAtTarget.position.set(
      cameraPosition.x + glanceX,
      cameraPosition.y + glanceY,
      cameraPosition.z,
    );

    this.vrm.update(safeDt);
  }

  dispose(parentScene?: THREE.Scene): void {
    if (this.vrm) {
      if (parentScene) {
        parentScene.remove(this.vrm.scene);
        parentScene.remove(this.lookAtTarget);
      }
      VRMUtils.deepDispose(this.vrm.scene);
      this.vrm = null;
    }
  }
}
