# Jimaku Studio 3.1

**動画・音声からタイムコード付き字幕を作成し、既存の SRT はタイミングを保ったまま翻訳できます。** 韓国語から日本語への翻訳を主な用途として設計しています。Chrome 拡張なしで Web スタジオをご利用いただけます。

[チュートリアル（初めての方へ）](docs/TUTORIAL.ja.md) · [English](README.md) · [한국어](README.ko.md) · [変更履歴](CHANGELOG.md)

![Jimaku Studio 3.0 Web スタジオ](docs/images/studio-dark.png)

<details>
<summary>その他のスクリーンショット（ライトモード · SRT 翻訳 · 軽量 Chrome SRT ビューアー）</summary>

| ライトモード | 既存 SRT 翻訳 | 任意 Chrome ビューアー（`activeTab`） |
|---|---|---|
| ![ライトモード](docs/images/studio-light.png) | ![SRT 翻訳](docs/images/studio-srt-dark.png) | ![Chrome SRT ビューアー](docs/images/extension-popup-dark.png) |

</details>

## モードの選択

| | 無料ローカル AI（既定） | API モード（明示的に選択） |
|---|---|---|
| 音声認識 | `STT_ENGINE=auto`: Apple Silicon は MLX Whisper、Windows/Linux/Intel Mac は `faster-whisper` を自動選択 | Google Cloud Speech-to-Text V2、またはインストール済みのローカル Whisper。SRT のみなら不要 |
| 翻訳・校正 | Ollama `gemma4:12b` 1 本で翻訳・任意校正に対応（`translategemma:12b` も指定可） | OpenAI 互換チャット API または Google Cloud Translation NMT。韓国語→日本語は互換 API による任意の校正が可能 |
| データ・料金 | 処理は端末内。API 料金なし。最初のモデル取得には時間と容量が必要です。 | 選んだ事業者に音声や字幕テキストを送信し、料金がかかる場合があります。ローカルから自動で切り替わることはありません。 |

## インストール

Python 3.11 または uv を用意し、処理する権限のあるファイルをご使用ください。

**無料ローカル（macOS / Linux / Windows）**

1. [Ollama](https://ollama.com/download) を起動し、`ollama pull gemma4:12b` を 1 回実行します。
2. リポジトリのルートで実行します（任意の Demucs/VAD が必要な場合のみ `--with-preprocess` / `-WithPreprocess` を付与）。
   - macOS / Linux: `bash setup_jimaku.sh local` → `bash start_jimaku.sh`
   - Windows（PowerShell）: `.\setup_jimaku.ps1 local` → `.\start_jimaku.ps1`
3. [Web スタジオ](http://127.0.0.1:8000/video) の **3 ステップ開始ガイド** から 10 秒サンプル SRT を試せます。詳しい手順は [日本語チュートリアル](docs/TUTORIAL.ja.md) を参照してください。

**API モード**

1. `bash setup_jimaku.sh api` の後、`backend/.env` で `JIMAKU_MODE=api` とエンジンを確認します。既存の設定ファイルは上書きされません。
2. OpenAI 互換翻訳では `TRANSLATION_ENGINE=openai`、`OPENAI_API_BASE_URL`、`OPENAI_API_KEY`、`OPENAI_MODEL` を指定します。既存 SRT の翻訳だけなら `STT_ENGINE=none` で利用できます。
3. 動画・音声から作るには Google Cloud の音声認識 V2 またはローカル Whisper が別途必要です。チャット API だけで音声からタイムコード付き字幕を作ることはできません。
4. `bash start_jimaku.sh` を実行して [Web スタジオ](http://127.0.0.1:8000/video) を開きます。[プロバイダーの設定とトラブル対処](docs/API_MODE.md)

## 最初の字幕

1. **SRT を翻訳:** [韓国語の短いサンプル](examples/hello.ko.srt) またはお手元の UTF-8 SRT を選び、言語を選択して開始。元のタイムコードは維持されます。
2. **動画・音声から作成:** ファイルまたはフォルダーを選び、言語を設定して開始。フォルダー内のファイルの送信が終わるまでタブを開いたままにしてください。進捗を確認し、翻訳・原文・二言語の利用可能な SRT をダウンロードします。原本は上書きされません。
3. **任意の Chrome ビューアー:** `chrome://extensions` のデベロッパーモードで、パッケージ化されていない拡張機能として `extension/` を読み込みます。標準 HTML 動画のあるタブで拡張アイコンを押し、ダウンロードした SRT を選択してください。表示、同期（±0.5 秒・リセット）、文字サイズ、表示位置を調節できます。別フレームの動画やブラウザー内部のページは対象外です。

   **最近の視聴:** `이 기기에 기록` をオンにすると、字幕で実際に約30秒視聴した直近5件のファイル名・ページURL・再生位置・長さと小さなSRTを端末内だけに保存します。開いたりシークしただけでは順番は変わりません。選んだ回は**現在のタブで**開き、未完了の動画だけ保存位置に移動します。自動再生はしません。別のサイトに移動したときは到着後に拡張機能をもう一度クリックしてください。複数の動画や不確かなURL・長さは自動復元せず、大きなSRTは再選択が必要です。オフにすると履歴を消去します。

## v2.1.1 からの移行

設定や作成済み字幕を先にバックアップし、可能であれば新しいフォルダーで v3 を導入してください。旧モードフラグ、タブ録音、配信サービス専用機能、クレジットツール、Drive 連携は利用できません。従来の機能が必要な場合は [v2.1.1 タグ](https://github.com/kkm2377/jimaku-studio/releases/tag/v2.1.1) を別のフォルダーで使用してください。LAN に公開する場合は信頼できるネットワークでのみ明示的に設定してください。

テスト: `cd backend && python -m pytest -q` と `cd extension && node --test`。実際の Apple Silicon モデルや課金 API の動作はお使いの環境で確認してください。
