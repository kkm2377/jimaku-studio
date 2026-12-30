# Jimaku Studio 3.1 チュートリアル（日本語）

初めて導入する方でも **10 分以内** に最初の字幕を作成・再生できるよう手順をまとめました。Chrome 拡張なしで Web スタジオ（`/video`）だけで完結します。

[한국어](TUTORIAL.ko.md) · [English](TUTORIAL.md) · [README](../README.ja.md)

## 1. お使いの PC に合った構成

`Jimaku Studio 3.1` では `STT_ENGINE=auto` が既定値になり、OS を自動判定して適切な音声認識エンジンを選びます。

| 環境 | 自動選択される STT | 推奨 Whisper モデル（`WHISPER_MODEL_SIZE`） | 無料ローカル翻訳・校正 | 速度の目安 |
|---|---|---|---|---|
| **Mac（Apple Silicon, M1〜M4）** | `mlx`（MLX Whisper） | `large-v3-turbo`（既定） | Ollama `gemma4:12b` | 最も高速で快適 |
| **Windows / Linux（NVIDIA GPU）** | `local`（`faster-whisper`） | `large-v3-turbo`（既定） | Ollama `gemma4:12b` | 高速（CUDA） |
| **Windows / Linux（CPU のみ）** | `local`（`faster-whisper`） | `medium` または `small` | Ollama `gemma4:12b` | 実時間前後〜やや低速 |
| **Intel Mac** | `local`（`faster-whisper`） | `medium` または `small` | Ollama `gemma4:12b` | CPU 性能に依存 |

> **ローカル LLM を 1 本に統一**: 無料ローカル AI モードでは、翻訳・任意校正とも `gemma4:12b` だけで動作します。従来の翻訳専用モデルを使いたい場合は `backend/.env` で `OLLAMA_TRANSLATION_MODEL=translategemma:12b` を指定できます。

## 2. 事前準備

1. **Python 3.11**（または `uv`）をインストールします。
2. 動画・音声から音声を取り出すため **FFmpeg** を用意します。
   - macOS: `brew install ffmpeg`
   - Windows（PowerShell）: `winget install Gyan.FFmpeg`
3. 無料ローカル AI を使う場合は **[Ollama](https://ollama.com/download)** を起動し、次の 1 行を実行します。

```bash
ollama pull gemma4:12b
```

## 3. インストールと起動

### macOS / Linux

```bash
bash setup_jimaku.sh local
bash start_jimaku.sh
```

### Windows（PowerShell）

リポジトリのフォルダーで PowerShell を開き、次を実行します。

```powershell
.\setup_jimaku.ps1 local
.\start_jimaku.ps1
```

ブラウザーで `http://127.0.0.1:8000/video` が自動的に開きます（開きたくない場合は `.\start_jimaku.ps1 -NoBrowser`）。

> **API モードのみ使う場合**: `local` の代わりに `api` を指定してセットアップ（`.\setup_jimaku.ps1 api` / `bash setup_jimaku.sh api`）し、`backend/.env` を編集してください。詳細は [API モード設定](API_MODE.md) を参照してください。

## 4. 10 秒サンプル SRT で体験する

1. 画面上部の **3 ステップ開始ガイド** でエンジン状態を確認します。
   - Ollama モデルが未取得の場合は、表示された `ollama pull gemma4:12b` をコピーして実行してください。
2. サンプルボタンをクリックすると、短い韓国語 SRT（`hello.ko.srt`）と **韓国語 → 日本語** が自動設定されます。
3. **開始** をクリックして翻訳を実行します。
4. 完了後、右側の **字幕ファイル** カードから `KO`・`JA`・`KO + JA` の `.srt` をダウンロードできます。

## 5. 手持ちの動画（MP4 など）から字幕を作る

1. 作業の種類で **動画・音声 → 字幕** を選びます。
2. 動画（MP4・MKV・MOV など）や音声（MP3・WAV など）をドラッグ＆ドロップするか、ファイル／フォルダー選択で指定します。
3. 言語を確認して **開始** をクリックします。
4. **受付 → 音声認識 → 翻訳 → 品質検査 → 出力** の 5 段階が終わり次第、各 `.srt` をダウンロードできます。

## 6. 作成した字幕の再生方法

- **VLC / PotPlayer**: 再生中のウィンドウへ `.srt` ファイルをそのままドラッグ＆ドロップします。
- **任意 Chrome 拡張（`Jimaku Studio · SRT`）**:
  1. `chrome://extensions` を開き **デベロッパーモード** をオンにします。
  2. **パッケージ化されていない拡張機能を読み込む** で本リポジトリの `extension/` を選択します。
  3. 標準 HTML 動画があるタブで拡張アイコンを押し、`.srt` を選択すると同期（±0.5 秒）・文字サイズ・位置を調整できます。

## 7. よくある質問（FAQ）

### Q1. Windows でスクリプト実行がブロックされます（`ExecutionPolicy`）。
現在の PowerShell セッションだけ実行を許可してください。

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\setup_jimaku.ps1 local
```

### Q2. CPU ノート PC だと音声認識に時間がかかります。
`backend/.env` で `WHISPER_MODEL_SIZE=medium` または `small` に変更して再起動してください。

### Q3. ポート `8000` がすでに使用中です。
`backend/.env` の `PORT` を `8001` などに変更して再起動してください。

### Q4. 「Ollama サーバーを先に起動してください」と表示されます。
Ollama アプリを起動するか `ollama serve` を実行した後、画面右上の更新ボタンを押してください。

### Q5. Demucs ボーカル分離 / Silero VAD が選べません。
v3.1 から初期インストールを軽量化するため、大容量の前処理パッケージ（`torch`・`torchaudio`・`demucs`）は任意インストールへ分離しました。

- macOS / Linux: `bash setup_jimaku.sh local --with-preprocess`
- Windows: `.\setup_jimaku.ps1 local -WithPreprocess`
