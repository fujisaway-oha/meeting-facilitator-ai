# AI会議ファシリテーター（MVP v0.1 / Docker対応版）

対面会議室に同席し、**「書記役」「ファシリテーター（進行役）」「まとめ役」**を担当する完全ローカル志向のAI会議支援システムです。

Docker Composeにより、**手元のMac・一般的な検証用PC・本番のNVIDIA GB10（Linux `arm64` / 128GB）**のどのPCでも同じコマンドで再現・実行できます。

## 修正・改善を共有する手順

開発を始める前に [技術要件](docs/requirements.md) と [開発引き継ぎ・開発ルール](docs/handover.md) を参照してください。主な実装は `frontend/`（画面・録音・アバター）、`backend/`（API・音声処理・議事整理・SQLite）、`config/`（モデル設定）にあります。

1. `main` を起点に、変更ごとの作業ブランチを作成します。元リポジトリに書き込み権限がなければ、ご自身のGitHubアカウントまたは所属組織のforkで作業してください。
2. 変更をコミットして作業ブランチにpushし、元リポジトリの **`main` をベース**にPull Requestを作成します。
3. Pull Requestに、変更の目的、変更内容、確認手順と結果、未確認事項を記載し、URLをプロジェクト担当者へ共有してください。`main` には直接pushせず、`main` へのマージは管理者が手動で行います。

動作確認には架空の会議を使ってください。実際の録音や会議データ、機密設定、レビュー中のローカル成果物はこのブランチに含めていません。初回のビルド・文字起こしには、環境によってイメージ、依存パッケージ、モデルの取得が必要です。まずは起動した端末のブラウザから確認してください。

---

## 主な機能（MVP v0.1 実装済み）

* **簡易パスワード認証 ＆ セキュリティ保護**：社内LANアクセスをパスコード（初期値：`1234`）と署名付き `HttpOnly` Cookieで保護（Same-Origin検証・セキュリティヘッダ付与）
* **ローカル音声認識（耳）＆ 呼びかけ応答モード**：マイク録音データをコンテナ内の `faster-whisper`（VADフィルタ・ファシリテーター名ヒント付）で文字起こし。通常会話は裏で4分類の議事ボード（決定事項／クライアント要望／素材待ち／未決定事項）へ自動記録し、名前呼びかけや進行指示（「次の議題へ」「5分延長して」「会議を締めて」等）にのみ音声返答する応答モード（名前呼びかけのみ／呼びかけ＋依頼／常時応答）を切替可能
* **3名のファシリテーターペルソナ ＆ ハイブリッドアバター**：進行スタイルの異なる3名の女性アナウンサー（日向・朝倉・水瀬）を切替可能。`VOICEVOX Engine` コンテナで自然な日本語音声を生成し、`AvatarRenderer` 抽象インターフェース経由で標準の **2.5D 女性アナウンサー**（Web Audio API連動リップシンク・瞬き・状態モーション対応）をはじめ、VRM 3Dモデル・ビルトイン Three.js 3Dモデル・ループ動画（`idle.mp4` / `talk.mp4`）・軽量2D SVGへ切替再生
* **アジェンダ管理 ＆ 自動タイムキーパー**：議題ごとの配分時間・ゴール設定、開始／次へ／一時停止／延長操作に対応。残り時間警告・時間超過を自動検知して音声で進行を促し、WebSocketで画面全体へリアルタイム同期
* **自己音声エコー抑止ゲート**：AI発話中および再生終了後300msはマイク録音を自動遮断し、スピーカー音の回り込みを防止
* **SQLite (WAL) 永続化・確定議事録出力 ＆ 次回会議への課題引き継ぎ**：案件・会議履歴・発言ログを `./data/app.db` に保存し、新規会議作成時に前回の「素材待ち」「未決定事項」を自動引き継ぎ（手動追加・編集ロック `🔒保護` 対応）。会議終了時には進行実績・ネクストアクション付きのMarkdown議事録を生成・確定（完了済み会議は変更ロック）
* **マルチLLM設定基盤**：[models.yaml](config/models.yaml) で役割別（書記・進行・まとめ等）に `Llama 3.1` / `Qwen 2.5` / `Gemma 2` 等を割り当て可能（Ollama未接続PCでも内蔵デモモードで一通り実演可能）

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

## 起動方法1：手元のMac / 一般PC（WSL2含む）でDocker起動する（おすすめ）

Docker が起動した状態で、クローン先のフォルダに移動して以下を実行します。

```bash
APP_PORT=127.0.0.1:8000 docker compose up --build
```

起動したらブラウザで **`http://localhost:8000`** を開き、初期パスコード **`1234`** でログインしてください。
（パスコードを変更する場合は `APP_PASSCODE=任意のパスコード docker compose up` で指定できます）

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

## 起動方法2：本番 GB10（Linux + NVIDIA Blackwell GPU）で起動する

GB10環境にプロジェクト一式を配置し、GPUオーバーライドファイルを併用して起動します。

```bash
docker compose -f compose.yaml -f compose.gpu.yaml up -d --build
```

また、GB10側のOllamaで複数モデル（`Llama 3.1` / `Qwen 2.5` / `Gemma 2`）をメモリ常駐させる場合は、Ollamaサービスに以下の環境変数を設定します。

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

* [linux-setup.md](docs/linux-setup.md)：Linux（Ubuntu / WSL2）Docker ＋ Ollama 導入手順
* [project-plan.md](docs/project-plan.md)：MVP先行型 開発計画書（全8週間ロードマップ）
* [requirements.md](docs/requirements.md)：技術要件定義書（アーキテクチャ・DB・API仕様）
