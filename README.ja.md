# Jimaku Studio（字幕スタジオ）

**韓国語動画・配信向けのローカル優先 韓日バイリンガル字幕スタジオ — Apple Silicon MLX · Ollama · FastAPI · Chrome 拡張機能 (MV3)**

[English](README.md) · [한국어](README.ko.md) · [日本語](README.ja.md)

[![CI](https://github.com/kkm2377/jimaku-studio/actions/workflows/ci.yml/badge.svg)](https://github.com/kkm2377/jimaku-studio/actions/workflows/ci.yml)
![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![Version](https://img.shields.io/badge/Version-2.1.0-emerald.svg)

---

## スクリーンショット

| Web 字幕スタジオ (`/video`) | Chrome 拡張ポップアップ (`Jimaku STUDIO`) |
|---|---|
| ![Web Studio Dark](docs/images/studio-dashboard-dark.png) | ![Popup Dark](docs/images/popup-watch-dark.png) |

---

## 主な機能

- **ローカル優先 AI パイプライン**: Apple Silicon 上の `mlx-whisper` (`large-v3-turbo`)・`htdemucs` ボーカル分離・`Ollama` (`translategemma:12b` / `gemma4:12b`) により、クラウド課金なしで高品質な韓国語・日本語・二言語同時字幕を生成できます。必要に応じて Google Cloud Translation / Speech-to-Text V2 等もオプトインで利用可能です。
- **品質ゲートと高精度シンク補正**: 繰り返しハルシネーションや冒頭ゴースト字幕を除去し、広告区間 (CSAI/SSAI)・CC 基準点・音声相互相関によるズレ補正で字幕タイミングを安定化します。
- **Web 字幕スタジオ (`/video`)**: ローカル動画パスの自動検出（アップロード不要で動画フォルダへ字幕配置）、同名候補の選択、作品プリセット、5段階の進捗モニター、フィルタ付きリアルタイムログを備えています。
- **Chrome 拡張機能 (`extension/`)**: リアルタイム字幕翻訳、長時間安定タブ音声録音（エピソード自動分割・障害復旧）、キーボードでのシンク調整 (`Alt+Shift+Left/Right/0/S`)、字幕スタイルライブプレビュー、SRT 同時字幕変換に対応しています。

---

## クイックスタート

### 1. バックエンドの起動（Apple Silicon ローカル AI）
```bash
git clone https://github.com/kkm2377/jimaku-studio.git
cd jimaku-studio/backend
python3 -m venv venv && source venv/bin/activate
pip install -r requirements-ai.txt
cp .env.ai.example .env

ollama pull translategemma:12b
ollama pull gemma4:12b

uvicorn app.main:app --host 127.0.0.1 --port 8000
```

軽量なクラウド専用モードを使う場合はリポジトリルートで `./setup_no_ai.sh` を実行し、`backend/.env.example` を `backend/.env` にコピーして起動します。起動後 **`http://localhost:8000/video`** にアクセスしてください。

### 2. Chrome 拡張機能の読み込み
1. Chrome で `chrome://extensions` を開き、**デベロッパーモード** を有効化
2. **パッケージ化されていない拡張機能を読み込む** をクリックし、`extension/` フォルダを選択

### 3. テストの実行
```bash
cd backend && python3 -m pytest -q
cd extension && node --test
```

---

## ご利用上の注意とライセンス

- 本リポジトリには個人の API キーや OAuth 認証情報は含まれていません。Google Drive 同期を利用する場合は、ご自身の Google Cloud Desktop OAuth JSON を `backend/.env` の `GDRIVE_CLIENT_CONFIG_JSON` に設定してください。
- 本ソフトウェアは個人の語学学習・ローカル動画の字幕生成・アクセシビリティ補助を目的としており、DRM の回避や著作物の無断再配布は行いません。各サービスの利用規約遵守は利用者の責任となります。
- ライセンス: [MIT License](LICENSE)
