# Linux（Ubuntu / WSL2）Docker ＋ Ollama 導入手順

Linux（Ubuntu 24.04 LTS / WSL2）環境で Docker Compose を用いて「AI会議ファシリテーター」を起動し、ホスト側の Ollama（`llama3.1:latest`）・コンテナ内の VOICEVOX Engine・`faster-whisper` による音声入力まで動作させるための手順書です。

> [!NOTE]
> * 本番環境が Linux の場合、WSL2 環境でも Windows 版 Docker Desktop ではなく **WSL2（Ubuntu）内に直接 Docker Engine を導入する構成**にすると、本番と同等の構成になり、ホスト側 Ollama への接続もシンプルになります。
> * 本構成では Python / Node.js / `ffmpeg` / `faster-whisper` / VOICEVOX Engine / SQLite がすべてコンテナ側で完結するため、ホスト（Linux/WSL2）側への個別インストールは不要です。

---

## 1. 前提条件

* **OS**: Ubuntu 24.04 LTS（WSL2 利用時は `systemd` 有効状態）
* **ホスト側 Ollama**: インストール済みで `ollama.service` が稼働していること
* **ディスク・メモリ目安**:
  * `llama3.1:latest` モデル: 約 4.9 GB
  * Docker イメージ（`app` + `voicevox/voicevox_engine:cpu-latest`）および Whisper モデル（`small`）: 数 GB
  * メモリ: 16 GB クラス以上推奨

---

## 2. Docker Engine の導入（Ubuntu 24.04）

```bash
# 1. 前提パッケージと Docker 公式 GPG キーの登録
sudo apt-get update
sudo apt-get install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc

# 2. Docker apt リポジトリの追加
echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu \
  $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
  sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

# 3. Docker Engine と Compose プラグインのインストール
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

# 4. sudo なしで docker コマンドを実行できるようグループ追加＆サービス有効化
sudo usermod -aG docker "$USER"
sudo systemctl enable --now docker
```

グループ変更を反映するため、シェルに入り直すか `newgrp docker` を実行してからバージョンを確認します。

```bash
docker --version
docker compose version
```

---

## 3. Ollama の待受設定とモデル取得（`llama3.1:latest`）

### 3.1 コンテナから接続できるよう待受アドレスを変更

`compose.yaml` では `app` コンテナから `http://host.docker.internal:11434`（`host-gateway` 経由）でホスト側 Ollama に接続します。
`ollama.service` の初期設定は `127.0.0.1:11434` のみ待受けるため、`0.0.0.0:11434` で待受けるように systemd override を追加します。

```bash
sudo mkdir -p /etc/systemd/system/ollama.service.d
sudo tee /etc/systemd/system/ollama.service.d/override.conf > /dev/null <<'EOF'
[Service]
Environment="OLLAMA_HOST=0.0.0.0:11434"
EOF

sudo systemctl daemon-reload
sudo systemctl restart ollama
ss -tulpn | grep 11434
```

`*:11434` または `0.0.0.0:11434` が表示されれば準備完了です。

> [!TIP]
> 本番 Linux（大容量メモリ／GPU環境）で複数モデルを同時常駐させる場合は、`override.conf` に `Environment="OLLAMA_MAX_LOADED_MODELS=4"` と `Environment="OLLAMA_KEEP_ALIVE=-1"` も追記してください（詳細は [README.md](../README.md) を参照）。

### 3.2 モデルの取得（単一モデル構成の場合）

`config/models.yaml` の既定モデルである `llama3.1:latest` を取得します（検証 PC・16 GB メモリ環境向け）。

```bash
ollama pull llama3.1:latest
ollama list
```

> [!NOTE]
> GPU なしの CPU 推論環境では、初回モデルロードや応答生成に数十秒かかる場合があります。タイムアウトが発生する場合は `config/models.yaml` の `ollama.request_timeout_sec`（初期値 `90`）を調整してください。

### 3.3 役割別マルチモデル構成（司会・書記・まとめの 3 モデル分担）の事前準備

本番機（NVIDIA GB10 などの大容量メモリ／GPU 環境）で **司会役（`facilitator`）・書記役（`scribe`）・まとめ役（`summarizer`）** に別々の LLM モデルを割り当てる場合は、オフラインにする前に以下の 3 点を実施します。

#### (1) Ollama の複数モデル同時常駐設定

複数モデルを同時にメモリ常駐させるため、`override.conf` に `OLLAMA_MAX_LOADED_MODELS` と `OLLAMA_KEEP_ALIVE` を設定します（未設定の場合、役割が切り替わるたびにモデルのアンロード／再ロードが走り大きな遅延が発生します）。

```bash
sudo tee /etc/systemd/system/ollama.service.d/override.conf > /dev/null <<'EOF'
[Service]
Environment="OLLAMA_HOST=0.0.0.0:11434"
Environment="OLLAMA_MAX_LOADED_MODELS=4"
Environment="OLLAMA_KEEP_ALIVE=-1"
EOF

sudo systemctl daemon-reload
sudo systemctl restart ollama
```

> [!IMPORTANT]
> 3 モデルを同時常駐させるには、合計サイズに見合うメモリ／VRAM が必要です（例：`llama3.1:8b` + `qwen2.5:14b` + `qwen2.5:32b` で約 56〜81 GB 消費）。メモリに余裕がない PC では単一モデル構成（3.2）のまま運用してください。

#### (2) `config/models.yaml` で役割別モデルを指定

[config/models.yaml](../config/models.yaml) の各役割の `model` を書き換えます（`./config` はコンテナへマウントされているため、編集後はコンテナ再ビルド不要でそのまま反映されます）。

```yaml
agents:
  scribe:
    model: "qwen2.5:14b"          # 書記役（日本語整理・JSON出力安定性重視）
    temperature: 0.1
  facilitator:
    model: "llama3.1:8b"          # 司会役（低遅延・自然な口語応答重視）
    temperature: 0.4
    cooldown_sec: 300
    silence_wait_ms: 2500
  summarizer:
    model: "qwen2.5:32b"          # まとめ役（高品質な総括・ネクストアクション抽出）
    temperature: 0.2
```

#### (3) 指定した全モデルを事前に `ollama pull` する

`config/models.yaml` に記載したすべてのモデルをオンライン状態で事前取得します。

```bash
# 例（GB10 推奨の 3 モデル構成）
ollama pull llama3.1:8b
ollama pull qwen2.5:14b
ollama pull qwen2.5:32b
ollama list
```

> [!TIP]
> アプリ画面右側の「⚙️ 設定」ドロワーにある **「LLMモデル上書き（空欄で役割別設定）」** は初期状態で空欄になっており、空欄のまま使うと自動的に `config/models.yaml` の役割別モデルが使用されます。設定ドロワー内で各役割の割当モデルと導入状態（`🟢 準備完了` / `⚠️ 未取得`）を確認でき、未取得モデルがある場合は画面右下にも警告通知が出ます。

---

## 4. アプリのビルド・起動

リポジトリ直下で Docker Compose を起動します（WSL2 上で起動し、Windows 側ブラウザからアクセスする場合も `127.0.0.1:8000` で待ち受ければ Windows の `localhost:8000` から接続できます）。

```bash
cd ~/projects/meeting-facilitator-ai
APP_PORT=127.0.0.1:8000 docker compose up --build
```

バックグラウンドで起動する場合は `-d` を付けます。

```bash
APP_PORT=127.0.0.1:8000 docker compose up -d --build
```

### 本番 Linux（NVIDIA GPU 搭載機）の場合

NVIDIA Container Toolkit を導入済みの環境では、`compose.gpu.yaml` を併用して起動します（Whisper が `large-v3-turbo` / `cuda` になります）。

```bash
docker compose -f compose.yaml -f compose.gpu.yaml up -d --build
```

---

## 5. Whisper モデルの事前ダウンロード（オフライン運用向け・推奨）

実運用時に **Wi-Fi や外部ネットワークを切ったオフライン環境** で使う場合は、セットアップ時（オンライン状態）にあらかじめ Whisper モデルをローカル（`./data/whisper_models`）へダウンロードしておきます。

> [!NOTE]
> * `./data/whisper_models` はホスト側に永続化されるため、**初回 1 回ダウンロードすればコンテナ再起動・再ビルド後も再ダウンロード不要**です（`./data/whisper_models` を削除した場合や、`WHISPER_MODEL` を別サイズへ変更した場合のみ再取得が必要です）。
> * 事前ダウンロードを行わなかった場合でも、オンライン環境であれば初回音声認識時に自動ダウンロードされます。未取得のままオフラインで実行した場合は、画面右下にエラー通知が表示されます。

### 通常環境（CPU・既定モデル `small`）の場合

```bash
docker compose exec app python -m backend.audio --download
docker compose exec app python -m backend.audio --check
```

### 本番 Linux（NVIDIA GPU・`compose.gpu.yaml` / `large-v3-turbo`）の場合

```bash
docker compose -f compose.yaml -f compose.gpu.yaml exec app python -m backend.audio --download
docker compose -f compose.yaml -f compose.gpu.yaml exec app python -m backend.audio --check
```

`[OK] Whisperモデル '...' はローカルにキャッシュ済みです` と表示されれば準備完了です。

### オフライン運用前の最終チェックリスト

Wi-Fi を切断する前に、以下の 3 点がローカルに揃っていることを確認してください（フロントエンド資産・VOICEVOX 話者データ・Silero VAD モデルはコンテナ内に同梱済みのため追加ダウンロード不要です）。

1. **Docker イメージ（`app` / `voicevox`）**: `docker compose ps` で両サービスが `Up` であること
2. **Ollama モデル**: `ollama list` に `config/models.yaml` の各役割（`facilitator` / `scribe` / `summarizer`）で指定した**すべてのモデル**が表示されること（複数モデル分担時はセクション 3.3 の `OLLAMA_MAX_LOADED_MODELS` 設定も完了していること）。画面の「⚙️ 設定」ドロワーでも役割ごとの `🟢 準備完了` を確認できます
3. **Whisper モデル**: `docker compose exec app python -m backend.audio --check` が `[OK]` になること

---

## 6. 音声入力・音声合成とブラウザからの動作確認

### 6.1 音声入出力の仕組み

* **音声入力（マイク録音）**: ブラウザの `navigator.mediaDevices.getUserMedia` + `MediaRecorder` で録音し、バックエンドへ送信します。Linux / WSL 側へのマイクドライバや PulseAudio 設定は不要です。
* **文字起こし（STT）**: `app` コンテナ内の `ffmpeg` + `faster-whisper` が処理します（`./data/whisper_models` のローカルキャッシュを優先読み込みし、未取得時のみ初回オンラインダウンロードを試みます）。
* **音声合成（TTS）**: `voicevox` コンテナ（`voicevox/voicevox_engine:cpu-latest`）が自動で起動・連携します。
* **永続化（SQLite）**: Python 標準ライブラリの `sqlite3` を使用しており、別途 DB 導入は不要です。データは `./data/app.db` に自動保存されます。

### 6.2 確認手順（Windows / Linux ブラウザ）

1. ブラウザで **`http://localhost:8000`** を開く
   * **重要**: ブラウザのセキュリティ仕様（Secure Context 要件）により、`getUserMedia`（マイク入力）は `localhost` または HTTPS 環境でのみ動作します。`http://172.x.x.x:8000` 等の平文 IP アクセスではマイクがブロックされるため、`http://localhost:8000` を使用してください。
2. 初期パスコード **`1234`** でログインする
3. 画面上部のステータスバッジが **`🟢 LLM接続中`** と **`🟢 VOICEVOX`** になっていることを確認する
4. 案件・会議を作成して会議画面へ進み、マイクアクセスを許可して音声対話や文字起こし・`llama3.1:latest` による応答が動作することを確認する

---

## 7. よくある確認・トラブルシュート

| 症状 | 主な原因と対処 |
| :--- | :--- |
| 画面が **`🟡 デモモード`** になり Ollama に繋がらない | ホスト側 Ollama が `127.0.0.1:11434` のみ待受になっている可能性があります。セクション 3.1 の `OLLAMA_HOST=0.0.0.0:11434` 設定と `sudo systemctl restart ollama` を確認してください。 |
| `llama3.1:latest` 等の呼び出しがエラー・タイムアウトする | `ollama list` に `config/models.yaml` の全モデルがあるか確認してください。複数モデル分担時に毎回ロード待ちが発生する場合はセクション 3.3 の `OLLAMA_MAX_LOADED_MODELS` / `OLLAMA_KEEP_ALIVE` を設定してください。CPU 推論で時間がかかる場合は `config/models.yaml` の `request_timeout_sec` を増やしてください。 |
| 画面右下に「Ollamaモデルが未取得です」と警告が出る | `config/models.yaml` で指定したモデルがホスト側 Ollama に `pull` されていません。オンライン環境で該当モデルを `ollama pull <モデル名>` で取得してください。 |
| オフライン環境で「Whisperモデルが未取得」エラーが出る | Whisper モデルが `./data/whisper_models` に保存されていません。オンライン環境でセクション 5 の `docker compose exec app python -m backend.audio --download` を実行してください。 |
| マイクボタンが動作しない | ブラウザのURLが `http://localhost:8000`（または HTTPS）になっているか、OS・ブラウザのマイク権限が許可されているか確認してください。 |
