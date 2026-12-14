# AI会議ファシリテーター（実用検証フェーズ Beta v0.5 / Docker対応版）

対面会議室に同席し、**「進行役（司会）」「書記役」「まとめ役」**の3役を担当する完全ローカル志向のAI会議支援システムです。
現在、実会議での正確性・応答速度・安定性・操作性を評価する**実用検証フェーズ（Beta v0.5）**として運用しています。

Docker Composeにより、**手元のMac・一般的な検証用PC・本番のNVIDIA GB10（Linux `arm64` / 128GB）**のどのPCでも同じコマンドで再現・実行できます。

## 修正・改善を共有する手順

開発を始める前に [技術要件定義書](docs/requirements.md) と [開発引き継ぎ・開発ルール](docs/handover.md) を参照してください。主な実装は `frontend/`（画面・録音・アバター）、`backend/`（API・音声処理・議事整理・SQLite）、`config/`（モデル設定）にあります。

1. `main` を起点に、変更ごとの作業ブランチを作成します。元リポジトリに書き込み権限がなければ、ご自身のGitHubアカウントまたは所属組織のforkで作業してください。
2. 変更をコミットして作業ブランチにpushし、元リポジトリの **`main` をベース**にPull Requestを作成します。
3. Pull Requestに、変更の目的、変更内容、確認手順と結果、未確認事項を記載し、URLをプロジェクト担当者へ共有してください。`main` には直接pushせず、`main` へのマージは管理者が手動で行います。

動作確認には架空の会議を使ってください。実際の録音や会議データ、機密設定、レビュー中のローカル成果物はこのブランチに含めていません。初回のビルド・文字起こしには、環境によってイメージ、依存パッケージ、モデルの取得が必要です。まずは起動した端末のブラウザから確認してください。

---

## 主な機能（Beta v0.5 実装済み）

* **環境分離型パスコード認証 ＆ セキュリティ保護**：ローカル検証（`APP_ENV=local`・`127.0.0.1` 限定・乱数署名鍵自動生成）と LAN 共同利用（`APP_ENV=lan`・環境固有パスコード＋32文字以上署名鍵必須・Caddy HTTPS 経由・`Secure` 付き `HttpOnly` Cookie）を分離（Same-Origin検証・セキュリティヘッダ付与）
* **ローカル音声認識（耳）＆ 呼びかけ応答モード**：マイク録音データをコンテナ内の `faster-whisper`（VADフィルタ・ファシリテーター名ヒント付）で文字起こし。通常会話は裏側の非同期書記キューで4配列差分スキーマ（`add`/`move`/`update`/`remove`）として4分類の議事ボード（決定事項／クライアント要望／素材待ち／未決定事項）へ自動記録し、名前呼びかけや進行指示（「次の議題へ」「5分延長して」「会議を締めて」等）にのみ音声返答する応答モード（名前呼びかけのみ／呼びかけ＋依頼／常時応答）を切替可能
* **3名のファシリテーターペルソナ ＆ ハイブリッドアバター**：進行スタイルの異なる3名の女性アナウンサー（日向・朝倉・水瀬）を切替可能。`VOICEVOX Engine` コンテナで自然な日本語音声を生成し、`AvatarRenderer` 抽象インターフェース経由で標準の **2.5D 女性アナウンサー**（Web Audio API連動リップシンク・瞬き・状態モーション対応）をはじめ、VRM 3Dモデル・ビルトイン Three.js 3Dモデル・ループ動画（`idle.mp4` / `talk.mp4`）・軽量2D SVGへ切替再生
* **アジェンダ管理 ＆ 自動タイムキーパー**：議題ごとの配分時間・ゴール設定、開始／次へ／一時停止／延長操作に対応。残り時間警告・時間超過を自動検知して音声で進行を促し、WebSocketで画面全体へリアルタイム同期
* **自己音声エコー抑止ゲート**：AI発話中および再生終了後500msはマイク録音を自動遮断し、スピーカー音の回り込みを防止
* **SQLite (WAL) 永続化・競合保護・再起動復元 ＆ 次回課題引き継ぎ**：案件・会議履歴・発言ログ・書記ジョブ状態を `./data/app.db` に永続化し、ボード反映と完了記録を同一トランザクションで処理して再起動後の未処理／失敗書記を復元。更新・削除双方の厳格楽観ロック保護（`expected_version` 必須照合）および前回会議からの未解決項目自動引き継ぎに対応し、会議終了時には入力上限ガード・アクション漏れ検知・下書き一致確認付きのMarkdown議事録を確定保存（長文ログ時は自動で分割要約を実施）
* **マルチLLM設定基盤 ＆ 動作モード表示**：[models.yaml](config/models.yaml) の標準3モデル構成（進行 `llama3.1:latest`・書記 `qwen2.5:14b`・まとめ `gemma3:12b`）で役割別推論を実行。必須項目および数値範囲の不備検知通知や「自動／Ollama固定／デモモード固定」の状態表示に対応（Ollama未接続PCでも内蔵デモモードで一通り実演可能）

---

## 標準Ollamaモデル構成と取得手順

[config/models.yaml](config/models.yaml) の標準構成は、役割ごとに以下の3モデルを使用します。

| 役割 | 標準モデル | 実行タイミング |
| :--- | :--- | :--- |
| **進行役（`facilitator`）** | `llama3.1:latest` | 名前呼びかけ時・アジェンダ進行時・時間節目の音声返答 |
| **書記役（`scribe`）** | `qwen2.5:14b` | 通常発話の確定ごとに非同期キューで直列実行（ボード差分更新） |
| **まとめ役（`summarizer`）** | `gemma3:12b` | 「会議を締める」実行時（長文ログ時はチャンク分割要約＋統合） |

```bash
# 標準3モデルの事前取得
ollama pull llama3.1:latest
ollama pull qwen2.5:14b
ollama pull gemma3:12b
ollama list
```

> [!TIP]
> **設定変更例**：メモリ16GBクラスの検証PCで軽量に動かしたい場合は、[config/models.yaml](config/models.yaml) の3役割をすべて `llama3.1:latest` へ変更して運用できます。逆に大容量GPU環境（GB10等）でまとめ役を高精度／高速モデルへ変更したい場合は `qwen2.5:32b` や `gemma4:26b` 等へ差し替えてください。

---

## 事前準備：Dockerの起動

実行環境に応じて Docker を起動しておきます。

* **Mac**：Docker Desktop を起動します。
* **Linux（本番環境） / Windows（WSL2）**：Docker Engine を使用します。`docker` サービスが起動していることを確認し、停止している場合は起動してください（導入手順は [linux-setup.md](docs/linux-setup.md) を参照）。

```bash
# 起動状態の確認
sudo systemctl status docker

# 未起動の場合の起動（次回以降も自動起動する場合は enable --now）
sudo systemctl start docker
```

---

## 起動方法と公開範囲（ローカル検証 / LAN共同利用）

このアプリは **公開範囲（`local` / `lan`）** と **GPU有無（`compose.gpu.yaml`）** を独立して組み合わせて起動できます。

| モード / 構成 | 起動コマンド例 | 公開範囲・プロトコル | 認証・署名鍵（`APP_PASSCODE` / `APP_SECRET_KEY`） |
| :--- | :--- | :--- | :--- |
| **ローカル検証（既定: `APP_ENV=local` / CPU）** | `docker compose up --build` | `127.0.0.1:8000` のみ（HTTP、別端末から直接接続不可） | `.env` 不要。未設定時は簡易パスコード `1234`、署名鍵は起動ごとに安全な乱数を自動生成（再起動時は再ログインが必要） |
| **ローカル検証（GPU / GB10 等）** | `docker compose -f compose.yaml -f compose.gpu.yaml up -d --build` | 同上（`127.0.0.1:8000` のみ） | 同上 |
| **LAN共同利用（`APP_ENV=lan` / CPU）** | `docker compose -f compose.yaml -f compose.lan.yaml up -d --build` | Caddy 経由 `https://<LAN_HOST>:443` のみ（許可LAN限定・アプリのHTTPポートは非公開） | **両方必須**（未設定・空白・既定値・短い値の場合は起動停止）。セッションCookieに `Secure` を付与 |
| **LAN共同利用（GPU / GB10 本番）** | `docker compose -f compose.yaml -f compose.gpu.yaml -f compose.lan.yaml up -d --build` | 同上（HTTPS 443 のみ） | 同上 |

> [!IMPORTANT]
> * 秘密値（`APP_PASSCODE`・`APP_SECRET_KEY`・`.env`）はログ・画面・Git リポジトリに残さないでください。
> * 未定義の `APP_ENV`（`local` / `lan` 以外）を指定した場合は起動エラーとなります。

---

## 起動方法1：手元のMac / 一般PC（WSL2含む）でローカル起動する（おすすめ）

Docker が起動した状態で、クローン先のフォルダに移動して以下を実行します。追加の `.env` 設定なしで `127.0.0.1:8000` に限定して起動します。

```bash
docker compose up --build
```

起動したらブラウザで **`http://localhost:8000`** を開き、ローカル検証用の既定パスコード **`1234`** でログインしてください。
（パスコードを変更する場合は `APP_PASSCODE=任意のパスコード docker compose up` で指定できます。署名鍵 `APP_SECRET_KEY` を省略した場合は起動ごとにランダム生成されるため、コンテナ再起動時は再ログインしてください）

### MacBook NeoからMac mini上の検証環境を開く（SSHトンネル）

Mac miniでアプリが `127.0.0.1:8000` で起動しており、MacBook NeoからSSH接続できることが前提です。同じネットワーク上のMacBook Neoの「ターミナル」で、ユーザー名とLAN内IPアドレスを実際の値に置き換えて実行します。

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18000:127.0.0.1:8000 MAC_MINI_USER@MAC_MINI_LAN_IP
```

SSH接続を維持したまま、MacBook Neoのブラウザで `http://localhost:18000/` を開きます。検証が終わったら、ターミナルで `Ctrl+C` を押してトンネルを閉じます。

### 手元のMacで動かしながら、頭脳だけGB10のOllamaにつなぐ場合
別ターミナルでGB10の `11434` ポートをSSH転送しておくと、Docker内の `app` コンテナ（`host.docker.internal:11434`）からGB10上のローカルLLMをそのまま呼び出せます。

```bash
ssh -L 11434:127.0.0.1:11434 <Linuxユーザー名>@<GB10のIPアドレス>
```

---

## 起動方法2：本番 GB10 / LAN共同利用（HTTPS構成）で起動する

### 2-A. 同一端末のみで利用する場合（`127.0.0.1:8000` 限定）

```bash
docker compose -f compose.yaml -f compose.gpu.yaml up -d --build
```

### 2-B. 複数端末で LAN 共同利用する場合（HTTPS / `APP_ENV=lan`）

LAN 内の別端末からブラウザでアクセスしてマイク入力・音声応答・WebSocket 同期を行う場合は、`compose.lan.yaml` を併用して Caddy の HTTPS リバースプロキシ経由で公開します（アプリの平文 HTTP ポートはホストへ公開されません）。

1. **秘密値の生成と `.env` 作成**（`.env` は `.gitignore` 対象です。権限を `chmod 600 .env` にして保管してください）:

```bash
cp .env.example .env
chmod 600 .env

# ランダムな署名鍵（APP_SECRET_KEY）の生成例（どちらか一方を実行）
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
openssl rand -base64 32
```

`.env` に以下を設定します（`1234` や `change-me-...` 等の初期値、8文字未満のパスコード、32文字未満の署名鍵では起動しません）。

```dotenv
APP_PASSCODE=8文字以上の環境固有パスコード
APP_SECRET_KEY=上記コマンドで生成した32文字以上のランダム文字列
LAN_HOST=192.168.10.50          # GB10等のLAN内IPアドレスまたはホスト名
LAN_ALLOWED_CIDRS=192.168.10.0/24  # 許可するLANのCIDR（未指定時は private_ranges）
```

2. **LAN + GPU 構成で起動**（CPU 機の場合は `-f compose.gpu.yaml` を外してください）:

```bash
docker compose -f compose.yaml -f compose.gpu.yaml -f compose.lan.yaml up -d --build
```

3. **ルート証明書の配布・信頼とセキュリティ／実音声動作確認**:
   Caddy の内部 CA（秘密鍵を含む保存領域は専用ボリューム `caddy_data` に分離されており、`app` コンテナからは参照できません）から公開ルート証明書のみを書き出し、参加者の端末（Windows / macOS / iPadOS・iOS / Android）へ信頼済みルート証明書として登録してから `https://<LAN_HOST>` にアクセスします。参加端末から内部サービス（Ollama `11434` / FastAPI `8000` / VOICEVOX `50021`）へ直接接続させないためのファイアウォール設定・確認手順、GB10 での GPU Whisper 実音声確認手順、端末別の信頼手順および既存環境からの CA 引き継ぎ手順は [docs/linux-setup.md](docs/linux-setup.md) を参照してください。

```bash
docker compose -f compose.yaml -f compose.lan.yaml cp \
  caddy:/data/caddy/pki/authorities/local/root.crt /tmp/caddy-local-root.crt
```

また、GB10側のOllamaで標準3モデル（`llama3.1:latest` / `qwen2.5:14b` / `gemma3:12b`）をメモリ常駐させる場合は、Ollamaサービスに以下の環境変数を設定します。

```bash
OLLAMA_MAX_LOADED_MODELS=4
OLLAMA_KEEP_ALIVE=-1
```

---

## VRM 3Dモデル・実写キャラクター動画への差し替え方法

標準では 2.5D 女性アナウンサーアバターが表示されますが、以下のファイルを配置することで任意のキャラクターへ差し替えできます（設定ドロワーから表示モードの手動切替も可能です）。

### VRM 3Dキャラクターを使う場合
`static/models/` フォルダに VRM 形式のモデルを配置すると（Docker実行中も `/app/models` に自動マウントされます）、自動で VRM 3D アバターへ切り替わります。

* `static/models/avatar.vrm`（優先。未配置時は最初に見つかった `*.vrm` を読み込み）

### 実写・ループ動画を使う場合
`static/videos/` フォルダに以下の2ファイルを配置すると（Docker実行中も `/app/videos` に自動マウントされます）、動画切替モードへ自動で切り替わります（VRM モデルが配置されている場合は VRM が優先）。

* `static/videos/idle.mp4`（待機・傾聴ループ動画）
* `static/videos/talk.mp4`（発話・口パクループ動画）

---

## ドキュメント

* [handover.md](docs/handover.md)：開発引き継ぎ書 ＆ 開発ルール（`main` 起点運用規約・プレリリース前確認事項）
* [linux-setup.md](docs/linux-setup.md)：Linux（Ubuntu / WSL2 / GB10）Docker ＋ Ollama 導入手順（GPU・LAN HTTPS・ファイアウォール確認含む）
* [project-plan.md](docs/project-plan.md)：開発計画書（実用検証フェーズ Beta v0.5 評価方針・モデル構成）
* [requirements.md](docs/requirements.md)：技術要件定義書（Beta v0.5 アーキテクチャ・認証・DB・API仕様）
* [ui-ux-improvement-plan.md](docs/ui-ux-improvement-plan.md)：UI/UX・機能改善計画書（Beta v0.5 実装完了アーカイブ）
