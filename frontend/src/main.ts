import {
  apiJson,
  type AgendaItem,
  type AgendaItemInput,
  type AgendaState,
  type BoardItem,
  type BoardMap,
  type MeetingSummaryInfo,
  type ProjectInfo,
  type Utterance,
} from "./api/client";
import {
  ACTIVE_AVATAR_MODE_LABELS,
  ANNOUNCER_PRESETS,
  Hybrid3DAvatarRenderer,
  type AnnouncerPresetId,
  type AvatarRenderMode,
  type AvatarState,
} from "./avatar/AvatarRenderer";
import {
  CONTEXTUAL_THINKING_STATUS,
  resolveAvatarStatusBadge,
} from "./avatar/avatarStatusPresentation";
import {
  buildLobbyAgendaTemplate,
  computeLobbyAgendaTotalSummary,
  computeLobbyProjectFormHint,
  resolveSelectedProjectId,
} from "./lobby/lobbyFormState";
import { MeetingSessionGuard } from "./session/MeetingSessionGuard";
import {
  buildModelsConfigWarning,
  normalizeAiExecutionMode,
  resolveAiModeStatus,
  type ModelsConfigStatusInfo,
} from "./session/aiModePresentation";
import {
  buildDeleteBoardItemPath,
  resolveBoardItemDeleteError,
  resolveBoardItemSubmitError,
} from "./session/boardEditConflict";
import { computeMeetingEditUiState } from "./session/meetingEditState";
import {
  buildScribeRecoveryNotice,
  extractSummaryNotice,
  resolveReportNextActions,
  resolveSummarizeHoldError,
  type ScribeStatusInfo,
  type SummaryMetaInfo,
  type SuspectedOmissionItem,
} from "./session/summaryPresentation";
import {
  ContinuousListeningController,
  buildVoiceFollowUpHint,
  buildVoiceIdleHint,
  buildVoiceListeningHint,
  getMicButtonPresentation,
  type MicControlPhase,
} from "./voice/micControlState";
import { VoicePreviewController } from "./voice/voicePreviewController";

const ECHO_TAIL_GUARD_MS = 500;
const FOLLOW_UP_WINDOW_MS = 25_000;
const RECENT_HUD_COUNT = 4;
const AVATAR_MODE_STORAGE_KEY = "meeting_ai_avatar_mode";
const ANNOUNCER_PRESET_STORAGE_KEY = "meeting_ai_announcer_preset";
const RESPONSE_MODE_STORAGE_KEY = "meeting_ai_response_mode";
const VOICE_SPEAKER_STORAGE_KEY = "meeting_ai_voice_speaker_map";
const AI_MODE_STORAGE_KEY = "meeting_ai_mode";

type VoiceResponseMode = "name_only" | "name_or_request" | "always";

interface VoiceOptionInfo {
  speaker_id: number;
  label: string;
  description: string;
}

interface PersonaVoicePresetInfo {
  default_speaker_id: number;
  options: VoiceOptionInfo[];
}

const DEFAULT_PERSONA_VOICE_PRESETS: Record<AnnouncerPresetId, PersonaVoicePresetInfo> = {
  hinata: {
    default_speaker_id: 8,
    options: [
      { speaker_id: 8, label: "春日部つむぎ（ノーマル）", description: "明るく親しみやすい" },
      { speaker_id: 70, label: "満別花丸（元気）", description: "ハキハキ・アクティブ" },
      { speaker_id: 2, label: "四国めたん（ノーマル）", description: "はっきり明瞭" },
    ],
  },
  asakura: {
    default_speaker_id: 20,
    options: [
      { speaker_id: 20, label: "もち子さん（ノーマル）", description: "柔らかく親しみやすい" },
      { speaker_id: 46, label: "小夜/SAYO（ノーマル）", description: "透明感があり自然" },
      { speaker_id: 10, label: "雨晴はう（ノーマル）", description: "明るく爽やか" },
    ],
  },
  minase: {
    default_speaker_id: 14,
    options: [
      { speaker_id: 14, label: "冥鳴ひまり（ノーマル）", description: "落ち着いた知的トーン" },
      { speaker_id: 29, label: "No.7（ノーマル）", description: "クールでスマート" },
      { speaker_id: 23, label: "WhiteCUL（ノーマル）", description: "凛として明瞭" },
    ],
  },
};

let personaVoicePresets: Record<AnnouncerPresetId, PersonaVoicePresetInfo> = {
  hinata: { ...DEFAULT_PERSONA_VOICE_PRESETS.hinata, options: [...DEFAULT_PERSONA_VOICE_PRESETS.hinata.options] },
  asakura: { ...DEFAULT_PERSONA_VOICE_PRESETS.asakura, options: [...DEFAULT_PERSONA_VOICE_PRESETS.asakura.options] },
  minase: { ...DEFAULT_PERSONA_VOICE_PRESETS.minase, options: [...DEFAULT_PERSONA_VOICE_PRESETS.minase.options] },
};

function loadVoiceSpeakerSelections(): Record<AnnouncerPresetId, number> {
  const defaults: Record<AnnouncerPresetId, number> = {
    hinata: personaVoicePresets.hinata.default_speaker_id,
    asakura: personaVoicePresets.asakura.default_speaker_id,
    minase: personaVoicePresets.minase.default_speaker_id,
  };
  try {
    const raw = window.localStorage.getItem(VOICE_SPEAKER_STORAGE_KEY);
    if (!raw) return defaults;
    const parsed = JSON.parse(raw) as Record<string, unknown>;
    for (const id of ["hinata", "asakura", "minase"] as const) {
      const val = Number(parsed[id]);
      if (personaVoicePresets[id].options.some((opt) => opt.speaker_id === val)) {
        defaults[id] = val;
      }
    }
  } catch {
    // ignore invalid localStorage data
  }
  return defaults;
}

let personaVoiceSelections: Record<AnnouncerPresetId, number> = loadVoiceSpeakerSelections();

function saveVoiceSpeakerSelections(): void {
  try {
    window.localStorage.setItem(VOICE_SPEAKER_STORAGE_KEY, JSON.stringify(personaVoiceSelections));
  } catch {
    // ignore storage quota errors
  }
}

function getCurrentVoiceSpeakerId(preset: AnnouncerPresetId = currentAnnouncerPreset): number {
  const cfg = personaVoicePresets[preset];
  const selected = personaVoiceSelections[preset];
  if (cfg.options.some((opt) => opt.speaker_id === selected)) {
    return selected;
  }
  return cfg.default_speaker_id;
}

function syncVoiceSpeakerSelect(): void {
  const select = document.getElementById("voiceSpeakerSelect") as HTMLSelectElement | null;
  if (!select) return;
  const preset = currentAnnouncerPreset;
  const cfg = personaVoicePresets[preset];
  const currentId = getCurrentVoiceSpeakerId(preset);
  personaVoiceSelections[preset] = currentId;

  select.replaceChildren();
  for (const opt of cfg.options) {
    const optionEl = document.createElement("option");
    optionEl.value = String(opt.speaker_id);
    optionEl.textContent = `${opt.label} — ${opt.description}`;
    select.appendChild(optionEl);
  }
  select.value = String(currentId);

  const hintEl = document.getElementById("voiceSpeakerHint");
  if (hintEl) {
    const announcer = getCurrentAnnouncerInfo();
    hintEl.textContent = `${announcer.surname}さん専用の声候補から選択・個別保存できます`;
  }
}

function $<T extends HTMLElement>(id: string): T {
  const node = document.getElementById(id);
  if (!node) throw new Error(`Missing DOM element: #${id}`);
  return node as T;
}

let currentAvatarRenderState: AvatarState = "idle";
let currentAvatarCustomLabel: string | undefined;

function renderAvatarStatePill(state: AvatarState, customLabel?: string): void {
  const pill = document.getElementById("avatarStatePill");
  if (!pill) return;
  const badge = resolveAvatarStatusBadge(state, {
    completed: isCurrentMeetingCompleted(),
    customLabel,
  });
  pill.textContent = badge.label;
  pill.dataset.state = badge.state;
  pill.classList.toggle("is-pulsing", badge.pulsing);
}

const avatar = new Hybrid3DAvatarRenderer(
  (label, state) => {
    currentAvatarRenderState = state;
    currentAvatarCustomLabel = label;
    renderAvatarStatePill(state, label);
    updateHintVisibility(state);
  },
  (activeMode) => {
    const statusEl = document.getElementById("avatarModeStatus");
    if (statusEl) {
      statusEl.textContent = `現在の表示: ${ACTIVE_AVATAR_MODE_LABELS[activeMode]}`;
    }
  },
);

let playbackAudioCtx: AudioContext | null = null;
let activePlaybackAudio: HTMLAudioElement | null = null;
let activePlaybackSource: MediaElementAudioSourceNode | null = null;
let currentAnnouncerPreset: AnnouncerPresetId = "hinata";
let currentResponseMode: VoiceResponseMode = "name_only";

let ollamaConnected = false;
let soundEnabled = true;
let echoGateActive = false;
let avatarMounted = false;
let hasStartedDialogue = false;
let emptyAgendaGreetingStarted = false;
let localVoiceActionInFlight = false;

let lobbyMeetings: MeetingSummaryInfo[] = [];
let pendingLeaveProjectId: string | undefined = undefined;

let currentMeeting: MeetingSummaryInfo | null = null;
let meetingSummarizing = false;
let currentProjectId = "";
let currentMeetingId = "";
let currentUtterances: Utterance[] = [];
let currentBoard: BoardMap = emptyBoard();
let editingBoardItemId: string | null = null;
let editingBoardItemVersion: number | null = null;
let pendingDeleteConflictItem: BoardItem | null = null;
let pendingSummaryDraftId: string | null = null;
let currentAgendaState: AgendaState | null = null;
let serverClockOffsetMs = 0;
let agendaTickTimer = 0;
let autoFacilitateEnabled = true;
const localSentAutoEvents = new Set<string>();
let pendingAutoNotify: { itemId: string; eventType: "warning" | "overtime" } | null = null;
let autoNotifyInFlight = false;
let lobbyAgendaDraft: AgendaItemInput[] = [];

let currentSocket: WebSocket | null = null;
let voiceTalkRecorder: MediaRecorder | null = null;
let whisperWarnedKey = "";
let missingOllamaModelsWarnedKey = "";
let modelsConfigWarnedKey = "";
const meetingSession = new MeetingSessionGuard();
const listeningController = new ContinuousListeningController();
const voicePreviewController = new VoicePreviewController();
let continuousRestartTimer: ReturnType<typeof setTimeout> | null = null;

function isAbortError(err: unknown): boolean {
  return (err as { name?: string } | null)?.name === "AbortError";
}

function scheduleContinuousVoiceRestart(
  sessionToken: number,
  targetMeetingId: string,
  delayMs: number,
): void {
  if (isCurrentMeetingLocked() || !listeningController.shouldAutoRestart()) return;
  meetingSession.clearTimer(continuousRestartTimer);
  continuousRestartTimer = meetingSession.scheduleTimer(
    sessionToken,
    targetMeetingId,
    delayMs,
    () => {
      continuousRestartTimer = null;
      if (!meetingSession.isCurrent(sessionToken, targetMeetingId)) return;
      if (
        listeningController.shouldAutoRestart() &&
        !localVoiceActionInFlight &&
        !voiceTalkRecorder
      ) {
        void startOrStopVoiceConversation(true);
      }
    },
  );
}

interface ConfiguredModelsInfo {
  roles: Record<string, { model: string; available: boolean | null; using_default?: boolean }>;
  missing_models: string[];
  config_status?: ModelsConfigStatusInfo;
}
let lastConfiguredModels: ConfiguredModelsInfo | null = null;
let lastModelsConfigStatus: ModelsConfigStatusInfo | null = null;

function emptyBoard(): BoardMap {
  return {
    decisions: [],
    requests: [],
    waiting_materials: [],
    undecided: [],
  };
}

function getCurrentAnnouncerInfo() {
  return ANNOUNCER_PRESETS.find((p) => p.id === currentAnnouncerPreset) ?? ANNOUNCER_PRESETS[0];
}

function buildDefaultVoiceHint(): string {
  const announcer = getCurrentAnnouncerInfo();
  const continuousCheck = document.getElementById("continuousTalkCheck") as HTMLInputElement | null;
  const continuous = continuousCheck ? continuousCheck.checked : true;
  return buildVoiceIdleHint(announcer.surname, currentResponseMode, continuous);
}

function applyMicButtonPhase(phase: MicControlPhase): void {
  const voiceTalkBtn = document.getElementById("voiceTalkBtn") as HTMLButtonElement | null;
  if (!voiceTalkBtn) return;
  const pres = getMicButtonPresentation(phase);
  voiceTalkBtn.textContent = pres.label;
  voiceTalkBtn.classList.toggle("listening", pres.isListening);
  voiceTalkBtn.disabled = pres.disabled;
  voiceTalkBtn.setAttribute("aria-pressed", pres.ariaPressed);
}

function syncMicButtonUi(): void {
  applyMicButtonPhase(listeningController.computePhase());
  if (isCurrentMeetingLocked()) {
    const voiceTalkBtn = document.getElementById("voiceTalkBtn") as HTMLButtonElement | null;
    if (voiceTalkBtn) {
      voiceTalkBtn.disabled = true;
    }
  }
}

function updateResponseModeHint(): void {
  const announcer = getCurrentAnnouncerInfo();
  const modeHint = document.getElementById("responseModeHint");
  if (modeHint) {
    if (currentResponseMode === "name_only") {
      modeHint.textContent = `「${announcer.surname}さん、〜」など名前で呼びかけた時だけ論点整理・音声回答します`;
    } else if (currentResponseMode === "name_or_request") {
      modeHint.textContent = `「${announcer.surname}さん」呼びかけ、または「論点整理して」等の直接依頼時に音声回答します`;
    } else {
      modeHint.textContent = "すべての発話に対してAIファシリテーターが音声回答します";
    }
  }
  if (!hasStartedDialogue && !isCurrentMeetingCompleted()) {
    const hint = document.getElementById("voiceTalkHint");
    if (hint) {
      hint.textContent = buildDefaultVoiceHint();
    }
  }
}

function isCurrentMeetingCompleted(): boolean {
  return currentMeeting?.status === "completed";
}

function isCurrentMeetingSummarizing(): boolean {
  return !isCurrentMeetingCompleted() && meetingSummarizing;
}

function isCurrentMeetingLocked(): boolean {
  return computeMeetingEditUiState(isCurrentMeetingCompleted(), meetingSummarizing).inputsLocked;
}

function getSelectedAiMode(): string {
  const select = document.getElementById("modeSelect") as HTMLSelectElement | null;
  return normalizeAiExecutionMode(select?.value);
}

function updateAiModeBadges(): void {
  const presentation = resolveAiModeStatus(getSelectedAiMode(), ollamaConnected);
  for (const id of ["ollamaBadge", "lobbyOllamaBadge"]) {
    const el = document.getElementById(id);
    if (el) {
      el.className = presentation.badgeClass;
      el.textContent = presentation.badgeText;
    }
  }
  const hintEl = document.getElementById("aiModeStatusHint");
  if (hintEl) {
    hintEl.textContent = presentation.detailHint;
  }
}

function shouldUseMock(): boolean {
  return resolveAiModeStatus(getSelectedAiMode(), ollamaConnected).useMock;
}

function updateHintVisibility(state?: string): void {
  const hint = document.getElementById("voiceTalkHint");
  if (!hint) return;
  if (isCurrentMeetingCompleted()) {
    hint.hidden = true;
    return;
  }
  if (!hasStartedDialogue) {
    hint.hidden = false;
    return;
  }
  hint.hidden = state === "idle";
}

function restackToasts(): void {
  const container = document.getElementById("toastContainer");
  if (!container) return;
  const items = Array.from(container.querySelectorAll<HTMLElement>(".toast-item"));
  items.forEach((el, idx) => {
    const reverseIndex = items.length - 1 - idx;
    el.style.setProperty("--toast-index", String(reverseIndex));
  });
}

function showToast(
  message: string,
  variant: "info" | "success" | "error" = "info",
  durationMs = 4200,
): void {
  const container = $<HTMLDivElement>("toastContainer");
  const toast = document.createElement("div");
  toast.className = `toast-item toast-${variant}`;
  toast.setAttribute("role", variant === "error" ? "alert" : "status");

  const supportsPopover = "popover" in HTMLElement.prototype;
  if (supportsPopover) {
    toast.setAttribute("popover", "manual");
  }

  const textSpan = document.createElement("span");
  textSpan.textContent = message;

  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "toast-close-btn";
  closeBtn.setAttribute("aria-label", "通知を閉じる");
  closeBtn.textContent = "✕";

  let timerId = 0;
  const dismiss = () => {
    if (timerId) {
      window.clearTimeout(timerId);
      timerId = 0;
    }
    if (supportsPopover && toast.matches(":popover-open")) {
      try {
        (toast as HTMLElement & { hidePopover: () => void }).hidePopover();
      } catch {
        // ignore if already hidden
      }
    }
    toast.remove();
    restackToasts();
  };

  closeBtn.addEventListener("click", dismiss);
  toast.append(textSpan, closeBtn);
  container.appendChild(toast);
  restackToasts();

  if (supportsPopover) {
    try {
      (toast as HTMLElement & { showPopover: () => void }).showPopover();
    } catch {
      toast.classList.add(":popover-open");
    }
  }

  timerId = window.setTimeout(dismiss, durationMs);
}

function installDialogLightDismissFallback(): void {
  if ("closedBy" in HTMLDialogElement.prototype) return;
  document.querySelectorAll<HTMLDialogElement>('dialog[closedby="any"]').forEach((dialog) => {
    dialog.addEventListener("click", (event) => {
      if (event.target !== dialog) return;
      const rect = dialog.getBoundingClientRect();
      const isDialogContent =
        rect.top <= event.clientY &&
        event.clientY <= rect.top + rect.height &&
        rect.left <= event.clientX &&
        event.clientX <= rect.left + rect.width;
      if (isDialogContent) return;
      dialog.close();
    });
  });
}

function setEchoGate(active: boolean): void {
  echoGateActive = active;
  listeningController.setEchoGateActive(active);

  if (active) {
    if (voiceTalkRecorder && voiceTalkRecorder.state === "recording") {
      voiceTalkRecorder.stop();
    }
  }
  syncMicButtonUi();
}

function applyMeetingEditableState(): void {
  const completed = isCurrentMeetingCompleted();
  const summarizing = isCurrentMeetingSummarizing();
  const editState = computeMeetingEditUiState(completed, summarizing);
  const locked = editState.inputsLocked;
  listeningController.setCompleted(completed);
  $<HTMLElement>("completedGuardBanner").hidden = !editState.showCompletedBanner;
  $<HTMLElement>("summarizingGuardBanner").hidden = !editState.showSummarizingBanner;
  $<HTMLElement>("addBoardSummarizingNotice").hidden = !editState.showSummarizingBanner;

  const summarizeBtn = $<HTMLButtonElement>("summarizeBtn");
  summarizeBtn.textContent = editState.summarizeButtonLabel;

  const lockControls: string[] = [
    "voiceTalkBtn",
    "continuousTalkCheck",
    "timeCheckBtn",
    "summarizeBtn",
    "openAddBoardItemBtn",
    "liveAddBoardBtn",
    "submitBoardItemBtn",
    "confirmDeleteBoardConflictBtn",
    "confirmForceSummarizeBtn",
    "agendaStartBtn",
    "agendaPauseBtn",
    "agendaExtendBtn",
    "agendaNextBtn",
    "autoFacilitateCheck",
    "replayGreetingBtn",
  ];

  for (const id of lockControls) {
    const el = document.getElementById(id) as HTMLButtonElement | HTMLInputElement | null;
    if (el) {
      el.disabled = locked || (echoGateActive && id === "voiceTalkBtn");
    }
  }

  if (completed) {
    $<HTMLInputElement>("continuousTalkCheck").checked = false;
  }
  syncMicButtonUi();

  renderAvatarStatePill(currentAvatarRenderState, currentAvatarCustomLabel);
  updateHintVisibility(currentAvatarRenderState);
  renderBoard(currentBoard);
  renderAgendaHud();
  renderAgendaDrawer();
}

function stopActiveFacilitatorPlayback(): void {
  voicePreviewController.cancel();
  if (activePlaybackSource) {
    try {
      activePlaybackSource.disconnect();
    } catch {
      // ignore disconnect errors
    }
    activePlaybackSource = null;
  }
  if (activePlaybackAudio) {
    activePlaybackAudio.onended = null;
    activePlaybackAudio.onerror = null;
    activePlaybackAudio.pause();
    activePlaybackAudio.src = "";
    activePlaybackAudio = null;
  }
}

function setSubtitleText(text: string): void {
  const el = $<HTMLParagraphElement>("subtitleText");
  const trimmed = text.trim();
  el.textContent = trimmed;
  el.hidden = !trimmed;
}

async function playFacilitatorVoice(
  text: string,
  audioUrl: string | null,
  onComplete?: () => void,
  expectedSessionToken?: number,
  expectedMeetingId?: string,
): Promise<void> {
  const token = expectedSessionToken ?? meetingSession.currentToken;
  const targetMeetingId = expectedMeetingId ?? currentMeetingId;
  if (!meetingSession.isCurrent(token, targetMeetingId)) {
    return;
  }

  setSubtitleText(text);
  if (!soundEnabled) {
    avatar.setState("idle");
    if (onComplete) onComplete();
    return;
  }

  stopActiveFacilitatorPlayback();
  setEchoGate(true);
  avatar.setState("speaking");

  let settled = false;
  let safetyTimer: ReturnType<typeof setTimeout> | null = null;
  const releaseGateAfterTail = () => {
    if (settled) return;
    settled = true;
    meetingSession.clearTimer(safetyTimer);
    safetyTimer = null;
    stopActiveFacilitatorPlayback();
    if (!meetingSession.isCurrent(token, targetMeetingId)) {
      return;
    }
    meetingSession.scheduleTimer(token, targetMeetingId, ECHO_TAIL_GUARD_MS, () => {
      if (!meetingSession.isCurrent(token, targetMeetingId)) return;
      setEchoGate(false);
      avatar.setState("idle");
      if (onComplete) onComplete();
    });
  };

  if (audioUrl) {
    try {
      const audioEl = new Audio(audioUrl);
      activePlaybackAudio = audioEl;

      const AudioCtx =
        window.AudioContext ||
        (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
      if (AudioCtx) {
        try {
          if (!playbackAudioCtx) {
            playbackAudioCtx = new AudioCtx();
          }
          if (playbackAudioCtx.state === "suspended") {
            await playbackAudioCtx.resume();
          }
          if (!meetingSession.isCurrent(token, targetMeetingId)) {
            stopActiveFacilitatorPlayback();
            return;
          }
          const sourceNode = playbackAudioCtx.createMediaElementSource(audioEl);
          sourceNode.connect(playbackAudioCtx.destination);
          activePlaybackSource = sourceNode;
          avatar.bindAudioSource?.(playbackAudioCtx, sourceNode);
        } catch {
          // Web Audio API 接続失敗時も音声再生と擬似リップシンクは継続する
        }
      }

      if (!meetingSession.isCurrent(token, targetMeetingId)) {
        stopActiveFacilitatorPlayback();
        return;
      }
      audioEl.onended = releaseGateAfterTail;
      audioEl.onerror = releaseGateAfterTail;
      await audioEl.play();
      return;
    } catch (err) {
      stopActiveFacilitatorPlayback();
      if (!meetingSession.isCurrent(token, targetMeetingId)) {
        return;
      }
      const errName = (err as { name?: string } | null)?.name;
      if (errName === "NotAllowedError") {
        showToast(
          "ブラウザの自動再生制限で音声がブロックされました。設定の「自己紹介を再生」または画面操作後に再生できます。",
          "info",
        );
        releaseGateAfterTail();
        return;
      }
      // VOICEVOX再生失敗時はブラウザ標準音声へフォールバック
    }
  }

  if (!meetingSession.isCurrent(token, targetMeetingId)) {
    return;
  }

  if ("speechSynthesis" in window) {
    window.speechSynthesis.cancel();
    const uttr = new SpeechSynthesisUtterance(text);
    uttr.lang = "ja-JP";
    const fallbackTimeoutMs = Math.max(8000, text.length * 320);
    safetyTimer = meetingSession.scheduleTimer(
      token,
      targetMeetingId,
      fallbackTimeoutMs,
      releaseGateAfterTail,
    );
    const finishSpeech = () => {
      meetingSession.clearTimer(safetyTimer);
      safetyTimer = null;
      releaseGateAfterTail();
    };
    uttr.onend = finishSpeech;
    uttr.onerror = finishSpeech;
    window.speechSynthesis.speak(uttr);
  } else {
    releaseGateAfterTail();
  }
}

function openBoardItemModal(item?: BoardItem): void {
  const editState = computeMeetingEditUiState(
    isCurrentMeetingCompleted(),
    isCurrentMeetingSummarizing(),
  );
  if (editState.submitGuardMessage) {
    showToast(editState.submitGuardMessage, "error");
    return;
  }
  const titleEl = $<HTMLHeadingElement>("addBoardDialogTitle");
  const catSelect = $<HTMLSelectElement>("manualCategory");
  const contentInput = $<HTMLInputElement>("manualContent");
  const submitBtn = $<HTMLButtonElement>("submitBoardItemBtn");
  const conflictNotice = document.getElementById("addBoardConflictNotice");
  if (conflictNotice) {
    conflictNotice.textContent = "";
    conflictNotice.hidden = true;
  }

  if (item) {
    editingBoardItemId = item.id;
    editingBoardItemVersion = typeof item.version === "number" ? item.version : null;
    titleEl.textContent = "議事ボード項目の編集";
    catSelect.value = item.category;
    contentInput.value = item.content;
    submitBtn.textContent = "更新を保存";
  } else {
    editingBoardItemId = null;
    editingBoardItemVersion = null;
    titleEl.textContent = "議事ボードへの手動追加";
    catSelect.value = "decisions";
    contentInput.value = "";
    submitBtn.textContent = "追加する";
  }
  $<HTMLDialogElement>("addBoardDialog").showModal();
  contentInput.focus();
}

function openDeleteBoardConflictModal(
  latestItem: BoardItem,
  attemptedDisplayText: string,
  latestDisplayText: string,
  confirmMessage: string,
): void {
  pendingDeleteConflictItem = latestItem;
  $<HTMLElement>("deleteBoardConflictMessage").textContent = confirmMessage;
  $<HTMLElement>("deleteBoardAttemptedText").textContent = attemptedDisplayText;
  $<HTMLElement>("deleteBoardLatestText").textContent = latestDisplayText;
  $<HTMLButtonElement>("confirmDeleteBoardConflictBtn").disabled = isCurrentMeetingLocked();
  const dlg = $<HTMLDialogElement>("deleteBoardConflictDialog");
  if (!dlg.open) {
    dlg.showModal();
  }
}

async function deleteBoardItem(item: BoardItem): Promise<void> {
  if (!currentMeetingId || isCurrentMeetingLocked()) return;
  const sessionToken = meetingSession.currentToken;
  const targetMeetingId = currentMeetingId;
  try {
    const res = await apiJson<{ board: BoardMap }>(
      buildDeleteBoardItemPath(targetMeetingId, item),
      { method: "DELETE", signal: meetingSession.currentSignal },
    );
    if (!meetingSession.isCurrent(sessionToken, targetMeetingId)) return;
    pendingDeleteConflictItem = null;
    const conflictDlg = document.getElementById(
      "deleteBoardConflictDialog",
    ) as HTMLDialogElement | null;
    if (conflictDlg?.open) {
      conflictDlg.close();
    }
    currentBoard = res.board;
    renderBoard(currentBoard);
    showToast("ボード項目を削除しました。", "info");
  } catch (err) {
    if (!meetingSession.isCurrent(sessionToken, targetMeetingId) || isAbortError(err)) return;
    const resolution = resolveBoardItemDeleteError(err, item);
    if (resolution.refreshedBoard) {
      currentBoard = resolution.refreshedBoard;
      renderBoard(currentBoard);
    }
    if (
      resolution.conflictType === "version_conflict" &&
      resolution.latestItem &&
      resolution.latestDisplayText &&
      resolution.confirmMessage
    ) {
      openDeleteBoardConflictModal(
        resolution.latestItem,
        resolution.attemptedDisplayText,
        resolution.latestDisplayText,
        resolution.confirmMessage,
      );
    } else if (resolution.conflictType === "deleted") {
      pendingDeleteConflictItem = null;
      const conflictDlg = document.getElementById(
        "deleteBoardConflictDialog",
      ) as HTMLDialogElement | null;
      if (conflictDlg?.open) {
        conflictDlg.close();
      }
    }
    showToast(resolution.toastMessage, resolution.toastKind);
  }
}

function renderBoardCard(ulId: string, items: BoardItem[], emptyText: string): void {
  const ul = $<HTMLUListElement>(ulId);
  ul.replaceChildren();
  if (!items || items.length === 0) {
    const li = document.createElement("li");
    li.className = "empty-hint";
    li.textContent = emptyText;
    ul.appendChild(li);
    return;
  }

  const completed = isCurrentMeetingCompleted();
  const summarizing = isCurrentMeetingSummarizing();

  for (const item of items) {
    const li = document.createElement("li");
    li.className = "board-item-row";

    const body = document.createElement("div");
    body.className = "board-item-body";

    if (item.carried_over) {
      const badge = document.createElement("span");
      badge.className = "item-tag";
      badge.textContent = "前回引継";
      body.appendChild(badge);
    }
    body.appendChild(document.createTextNode(item.content));
    li.appendChild(body);

    if (!completed) {
      const actions = document.createElement("div");
      actions.className = "board-item-actions";

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "btn-item-action";
      editBtn.textContent = "✏️";
      editBtn.disabled = summarizing;
      editBtn.setAttribute("aria-label", `${item.content} を編集`);
      editBtn.addEventListener("click", () => openBoardItemModal(item));

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn-item-action btn-item-delete";
      delBtn.textContent = "🗑️";
      delBtn.disabled = summarizing;
      delBtn.setAttribute("aria-label", `${item.content} を削除`);
      delBtn.addEventListener("click", () => deleteBoardItem(item));

      actions.append(editBtn, delBtn);
      li.appendChild(actions);
    }

    ul.appendChild(li);
  }
}

function renderLiveStickyList(
  listId: string,
  items: BoardItem[],
  emptyText: string,
  maxItems = 3,
): void {
  const ul = document.getElementById(listId) as HTMLUListElement | null;
  if (!ul) return;
  ul.replaceChildren();

  if (items.length === 0) {
    const li = document.createElement("li");
    li.className = "live-sticky-empty";
    li.textContent = emptyText;
    ul.appendChild(li);
    return;
  }

  const visible = items.slice(-maxItems).reverse();
  for (const item of visible) {
    const li = document.createElement("li");
    li.className = "live-sticky-item";
    if (item.carried_over) {
      const tag = document.createElement("span");
      tag.className = "live-sticky-tag";
      tag.textContent = "引継";
      li.appendChild(tag);
    }
    const textSpan = document.createElement("span");
    textSpan.textContent = item.content;
    li.appendChild(textSpan);
    ul.appendChild(li);
  }

  if (items.length > maxItems) {
    const more = document.createElement("li");
    more.className = "live-sticky-more";
    more.textContent = `ほか ${items.length - maxItems} 件（全件ボードで確認）`;
    ul.appendChild(more);
  }
}

function renderBoard(board: BoardMap): void {
  renderBoardCard("listDecisions", board.decisions, "まだ決定事項はありません");
  renderBoardCard("listRequests", board.requests, "まだ要望はありません");
  renderBoardCard("listMaterials", board.waiting_materials, "まだ素材待ちはありません");
  renderBoardCard("listUndecided", board.undecided, "まだ未決定事項はありません");

  renderLiveStickyList("liveDecisionsList", board.decisions, "話し合いで決まったことがここに並びます");
  renderLiveStickyList("liveUndecidedList", board.undecided, "検討中のテーマや確認事項がここに並びます");

  const liveDecCount = document.getElementById("liveDecisionsCount");
  if (liveDecCount) liveDecCount.textContent = String(board.decisions.length);
  const liveUndecCount = document.getElementById("liveUndecidedCount");
  if (liveUndecCount) liveUndecCount.textContent = String(board.undecided.length);
  const liveExtra = document.getElementById("liveExtraCounts");
  if (liveExtra) {
    liveExtra.textContent = `要望 ${board.requests.length} ・ 素材待ち ${board.waiting_materials.length}`;
  }
}

function renderUtterances(utterances: Utterance[]): void {
  const recentOl = $<HTMLOListElement>("recentTranscriptList");
  recentOl.replaceChildren();
  const recentSlice = utterances.slice(-RECENT_HUD_COUNT);
  if (recentSlice.length === 0) {
    const li = document.createElement("li");
    li.className = "empty-hint";
    li.textContent = "（まだ会話ログはありません。マイクで話すとここに表示されます）";
    recentOl.appendChild(li);
  } else {
    for (const u of recentSlice) {
      const li = document.createElement("li");
      const icon = u.source === "stt" ? "🎤" : "⌨️";
      li.textContent = `${icon} ${u.speaker}: ${u.text}`;
      recentOl.appendChild(li);
    }
  }

  const fullOl = $<HTMLOListElement>("transcriptList");
  fullOl.replaceChildren();
  if (utterances.length === 0) {
    const li = document.createElement("li");
    li.className = "empty-hint";
    li.textContent = "音声で発言すると、ここに会話の全文ログが記録されます";
    fullOl.appendChild(li);
    return;
  }
  for (const u of utterances) {
    const li = document.createElement("li");
    const srcTag = u.source === "stt" ? "🎤" : "⌨️";
    li.textContent = `${srcTag} [${u.speaker}] ${u.text}`;
    fullOl.appendChild(li);
  }
  fullOl.scrollTop = fullOl.scrollHeight;
}

function appendUtteranceLocal(utterance: Utterance): void {
  if (!currentUtterances.some((u) => u.id === utterance.id)) {
    currentUtterances.push(utterance);
    renderUtterances(currentUtterances);
  }
}

function extractNextActions(markdown: string, board?: BoardMap): string[] {
  const lines = markdown.split(/\r?\n/);
  const actions: string[] = [];
  let inSection = false;
  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (line.startsWith("## ")) {
      inSection = line === "## ネクストアクション";
      continue;
    }
    if (inSection && line.startsWith("- ")) {
      const text = line.slice(2).trim();
      if (text && text !== "なし") {
        actions.push(text);
      }
    }
  }
  if (actions.length > 0) return actions;
  if (board) {
    return [
      ...board.waiting_materials.map((item) => `【素材支給】${item.content}`),
      ...board.undecided.map((item) => `【要確認】${item.content}`),
    ];
  }
  return [];
}

function openReportModal(
  markdown: string,
  nextActions?: string[],
  board?: BoardMap,
  summaryNotice?: string | null,
): void {
  const resolvedActions = resolveReportNextActions(
    nextActions,
    extractNextActions(markdown, board),
  );

  const noticeEl = document.getElementById("reportSummaryNotice");
  if (noticeEl) {
    const trimmedNotice = (summaryNotice || "").trim();
    noticeEl.textContent = trimmedNotice;
    noticeEl.hidden = !trimmedNotice;
  }

  const ul = $<HTMLUListElement>("nextActionsList");
  ul.replaceChildren();
  if (resolvedActions.length === 0) {
    const li = document.createElement("li");
    li.className = "empty-hint";
    li.textContent = "ネクストアクションの登録はありません";
    ul.appendChild(li);
  } else {
    for (const act of resolvedActions) {
      const li = document.createElement("li");
      li.textContent = act;
      ul.appendChild(li);
    }
  }

  const mdOut = $<HTMLTextAreaElement>("markdownOutput");
  mdOut.value = markdown || "（議事録データがありません）";

  const dialog = $<HTMLDialogElement>("reportDialog");
  dialog.showModal();
  mdOut.scrollTop = 0;
  mdOut.setSelectionRange(0, 0);
  window.requestAnimationFrame(() => {
    mdOut.scrollTop = 0;
  });
  $<HTMLButtonElement>("closeReportDialogBtn").focus();
}

function connectMeetingSocket(meetingId: string, sessionToken: number): void {
  if (currentSocket) {
    currentSocket.onmessage = null;
    currentSocket.onclose = null;
    currentSocket.onerror = null;
    currentSocket.close();
    currentSocket = null;
  }
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${window.location.host}/ws/meetings/${meetingId}`);
  ws.onmessage = (ev) => {
    if (ws !== currentSocket || !meetingSession.isCurrent(sessionToken, meetingId)) {
      return;
    }
    try {
      const msg = JSON.parse(ev.data);
      if (msg.event === "utterance.created" && msg.data?.utterance) {
        appendUtteranceLocal(msg.data.utterance as Utterance);
      } else if (msg.event === "board.updated" && msg.data?.board) {
        currentBoard = msg.data.board as BoardMap;
        renderBoard(currentBoard);
      } else if (msg.event === "agenda.updated" && msg.data?.agenda_state) {
        applyAgendaState(msg.data.agenda_state as AgendaState);
      } else if (msg.event === "avatar.state" && msg.data?.state && !echoGateActive) {
        if (localVoiceActionInFlight && msg.data.state === "thinking") {
          return;
        }
        avatar.setState(msg.data.state);
      } else if (msg.event === "facilitator.speak" && msg.data && !localVoiceActionInFlight) {
        if (msg.data.spoken_message) {
          setSubtitleText(String(msg.data.spoken_message));
        }
        if (msg.data.agenda_state) {
          applyAgendaState(msg.data.agenda_state as AgendaState);
        }
      } else if (msg.event === "meeting.summarizing") {
        meetingSummarizing = Boolean(msg.data?.summarizing);
        if (meetingSummarizing) {
          meetingSession.clearTimer(continuousRestartTimer);
          continuousRestartTimer = null;
          if (voiceTalkRecorder && voiceTalkRecorder.state === "recording") {
            try {
              voiceTalkRecorder.stop();
            } catch {
              // ignore stop error when summarizing begins
            }
          }
        }
        applyMeetingEditableState();
      } else if (msg.event === "meeting.completed" && currentMeeting) {
        meetingSummarizing = false;
        currentMeeting.status = "completed";
        if (typeof msg.data?.summary_markdown === "string") {
          currentMeeting.summary_markdown = msg.data.summary_markdown;
        }
        applyMeetingEditableState();
        const wsSummaryNotice = extractSummaryNotice(
          msg.data?.summary_meta as SummaryMetaInfo | undefined,
        );
        const reportDialogEl = document.getElementById("reportDialog") as HTMLDialogElement | null;
        if (wsSummaryNotice && !reportDialogEl?.open) {
          showToast(wsSummaryNotice, "info", 7000);
        }
      } else if (msg.event === "scribe.error" && msg.data?.message) {
        showToast(
          `書記処理エラー（文字起こしは記録済み）: ${String(msg.data.message)}`,
          "error",
          6000,
        );
      }
    } catch {
      // ignore malformed frames
    }
  };
  currentSocket = ws;
}

const ROLE_MODEL_LABELS: ReadonlyArray<{ key: string; label: string }> = [
  { key: "facilitator", label: "司会役" },
  { key: "scribe", label: "書記役" },
  { key: "summarizer", label: "まとめ役" },
];

function renderRoleModelsSummary(): void {
  const container = document.getElementById("roleModelsSummary");
  if (!container) return;

  const overrideModel = ($<HTMLInputElement>("modelInput").value || "").trim();
  container.replaceChildren();

  if (overrideModel) {
    const note = document.createElement("p");
    note.className = "role-models-override-note";
    note.textContent = `単一モデル上書き中: ${overrideModel}（空欄に戻すと models.yaml の役割別設定を使用）`;
    container.appendChild(note);
  }

  const configWarning = buildModelsConfigWarning(lastModelsConfigStatus);
  if (configWarning) {
    const warnBox = document.createElement("div");
    warnBox.className = "role-models-config-warning";
    warnBox.setAttribute("role", "alert");

    const titleEl = document.createElement("p");
    titleEl.className = "role-models-config-warning-title";
    titleEl.textContent = configWarning.title;
    warnBox.appendChild(titleEl);

    if (configWarning.errors.length > 0) {
      const errUl = document.createElement("ul");
      errUl.className = "role-models-config-errors";
      for (const errText of configWarning.errors) {
        const errLi = document.createElement("li");
        errLi.textContent = errText;
        errUl.appendChild(errLi);
      }
      warnBox.appendChild(errUl);
    }
    container.appendChild(warnBox);
  }

  if (!lastConfiguredModels) {
    const loading = document.createElement("span");
    loading.className = "field-hint";
    loading.textContent = "役割別モデル設定を確認中...";
    container.appendChild(loading);
    return;
  }

  const list = document.createElement("ul");
  list.className = "role-models-list";
  for (const { key, label } of ROLE_MODEL_LABELS) {
    const entry = lastConfiguredModels.roles[key];
    if (!entry) continue;
    const li = document.createElement("li");
    li.className = "role-models-row";

    const roleSpan = document.createElement("span");
    roleSpan.className = "role-models-label";
    roleSpan.textContent = label;

    const modelSpan = document.createElement("code");
    modelSpan.className = "role-models-name";
    modelSpan.textContent = entry.using_default ? `${entry.model}（既定）` : entry.model;

    const statusSpan = document.createElement("span");
    if (entry.available === true) {
      statusSpan.className = "role-models-status is-ok";
      statusSpan.textContent = "🟢 準備完了";
    } else if (entry.available === false) {
      statusSpan.className = "role-models-status is-missing";
      statusSpan.textContent = "⚠️ 未取得";
    } else {
      statusSpan.className = "role-models-status is-unknown";
      statusSpan.textContent = "⚪ 未接続";
    }

    li.append(roleSpan, modelSpan, statusSpan);
    list.appendChild(li);
  }
  container.appendChild(list);
}

async function refreshHealth(): Promise<void> {
  const h = await apiJson<{
    ollama: { connected: boolean; models: string[] };
    voicevox: { connected: boolean; version?: string };
    whisper?: {
      model: string;
      device: string;
      compute_type?: string;
      ready?: boolean;
      status?: "ready" | "model_unavailable" | "runtime_error";
      error_type?: string | null;
      message?: string;
      recovery_hint?: string;
    };
    models_config_status?: ModelsConfigStatusInfo;
    configured_models?: ConfiguredModelsInfo;
    persona_voices?: Record<string, PersonaVoicePresetInfo>;
    has_custom_videos: boolean;
    has_vrm_model?: boolean;
    vrm_model_url?: string | null;
  }>("/api/health");

  if (h.persona_voices) {
    for (const id of ["hinata", "asakura", "minase"] as const) {
      const entry = h.persona_voices[id];
      if (entry && Array.isArray(entry.options) && entry.options.length > 0) {
        personaVoicePresets[id] = entry;
      }
    }
    syncVoiceSpeakerSelect();
  }

  ollamaConnected = h.ollama.connected;
  avatar.setUseCustomVideos(h.has_custom_videos);
  avatar.setVrmModelUrl?.(h.vrm_model_url ?? null);

  if (h.whisper) {
    if (h.whisper.ready === false) {
      const wStatus = h.whisper.status || "model_unavailable";
      const key = `${wStatus}:${h.whisper.message || ""}`;
      if (whisperWarnedKey !== key) {
        whisperWarnedKey = key;
        const msg =
          wStatus === "runtime_error"
            ? `Whisper実行環境エラー: ${h.whisper.message || "実行環境を確認してください。"} ${h.whisper.recovery_hint || ""}`.trim()
            : `Whisperモデル（${h.whisper.model}）が未ダウンロードです。${h.whisper.recovery_hint || "オンライン時に事前ダウンロードしてください。"}`.trim();
        showToast(msg, "error", 10000);
      }
    } else if (h.whisper.ready === true) {
      whisperWarnedKey = "";
    }
  }

  lastModelsConfigStatus = h.models_config_status ?? h.configured_models?.config_status ?? null;
  const cfgWarning = buildModelsConfigWarning(lastModelsConfigStatus);
  if (cfgWarning) {
    const key = cfgWarning.errors.join("|");
    if (modelsConfigWarnedKey !== key) {
      modelsConfigWarnedKey = key;
      showToast(cfgWarning.toastMessage, "error", 10000);
    }
  } else {
    modelsConfigWarnedKey = "";
  }

  if (h.configured_models) {
    lastConfiguredModels = h.configured_models;
    const missing = h.configured_models.missing_models || [];
    if (ollamaConnected && missing.length > 0) {
      const key = missing.join(",");
      if (missingOllamaModelsWarnedKey !== key) {
        missingOllamaModelsWarnedKey = key;
        showToast(
          `config/models.yaml で指定されたOllamaモデルが未取得です: ${missing.join(", ")}（オンライン環境で ollama pull を実行してください）`,
          "error",
          9000,
        );
      }
    } else {
      missingOllamaModelsWarnedKey = "";
    }
  }

  updateAiModeBadges();
  const vvClass = h.voicevox.connected ? "hud-chip badge-ok" : "hud-chip badge-warn";
  const vvText = h.voicevox.connected ? "🟢 VOICEVOX" : "🟡 標準音声";

  for (const id of ["voicevoxBadge", "lobbyVoicevoxBadge"]) {
    const el = document.getElementById(id);
    if (el) {
      el.className = vvClass;
      el.textContent = vvText;
    }
  }

  const dl = $<HTMLDataListElement>("modelList");
  dl.replaceChildren();
  for (const m of h.ollama.models) {
    const opt = document.createElement("option");
    opt.value = m;
    dl.appendChild(opt);
  }
  renderRoleModelsSummary();
}

function getSelectedDurationMinutes(): number {
  const checked = document.querySelector<HTMLInputElement>('input[name="duration_minutes"]:checked');
  return Number(checked?.value || "45");
}

function updateLobbyAgendaTotal(): void {
  const badge = document.getElementById("agendaTotalBadge");
  if (!badge) return;
  const targetMins = getSelectedDurationMinutes();
  const summary = computeLobbyAgendaTotalSummary(lobbyAgendaDraft, targetMins);
  badge.classList.remove("is-empty", "is-match", "is-under", "is-over");
  badge.classList.add(`is-${summary.state}`);
  badge.textContent = summary.label;
}

function renderLobbyAgendaBuilder(): void {
  const list = document.getElementById("lobbyAgendaList") as HTMLOListElement | null;
  if (!list) return;
  list.replaceChildren();

  const distributeBtn = document.getElementById("agendaDistributeBtn") as HTMLButtonElement | null;
  if (distributeBtn) {
    distributeBtn.disabled = lobbyAgendaDraft.length === 0;
  }

  if (lobbyAgendaDraft.length === 0) {
    const emptyLi = document.createElement("li");
    emptyLi.className = "agenda-builder-empty";
    emptyLi.textContent = "アジェンダ未登録（未入力のまま開始することもできます）";
    list.appendChild(emptyLi);
    updateLobbyAgendaTotal();
    return;
  }

  lobbyAgendaDraft.forEach((item, idx) => {
    const li = document.createElement("li");
    li.className = "agenda-row";
    li.dataset.index = String(idx);

    const topRow = document.createElement("div");
    topRow.className = "agenda-row-main";

    const orderBadge = document.createElement("span");
    orderBadge.className = "agenda-row-index";
    orderBadge.textContent = String(idx + 1);

    const titleInput = document.createElement("input");
    titleInput.type = "text";
    titleInput.className = "agenda-title-input";
    titleInput.name = `agenda_title_${idx}`;
    titleInput.placeholder = "議題タイトル（例：トップページ構成の確認）";
    titleInput.value = item.title;
    titleInput.setAttribute("aria-label", `議題${idx + 1}のタイトル`);
    titleInput.addEventListener("input", () => {
      lobbyAgendaDraft[idx].title = titleInput.value;
      titleInput.removeAttribute("aria-invalid");
    });

    const minWrap = document.createElement("div");
    minWrap.className = "agenda-min-wrap";

    const minInput = document.createElement("input");
    minInput.type = "number";
    minInput.className = "agenda-min-input";
    minInput.name = `agenda_minutes_${idx}`;
    minInput.min = "1";
    minInput.max = "240";
    minInput.value = String(item.allocated_minutes);
    minInput.setAttribute("aria-label", `議題${idx + 1}の配分時間（分）`);
    minInput.addEventListener("input", () => {
      const parsed = Number(minInput.value);
      lobbyAgendaDraft[idx].allocated_minutes = Number.isFinite(parsed) ? parsed : 0;
      minInput.removeAttribute("aria-invalid");
      updateLobbyAgendaTotal();
    });

    const minUnit = document.createElement("span");
    minUnit.className = "agenda-min-unit";
    minUnit.textContent = "分";
    minWrap.append(minInput, minUnit);

    const rowBtns = document.createElement("div");
    rowBtns.className = "agenda-row-actions";

    const upBtn = document.createElement("button");
    upBtn.type = "button";
    upBtn.className = "btn-item-action";
    upBtn.textContent = "↑";
    upBtn.disabled = idx === 0;
    upBtn.setAttribute("aria-label", `議題${idx + 1}を上へ移動`);
    upBtn.addEventListener("click", () => {
      if (idx === 0) return;
      [lobbyAgendaDraft[idx - 1], lobbyAgendaDraft[idx]] = [
        lobbyAgendaDraft[idx],
        lobbyAgendaDraft[idx - 1],
      ];
      renderLobbyAgendaBuilder();
    });

    const downBtn = document.createElement("button");
    downBtn.type = "button";
    downBtn.className = "btn-item-action";
    downBtn.textContent = "↓";
    downBtn.disabled = idx === lobbyAgendaDraft.length - 1;
    downBtn.setAttribute("aria-label", `議題${idx + 1}を下へ移動`);
    downBtn.addEventListener("click", () => {
      if (idx >= lobbyAgendaDraft.length - 1) return;
      [lobbyAgendaDraft[idx], lobbyAgendaDraft[idx + 1]] = [
        lobbyAgendaDraft[idx + 1],
        lobbyAgendaDraft[idx],
      ];
      renderLobbyAgendaBuilder();
    });

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn-item-action btn-item-delete";
    delBtn.textContent = "✕";
    delBtn.setAttribute("aria-label", `議題${idx + 1}を削除`);
    delBtn.addEventListener("click", () => {
      lobbyAgendaDraft.splice(idx, 1);
      renderLobbyAgendaBuilder();
      const projectSel = document.getElementById("lobbyProjectSelect") as HTMLSelectElement | null;
      updateCarryOverHintForProject(projectSel?.value || "", false);
    });

    rowBtns.append(upBtn, downBtn, delBtn);
    topRow.append(orderBadge, titleInput, minWrap, rowBtns);

    const goalInput = document.createElement("input");
    goalInput.type = "text";
    goalInput.className = "agenda-goal-input";
    goalInput.name = `agenda_goal_${idx}`;
    goalInput.placeholder = "任意ゴールメモ（例：修正方針と納期を合意する）";
    goalInput.value = item.goal;
    goalInput.setAttribute("aria-label", `議題${idx + 1}のゴールメモ`);
    goalInput.addEventListener("input", () => {
      lobbyAgendaDraft[idx].goal = goalInput.value;
    });

    li.append(topRow, goalInput);
    list.appendChild(li);
  });

  updateLobbyAgendaTotal();
}

function distributeLobbyAgendaMinutes(): void {
  if (lobbyAgendaDraft.length === 0) return;
  const target = getSelectedDurationMinutes();
  const base = Math.max(1, Math.floor(target / lobbyAgendaDraft.length));
  let rem = Math.max(0, target - base * lobbyAgendaDraft.length);
  lobbyAgendaDraft = lobbyAgendaDraft.map((item) => {
    const extra = rem > 0 ? 1 : 0;
    if (rem > 0) rem -= 1;
    return { ...item, allocated_minutes: base + extra };
  });
  renderLobbyAgendaBuilder();
}

function applyLobbyAgendaTemplate(): void {
  const target = getSelectedDurationMinutes();
  const projectSel = document.getElementById("lobbyProjectSelect") as HTMLSelectElement | null;
  const projectId = projectSel?.value || "";
  const hint = computeLobbyProjectFormHint(projectId, lobbyMeetings, []);
  lobbyAgendaDraft = buildLobbyAgendaTemplate(target, hint.showCarryOver);
  renderLobbyAgendaBuilder();
  updateCarryOverHintForProject(projectId, false);
}

function updateCarryOverHintForProject(
  projectId: string,
  resetCarryOverCheck: boolean = true,
): void {
  const callout = document.getElementById("lobbyCarryOverCallout") as HTMLElement | null;
  const carryOverCheck = $<HTMLInputElement>("lobbyCarryOverCheck");
  const label = $<HTMLElement>("lobbyCarryOverLabel");
  const titleInput = $<HTMLInputElement>("lobbyMeetingTitle");
  const insertCarryBtn = document.getElementById("insertCarryOverAgendaBtn") as HTMLButtonElement | null;

  const hint = computeLobbyProjectFormHint(projectId, lobbyMeetings, lobbyAgendaDraft);
  titleInput.placeholder = hint.titlePlaceholder;
  label.textContent = hint.carryOverLabel;

  if (callout) {
    callout.hidden = !hint.showCarryOver;
  }
  if (!hint.showCarryOver) {
    carryOverCheck.checked = false;
  } else if (resetCarryOverCheck) {
    carryOverCheck.checked = hint.defaultCarryOverChecked;
  }

  if (insertCarryBtn) {
    insertCarryBtn.hidden = !hint.showInsertCarryOverAgendaBtn;
    insertCarryBtn.textContent = hint.insertCarryOverAgendaLabel;
  }
}

function resetLobbyCreateForm(): void {
  const createProjectSel = $<HTMLSelectElement>("lobbyProjectSelect");
  const titleInput = $<HTMLInputElement>("lobbyMeetingTitle");
  const agendaMemoInput = $<HTMLTextAreaElement>("lobbyMeetingAgenda");
  createProjectSel.value = "";
  titleInput.value = "";
  agendaMemoInput.value = "";
  lobbyAgendaDraft = [];
  renderLobbyAgendaBuilder();
  updateCarryOverHintForProject("", true);
}

function formatDateTime(iso: string): string {
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso.slice(0, 16);
  const y = parsed.getFullYear();
  const m = String(parsed.getMonth() + 1).padStart(2, "0");
  const d = String(parsed.getDate()).padStart(2, "0");
  const hh = String(parsed.getHours()).padStart(2, "0");
  const mm = String(parsed.getMinutes()).padStart(2, "0");
  return `${y}/${m}/${d} ${hh}:${mm}`;
}

function renderLobbyMeetings(): void {
  const projectFilter = $<HTMLSelectElement>("lobbyFilterProjectSelect").value;
  const visible = (
    projectFilter ? lobbyMeetings.filter((m) => m.project_id === projectFilter) : lobbyMeetings
  ).filter((m) => m.status === "completed");

  const countBadge = document.getElementById("lobbyCompletedCountBadge");
  if (countBadge) {
    countBadge.textContent = `確定済み ${visible.length}件`;
  }

  const list = $<HTMLUListElement>("lobbyMeetingList");
  list.replaceChildren();

  if (visible.length === 0) {
    const emptyLi = document.createElement("li");
    emptyLi.className = "lobby-empty";
    emptyLi.textContent =
      "確定済みの議事録はまだありません。左のフォームから新しい会議を始め、「会議を締める」で保存できます。";
    list.appendChild(emptyLi);
    return;
  }

  for (const m of visible) {
    const isCompleted = m.status === "completed";
    const li = document.createElement("li");
    li.className = `lobby-meeting-card ${isCompleted ? "is-completed" : "is-active"}`;

    const main = document.createElement("div");
    main.className = "lobby-card-main";

    const meta = document.createElement("div");
    meta.className = "lobby-card-meta";

    const statusPill = document.createElement("span");
    statusPill.className = `status-pill ${isCompleted ? "is-completed" : "is-active"}`;
    statusPill.textContent = isCompleted ? "✓ 完了済み" : "● 進行中";

    const projectLabel = [m.client_name, m.project_name].filter(Boolean).join("｜") || "案件";
    const metaText = document.createElement("span");
    metaText.textContent = `${projectLabel} ・ ${formatDateTime(m.started_at)}（予定 ${m.duration_minutes}分）`;

    meta.append(statusPill, metaText);

    const title = document.createElement("h3");
    title.className = "lobby-card-title";
    title.textContent = m.title;

    const counts = m.board_counts || {
      decisions: 0,
      requests: 0,
      waiting_materials: 0,
      undecided: 0,
    };
    const summary = document.createElement("p");
    summary.className = "lobby-card-summary";
    const agendaPart = (m.agenda_count ?? 0) > 0 ? `議題 ${m.agenda_count}件 ・ ` : "";
    summary.textContent = `${agendaPart}決定 ${counts.decisions}件 ・ 要望 ${counts.requests}件 ・ 素材待ち ${counts.waiting_materials}件 ・ 未決定 ${counts.undecided}件（発言 ${m.utterance_count ?? 0}件）`;

    main.append(meta, title, summary);

    const actions = document.createElement("div");
    actions.className = "lobby-card-actions";

    if (isCompleted) {
      const reportBtn = document.createElement("button");
      reportBtn.type = "button";
      reportBtn.className = "btn-view-minutes";
      reportBtn.textContent = "📄 議事録を見る";
      reportBtn.addEventListener("click", async () => {
        try {
          const detail = await apiJson<{
            meeting: MeetingSummaryInfo;
            board: BoardMap;
          }>(`/api/meetings/${m.id}`);
          openReportModal(detail.meeting.summary_markdown, undefined, detail.board);
        } catch (err) {
          showToast((err as Error).message, "error");
        }
      });

      const inspectBtn = document.createElement("button");
      inspectBtn.type = "button";
      inspectBtn.className = "btn-secondary-dark";
      inspectBtn.textContent = "ステージ閲覧";
      inspectBtn.addEventListener("click", () => enterMeetingStage(m.id));

      actions.append(reportBtn, inspectBtn);
    } else {
      const resumeBtn = document.createElement("button");
      resumeBtn.type = "button";
      resumeBtn.className = "btn-resume";
      resumeBtn.textContent = "▶ 途中から再開";
      resumeBtn.addEventListener("click", () => enterMeetingStage(m.id));
      actions.appendChild(resumeBtn);
    }

    li.append(main, actions);
    list.appendChild(li);
  }
}

async function loadLobbyData(preferredProjectId?: string): Promise<void> {
  const [{ projects }, { meetings }] = await Promise.all([
    apiJson<{ projects: ProjectInfo[] }>("/api/projects"),
    apiJson<{ meetings: MeetingSummaryInfo[] }>("/api/meetings?status=completed"),
  ]);

  lobbyMeetings = meetings;

  const createProjectSel = $<HTMLSelectElement>("lobbyProjectSelect");
  const filterProjectSel = $<HTMLSelectElement>("lobbyFilterProjectSelect");
  const prevCreateVal = preferredProjectId || createProjectSel.value;
  const prevFilterVal = filterProjectSel.value;

  createProjectSel.replaceChildren();
  filterProjectSel.replaceChildren();

  const placeholderOpt = document.createElement("option");
  placeholderOpt.value = "";
  placeholderOpt.textContent = "案件を選択してください";
  createProjectSel.appendChild(placeholderOpt);

  const allOpt = document.createElement("option");
  allOpt.value = "";
  allOpt.textContent = "すべての案件";
  filterProjectSel.appendChild(allOpt);

  for (const p of projects) {
    const label = [p.client_name, p.name].filter(Boolean).join("｜") || p.name;
    const opt1 = document.createElement("option");
    opt1.value = p.id;
    opt1.textContent = label;
    createProjectSel.appendChild(opt1);

    const opt2 = document.createElement("option");
    opt2.value = p.id;
    opt2.textContent = label;
    filterProjectSel.appendChild(opt2);
  }

  const projectIds = projects.map((p) => p.id);
  createProjectSel.value = resolveSelectedProjectId(projectIds, prevCreateVal);

  if (projects.some((p) => p.id === prevFilterVal)) {
    filterProjectSel.value = prevFilterVal;
  }

  updateCarryOverHintForProject(createProjectSel.value, true);
  renderLobbyMeetings();
}

function formatMinSec(totalSec: number): string {
  const abs = Math.max(0, Math.floor(Math.abs(totalSec)));
  const mins = Math.floor(abs / 60);
  const secs = abs % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

function computeLiveItemTiming(item: AgendaItem): {
  actualSec: number;
  allocatedSec: number;
  remainingSec: number;
  isWarning: boolean;
  isOvertime: boolean;
} {
  let actualSec = item.actual_seconds;
  if (item.status === "in_progress" && !item.is_paused && item.started_at) {
    const startedMs = Date.parse(item.started_at);
    if (!Number.isNaN(startedMs)) {
      const nowMs = Date.now() + serverClockOffsetMs;
      const liveDelta = Math.max(0, Math.floor((nowMs - startedMs) / 1000));
      actualSec = item.elapsed_seconds + liveDelta;
    }
  }
  const allocatedSec = Math.max(60, item.allocated_minutes * 60);
  const remainingSec = allocatedSec - actualSec;
  const isOvertime = remainingSec <= 0;
  const isWarning = !isOvertime && remainingSec <= item.warning_threshold_seconds;
  return { actualSec, allocatedSec, remainingSec, isWarning, isOvertime };
}

function isBusyForAutoSpeak(): boolean {
  return (
    echoGateActive ||
    localVoiceActionInFlight ||
    autoNotifyInFlight ||
    (voiceTalkRecorder !== null && voiceTalkRecorder.state === "recording")
  );
}

function stopAgendaTicker(): void {
  if (agendaTickTimer) {
    window.clearInterval(agendaTickTimer);
    agendaTickTimer = 0;
  }
}

function ensureAgendaTicker(): void {
  if (agendaTickTimer) return;
  agendaTickTimer = window.setInterval(tickAgendaTimer, 1000);
}

function applyAgendaState(state: AgendaState | null): void {
  currentAgendaState = state;
  if (state?.server_now) {
    const parsedServer = Date.parse(state.server_now);
    if (!Number.isNaN(parsedServer)) {
      serverClockOffsetMs = parsedServer - Date.now();
    }
  }

  if (state) {
    for (const item of state.items) {
      if (!item.warned_at) {
        localSentAutoEvents.delete(`${item.id}:warning`);
      }
      if (!item.overtime_notified_at) {
        localSentAutoEvents.delete(`${item.id}:overtime`);
      }
    }
    if (pendingAutoNotify) {
      const cur = state.current_item;
      if (!cur || cur.id !== pendingAutoNotify.itemId || cur.is_paused) {
        pendingAutoNotify = null;
      }
    }
  } else {
    pendingAutoNotify = null;
  }

  renderAgendaHud();
  renderAgendaDrawer();

  if (!isCurrentMeetingCompleted() && state && state.items.length > 0 && state.current_item) {
    ensureAgendaTicker();
  } else {
    stopAgendaTicker();
  }
}

function renderAgendaHud(): void {
  const card = document.getElementById("hudAgendaCard") as HTMLElement | null;
  if (!card) return;
  const state = currentAgendaState;
  card.hidden = false;

  const stepBadge = $<HTMLSpanElement>("agendaStepBadge");
  const titleEl = $<HTMLParagraphElement>("agendaCurrentTitle");
  const goalEl = $<HTMLParagraphElement>("agendaCurrentGoal");
  const progressBar = $<HTMLProgressElement>("agendaProgressBar");
  const timeRemEl = $<HTMLSpanElement>("agendaTimeRemaining");
  const timeAllocEl = $<HTMLSpanElement>("agendaTimeAllocated");
  const startBtn = $<HTMLButtonElement>("agendaStartBtn");
  const runningBox = $<HTMLDivElement>("agendaRunningControls");
  const pauseBtn = $<HTMLButtonElement>("agendaPauseBtn");
  const nextBtn = $<HTMLButtonElement>("agendaNextBtn");
  const nextPreviewEl = $<HTMLParagraphElement>("agendaNextPreview");

  const completed = isCurrentMeetingCompleted();
  if (!state || state.total_count === 0) {
    card.dataset.urgency = "idle";
    stepBadge.textContent = "議題未設定";
    const started = emptyAgendaGreetingStarted || currentUtterances.length > 0;
    titleEl.textContent = completed
      ? "会議完了（アジェンダ未設定）"
      : started
        ? "フリー進行（アジェンダ未設定）"
        : "アジェンダ未設定";
    goalEl.hidden = true;
    progressBar.hidden = true;
    timeRemEl.textContent = completed
      ? "会議完了（フリー進行）"
      : started
        ? "進行中（フリー進行）"
        : "開始待機中（フリー進行）";
    timeAllocEl.textContent = `予定 ${currentMeeting?.duration_minutes || 45}分`;
    startBtn.hidden = completed || started;
    startBtn.textContent = "▶ 会議を開始（アバター案内）";
    startBtn.disabled = isCurrentMeetingLocked();
    runningBox.hidden = true;
    nextPreviewEl.hidden = true;
    return;
  }

  progressBar.hidden = false;
  const cur = state.current_item;
  const nextItem = state.next_item;

  if (cur) {
    const curIndex = state.items.findIndex((it) => it.id === cur.id);
    stepBadge.textContent = `${curIndex + 1} / ${state.total_count}`;
    titleEl.textContent = cur.title;
    if (cur.goal) {
      goalEl.textContent = `ゴール: ${cur.goal}`;
      goalEl.hidden = false;
    } else {
      goalEl.hidden = true;
    }

    const timing = computeLiveItemTiming(cur);
    progressBar.max = timing.allocatedSec;
    progressBar.value = Math.min(timing.allocatedSec, Math.max(0, timing.actualSec));

    if (cur.is_paused) {
      card.dataset.urgency = "paused";
      timeRemEl.textContent = `⏸ 一時停止中（残り ${formatMinSec(timing.remainingSec)}）`;
    } else if (timing.isOvertime) {
      card.dataset.urgency = "overtime";
      timeRemEl.textContent = `⏱️ +${formatMinSec(timing.remainingSec)} 超過`;
    } else if (timing.isWarning) {
      card.dataset.urgency = "warning";
      timeRemEl.textContent = `残り ${formatMinSec(timing.remainingSec)}`;
    } else {
      card.dataset.urgency = "normal";
      timeRemEl.textContent = `残り ${formatMinSec(timing.remainingSec)}`;
    }
    timeAllocEl.textContent = `予定 ${cur.allocated_minutes}分`;

    startBtn.hidden = true;
    runningBox.hidden = completed;
    pauseBtn.textContent = cur.is_paused ? "▶ 再開" : "⏸ 一時停止";
    nextBtn.textContent = nextItem ? "次へ ▶" : "完了 ▶";

    // 全体残り分数目安を設定ドロワーへ連動
    const liveTotalRemSec = state.items.reduce((acc, it) => {
      if (it.id === cur.id) return acc + Math.max(0, timing.remainingSec);
      if (it.status === "pending") return acc + Math.max(0, it.remaining_seconds);
      return acc;
    }, 0);
    $<HTMLInputElement>("remainingInput").value = String(
      Math.max(1, Math.ceil(liveTotalRemSec / 60)),
    );
  } else if (state.all_done) {
    card.dataset.urgency = "idle";
    stepBadge.textContent = `完了 ${state.total_count} / ${state.total_count}`;
    titleEl.textContent = "すべてのアジェンダが完了しました";
    goalEl.hidden = true;
    progressBar.max = 100;
    progressBar.value = 100;
    timeRemEl.textContent = "全議題完了";
    timeAllocEl.textContent = `合計予定 ${state.total_allocated_minutes}分`;
    startBtn.hidden = true;
    runningBox.hidden = true;
  } else {
    const firstPending = state.next_item || state.items[0];
    card.dataset.urgency = "idle";
    stepBadge.textContent = `${state.completed_count} / ${state.total_count}`;
    if (completed) {
      titleEl.textContent = firstPending
        ? `未消化の議題：${firstPending.title}`
        : "会議完了";
      goalEl.hidden = true;
      progressBar.max = Math.max(1, state.total_count);
      progressBar.value = state.completed_count;
      timeRemEl.textContent = `会議完了（${state.completed_count}/${state.total_count} 議題消化）`;
    } else {
      titleEl.textContent = firstPending
        ? `${state.has_started ? "次の議題" : "第1議題"}：${firstPending.title}`
        : "会議開始前";
      if (firstPending?.goal) {
        goalEl.textContent = `ゴール: ${firstPending.goal}`;
        goalEl.hidden = false;
      } else {
        goalEl.hidden = true;
      }
      progressBar.max = 100;
      progressBar.value = 0;
      timeRemEl.textContent = state.has_started
        ? `再開待機中（${state.completed_count}/${state.total_count} 完了）`
        : `開始待機中（全${state.total_count}議題）`;
    }
    timeAllocEl.textContent = `合計 ${state.total_allocated_minutes}分`;
    startBtn.hidden = completed;
    startBtn.textContent = state.has_started
      ? "▶ 次の議題を再開（アバター案内）"
      : "▶ 会議を開始（アバター案内）";
    runningBox.hidden = true;
  }

  if (nextItem && cur) {
    nextPreviewEl.textContent = `次：${nextItem.title}（${nextItem.allocated_minutes}分）`;
    nextPreviewEl.hidden = false;
  } else {
    nextPreviewEl.hidden = true;
  }
}

function renderAgendaDrawer(): void {
  const list = document.getElementById("agendaDrawerList") as HTMLOListElement | null;
  const summary = document.getElementById("agendaDrawerSummary");
  if (!list || !summary) return;
  const state = currentAgendaState;
  list.replaceChildren();

  if (!state || state.items.length === 0) {
    summary.textContent = "構造化アジェンダは登録されていません";
    const emptyLi = document.createElement("li");
    emptyLi.className = "empty-hint";
    emptyLi.textContent = "この会議には時間配分付きのアジェンダが設定されていません。";
    list.appendChild(emptyLi);
    return;
  }

  summary.textContent = `完了 ${state.completed_count} / ${state.total_count} 議題 ・ 合計予定 ${state.total_allocated_minutes}分`;
  const completed = isCurrentMeetingCompleted();

  state.items.forEach((item, idx) => {
    const li = document.createElement("li");
    li.className = `agenda-drawer-item is-${item.status}`;
    if (item.status === "in_progress") {
      li.setAttribute("aria-current", "step");
    }

    const head = document.createElement("div");
    head.className = "agenda-drawer-item-head";

    const badge = document.createElement("span");
    badge.className = "agenda-drawer-status";
    if (item.status === "in_progress") {
      badge.textContent = item.is_paused ? "⏸ 一時停止" : "▶ 進行中";
    } else if (item.status === "done") {
      badge.textContent = "✓ 完了";
    } else if (item.status === "skipped") {
      badge.textContent = "⏭ スキップ";
    } else {
      badge.textContent = `予定 ${idx + 1}`;
    }

    const timeText = document.createElement("span");
    timeText.className = "agenda-drawer-time";
    if (item.status === "in_progress") {
      const t = computeLiveItemTiming(item);
      timeText.textContent = t.isOvertime
        ? `予定 ${item.allocated_minutes}分 / +${formatMinSec(t.remainingSec)} 超過`
        : `予定 ${item.allocated_minutes}分 / 残り ${formatMinSec(t.remainingSec)}`;
    } else if (item.status === "done" || item.status === "skipped") {
      timeText.textContent = `予定 ${item.allocated_minutes}分 / 実績 ${formatMinSec(item.actual_seconds)}`;
    } else {
      timeText.textContent = `予定 ${item.allocated_minutes}分`;
    }

    head.append(badge, timeText);

    const title = document.createElement("h3");
    title.className = "agenda-drawer-item-title";
    title.textContent = `${idx + 1}. ${item.title}`;

    li.append(head, title);

    if (item.goal) {
      const goal = document.createElement("p");
      goal.className = "agenda-drawer-item-goal";
      goal.textContent = `ゴール: ${item.goal}`;
      li.appendChild(goal);
    }

    if (!completed) {
      const actions = document.createElement("div");
      actions.className = "agenda-drawer-item-actions";

      if (item.status !== "in_progress") {
        const switchBtn = document.createElement("button");
        switchBtn.type = "button";
        switchBtn.className = "btn-mini-dark";
        switchBtn.textContent = item.status === "pending" ? "▶ この議題を開始" : "↺ 再開する";
        switchBtn.addEventListener("click", async () => {
          await runAgendaCommand("start", { item_id: item.id, speak: true });
        });
        actions.appendChild(switchBtn);
      } else {
        const skipBtn = document.createElement("button");
        skipBtn.type = "button";
        skipBtn.className = "btn-mini-dark";
        skipBtn.textContent = "⏭ スキップして次へ";
        skipBtn.addEventListener("click", async () => {
          await runAgendaCommand("next", { skip_current: true, speak: true });
        });
        actions.appendChild(skipBtn);
      }
      li.appendChild(actions);
    }

    list.appendChild(li);
  });
}

async function runAgendaCommand(
  endpoint: "start" | "next" | "pause-toggle" | "extend",
  body: Record<string, unknown> = {},
): Promise<void> {
  if (!currentMeetingId || isCurrentMeetingLocked()) return;
  const sessionToken = meetingSession.currentToken;
  const targetMeetingId = currentMeetingId;
  const shouldSpeak = endpoint === "start" || endpoint === "next" || Boolean(body.speak);
    if (shouldSpeak) {
      hasStartedDialogue = true;
      localVoiceActionInFlight = true;
      const statusCfg =
        endpoint === "start"
          ? CONTEXTUAL_THINKING_STATUS.openingGreeting
          : CONTEXTUAL_THINKING_STATUS.agendaNext;
      const hintEl = document.getElementById("voiceTalkHint");
      if (hintEl) {
        hintEl.textContent = statusCfg.hint;
      }
      avatar.setState("thinking", statusCfg.badge);
      if (endpoint === "start") {
        listeningController.enableHandsFreeSession();
        const startBtn = $<HTMLButtonElement>("agendaStartBtn");
        startBtn.disabled = true;
        startBtn.textContent = CONTEXTUAL_THINKING_STATUS.openingGreeting.badge;
      }
    }
    try {
      const res = await apiJson<{
        agenda_state: AgendaState;
        is_paused?: boolean;
        spoken_message?: string;
        next_focus?: string;
        audio_url?: string | null;
      }>(`/api/meetings/${targetMeetingId}/agenda/${endpoint}`, {
        method: "POST",
        signal: meetingSession.currentSignal,
        body: JSON.stringify({
          ...body,
          ...(shouldSpeak
            ? {
                model: $<HTMLInputElement>("modelInput").value.trim(),
                use_mock: shouldUseMock(),
                facilitator_id: currentAnnouncerPreset,
                speaker_id: getCurrentVoiceSpeakerId(),
              }
            : {}),
        }),
      });

      if (!meetingSession.isCurrent(sessionToken, targetMeetingId)) return;

      applyAgendaState(res.agenda_state);
      if (endpoint === "start") {
        $<HTMLButtonElement>("agendaStartBtn").disabled = isCurrentMeetingLocked();
      }
      if (endpoint === "pause-toggle") {
        showToast(res.is_paused ? "アジェンダタイマーを一時停止しました。" : "アジェンダタイマーを再開しました。", "info");
      } else if (endpoint === "extend") {
        showToast("現在の議題を5分延長しました。", "success");
      }

      if (shouldSpeak && res.spoken_message) {
        const isAllDonePrompt = endpoint === "next" && !res.agenda_state.current_item;
        await playFacilitatorVoice(
          res.spoken_message,
          res.audio_url || null,
          () => {
            if (!meetingSession.isCurrent(sessionToken, targetMeetingId)) return;
            localVoiceActionInFlight = false;
            if (isAllDonePrompt) {
              listeningController.openFollowUpWindow(Date.now(), FOLLOW_UP_WINDOW_MS);
            }
            syncMicButtonUi();
            if (listeningController.shouldAutoRestart()) {
              scheduleContinuousVoiceRestart(sessionToken, targetMeetingId, 0);
            }
          },
          sessionToken,
          targetMeetingId,
        );
      } else if (shouldSpeak) {
        localVoiceActionInFlight = false;
        avatar.setState("idle");
        syncMicButtonUi();
        if (listeningController.shouldAutoRestart()) {
          scheduleContinuousVoiceRestart(sessionToken, targetMeetingId, 150);
        }
      }
    } catch (err) {
      if (!meetingSession.isCurrent(sessionToken, targetMeetingId) || isAbortError(err)) {
        return;
      }
      if (shouldSpeak) {
        localVoiceActionInFlight = false;
        avatar.setState("idle");
        syncMicButtonUi();
        if (endpoint === "start") {
          renderAgendaHud();
        }
        if (listeningController.shouldAutoRestart()) {
          scheduleContinuousVoiceRestart(sessionToken, targetMeetingId, 150);
        }
      }
      showToast((err as Error).message, "error");
    }
  }

async function dispatchAutoAgendaNotify(
  itemId: string,
  eventType: "warning" | "overtime",
): Promise<void> {
  if (!currentMeetingId || isCurrentMeetingCompleted()) return;
  const sessionToken = meetingSession.currentToken;
  const targetMeetingId = currentMeetingId;
  localSentAutoEvents.add(`${itemId}:${eventType}`);
  pendingAutoNotify = null;
  autoNotifyInFlight = true;
  localVoiceActionInFlight = true;
  hasStartedDialogue = true;
  avatar.setState("thinking");

  try {
    const res = await apiJson<{
      triggered: boolean;
      agenda_state: AgendaState;
      spoken_message?: string;
      next_focus?: string;
      audio_url?: string | null;
    }>(`/api/meetings/${targetMeetingId}/agenda/auto-notify`, {
      method: "POST",
      signal: meetingSession.currentSignal,
      body: JSON.stringify({
        item_id: itemId,
        event_type: eventType,
        model: $<HTMLInputElement>("modelInput").value.trim(),
        use_mock: shouldUseMock(),
        facilitator_id: currentAnnouncerPreset,
        speaker_id: getCurrentVoiceSpeakerId(),
      }),
    });

    if (!meetingSession.isCurrent(sessionToken, targetMeetingId)) return;

    applyAgendaState(res.agenda_state);
    if (!res.triggered) {
      localVoiceActionInFlight = false;
      autoNotifyInFlight = false;
      avatar.setState("idle");
      syncMicButtonUi();
      if (listeningController.shouldAutoRestart()) {
        scheduleContinuousVoiceRestart(sessionToken, targetMeetingId, 150);
      }
      return;
    }

    const liveStatus = document.getElementById("agendaLiveStatus");
    if (liveStatus) {
      liveStatus.textContent =
        eventType === "overtime"
          ? "現在の議題が予定時間を超過しました。AIファシリテーターが案内しています。"
          : "現在の議題の残り時間が少なくなりました。AIファシリテーターが案内しています。";
    }
    showToast(
      eventType === "overtime"
        ? "⏱️ 予定時間到達のためAIが自動進行コメントを発話します"
        : "⏰ 残り時間僅かのためAIが自動で声かけします",
      "info",
    );

    await playFacilitatorVoice(
      res.spoken_message || "",
      res.audio_url || null,
      () => {
        if (!meetingSession.isCurrent(sessionToken, targetMeetingId)) return;
        localVoiceActionInFlight = false;
        autoNotifyInFlight = false;
        listeningController.openFollowUpWindow(Date.now(), FOLLOW_UP_WINDOW_MS);
        syncMicButtonUi();
        if (listeningController.shouldAutoRestart()) {
          scheduleContinuousVoiceRestart(sessionToken, targetMeetingId, 0);
        }
      },
      sessionToken,
      targetMeetingId,
    );
  } catch (err) {
    if (!meetingSession.isCurrent(sessionToken, targetMeetingId) || isAbortError(err)) {
      return;
    }
    localVoiceActionInFlight = false;
    autoNotifyInFlight = false;
    avatar.setState("idle");
    syncMicButtonUi();
    if (listeningController.shouldAutoRestart()) {
      scheduleContinuousVoiceRestart(sessionToken, targetMeetingId, 150);
    }
    showToast((err as Error).message, "error");
  }
}

function queueOrDispatchAutoNotify(itemId: string, eventType: "warning" | "overtime"): void {
  if (isBusyForAutoSpeak()) {
    if (
      !pendingAutoNotify ||
      pendingAutoNotify.itemId !== itemId ||
      eventType === "overtime"
    ) {
      pendingAutoNotify = { itemId, eventType };
    }
    return;
  }
  void dispatchAutoAgendaNotify(itemId, eventType);
}

function tickAgendaTimer(): void {
  renderAgendaHud();
  const drawer = document.getElementById("agendaDrawer") as HTMLDialogElement | null;
  if (drawer?.open) {
    renderAgendaDrawer();
  }

  const state = currentAgendaState;
  const cur = state?.current_item;
  if (!state || !cur || cur.is_paused || isCurrentMeetingCompleted() || !autoFacilitateEnabled) {
    return;
  }

  const timing = computeLiveItemTiming(cur);
  if (
    timing.isOvertime &&
    !cur.overtime_notified_at &&
    !localSentAutoEvents.has(`${cur.id}:overtime`)
  ) {
    queueOrDispatchAutoNotify(cur.id, "overtime");
    return;
  }

  if (
    timing.isWarning &&
    !cur.warned_at &&
    !localSentAutoEvents.has(`${cur.id}:warning`)
  ) {
    queueOrDispatchAutoNotify(cur.id, "warning");
    return;
  }

  if (
    pendingAutoNotify &&
    pendingAutoNotify.itemId === cur.id &&
    !isBusyForAutoSpeak()
  ) {
    const nextEvent = pendingAutoNotify.eventType;
    void dispatchAutoAgendaNotify(cur.id, nextEvent);
  }
}

function resetRecordingButtonsUi(): void {
  const continuousCheck = document.getElementById("continuousTalkCheck") as HTMLInputElement | null;
  if (continuousCheck) {
    continuousCheck.checked = true;
  }
  syncMicButtonUi();
  const previewBtn = document.getElementById("previewVoiceBtn") as HTMLButtonElement | null;
  if (previewBtn) {
    previewBtn.disabled = false;
    previewBtn.textContent = "🔊 試聴";
  }
}

function closeMeetingDialogs(): void {
  pendingDeleteConflictItem = null;
  pendingSummaryDraftId = null;
  const dialogIds = [
    "addBoardDialog",
    "reportDialog",
    "boardDrawer",
    "logDrawer",
    "settingsDrawer",
    "agendaDrawer",
    "leaveMeetingDialog",
    "deleteBoardConflictDialog",
    "summarizeOmissionDialog",
  ];
  for (const id of dialogIds) {
    const dlg = document.getElementById(id) as HTMLDialogElement | null;
    if (dlg?.open) {
      dlg.close();
    }
  }
}

function clearMeetingDisplayState(): void {
  currentMeetingId = "";
  currentMeeting = null;
  meetingSummarizing = false;
  pendingLeaveProjectId = undefined;
  emptyAgendaGreetingStarted = false;
  currentAvatarRenderState = "idle";
  currentAvatarCustomLabel = undefined;
  renderAvatarStatePill("idle");
  currentUtterances = [];
  currentBoard = emptyBoard();
  currentAgendaState = null;
  editingBoardItemId = null;
  editingBoardItemVersion = null;
  pendingDeleteConflictItem = null;
  pendingSummaryDraftId = null;
  const heard = document.getElementById("userHeardText");
  if (heard) {
    heard.hidden = true;
    heard.textContent = "";
  }
  const subtitle = document.getElementById("subtitleText");
  if (subtitle) {
    subtitle.hidden = true;
    subtitle.textContent = "";
  }
}

function stopActiveAudioAndSockets(): void {
  meetingSession.leaveSession();
  continuousRestartTimer = null;
  stopAgendaTicker();
  voicePreviewController.cancel();
  stopActiveFacilitatorPlayback();
  echoGateActive = false;
  localVoiceActionInFlight = false;
  listeningController.resetForSession(true);
  pendingAutoNotify = null;
  autoNotifyInFlight = false;
  localSentAutoEvents.clear();
  if (voiceTalkRecorder && voiceTalkRecorder.state === "recording") {
    try {
      voiceTalkRecorder.stop();
    } catch {
      // ignore stop errors on teardown
    }
  }
  voiceTalkRecorder = null;
  if ("speechSynthesis" in window) {
    window.speechSynthesis.cancel();
  }
  if (currentSocket) {
    currentSocket.onmessage = null;
    currentSocket.onclose = null;
    currentSocket.onerror = null;
    currentSocket.close();
    currentSocket = null;
  }
  resetRecordingButtonsUi();
  avatar.setState("idle");
}

function focusLoginPasswordInput(): void {
  const input = document.getElementById("current-password") as HTMLInputElement | null;
  const authView = document.getElementById("authView");
  if (!input || !authView || authView.hidden) return;
  input.focus();
}

function showAuthView(): void {
  stopActiveAudioAndSockets();
  closeMeetingDialogs();
  clearMeetingDisplayState();
  avatar.setActive?.(false);
  $<HTMLElement>("lobbyView").hidden = true;
  $<HTMLElement>("appView").hidden = true;
  $<HTMLElement>("authView").hidden = false;
  focusLoginPasswordInput();
}

async function enterLobbyView(preferredProjectId?: string): Promise<void> {
  stopActiveAudioAndSockets();
  closeMeetingDialogs();
  clearMeetingDisplayState();
  avatar.setActive?.(false);
  $<HTMLElement>("authView").hidden = true;
  $<HTMLElement>("appView").hidden = true;
  $<HTMLElement>("lobbyView").hidden = false;
  resetLobbyCreateForm();
  await Promise.all([refreshHealth(), loadLobbyData(preferredProjectId)]);
}

async function selectMeeting(meetingId: string): Promise<void> {
  stopActiveAudioAndSockets();
  closeMeetingDialogs();
  const { token: sessionToken, signal } = meetingSession.enterSession(meetingId);
  currentMeetingId = meetingId;
  currentMeeting = null;
  meetingSummarizing = false;
  currentUtterances = [];
  currentBoard = emptyBoard();
  currentAgendaState = null;
  editingBoardItemId = null;
  editingBoardItemVersion = null;
  pendingDeleteConflictItem = null;
  pendingSummaryDraftId = null;

  const detail = await apiJson<{
    meeting: MeetingSummaryInfo;
    utterances: Utterance[];
    board: BoardMap;
    agenda_state?: AgendaState;
    summarizing?: boolean;
    scribe_status?: ScribeStatusInfo;
  }>(`/api/meetings/${meetingId}`, { signal });

  if (!meetingSession.isCurrent(sessionToken, meetingId)) return;

  currentMeeting = detail.meeting;
  meetingSummarizing = Boolean(detail.summarizing);
  currentProjectId = detail.meeting.project_id;
  currentUtterances = detail.utterances;
  currentBoard = detail.board;

  $<HTMLSpanElement>("projectLabel").textContent =
    `${detail.meeting.client_name || ""} ${detail.meeting.project_name || ""}`.trim() || "案件";
  $<HTMLHeadingElement>("meetingTitleHeading").textContent = detail.meeting.title;
  $<HTMLParagraphElement>("meetingAgendaText").textContent = detail.meeting.agenda;
  $<HTMLInputElement>("remainingInput").value = String(detail.meeting.duration_minutes || 45);

  renderUtterances(currentUtterances);
  applyAgendaState(detail.agenda_state || null);
  applyMeetingEditableState();
  connectMeetingSocket(meetingId, sessionToken);

  if (detail.meeting.status !== "completed") {
    const recoveryNotice = buildScribeRecoveryNotice(detail.scribe_status);
    if (recoveryNotice) {
      showToast(recoveryNotice.message, recoveryNotice.variant, 7000);
    }
  }
}

async function speakStartupGreeting(
  meetingId: string,
  options: { fromStartButton?: boolean } = {},
): Promise<void> {
  const sessionToken = meetingSession.currentToken;
  if (!meetingId || isCurrentMeetingLocked() || !meetingSession.isCurrent(sessionToken, meetingId)) return;
  const fromStartButton = Boolean(options.fromStartButton);
  localVoiceActionInFlight = true;
  if (fromStartButton) {
    listeningController.enableHandsFreeSession();
    const startBtn = $<HTMLButtonElement>("agendaStartBtn");
    startBtn.disabled = true;
    startBtn.textContent = CONTEXTUAL_THINKING_STATUS.openingGreeting.badge;
  }
  const hintEl = document.getElementById("voiceTalkHint");
  if (hintEl) {
    hintEl.textContent = CONTEXTUAL_THINKING_STATUS.openingGreeting.hint;
  }
  avatar.setState("thinking", CONTEXTUAL_THINKING_STATUS.openingGreeting.badge);
  try {
    const res = await apiJson<{
      skipped?: boolean;
      spoken_message?: string;
      audio_url?: string | null;
    }>(`/api/meetings/${meetingId}/greet`, {
      method: "POST",
      signal: meetingSession.currentSignal,
      body: JSON.stringify({
        facilitator_id: currentAnnouncerPreset,
        speaker_id: getCurrentVoiceSpeakerId(),
      }),
    });
    if (!meetingSession.isCurrent(sessionToken, meetingId)) return;
    if (res.skipped || !res.spoken_message) {
      localVoiceActionInFlight = false;
      avatar.setState("idle");
      syncMicButtonUi();
      if (fromStartButton) renderAgendaHud();
      return;
    }
    if (fromStartButton) {
      hasStartedDialogue = true;
      emptyAgendaGreetingStarted = true;
      renderAgendaHud();
    }
    await playFacilitatorVoice(
      res.spoken_message,
      res.audio_url || null,
      () => {
        if (!meetingSession.isCurrent(sessionToken, meetingId)) return;
        localVoiceActionInFlight = false;
        syncMicButtonUi();
        if (listeningController.shouldAutoRestart()) {
          scheduleContinuousVoiceRestart(sessionToken, meetingId, 0);
        }
      },
      sessionToken,
      meetingId,
    );
  } catch (err) {
    if (!meetingSession.isCurrent(sessionToken, meetingId) || isAbortError(err)) return;
    localVoiceActionInFlight = false;
    avatar.setState("idle");
    syncMicButtonUi();
    if (fromStartButton) {
      renderAgendaHud();
      showToast((err as Error).message, "error");
    }
    if (listeningController.shouldAutoRestart()) {
      scheduleContinuousVoiceRestart(sessionToken, meetingId, 150);
    }
  }
}

async function enterMeetingStage(meetingId: string): Promise<void> {
  stopActiveAudioAndSockets();
  closeMeetingDialogs();
  hasStartedDialogue = false;
  emptyAgendaGreetingStarted = false;
  $<HTMLElement>("authView").hidden = true;
  $<HTMLElement>("lobbyView").hidden = true;
  $<HTMLElement>("appView").hidden = false;

  if (!avatarMounted) {
    await avatar.mount($<HTMLElement>("avatarMount"));
    avatarMounted = true;
  }
  avatar.setActive?.(true);
  await refreshHealth();
  await selectMeeting(meetingId);

  if (currentMeetingId !== meetingId) return;

  $<HTMLParagraphElement>("userHeardText").hidden = true;
  setSubtitleText(
    currentMeeting?.status === "completed"
      ? "この会議は完了済みです。右のボード・ログから記録内容を確認できます。"
      : "",
  );
  $<HTMLParagraphElement>("voiceTalkHint").textContent = buildDefaultVoiceHint();
}

async function startOrStopVoiceConversation(isAutoRestart = false): Promise<void> {
  if (echoGateActive || isCurrentMeetingLocked() || !currentMeetingId) return;

  const hint = $<HTMLParagraphElement>("voiceTalkHint");
  const heardLine = $<HTMLParagraphElement>("userHeardText");

  if (!isAutoRestart && voiceTalkRecorder && voiceTalkRecorder.state === "recording") {
    listeningController.requestManualStop();
    meetingSession.clearTimer(continuousRestartTimer);
    continuousRestartTimer = null;
    voiceTalkRecorder.stop();
    return;
  }

  if (isAutoRestart) {
    if (!listeningController.shouldAutoRestart() || localVoiceActionInFlight || voiceTalkRecorder) {
      return;
    }
  } else {
    listeningController.beginListeningSession();
  }

  const sessionToken = meetingSession.currentToken;
  const targetMeetingId = currentMeetingId;
  const signal = meetingSession.currentSignal;

  try {
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    if (
      !meetingSession.isCurrent(sessionToken, targetMeetingId) ||
      (isAutoRestart && !listeningController.shouldAutoRestart())
    ) {
      stream.getTracks().forEach((t) => t.stop());
      return;
    }

    const audioCtx = new AudioContext();
    await audioCtx.resume();
    if (!meetingSession.isCurrent(sessionToken, targetMeetingId)) {
      audioCtx.close().catch(() => {});
      stream.getTracks().forEach((t) => t.stop());
      return;
    }

    const source = audioCtx.createMediaStreamSource(stream);
    const analyser = audioCtx.createAnalyser();
    analyser.fftSize = 1024;
    source.connect(analyser);
    const pcm = new Float32Array(analyser.fftSize);

    const chunks: BlobPart[] = [];
    const rec = new MediaRecorder(stream);
    voiceTalkRecorder = rec;

    let hasSpoken = false;
    let timedOutSilence = false;
    let silenceStart = 0;
    const recordStartedAt = performance.now();
    let monitorTimer = 0;
    let cancelled = false;

    const stopMonitor = () => {
      if (monitorTimer) {
        window.clearInterval(monitorTimer);
        monitorTimer = 0;
      }
      audioCtx.close().catch(() => {});
      stream.getTracks().forEach((t) => t.stop());
    };

    const unregisterCancel = meetingSession.registerCancelable(() => {
      cancelled = true;
      stopMonitor();
      if (rec.state === "recording") {
        try {
          rec.stop();
        } catch {
          // ignore stop error during teardown
        }
      }
      if (voiceTalkRecorder === rec) {
        voiceTalkRecorder = null;
      }
    });

    monitorTimer = window.setInterval(() => {
      if (cancelled || !meetingSession.isCurrent(sessionToken, targetMeetingId)) {
        stopMonitor();
        if (rec.state === "recording") {
          try {
            rec.stop();
          } catch {
            // ignore
          }
        }
        return;
      }
      if (rec.state !== "recording") return;
      analyser.getFloatTimeDomainData(pcm);
      let sumSq = 0;
      for (let i = 0; i < pcm.length; i += 1) {
        sumSq += pcm[i] * pcm[i];
      }
      const rms = Math.sqrt(sumSq / pcm.length);
      const now = performance.now();

      if (rms > 0.015) {
        hasSpoken = true;
        silenceStart = 0;
        hint.textContent = "🗣️ 聞き取り中...（話し終えて1秒ほど待つと自動送信します）";
      } else if (hasSpoken) {
        if (silenceStart === 0) {
          silenceStart = now;
        } else if (now - silenceStart > 1200) {
          rec.stop();
        }
      } else if (now - recordStartedAt > 8000) {
        timedOutSilence = true;
        rec.stop();
      }
    }, 100);

    rec.ondataavailable = (ev) => {
      if (!cancelled && ev.data.size > 0) chunks.push(ev.data);
    };

    rec.onstop = async () => {
      unregisterCancel();
      stopMonitor();
      if (voiceTalkRecorder === rec) {
        voiceTalkRecorder = null;
      }
      listeningController.setRecording(false);
      if (cancelled || !meetingSession.isCurrent(sessionToken, targetMeetingId)) {
        return;
      }

      const stoppedByEchoGateWithoutSpeech = echoGateActive && !hasSpoken;
      const stoppedManuallyWithoutSpeech = listeningController.isManualStopped && !hasSpoken;
      if (
        timedOutSilence ||
        chunks.length === 0 ||
        stoppedManuallyWithoutSpeech ||
        stoppedByEchoGateWithoutSpeech
      ) {
        if (!echoGateActive) {
          avatar.setState("idle");
        }
        syncMicButtonUi();
        if (stoppedByEchoGateWithoutSpeech) {
          return;
        }
        if (
          timedOutSilence &&
          !localVoiceActionInFlight &&
          listeningController.shouldAutoRestart()
        ) {
          scheduleContinuousVoiceRestart(sessionToken, targetMeetingId, 150);
          return;
        }
        hint.hidden = false;
        hint.textContent = listeningController.isManualStopped
          ? buildDefaultVoiceHint()
          : "音声が検出されませんでした。「会議の聴取を開始」を押して話しかけてください。";
        return;
      }

      hasStartedDialogue = true;
      localVoiceActionInFlight = true;
      listeningController.setInFlightVoiceRequest(true);
      avatar.setState("thinking", CONTEXTUAL_THINKING_STATUS.voiceProcessing.badge);
      syncMicButtonUi();
      hint.hidden = false;
      hint.textContent =
        currentResponseMode === "always"
          ? "🧠 音声認識 ＆ AI返答を作成中..."
          : CONTEXTUAL_THINKING_STATUS.voiceProcessing.hint;

      const expectReply = listeningController.isFollowUpWindowActive(Date.now());
      const blob = new Blob(chunks, { type: rec.mimeType || "audio/webm" });
      const fd = new FormData();
      fd.append("file", blob, "voice-talk.webm");
      fd.append(
        "remaining_minutes",
        String(Number($<HTMLInputElement>("remainingInput").value) || 15),
      );
      fd.append("model", $<HTMLInputElement>("modelInput").value.trim());
      fd.append("use_mock", String(shouldUseMock()));
      fd.append("facilitator_id", currentAnnouncerPreset);
      fd.append("response_mode", currentResponseMode);
      fd.append("speaker_id", String(getCurrentVoiceSpeakerId()));
      fd.append("expect_reply", String(expectReply));

      try {
        const res = await apiJson<{
          skipped: boolean;
          retry_message?: string;
          replied?: boolean;
          listen_only?: boolean;
          scribe_pending?: boolean;
          is_summary?: boolean;
          transcribed_text: string;
          utterance?: Utterance;
          spoken_message?: string;
          next_focus?: string;
          next_actions?: string[];
          markdown_report?: string;
          audio_url?: string | null;
          board?: BoardMap;
          agenda_state?: AgendaState;
          facilitator_name?: string;
          summary_meta?: SummaryMetaInfo;
        }>(`/api/meetings/${targetMeetingId}/voice-chat`, {
          method: "POST",
          body: fd,
          signal,
        });

        if (cancelled || !meetingSession.isCurrent(sessionToken, targetMeetingId)) {
          return;
        }

        if (res.skipped || !res.transcribed_text) {
          listeningController.setInFlightVoiceRequest(false);
          localVoiceActionInFlight = false;
          avatar.setState("idle");
          syncMicButtonUi();
          const retryMsg = res.retry_message;
          if (retryMsg) {
            hint.hidden = false;
            hint.textContent = retryMsg;
            showToast(retryMsg, "info", 6000);
          }
          if (listeningController.shouldAutoRestart()) {
            scheduleContinuousVoiceRestart(sessionToken, targetMeetingId, retryMsg ? 600 : 150);
            return;
          }
          if (!retryMsg) {
            hint.hidden = false;
            hint.textContent = listeningController.isManualStopped
              ? buildDefaultVoiceHint()
              : "無音のためスキップしました。もう一度話しかけてください。";
          }
          return;
        }

        listeningController.consumeFollowUpWindow();

        const isListenOnly = res.listen_only === true || res.replied === false;
        heardLine.hidden = false;
        heardLine.textContent = isListenOnly
          ? `📝 記録のみ: 「${res.transcribed_text}」`
          : `あなた: 「${res.transcribed_text}」`;

        if (res.utterance) {
          appendUtteranceLocal(res.utterance);
        }
        if (res.board) {
          currentBoard = res.board;
          renderBoard(currentBoard);
        }
        if (res.agenda_state) {
          applyAgendaState(res.agenda_state);
        }

        if (isListenOnly) {
          listeningController.setInFlightVoiceRequest(false);
          localVoiceActionInFlight = false;
          avatar.setState("idle");
          syncMicButtonUi();
          const surname = res.facilitator_name || getCurrentAnnouncerInfo().surname;
          hint.hidden = false;
          hint.textContent = res.scribe_pending
            ? `📝 文字起こしを記録しました（裏で議事ボードを整理中／「${surname}さん」と呼びかけると音声で回答します）`
            : `📝 議事ボードへ記録しました（「${surname}さん」と呼びかけると音声で回答します）`;
          if (listeningController.shouldAutoRestart()) {
            scheduleContinuousVoiceRestart(sessionToken, targetMeetingId, 150);
          }
          return;
        }

        if (res.is_summary && currentMeeting) {
          meetingSummarizing = false;
          currentMeeting.status = "completed";
          currentMeeting.summary_markdown = res.markdown_report || "";
          applyMeetingEditableState();
          const summaryNotice = extractSummaryNotice(res.summary_meta);
          openReportModal(
            res.markdown_report || "",
            res.next_actions,
            currentBoard,
            summaryNotice,
          );
          if (summaryNotice) {
            showToast(summaryNotice, "info", 7000);
          }
        }

        listeningController.setInFlightVoiceRequest(false);
        hint.textContent = "🔊 AIファシリテーターが発話中...";
        await playFacilitatorVoice(
          res.spoken_message || "",
          res.audio_url || null,
          () => {
            if (!meetingSession.isCurrent(sessionToken, targetMeetingId)) return;
            localVoiceActionInFlight = false;
            syncMicButtonUi();
            if (listeningController.shouldAutoRestart()) {
              scheduleContinuousVoiceRestart(sessionToken, targetMeetingId, 0);
            }
          },
          sessionToken,
          targetMeetingId,
        );
      } catch (err) {
        if (cancelled || !meetingSession.isCurrent(sessionToken, targetMeetingId) || isAbortError(err)) {
          return;
        }
        listeningController.setInFlightVoiceRequest(false);
        localVoiceActionInFlight = false;
        syncMicButtonUi();
        avatar.setState("idle");
        const errMsg = err instanceof Error ? err.message : String(err);
        hint.hidden = false;
        hint.textContent = errMsg;
        showToast(errMsg, "error", 10000);
      }
    };

    rec.start();
    listeningController.setRecording(true);
    avatar.setState("listening");
    syncMicButtonUi();
    hint.hidden = false;
    const activeSurname = getCurrentAnnouncerInfo().surname;
    hint.textContent = listeningController.isFollowUpWindowActive(Date.now())
      ? buildVoiceFollowUpHint()
      : buildVoiceListeningHint(activeSurname, currentResponseMode);
  } catch {
    listeningController.setRecording(false);
    if (isAutoRestart) {
      listeningController.requestManualStop();
    }
    if (meetingSession.isCurrent(sessionToken, targetMeetingId)) {
      syncMicButtonUi();
      showToast("マイクの使用をブラウザで「許可」してください。", "error");
    }
  }
}

function bindEvents(): void {
  installDialogLightDismissFallback();

  // SCR-01: ログインフォーム
  const passInput = $<HTMLInputElement>("current-password");
  const togglePassBtn = $<HTMLButtonElement>("togglePasscodeBtn");
  const loginError = $<HTMLParagraphElement>("login-error");
  const loginSubmitBtn = $<HTMLButtonElement>("loginSubmitBtn");

  passInput.addEventListener("input", () => {
    loginError.hidden = true;
  });

  togglePassBtn.addEventListener("click", () => {
    const showing = passInput.type === "text";
    passInput.type = showing ? "password" : "text";
    togglePassBtn.setAttribute("aria-pressed", String(!showing));
    togglePassBtn.textContent = showing ? "表示" : "隠す";
  });

  $<HTMLFormElement>("loginForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    loginError.hidden = true;
    loginSubmitBtn.disabled = true;
    try {
      await apiJson("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ passcode: passInput.value }),
      });
      passInput.value = "";
      await enterLobbyView();
    } catch (err) {
      loginError.textContent = (err as Error).message;
      loginError.hidden = false;
      passInput.focus();
    } finally {
      loginSubmitBtn.disabled = false;
    }
  });

  // SCR-02: 会議ロビーイベント
  const lobbyProjectSel = $<HTMLSelectElement>("lobbyProjectSelect");
  const lobbyTitleInput = $<HTMLInputElement>("lobbyMeetingTitle");

  lobbyProjectSel.addEventListener("change", () => {
    updateCarryOverHintForProject(lobbyProjectSel.value, true);
  });

  $<HTMLSelectElement>("lobbyFilterProjectSelect").addEventListener("change", renderLobbyMeetings);

  document.querySelectorAll<HTMLInputElement>('input[name="duration_minutes"]').forEach((radio) => {
    radio.addEventListener("change", updateLobbyAgendaTotal);
  });

  $<HTMLButtonElement>("addAgendaRowBtn").addEventListener("click", () => {
    lobbyAgendaDraft.push({ title: "", allocated_minutes: 10, goal: "" });
    renderLobbyAgendaBuilder();
    const newInput = document.querySelector<HTMLInputElement>(
      `input[name="agenda_title_${lobbyAgendaDraft.length - 1}"]`,
    );
    newInput?.focus();
  });

  $<HTMLButtonElement>("agendaDistributeBtn").addEventListener("click", () => {
    distributeLobbyAgendaMinutes();
    showToast("予定時間に合わせて各議題を均等配分しました。", "info");
  });

  $<HTMLButtonElement>("agendaTemplateBtn").addEventListener("click", () => {
    applyLobbyAgendaTemplate();
    showToast("定番アジェンダテンプレートを適用しました。", "info");
  });

  $<HTMLButtonElement>("insertCarryOverAgendaBtn").addEventListener("click", () => {
    if (!lobbyAgendaDraft.some((it) => it.title.includes("前回持ち越し"))) {
      lobbyAgendaDraft.unshift({
        title: "前回持ち越し事項の確認",
        allocated_minutes: 10,
        goal: "素材待ち・未決定事項のステータスを確認する",
      });
      renderLobbyAgendaBuilder();
      updateCarryOverHintForProject(lobbyProjectSel.value, false);
      showToast("前回持ち越し確認を先頭議題に追加しました。", "info");
    }
  });

  $<HTMLFormElement>("lobbyCreateMeetingForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const startBtn = $<HTMLButtonElement>("lobbyStartMeetingBtn");
    const projectId = lobbyProjectSel.value.trim();
    if (!projectId) {
      showToast("対象案件を選択してください。", "error");
      lobbyProjectSel.focus();
      return;
    }
    const title = lobbyTitleInput.value.trim();
    if (!title) {
      showToast("会議タイトルを入力してください。", "error");
      lobbyTitleInput.focus();
      return;
    }

    const validAgendaItems: AgendaItemInput[] = [];
    for (let idx = 0; idx < lobbyAgendaDraft.length; idx += 1) {
      const item = lobbyAgendaDraft[idx];
      const itemTitle = item.title.trim();
      if (!itemTitle) continue;
      const mins = Number(item.allocated_minutes);
      if (!Number.isInteger(mins) || mins < 1 || mins > 240) {
        const minInput = document.querySelector<HTMLInputElement>(
          `input[name="agenda_minutes_${idx}"]`,
        );
        if (minInput) {
          minInput.setAttribute("aria-invalid", "true");
          minInput.focus();
        }
        showToast(`議題「${itemTitle}」の時間は1〜240分の整数で入力してください。`, "error");
        return;
      }
      validAgendaItems.push({
        title: itemTitle,
        allocated_minutes: mins,
        goal: item.goal.trim(),
      });
    }

    const durationMinutes =
      validAgendaItems.length > 0
        ? validAgendaItems.reduce((sum, item) => sum + item.allocated_minutes, 0)
        : getSelectedDurationMinutes();

    startBtn.disabled = true;
    try {
      const carryOverCallout = document.getElementById("lobbyCarryOverCallout") as HTMLElement | null;
      const shouldCarryOver =
        Boolean(!carryOverCallout?.hidden) && $<HTMLInputElement>("lobbyCarryOverCheck").checked;
      const res = await apiJson<{ meeting: MeetingSummaryInfo }>("/api/meetings", {
        method: "POST",
        body: JSON.stringify({
          project_id: projectId,
          title,
          agenda: $<HTMLTextAreaElement>("lobbyMeetingAgenda").value.trim(),
          duration_minutes: durationMinutes,
          carry_over: shouldCarryOver,
          agenda_items: validAgendaItems,
        }),
      });
      resetLobbyCreateForm();
      await enterMeetingStage(res.meeting.id);
      if (currentMeetingId === res.meeting.id && !isCurrentMeetingCompleted()) {
        listeningController.enableHandsFreeSession();
        if (listeningController.shouldAutoRestart()) {
          scheduleContinuousVoiceRestart(meetingSession.currentToken, res.meeting.id, 300);
        }
      }
      showToast("会議室モニターを開始しました。", "success");
    } catch (err) {
      showToast((err as Error).message, "error");
    } finally {
      startBtn.disabled = false;
    }
  });

  // MDL-03: 新規案件作成モーダル
  const newProjectDialog = $<HTMLDialogElement>("newProjectDialog");
  $<HTMLButtonElement>("openNewProjectBtn").addEventListener("click", () => {
    newProjectDialog.showModal();
    $<HTMLInputElement>("newProjectName").focus();
  });
  $<HTMLButtonElement>("cancelNewProjectBtn").addEventListener("click", () => {
    newProjectDialog.close();
  });
  $<HTMLFormElement>("newProjectForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const submitBtn = $<HTMLButtonElement>("submitNewProjectBtn");
    const nameInput = $<HTMLInputElement>("newProjectName");
    const clientInput = $<HTMLInputElement>("newProjectClient");
    const name = nameInput.value.trim();
    if (!name) {
      showToast("案件名を入力してください。", "error");
      nameInput.focus();
      return;
    }

    submitBtn.disabled = true;
    try {
      const res = await apiJson<{ project: ProjectInfo }>("/api/projects", {
        method: "POST",
        body: JSON.stringify({
          name,
          client_name: clientInput.value.trim(),
        }),
      });
      nameInput.value = "";
      clientInput.value = "";
      newProjectDialog.close();
      await loadLobbyData(res.project.id);
      showToast(`案件「${res.project.name}」を登録しました。`, "success");
    } catch (err) {
      showToast((err as Error).message, "error");
    } finally {
      submitBtn.disabled = false;
    }
  });

  // ログアウト（ロビー／設定ドロワー共通）
  const handleLogout = async () => {
    try {
      await apiJson("/api/auth/logout", { method: "POST" });
    } catch {
      // ignore
    }
    const settingsDrawer = $<HTMLDialogElement>("settingsDrawer");
    if (settingsDrawer.open) settingsDrawer.close();
    showAuthView();
  };
  $<HTMLButtonElement>("lobbyLogoutBtn").addEventListener("click", handleLogout);
  $<HTMLButtonElement>("logoutBtn").addEventListener("click", handleLogout);

  // SCR-03: ロビー戻り導線（未完了会議は破棄確認）
  const leaveMeetingDialog = $<HTMLDialogElement>("leaveMeetingDialog");
  const confirmLeaveBtn = $<HTMLButtonElement>("confirmLeaveMeetingBtn");
  const cancelLeaveBtn = $<HTMLButtonElement>("cancelLeaveMeetingBtn");

  const goBackToLobby = (preferredProjectId?: string) => {
    const settingsDrawer = $<HTMLDialogElement>("settingsDrawer");
    if (settingsDrawer.open) settingsDrawer.close();
    if (!currentMeetingId || isCurrentMeetingCompleted()) {
      void enterLobbyView(preferredProjectId);
      return;
    }
    if (isCurrentMeetingSummarizing()) {
      showToast("現在、議事録を確定中です。確定完了までお待ちください。", "error");
      return;
    }
    pendingLeaveProjectId = preferredProjectId;
    leaveMeetingDialog.showModal();
  };

  cancelLeaveBtn.addEventListener("click", () => {
    pendingLeaveProjectId = undefined;
    leaveMeetingDialog.close();
  });

  confirmLeaveBtn.addEventListener("click", async () => {
    const targetMeetingId = currentMeetingId;
    const nextProjectId = pendingLeaveProjectId;
    if (!targetMeetingId) {
      leaveMeetingDialog.close();
      await enterLobbyView(nextProjectId);
      return;
    }
    confirmLeaveBtn.disabled = true;
    cancelLeaveBtn.disabled = true;
    stopActiveAudioAndSockets();
    try {
      try {
        await apiJson<{ deleted: boolean }>(`/api/meetings/${targetMeetingId}`, {
          method: "DELETE",
        });
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        if (!msg.includes("見つかりません")) {
          throw err;
        }
      }
      pendingLeaveProjectId = undefined;
      leaveMeetingDialog.close();
      showToast("未完了の会議を破棄してロビーへ戻りました。", "info");
      await enterLobbyView(nextProjectId);
    } catch (err) {
      showToast((err as Error).message, "error");
      try {
        await selectMeeting(targetMeetingId);
      } catch {
        // ignore recovery failure
      }
    } finally {
      confirmLeaveBtn.disabled = false;
      cancelLeaveBtn.disabled = false;
    }
  });

  window.addEventListener("beforeunload", (event) => {
    if (
      !$<HTMLElement>("appView").hidden &&
      Boolean(currentMeetingId) &&
      !isCurrentMeetingCompleted()
    ) {
      event.preventDefault();
      event.returnValue = "";
    }
  });

  $<HTMLButtonElement>("backToLobbyBtn").addEventListener("click", () => goBackToLobby());
  $<HTMLButtonElement>("drawerBackToLobbyBtn").addEventListener("click", () => goBackToLobby());
  $<HTMLButtonElement>("bannerCreateNextBtn").addEventListener("click", () =>
    goBackToLobby(currentProjectId),
  );

  $<HTMLButtonElement>("bannerViewReportBtn").addEventListener("click", () => {
    if (currentMeeting) {
      openReportModal(currentMeeting.summary_markdown, undefined, currentBoard);
    }
  });

  // サイドドロワー開閉
  const boardDrawer = $<HTMLDialogElement>("boardDrawer");
  const logDrawer = $<HTMLDialogElement>("logDrawer");
  const settingsDrawer = $<HTMLDialogElement>("settingsDrawer");
  const agendaDrawer = $<HTMLDialogElement>("agendaDrawer");

  $<HTMLButtonElement>("openBoardDrawerBtn").addEventListener("click", () => boardDrawer.showModal());
  $<HTMLButtonElement>("liveOpenBoardBtn").addEventListener("click", () => boardDrawer.showModal());
  $<HTMLButtonElement>("liveAddBoardBtn").addEventListener("click", () => openBoardItemModal());
  $<HTMLButtonElement>("openLogDrawerBtn").addEventListener("click", () => logDrawer.showModal());
  $<HTMLButtonElement>("inlineOpenLogBtn").addEventListener("click", () => logDrawer.showModal());
  $<HTMLButtonElement>("openSettingsDrawerBtn").addEventListener("click", () => settingsDrawer.showModal());
  $<HTMLButtonElement>("openAgendaDrawerBtn").addEventListener("click", () => {
    renderAgendaDrawer();
    agendaDrawer.showModal();
  });
  $<HTMLButtonElement>("hudOpenAgendaBtn").addEventListener("click", () => {
    renderAgendaDrawer();
    agendaDrawer.showModal();
  });

  // アジェンダ・タイムキーパー操作
  const autoCheck = $<HTMLInputElement>("autoFacilitateCheck");
  autoFacilitateEnabled = autoCheck.checked;
  autoCheck.addEventListener("change", () => {
    autoFacilitateEnabled = autoCheck.checked;
    if (!autoFacilitateEnabled) {
      pendingAutoNotify = null;
    }
    showToast(
      autoFacilitateEnabled
        ? "アジェンダ時間に応じた自動声かけを ON にしました。"
        : "アジェンダ自動声かけを OFF にしました（タイマー表示のみ継続）。",
      "info",
    );
  });

  $<HTMLInputElement>("modelInput").addEventListener("input", () => {
    renderRoleModelsSummary();
  });

  $<HTMLButtonElement>("agendaStartBtn").addEventListener("click", () => {
    if (currentAgendaState && currentAgendaState.total_count > 0) {
      void runAgendaCommand("start", { speak: true });
    } else if (currentMeetingId) {
      void speakStartupGreeting(currentMeetingId, { fromStartButton: true });
    }
  });
  $<HTMLButtonElement>("agendaPauseBtn").addEventListener("click", () => {
    void runAgendaCommand("pause-toggle");
  });
  $<HTMLButtonElement>("agendaExtendBtn").addEventListener("click", () => {
    void runAgendaCommand("extend", { add_minutes: 5, speak: false });
  });
  $<HTMLButtonElement>("agendaNextBtn").addEventListener("click", () => {
    void runAgendaCommand("next", { skip_current: false, speak: true });
  });

  const applyAnnouncerPreset = (preset: AnnouncerPresetId, persist = true) => {
    currentAnnouncerPreset = preset;
    if (persist) {
      window.localStorage.setItem(ANNOUNCER_PRESET_STORAGE_KEY, preset);
    }
    avatar.setAnnouncerPreset?.(preset);
    const drawerSelect = document.getElementById("announcerPresetSelect") as HTMLSelectElement | null;
    if (drawerSelect && drawerSelect.value !== preset) {
      drawerSelect.value = preset;
    }
    document
      .querySelectorAll<HTMLInputElement>('input[name="announcer_preset"]')
      .forEach((radio) => {
        radio.checked = radio.value === preset;
      });
    updateResponseModeHint();
    syncVoiceSpeakerSelect();
  };

  const savedAnnouncer = window.localStorage.getItem(
    ANNOUNCER_PRESET_STORAGE_KEY,
  ) as AnnouncerPresetId | null;
  if (savedAnnouncer === "hinata" || savedAnnouncer === "asakura" || savedAnnouncer === "minase") {
    applyAnnouncerPreset(savedAnnouncer, false);
  } else {
    applyAnnouncerPreset("hinata", false);
  }

  const modeSelect = $<HTMLSelectElement>("modeSelect");
  const savedAiMode = normalizeAiExecutionMode(
    window.localStorage.getItem(AI_MODE_STORAGE_KEY),
  );
  modeSelect.value = savedAiMode;
  updateAiModeBadges();
  modeSelect.addEventListener("change", () => {
    const mode = normalizeAiExecutionMode(modeSelect.value);
    window.localStorage.setItem(AI_MODE_STORAGE_KEY, mode);
    updateAiModeBadges();
    const status = resolveAiModeStatus(mode, ollamaConnected);
    showToast(status.detailHint, status.isConnectionError ? "error" : "info");
  });

  const responseModeSelect = $<HTMLSelectElement>("responseModeSelect");
  const savedResponseMode = window.localStorage.getItem(
    RESPONSE_MODE_STORAGE_KEY,
  ) as VoiceResponseMode | null;
  if (
    savedResponseMode === "name_only" ||
    savedResponseMode === "name_or_request" ||
    savedResponseMode === "always"
  ) {
    currentResponseMode = savedResponseMode;
  } else {
    currentResponseMode = "name_only";
  }
  responseModeSelect.value = currentResponseMode;
  updateResponseModeHint();
  responseModeSelect.addEventListener("change", () => {
    const mode = responseModeSelect.value as VoiceResponseMode;
    currentResponseMode = mode;
    window.localStorage.setItem(RESPONSE_MODE_STORAGE_KEY, mode);
    updateResponseModeHint();
    const label =
      mode === "name_only"
        ? `「${getCurrentAnnouncerInfo().surname}さん」呼びかけ時のみ応答モードにしました。`
        : mode === "name_or_request"
          ? "名前呼び＋直接依頼で応答するモードにしました。"
          : "すべての発言に応答するモードにしました。";
    showToast(label, "info");
  });

  $<HTMLButtonElement>("replayGreetingBtn").addEventListener("click", () => {
    if (!currentMeetingId || isCurrentMeetingCompleted()) return;
    if (settingsDrawer.open) settingsDrawer.close();
    void speakStartupGreeting(currentMeetingId);
  });

  document
    .querySelectorAll<HTMLInputElement>('input[name="announcer_preset"]')
    .forEach((radio) => {
      radio.addEventListener("change", () => {
        if (radio.checked) {
          applyAnnouncerPreset(radio.value as AnnouncerPresetId);
        }
      });
    });

  const announcerPresetSelect = $<HTMLSelectElement>("announcerPresetSelect");
  announcerPresetSelect.addEventListener("change", () => {
    applyAnnouncerPreset(announcerPresetSelect.value as AnnouncerPresetId);
  });

  const voiceSpeakerSelect = $<HTMLSelectElement>("voiceSpeakerSelect");
  voiceSpeakerSelect.addEventListener("change", () => {
    const selectedId = Number(voiceSpeakerSelect.value);
    if (!Number.isNaN(selectedId)) {
      personaVoiceSelections[currentAnnouncerPreset] = selectedId;
      saveVoiceSpeakerSelections();
      const optLabel =
        personaVoicePresets[currentAnnouncerPreset].options.find((o) => o.speaker_id === selectedId)
          ?.label || `話者ID ${selectedId}`;
      showToast(`${getCurrentAnnouncerInfo().surname}さんの声を「${optLabel}」に変更しました。`, "info");
    }
  });

  const previewVoiceBtn = $<HTMLButtonElement>("previewVoiceBtn");
  previewVoiceBtn.addEventListener("click", async () => {
    const speakerId = getCurrentVoiceSpeakerId();
    const preset = currentAnnouncerPreset;
    const sessionToken = meetingSession.currentToken;
    const targetMeetingId = currentMeetingId;
    const previewAbort = new AbortController();
    const unregisterPreviewCancel = meetingSession.registerCancelable(() => {
      previewAbort.abort();
      voicePreviewController.cancel();
    });

    previewVoiceBtn.disabled = true;
    previewVoiceBtn.textContent = "🔊 再生中...";
    try {
      const res = await apiJson<{
        spoken_message: string;
        audio_url: string | null;
      }>("/api/voice/preview", {
        method: "POST",
        signal: previewAbort.signal,
        body: JSON.stringify({
          facilitator_id: preset,
          speaker_id: speakerId,
        }),
      });
      if (
        previewAbort.signal.aborted ||
        (targetMeetingId && !meetingSession.isCurrent(sessionToken, targetMeetingId))
      ) {
        return;
      }
      await voicePreviewController.play(res.audio_url, res.spoken_message);
    } catch (err) {
      if (!isAbortError(err)) {
        showToast((err as Error).message, "error");
      }
    } finally {
      unregisterPreviewCancel();
      previewVoiceBtn.disabled = false;
      previewVoiceBtn.textContent = "🔊 試聴";
    }
  });

  const avatarModeSelect = $<HTMLSelectElement>("avatarModeSelect");
  const savedAvatarMode = window.localStorage.getItem(AVATAR_MODE_STORAGE_KEY) as AvatarRenderMode | null;
  if (
    savedAvatarMode === "auto" ||
    savedAvatarMode === "announcer-25d" ||
    savedAvatarMode === "3d-builtin" ||
    savedAvatarMode === "3d-vrm" ||
    savedAvatarMode === "video" ||
    savedAvatarMode === "svg"
  ) {
    avatarModeSelect.value = savedAvatarMode;
    avatar.setPreferredMode?.(savedAvatarMode);
  }
  avatarModeSelect.addEventListener("change", () => {
    const mode = avatarModeSelect.value as AvatarRenderMode;
    window.localStorage.setItem(AVATAR_MODE_STORAGE_KEY, mode);
    avatar.setPreferredMode?.(mode);
  });

  $<HTMLButtonElement>("soundToggleBtn").addEventListener("click", (e) => {
    soundEnabled = !soundEnabled;
    const btn = e.currentTarget as HTMLButtonElement;
    btn.setAttribute("aria-pressed", String(soundEnabled));
    btn.textContent = soundEnabled ? "🔊 音声読み上げ ON" : "🔇 音声読み上げ OFF";
  });

  $<HTMLButtonElement>("voiceTalkBtn").addEventListener("click", () => {
    startOrStopVoiceConversation();
  });
  $<HTMLInputElement>("continuousTalkCheck").addEventListener("change", (e) => {
    const checked = (e.currentTarget as HTMLInputElement).checked;
    listeningController.setContinuousEnabled(checked);
    if (!checked) {
      meetingSession.clearTimer(continuousRestartTimer);
      continuousRestartTimer = null;
    }
    if (!hasStartedDialogue && !isCurrentMeetingCompleted()) {
      const hint = document.getElementById("voiceTalkHint");
      if (hint) {
        hint.textContent = buildDefaultVoiceHint();
      }
    }
  });

  const triggerFacilitate = async (question: string) => {
    if (!currentMeetingId) return;
    if (isCurrentMeetingCompleted() && !question) {
      showToast("完了済みの会議では残り時間声かけを実行できません。", "error");
      return;
    }
    const sessionToken = meetingSession.currentToken;
    const targetMeetingId = currentMeetingId;
    hasStartedDialogue = true;
    localVoiceActionInFlight = true;
    const hintEl = document.getElementById("voiceTalkHint");
    if (hintEl) {
      hintEl.textContent = CONTEXTUAL_THINKING_STATUS.facilitate.hint;
    }
    avatar.setState("thinking", CONTEXTUAL_THINKING_STATUS.facilitate.badge);
    try {
      const res = await apiJson<{
        spoken_message: string;
        next_focus: string;
        audio_url: string | null;
      }>(`/api/meetings/${targetMeetingId}/facilitate`, {
        method: "POST",
        signal: meetingSession.currentSignal,
        body: JSON.stringify({
          remaining_minutes: Number($<HTMLInputElement>("remainingInput").value) || 15,
          question,
          model: $<HTMLInputElement>("modelInput").value.trim(),
          use_mock: shouldUseMock(),
          facilitator_id: currentAnnouncerPreset,
          speaker_id: getCurrentVoiceSpeakerId(),
        }),
      });
      if (!meetingSession.isCurrent(sessionToken, targetMeetingId)) return;
      await playFacilitatorVoice(
        res.spoken_message,
        res.audio_url,
        () => {
          if (!meetingSession.isCurrent(sessionToken, targetMeetingId)) return;
          localVoiceActionInFlight = false;
          syncMicButtonUi();
          if (listeningController.shouldAutoRestart()) {
            scheduleContinuousVoiceRestart(sessionToken, targetMeetingId, 0);
          }
        },
        sessionToken,
        targetMeetingId,
      );
    } catch (err) {
      if (!meetingSession.isCurrent(sessionToken, targetMeetingId) || isAbortError(err)) return;
      localVoiceActionInFlight = false;
      avatar.setState("idle");
      syncMicButtonUi();
      if (listeningController.shouldAutoRestart()) {
        scheduleContinuousVoiceRestart(sessionToken, targetMeetingId, 150);
      }
      showToast((err as Error).message, "error");
    }
  };

  $<HTMLButtonElement>("timeCheckBtn").addEventListener("click", () => triggerFacilitate(""));

  const openSummarizeOmissionModal = (
    message: string,
    omissions: SuspectedOmissionItem[],
    draftActions: string[],
  ) => {
    $<HTMLElement>("summarizeOmissionMessage").textContent = message;

    const omissionUl = $<HTMLUListElement>("summarizeOmissionList");
    omissionUl.replaceChildren();
    for (const item of omissions) {
      const li = document.createElement("li");
      li.textContent = `[${item.chunk_label}] ${item.action_item}（${item.reason}）`;
      omissionUl.appendChild(li);
    }

    const draftUl = $<HTMLUListElement>("summarizeDraftActionsList");
    draftUl.replaceChildren();
    if (draftActions.length === 0) {
      const emptyLi = document.createElement("li");
      emptyLi.textContent = "（生成されたネクストアクションはありません）";
      draftUl.appendChild(emptyLi);
    } else {
      for (const act of draftActions) {
        const li = document.createElement("li");
        li.textContent = act;
        draftUl.appendChild(li);
      }
    }

    $<HTMLButtonElement>("confirmForceSummarizeBtn").disabled = isCurrentMeetingLocked();
    const dlg = $<HTMLDialogElement>("summarizeOmissionDialog");
    if (!dlg.open) {
      dlg.showModal();
    }
  };

  const executeSummarizeMeeting = async (
    forceComplete = false,
    confirmedDraftId: string | null = null,
  ): Promise<void> => {
    if (!currentMeetingId || isCurrentMeetingLocked()) return;
    const sessionToken = meetingSession.currentToken;
    const targetMeetingId = currentMeetingId;
    hasStartedDialogue = true;
    localVoiceActionInFlight = true;
    meetingSummarizing = true;
    meetingSession.clearTimer(continuousRestartTimer);
    continuousRestartTimer = null;
    if (voiceTalkRecorder && voiceTalkRecorder.state === "recording") {
      try {
        voiceTalkRecorder.stop();
      } catch {
        // ignore stop error when starting summarize
      }
    }
    applyMeetingEditableState();
    const hintEl = document.getElementById("voiceTalkHint");
    if (hintEl) {
      hintEl.textContent = CONTEXTUAL_THINKING_STATUS.summarize.hint;
    }
    avatar.setState("thinking", CONTEXTUAL_THINKING_STATUS.summarize.badge);
    try {
      const res = await apiJson<{
        spoken_closing: string;
        next_actions: string[];
        markdown_report: string;
        audio_url: string | null;
        agenda_state?: AgendaState;
        summary_meta?: SummaryMetaInfo;
      }>(`/api/meetings/${targetMeetingId}/summarize`, {
        method: "POST",
        signal: meetingSession.currentSignal,
        body: JSON.stringify({
          model: $<HTMLInputElement>("modelInput").value.trim(),
          use_mock: shouldUseMock(),
          facilitator_id: currentAnnouncerPreset,
          speaker_id: getCurrentVoiceSpeakerId(),
          force_complete: forceComplete,
          draft_id: forceComplete ? confirmedDraftId : null,
        }),
      });

      if (!meetingSession.isCurrent(sessionToken, targetMeetingId)) return;

      pendingSummaryDraftId = null;
      const omissionDlg = document.getElementById(
        "summarizeOmissionDialog",
      ) as HTMLDialogElement | null;
      if (omissionDlg?.open) {
        omissionDlg.close();
      }

      meetingSummarizing = false;
      if (res.agenda_state) {
        applyAgendaState(res.agenda_state);
      }
      if (currentMeeting) {
        currentMeeting.status = "completed";
        currentMeeting.summary_markdown = res.markdown_report;
      }
      applyMeetingEditableState();
      const summaryNotice = extractSummaryNotice(res.summary_meta);
      openReportModal(
        res.markdown_report,
        res.next_actions,
        currentBoard,
        summaryNotice,
      );
      if (summaryNotice) {
        showToast(summaryNotice, "info", 7000);
      }

      await playFacilitatorVoice(
        res.spoken_closing,
        res.audio_url,
        () => {
          if (meetingSession.isCurrent(sessionToken, targetMeetingId)) {
            localVoiceActionInFlight = false;
          }
        },
        sessionToken,
        targetMeetingId,
      );
      if (meetingSession.isCurrent(sessionToken, targetMeetingId)) {
        showToast("会議を締め、確定議事録を保存しました。", "success");
      }
    } catch (err) {
      if (!meetingSession.isCurrent(sessionToken, targetMeetingId) || isAbortError(err)) return;
      meetingSummarizing = false;
      localVoiceActionInFlight = false;
      avatar.setState("idle");
      applyMeetingEditableState();
      const hold = resolveSummarizeHoldError(err);
      if (hold.isOmissionHold || hold.isDraftStaleHold) {
        pendingSummaryDraftId = hold.draftId;
        openSummarizeOmissionModal(
          hold.toastMessage,
          hold.suspectedOmissions,
          hold.draftNextActions,
        );
      } else {
        pendingSummaryDraftId = null;
      }
      showToast(hold.toastMessage, "error", 7000);
    }
  };

  $<HTMLButtonElement>("summarizeBtn").addEventListener("click", async () => {
    pendingSummaryDraftId = null;
    await executeSummarizeMeeting(false, null);
  });

  const summarizeOmissionDialog = $<HTMLDialogElement>("summarizeOmissionDialog");
  $<HTMLButtonElement>("cancelForceSummarizeBtn").addEventListener("click", () => {
    pendingSummaryDraftId = null;
    summarizeOmissionDialog.close();
  });
  $<HTMLButtonElement>("confirmForceSummarizeBtn").addEventListener("click", async () => {
    const draftIdToConfirm = pendingSummaryDraftId;
    summarizeOmissionDialog.close();
    await executeSummarizeMeeting(true, draftIdToConfirm);
  });

  // MDL-01: ボード手動追加・編集モーダル & MDL-05: 削除競合再確認モーダル
  const deleteBoardConflictDialog = $<HTMLDialogElement>("deleteBoardConflictDialog");
  const confirmDeleteConflictBtn = $<HTMLButtonElement>("confirmDeleteBoardConflictBtn");
  $<HTMLButtonElement>("cancelDeleteBoardConflictBtn").addEventListener("click", () => {
    pendingDeleteConflictItem = null;
    deleteBoardConflictDialog.close();
  });
  confirmDeleteConflictBtn.addEventListener("click", async () => {
    if (!pendingDeleteConflictItem || isCurrentMeetingLocked()) return;
    const targetItem = pendingDeleteConflictItem;
    confirmDeleteConflictBtn.disabled = true;
    try {
      await deleteBoardItem(targetItem);
    } finally {
      confirmDeleteConflictBtn.disabled = isCurrentMeetingLocked();
    }
  });

  const addBoardDialog = $<HTMLDialogElement>("addBoardDialog");
  $<HTMLButtonElement>("openAddBoardItemBtn").addEventListener("click", () => openBoardItemModal());
  $<HTMLButtonElement>("cancelAddBoardBtn").addEventListener("click", () => addBoardDialog.close());
  $<HTMLFormElement>("addBoardForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!currentMeetingId) return;
    const editState = computeMeetingEditUiState(
      isCurrentMeetingCompleted(),
      isCurrentMeetingSummarizing(),
    );
    if (editState.submitGuardMessage) {
      showToast(editState.submitGuardMessage, "error");
      return;
    }
    const sessionToken = meetingSession.currentToken;
    const targetMeetingId = currentMeetingId;
    const contentInput = $<HTMLInputElement>("manualContent");
    const submitBtn = $<HTMLButtonElement>("submitBoardItemBtn");
    const content = contentInput.value.trim();
    if (!content) {
      showToast("項目内容を入力してください。", "error");
      contentInput.focus();
      return;
    }

    submitBtn.disabled = true;
    try {
      const res = await apiJson<{ board: BoardMap }>(
        `/api/meetings/${targetMeetingId}/board-items`,
        {
          method: "PATCH",
          signal: meetingSession.currentSignal,
          body: JSON.stringify({
            item_id: editingBoardItemId,
            category: $<HTMLSelectElement>("manualCategory").value,
            content,
            is_locked: true,
            expected_version: editingBoardItemVersion,
          }),
        },
      );
      if (!meetingSession.isCurrent(sessionToken, targetMeetingId)) return;
      const wasEdit = Boolean(editingBoardItemId);
      editingBoardItemId = null;
      editingBoardItemVersion = null;
      contentInput.value = "";
      const conflictNotice = document.getElementById("addBoardConflictNotice");
      if (conflictNotice) {
        conflictNotice.textContent = "";
        conflictNotice.hidden = true;
      }
      addBoardDialog.close();
      currentBoard = res.board;
      renderBoard(currentBoard);
      showToast(wasEdit ? "ボード項目を更新しました。" : "ボード項目を追加しました。", "success");
    } catch (err) {
      if (!meetingSession.isCurrent(sessionToken, targetMeetingId) || isAbortError(err)) return;
      const resolution = resolveBoardItemSubmitError(
        err,
        editingBoardItemId,
        editingBoardItemVersion,
      );
      if (resolution.isBoardItemConflict) {
        editingBoardItemId = resolution.nextEditingItemId;
        editingBoardItemVersion = resolution.nextEditingItemVersion;
        if (resolution.dialogTitle) {
          $<HTMLHeadingElement>("addBoardDialogTitle").textContent = resolution.dialogTitle;
        }
        if (resolution.submitButtonLabel) {
          submitBtn.textContent = resolution.submitButtonLabel;
        }
        const conflictNotice = document.getElementById("addBoardConflictNotice");
        if (conflictNotice && resolution.conflictNotice) {
          conflictNotice.textContent = resolution.conflictNotice;
          conflictNotice.hidden = false;
        }
        if (resolution.refreshedBoard) {
          currentBoard = resolution.refreshedBoard;
          renderBoard(currentBoard);
        }
        contentInput.focus();
      }
      showToast(resolution.toastMessage, "error");
    } finally {
      submitBtn.disabled = isCurrentMeetingLocked();
    }
  });

  // MDL-02: Markdown保存・コピー
  $<HTMLButtonElement>("downloadMdBtn").addEventListener("click", () => {
    const md = $<HTMLTextAreaElement>("markdownOutput").value;
    const blob = new Blob([md], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `minutes-${new Date().toISOString().slice(0, 10)}.md`;
    a.click();
    URL.revokeObjectURL(url);
    showToast("Markdownファイルをダウンロードしました。", "success");
  });

  $<HTMLButtonElement>("copyMdBtn").addEventListener("click", async (e) => {
    const btn = e.currentTarget as HTMLButtonElement;
    try {
      await navigator.clipboard.writeText($<HTMLTextAreaElement>("markdownOutput").value);
      btn.textContent = "✅ コピー完了";
      showToast("議事録をクリップボードにコピーしました。", "success");
      window.setTimeout(() => {
        btn.textContent = "📋 コピー";
      }, 1500);
    } catch {
      showToast("クリップボードへのコピーに失敗しました。", "error");
    }
  });
}

async function boot(): Promise<void> {
  bindEvents();
  focusLoginPasswordInput();
  try {
    const me = await apiJson<{ authenticated: boolean; app_env?: string }>("/api/auth/me");
    const passcodeHint = document.getElementById("passcode-hint");
    if (passcodeHint && me.app_env === "lan") {
      passcodeHint.textContent = "管理者が設定した共有パスコードを入力してください（LAN共同利用モード）";
    }
    if (me.authenticated) {
      await enterLobbyView();
    } else {
      focusLoginPasswordInput();
    }
  } catch {
    // show login screen
    focusLoginPasswordInput();
  }
}

boot();
