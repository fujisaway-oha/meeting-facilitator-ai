export interface ProjectInfo {
  id: string;
  name: string;
  client_name: string;
  created_at: string;
}

export interface BoardItem {
  id: string;
  category: "decisions" | "requests" | "waiting_materials" | "undecided";
  content: string;
  is_locked: boolean;
  carried_over: boolean;
  version?: number;
}

export type BoardMap = Record<BoardItem["category"], BoardItem[]>;
export type BoardCounts = Record<BoardItem["category"], number>;

export interface Utterance {
  id: string;
  seq_no: number;
  speaker: string;
  text: string;
  source: string;
  created_at: string;
}

export interface AgendaItemInput {
  title: string;
  allocated_minutes: number;
  goal: string;
}

export interface AgendaItem {
  id: string;
  meeting_id: string;
  order_index: number;
  title: string;
  goal: string;
  allocated_minutes: number;
  allocated_seconds: number;
  status: "pending" | "in_progress" | "done" | "skipped";
  started_at: string | null;
  ended_at: string | null;
  elapsed_seconds: number;
  actual_seconds: number;
  remaining_seconds: number;
  warning_threshold_seconds: number;
  is_overtime: boolean;
  is_paused: boolean;
  paused_at: string | null;
  warned_at: string | null;
  overtime_notified_at: string | null;
}

export interface AgendaState {
  items: AgendaItem[];
  server_now: string;
  current_item: AgendaItem | null;
  next_item: AgendaItem | null;
  completed_count: number;
  total_count: number;
  total_allocated_minutes: number;
  total_remaining_minutes: number;
  has_started: boolean;
  all_done: boolean;
}

export interface MeetingSummaryInfo {
  id: string;
  project_id: string;
  project_name?: string;
  client_name?: string;
  title: string;
  agenda: string;
  duration_minutes: number;
  status: string;
  summary_markdown: string;
  started_at: string;
  ended_at?: string | null;
  board_counts?: BoardCounts;
  utterance_count?: number;
  agenda_count?: number;
}

export class ApiError extends Error {
  status: number;
  errorCode: string | undefined;
  data: Record<string, unknown>;

  constructor(
    message: string,
    status: number,
    errorCode?: string,
    data: Record<string, unknown> = {},
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.errorCode = errorCode;
    this.data = data;
  }
}

export async function apiJson<T>(path: string, options: RequestInit = {}): Promise<T> {
  const res = await fetch(path, {
    credentials: "same-origin",
    ...options,
    headers: {
      ...(options.body instanceof FormData ? {} : { "Content-Type": "application/json" }),
      ...(options.headers || {}),
    },
  });
  const rawData = await res.json().catch(() => ({}));
  const data =
    rawData && typeof rawData === "object"
      ? (rawData as Record<string, unknown>)
      : {};
  if (!res.ok) {
    const detail = typeof data.detail === "string" ? data.detail : "";
    const errorText = typeof data.error === "string" ? data.error : "";
    const errorCode =
      typeof data.error_code === "string" ? data.error_code : undefined;
    throw new ApiError(
      detail || errorText || `HTTP ${res.status}`,
      res.status,
      errorCode,
      data,
    );
  }
  return data as T;
}
