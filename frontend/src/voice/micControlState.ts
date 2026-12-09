export type MicControlPhase = "idle" | "listening" | "processing" | "speaking" | "completed";
export type MicResponseMode = "name_only" | "name_or_request" | "always";

export interface MicButtonPresentation {
  label: string;
  isListening: boolean;
  disabled: boolean;
  ariaPressed: "true" | "false";
}

export class ContinuousListeningController {
  private sessionActive = false;
  private manualStopped = false;
  private continuousEnabled = true;
  private inFlightVoiceRequest = false;
  private echoGateActive = false;
  private recording = false;
  private completed = false;
  private followUpUntilMs = 0;

  get isSessionActive(): boolean {
    return this.sessionActive;
  }

  get isManualStopped(): boolean {
    return this.manualStopped;
  }

  get isContinuousEnabled(): boolean {
    return this.continuousEnabled;
  }

  get isInFlightVoiceRequest(): boolean {
    return this.inFlightVoiceRequest;
  }

  get isEchoGateActive(): boolean {
    return this.echoGateActive;
  }

  get isRecording(): boolean {
    return this.recording;
  }

  get isCompleted(): boolean {
    return this.completed;
  }

  resetForSession(continuousDefault = true): void {
    this.sessionActive = false;
    this.manualStopped = false;
    this.continuousEnabled = continuousDefault;
    this.inFlightVoiceRequest = false;
    this.echoGateActive = false;
    this.recording = false;
    this.completed = false;
    this.followUpUntilMs = 0;
  }

  beginListeningSession(): void {
    if (this.completed) return;
    this.manualStopped = false;
    this.sessionActive = this.continuousEnabled;
  }

  enableHandsFreeSession(): void {
    if (this.completed || this.manualStopped || !this.continuousEnabled) {
      return;
    }
    this.sessionActive = true;
  }

  requestManualStop(): void {
    this.sessionActive = false;
    this.manualStopped = true;
    this.followUpUntilMs = 0;
  }

  setContinuousEnabled(enabled: boolean): void {
    this.continuousEnabled = enabled;
    if (!enabled) {
      this.sessionActive = false;
    }
  }

  setInFlightVoiceRequest(active: boolean): void {
    this.inFlightVoiceRequest = active;
  }

  setEchoGateActive(active: boolean): void {
    this.echoGateActive = active;
  }

  setRecording(active: boolean): void {
    this.recording = active;
  }

  setCompleted(completed: boolean): void {
    this.completed = completed;
    if (completed) {
      this.sessionActive = false;
      this.followUpUntilMs = 0;
    }
  }

  openFollowUpWindow(nowMs: number, durationMs = 25_000): void {
    if (this.completed) return;
    this.followUpUntilMs = Math.max(this.followUpUntilMs, nowMs + Math.max(0, durationMs));
  }

  isFollowUpWindowActive(nowMs: number): boolean {
    if (this.completed || this.followUpUntilMs <= 0) return false;
    if (nowMs <= this.followUpUntilMs) return true;
    this.followUpUntilMs = 0;
    return false;
  }

  consumeFollowUpWindow(): void {
    this.followUpUntilMs = 0;
  }

  computePhase(): MicControlPhase {
    if (this.completed) return "completed";
    if (this.echoGateActive) return "speaking";
    if (this.inFlightVoiceRequest) return "processing";
    if (this.recording) return "listening";
    return "idle";
  }

  shouldAutoRestart(): boolean {
    return (
      this.sessionActive &&
      !this.manualStopped &&
      this.continuousEnabled &&
      !this.completed &&
      !this.echoGateActive &&
      !this.inFlightVoiceRequest &&
      !this.recording
    );
  }
}

export function getMicButtonPresentation(phase: MicControlPhase): MicButtonPresentation {
  switch (phase) {
    case "listening":
      return {
        label: "⏹ 聴取を停止",
        isListening: true,
        disabled: false,
        ariaPressed: "true",
      };
    case "processing":
      return {
        label: "🧠 音声を認識中...",
        isListening: false,
        disabled: true,
        ariaPressed: "false",
      };
    case "speaking":
      return {
        label: "🔊 AIが発話中...",
        isListening: false,
        disabled: true,
        ariaPressed: "false",
      };
    case "completed":
      return {
        label: "🎙️ 会議の聴取を開始",
        isListening: false,
        disabled: true,
        ariaPressed: "false",
      };
    case "idle":
    default:
      return {
        label: "🎙️ 会議の聴取を開始",
        isListening: false,
        disabled: false,
        ariaPressed: "false",
      };
  }
}

export function buildVoiceIdleHint(
  surname: string,
  responseMode: MicResponseMode,
  continuous: boolean,
): string {
  if (responseMode === "always") {
    return "下の「会議の聴取を開始」を押すと、話しかけた内容へ声で返事します（話し終えると自動送信）";
  }
  if (continuous) {
    return `下の「会議の聴取を開始」をONにすると、通常会話は自動で議事ボードへ記録し、「${surname}さん、〜」と呼びかけると音声回答します`;
  }
  return `下の「会議の聴取を開始」を押して話すと記録し、「${surname}さん、〜」と呼びかけると音声回答します（1回ごとに停止）`;
}

export function buildVoiceListeningHint(
  surname: string,
  responseMode: MicResponseMode,
): string {
  if (responseMode === "always") {
    return "🎙️ 聴取中... 話しかけてください（話し終えると自動でAIが回答します）";
  }
  return `🎙️ 聴取中... 通常会話は自動記録／「${surname}さん」と呼びかけると回答します`;
}

export function buildVoiceFollowUpHint(): string {
  return "🎙️ 返答待ち中...（「5分延長して」「次の議題へ」など、名前を呼ばずにそのままお答えください）";
}
