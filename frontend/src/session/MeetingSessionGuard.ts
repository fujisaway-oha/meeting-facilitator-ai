export interface MeetingSessionHandle {
  token: number;
  meetingId: string;
  signal: AbortSignal;
}

/**
 * 会議室ごとの録音・再開タイマー・非同期通信・WebSocket・表示状態の境界を管理するガード。
 * 退室または会議切替時に古いセッションの予約処理と進行中処理を即座に無効化する。
 */
export class MeetingSessionGuard {
  private sessionToken = 0;
  private activeMeetingId = "";
  private abortController: AbortController | null = null;
  private scheduledTimers = new Set<ReturnType<typeof setTimeout>>();
  private cancelCallbacks = new Set<() => void>();

  get currentToken(): number {
    return this.sessionToken;
  }

  get currentMeetingId(): string {
    return this.activeMeetingId;
  }

  get currentSignal(): AbortSignal | undefined {
    return this.abortController?.signal;
  }

  enterSession(meetingId: string): MeetingSessionHandle {
    this.leaveSession();
    this.sessionToken += 1;
    this.activeMeetingId = meetingId;
    this.abortController = new AbortController();
    return {
      token: this.sessionToken,
      meetingId: this.activeMeetingId,
      signal: this.abortController.signal,
    };
  }

  leaveSession(): void {
    this.sessionToken += 1;
    this.activeMeetingId = "";

    const callbacks = Array.from(this.cancelCallbacks);
    this.cancelCallbacks.clear();
    for (const cancel of callbacks) {
      try {
        cancel();
      } catch {
        // ignore cleanup errors on teardown
      }
    }

    for (const timerId of this.scheduledTimers) {
      clearTimeout(timerId);
    }
    this.scheduledTimers.clear();

    if (this.abortController) {
      this.abortController.abort();
      this.abortController = null;
    }
  }

  isCurrent(token: number, meetingId?: string): boolean {
    if (token !== this.sessionToken) return false;
    if (meetingId !== undefined) {
      return meetingId !== "" && this.activeMeetingId === meetingId;
    }
    return this.activeMeetingId !== "";
  }

  registerCancelable(fn: () => void): () => void {
    this.cancelCallbacks.add(fn);
    return () => {
      this.cancelCallbacks.delete(fn);
    };
  }

  scheduleTimer(
    token: number,
    meetingId: string,
    delayMs: number,
    fn: () => void,
  ): ReturnType<typeof setTimeout> | null {
    if (!this.isCurrent(token, meetingId)) return null;
    const timerId = setTimeout(() => {
      this.scheduledTimers.delete(timerId);
      if (!this.isCurrent(token, meetingId)) return;
      fn();
    }, delayMs);
    this.scheduledTimers.add(timerId);
    return timerId;
  }

  clearTimer(timerId: ReturnType<typeof setTimeout> | null): void {
    if (timerId === null) return;
    clearTimeout(timerId);
    this.scheduledTimers.delete(timerId);
  }
}
