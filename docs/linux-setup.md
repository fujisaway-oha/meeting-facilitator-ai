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

### 3.2 モデルの取得

`config/models.yaml` の既定モデルである `llama3.1:latest` を取得します。

```bash
ollama pull llama3.1:latest
ollama list
```

> [!NOTE]
> GPU なしの CPU 推論環境では、初回モデルロードや応答生成に数十秒かかる場合があります。タイムアウトが発生する場合は `config/models.yaml` の `ollama.request_timeout_sec`（初期値 `90`）を調整してください。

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

## 5. 音声入力・音声合成とブラウザからの動作確認

### 5.1 音声入出力の仕組み

* **音声入力（マイク録音）**: ブラウザの `navigator.mediaDevices.getUserMedia` + `MediaRecorder` で録音し、バックエンドへ送信します。Linux / WSL 側へのマイクドライバや PulseAudio 設定は不要です。
* **文字起こし（STT）**: `app` コンテナ内の `ffmpeg` + `faster-whisper` が処理します（初回のみ `WHISPER_MODEL`（既定 `small`）が `./data/whisper_models` へダウンロードされます）。
* **音声合成（TTS）**: `voicevox` コンテナ（`voicevox/voicevox_engine:cpu-latest`）が自動で起動・連携します。
* **永続化（SQLite）**: Python 標準ライブラリの `sqlite3` を使用しており、別途 DB 導入は不要です。データは `./data/app.db` に自動保存されます。

### 5.2 確認手順（Windows / Linux ブラウザ）

1. ブラウザで **`http://localhost:8000`** を開く
   * **重要**: ブラウザのセキュリティ仕様（Secure Context 要件）により、`getUserMedia`（マイク入力）は `localhost` または HTTPS 環境でのみ動作します。`http://172.x.x.x:8000` 等の平文 IP アクセスではマイクがブロックされるため、`http://localhost:8000` を使用してください。
2. 初期パスコード **`1234`** でログインする
3. 画面上部のステータスバッジが **`🟢 LLM接続中`** と **`🟢 VOICEVOX`** になっていることを確認する
4. 案件・会議を作成して会議画面へ進み、マイクアクセスを許可して音声対話や文字起こし・`llama3.1:latest` による応答が動作することを確認する

---

## 6. よくある確認・トラブルシュート

| 症状 | 主な原因と対処 |
| :--- | :--- |
| 画面が **`🟡 デモモード`** になり Ollama に繋がらない | ホスト側 Ollama が `127.0.0.1:11434` のみ待受になっている可能性があります。セクション 3.1 の `OLLAMA_HOST=0.0.0.0:11434` 設定と `sudo systemctl restart ollama` を確認してください。 |
| `llama3.1:latest` 呼び出しがエラー・タイムアウトする | `ollama list` にモデルがあるか確認してください。CPU 推論で時間がかかる場合は `config/models.yaml` の `request_timeout_sec` を増やしてください。 |
| マイクボタンが動作しない | ブラウザのURLが `http://localhost:8000`（または HTTPS）になっているか、OS・ブラウザのマイク権限が許可されているか確認してください。 |
