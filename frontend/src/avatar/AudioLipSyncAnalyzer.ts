export interface LipSyncFrame {
  volume: number;
  aa: number;
  ih: number;
  ou: number;
  ee: number;
  oh: number;
}

const ZERO_FRAME: LipSyncFrame = {
  volume: 0,
  aa: 0,
  ih: 0,
  ou: 0,
  ee: 0,
  oh: 0,
};

function clamp01(value: number): number {
  return Math.max(0, Math.min(1, value));
}

function lerp(current: number, target: number, alpha: number): number {
  return current + (target - current) * alpha;
}

/**
 * Web Audio API の AnalyserNode からリアルタイムに音量・母音傾向を抽出し、
 * 未接続時（ブラウザ標準音声フォールバック等）は自然な擬似リップシンクを生成する。
 */
export class AudioLipSyncAnalyzer {
  private analyser: AnalyserNode | null = null;
  private boundSource: AudioNode | null = null;
  private freqBuffer: Uint8Array<ArrayBuffer> | null = null;
  private timeBuffer: Uint8Array<ArrayBuffer> | null = null;
  private sampleRate = 48000;
  private proceduralTime = 0;

  private current: LipSyncFrame = { ...ZERO_FRAME };

  bindAudioSource(audioContext: AudioContext, sourceNode: AudioNode): void {
    this.unbind();
    try {
      const analyser = audioContext.createAnalyser();
      analyser.fftSize = 256;
      analyser.smoothingTimeConstant = 0.62;
      sourceNode.connect(analyser);

      this.analyser = analyser;
      this.boundSource = sourceNode;
      this.sampleRate = audioContext.sampleRate || 48000;
      this.freqBuffer = new Uint8Array(new ArrayBuffer(analyser.frequencyBinCount));
      this.timeBuffer = new Uint8Array(new ArrayBuffer(analyser.fftSize));
    } catch {
      this.unbind();
    }
  }

  unbind(): void {
    if (this.boundSource && this.analyser) {
      try {
        this.boundSource.disconnect(this.analyser);
      } catch {
        // already disconnected
      }
    }
    this.analyser = null;
    this.boundSource = null;
    this.freqBuffer = null;
    this.timeBuffer = null;
  }

  hasBoundSource(): boolean {
    return this.analyser !== null;
  }

  sample(dt: number, isSpeaking: boolean): LipSyncFrame {
    const safeDt = Math.max(0.001, Math.min(0.05, dt));
    let target: LipSyncFrame = ZERO_FRAME;

    if (isSpeaking) {
      if (this.analyser && this.freqBuffer && this.timeBuffer) {
        target = this.sampleFromAnalyser();
      } else {
        target = this.sampleProcedural(safeDt);
      }
    } else {
      this.proceduralTime = 0;
    }

    const riseAlpha = 1 - Math.exp(-safeDt * 22);
    const fallAlpha = 1 - Math.exp(-safeDt * 14);

    this.current = {
      volume: lerp(
        this.current.volume,
        target.volume,
        target.volume > this.current.volume ? riseAlpha : fallAlpha,
      ),
      aa: lerp(this.current.aa, target.aa, target.aa > this.current.aa ? riseAlpha : fallAlpha),
      ih: lerp(this.current.ih, target.ih, target.ih > this.current.ih ? riseAlpha : fallAlpha),
      ou: lerp(this.current.ou, target.ou, target.ou > this.current.ou ? riseAlpha : fallAlpha),
      ee: lerp(this.current.ee, target.ee, target.ee > this.current.ee ? riseAlpha : fallAlpha),
      oh: lerp(this.current.oh, target.oh, target.oh > this.current.oh ? riseAlpha : fallAlpha),
    };

    return { ...this.current };
  }

  private sampleFromAnalyser(): LipSyncFrame {
    if (!this.analyser || !this.freqBuffer || !this.timeBuffer) {
      return ZERO_FRAME;
    }

    this.analyser.getByteTimeDomainData(this.timeBuffer);
    this.analyser.getByteFrequencyData(this.freqBuffer);

    let sumSq = 0;
    for (let i = 0; i < this.timeBuffer.length; i += 1) {
      const normalized = (this.timeBuffer[i] - 128) / 128;
      sumSq += normalized * normalized;
    }
    const rms = Math.sqrt(sumSq / this.timeBuffer.length);
    const volume = clamp01((rms - 0.012) * 5.2);

    if (volume <= 0.02) {
      return ZERO_FRAME;
    }

    const nyquist = this.sampleRate / 2;
    const binHz = nyquist / this.freqBuffer.length;
    const bandEnergy = (minHz: number, maxHz: number): number => {
      const start = Math.max(0, Math.floor(minHz / binHz));
      const end = Math.min(this.freqBuffer!.length - 1, Math.ceil(maxHz / binHz));
      if (end < start) return 0;
      let sum = 0;
      for (let i = start; i <= end; i += 1) {
        sum += this.freqBuffer![i];
      }
      return sum / ((end - start + 1) * 255);
    };

    const low = bandEnergy(180, 520);
    const lowMid = bandEnergy(520, 1050);
    const mid = bandEnergy(1050, 1950);
    const high = bandEnergy(1950, 3600);
    const total = Math.max(0.001, low + lowMid + mid + high);

    const aa = clamp01(volume * (0.45 + (lowMid / total) * 1.15));
    const oh = clamp01(volume * (0.25 + (low / total) * 0.95));
    const ou = clamp01(volume * (0.15 + (low / total) * 0.75) * (1 - mid / total));
    const ee = clamp01(volume * (0.2 + (mid / total) * 1.05));
    const ih = clamp01(volume * (0.18 + (high / total) * 1.15));

    return { volume, aa, ih, ou, ee, oh };
  }

  private sampleProcedural(dt: number): LipSyncFrame {
    this.proceduralTime += dt;
    const t = this.proceduralTime;

    // 日本語の音節リズムに近い変調＋息継ぎを合成
    const syllable = Math.max(0, Math.sin(t * 14.5) * 0.55 + Math.sin(t * 9.2 + 1.1) * 0.45);
    const phraseGate = Math.sin(t * 1.8) > -0.78 ? 1 : 0.12;
    const volume = clamp01(syllable * phraseGate * 0.82);

    const vowelPhase = (t * 2.7) % 5;
    const aa = volume * clamp01(1 - Math.abs(vowelPhase - 0.5));
    const ih = volume * clamp01(1 - Math.abs(vowelPhase - 1.5));
    const ou = volume * clamp01(1 - Math.abs(vowelPhase - 2.5));
    const ee = volume * clamp01(1 - Math.abs(vowelPhase - 3.5));
    const oh = volume * clamp01(1 - Math.abs(vowelPhase - 4.5));

    return { volume, aa, ih, ou, ee, oh };
  }
}
