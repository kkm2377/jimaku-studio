# Jimaku Studio（字幕スタジオ）

**韓国語動画・所有メディア向けのローカル優先 韓日バイリンガル字幕スタジオ — Apple Silicon MLX · Ollama · FastAPI · 任意導入 Chrome 拡張**

*Chrome 拡張を入れなくても始められます。Web スタジオ (`/video`) にローカル動画ファイルをドラッグ＆ドロップするだけで、最初の日本語／韓日同時 `.srt` 字幕を作成できます。*

[English](README.md) · [한국어](README.ko.md) · [日本語](README.ja.md)

[![CI](https://github.com/kkm2377/jimaku-studio/actions/workflows/ci.yml/badge.svg)](https://github.com/kkm2377/jimaku-studio/actions/workflows/ci.yml)
![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![Version](https://img.shields.io/badge/Version-2.1.1-emerald.svg)

---

## スクリーンショット

| Web 字幕スタジオ (`/video`) | Chrome 拡張ポップアップ (`Jimaku STUDIO`) |
|---|---|
| ![Web Studio Dark](docs/images/studio-dashboard-dark.png) | ![Popup Dark](docs/images/popup-watch-dark.png) |

---

## 2 つの実行モードを選ぶ

Jimaku Studio は用途に応じて 2 つのモードを選べます。**ローカルモードが失敗しても、有料 API へ自動的に切り替わることはありません。**

| モード | おすすめの対象 | 対応 OS | ローカルモデル取得 | API 課金 |
|---|---|---|---|---|
| **1. 無料ローカル AI モード** | API 課金なし・自分の端末内で完結させたい場合 | Apple Silicon Mac (`mlx-whisper` + `Ollama`), Linux/Windows (`STT_ENGINE=local` の `faster-whisper` + `Ollama`) | 必要（約 10〜20GB） | **0 円（API キー不要）** |
| **2. クラウド API モード** | 重いローカル AI モデルを入れずに軽量構成で使いたい場合 | macOS / Linux / Windows (Python 3.10+) | 不要 | ご自身の Google Cloud 無料枠・課金設定に従う |

---

## クイックスタート

### 事前準備
- **Python 3.11+**（クラウドモードは 3.10+ 対応、Apple Silicon MLX は 3.11+ 推奨）
- **FFmpeg**（macOS: `brew install ffmpeg` / Ubuntu: `apt install ffmpeg`）
- *（無料ローカル AI モード）* **[Ollama](https://ollama.com)** を起動しておく（`ollama serve`）

### 方法 1 — 無料ローカル AI モード（API 課金なし）

```bash
git clone https://github.com/kkm2377/jimaku-studio.git
cd jimaku-studio/backend
python3 -m venv venv
source venv/bin/activate
pip install -r requirements-ai.txt
cp .env.ai.example .env

ollama pull translategemma:12b
ollama pull gemma4:12b

uvicorn app.main:app --host 127.0.0.1 --port 8000
```

> **Linux / Windows の場合**: `backend/.env` で `STT_ENGINE=local` を設定すると、`mlx-whisper` の代わりに `faster-whisper` が使われます。

### 方法 2 — 軽量クラウド API モード（ローカル AI モデル不要）

```bash
git clone https://github.com/kkm2377/jimaku-studio.git
cd jimaku-studio
./setup_no_ai.sh
```

`setup_no_ai.sh` は `backend/.env` が存在しない場合のみ `.env.example` をコピーするため、既存設定を上書きしません。`backend/.env` にご自身の Google Cloud 認証情報を設定して `./start_jimaku.sh` で起動してください。

**起動確認**: ブラウザで **`http://127.0.0.1:8000/video`** を開き、右上が **接続済み**、処理設定に選択したエンジンが表示されていれば準備完了です。

---

## ステップ別ガイド（3 つの基本操作）

### 1. ローカル動画 → 日本語／韓日同時 SRT を作成（拡張機能不要）
1. **`http://127.0.0.1:8000/video`** を開きます。
2. 動画ファイル（`MP4`, `MKV`, `WebM`, `MOV`, `M4V`）をドロップ、またはローカルパスを入力します（同一 PC で一致すればアップロードを省略し、元の動画フォルダへ非破壊で配置します）。
3. 元言語（韓国語）・翻訳先（日本語）・必要に応じて **同時字幕** を選択し、**開始** をクリックします。
4. 5 段階モニターで進捗を確認し、完成した `ko.srt` / `ja.srt` / `dual.srt` をダウンロードします。

### 2. 既存の韓国語 `.srt` → タイムコード維持のまま日本語／同時 `.srt` 変換
1. Chrome 拡張ポップアップの **字幕ライブラリ** → **SRT 変換** を開きます。
2. 韓国語 `.srt` をドロップすると、番号とタイムコードを保ったまま日本語／同時字幕を生成します（既存の同名ファイルは上書きしません）。

### 3. 任意の Chrome 拡張機能（オーバーレイ表示・シンク調整）
1. [GitHub Releases](https://github.com/kkm2377/jimaku-studio/releases) から `jimaku-studio-extension-v2.1.1.zip` をダウンロードして展開します。
2. `chrome://extensions` で **デベロッパーモード** を有効にし、**パッケージ化されていない拡張機能を読み込む** から展開したフォルダを選択します。
3. 再生中の字幕シンク調整ショートカット: `Alt+Shift+Left/Right`（±0.5 秒）、`Alt+Shift+0`（リセット）、`Alt+Shift+S`（表示切替）。

---

## トラブルシューティング（FAQ）

| 症状・エラー | 最初に確認すること | 対処方法 |
|---|---|---|
| サーバーに接続できない／ポート `8000` 競合 | `lsof -i :8000` で競合プロセスを確認 | 別プロセスを止めるか `--port 8010` で起動し、拡張設定のサーバー URL を変更 |
| `ffmpeg not found` | `ffmpeg -version` を実行 | FFmpeg をインストールしてサーバーを再起動 |
| Ollama に接続できない／モデル未取得 | `ollama list` と `ollama serve` を確認 | `ollama pull translategemma:12b` と `ollama pull gemma4:12b` を実行 |
| `No module named 'mlx_whisper'` / `'demucs'` | `requirements-ai.txt` を入れたか確認 | 仮想環境内で `pip install -r backend/requirements-ai.txt` を実行 |
| クラウドモードで音声認識がブロックされる | `backend/.env` の `ALLOW_GCP_FREE_TRIAL_SPEECH` を確認 | 意図しない課金防止のため既定は `false` です。利用枠を確認した上で有効化してください |

---

## テストとライセンス

```bash
cd backend && python3 -m pytest -q
cd extension && node --test
```

- 本リポジトリに個人の API キーや OAuth 認証情報は含まれていません。Google Drive 同期を使う場合は `backend/.env` の `GDRIVE_CLIENT_CONFIG_JSON` にご自身の Desktop OAuth JSON を設定してください。
- 本ソフトウェアは利用権限を持つ動画・字幕の個人学習およびアクセシビリティ補助を目的としており、DRM の回避は行いません。
- ライセンス: [MIT License](LICENSE)
