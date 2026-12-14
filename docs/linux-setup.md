# Linux（Ubuntu / WSL2）Docker ＋ Ollama 導入手順

Linux（Ubuntu 24.04 LTS / WSL2）環境で Docker Compose を用いて「AI会議ファシリテーター（Beta v0.5）」を起動し、ホスト側の Ollama・コンテナ内の VOICEVOX Engine・`faster-whisper` による音声入力まで動作させるための手順書です。

> [!NOTE]
> * 本番環境が Linux の場合、WSL2 環境でも Windows 版 Docker Desktop ではなく **WSL2（Ubuntu）内に直接 Docker Engine を導入する構成**にすると、本番と同等の構成になり、ホスト側 Ollama への接続もシンプルになります。
> * 本構成では Python / Node.js / `ffmpeg` / `faster-whisper` / VOICEVOX Engine / SQLite がすべてコンテナ側で完結するため、ホスト（Linux/WSL2）側への個別インストールは不要です。

---

## 1. 前提条件

* **OS / アーキテクチャ**: Ubuntu 24.04 LTS（WSL2 利用時は `systemd` 有効状態）
  * **本番想定機**: NVIDIA GB10（Linux `arm64` / `aarch64`・128GB Unified Memory）
* **GPU 要件（`compose.gpu.yaml` 利用時のみ）**: ホスト側に **NVIDIA ドライバ** と **NVIDIA Container Toolkit** が導入済みであること
* **ホスト側 Ollama**: インストール済みで `ollama.service` が稼働していること
* **ディスク・メモリ目安**:
  * 標準3モデル（`llama3.1:latest` 約 4.9 GB ＋ `qwen2.5:14b` 約 9.0 GB ＋ `gemma3:12b` 約 8.1 GB）
  * Docker イメージ（`app` + `voicevox/voicevox_engine:cpu-latest`、LAN 構成時は加えて `caddy:2-alpine`）: 数 GB
  * Whisper モデル: 通常（`small`）約 0.5 GB / GPU 構成（`large-v3-turbo`）約 1.6 GB
  * メモリ目安: 標準3モデル同時常駐時は 32 GB 以上推奨（16 GB 環境では下記の単一モデル設定変更例を利用してください）

---

## 2. Docker Engine の導入と GPU 確認（Ubuntu 24.04）

### 2.1 Docker Engine の導入（Ubuntu 24.04）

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

### 2.2 NVIDIA Container Toolkit の確認（GB10 / GPU 環境のみ）

`compose.gpu.yaml` を使用する場合は、ホスト側で GPU が認識されていること、および Docker コンテナから GPU を参照できることを事前に確認します。

```bash
# ホスト側の GPU / ドライバ認識確認
nvidia-smi

# NVIDIA Container Toolkit（nvidia-ctk）の導入確認とコンテナからの GPU 認識テスト
nvidia-ctk --version
docker run --rm --gpus all nvidia/cuda:12.6.0-base-ubuntu24.04 nvidia-smi
```

> [!NOTE]
> `docker run --rm --gpus all ... nvidia-smi` でエラーが出る場合は、`nvidia-container-toolkit` の導入および `sudo nvidia-ctk runtime configure --runtime=docker`・`sudo systemctl restart docker` の実施状況を確認してください。

---

## 3. Ollama の待受設定と標準モデルの取得

### 3.1 コンテナから接続できるよう待受アドレスと同時常駐を設定

`compose.yaml` では `app` コンテナから `http://host.docker.internal:11434`（`host-gateway` 経由）でホスト側 Ollama に接続します。
`ollama.service` の初期設定は `127.0.0.1:11434` のみ待受けるため、`0.0.0.0:11434` で待受けるように systemd override を追加します。また、標準3モデル構成では役割切り替え時の再ロード遅延を防ぐため `OLLAMA_MAX_LOADED_MODELS` と `OLLAMA_KEEP_ALIVE` も合わせて設定します。

```bash
sudo mkdir -p /etc/systemd/system/ollama.service.d
sudo tee /etc/systemd/system/ollama.service.d/override.conf > /dev/null <<'EOF'
[Service]
Environment="OLLAMA_HOST=0.0.0.0:11434"
Environment="OLLAMA_MAX_LOADED_MODELS=4"
Environment="OLLAMA_KEEP_ALIVE=-1"
EOF

sudo systemctl daemon-reload
sudo systemctl restart ollama
ss -tulpn | grep 11434
```

`*:11434` または `0.0.0.0:11434` が表示されれば準備完了です。

> [!WARNING]
> **LAN 共同利用時の Ollama（ポート 11434）アクセス制限について**:
> `OLLAMA_HOST=0.0.0.0:11434` を設定すると、ホスト側ファイアウォール等で制御しない限り LAN 内の他端末からも `11434` ポートへ直接到達できる状態になります。
> LAN 共同利用時は必ずセクション 4.3 手順 3 のファイアウォール設定を適用し、**Docker ブリッジ経由（`app` コンテナ）からの接続のみ許可して LAN 参加端末からの直接接続を遮断**してください。

### 3.2 標準3モデルの取得（`config/models.yaml` の標準設定）

現行の標準設定（[config/models.yaml](../config/models.yaml)）では、**進行役 `llama3.1:latest`・書記役 `qwen2.5:14b`・まとめ役 `gemma3:12b`** を使用します。オフラインにする前に、オンライン環境で 3 モデルすべてを事前取得してください。

```bash
ollama pull llama3.1:latest
ollama pull qwen2.5:14b
ollama pull gemma3:12b
ollama list
```

> [!NOTE]
> GPU なしの CPU 推論環境や初回モデルロード時は応答生成に数十秒かかる場合があります。タイムアウトが発生する場合は `config/models.yaml` の `ollama.request_timeout_sec`（初期値 `90`）を調整してください。なお、`request_timeout_sec` は **Ollama への HTTP リクエスト 1 回あたりの上限時間**です（長文会議の分割要約では、各チャンク抽出・最終統合のそれぞれのリクエスト単位で適用されます）。

> [!TIP]
> アプリ画面右側の「⚙️ 設定」ドロワーにある **「LLMモデル上書き（空欄で役割別設定）」** は初期状態で空欄になっており、空欄のまま使うと自動的に `config/models.yaml` の役割別モデルが使用されます。設定ドロワー内で各役割の割当モデルと導入状態（`🟢 準備完了` / `⚠️ 未取得`）を確認でき、設定不備や未取得モデルがある場合は画面右下にも警告通知が出ます。

### 3.3 設定変更例（環境に応じた別モデル構成への切り替え）

標準構成以外を使いたい場合は、`./config/models.yaml` を編集して全ロールまたは特定ロールのモデルを差し替えられます（`./config` はコンテナへマウントされているため、編集後は再ビルド不要で反映されます）。

#### 設定変更例 1：メモリ 16 GB クラスの検証 PC 向け単一モデル構成

メモリに余裕がない PC で検証する場合は、3 役割をすべて `llama3.1:latest` に統一します。

```yaml
agents:
  facilitator:
    model: "llama3.1:latest"
    temperature: 0.4
    cooldown_sec: 300
    silence_wait_ms: 2500
  scribe:
    model: "llama3.1:latest"
    temperature: 0.1
  summarizer:
    model: "llama3.1:latest"
    temperature: 0.2
    num_ctx: 8192
    max_input_chars: 12000
    chunk_chars: 4500
```

この場合は `ollama pull llama3.1:latest` のみ取得すれば動作します。

#### 設定変更例 2：大容量メモリ／NVIDIA GB10 向け別モデル構成

大容量環境でまとめ役をより大型モデル（例：`qwen2.5:32b` や `gemma4:26b`）に変更する場合は、該当ロールの `model` を書き換えて事前に `ollama pull` してください。

```yaml
  summarizer:
    model: "qwen2.5:32b"    # 例：大容量環境向けのまとめ役変更例
    temperature: 0.2
    num_ctx: 8192
    max_input_chars: 12000
    chunk_chars: 4500
```

```bash
# 変更したモデルを追加取得する例
ollama pull qwen2.5:32b
```

---

## 4. アプリのビルド・起動（ローカル検証 / LAN共同利用）

公開範囲（`local` / `lan`）と GPU の有無（`compose.gpu.yaml`）は独立して組み合わせて指定できます。

### 4.1 ローカル検証起動（`APP_ENV=local`・既定・`127.0.0.1:8000` 限定）

追加の `.env` 設定なしで起動でき、ホストの `127.0.0.1:8000` のみに公開されます（WSL2 上で起動した場合も Windows 側ブラウザの `http://localhost:8000` から接続できます。別端末から直接アクセスはできません）。

```bash
cd ~/projects/meeting-facilitator-ai
docker compose up --build
```

バックグラウンドで起動する場合は `-d` を付けます。

```bash
docker compose up -d --build
```

> [!NOTE]
> `APP_ENV=local` で `APP_SECRET_KEY` を未設定のまま起動すると、起動ごとに安全な乱数鍵が自動生成されます（固定署名鍵は廃止されています）。そのためコンテナを再起動した場合はブラウザで再ログインが必要です。

### 4.2 本番 Linux / GB10 ローカル起動（NVIDIA GPU・`127.0.0.1:8000` 限定）

NVIDIA Container Toolkit を導入済みの環境で、同一端末（または SSH ポートフォワード経由）のみで利用する場合は `compose.gpu.yaml` のみを併用します（Whisper が `large-v3-turbo` / `cuda` になります）。

```bash
docker compose -f compose.yaml -f compose.gpu.yaml up -d --build
```

### 4.3 LAN 共同利用起動（`APP_ENV=lan`・Caddy HTTPS 経由・許可 LAN 限定）

複数の参加者が別端末のブラウザから接続する場合は、`compose.lan.yaml` を併用します。`compose.lan.yaml` は `app` コンテナの `APP_ENV` を `lan` に固定し、平文 HTTP ポート（8000）をホストへ公開せず、Caddy による HTTPS（443 番ポート・`tls internal`・`remote_ip` 制限）経由でのみ公開します。

1. **`.env` の作成と秘密値の生成**（秘密値はログや Git リポジトリへ残さないでください）:

```bash
cd ~/projects/meeting-facilitator-ai
cp .env.example .env
chmod 600 .env

# ランダムな APP_SECRET_KEY（32文字以上）を生成（どちらか一方）
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
openssl rand -base64 32
```

`.env` を編集して以下を設定します（`APP_PASSCODE` と `APP_SECRET_KEY` のどちらか一方でも未設定・空白・既定値・長さ不足の場合はアプリが起動を停止します）。

```dotenv
APP_PASSCODE=<8文字以上の環境固有パスコード>
APP_SECRET_KEY=<上記で生成した32文字以上のランダム文字列>
LAN_HOST=<GB10等のLAN内IPアドレスまたはホスト名（例: 192.168.10.50）>
LAN_ALLOWED_CIDRS=<許可するLANのCIDR（例: 192.168.10.0/24。未指定時は private_ranges）>
# 必要に応じて待ち受けIP・ポートを変更する場合のみ指定
# LAN_BIND_IP=0.0.0.0
# LAN_HTTPS_PORT=443
```

2. **LAN モードで起動**:

```bash
# GPU あり（GB10 等）の場合
docker compose -f compose.yaml -f compose.gpu.yaml -f compose.lan.yaml up -d --build

# CPU 環境の場合
docker compose -f compose.yaml -f compose.lan.yaml up -d --build
```

3. **ポート公開とファイアウォール・アクセス制限の確認**:
   * `docker compose ... ps` およびホスト側の `ss -tulpn` で、ホスト外部へ公開されているのが Caddy の `443/tcp` のみであり、`app`（`8000/tcp`）と `voicevox`（`50021/tcp`）がコンテナ内部限定（ホスト未公開）であることを確認します。

```bash
# コンテナ状態と公開ポートの確認（GPU + LAN 構成の例。CPU 環境では -f compose.gpu.yaml を外す）
docker compose -f compose.yaml -f compose.gpu.yaml -f compose.lan.yaml ps
ss -tulpn | grep -E ':(443|8000|11434|50021)\b'
```

   * ホスト側ファイアウォール（`ufw` 等）を有効化する場合は、**SSH ポートを先に許可**した上でデフォルト受信を拒否し、許可した LAN サブネットからの `443/tcp` と、Docker ブリッジインターフェース（`docker0` および Compose が作成する `br-*`）経由の `11434/tcp` のみを許可します（LAN からの `11434` / `8000` / `50021` への直接接続は許可しないでください）。

```bash
# 例: ufw による最小公開設定（SSH は接続中のポートを必ず維持してください）
sudo ufw allow OpenSSH
sudo ufw default deny incoming
sudo ufw allow from 192.168.10.0/24 to any port 443 proto tcp

# Compose が使用する Docker ブリッジ名（例: br-xxxxxxxxxxxx）を確認し、そこからの 11434/tcp のみ許可
ip -brief link show type bridge
sudo ufw allow in on docker0 to any port 11434 proto tcp
sudo ufw allow in on <Composeのbr-インターフェース名> to any port 11434 proto tcp

sudo ufw enable
sudo ufw status numbered
```

   * **参加端末・`app` コンテナからの接続要件確認**:
     実環境導入時には、許可された参加端末と `app` コンテナの双方から以下の接続要件を満たすことを確認してください。

| 接続元 | 接続先 | 期待結果 | 確認方法の例 |
| :--- | :--- | :--- | :--- |
| 参加端末 | HTTPS `443`（`https://<LAN_HOST>`） | ログイン・会議画面・`wss://` が利用できる | 参加端末ブラウザでログインし会議画面を開く |
| 参加端末 | Ollama `11434` / FastAPI `8000` / VOICEVOX `50021` | いずれも直接接続できない（拒否またはタイムアウト） | 参加端末から `curl -I --max-time 3 http://<LAN_HOST>:11434` 等が失敗すること |
| `app` コンテナ | ホスト Ollama `11434`・`voicevox` `50021` | モデル取得と音声合成が成功する | ブラウザ上部の接続バッジ・`/api/health` が正常になること |

4. **Caddy ルート証明書の書き出しと参加端末への信頼登録**:
   Caddy の内部 CA 秘密鍵・設定は専用の Docker 名前付きボリューム（`caddy_data` / `caddy_config`）に分離されており、`app` コンテナ（`./data:/app/data`）からは参照できません。LAN 内での HTTPS 通信およびブラウザのマイク入力（`getUserMedia`）・WebSocket（`wss://`）・`Secure` Cookie を正常に動作させるため、公開ルート証明書のみを書き出して参加端末へ登録します（GPU + LAN 構成の場合は `-f compose.gpu.yaml` を付けても同じコマンドで取得できます）。

```bash
docker compose -f compose.yaml -f compose.lan.yaml cp \
  caddy:/data/caddy/pki/authorities/local/root.crt /tmp/caddy-local-root.crt
```

   書き出した `/tmp/caddy-local-root.crt` を安全に各端末へ配布し、OS へインストールしてください（`./data/` 配下へ秘密鍵や Caddy データを混在させないでください）。
   * **Windows**: `root.crt` をダブルクリック →「証明書のインストール」→「現在のユーザー（またはローカルコンピューター）」→「証明書をすべて次のストアに配置する」→「信頼されたルート証明機関」を選択して完了。
   * **macOS**: `root.crt` をダブルクリックして「キーチェーンアクセス」へ追加 →「システム」キーチェーン内の `Caddy Local Authority` を開く →「信頼」→「この証明書を使用するとき」を「常に信頼」に変更。
   * **iPadOS / iOS**: ファイルを端末で開いてプロファイルをインストール →「設定」＞「一般」＞「VPNとデバイス管理」でプロファイルを適用 →「設定」＞「一般」＞「情報」＞「証明書信頼設定」でルート証明書を有効化。
   * **Android**: 「設定」＞「セキュリティとプライバシー」＞「暗号化と認証情報」＞「証明書のインストール」＞「CA 証明書」から選択。
   * 登録後、別端末ブラウザで `https://<LAN_HOST>` を開き、証明書警告なしで `.env` のパスコードによりログインでき、マイク録音・音声応答・複数端末間のリアルタイム WebSocket 同期が動作することを確認します。

   > [!TIP]
   > **既存の `./data/caddy/` 構成から同じ CA を引き継ぐ場合の移行手順**:
   > 以前の `./data/caddy/data` で発行したルート証明書をそのまま維持したい場合は、停止した状態で以下を実行して `caddy_data` ボリュームへ移行し、旧ディレクトリを削除してください（`caddy` コンテナ再作成後も同じルート証明書で接続できます）。
   >
   > ```bash
   > docker compose -f compose.yaml -f compose.lan.yaml stop caddy
   > docker compose -f compose.yaml -f compose.lan.yaml run --rm --no-deps \
   >   -v ./data/caddy/data:/src:ro --entrypoint sh caddy -c "cp -a /src/. /data/"
   > docker compose -f compose.yaml -f compose.lan.yaml run --rm --no-deps \
   >   -v ./data/caddy/config:/src:ro --entrypoint sh caddy -c "cp -a /src/. /config/"
   > rm -rf ./data/caddy
   > docker compose -f compose.yaml -f compose.lan.yaml up -d caddy
   > ```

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
# LAN 構成を併用している場合は -f compose.lan.yaml も付けて実行してください
docker compose -f compose.yaml -f compose.gpu.yaml exec app python -m backend.audio --download
docker compose -f compose.yaml -f compose.gpu.yaml exec app python -m backend.audio --check
```

`[OK] Whisperモデル '...' はローカルにキャッシュ済みです` と表示されればキャッシュ取得は完了です。

> [!IMPORTANT]
> **`--check` はファイル存在確認のみです（GPU 実音声確認が必須）**:
> `python -m backend.audio --check` はキャッシュディレクトリの存在確認のみを行い、CUDA / CTranslate2 によるモデルのロードまでは検証しません。GB10（`arm64` / `cuda` / `float16`）環境へ導入する際は、以下を実機で確認してください。
>
> 1. `app` コンテナ内から CUDA デバイスが認識されていることを確認する（例：`docker compose -f compose.yaml -f compose.gpu.yaml exec app python -c "import ctranslate2; print(ctranslate2.get_cuda_device_count())"` が `1` 以上であること）。
> 2. ブラウザで会議画面を開き、実際のマイク音声（日本語）を録音して `large-v3-turbo` による文字起こしが `libcublas` / `libcudnn` 等のエラーなしで完了すること、および `nvidia-smi` やコンテナログで GPU が使用されていることを確認する。

### オフライン運用前の最終チェックリスト

Wi-Fi を切断する前に、以下の 3 点がローカルに揃っていることを確認してください（フロントエンド資産・VOICEVOX 話者データ・Silero VAD モデルはコンテナ内に同梱済みのため追加ダウンロード不要です）。

1. **Docker イメージ・サービス状態**: `docker compose ... ps` で `app` と `voicevox`（LAN 構成時は加えて `caddy`）が `Up` であること
2. **Ollama モデル**: `ollama list` に `config/models.yaml` の各役割（`facilitator` / `scribe` / `summarizer`）で指定した**すべてのモデル**が表示されること（標準構成なら `llama3.1:latest`・`qwen2.5:14b`・`gemma3:12b`）。画面の「⚙️ 設定」ドロワーでも役割ごとの `🟢 準備完了` を確認できます
3. **Whisper モデル**: `docker compose ... exec app python -m backend.audio --check` が `[OK]` になり、かつ本番 GPU 環境では実音声 1 発話以上の文字起こしに成功していること

---

## 6. 音声入力・音声合成とブラウザからの動作確認

### 6.1 音声入出力の仕組み

* **音声入力（マイク録音）**: ブラウザの `navigator.mediaDevices.getUserMedia` + `MediaRecorder` で録音し、バックエンドへ送信します。Linux / WSL 側へのマイクドライバや PulseAudio 設定は不要です。
* **文字起こし（STT）**: `app` コンテナ内の `ffmpeg` + `faster-whisper` が処理します（`./data/whisper_models` のローカルキャッシュを優先読み込みし、未取得時のみ初回オンラインダウンロードを試みます）。
* **音声合成（TTS）**: `voicevox` コンテナ（`voicevox/voicevox_engine:cpu-latest`）が自動で起動・連携します。
* **永続化（SQLite）**: Python 標準ライブラリの `sqlite3` を使用しており、別途 DB 導入は不要です。データは `./data/app.db` に自動保存されます。

### 6.2 確認手順（Windows / Linux / LAN別端末ブラウザ）

1. ブラウザでアクセス URL を開く
   * **ローカル検証（`APP_ENV=local`）**: **`http://localhost:8000`**（同一 PC 限定）
   * **LAN 共同利用（`APP_ENV=lan`）**: **`https://<LAN_HOST>`**（セクション 4.3 のルート証明書を登録済みの別端末）
   * **重要**: ブラウザのセキュリティ仕様（Secure Context 要件）により、`getUserMedia`（マイク入力）は `localhost` または信頼された HTTPS 環境でのみ動作します。`http://172.x.x.x:8000` 等の平文 IP アクセスではマイクがブロックされるため、LAN 共同利用時は必ず Caddy 経由の HTTPS を使用してください。
2. パスコードでログインする（ローカル検証の既定値は **`1234`**、LAN 共同利用は `.env` で設定した環境固有の `APP_PASSCODE`）
3. 画面上部のステータスバッジが **`🟢 LLM接続中（自動）`** と **`🟢 VOICEVOX`** になっていることを確認し、画面右側の「⚙️ 設定」ドロワー（または `/api/health`）で役割別モデルの `🟢 準備完了` と Whisper の実効設定（GB10 GPU 構成時は `large-v3-turbo` / `cuda`）を確認する
4. 案件・会議を作成して会議画面へ進み、マイクアクセスを許可して音声対話や文字起こし・議事ボード更新（別端末でのリアルタイム WebSocket 同期を含む）が動作することを確認する

---

## 7. よくある確認・トラブルシュート

| 症状 | 主な原因と対処 |
| :--- | :--- |
| コンテナ起動時に `SecurityConfigError` で停止する（未定義 `APP_ENV` / 初期値・未設定エラー） | `APP_ENV` は `local` または `lan` のみ有効です。`compose.lan.yaml` 利用時（`APP_ENV=lan`）は、`.env` の `APP_PASSCODE`（8文字以上・初期値不可）と `APP_SECRET_KEY`（32文字以上のランダム文字列）の両方を設定し、`docker compose ... up -d` で再起動してください（秘密値はログへ出力されません）。 |
| ローカル起動でコンテナ再起動後に再ログインを求められる | `APP_ENV=local` で `APP_SECRET_KEY` 未設定時は起動ごとに安全な乱数鍵を自動生成するため正常な仕様です。再度ログインしてください。 |
| LAN の別端末でログイン直後に未認証に戻る・WebSocket が切れる | HTTP 接続や自己署名証明書未信頼の状態では `Secure` Cookie が送信されません。セクション 4.3 の手順でルート証明書を端末へ信頼登録し、`https://<LAN_HOST>`（443 番）でアクセスしてください。 |
| 画面が **`🟡 デモ動作（Ollama未接続）`** または **`🔴 Ollama未接続（接続エラー）`** になる | ホスト側 Ollama が `127.0.0.1:11434` のみ待受になっている可能性があります。セクション 3.1 の `OLLAMA_HOST=0.0.0.0:11434` 設定と `sudo systemctl restart ollama` を確認してください。 |
| モデルの呼び出しがエラー・タイムアウトする | `ollama list` に `config/models.yaml` の全モデルがあるか確認してください。複数モデル分担時に毎回ロード待ちが発生する場合はセクション 3.1 の `OLLAMA_MAX_LOADED_MODELS` / `OLLAMA_KEEP_ALIVE` を設定してください。CPU 推論で時間がかかる場合は `config/models.yaml` の `request_timeout_sec` を増やしてください。 |
| 画面右下に「モデル設定の読み込み不備」警告が出る | `config/models.yaml` の欠落・構文エラー・必須項目・数値範囲不備により安全な既定値へフォールバックしています。「⚙️ 設定」ドロワーで原因を確認し、`config/models.yaml` を修正してください。 |
| 画面右下に「Ollamaモデルが未取得です」と警告が出る | `config/models.yaml` で指定したモデルがホスト側 Ollama に `pull` されていません。オンライン環境で該当モデルを `ollama pull <モデル名>` で取得してください。 |
| オフライン環境で「Whisperモデルが未取得」エラーが出る | Whisper モデルが `./data/whisper_models` に保存されていません。オンライン環境でセクション 5 の `docker compose exec app python -m backend.audio --download` を実行してください。 |
| `WhisperRuntimeError`（`libcublas.so.12` / `libcudnn.so.9` 不足や CUDA 初期化失敗）が出る | `compose.gpu.yaml` 利用時のコンテナ内 CUDA / cuDNN ライブラリ不足または NVIDIA Container Toolkit 未設定が原因です。セクション 2.2 とセクション 5 の `ctranslate2.get_cuda_device_count()` を確認し、切り分けのために一時的に CPU 動作へ戻す場合は `-f compose.gpu.yaml` を外して起動してください（`Dockerfile` の依存補完が必要な場合は `main` へ PR で反映してください）。 |
| `ufw` 有効化後に `app` コンテナから Ollama に接続できない／参加端末から `11434` に接続できてしまう | Docker ブリッジ（`docker0` や Compose の `br-*`）からの `11434/tcp` 許可が抜けているか、逆に `11434/tcp` を LAN サブネット全体へ許可しています。セクション 4.3 手順 3 の `ip -brief link show type bridge` と `sudo ufw status numbered` を確認してください。 |
| 「会議を締める」時に確認モーダル（未照合アクション候補検知／下書き再確認）や上限超過エラーが出る | まとめ役が発言ログ・ボードから抽出したアクション候補に未照合項目がある場合（`409`）や確認待ち中に内容が更新された場合（`409`）は安全のため確認ダイアログが表示されます。内容を確認して「このまま確定する」を選ぶか、入力上限超過時は `config/models.yaml` の `summarizer.max_input_chars` 等を見直してください。 |
| マイクボタンが動作しない | ブラウザのURLが `http://localhost:8000`（または信頼済み HTTPS）になっているか、OS・ブラウザのマイク権限が許可されているか確認してください。 |
