# YaJarvis-Hermes — Джарвис на Яндекс Станции с мозгом Hermes Agent

[English version →](README.en.md)

Связка для умной колонки Яндекс Станция с прошивкой [YaJarvis](https://github.com/newfpv/YaJarvis), в которой
распознавание речи, «мозг» и озвучка вынесены на домашний ПК с [Hermes Agent](https://hermes-agent.nousresearch.com/docs).

Проверено на **Яндекс Станция Мини 1 (YNDX-0004)** с YaJarvis 0.11.7 / 0.11.8 (arm64 core, armhf userland).

```
┌──────────────── Яндекс Станция (YaJarvis, classic) ────────────────┐
│ слово «Джарвис»  →  VAD  →  Lua-плагин hermes-brain                │
│                                  │  HTTP (X-Bridge-Token)          │
└──────────────────────────────────┼─────────────────────────────────┘
                                   ▼
┌──────────────── Домашний ПК: hermes_bridge.py (:8787) ──────────────┐
│  POST /stt_raw  → faster-whisper (small → large-v3-turbo)          │
│  POST /chat     → hermes -z <prompt> -t terminal,skills,memory,file │
│  POST /tts_raw  → Silero v5_ru (xenia/baya/kseniya) или Piper      │
│  POST /result   → договаривание длинного ответа (фоновые задачи)    │
└─────────────────────────────────────────────────────────────────────┘
```

Вместо TTS моста можно включить штатный «свой пайплайн» со сторонним плагином
[station-voice](https://github.com/rsgrinko/yajarvis-station-voice) — тогда колонка говорит родным голосом Алисы,
а STT и LLM остаются на `hermes-brain`.

## Состав репозитория

| Файл | Что это |
|---|---|
| `bridge/hermes_bridge.py` | HTTP-мост: STT (faster-whisper), LLM (Hermes CLI), TTS (Silero/Piper), фоновые ответы |
| `bridge/requirements.txt` | Python-зависимости моста |
| `bridge/token.example.txt` | пример файла токена (`bridge/token.txt`, в `.gitignore`) |
| `plugin/hermes-brain/` | Lua-плагин для YaJarvis: `plugin.json`, `main.lua` (v1.5.0) |
| `plugin/jarvis-plugin.zip` | готовый архив для загрузки в панель YaJarvis |
| `scripts/hermes-jarvis-bridge.service` | systemd user unit для моста |
| `LICENSE` | MIT |

## Как это работает

Плагин `hermes-brain` объявляет `provides: [llm, stt, tts]` и в профиле ассистента («Свой пайплайн») подставляется
на место распознавания, модели и озвучки. Он ходит на мост обычным HTTP через `jarvis.fetch`:

| Эндпоинт моста | Назначение |
|---|---|
| `GET /health` | `{"ok":true,"stt":true,"tts":true}` |
| `POST /stt` | `{audio_b64 (wav 16 кГц), language}` → `{text}` (старый путь, лимит тела 1 МБ) |
| `POST /stt_raw` | сырой WAV в теле (`body_base64` в Lua — лимит 3 МБ), заголовки `X-Bridge-Token`, `X-Language` |
| `POST /tts` | `{text, voice}` → `{audio: b64(PCM16LE mono 16 кГц), rate}` (лимит ответа 1 МБ) |
| `POST /tts_raw` | `{text, voice}` → сырой PCM16 16 кГц (`response_encoding="base64"` — лимит ответа 4 МБ ≈ 90 с речи) |
| `POST /chat` | `{messages, wait_ms}` → `{text}` или `{pending: id}` (Hermes не успел за `wait_ms`) |
| `POST /result` | `{id}` → `{text}` / `{pending:true}` — плагин добирает ответ и договаривает через `jarvis.say` |

Если Hermes не уложился в бюджет вызова плагина (`llm.chat` в Lua — 20 с), плагин отвечает «Секунду, уточняю.»,
забирает ответ по `/result` по таймеру и произносит его через `jarvis.say`. В `bridge/hermes_bridge.py` вызов
Hermes ограничен `BRIDGE_CHAT_TIMEOUT` (по умолчанию 16.5 с), фоновый — `BRIDGE_BG_TIMEOUT` (45 с).

## Установка

### 1. Мост на ПК

```bash
git clone <этот репозиторий> ~/YaJarvis-Hermes
cd ~/YaJarvis-Hermes/bridge
python3.11 -m venv venv
./venv/bin/pip install -r requirements.txt
cp token.example.txt token.txt && openssl rand -hex 24 > token.txt   # токен моста
```

Модели:

* **whisper** — скачивается сам при первом запуске в `bridge/models/whisper` (`small`), тяжёлая `large-v3-turbo`
  догружается для перепроверки неуверенных фраз;
* **Silero TTS** — положите `v5_ru.pt` в `bridge/models/silero/` (или укажите `BRIDGE_SILERO_PATH`);
* **Piper** — голоса `ru_RU-irina-medium.onnx`, `ru_RU-natasha-medium.onnx`, `ru_RU-dmitri-medium.onnx`
  (+ `.onnx.json`) в `bridge/models/piper/`.

Запуск и автозагрузка:

```bash
cp scripts/hermes-jarvis-bridge.service ~/.config/systemd/user/
systemctl --user enable --now hermes-jarvis-bridge.service
curl -s http://127.0.0.1:8787/health
```

Переменные окружения моста: `BRIDGE_PORT` (8787), `BRIDGE_TOKEN` (или `token.txt`), `HERMES_BIN` (по умолчанию
`hermes` из `PATH`), `BRIDGE_MODEL` (модель для `--model`, по умолчанию — из конфига Hermes), `BRIDGE_TOOLSETS`, `BRIDGE_CHAT_TIMEOUT`, `BRIDGE_BG_TIMEOUT`, `BRIDGE_WAIT_MS`,
`BRIDGE_WHISPER_MODEL`, `BRIDGE_WHISPER_HEAVY`, `BRIDGE_HA_URL`, `BRIDGE_HA_TOKEN_ENV`, `BRIDGE_HA_LIGHTS`.

Home Assistant (необязательно): задайте `BRIDGE_HA_URL=http://<ха>:8123`, имя env-переменной с токеном в
`BRIDGE_HA_TOKEN_ENV` (например `HA_TOKEN`) и список устройств в `BRIDGE_HA_LIGHTS` — эти данные попадут в промпт
агенту, и он сможет включать свет через `curl` к REST API HA (тулсет `terminal`).

### 2. Плагин на колонку

В панели YaJarvis (`http://<ip-колонки>:8080` → Плагины → загрузить свой плагин) загрузите
`plugin/jarvis-plugin.zip`. Пересобрать архив после правки кода:

```bash
cd plugin/hermes-brain && zip ../jarvis-plugin.zip plugin.json main.lua
```

В настройках плагина укажите:

* `url` — `http://<ip ПК>:8787`;
* `token` — значение из `bridge/token.txt`;
* `voice` — голос TTS моста (`xenia`, `baya`, `kseniya`, `irina`, `natasha`, `dmitri`).

`network_allow` в `plugin.json` должен содержать IP вашего ПК.

### 3. Профиль ассистента

Профиль (например «Джарвис»): режим **«Свой пайплайн»** (`engine: classic`), STT = `hermes-brain`,
LLM = `hermes-brain`, TTS = `hermes-brain` (или `station-voice` для голоса Алисы).

## Выбор модели (мозг)

Hermes сам выбирает модель из `~/.hermes/config.yaml` (`model.default`); мост может переопределить её через
`BRIDGE_MODEL` (флаг `-m` у `hermes -z`), не меняя модель остальных сессий. Проверено на голосовых запросах
(Станция Мини 1, ноябрь 2026 — декабрь 2026):

| Модель | «Который час» | «Погода в Москве» | Примечание |
|---|---|---|---|
| `deepseek/deepseek-v4.1-flash-1214` (routerai) | ~4,5 с | ~5,1 с | модель по умолчанию |
| `sber/gigachat-4-37b` (routerai) | ~3,5 с | ~3,7 с | быстрее, хорошо зовёт инструменты; без подсказок в промпте зачем-то лезет за погодой в Home Assistant |

В промпт моста добавлены подсказки: время — через `date` (часы и минуты точно), погода — open-meteo, новости — RSS.

## Настройки колонки, которые пришлось подобрать (Мини 1)

Всё ниже проверено на Станции Мини 1; на других моделях может отличаться.

| Настройка | Значение | Почему |
|---|---|---|
| `mic_gain_db` | 12 | микрофон Мини 1 очень тихий (peak ~0.02–0.04 при фоне ~0.003); 18 даёт больше ложных срабатываний |
| `mic_boost_db` | 12 | усиление для пути распознавания |
| `wake_sensitivity` | 6 | 8 — слишком много ложных активаций |
| `voice_barge_in` | **false** | AEC на Мини 1 в режиме AliceBridge не работает (`ERLE ~0.2 дБ`): при `true` колонка слышит первый звук своего ответа, считает это перебиванием и сбрасывает ответ (`перебивание, сброс очереди ответа`) — «затык на первом звуке и тишина» |
| `wake_reply_enabled` | **false** | отклик «Рада вас слышать» тоже слышен микрофоном и глушит диалог при `voice_barge_in=false` (`hides_answer_echo` → в диалог идёт тишина, через 15 с `разговор: нет ответа модели — закрываю сессию`) |
| `stt_silence_s` | 0.7 | пауза, после которой фраза считается законченной |

Перебить ответ можно словом активации (`wake_interrupt: true`).

## Ограничения песочницы Lua в YaJarvis (и как мы их обошли)

`jarvis.fetch`: тело `body` ≤ 1 МБ, `body_base64` ≤ 3 МБ, ответ utf8 ≤ 1 МБ (≤ 4 МБ при
`response_encoding = "base64"`, `body_base64` ≤ 3 МБ). Бюджеты вызовов: `llm.chat` 20 с, `stt.transcribe` 30 с,
`tts.speak` 30 с, таймер — 20 с.

* ответы TTS длиннее 22 с не влезали в 1 МБ → плагин 1.4.0 ходит на `/tts_raw` с `response_encoding="base64"`
  и возвращает `body_base64` как есть (лимит 4 МБ ≈ 90 с), текст режется по границе предложения на ~1100 символов;
* длинные фразы (wav > ~20 с) в JSON-теле давали `HTTP body больше 1 МБ` → плагин 1.5.0 шлёт звук на `/stt_raw`
  через `body_base64` (сырой WAV в теле, ≤ 3 МБ), мост режет запись до 45 с;
* долгий ответ Hermes (> 16.5 с) → плагин говорит «Секунду, уточняю.» и договаривает через `jarvis.say`
  после опроса `/result`.

## Качество распознавания

Микрофон Мини 1 тихий, а фон комнаты слышен, поэтому в мосте:

* **SNR-гейт**: кадры по 30 мс, если p95/p15 < 3.0 или p95 < 0.0015 — это не речь, возвращается пустая строка
  (иначе whisper на усиленном шуме галлюцинирует «Редактор субтитров…»);
* нормализация пика до 0.9 — **только** для речи;
* отбрасываются сегменты с `no_speech_prob > 0.6` и типовые галлюцинации («редактор субтитров», «субтитры»,
  «спасибо за просмотр»…);
* **каскад моделей**: сначала `small` (~2 с), если её `avg_logprob < -0.55` или `no_speech_prob > 0.25` —
  та же запись перепроверяется на `large-v3-turbo` (~8 с; обе модели держатся в памяти).

Пример из отладки: «Расскажи последние новости Москвы» — `small` выдала «Душканы Патрии Новости Москвы»,
после каскада — правильный текст.

## Озвучка

* **Silero v5_ru** (голоса `baya`, `kseniya`, `xenia`, `aidar`, `eugene`; `models/silero/v5_ru.pt`) — основной;
* **Piper** (`irina`, `natasha`, `dmitri`) — фолбэк и альтернатива;
* числа, даты, дроби и латиница разворачиваются в слова (`num2words` + транслитерация) перед синтезом;
* **родной голос Алисы**: сторонний плагин `station-voice` (TTS через `uniproxy.alice.yandex.net`, 13 голосов,
  по умолчанию `shitova.us`) — в профиле `tts_engine = station-voice`, `tts_voice = shitova.us`. Это неофициальный
  endpoint (может отвалиться), и текст ответа уходит в Яндекс. Фолбэк — вернуть TTS `hermes-brain`.

## Ограничения и что не сделано

* Hermes отвечает 4–10 с (зависит от модели и инструментов) — это основная часть задержки;
* перебивание голосом поверх ответа на Мини 1 отключено, пока не работает AEC (остаётся перебивание словом активации);
* синхронный стриминг ответа (sentence-by-sentence) не реализован — ответ озвучивается после того, как готов текст
  или фраза «Секунду, уточняю.» + `jarvis.say`.

## Лицензия

MIT, © WildFox24, 2026. Проект не связан с Яндексом; YaJarvis и Hermes Agent — сторонние проекты со своими лицензиями.
