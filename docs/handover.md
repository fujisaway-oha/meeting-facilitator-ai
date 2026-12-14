# AI会議ファシリテーター 開発引き継ぎ書 ＆ 開発ルール

本書は、対面会議室向けローカルAIシステム「AI会議ファシリテーター（Beta v0.5）」の開発を引き継ぐメンバー向けのオンボーディング資料および開発規約です。

---

## 1. リポジトリ・ブランチ情報

* **GitHubリポジトリ**：https://github.com/fujisaway-oha/meeting-facilitator-ai
* **Clone URL**：`https://github.com/fujisaway-oha/meeting-facilitator-ai.git`
* **ブランチ構成**：
  * `main`：既定・安定版ブランチ（**開発開始時は必ず `main` から作業ブランチを派生**。直接作業・直接push禁止）
  * `feat/*`, `fix/*`, `docs/*`：機能開発・修正・ドキュメント更新用の作業ブランチ（作業完了後、`main` ベースで Pull Request を作成）
* **関連設計ドキュメント（リポジトリ内）**：
  * `docs/project-plan.md`：開発計画書（実用検証フェーズ Beta v0.5 の評価項目・モデル構成）
  * `docs/requirements.md`：技術要件定義書（システム構成・3役仕様・全画面HUD仕様・SQLite ER図・API仕様）
  * `docs/linux-setup.md`：Linux（Ubuntu / WSL2）Docker ＋ Ollama 導入手順

---

## 2. 開発ルール・安全制約（人間・AIコーディングツール共通）

本プロジェクトでは、手作業およびAIエージェント（Antigravity / Cursor / Claude Code 等）を用いた開発の双方において、以下の安全ルールを**例外なく厳守**してください。

> [!IMPORTANT]
> AIコーディングツールを利用する場合は、本セクション（2.1〜2.5）の内容をツールのプロジェクトルール（Rules / `AGENTS.md` 等）にも設定した上で作業してください。

### 2.1 Git・ブランチ運用とリリースの境界
1. **既定ブランチ（`main` / `master`）での直接作業禁止**
   * `main` ブランチ上での直接ファイル編集、直接コミット、直接 `push` は一切行わないこと。
   * 必ず `main` を起点に作業ブランチ（`feat/xxx`, `fix/xxx`, `docs/xxx`）を切って実装・検証を行い、`main` をベースに Pull Request を作成すること。
2. **本番ブランチへの自動マージ禁止**
   * AIエージェントやスクリプトによるマージコマンド（`gh pr merge`, 本番への `git merge` 等）の実行は厳禁とする。
   * 作業範囲は「作業ブランチでの実装・検証・PR作成・報告」までとし、**PRの最終確認およびマージボタンの押下は必ずプロジェクトオーナー（またはレビュアー）がGitHub上で手動で行う**こと。

### 2.2 破壊的・非可逆なコマンドの絶対禁止
以下の操作は、いかなる理由があってもスクリプトやAIエージェントで自動実行しないこと。
* システム・ルート領域の削除や権限変更（`rm -rf /`, `rm -rf ~`, `chmod -R 777` 等）
* リポジトリ履歴やブランチの破壊的操作（`git push --force`, `git reset --hard`, `git clean -f`, 無断の `git rebase` 等）
* データベースの初期化・全削除（本番／共有データの `DROP`, `TRUNCATE`, シードデータの上書き等）
* クラウドインフラの破壊・課金リスクを伴う操作

### 2.3 ファイル変更・機密情報・スコープ管理の原則
1. **機密情報・個人データの保護**
   * `.env`、`*.pem`、`id_rsa`、APIキー、認証トークンを含むファイルは、Gitへのコミットはもちろん、AIエージェントによる読み取り・変更・外部送信を行わないこと。
   * 環境変数の項目追加が必要な場合は `.env.example`（ダミー値のみ）を更新すること。
   * 会議の録音データ・SQLite DBが保存される `data/` ディレクトリは `.gitignore` 除外を維持し、絶対にリポジトリへ含めないこと。
2. **スコープ外の変更禁止**
   * 担当タスクと直接関係のない設定ファイル、依存パッケージ、既存ロジックを無断でリファクタリング・削除しないこと。
3. **段階的変更**
   * 大規模なファイル置換や構成変更を行う前に、まず変更計画・差分方針を合意すること。

### 2.4 パッケージ追加・外部ネットワーク接続の境界
* **事前確認を必須とする操作**：
  * 新規パッケージのインストール・依存関係の更新（`npm install`, `pip install` 等）
  * 開発サーバー以外の外部ネットワーク接続を伴うスクリプト実行
* **完全オフライン動作の維持**：
  * 本システムは社内閉域網の会議室でも動作する「完全ローカル完結」を要件としているため、外部CDN（Google Fonts, 外部JSポリフィル等）や外部クラウドAPIへの依存を追加しないこと。

### 2.5 フロントエンド・アバター実装規約
* **XSS防止**：音声文字起こし結果やLLM応答テキストの描画に `innerHTML` や `setHTMLUnsafe` を使用せず、`document.createElement` および `textContent` を用いること。
* **アバター描画層の分離維持**：将来的な Live2D / 3D VRM への移行を容易にするため、アバター表示の改修は `frontend/src/avatar/AvatarRenderer.ts` の `AvatarRenderer` インターフェースに沿って実装すること。

---

## 3. システム概要・技術スタック

* **コンセプト**：対面会議室のマイクスピーカー＋16:9横長モニターを介して会議に同席し、「進行役（全画面アバター＋音声進行）」「書記役（非同期4分類ボード整理）」「まとめ役（総括読み上げ＋議事録確定）」を担うWebシステム。
* **ターゲット環境**：
  * **本番機**：Linux (`aarch64`) / NVIDIA GB10 Grace Blackwell / 128GB Unified Memory
  * **開発・検証機**：大容量メモリ搭載 Mac（Mac mini 等）や一般的なDocker実行可能PC（Windows WSL2含む）
* **構成技術**：
  * **Backend**：Python 3.11 / FastAPI / WebSocket / SQLite（WALモード）
  * **Frontend**：Vite + TypeScript（軽量SPA・16:9全画面スピーカービューHUD）
  * **Local AI**：Ollama（`config/models.yaml` 標準3モデル：進行 `llama3.1:latest`・書記 `qwen2.5:14b`・まとめ `gemma3:12b`）、`faster-whisper`（ローカル音声認識）、`VOICEVOX Engine`（Docker同梱・ローカル音声合成）

---

## 4. ローカル開発環境の起動手順

```bash
# 1. main ブランチをクローンし、作業ブランチを作成
git clone https://github.com/fujisaway-oha/meeting-facilitator-ai.git
cd meeting-facilitator-ai
git checkout -b feat/your-task

# 2. Docker Compose でビルド＆起動（Mac / 一般PC / ローカル検証: 127.0.0.1:8000 のみ）
docker compose up --build

# ※NVIDIA GPU搭載Linux機（GB10等）でローカル起動する場合：
# docker compose -f compose.yaml -f compose.gpu.yaml up -d --build

# ※LAN共同利用（HTTPS / APP_ENV=lan）で起動する場合（.env に APP_PASSCODE / APP_SECRET_KEY 必須）：
# docker compose -f compose.yaml -f compose.gpu.yaml -f compose.lan.yaml up -d --build
```

1. ブラウザで **`http://localhost:8000`**（LAN 共同利用時は **`https://<LAN_HOST>`**）を開き、パスコードでログインします（ローカル検証時の初期値は **`1234`**、署名鍵未設定時は起動ごとに乱数生成されるため再起動時は再ログインが必要）。
2. ホストPC側で `Ollama` が起動していれば、`host.docker.internal:11434` 経由で自動接続されます（未起動PCでも内蔵デモモードで画面と音声対話を一通り確認できます）。
3. 標準3モデルの事前取得手順・軽量PC向け設定変更例・LAN共同利用のHTTPS設定は [docs/linux-setup.md](linux-setup.md) を参照してください。

---

## 5. 実装済み機能（Beta v0.5 / `main` ブランチ時点）

* **全画面アバターUI（16:9スピーカービュー）＆ アジェンダ進行**：
  * 左側HUDにアジェンダ進行状況（開始／一時停止／＋5分延長／次へ・残り時間自動声かけ）と直近文字起こし、右側HUDにライブ付箋ボード、下部にAI発話字幕とコンパクト通話ドックを配置
  * 2.5D 女性アナウンサー（日向・朝倉・水瀬）に加え、VRM 3D・Three.js 3D・ループ動画・軽量2D SVGへ切替可能
  * 右側の半透明サイドドロワー（`<dialog closedby="any">`）で「4分類議事ボード」「全文ログ」「設定」「アジェンダ」を開閉可能
* **非同期書記 ＆ 呼びかけ応答**：
  * 連続聴取中に通常発話は裏側の `MeetingScribeCoordinator` キューで直列に4分類ボードへ反映し、「日向さん、〜」等の呼びかけ・進行指示にのみ `foreground_priority` 下で進行役が音声回答
  * AI発話中＋終了後500msのマイク遮断（自己音声エコー抑止ゲート）
  * 声またはボタンで「会議を締める」を実行すると、未完了／失敗の書記処理を待機・再試行してからまとめ役が起動（長文時は分割要約・必須項目検証付き）
* **SQLite永続化・競合防止・再起動復元 ＆ 状態通知**：
  * ボード項目IDの維持、推論中手動変更のリベース保護（`board_version`）、複数端末同時編集の楽観ロック（`board_items.version`）、書記ジョブ状態の永続化と再起動復元（`scribe_jobs`）
  * 新規会議作成時に前回の「素材待ち」「未決定事項」を自動引き継ぎ（Carry-over）
  * AI動作モード（自動／Ollama固定／デモ固定）と接続状態の正確な表示区別、`config/models.yaml` 不備時の既定フォールバック通知

---

## 6. 今後の検証・開発タスク（実用検証フェーズ Beta v0.5 → v1.0）

評価基準の詳細は [docs/project-plan.md](project-plan.md) を参照してください。

1. **実会議・長時間模擬会議での評価（正確性・応答速度・安定性・操作性）**
   * 実機（Mac mini / GB10 + Ollama 実モデル）で 15〜60 分規模の会議を通し検証し、プロンプトや `config/models.yaml` パラメータ（`temperature` / `num_ctx` / `max_input_chars`）を微調整する
2. **認証・環境分離と書記堅牢化（Beta v0.5 → プレリリース対応済み）**
   * 再起動境界とトランザクション統合（#43）、ボード更新削除の版厳格化（#56, #59）、モデル数値設定検証（#57）、長時間会議まとめ上限＆検証厳格化（#47, #55）を完了
   * 書記応答を4配列差分スキーマ（`add`/`move`/`update`/`remove`）へ完全統一し旧形式を廃止、最大3回再回答と失敗永続化を実装（#40）
   * ローカル検証（`APP_ENV=local`・`127.0.0.1` 限定・乱数署名鍵自動生成）と LAN 共同利用（`APP_ENV=lan`・秘密値検証＆起動停止・Caddy HTTPS 経由・`Secure` Cookie）を分離（#46）
3. **v1.0 リリースに向けたUI・運用整備**
   * 実会議室モニターでの視認性・操作性フィードバックの反映と運用マニュアル整備
