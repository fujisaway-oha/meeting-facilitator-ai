# AI会議ファシリテーターシステム 技術要件定義書（Beta v0.5 / Docker対応版）

## 1. システムアーキテクチャ

### 1.1 コンテナ＆ネットワーク全体構成
どのPC（Mac / Windows WSL2 / 一般Linux / 本番GB10 `aarch64`）でも `docker compose` で再現できるよう、アプリケーションと音声合成エンジン（および LAN 共同利用時は Caddy HTTPS リバースプロキシ）を Docker コンテナ化し、永続データ（SQLite・Whisper キャッシュ・設定）をホストボリュームにマウントする。

```mermaid
flowchart TD
    subgraph Room["対面会議室 (同席端末 / モニター)"]
        MicSpk["会議用マイクスピーカー (AEC搭載)"]
        RoomUI["会議進行SPA (Vite + TypeScript)<br/>パスコード認証済セッション"]
    end

    subgraph OfficeLAN["社内LAN / 別端末ブラウザ (APP_ENV=lan)"]
        ViewerUI["社内メンバーPC・タブレットブラウザ<br/>信頼済みルート証明書 + HTTPS/WSS接続"]
    end

    subgraph DockerHost["実行ホストPC (GB10 Linux arm64 / 開発Mac / WSL2 等)"]
        subgraph DockerNet["Docker Compose Network"]
            Caddy["caddy コンテナ (compose.lan.yaml)<br/>HTTPS:443 / tls internal / remote_ip制限"]
            AppContainer["app コンテナ (Python 3.11 + FastAPI)<br/>・環境分離認証 (local / lan)<br/>・静的ビルド済SPA配信<br/>・faster-whisper + Silero VAD<br/>・進行 / 書記キュー / まとめ 3役制御"]
            VVContainer["voicevox コンテナ<br/>VOICEVOX Engine (CPU / Multi-arch)"]
        end

        CaddyVol[("caddy_data / caddy_config<br/>名前付きボリューム (内部CA分離)")]
        DataVol[("./data マウントボリューム<br/>SQLite (WAL) / Whisperキャッシュ / 音声キャッシュ")]
        ConfigVol[("./config マウントボリューム<br/>models.yaml")]
        StaticVol[("./static/models, ./static/videos<br/>VRM / ループ動画 (任意)")]
        OllamaSvc["Ollama 推論基盤 (ホスト常駐)<br/>標準: llama3.1:latest / qwen2.5:14b / gemma3:12b"]
    end

    MicSpk <-->|"音声入出力"| RoomUI
    RoomUI <-->|"HTTP + WS (local: 127.0.0.1:8000)"| AppContainer
    ViewerUI <-->|"HTTPS:443 + WSS (lan)"| Caddy
    Caddy <-->|"reverse_proxy app:8000"| AppContainer
    Caddy <--> CaddyVol
    AppContainer <-->|"HTTP:50021"| VVContainer
    AppContainer <-->|"OLLAMA_BASE_URL"| OllamaSvc
    AppContainer <--> DataVol
    AppContainer -.-> ConfigVol
    AppContainer -.-> StaticVol
```

### 1.2 Docker構成要件（ポータビリティ ＆ 公開範囲分離仕様）
1. **マルチアーキテクチャ対応**：`Dockerfile` のベースイメージには `python:3.11-slim` 等の `linux/amd64`・`linux/arm64` 両対応公式イメージを使用し、ネイティブ依存を最小化する。
2. **3ファイル組み合わせ構成（`compose.yaml` / `compose.gpu.yaml` / `compose.lan.yaml`）**：
   * `compose.yaml`（標準構成・`APP_ENV=local`）：`127.0.0.1:${APP_PORT:-8000}:8000` のみに公開し、Mac や GPU なし PC でも `.env` 不要で起動可能。Whisper は `WHISPER_DEVICE=cpu`（`small` モデル）、Ollama は `http://host.docker.internal:11434`（未接続時は自動/手動でデモモード利用可）を参照。
   * `compose.gpu.yaml`（GB10 / NVIDIA Linux 用オーバーライド）：`deploy.resources.reservations.devices` で NVIDIA GPU を割り当て、`WHISPER_DEVICE=cuda`（`large-v3-turbo` / `float16`）を有効化する。
   * `compose.lan.yaml`（LAN 共同利用用オーバーライド）：`APP_ENV=lan` を強制し、`ports: !reset []` で `app` の平文 HTTP ポート（8000）をホストへ一切公開せず、`deploy/Caddyfile` を用いた `caddy`（`caddy:2-alpine`）が HTTPS（`443`・`tls internal`・`LAN_ALLOWED_CIDRS` による `remote_ip` 制限）で中継する。Caddy の内部 CA 秘密鍵・設定は専用の Docker 名前付きボリューム（`caddy_data` / `caddy_config`）に保持し、`app` の `./data` マウントと分離する。
3. **環境変数テンプレート管理**：リポジトリには機密を含まない `.env.example` を同梱し、環境分離（`APP_ENV`, `APP_PASSCODE`, `APP_SECRET_KEY`）、LAN 公開設定（`LAN_HOST`, `LAN_ALLOWED_CIDRS`, `LAN_HTTPS_PORT`, `LAN_BIND_IP`）、Ollama・VOICEVOX・Whisper 設定を環境変数で注入する。

---

## 2. マルチエージェント ＆ モデル役割仕様（現行 Beta v0.5）

### 2.1 役割分担と実行タイミング
現行実装では、以下の **3役割（進行役・書記役・まとめ役）** を状況に応じて使い分ける構成としている。

| エージェント識別子 | 役割・責務 | 実行タイミング・制御方式 | 標準モデル（`config/models.yaml`） | 設定変更例（軽量PC / 大容量環境） |
| :--- | :--- | :--- | :--- | :--- |
| **`facilitator`**<br>（進行役） | 呼びかけ応答、アジェンダ開始／遷移／延長案内、残り時間警告・超過案内など、VOICEVOX向けの話し言葉（記号なし）を生成 | **表層優先（同期）**：名前呼びかけ／直接依頼／アジェンダ操作／タイマー節目の検知時に実行（実行中は新規バックグラウンド書記を一時待機） | `llama3.1:latest` | `llama3.1:latest` |
| **`scribe`**<br>（書記役） | 発言単位で「決定事項・クライアント要望・素材待ち・未決定事項」の **4配列差分JSON（`add`/`move`/`update`/`remove`）** を抽出し（旧全量形式禁止・最大3回試行）、項目ID・版数を照合して議事ボードを安全更新 | **非同期キュー直列（通常会話）／同期（呼びかけ時）**：発話ごとにデバウンス付きで会議単位に直列実行。ボード反映とジョブ完了記録を同一SQLiteトランザクションで永続化し、再起動後も未処理・失敗分を復元 | `qwen2.5:14b` | 軽量PC: `llama3.1:latest` |
| **`summarizer`**<br>（まとめ役） | 会議終了時の口頭総括、ネクストアクション抽出、確定Markdown議事録生成（入力上限・アクション漏れ検知・下書き一致検証付き） | **会議締め時（`summarize`）**：未完了／失敗書記の完了待機・再試行（フェイルクローズ）後に実行。入力上限超過時は長大ボードを含め分割要約（Map-Reduce）を実施し、未照合候補あり時は `draft_id` 付き下書き確認を要求 | `gemma3:12b` | 軽量PC: `llama3.1:latest`<br>大容量: `qwen2.5:32b` / `gemma4:26b` |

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
        SC-->>BE: 4配列差分JSON (add/move/update/remove) → 版数リベース＋同一TX永続化
        BE-->>UI: WS: board.updated
    else 進行役への呼びかけ / アジェンダ操作
        BE->>FA: foreground_priority 下で音声応答生成
        FA->>VV: /audio_query & /synthesis
        VV-->>BE: WAVデータ返却
        BE-->>UI: WS: facilitator.speak / HTTP応答
        UI->>UI: Echo Gate ON → 音声再生＋口パク → 終了500ms後 Gate OFF
    else 「会議を締める」指示
        BE->>BE: 未完了/失敗の書記ジョブ完了待機・再試行 (フェイルクローズ)
        BE->>SU: 総括＋ネクストアクション生成 (長文時は分割要約・漏れ検知)
        SU-->>BE: 検証通過 (未照合時は draft_id 付き確認) → 議事録確定保存
        BE-->>UI: WS: meeting.completed + 確定議事録モーダル表示
    end
```

---

## 3. 機能要件（Functional Requirements）

### FR-00：環境分離型パスコード認証 ＆ セキュリティ保護
1. **環境モード分離（`APP_ENV=local` / `lan`）**：`local` と `lan` 以外の未定義値では `SecurityConfigError` により起動を停止すること。`local` 時は既定パスコード `1234`・起動ごとの安全な乱数署名鍵自動生成（未設定時）を許容し、`lan` 時は 8 文字以上の環境固有 `APP_PASSCODE`（既定値禁止）および 32 文字以上・多様性 8 種以上の `APP_SECRET_KEY`（既定値禁止）を必須として不備時は起動停止すること。
2. **セッション維持と保護**：認証成功時に署名付き `HttpOnly` Cookie（`SameSite=Lax`、`APP_ENV=lan` 時は `Secure=True`）を発行し、未認証クライアントからの全 REST API（`/api/auth/*` を除く）および WebSocket 接続を `401 Unauthorized` / Close Code `1008` で拒否すること。
3. **定数時間比較 ＆ HTTP セキュリティ防御**：パスコード・署名検証には `hmac.compare_digest` を用い、変更系 API（`POST` / `PUT` / `PATCH` / `DELETE`）に対する `Sec-Fetch-Site` の同一オリジン検証およびセキュリティレスポンスヘッダ（`X-Content-Type-Options: nosniff`, `Cross-Origin-Resource-Policy: same-origin`, `Referrer-Policy: strict-origin-when-cross-origin`）を付与すること。

### FR-01：案件管理・過去会議からの引き継ぎ機能
1. **案件・会議階層管理**：顧客・案件単位で複数回の会議およびアジェンダ項目を紐付けてSQLiteに保存できること。未完了会議の破棄と完了済み会議の保護を行えること。
2. **未解決項目の自動引き継ぎ（Carry-over）**：同一案件で新規会議を開始する際、最新の完了済み会議における未解決項目（「素材待ち」「未決定事項」）を初期ボードへ自動コピーし、「前回からの持ち越し」バッジを表示すること。
3. **過去議事録閲覧**：ロビー画面から過去の確定済み会議の議事録・ボードを閲覧・Markdown保存できること。

### FR-02：対面会議室オーディオ取り込み・自己エコー抑止機能
1. **ローカル文字起こし**：ブラウザの連続録音から送信された音声データを `faster-whisper`（VADフィルタ・ファシリテーター名ヒント付）でローカル文字起こしすること。
2. **自己音声エコー抑止（Self-Voice Gate）**：VOICEVOX音声の再生中および再生終了後 `500ms` はマイク入力を遮断し、AI自身の声を文字起こししないこと。
3. **応答モード切替**：「名前を呼ばれた時のみ」「名前呼び＋直接依頼」「すべての発言」の3モードを切り替えられること。

### FR-03：リアルタイム議事ボード・競合防止・同時編集保護機能
1. **4分類構造化 ＆ 厳格差分スキーマ**：「決定事項 (`decisions`)」「クライアント要望 (`requests`)」「素材待ち (`waiting_materials`)」「未決定事項 (`undecided`)」に整理してリアルタイム表示すること。書記 LLM 応答は `add` / `move` / `update` / `remove` の 4 配列差分スキーマのみを受け付け（旧全量キーは拒否・最大3回試行・失敗時は永続記録）、手動変更が競合した場合はリベースし、`scribe_jobs` 完了更新と同一 SQLite トランザクションで反映すること。
2. **手動編集ロック（`is_locked`）と推論競合リベース**：人間が画面上で追加・修正した項目にはロックフラグを付与し、AI書記推論中に手動削除・修正・保護が行われた場合は、古い書記変更を破棄しつつ新規項目のみ最新ボードへ安全に反映すること。
3. **項目版数による厳格楽観ロック（`board_items.version`）**：既存項目の手動更新（`PATCH`）および削除（`DELETE`）では `expected_version`（1以上の整数、真偽値・小数は `400` で拒否）を必須とし、複数端末で版数不一致または削除済み競合が発生した場合は `409` を返却して先行変更を上書きせず最新内容との比較再編集・新規保存へ誘導すること。

### FR-04：アジェンダ進行 ＆ まとめ出力機能
1. **アジェンダタイムキーパー**：議題ごとの配分時間・ゴールを管理し、開始／次へ／一時停止／延長操作と残り時間警告・超過時の自動声かけを行うこと。
2. **再起動復元と締め前フェイルクローズ保証**：書記ジョブ状態（`scribe_jobs`）を SQLite に永続化し、プロセス再起動後に未処理分を復元し、確定前待機（`ensure_ready_for_summarize`）では失敗分再試行および未完了・失敗・状態不明の残存時に確定を抑止すること。
3. **会議終了まとめ ＆ 下書き一致ガード**：`spoken_closing` と `next_actions` の形式検証、入力文字数上限（`max_input_chars`、長大ボードの分割抽出含む）超過の確定保留、および決定事項・アクション候補漏れ検知（述語の否定・中止表現と連体修飾の区別を含む）を行うこと。未照合候補検知時は `draft_id` と会議状態フィンガープリントに紐づく確認モーダル（`409`）を提示し、確認待ち中に会議内容が更新された場合は `summarizer_draft_stale` で古い確定指示を無効化すること。

### FR-05：全画面スピーカービューHUD・アバター抽象化・動作状態通知
1. **16:9 全画面スピーカービュー構成**：対面会議室の横長モニター（`100dvw × 100dvh`）全体を使い、中央にアバターを大きく表示するビデオ通話風レイアウトとすること。
2. **半透明フローティングHUD ＆ サイドドロワー**：上部メタバー、左側（アジェンダ＋直近文字起こし）、右側（ライブ付箋ボード）、下部（字幕＋通話ドック）、および `<dialog closedby="any">` による4つのサイドドロワー（ボード／全文ログ／設定／アジェンダ）を備えること。
3. **レンダラー抽象化（`AvatarRenderer`）**：2.5D女性アナウンサー（標準）・VRM 3D・ビルトイン Three.js 3D・MP4ループ動画・軽量2D SVGを統一インターフェースで切り替えられること。
4. **AI動作モード表示と設定不備通知**：「自動 / Ollama固定 / デモ固定 × 接続状態」が画面表示・実行挙動ともに一致し、`config/models.yaml` の欠落・構文エラー・必須項目不備および数値項目（`request_timeout_sec` / `keep_alive` / `temperature` / `cooldown_sec` / `silence_wait_ms` / `num_ctx` / `max_input_chars` / `chunk_chars`）の型・範囲不備時は安全な既定値へフォールバックしつつ原因・`fallback_params`・実効モデルを通知すること。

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
| `POST / POST / GET` | `/api/auth/login`・`/api/auth/logout`・`/api/auth/me` | パスコード認証・Cookie発行／破棄・認証状態および `app_env` 確認 |
| `GET` | `/api/health` | Ollama・VOICEVOX・Whisper接続状態、`models_config_status`・役割別モデル確認 |
| `GET / POST` | `/api/projects` | 案件一覧取得・新規案件作成 |
| `GET / POST / GET / DELETE` | `/api/meetings`・`/api/meetings/{id}` | 会議一覧（`project_id`/`status`絞込）・新規作成・詳細取得（`scribe_status`含む）・未完了会議破棄 |
| `POST` | `/api/meetings/{id}/audio` | 録音音声文字起こし → 非同期書記キュー登録 |
| `POST` | `/api/meetings/{id}/voice-chat` | 音声文字起こし → 呼びかけ判定 → 通常時は非同期書記、呼びかけ時は進行／アジェンダ／締め応答 |
| `POST` | `/api/meetings/{id}/utterances` | テキスト発言追加 → 同期書記更新 |
| `PATCH / DELETE` | `/api/meetings/{id}/board-items`・`/{item_id}` | ボード手動追加・更新・削除（更新・削除は `expected_version` 必須・型厳格検証、`409` 競合通知対応） |
| `POST` | `/api/meetings/{id}/agenda/start`・`next`・`pause-toggle`・`extend`・`auto-notify` | アジェンダ進行制御・時間延長・自動警告音声生成 |
| `POST` | `/api/voice/preview`・`/api/meetings/{id}/greet` | 話者ボイス試聴・開会自己紹介生成 |
| `POST` | `/api/meetings/{id}/facilitate` | 進行役AIのオンデマンド声かけ生成 |
| `POST` | `/api/meetings/{id}/summarize` | 未完了書記待機・総括生成（分割要約・漏れ検知・`force_complete`＋`draft_id` 下書き一致ガード）・議事録確定保存 |
| `GET` | `/api/audio/{filename}` | 生成WAV音声キャッシュの配信 |

### 5.2 WebSocket仕様（`/ws/meetings/{meeting_id}`）
* 接続時に認証Cookieを検証し、未認証時は即時クローズ（Close Code `1008`）する。
* `utterance.created`、`board.updated`、`agenda.updated`、`facilitator.speak`、`avatar.state`、`meeting.summarizing`、`meeting.completed`、`scribe.error` イベントをリアルタイム配信する。

---

## 6. ディレクトリ構成

```text
meeting-facilitator-ai/
├── compose.yaml                 # 全PC共通 Docker Compose 定義 (localモード既定)
├── compose.gpu.yaml             # GB10 (NVIDIA GPU) 用オーバーライド定義
├── compose.lan.yaml             # LAN共同利用 (APP_ENV=lan + Caddy HTTPS) オーバーライド定義
├── Dockerfile                   # マルチステージビルド (Frontend build -> FastAPI + Whisper)
├── .env.example                 # 環境変数テンプレート (APP_PASSCODE, APP_SECRET_KEY, LAN_HOST 等)
├── config/
│   └── models.yaml              # 役割別LLMモデル設定 (標準3モデル構成)
├── deploy/
│   └── Caddyfile                # LAN共同利用向け Caddy HTTPS リバースプロキシ設定
├── docs/
│   ├── handover.md              # 開発引き継ぎ書 ＆ 開発ルール (main起点運用)
│   ├── linux-setup.md           # Linux / WSL2 Docker ＋ Ollama 導入手順 (GB10・LAN設定含む)
│   ├── project-plan.md          # 開発計画書 (Beta v0.5 評価方針・モデル構成)
│   ├── requirements.md          # 技術要件定義書
│   └── ui-ux-improvement-plan.md # UI/UX改善計画書 (Beta v0.5 実装完了アーカイブ)
├── static/
│   ├── models/                  # VRM 3Dモデル配置先 (/app/models マウント)
│   └── videos/                  # ループ動画配置先 (/app/videos マウント)
├── backend/
│   ├── main.py                  # FastAPI エントリポイント・WebSocket・セキュリティヘッダ
│   ├── auth.py                  # パスコード認証・署名付きCookie
│   ├── config.py                # 環境分離検証・models.yaml 検証付きローダー
│   ├── db.py                    # SQLite (WAL) スキーマ・リポジトリ
│   ├── agents.py                # 進行・書記(4配列差分)・まとめ(分割要約/漏れ検知) / デモモード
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
