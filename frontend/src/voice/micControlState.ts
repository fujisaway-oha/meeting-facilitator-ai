export type MicControlPhase = "idle" | "listening" | "processing" | "speaking" | "completed";
export type MicResponseMode = "name_only" | "name_or_request" | "always";

export interface MicButtonPresentation {
  label: string;
  isListening: boolean;
  disabled: boolean;
  ariaPressed: "true" | "false";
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
