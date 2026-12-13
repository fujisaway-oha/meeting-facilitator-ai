# AI会議ファシリテーターシステム 技術要件定義書（Beta v0.5 / Docker対応版）

## 1. システムアーキテクチャ

### 1.1 コンテナ＆ネットワーク全体構成
どのPC（Mac / Windows WSL2 / 一般Linux / 本番GB10 `aarch64`）でも `docker compose up` で再現できるよう、アプリケーションと音声合成エンジンをDockerコンテナ化し、永続データ（SQLite・設定）をホストボリュームにマウントする。

```mermaid
flowchart TD
    subgraph Room["対面会議室 (同席端末 / モニター)"]
        MicSpk["会議用マイクスピーカー (AEC搭載)"]
        RoomUI["会議進行SPA (Vite + TypeScript)<br/>パスコード認証済セッション"]
    end

    subgraph OfficeLAN["社内LAN / SSHトンネル"]
        ViewerUI["社内メンバーPCブラウザ<br/>パスコード認証 → 過去議事録・残課題閲覧"]
    end

    subgraph DockerHost["実行ホストPC (GB10 Linux arm64 / 開発Mac / WSL2 等)"]
        subgraph DockerNet["Docker Compose Network"]
            AppContainer["app コンテナ (Python 3.11 + FastAPI)<br/>・認証ミドルウェア (簡易パスワード)<br/>・静的ビルド済SPA配信<br/>・faster-whisper + Silero VAD<br/>・進行 / 書記キュー / まとめ 3役制御"]
            VVContainer["voicevox コンテナ<br/>VOICEVOX Engine (CPU / Multi-arch)"]
        end

        DataVol[("./data マウントボリューム<br/>SQLite (WAL) / 音声キャッシュ")]
        ConfigVol[("./config マウントボリューム<br/>models.yaml")]
        OllamaSvc["Ollama 推論基盤 (ホスト常駐)<br/>標準: llama3.1:latest / qwen2.5:14b / gemma3:12b"]
    end

    MicSpk <-->|音声入出力| RoomUI
    RoomUI <-->|HTTP + WebSocket (Cookie認証)| AppContainer
    ViewerUI <-->|HTTP REST API (Cookie認証)| AppContainer
    AppContainer <-->|HTTP:50021| VVContainer
    AppContainer <-->|OLLAMA_BASE_URL| OllamaSvc
    AppContainer <--> DataVol
    AppContainer -.-> ConfigVol
```

### 1.2 Docker構成要件（ポータビリティ仕様）
1. **マルチアーキテクチャ対応**：`Dockerfile` のベースイメージには `python:3.11-slim` 等の `linux/amd64`・`linux/arm64` 両対応公式イメージを使用し、ネイティブ依存を最小化する。
2. **2段構えのComposeファイル**：
   * `compose.yaml`（標準構成）：GPUパススルー設定を持たず、MacやGPUなしPCでもそのまま `docker compose up --build` で起動可能。Whisperは `WHISPER_DEVICE=cpu`（`small` モデル）、Ollamaは `http://host.docker.internal:11434`（未接続時は自動/手動でデモモード利用可）を参照。
   * `compose.gpu.yaml`（GB10 / NVIDIA Linux用オーバーライド）：`deploy.resources.reservations.devices` でNVIDIA GPUを割り当て、`WHISPER_DEVICE=cuda`（`large-v3-turbo` モデル）を有効化する。
3. **環境変数テンプレート管理**：リポジトリには機密を含まない `.env.example` を同梱し、実行環境ごとの差分（パスコード、Ollama接続先、Whisper設定）は環境変数で注入する。

---

## 2. マルチエージェント ＆ モデル役割仕様（現行 Beta v0.5）

### 2.1 役割分担と実行タイミング
現行実装では、以下の **3役割（進行役・書記役・まとめ役）** を状況に応じて使い分ける構成としている。

| エージェント識別子 | 役割・責務 | 実行タイミング・制御方式 | 標準モデル（`config/models.yaml`） | 設定変更例（軽量PC / 大容量環境） |
| :--- | :--- | :--- | :--- | :--- |
| **`facilitator`**<br>（進行役） | 呼びかけ応答、アジェンダ開始／遷移／延長案内、残り時間警告・超過案内など、VOICEVOX向けの話し言葉（記号なし）を生成 | **表層優先（同期）**：名前呼びかけ／直接依頼／アジェンダ操作／タイマー節目の検知時に実行（実行中は新規バックグラウンド書記を一時待機） | `llama3.1:latest` | `llama3.1:latest` |
| **`scribe`**<br>（書記役） | 発言単位で「決定事項・クライアント要望・素材待ち・未決定事項」の差分JSONを抽出し、項目ID・版数を照合して議事ボードを安全更新 | **非同期キュー直列（通常会話）／同期（呼びかけ時）**：発話ごとにデバウンス付きで会議単位に直列実行。ジョブ状態をSQLiteへ永続化し再起動後も復元 | `qwen2.5:14b` | 軽量PC: `llama3.1:latest` |
| **`summarizer`**<br>（まとめ役） | 会議終了時の口頭総括、ネクストアクション抽出、確定Markdown議事録生成（必須項目検証・リトライ付き） | **会議締め時（`summarize`）**：未完了／失敗書記の完了待機・再試行後に実行。入力上限超過時は自動でチャンク分割要約（Map-Reduce）を実施 | `gemma3:12b` | 軽量PC: `llama3.1:latest`<br>大容量: `qwen2.5:32b` / `gemma4:26b` |

> [!NOTE]
> **当初計画からの整理事項**：初期構想では発話ごとの定期チェックを行う「監査役（`auditor`）」および「3並列常駐ワーカー」を想定していましたが、アジェンダ進行管理と非同期書記・まとめ役の連携により要件を満たせるため、**`auditor` は不要として計画・コード既定値から除外**しています。

### 2.2 会議中の実行シーケンス（現行構成）

```mermaid
sequenceDiagram
    participant H as 会議参加者 (マイク)
    participant UI as 進行SPA (ブラウザ)
    participant BE as app コンテナ (FastAPI / Whisper / Queue)
    participant SC as 書記Agent (qwen2.5:14b)
    participant FA as 進行Agent (llama3.1:latest)
    participant SU as まとめAgent (gemma3:12b)
    participant VV as voicevox コンテナ

    H->>UI: 発言（音声）
    UI->>BE: POST /voice-chat (Echo Gate OFF時)
    BE->>BE: faster-whisper文字起こし → utterances & scribe_jobs 保存
    BE-->>UI: WS: utterance.created

    alt 通常会話（呼びかけ対象外）
        BE-->>UI: 即時レスポンス (listen_only=true)
        BE->>SC: 非同期キューで直列実行 (foreground優先時は待機)
        SC-->>BE: 差分JSON (項目ID付き) → 版数照合リベース後 board_items 更新
        BE-->>UI: WS: board.updated
    else 進行役への呼びかけ / アジェンダ操作
        BE->>FA: foreground_priority 下で音声応答生成
        FA->>VV: /audio_query & /synthesis
        VV-->>BE: WAVデータ返却
        BE-->>UI: WS: facilitator.speak / HTTP応答
        UI->>UI: Echo Gate ON → 音声再生＋口パク → 終了500ms後 Gate OFF
    else 「会議を締める」指示
        BE->>BE: 未完了/失敗の書記ジョブ完了待機・再試行
        BE->>SU: 総括＋ネクストアクション生成（長文時は分割要約）
        SU-->>BE: スキーマ検証通過 → 議事録確定保存
        BE-->>UI: WS: meeting.completed + 確定議事録モーダル表示
    end
```

---

## 3. 機能要件（Functional Requirements）

### FR-00：簡易パスワード認証機能（社内LAN保護）
1. **共有パスコード認証**：環境変数 `APP_PASSCODE` で設定した簡易パスワード（PIN／パスフレーズ）の入力画面を提供すること。
2. **セッション維持と保護**：認証成功時に署名付き `HttpOnly` Cookie（`SameSite=Lax`）を発行し、未認証クライアントからの全REST API（`/api/auth/*` を除く）およびWebSocket接続を `401 Unauthorized` / Close Code `1008` で拒否すること。
3. **定数時間比較**：パスコード照合には `hmac.compare_digest` を用い、タイミング攻撃を防止すること。

### FR-01：案件管理・過去会議からの引き継ぎ機能
1. **案件・会議階層管理**：顧客・案件単位で複数回の会議およびアジェンダ項目を紐付けてSQLiteに保存できること。未完了会議の破棄と完了済み会議の保護を行えること。
2. **未解決項目の自動引き継ぎ（Carry-over）**：同一案件で新規会議を開始する際、最新の完了済み会議における未解決項目（「素材待ち」「未決定事項」）を初期ボードへ自動コピーし、「前回からの持ち越し」バッジを表示すること。
3. **過去議事録閲覧**：ロビー画面から過去の確定済み会議の議事録・ボードを閲覧・Markdown保存できること。

### FR-02：対面会議室オーディオ取り込み・自己エコー抑止機能
1. **ローカル文字起こし**：ブラウザの連続録音から送信された音声データを `faster-whisper`（VADフィルタ・ファシリテーター名ヒント付）でローカル文字起こしすること。
2. **自己音声エコー抑止（Self-Voice Gate）**：VOICEVOX音声の再生中および再生終了後 `500ms` はマイク入力を遮断し、AI自身の声を文字起こししないこと。
3. **応答モード切替**：「名前を呼ばれた時のみ」「名前呼び＋直接依頼」「すべての発言」の3モードを切り替えられること。

### FR-03：リアルタイム議事ボード・競合防止・同時編集保護機能
1. **4分類構造化**：「決定事項 (`decisions`)」「クライアント要望 (`requests`)」「素材待ち (`waiting_materials`)」「未決定事項 (`undecided`)」に整理してリアルタイム表示すること。
2. **手動編集ロック（`is_locked`）と推論競合リベース**：人間が画面上で追加・修正した項目にはロックフラグを付与し、AI書記推論中に手動削除・修正・保護が行われた場合は、古い書記変更を破棄しつつ新規項目のみ最新ボードへ安全に反映すること。
3. **項目版数による楽観ロック（`board_items.version`）**：複数端末で同一項目を編集した場合は版数不一致（`409`）を検知し、先行変更を上書きせず最新内容との比較再編集を行えること。削除済み項目への更新競合時も入力内容を保持して新規保存へ誘導すること。

### FR-04：アジェンダ進行 ＆ まとめ出力機能
1. **アジェンダタイムキーパー**：議題ごとの配分時間・ゴールを管理し、開始／次へ／一時停止／延長操作と残り時間警告・超過時の自動声かけを行うこと。
2. **再起動復元と締め前保証**：書記ジョブ状態（`scribe_jobs`）をSQLiteに永続化し、プロセス再起動後に未処理分を復元、失敗分は確定前に再試行・通知すること。
3. **会議終了まとめ**：`spoken_closing` と `next_actions` の形式検証（不正時はリトライ・確定抑止）を行い、長文会議では分割要約と利用者通知を行って確定Markdownを保存すること。

### FR-05：全画面スピーカービューHUD・アバター抽象化・動作状態通知
1. **16:9 全画面スピーカービュー構成**：対面会議室の横長モニター（`100dvw × 100dvh`）全体を使い、中央にアバターを大きく表示するビデオ通話風レイアウトとすること。
2. **半透明フローティングHUD ＆ サイドドロワー**：上部メタバー、左側（アジェンダ＋直近文字起こし）、右側（ライブ付箋ボード）、下部（字幕＋通話ドック）、および `<dialog closedby="any">` による4つのサイドドロワー（ボード／全文ログ／設定／アジェンダ）を備えること。
3. **レンダラー抽象化（`AvatarRenderer`）**：2.5D女性アナウンサー（標準）・VRM 3D・ビルトイン Three.js 3D・MP4ループ動画・軽量2D SVGを統一インターフェースで切り替えられること。
4. **AI動作モード表示と設定不備通知**：「自動 / Ollama固定 / デモ固定 × 接続状態」が画面表示・実行挙動ともに一致し、`config/models.yaml` の欠落・構文エラー・必須項目不備時は既定モデルへフォールバックしつつ原因と実効モデルを通知すること。

---

## 4. データベース設計（SQLite）

SQLiteファイルはDockerボリューム `./data/app.db` に配置し、起動時に `PRAGMA journal_mode=WAL;` と `PRAGMA foreign_keys=ON;` を設定する。

```mermaid
erDiagram
    PROJECTS ||--o{ MEETINGS : "1対多"
    MEETINGS ||--o{ UTTERANCES : "1対多"
    MEETINGS ||--o{ BOARD_ITEMS : "1対多"
    MEETINGS ||--o{ AGENT_RUNS : "1対多"
    MEETINGS ||--o{ MEETING_AGENDA_ITEMS : "1対多"
    MEETINGS ||--o{ SCRIBE_JOBS : "1対多"
    UTTERANCES ||--o| SCRIBE_JOBS : "1対0..1"

    PROJECTS {
        string id PK "UUID"
        string name "案件名"
        string client_name "クライアント名"
        datetime created_at
    }

    MEETINGS {
        string id PK "UUID"
        string project_id FK
        string title "会議タイトル"
        string agenda "アジェンダ補足"
        int duration_minutes "予定時間(分)"
        string status "active / completed"
        string summary_markdown "確定議事録Markdown"
        int board_version "ボード全体版数"
        datetime started_at
        datetime ended_at
    }

    UTTERANCES {
        string id PK "UUID"
        string meeting_id FK
        int seq_no "通し番号"
        string speaker "発話者区分"
        string text "発言テキスト"
        string source "stt / manual"
        datetime created_at
    }

    BOARD_ITEMS {
        string id PK "UUID"
        string meeting_id FK
        string category "decisions / requests / waiting_materials / undecided"
        string content "項目内容"
        boolean is_locked "手動編集ロック"
        string carried_from_meeting_id "引き継ぎ元会議ID(nullable)"
        int version "項目版数(楽観ロック)"
        datetime updated_at
    }

    MEETING_AGENDA_ITEMS {
        string id PK "UUID"
        string meeting_id FK
        int order_index "表示順"
        string title "議題名"
        string goal "ゴール"
        int allocated_minutes "配分時間(分)"
        string status "pending / in_progress / done / skipped"
        int elapsed_seconds "累積経過秒"
        datetime started_at
        datetime ended_at
        datetime paused_at
        datetime warned_at
        datetime overtime_notified_at
    }

    SCRIBE_JOBS {
        string utterance_id PK "FK -> UTTERANCES.id"
        string meeting_id FK
        int seq_no "発言順序"
        string status "pending / processing / done / skipped / failed"
        string model "指定モデル(nullable)"
        boolean use_mock "モックフラグ"
        string last_error "最終エラー"
        datetime created_at
        datetime updated_at
    }

    AGENT_RUNS {
        string id PK "UUID"
        string meeting_id FK
        string agent_role "scribe / facilitator / summarizer"
        string model_name "実行LLMモデル名"
        int latency_ms "応答時間(ms)"
        boolean success "成否"
        datetime created_at
    }
```

---

## 5. インターフェース仕様（REST API ＆ WebSocket）

### 5.1 実装済み主要REST APIエンドポイント

| メソッド | パス | 用途 |
| :--- | :--- | :--- |
| `POST / POST / GET` | `/api/auth/login`・`/api/auth/logout`・`/api/auth/me` | パスコード認証・Cookie発行／破棄・認証状態確認 |
| `GET` | `/api/health` | Ollama・VOICEVOX・Whisper接続状態、`models_config_status`・役割別モデル確認 |
| `GET / POST` | `/api/projects` | 案件一覧取得・新規案件作成 |
| `GET / POST / GET / DELETE` | `/api/meetings`・`/api/meetings/{id}` | 会議一覧（`project_id`/`status`絞込）・新規作成・詳細取得（`scribe_status`含む）・未完了会議破棄 |
| `POST` | `/api/meetings/{id}/audio` | 録音音声文字起こし → 非同期書記キュー登録 |
| `POST` | `/api/meetings/{id}/voice-chat` | 音声文字起こし → 呼びかけ判定 → 通常時は非同期書記、呼びかけ時は進行／アジェンダ／締め応答 |
| `POST` | `/api/meetings/{id}/utterances` | テキスト発言追加 → 同期書記更新 |
| `PATCH / DELETE` | `/api/meetings/{id}/board-items`・`/{item_id}` | ボード手動追加・編集（`expected_version` 楽観ロック対応）・削除 |
| `POST` | `/api/meetings/{id}/agenda/start`・`next`・`pause-toggle`・`extend`・`auto-notify` | アジェンダ進行制御・時間延長・自動警告音声生成 |
| `POST` | `/api/voice/preview`・`/api/meetings/{id}/greet` | 話者ボイス試聴・開会自己紹介生成 |
| `POST` | `/api/meetings/{id}/facilitate` | 進行役AIのオンデマンド声かけ生成 |
| `POST` | `/api/meetings/{id}/summarize` | 未完了書記待機・総括生成（長文時分割要約）・議事録確定保存 |
| `GET` | `/api/audio/{filename}` | 生成WAV音声キャッシュの配信 |

### 5.2 WebSocket仕様（`/ws/meetings/{meeting_id}`）
* 接続時に認証Cookieを検証し、未認証時は即時クローズ（Close Code `1008`）する。
* `utterance.created`、`board.updated`、`agenda.updated`、`facilitator.speak`、`avatar.state`、`meeting.summarizing`、`meeting.completed`、`scribe.error` イベントをリアルタイム配信する。

---

## 6. ディレクトリ構成

```text
meeting-facilitator-ai/
├── compose.yaml                 # 全PC共通 Docker Compose 定義 (Mac / 一般PC / GB10共通)
├── compose.gpu.yaml             # GB10 (NVIDIA GPU) 用オーバーライド定義
├── Dockerfile                   # マルチステージビルド (Frontend build -> FastAPI + Whisper)
├── .env.example                 # 環境変数テンプレート (APP_PASSCODE, OLLAMA_BASE_URL 等)
├── config/
│   └── models.yaml              # 役割別LLMモデル設定 (標準3モデル構成)
├── docs/
│   ├── handover.md              # 開発引き継ぎ書 ＆ 開発ルール (main起点運用)
│   ├── linux-setup.md           # Linux / WSL2 Docker ＋ Ollama 導入手順
│   ├── project-plan.md          # 開発計画書 (Beta v0.5 評価方針・モデル構成)
│   └── requirements.md          # 技術要件定義書
├── backend/
│   ├── main.py                  # FastAPI エントリポイント・WebSocket
│   ├── auth.py                  # 簡易パスワード認証
│   ├── config.py                # 環境変数・models.yaml 検証付きローダー
│   ├── db.py                    # SQLite (WAL) スキーマ・リポジトリ
│   ├── agents.py                # 進行・書記・まとめプロンプト / 分割要約 / デモモード
│   ├── scribe_queue.py          # 非同期書記キュー・優先制御・再起動復元
│   ├── audio.py                 # faster-whisper / Silero VAD / VOICEVOX 連携
│   ├── personas.py              # ファシリテーターペルソナ・声話者プリセット
│   └── requirements.txt
├── frontend/                    # Vite + TypeScript SPA
│   ├── index.html
│   ├── src/
│   │   ├── main.ts              # 画面制御・録音ループ・HUD・ドロワー
│   │   ├── style.css
│   │   ├── api/client.ts        # APIクライアント・ApiError
│   │   ├── avatar/              # AvatarRenderer & 2.5D/VRM/3D/動画/SVG 実装
│   │   ├── lobby/               # ロビーフォーム状態管理
│   │   ├── session/             # セッション保護・編集競合・動作モード表示・サマリー表示
│   │   └── voice/               # 連続聴取状態・音声試聴制御
│   └── tests/                   # Node標準テストスイート
└── tests/                       # バックエンド単体テスト・長時間会議検証スクリプト
```
