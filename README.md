# micAI

会議の音声をパソコン上で録音し、議事録としてまとめるアプリです。

対面の会話も、Zoom や Google Meet などのオンライン会議も、その両方も扱えます。システムはローカル上で完結します。要約は、Ollamaで行います。


## できること

- **対面**: マイク収録
- **オンライン**: システム音声収録
- **ハイブリッド**
- 録音を文字起こしし、議事録で要約
- 外部音声ファイルからも議事録を作成可能

## セットアップ

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

### 要約用 LLM

1. **Ollama**
   1. https://ollama.com/でインストール
   2. `irm https://ollama.com/install.ps1 | iex`
   3. `ollama pull llama3.2`
   4. Ollama を起動したままにする


## 起動

```powershell
.\.venv\Scripts\Activate.ps1
python app.py
```
ブラウザでmicAIが開きます。

## オンラインの収録ポイント

## オンライン会議を録音するとき

1. 会議を始め、スピーカーまたはヘッドホンから音声が聞こえる状態にする
2. アプリで「オンライン会議」を選ぶ
3. 実際に音が出ている再生デバイスを選ぶ（通常は「既定の再生デバイス」のままでよい）
4. 収録を開始する

収録中は音量の目安が表示されます。5秒以上音が来ないと警告が出ます。

## 出力

| 種類 | 場所 |
|------|------|
| 録音 WAV | `recordings/` |
| Markdown 議事録 | `summaries/` |


###　使用技術
- Python
- Gradio（ブラウザの操作画面）
- faster-whisper（音声の文字起こし）
- Ollama 
- マイク録音と、パソコンから出る音の取り込み（Windows）
