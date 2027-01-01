# YaJarvis-Hermes — a Yandex Station smart speaker with a Hermes Agent brain

[Русская версия →](README.md)

A setup for a Yandex Station smart speaker running [YaJarvis](https://github.com/newfpv/YaJarvis) firmware where
speech recognition, the "brain" and speech synthesis are offloaded to a home PC running
[Hermes Agent](https://hermes-agent.nousresearch.com/docs).

Tested on **Yandex Station Mini 1 (YNDX-0004)** with YaJarvis 0.11.7 / 0.11.8 (arm64 core, armhf userland).

```
┌──────────────── Yandex Station (YaJarvis, classic mode) ───────────┐
│ wake word "Джарвис"  →  VAD  →  Lua plugin hermes-brain            │
│                                  │  HTTP (X-Bridge-Token)          │
└──────────────────────────────────┼─────────────────────────────────┘
                                   ▼
┌──────────────── Home PC: hermes_bridge.py (:8787) ──────────────────┐
│  POST /stt_raw  → faster-whisper (small → large-v3-turbo)          │
│  POST /chat     → hermes -z <prompt> -t terminal,skills,memory,file │
│  POST /tts_raw  → Silero v5_ru (xenia/baya/kseniya) or Piper       │
│  POST /result   → long-running answer delivery (background jobs)    │
└─────────────────────────────────────────────────────────────────────┘
```

Optionally, instead of the bridge TTS you can use the third-party
[station-voice](https://github.com/rsgrinko/yajarvis-station-voice) plugin, which speaks with the native Alice voice
while STT and LLM stay on `hermes-brain`.

## Repository layout

| File | Purpose |
|---|---|
| `bridge/hermes_bridge.py` | HTTP bridge: STT (faster-whisper), LLM (Hermes CLI), TTS (Silero/Piper), background answers |
| `bridge/requirements.txt` | Python dependencies of the bridge |
| `bridge/token.example.txt` | token file example (`bridge/token.txt`, git-ignored) |
| `plugin/hermes-brain/` | Lua plugin for YaJarvis: `plugin.json`, `main.lua` (v1.5.0) |
| `plugin/jarvis-plugin.zip` | ready-to-upload archive for the YaJarvis panel |
| `scripts/hermes-jarvis-bridge.service` | systemd user unit for the bridge |
| `LICENSE` | MIT |

## How it works

The `hermes-brain` plugin declares `provides: [llm, stt, tts]` and is selected in the assistant profile
("Custom pipeline" mode) as the STT engine, the LLM engine and the TTS engine. It talks to the bridge over plain HTTP
via `jarvis.fetch`:

| Bridge endpoint | Purpose |
|---|---|
| `GET /health` | `{"ok":true,"stt":true,"tts":true}` |
| `POST /stt` | `{audio_b64 (16 kHz wav), language}` → `{text}` (legacy path, 1 MB body limit) |
| `POST /stt_raw` | raw WAV in the body (`body_base64` in Lua — 3 MB limit), headers `X-Bridge-Token`, `X-Language` |
| `POST /tts` | `{text, voice}` → `{audio: b64(PCM16LE mono 16 kHz), rate}` (1 MB response limit) |
| `POST /tts_raw` | `{text, voice}` → raw PCM16 16 kHz (`response_encoding="base64"` — 4 MB response limit ≈ 90 s of speech) |
| `POST /chat` | `{messages, wait_ms}` → `{text}` or `{pending: id}` (Hermes did not finish within `wait_ms`) |
| `POST /result` | `{id}` → `{text}` / `{pending:true}` — the plugin collects the answer and speaks it with `jarvis.say` |

If Hermes exceeds the plugin call budget (Lua `llm.chat` — 20 s), the plugin replies "Секунду, уточняю."
("One second, checking"), polls `/result` on a timer and then says the answer with `jarvis.say`. In
`bridge/hermes_bridge.py` the Hermes call is capped by `BRIDGE_CHAT_TIMEOUT` (16.5 s by default) and background jobs
by `BRIDGE_BG_TIMEOUT` (45 s).

## Installation

### 1. Bridge on the PC

```bash
git clone <this repository> ~/YaJarvis-Hermes
cd ~/YaJarvis-Hermes/bridge
python3.11 -m venv venv
./venv/bin/pip install -r requirements.txt
cp token.example.txt token.txt && openssl rand -hex 24 > token.txt   # bridge token
```

Models:

* **whisper** — downloaded automatically on first start into `bridge/models/whisper` (`small`); the heavy
  `large-v3-turbo` model is downloaded for re-checking uncertain phrases;
* **Silero TTS** — put `v5_ru.pt` into `bridge/models/silero/` (or set `BRIDGE_SILERO_PATH`);
* **Piper** — voices `ru_RU-irina-medium.onnx`, `ru_RU-natasha-medium.onnx`, `ru_RU-dmitri-medium.onnx`
  (+ `.onnx.json`) into `bridge/models/piper/`.

Run and enable autostart:

```bash
cp scripts/hermes-jarvis-bridge.service ~/.config/systemd/user/
systemctl --user enable --now hermes-jarvis-bridge.service
curl -s http://127.0.0.1:8787/health
```

Bridge environment variables: `BRIDGE_PORT` (8787), `BRIDGE_TOKEN` (or `token.txt`), `HERMES_BIN` (defaults to
`hermes` from `PATH`), `BRIDGE_MODEL` (model override for `--model`; empty = Hermes config default), `BRIDGE_TOOLSETS`, `BRIDGE_CHAT_TIMEOUT`, `BRIDGE_BG_TIMEOUT`, `BRIDGE_WAIT_MS`,
`BRIDGE_WHISPER_MODEL`, `BRIDGE_WHISPER_HEAVY`, `BRIDGE_HA_URL`, `BRIDGE_HA_TOKEN_ENV`, `BRIDGE_HA_LIGHTS`.

Home Assistant (optional): set `BRIDGE_HA_URL=http://<ha-host>:8123`, the name of the env variable holding the token
in `BRIDGE_HA_TOKEN_ENV` (e.g. `HA_TOKEN`) and a device list in `BRIDGE_HA_LIGHTS` — this goes into the agent prompt,
so it can control lights with `curl` against the HA REST API (the `terminal` toolset).

### 2. Plugin on the speaker

In the YaJarvis panel (`http://<speaker-ip>:8080` → Plugins → upload a custom plugin) upload
`plugin/jarvis-plugin.zip`. To rebuild the archive after editing the code:

```bash
cd plugin/hermes-brain && zip ../jarvis-plugin.zip plugin.json main.lua
```

Plugin settings:

* `url` — `http://<pc-ip>:8787`;
* `token` — the value from `bridge/token.txt`;
* `voice` — bridge TTS voice (`xenia`, `baya`, `kseniya`, `irina`, `natasha`, `dmitri`).

`network_allow` in `plugin.json` must list your PC's IP address.

### 3. Assistant profile

Assistant profile (e.g. "Джарвис"): **Custom pipeline** mode (`engine: classic`), STT = `hermes-brain`,
LLM = `hermes-brain`, TTS = `hermes-brain` (or `station-voice` for the native Alice voice).

## Choosing the model (the brain)

Hermes takes its model from `~/.hermes/config.yaml` (`model.default`); the bridge can override it with
`BRIDGE_MODEL` (the `-m` flag of `hermes -z`) without touching other sessions. Measured on voice-style requests
(Station Mini 1, late 2026):

| Model | "What time is it?" | "Weather in Moscow" | Notes |
|---|---|---|---|
| `deepseek/deepseek-v4.1-flash-1214` (routerai) | ~4.5 s | ~5.1 s | default model |
| `sber/gigachat-4-37b` (routerai) | ~3.5 s | ~3.7 s | faster, tool calls work well; without prompt hints it tries Home Assistant for weather |

The bridge prompt contains hints: time via `date` (exact hours and minutes), weather via open-meteo, news via RSS.

## Speaker settings we had to tune (Station Mini 1)

Everything below was verified on Station Mini 1; other models may differ.

| Setting | Value | Why |
|---|---|---|
| `mic_gain_db` | 12 | the Mini 1 microphone is very quiet (peak ~0.02–0.04 vs noise floor ~0.003); 18 causes more false captures |
| `mic_boost_db` | 12 | gain for the recognition path |
| `wake_sensitivity` | 6 | 8 triggers too many false wake-ups |
| `voice_barge_in` | **false** | AEC does not work on the Mini 1 in AliceBridge mode (`ERLE ~0.2 dB`): with `true` the speaker hears the first sound of its own answer, treats it as a barge-in and drops the answer (`перебивание, сброс очереди ответа`) — "a hiccup on the first sound and then silence" |
| `wake_reply_enabled` | **false** | the wake acknowledgement ("Рада вас слышать") is also heard by the microphone and, with `voice_barge_in=false`, mutes the dialog (`hides_answer_echo` → silence is fed to the session, and after 15 s `разговор: нет ответа модели — закрываю сессию`) |
| `stt_silence_s` | 0.7 | silence that marks the end of an utterance |

The answer can still be interrupted with the wake word (`wake_interrupt: true`).

## YaJarvis Lua sandbox limits (and how we worked around them)

`jarvis.fetch`: request `body` ≤ 1 MB, `body_base64` ≤ 3 MB, utf8 response ≤ 1 MB (≤ 4 MB with
`response_encoding = "base64"`, `body_base64` ≤ 3 MB). Call budgets: `llm.chat` 20 s, `stt.transcribe` 30 s,
`tts.speak` 30 s, timer — 20 s.

* TTS answers longer than 22 s did not fit into 1 MB → plugin 1.4.0 calls `/tts_raw` with
  `response_encoding="base64"` and returns `body_base64` as is (4 MB limit ≈ 90 s); text is cut at sentence boundaries
  to ~1100 characters;
* long phrases (wav > ~20 s) in a JSON body failed with `HTTP body больше 1 МБ` → plugin 1.5.0 sends audio to
  `/stt_raw` via `body_base64` (raw WAV in the body, ≤ 3 MB); the bridge trims recordings to 45 s;
* slow Hermes answers (> 16.5 s) → the plugin says "Секунду, уточняю." and finishes speaking via `jarvis.say` after
  polling `/result`.

## Recognition quality

The Mini 1 microphone is quiet and room noise is audible, so the bridge does the following:

* **SNR gate**: 30 ms frames; if p95/p15 < 3.0 or p95 < 0.0015 the clip is not speech and an empty string is returned
  (otherwise whisper hallucinates on amplified noise — "Редактор субтитров…" and friends);
* peak normalisation to 0.9 is applied to speech **only**;
* segments with `no_speech_prob > 0.6` and typical hallucinations ("редактор субтитров", "субтитры",
  "спасибо за просмотр"…) are dropped;
* **model cascade**: `small` first (~2 s); if its `avg_logprob < -0.55` or `no_speech_prob > 0.25`, the same clip is
  re-checked with `large-v3-turbo` (~8 s; both models stay in memory).

Debug example: "Расскажи последние новости Москвы" — `small` produced "Душканы Патрии Новости Москвы"; after the
cascade the text is correct.

## Speech synthesis

* **Silero v5_ru** (`baya`, `kseniya`, `xenia`, `aidar`, `eugene`; `models/silero/v5_ru.pt`) — default;
* **Piper** (`irina`, `natasha`, `dmitri`) — fallback / alternative;
* numbers, dates, fractions and Latin words are expanded into Russian words (`num2words` + transliteration) before
  synthesis;
* **native Alice voice**: third-party `station-voice` plugin (TTS via `uniproxy.alice.yandex.net`, 13 voices, default
  `shitova.us`) — set `tts_engine = station-voice`, `tts_voice = shitova.us` in the profile. The endpoint is
  unofficial (may break) and the answer text is sent to Yandex. Fallback: switch TTS back to `hermes-brain`.

## Limitations / not done yet

* Hermes takes 4–10 s to answer (depends on model and tools) — the main latency contributor;
* voice barge-in over a playing answer is disabled on the Mini 1 because AEC is broken (wake-word interruption works);
* no sentence-by-sentence streaming — the answer is voiced once the full text is ready, or via "Секунду, уточняю."
  plus `jarvis.say`.

## License

MIT, © WildFox24, 2026. Not affiliated with Yandex; YaJarvis and Hermes Agent are third-party projects under their
own licenses.
