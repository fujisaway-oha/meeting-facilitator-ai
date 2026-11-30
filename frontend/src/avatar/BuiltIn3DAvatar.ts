import * as THREE from "three";
import type { AvatarState } from "./AvatarRenderer";
import type { LipSyncFrame } from "./AudioLipSyncAnalyzer";

interface StatePalette {
  accentHex: number;
  emissiveIntensity: number;
}

const STATE_PALETTES: Record<AvatarState, StatePalette> = {
  idle: { accentHex: 0xf97316, emissiveIntensity: 0.35 },
  listening: { accentHex: 0xf43f5e, emissiveIntensity: 0.45 },
  thinking: { accentHex: 0xeab308, emissiveIntensity: 0.5 },
  speaking: { accentHex: 0x0d9488, emissiveIntensity: 0.5 },
};

function createIrisTexture(): THREE.CanvasTexture {
  const size = 256;
  const canvas = document.createElement("canvas");
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext("2d");

  if (ctx) {
    const cx = size / 2;
    const cy = size / 2;

    ctx.fillStyle = "#f8fafc";
    ctx.fillRect(0, 0, size, size);

    // 虹彩グラデーション（明るく親しみやすいティール〜オーシャンブルー）
    const irisGrad = ctx.createRadialGradient(cx, cy, size * 0.08, cx, cy, size * 0.45);
    irisGrad.addColorStop(0, "#14b8a6");
    irisGrad.addColorStop(0.48, "#0284c7");
    irisGrad.addColorStop(0.86, "#0f172a");
    irisGrad.addColorStop(1, "#020617");
    ctx.beginPath();
    ctx.arc(cx, cy, size * 0.46, 0, Math.PI * 2);
    ctx.fillStyle = irisGrad;
    ctx.fill();

    // 放射状の虹彩繊維ハイライト
    ctx.save();
    ctx.translate(cx, cy);
    for (let i = 0; i < 36; i += 1) {
      ctx.rotate((Math.PI * 2) / 36);
      ctx.strokeStyle = i % 2 === 0 ? "rgba(125, 211, 252, 0.25)" : "rgba(56, 189, 248, 0.14)";
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.moveTo(size * 0.14, 0);
      ctx.lineTo(size * 0.41, 0);
      ctx.stroke();
    }
    ctx.restore();

    // 瞳孔
    ctx.beginPath();
    ctx.arc(cx, cy, size * 0.19, 0, Math.PI * 2);
    ctx.fillStyle = "#020617";
    ctx.fill();

    // キャッチライト（大小2つ）
    ctx.beginPath();
    ctx.arc(cx - size * 0.11, cy - size * 0.12, size * 0.075, 0, Math.PI * 2);
    ctx.fillStyle = "rgba(255, 255, 255, 0.94)";
    ctx.fill();

    ctx.beginPath();
    ctx.arc(cx + size * 0.11, cy + size * 0.1, size * 0.032, 0, Math.PI * 2);
    ctx.fillStyle = "rgba(224, 242, 254, 0.72)";
    ctx.fill();
  }

  const texture = new THREE.CanvasTexture(canvas);
  texture.colorSpace = THREE.SRGBColorSpace;
  return texture;
}

function createParticleTexture(): THREE.CanvasTexture {
  const size = 64;
  const canvas = document.createElement("canvas");
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext("2d");

  if (ctx) {
    const grad = ctx.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
    grad.addColorStop(0, "rgba(255, 214, 153, 0.95)");
    grad.addColorStop(0.42, "rgba(251, 146, 60, 0.45)");
    grad.addColorStop(1, "rgba(251, 146, 60, 0)");
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, size, size);
  }

  const texture = new THREE.CanvasTexture(canvas);
  texture.colorSpace = THREE.SRGBColorSpace;
  return texture;
}

/**
 * 3D空間に配置するスタイライズド・ビジネスアバター（ビルトイン標準モデル）
 * - PBR マテリアルと柔らかな立体造形で親しみやすいバストアップを演出
 * - 状態別アニメーション（idle / listening / thinking / speaking）と音声連動リップシンク対応
 */
export class BuiltIn3DAvatar {
  readonly root = new THREE.Group();

  private readonly characterPivot = new THREE.Group();
  private readonly torsoGroup = new THREE.Group();
  private readonly headPivot = new THREE.Group();
  private readonly leftEyeGroup = new THREE.Group();
  private readonly rightEyeGroup = new THREE.Group();
  private readonly leftPupil: THREE.Mesh;
  private readonly rightPupil: THREE.Mesh;
  private readonly leftEyelid: THREE.Mesh;
  private readonly rightEyelid: THREE.Mesh;
  private readonly leftBrow: THREE.Mesh;
  private readonly rightBrow: THREE.Mesh;
  private readonly mouthCavity: THREE.Mesh;
  private readonly mouthLip: THREE.Mesh;

  private readonly accentMaterial: THREE.MeshStandardMaterial;
  private readonly haloMaterials: THREE.MeshStandardMaterial[] = [];
  private readonly haloRings: THREE.Mesh[] = [];
  private readonly particlePoints: THREE.Points;
  private readonly particleMaterial: THREE.PointsMaterial;
  private readonly particleBasePositions: Float32Array;
  private readonly particleSpeeds: Float32Array;
  private readonly disposableTextures: THREE.Texture[] = [];

  private elapsed = 0;
  private blinkTimer = 2.8;
  private blinkProgress = -1;
  private currentAccentColor = new THREE.Color(STATE_PALETTES.idle.accentHex);
  private targetAccentColor = new THREE.Color(STATE_PALETTES.idle.accentHex);

  constructor() {
    const irisTexture = createIrisTexture();
    const particleTexture = createParticleTexture();
    this.disposableTextures.push(irisTexture, particleTexture);

    this.accentMaterial = new THREE.MeshStandardMaterial({
      color: 0xf97316,
      emissive: 0xf97316,
      emissiveIntensity: 0.35,
      roughness: 0.28,
      metalness: 0.25,
    });

    const skinMaterial = new THREE.MeshPhysicalMaterial({
      color: 0xfde6d2,
      roughness: 0.54,
      metalness: 0.02,
      clearcoat: 0.06,
      clearcoatRoughness: 0.65,
    });

    const earShadowMaterial = new THREE.MeshStandardMaterial({
      color: 0xf5ceb0,
      roughness: 0.62,
      metalness: 0.02,
    });

    const blushMaterial = new THREE.MeshBasicMaterial({
      color: 0xfda4af,
      transparent: true,
      opacity: 0.38,
      depthWrite: false,
    });

    const hairMaterial = new THREE.MeshStandardMaterial({
      color: 0x3b2f2f,
      roughness: 0.44,
      metalness: 0.1,
    });

    const jacketMaterial = new THREE.MeshStandardMaterial({
      color: 0x335c81,
      roughness: 0.64,
      metalness: 0.06,
    });

    const lapelMaterial = new THREE.MeshStandardMaterial({
      color: 0x3f6e96,
      roughness: 0.55,
      metalness: 0.08,
    });

    const shirtMaterial = new THREE.MeshStandardMaterial({
      color: 0xfffdf9,
      roughness: 0.7,
      metalness: 0.02,
    });

    const eyeScleraMaterial = new THREE.MeshPhysicalMaterial({
      color: 0xffffff,
      roughness: 0.18,
      clearcoat: 0.5,
    });

    const irisMaterial = new THREE.MeshStandardMaterial({
      map: irisTexture,
      roughness: 0.15,
      metalness: 0.05,
    });

    const eyelidMaterial = new THREE.MeshStandardMaterial({
      color: 0xf5ceb0,
      roughness: 0.58,
    });

    const browMaterial = new THREE.MeshStandardMaterial({
      color: 0x4a3b37,
      roughness: 0.52,
    });

    const mouthInnerMaterial = new THREE.MeshStandardMaterial({
      color: 0x881337,
      roughness: 0.5,
    });

    const lipMaterial = new THREE.MeshStandardMaterial({
      color: 0xd94668,
      roughness: 0.38,
      metalness: 0.04,
    });

    const headsetShellMaterial = new THREE.MeshStandardMaterial({
      color: 0xe2e8f0,
      roughness: 0.25,
      metalness: 0.45,
    });

    // --- 1. 背面オービタルハロー（明るいスタジオ風の軽やかなリング） ---
    const ringConfigs = [
      { radius: 0.39, tube: 0.0045, tiltX: 0.18, tiltY: -0.22, opacity: 0.28, z: -0.28 },
      { radius: 0.47, tube: 0.0032, tiltX: -0.24, tiltY: 0.28, opacity: 0.2, z: -0.36 },
      { radius: 0.56, tube: 0.0022, tiltX: 0.08, tiltY: 0.12, opacity: 0.14, z: -0.44 },
    ];
    for (const cfg of ringConfigs) {
      const mat = new THREE.MeshStandardMaterial({
        color: STATE_PALETTES.idle.accentHex,
        emissive: STATE_PALETTES.idle.accentHex,
        emissiveIntensity: 0.35,
        transparent: true,
        opacity: cfg.opacity,
        roughness: 0.3,
        metalness: 0.15,
      });
      const ring = new THREE.Mesh(new THREE.TorusGeometry(cfg.radius, cfg.tube, 14, 96), mat);
      ring.position.set(0, 1.38, cfg.z);
      ring.rotation.set(cfg.tiltX, cfg.tiltY, 0);
      this.haloMaterials.push(mat);
      this.haloRings.push(ring);
      this.root.add(ring);
    }

    // --- 2. 浮遊アンビエントパーティクル ---
    const particleCount = 46;
    const posArray = new Float32Array(particleCount * 3);
    this.particleBasePositions = new Float32Array(particleCount * 3);
    this.particleSpeeds = new Float32Array(particleCount);
    for (let i = 0; i < particleCount; i += 1) {
      const angle = (i / particleCount) * Math.PI * 2 + (i % 5) * 0.4;
      const dist = 0.28 + ((i * 37) % 100) * 0.0048;
      const x = Math.cos(angle) * dist * 1.35;
      const y = 0.96 + ((i * 53) % 100) * 0.0086;
      const z = -0.18 - ((i * 29) % 100) * 0.0045;
      posArray[i * 3] = x;
      posArray[i * 3 + 1] = y;
      posArray[i * 3 + 2] = z;
      this.particleBasePositions[i * 3] = x;
      this.particleBasePositions[i * 3 + 1] = y;
      this.particleBasePositions[i * 3 + 2] = z;
      this.particleSpeeds[i] = 0.35 + ((i * 17) % 10) * 0.06;
    }
    const particleGeo = new THREE.BufferGeometry();
    particleGeo.setAttribute("position", new THREE.BufferAttribute(posArray, 3));
    this.particleMaterial = new THREE.PointsMaterial({
      size: 0.032,
      map: particleTexture,
      color: 0xfb923c,
      transparent: true,
      opacity: 0.55,
      blending: THREE.NormalBlending,
      depthWrite: false,
    });
    this.particlePoints = new THREE.Points(particleGeo, this.particleMaterial);
    this.root.add(this.particlePoints);

    // --- 3. 胴体・ジャケット（16:9 バストアップ構図） ---
    this.characterPivot.position.set(0, 0, 0);
    this.root.add(this.characterPivot);

    this.torsoGroup.position.set(0, 1.13, 0);
    this.characterPivot.add(this.torsoGroup);

    // ジャケット本体（肩から胸にかけて滑らかに絞ったシルエット）
    const torsoGeo = new THREE.CylinderGeometry(0.155, 0.195, 0.34, 40, 8);
    torsoGeo.scale(1.18, 1, 0.68);
    const torsoMesh = new THREE.Mesh(torsoGeo, jacketMaterial);
    torsoMesh.position.set(0, -0.02, 0);
    this.torsoGroup.add(torsoMesh);

    // 丸みを帯びた肩の造形
    const shoulderGeo = new THREE.SphereGeometry(0.095, 24, 20);
    shoulderGeo.scale(1.28, 0.88, 0.82);
    const leftShoulder = new THREE.Mesh(shoulderGeo, jacketMaterial);
    leftShoulder.position.set(-0.165, 0.105, -0.005);
    leftShoulder.rotation.z = 0.24;
    const rightShoulder = new THREE.Mesh(shoulderGeo, jacketMaterial);
    rightShoulder.position.set(0.165, 0.105, -0.005);
    rightShoulder.rotation.z = -0.24;
    this.torsoGroup.add(leftShoulder, rightShoulder);

    // 襟元の白いシャツ（Vゾーン）
    const shirtGeo = new THREE.ConeGeometry(0.088, 0.21, 24);
    shirtGeo.rotateX(Math.PI);
    shirtGeo.scale(0.85, 1, 0.42);
    const shirtMesh = new THREE.Mesh(shirtGeo, shirtMaterial);
    shirtMesh.position.set(0, 0.085, 0.088);
    this.torsoGroup.add(shirtMesh);

    // ジャケットのラペル（左右）
    const lapelGeo = new THREE.BoxGeometry(0.036, 0.17, 0.018);
    const leftLapel = new THREE.Mesh(lapelGeo, lapelMaterial);
    leftLapel.position.set(-0.044, 0.082, 0.108);
    leftLapel.rotation.set(0.14, 0.18, 0.28);
    const rightLapel = new THREE.Mesh(lapelGeo, lapelMaterial);
    rightLapel.position.set(0.044, 0.082, 0.108);
    rightLapel.rotation.set(0.14, -0.18, -0.28);
    this.torsoGroup.add(leftLapel, rightLapel);

    // ネクタイ・アクセンチュア（状態発光）
    const tieKnot = new THREE.Mesh(new THREE.OctahedronGeometry(0.017, 1), this.accentMaterial);
    tieKnot.scale.set(0.95, 0.85, 0.55);
    tieKnot.position.set(0, 0.135, 0.114);
    const tieBladeGeo = new THREE.ConeGeometry(0.018, 0.125, 4);
    tieBladeGeo.rotateX(Math.PI);
    tieBladeGeo.scale(1, 1, 0.25);
    const tieBlade = new THREE.Mesh(tieBladeGeo, this.accentMaterial);
    tieBlade.position.set(0, 0.068, 0.113);
    this.torsoGroup.add(tieKnot, tieBlade);

    // 左胸ラペルピン（AIインジケータ）
    const pinMesh = new THREE.Mesh(new THREE.TorusGeometry(0.011, 0.0032, 10, 24), this.accentMaterial);
    pinMesh.position.set(-0.085, 0.086, 0.118);
    pinMesh.rotation.y = -0.22;
    this.torsoGroup.add(pinMesh);

    // 首
    const neckMesh = new THREE.Mesh(new THREE.CylinderGeometry(0.041, 0.048, 0.11, 24), earShadowMaterial);
    neckMesh.position.set(0, 0.195, 0.005);
    this.torsoGroup.add(neckMesh);

    // --- 4. 頭部・表情 ---
    this.headPivot.position.set(0, 0.285, 0.012);
    this.torsoGroup.add(this.headPivot);

    // 顎ラインをわずかに細く整えたスタイライズド頭部
    const headGeo = new THREE.SphereGeometry(0.118, 44, 36);
    const posAttr = headGeo.attributes.position;
    for (let i = 0; i < posAttr.count; i += 1) {
      const vx = posAttr.getX(i);
      const vy = posAttr.getY(i);
      const vz = posAttr.getZ(i);
      const chinTaper = vy < 0 ? 1 + vy * 1.45 : 1 - vy * 0.25;
      const forwardCurve = vz > 0 && vy < -0.02 ? 1.04 : 1;
      posAttr.setXYZ(i, vx * 0.94 * chinTaper, vy * 1.09, vz * 0.96 * forwardCurve);
    }
    headGeo.computeVertexNormals();
    const headMesh = new THREE.Mesh(headGeo, skinMaterial);
    headMesh.position.set(0, 0.062, 0);
    this.headPivot.add(headMesh);

    // 左右の耳
    const earGeo = new THREE.SphereGeometry(0.023, 18, 16);
    earGeo.scale(0.55, 1.05, 0.72);
    const leftEar = new THREE.Mesh(earGeo, earShadowMaterial);
    leftEar.position.set(-0.108, 0.058, -0.004);
    const rightEar = new THREE.Mesh(earGeo, earShadowMaterial);
    rightEar.position.set(0.108, 0.058, -0.004);
    this.headPivot.add(leftEar, rightEar);

    // スマート・インカム（右耳に装着・発光LEDリング付き）
    const earpieceBody = new THREE.Mesh(
      new THREE.CylinderGeometry(0.015, 0.015, 0.014, 20),
      headsetShellMaterial,
    );
    earpieceBody.rotation.z = Math.PI / 2;
    earpieceBody.position.set(0.119, 0.058, -0.002);
    const earpieceLed = new THREE.Mesh(
      new THREE.TorusGeometry(0.011, 0.0024, 8, 24),
      this.accentMaterial,
    );
    earpieceLed.rotation.y = Math.PI / 2;
    earpieceLed.position.set(0.126, 0.058, -0.002);
    const micBoom = new THREE.Mesh(
      new THREE.CapsuleGeometry(0.0028, 0.048, 4, 8),
      headsetShellMaterial,
    );
    micBoom.position.set(0.112, 0.036, 0.026);
    micBoom.rotation.set(1.15, 0, 0.35);
    this.headPivot.add(earpieceBody, earpieceLed, micBoom);

    // 髪型（立体クラウン＋前髪＋サイドヘア）
    const hairCrownGeo = new THREE.SphereGeometry(0.126, 36, 28, 0, Math.PI * 2, 0, Math.PI * 0.62);
    hairCrownGeo.scale(0.98, 1.08, 1.04);
    const hairCrown = new THREE.Mesh(hairCrownGeo, hairMaterial);
    hairCrown.position.set(0, 0.072, -0.012);
    hairCrown.rotation.x = -0.22;
    this.headPivot.add(hairCrown);

    const hairBackGeo = new THREE.SphereGeometry(0.124, 32, 24, Math.PI * 0.65, Math.PI * 1.7, 0.25, Math.PI * 0.68);
    const hairBack = new THREE.Mesh(hairBackGeo, hairMaterial);
    hairBack.position.set(0, 0.055, -0.022);
    hairBack.rotation.y = Math.PI;
    this.headPivot.add(hairBack);

    // 前髪の房（柔らかい左右アシンメトリック流れ）
    const bangConfigs = [
      { x: -0.048, y: 0.145, z: 0.075, rx: 0.42, ry: 0.22, rz: 0.35, sx: 0.055, sy: 0.034, sz: 0.032 },
      { x: 0.008, y: 0.152, z: 0.082, rx: 0.46, ry: -0.08, rz: -0.18, sx: 0.062, sy: 0.032, sz: 0.034 },
      { x: 0.056, y: 0.138, z: 0.072, rx: 0.38, ry: -0.32, rz: -0.45, sx: 0.048, sy: 0.034, sz: 0.03 },
    ];
    for (const b of bangConfigs) {
      const bang = new THREE.Mesh(new THREE.SphereGeometry(1, 20, 16), hairMaterial);
      bang.scale.set(b.sx, b.sy, b.sz);
      bang.position.set(b.x, b.y, b.z);
      bang.rotation.set(b.rx, b.ry, b.rz);
      this.headPivot.add(bang);
    }

    const sideLockGeo = new THREE.CapsuleGeometry(0.022, 0.078, 6, 14);
    const leftLock = new THREE.Mesh(sideLockGeo, hairMaterial);
    leftLock.position.set(-0.098, 0.085, 0.028);
    leftLock.rotation.set(0.15, 0, 0.16);
    const rightLock = new THREE.Mesh(sideLockGeo, hairMaterial);
    rightLock.position.set(0.098, 0.085, 0.028);
    rightLock.rotation.set(0.15, 0, -0.16);
    this.headPivot.add(leftLock, rightLock);

    // 目（強膜 + テクスチャ虹彩 + まぶた）
    const buildEye = (side: -1 | 1) => {
      const eyeGroup = new THREE.Group();
      eyeGroup.position.set(side * 0.039, 0.068, 0.095);
      eyeGroup.rotation.y = side * 0.16;

      const sclera = new THREE.Mesh(new THREE.SphereGeometry(0.0195, 22, 18), eyeScleraMaterial);
      sclera.scale.set(1.06, 1.12, 0.64);
      eyeGroup.add(sclera);

      const iris = new THREE.Mesh(new THREE.SphereGeometry(0.0128, 22, 18), irisMaterial);
      iris.scale.set(1, 1.06, 0.48);
      iris.position.set(0, 0, 0.0088);
      // テクスチャ正面が +Z になるよう調整
      iris.rotation.y = -Math.PI / 2;
      eyeGroup.add(iris);

      // 上まぶた（瞬き用ドーム）
      const eyelidGeo = new THREE.SphereGeometry(0.0212, 20, 14, 0, Math.PI * 2, 0, Math.PI * 0.56);
      const eyelid = new THREE.Mesh(eyelidGeo, eyelidMaterial);
      eyelid.scale.set(1.08, 1.12, 0.72);
      eyelid.rotation.x = -1.25;
      eyeGroup.add(eyelid);

      this.headPivot.add(eyeGroup);
      return { eyeGroup, iris, eyelid };
    };

    const leftEye = buildEye(-1);
    const rightEye = buildEye(1);
    this.leftEyeGroup = leftEye.eyeGroup;
    this.rightEyeGroup = rightEye.eyeGroup;
    this.leftPupil = leftEye.iris;
    this.rightPupil = rightEye.iris;
    this.leftEyelid = leftEye.eyelid;
    this.rightEyelid = rightEye.eyelid;

    // 眉
    const browGeo = new THREE.CapsuleGeometry(0.0038, 0.027, 4, 12);
    browGeo.rotateZ(Math.PI / 2);
    this.leftBrow = new THREE.Mesh(browGeo, browMaterial);
    this.leftBrow.position.set(-0.04, 0.103, 0.101);
    this.leftBrow.rotation.y = -0.16;
    this.rightBrow = new THREE.Mesh(browGeo, browMaterial);
    this.rightBrow.position.set(0.04, 0.103, 0.101);
    this.rightBrow.rotation.y = 0.16;
    this.headPivot.add(this.leftBrow, this.rightBrow);

    // 鼻（柔らかな立体鼻梁）
    const noseMesh = new THREE.Mesh(new THREE.SphereGeometry(0.0105, 16, 14), earShadowMaterial);
    noseMesh.scale.set(0.85, 1.15, 0.95);
    noseMesh.position.set(0, 0.044, 0.114);
    this.headPivot.add(noseMesh);

    // 頬のチーク
    const cheekGeo = new THREE.CircleGeometry(0.018, 20);
    const leftCheek = new THREE.Mesh(cheekGeo, blushMaterial);
    leftCheek.position.set(-0.058, 0.036, 0.095);
    leftCheek.rotation.y = -0.42;
    const rightCheek = new THREE.Mesh(cheekGeo, blushMaterial);
    rightCheek.position.set(0.058, 0.036, 0.095);
    rightCheek.rotation.y = 0.42;
    this.headPivot.add(leftCheek, rightCheek);

    // 口（口内メッシュ＋リップフレーム）
    this.mouthCavity = new THREE.Mesh(new THREE.SphereGeometry(0.015, 20, 16), mouthInnerMaterial);
    this.mouthCavity.scale.set(1.25, 0.18, 0.42);
    this.mouthCavity.position.set(0, 0.011, 0.104);

    this.mouthLip = new THREE.Mesh(
      new THREE.TorusGeometry(0.017, 0.0032, 10, 28, Math.PI * 0.86),
      lipMaterial,
    );
    this.mouthLip.position.set(0, 0.014, 0.107);
    this.mouthLip.rotation.z = Math.PI + Math.PI * 0.07;

    this.headPivot.add(this.mouthCavity, this.mouthLip);
  }

  getCameraFraming(): { position: THREE.Vector3; target: THREE.Vector3 } {
    return {
      position: new THREE.Vector3(0, 1.41, 1.06),
      target: new THREE.Vector3(0, 1.37, 0),
    };
  }

  update(dt: number, state: AvatarState, lipSync: LipSyncFrame, reducedMotion: boolean): void {
    const safeDt = Math.max(0.001, Math.min(0.05, dt));
    this.elapsed += safeDt;
    const motionScale = reducedMotion ? 0.2 : 1;

    // 1. 状態別のアクセントカラー補間
    const palette = STATE_PALETTES[state];
    this.targetAccentColor.setHex(palette.accentHex);
    this.currentAccentColor.lerp(this.targetAccentColor, 1 - Math.exp(-safeDt * 6));

    this.accentMaterial.color.copy(this.currentAccentColor);
    this.accentMaterial.emissive.copy(this.currentAccentColor);
    this.accentMaterial.emissiveIntensity = THREE.MathUtils.damp(
      this.accentMaterial.emissiveIntensity,
      palette.emissiveIntensity + lipSync.volume * 0.55,
      8,
      safeDt,
    );

    this.particleMaterial.color.copy(this.currentAccentColor);

    // 2. 背面リング＆パーティクル演出
    this.haloRings.forEach((ring, idx) => {
      const mat = this.haloMaterials[idx];
      mat.color.copy(this.currentAccentColor);
      mat.emissive.copy(this.currentAccentColor);

      const speedMul = state === "thinking" ? 2.2 : state === "speaking" ? 1.45 : 0.75;
      ring.rotation.z += safeDt * speedMul * (idx % 2 === 0 ? 0.28 : -0.22) * motionScale;
      const targetScale =
        1 +
        (state === "speaking" ? lipSync.volume * (0.065 - idx * 0.012) : 0) +
        (state === "listening" ? Math.sin(this.elapsed * 3.1 + idx) * 0.025 * motionScale : 0);
      const nextScale = THREE.MathUtils.damp(ring.scale.x, targetScale, 10, safeDt);
      ring.scale.setScalar(nextScale);
    });

    const pAttr = this.particlePoints.geometry.getAttribute("position") as THREE.BufferAttribute;
    for (let i = 0; i < pAttr.count; i += 1) {
      const bx = this.particleBasePositions[i * 3];
      const by = this.particleBasePositions[i * 3 + 1];
      const bz = this.particleBasePositions[i * 3 + 2];
      const sp = this.particleSpeeds[i];
      const driftY = ((this.elapsed * sp * 0.09 * motionScale) % 0.24) - 0.12;
      const swayX = Math.sin(this.elapsed * sp + i) * 0.022 * motionScale;
      pAttr.setXYZ(i, bx + swayX, by + driftY, bz);
    }
    pAttr.needsUpdate = true;

    // 3. 呼吸・姿勢（胴体と頭部）
    const breatheY = Math.sin(this.elapsed * 1.9) * 0.0045 * motionScale;
    this.torsoGroup.position.y = THREE.MathUtils.damp(
      this.torsoGroup.position.y,
      1.13 + breatheY,
      6,
      safeDt,
    );

    let targetHeadRx = Math.sin(this.elapsed * 0.85) * 0.022 * motionScale;
    let targetHeadRy = Math.sin(this.elapsed * 0.55) * 0.032 * motionScale;
    let targetHeadRz = Math.cos(this.elapsed * 0.65) * 0.015 * motionScale;
    let targetTorsoRx = 0;

    if (state === "listening") {
      targetTorsoRx = 0.032 * motionScale;
      targetHeadRx = (0.04 + Math.max(0, Math.sin(this.elapsed * 2.8)) * 0.045) * motionScale;
      targetHeadRy = Math.sin(this.elapsed * 0.7) * 0.03 * motionScale;
    } else if (state === "thinking") {
      targetHeadRx = -0.055 * motionScale;
      targetHeadRy = 0.095 * motionScale;
      targetHeadRz = -0.135 * motionScale;
    } else if (state === "speaking") {
      targetTorsoRx = 0.015 * motionScale;
      targetHeadRx = (Math.sin(this.elapsed * 4.4) * 0.028 - lipSync.volume * 0.045) * motionScale;
      targetHeadRy = Math.sin(this.elapsed * 1.9) * 0.062 * motionScale;
      targetHeadRz = Math.sin(this.elapsed * 2.4) * 0.038 * motionScale;
    }

    this.torsoGroup.rotation.x = THREE.MathUtils.damp(this.torsoGroup.rotation.x, targetTorsoRx, 5, safeDt);
    this.headPivot.rotation.x = THREE.MathUtils.damp(this.headPivot.rotation.x, targetHeadRx, 7, safeDt);
    this.headPivot.rotation.y = THREE.MathUtils.damp(this.headPivot.rotation.y, targetHeadRy, 7, safeDt);
    this.headPivot.rotation.z = THREE.MathUtils.damp(this.headPivot.rotation.z, targetHeadRz, 7, safeDt);

    // 4. 瞬き・視線・眉
    this.blinkTimer -= safeDt;
    if (this.blinkTimer <= 0 && this.blinkProgress < 0) {
      this.blinkProgress = 0;
      this.blinkTimer = 2.6 + Math.random() * 2.8;
    }

    let blinkAmount = 0;
    if (this.blinkProgress >= 0) {
      this.blinkProgress += safeDt * 7.2;
      if (this.blinkProgress >= 1) {
        this.blinkProgress = -1;
      } else {
        blinkAmount = Math.sin(this.blinkProgress * Math.PI);
      }
    }

    const lidRot = THREE.MathUtils.lerp(-1.25, 0.25, blinkAmount);
    this.leftEyelid.rotation.x = lidRot;
    this.rightEyelid.rotation.x = lidRot;

    const gazeX =
      state === "thinking"
        ? 0.0028
        : Math.sin(this.elapsed * 0.45) * 0.0014 * motionScale;
    const gazeY =
      state === "thinking"
        ? 0.0024
        : Math.cos(this.elapsed * 0.35) * 0.0008 * motionScale;
    this.leftPupil.position.x = THREE.MathUtils.damp(this.leftPupil.position.x, gazeX, 8, safeDt);
    this.rightPupil.position.x = THREE.MathUtils.damp(this.rightPupil.position.x, gazeX, 8, safeDt);
    this.leftPupil.position.y = THREE.MathUtils.damp(this.leftPupil.position.y, gazeY, 8, safeDt);
    this.rightPupil.position.y = THREE.MathUtils.damp(this.rightPupil.position.y, gazeY, 8, safeDt);

    // 目のグループの位置で微調整は不要、眉の高さを状態に応じて変更
    const targetLeftBrowY =
      state === "listening" ? 0.107 : state === "thinking" ? 0.101 : 0.103 + lipSync.volume * 0.004;
    const targetRightBrowY =
      state === "listening" ? 0.107 : state === "thinking" ? 0.108 : 0.103 + lipSync.volume * 0.004;
    const targetLeftBrowRz = state === "thinking" ? -0.12 : state === "listening" ? 0.08 : 0.02;
    const targetRightBrowRz = state === "thinking" ? 0.1 : state === "listening" ? -0.08 : -0.02;

    this.leftBrow.position.y = THREE.MathUtils.damp(this.leftBrow.position.y, targetLeftBrowY, 9, safeDt);
    this.rightBrow.position.y = THREE.MathUtils.damp(this.rightBrow.position.y, targetRightBrowY, 9, safeDt);
    this.leftBrow.rotation.z = THREE.MathUtils.damp(this.leftBrow.rotation.z, targetLeftBrowRz, 9, safeDt);
    this.rightBrow.rotation.z = THREE.MathUtils.damp(this.rightBrow.rotation.z, targetRightBrowRz, 9, safeDt);
    // 視線との連動感を高めるため目の縦方向スケールもわずかに変化
    const eyeSquintY = state === "thinking" ? 0.92 : 1;
    this.leftEyeGroup.scale.y = THREE.MathUtils.damp(this.leftEyeGroup.scale.y, eyeSquintY, 8, safeDt);
    this.rightEyeGroup.scale.y = THREE.MathUtils.damp(this.rightEyeGroup.scale.y, eyeSquintY, 8, safeDt);

    // 5. リップシンク・口の形
    if (state === "speaking") {
      const openY = 0.18 + lipSync.volume * 0.85 + lipSync.aa * 0.35;
      const openX = 1.0 + (lipSync.ee + lipSync.ih) * 0.25 - lipSync.ou * 0.28;
      this.mouthCavity.scale.y = THREE.MathUtils.damp(this.mouthCavity.scale.y, openY, 22, safeDt);
      this.mouthCavity.scale.x = THREE.MathUtils.damp(this.mouthCavity.scale.x, Math.max(0.75, openX), 18, safeDt);
      this.mouthLip.scale.y = THREE.MathUtils.damp(
        this.mouthLip.scale.y,
        0.75 + lipSync.volume * 0.72,
        20,
        safeDt,
      );
      this.mouthLip.scale.x = THREE.MathUtils.damp(this.mouthLip.scale.x, Math.max(0.78, openX), 18, safeDt);
    } else {
      const closedY = state === "thinking" ? 0.12 : 0.16;
      const lipWidth = state === "thinking" ? 0.82 : 1.04;
      this.mouthCavity.scale.y = THREE.MathUtils.damp(this.mouthCavity.scale.y, closedY, 12, safeDt);
      this.mouthCavity.scale.x = THREE.MathUtils.damp(this.mouthCavity.scale.x, lipWidth, 12, safeDt);
      this.mouthLip.scale.y = THREE.MathUtils.damp(this.mouthLip.scale.y, 0.72, 12, safeDt);
      this.mouthLip.scale.x = THREE.MathUtils.damp(this.mouthLip.scale.x, lipWidth, 12, safeDt);
    }
  }

  dispose(): void {
    this.root.traverse((obj) => {
      if (obj instanceof THREE.Mesh || obj instanceof THREE.Points) {
        obj.geometry.dispose();
        const mats = Array.isArray(obj.material) ? obj.material : [obj.material];
        for (const m of mats) {
          m.dispose();
        }
      }
    });
    for (const tex of this.disposableTextures) {
      tex.dispose();
    }
  }
}
