#!/usr/bin/env python3
"""Hermes bridge для YaJarvis: STT (faster-whisper), TTS (piper), LLM (Hermes CLI).

Слушает 0.0.0.0:8787 (порт/токен — env BRIDGE_PORT / BRIDGE_TOKEN или token.txt).
Эндпоинты:
  GET  /health -> {"ok": true, "stt": bool, "tts": bool}
  POST /stt    {"audio_b64": wav, "language": "ru"}  -> {"text": "..."}
  POST /tts    {"text": "...", "voice": "irina"}      -> {"audio": b64(pcm16le mono), "rate": 24000}
  POST /chat   {"messages": [...], "tools": [...]}   -> {"text": "..."}
Все POST требуют заголовок X-Bridge-Token.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
TOKEN = os.environ.get("BRIDGE_TOKEN") or open(os.path.join(BASE, "token.txt"), encoding="utf-8").read().strip()
PORT = int(os.environ.get("BRIDGE_PORT", "8787"))
HERMES = os.environ.get("HERMES_BIN", "hermes")
# Инструменты, доступные голосовому агенту (терминал нужен для HA и утилит).
TOOLSETS = os.environ.get("BRIDGE_TOOLSETS", "terminal,skills,memory,file")
CHAT_TIMEOUT = float(os.environ.get("BRIDGE_CHAT_TIMEOUT", "16.5"))
# Модель для голосового мозга (--model у hermes); пусто — модель по умолчанию из config.yaml.
HERMES_MODEL = os.environ.get("BRIDGE_MODEL", "")
BG_TIMEOUT = float(os.environ.get("BRIDGE_BG_TIMEOUT", "45"))
WAIT_MS = int(os.environ.get("BRIDGE_WAIT_MS", "10000"))
WHISPER_MODEL = os.environ.get("BRIDGE_WHISPER_MODEL", "small")
# Тяжёлая модель для перепроверки, когда small не уверен (avg_logprob < -0.55 / no_speech_prob > 0.25)
WHISPER_HEAVY = os.environ.get("BRIDGE_WHISPER_HEAVY", "large-v3-turbo")
# Промпт-подсказка whisper: пусто — без подсказки (список слов из промпта модель иногда «слышит» в тихой речи).
STT_PROMPT = os.environ.get("BRIDGE_STT_PROMPT", "")
AUDIO_DIR = os.path.join(BASE, "audio")
TTS_RATE = 16000
TTS_MAX_BYTES = 3000000

WHISPER_DIR = os.path.join(BASE, "models", "whisper")
PIPER_DIR = os.path.join(BASE, "models", "piper")
VOICES = {
    "irina": "ru_RU-irina-medium.onnx",
    "natasha": "ru_RU-natasha-medium.onnx",
    "dmitri": "ru_RU-dmitri-medium.onnx",
}
SILERO_SPEAKERS = ("baya", "kseniya", "xenia", "aidar", "eugene")
SILERO_PATH = os.environ.get("BRIDGE_SILERO_PATH", os.path.join(BASE, "models", "silero", "v5_ru.pt"))
SILERO_FALLBACK = os.path.join(BASE, "models", "silero", "v4_ru.pt")

_stt = {"model": None, "heavy": None, "lock": threading.Lock(), "ok": False}
_tts = {"voices": {}, "lock": threading.Lock(), "ok": False}
_silero = {"model": None, "lock": threading.Lock(), "ok": False}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def load_stt():
    from faster_whisper import WhisperModel
    t = time.time()
    _stt["model"] = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8", cpu_threads=8, download_root=WHISPER_DIR)
    _stt["ok"] = True
    log(f"whisper {WHISPER_MODEL} загружен за {time.time()-t:.1f} с")
    if WHISPER_HEAVY and WHISPER_HEAVY != WHISPER_MODEL:
        try:
            t2 = time.time()
            _stt["heavy"] = WhisperModel(WHISPER_HEAVY, device="cpu", compute_type="int8", cpu_threads=8, download_root=WHISPER_DIR)
            log(f"whisper {WHISPER_HEAVY} загружен за {time.time()-t2:.1f} с")
        except Exception as exc:  # noqa: BLE001
            log("heavy whisper не загружен:", type(exc).__name__, str(exc)[:120])


def load_tts():
    import warnings
    warnings.filterwarnings("ignore", category=DeprecationWarning)
    from piper import PiperVoice
    t = time.time()
    for name, fname in VOICES.items():
        path = os.path.join(PIPER_DIR, fname)
        if os.path.isfile(path):
            _tts["voices"][name] = PiperVoice.load(path)
    _tts["ok"] = bool(_tts["voices"])
    log(f"piper голоса: {list(_tts['voices'])} за {time.time()-t:.1f} с")


def load_silero():
    import warnings
    warnings.filterwarnings("ignore")
    import torch
    for path in (SILERO_PATH, SILERO_FALLBACK):
        if not os.path.isfile(path):
            continue
        try:
            t = time.time()
            model = torch.package.PackageImporter(path).load_pickle("tts_models", "model")
            model.to(torch.device("cpu"))
            _silero["model"] = model
            _silero["ok"] = True
            log(f"silero {os.path.basename(path)} загружен за {time.time()-t:.1f} с")
            return
        except Exception as exc:  # noqa: BLE001
            log("silero load failed", os.path.basename(path), type(exc).__name__, str(exc)[:120])


def stt(audio_b64: str, language: str = "ru") -> str:
    return stt_bytes(base64.b64decode(audio_b64), language)


def stt_bytes(raw: bytes, language: str = "ru") -> str:
    import numpy as np
    with wave.open(io.BytesIO(raw), "rb") as w:
        sr = w.getframerate()
        ch = w.getnchannels()
        frames = w.readframes(w.getnframes())
    pcm = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        pcm = pcm.reshape(-1, ch).mean(axis=1)
    if sr != 16000:
        n = int(len(pcm) * 16000 / sr)
        pcm = np.interp(np.linspace(0, len(pcm) - 1, n), np.arange(len(pcm)), pcm).astype(np.float32)
    if len(pcm) > 45 * 16000:  # длинные «фразы» из шума/ТВ не гоняем целиком
        pcm = pcm[:45 * 16000]
    # Гейт по SNR: микрофон Станции тихий (peak ~0.02-0.04), а фон комнаты ~0.003.
    # Усиливать шум нельзя — whisper на громком шуме галлюцинирует («Редактор субтитров…»).
    fl = 480  # 30 мс при 16 кГц
    if len(pcm) < fl * 4:
        return ""
    frames = np.array([np.sqrt(np.mean(pcm[i:i + fl] ** 2)) for i in range(0, len(pcm) - fl, fl)]) + 1e-9
    p15, p95 = float(np.percentile(frames, 15)), float(np.percentile(frames, 95))
    snr = p95 / p15
    if snr < 3.0 or p95 < 0.0015:
        return ""
    peak = float(np.max(np.abs(pcm)))
    if peak > 0 and peak < 0.85:
        pcm = pcm * min(0.9 / peak, 60.0)
    try:  # сохраняем последние записи для разбора качества распознавания
        os.makedirs(AUDIO_DIR, exist_ok=True)
        path = os.path.join(AUDIO_DIR, "stt-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4] + ".wav")
        with open(path, "wb") as f:
            f.write(raw)
        files = sorted(f for f in os.listdir(AUDIO_DIR) if f.endswith(".wav"))
        for old in files[:-60]:
            os.remove(os.path.join(AUDIO_DIR, old))
    except Exception:
        pass
    hallu = ("редактор субтитров", "субтитры", "корректор", "спасибо за просмотр", "продолжение следует", "подписывайтесь")
    with _stt["lock"]:
        kw = dict(language=language or "ru", vad_filter=True, beam_size=5,
                  condition_on_previous_text=False, initial_prompt=STT_PROMPT or None)
        segs = list(_stt["model"].transcribe(pcm, **kw)[0])
        uncertain = any(getattr(s, "avg_logprob", 0.0) < -0.55 or getattr(s, "no_speech_prob", 0.0) > 0.25 for s in segs)
        if segs and uncertain and _stt["heavy"] is not None:
            t0 = time.time()
            segs2 = list(_stt["heavy"].transcribe(pcm, **kw)[0])
            log(f"stt: small неуверен (lp {[round(s.avg_logprob,2) for s in segs]}) -> heavy {round(time.time()-t0,1)} с")
            segs = segs2
        parts = []
        for s in segs:
            t = s.text.strip()
            if not t:
                continue
            if getattr(s, "no_speech_prob", 0.0) > 0.6:
                continue
            if any(h in t.lower() for h in hallu):
                continue
            parts.append(t)
        return " ".join(parts).strip()


def tts_pcm(text: str, voice: str = "irina") -> bytes:
    import numpy as np
    text = normalize_for_tts(clip_text(text))
    text = clip_text(text, 1100)  # после нормализации числа превращаются в слова и текст длиннее
    used_silero = False
    if voice in SILERO_SPEAKERS and _silero["model"] is not None:
        try:
            with _silero["lock"]:
                audio = _silero["model"].apply_tts(text=text, speaker=voice, sample_rate=48000)
            sr = 48000
            arr = np.clip(np.asarray(audio, dtype=np.float32), -1, 1)
            used_silero = True
        except Exception as exc:  # noqa: BLE001
            log("silero error, fallback piper:", type(exc).__name__, str(exc)[:120])
    if not used_silero:
        with _tts["lock"]:
            v = _tts["voices"].get(voice) or next(iter(_tts["voices"].values()))
            parts, sr = [], 22050
            for chunk in v.synthesize(text):
                parts.append(chunk.audio_float_array.reshape(-1))
                sr = chunk.sample_rate
            if not parts:
                raise RuntimeError("piper вернул пустой звук")
            arr = np.concatenate(parts).astype(np.float32)
    audio16 = np.clip(arr * 32767.0, -32768, 32767).astype(np.int16)
    n = int(round(len(audio16) * TTS_RATE / sr))
    idx = np.linspace(0, len(audio16) - 1, n)
    res = np.interp(idx, np.arange(len(audio16)), audio16.astype(np.float32)).astype(np.int16)
    if len(res) * 2 > TTS_MAX_BYTES:
        res = res[: TTS_MAX_BYTES // 2]
    return res.tobytes()


def tts(text: str, voice: str = "irina") -> dict:
    pcm = tts_pcm(text, voice)
    return {"audio": base64.b64encode(pcm).decode("ascii"), "rate": TTS_RATE}


def clip_text(text: str, limit: int = 1200) -> str:
    """Режем только очень длинный ответ (~90 с речи): лимит 4 МБ ответа Lua-плагина (response_encoding=base64)."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    idx = max(cut.rfind("."), cut.rfind("!"), cut.rfind("?"))
    if idx >= 60:
        return cut[: idx + 1]
    idx = cut.rfind(" ")
    return cut[:idx] if idx > 0 else cut


def _ru_plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


_LATIN_MAP = {
    "iphone": "айфон", "ipad": "айпад", "macbook": "макбук", "wi-fi": "вай-фай", "wifi": "вай-фай",
    "home assistant": "хоум ассистент", "google": "гугл", "youtube": "ютуб", "telegram": "телеграм",
    "deepseek": "дипсик", "hermes": "гермес", "openai": "опен эй ай", "gemini": "джемини",
    "spotify": "спотифай", "alice": "алиса", "yandex": "яндекс", "chatgpt": "чат джи пи ти",
}
_LATIN_LETTERS = {
    "a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф", "g": "г", "h": "х", "i": "и", "j": "дж",
    "k": "к", "l": "л", "m": "м", "n": "н", "o": "о", "p": "п", "q": "кв", "r": "р", "s": "с", "t": "т",
    "u": "у", "v": "в", "w": "в", "x": "кс", "y": "й", "z": "з",
}


def _translit_word(word: str) -> str:
    low = word.lower()
    if low in _LATIN_MAP:
        return _LATIN_MAP[low]
    w = low
    for src, dst in (("sh", "ш"), ("ch", "ч"), ("zh", "ж"), ("kh", "х"), ("ph", "ф"), ("th", "т"),
                     ("yu", "ю"), ("ya", "я"), ("yo", "ё"), ("ts", "ц"), ("sch", "щ")):
        w = w.replace(src, dst)
    out = "".join(_LATIN_LETTERS.get(ch, ch) for ch in w)
    # хвост из цифр в латинском слове (Esp8266, GPT4): читаем по одной цифре
    m = re.match(r"^(.*?)(\d+)$", out)
    if m:
        digits = " ".join({"0": "ноль", "1": "один", "2": "два", "3": "три", "4": "четыре", "5": "пять",
                           "6": "шесть", "7": "семь", "8": "восемь", "9": "девять"}[c] for c in m.group(2))
        out = f"{m.group(1)} {digits}"
    return out


def normalize_for_tts(text: str) -> str:
    """Готовит текст для Silero: латиница → кириллица, числа/время/проценты → слова
    (Silero пропускает цифры и падает на латинице)."""
    from num2words import num2words

    def words(n) -> str:
        try:
            return num2words(int(n), lang="ru")
        except Exception:
            return str(n)

    # единицы, которые Silero читает странно
    text = re.sub(r"км\s*/\s*ч\b", "километров в час", text, flags=re.I)
    text = re.sub(r"м\s*/\s*с\b", "метров в секунду", text, flags=re.I)
    text = re.sub(r"°\s*C\b", "°C", text)

    # 1) фразы из словаря (в т.ч. многословные)
    for src in sorted(_LATIN_MAP, key=len, reverse=True):
        if " " in src or "-" in src:
            text = re.sub(re.escape(src), _LATIN_MAP[src], text, flags=re.I)

    # 2) градусы (до транслита, чтобы °C не стал «°к»)
    def _signed(sign, n):
        prefix = "минус " if sign in ("-", "−", "–") else ("плюс " if sign == "+" else "")
        return f"{prefix}{words(n)}"

    def deg_range_repl(m):
        a_sign, a, b_sign, b = m.group(1), int(m.group(2)), m.group(3), int(m.group(4))
        return f"от {_signed(a_sign, a)} до {_signed(b_sign, b)} {_ru_plural(b, 'градус', 'градуса', 'градусов')}"
    text = re.sub(r"([+\-−–]?)(\d+)\s*(?:…|\.\.\.|–|—)\s*([+\-−–]?)(\d+)\s*°\s*[CСFФ]?", deg_range_repl, text)

    def deg_repl(m):
        sign, n = m.group(1), int(m.group(2))
        return f"{_signed(sign, n)} {_ru_plural(n, 'градус', 'градуса', 'градусов')}"
    text = re.sub(r"([+\-−–]?)(\d+)\s*°\s*[CСFФ]?", deg_repl, text)

    # 3) время HH:MM
    def time_repl(m):
        h, mi = int(m.group(1)), int(m.group(2))
        out = f"{words(h)} {_ru_plural(h, 'час', 'часа', 'часов')}"
        if mi:
            out += f" {words(mi)} {_ru_plural(mi, 'минута', 'минуты', 'минут')}"
        return out
    text = re.sub(r"\b(\d{1,2}):(\d{2})\b", time_repl, text)

    # 4) разряды через пробел: 89 999 → 89999
    text = re.sub(r"\b(\d{1,3})(?:[ \u00a0](\d{3}))+\b", lambda m: re.sub(r"[ \u00a0]", "", m.group(0)), text)

    # 5) диапазоны: −2…−1 → минус два до минус один
    text = re.sub(r"(?<=[\d])\s*(?:…|\.\.\.|–|—)\s*(?=[−+\-]?\d)", " до ", text)

    # 6) деньги
    def money_repl(m):
        sign, whole, frac, unit = m.group(1), m.group(2), m.group(3), m.group(4)
        prefix = "минус " if sign in ("-", "−", "–") else ""
        if unit == "₽":
            out = f"{words(whole)} {_ru_plural(int(whole), 'рубль', 'рубля', 'рублей')}"
            if frac is not None:
                out += f" {words(frac)} {_ru_plural(int(frac), 'копейка', 'копейки', 'копеек')}"
            return prefix + out
        out = f"{words(whole)} {_ru_plural(int(whole), 'доллар', 'доллара', 'долларов')}"
        if frac is not None:
            out += f" {words(frac)} {_ru_plural(int(frac), 'цент', 'цента', 'центов')}"
        return prefix + out
    text = re.sub(r"([+\-−–]?)(\d+)(?:,(\d{2}))?\s*(₽|\$)", money_repl, text)

    # 7) проценты
    text = re.sub(r"(\d+)\s*%", lambda m: f"{words(m.group(1))} {_ru_plural(int(m.group(1)), 'процент', 'процента', 'процентов')}", text)

    # 8) десятичные дроби
    tenths = ["ноль десятых", "одна десятая", "две десятых", "три десятых", "четыре десятых",
              "пять десятых", "шесть десятых", "семь десятых", "восемь десятых", "девять десятых"]

    def dec_repl(m):
        whole, frac = m.group(1), m.group(2)
        if len(frac) == 1:
            return f"{words(whole)} и {tenths[int(frac)]}"
        if len(frac) == 2:
            f = int(frac)
            if f == 1:
                return f"{words(whole)} целая одна сотая"
            return f"{words(whole)} целых {words(f)} сотых"
        return f"{words(whole)} запятая " + " ".join(words(int(c)) for c in frac)
    text = re.sub(r"\b(\d+),(\d+)\b", dec_repl, text)

    # 9) латиница: бренды и просто слова → кириллица
    text = re.sub(r"[A-Za-z][A-Za-z0-9\-]*", lambda m: _translit_word(m.group(0)), text)

    # 10) минус перед числом и оставшиеся целые числа
    text = re.sub(r"(?<!\w)[−–-]\s*(?=\d)", "минус ", text)
    text = re.sub(r"\b\d+\b", lambda m: words(m.group(0)), text)

    # 11) чистим то, что Silero не переваривает
    text = re.sub(r"[^\u0400-\u04FF0-9\s.,!?;:—–\-()«»\"'…]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


HA_URL = os.environ.get("BRIDGE_HA_URL", "")
HA_TOKEN_ENV = os.environ.get("BRIDGE_HA_TOKEN_ENV", "HA_TOKEN")
HA_LIGHTS = os.environ.get("BRIDGE_HA_LIGHTS", "")
SYSTEM_PROMPT = (
    "Ты — голосовой ассистент Джарвис в умной колонке. Твой ответ будет озвучен вслух, поэтому отвечай "
    "кратко (1–3 предложения), без markdown, списков, ссылок и эмодзи, обычной разговорной речью. "
    + (
        f"Управление домом — через Home Assistant REST: {HA_URL}, заголовок Authorization: Bearer ${HA_TOKEN_ENV}. "
        + (f"Устройства: {HA_LIGHTS}. " if HA_LIGHTS else "")
        + "Включай и выключай свет одним curl POST /api/services/light/turn_on или turn_off с {\"entity_id\":\"...\"}; "
        "для остальных устройств сначала GET /api/states. Делай минимум запросов и сразу отвечай одной короткой фразой-подтверждением. "
        if HA_URL else ""
    )
    + "Новости: быстро curl -s --max-time 6 https://ria.ru/export/rss2/archive/index.xml или https://lenta.ru/rss, не дольше 2-3 запросов. "
    + "Время и дату бери командой date (часовой пояс из BRIDGE_HA_URL/города), время называй точно — часы и минуты. "
    + "Погоду — curl -s 'https://api.open-meteo.com/v1/forecast?latitude=<широта>&longitude=<долгота>"
      "&current=temperature_2m,apparent_temperature,weather_code,wind_speed_10m&timezone=Europe/Moscow', "
      "в Home Assistant погоду не ищи."
)


def build_prompt(messages: list) -> str:
    dialog = [m for m in messages if m.get("role") in ("user", "assistant")]
    lines = []
    for m in dialog[:-1]:
        c = m.get("content") or ""
        if isinstance(c, list):
            c = " ".join(str(x.get("text", "")) if isinstance(x, dict) else str(x) for x in c)
        c = str(c).strip()
        if not c:
            continue
        who = "Пользователь" if m["role"] == "user" else "Джарвис"
        lines.append(f"{who}: {c}")
    last = dialog[-1].get("content", "") if dialog else ""
    if isinstance(last, list):
        last = " ".join(str(x.get("text", "")) if isinstance(x, dict) else str(x) for x in last)
    last = str(last).strip()
    parts = [SYSTEM_PROMPT]
    if lines:
        parts.append("Предыдущий разговор:\n" + "\n".join(lines[-12:]))
    parts.append("Вопрос пользователя: " + last)
    return "\n\n".join(parts)


def hermes_chat(messages: list, timeout: float | None = None) -> str:
    prompt = build_prompt(messages)
    t = time.time()
    env = dict(os.environ)
    env.setdefault("HERMES_QUIET", "1")
    try:
        cmd = [HERMES, "-z", prompt, "-t", TOOLSETS, "--reasoning", "none"]
        if HERMES_MODEL:
            cmd += ["-m", HERMES_MODEL]
        proc = subprocess.run(
            cmd,
            capture_output=True, text=True, timeout=timeout or CHAT_TIMEOUT, env=env,
        )
    except subprocess.TimeoutExpired:
        log("hermes timeout", round(time.time() - t, 1))
        return "Извини, я не успел найти ответ. Попробуй спросить иначе."
    out = (proc.stdout or "").strip()
    out = re.sub(r"\n+session_id:.*\Z", "", out, flags=re.S).strip()
    if proc.returncode != 0 and not out:
        log("hermes rc", proc.returncode, (proc.stderr or "")[-300:])
        return "Не получилось получить ответ, попробуй ещё раз."
    log(f"chat {round(time.time()-t,1)} с: {out[:120]!r}")
    return out or "Не получилось получить ответ, попробуй ещё раз."


_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


def start_chat(messages: list, wait_ms: int = WAIT_MS) -> dict:
    """Запускает Hermes в фоне; ждёт wait_ms, иначе возвращает pending-id для опроса."""
    now = time.time()
    with _jobs_lock:
        for jid in [k for k, v in _jobs.items() if now - v["started"] > 120]:
            _jobs.pop(jid, None)
    box = {"event": threading.Event(), "text": None, "started": now}
    job_id = uuid.uuid4().hex[:12]
    with _jobs_lock:
        _jobs[job_id] = box

    def worker():
        try:
            box["text"] = hermes_chat(messages, timeout=BG_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            log("chat worker error", type(exc).__name__, exc)
            box["text"] = "Не получилось получить ответ, попробуй ещё раз."
        finally:
            box["event"].set()

    threading.Thread(target=worker, daemon=True).start()
    box["event"].wait(max(0.0, wait_ms / 1000.0))
    if box["event"].is_set():
        with _jobs_lock:
            _jobs.pop(job_id, None)
        return {"text": box["text"]}
    log(f"chat pending {job_id} (>{wait_ms} мс)")
    return {"pending": job_id}


def chat_result(job_id: str) -> dict:
    job = _jobs.get(job_id)
    if job is None:
        return {"expired": True}
    if job["event"].is_set():
        with _jobs_lock:
            _jobs.pop(job_id, None)
        return {"text": job["text"]}
    if time.time() - job["started"] > BG_TIMEOUT + 20:
        with _jobs_lock:
            _jobs.pop(job_id, None)
        return {"expired": True}
    return {"pending": True}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _json(self, code: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _raw(self, code: int, data: bytes, content_type: str = "application/octet-stream"):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(n) or b"{}")

    def _auth(self) -> bool:
        return self.headers.get("X-Bridge-Token", "") == TOKEN

    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"ok": True, "stt": _stt["ok"], "tts": _tts["ok"]})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._auth():
            self._json(403, {"error": "bad token"})
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(n) if n > 0 else b"{}"
            if self.path == "/stt_raw":
                t0 = time.time()
                text = stt_bytes(raw_body, self.headers.get("X-Language") or "ru")
                log(f"stt_raw {round(time.time()-t0,1)} с: {len(raw_body)} байт {text[:100]!r}")
                self._json(200, {"text": text})
                return
            req = json.loads(raw_body or b"{}")
            if self.path == "/stt":
                t0 = time.time()
                text = stt(req.get("audio_b64", ""), req.get("language") or "ru")
                log(f"stt {round(time.time()-t0,1)} с: {text[:100]!r}")
                self._json(200, {"text": text})
            elif self.path == "/tts":
                t0 = time.time()
                out = tts(req.get("text", ""), req.get("voice") or "irina")
                log(f"tts {round(time.time()-t0,1)} с: voice={req.get('voice') or 'irina'} {len(out['audio'])} b64 ({req.get('text','')[:60]!r})")
                self._json(200, out)
            elif self.path == "/tts_raw":
                t0 = time.time()
                pcm = tts_pcm(req.get("text", ""), req.get("voice") or "irina")
                log(f"tts_raw {round(time.time()-t0,1)} с: voice={req.get('voice') or 'irina'} {len(pcm)} байт ({req.get('text','')[:60]!r})")
                self._raw(200, pcm)
            elif self.path == "/chat":
                wait_ms = int(req.get("wait_ms") or WAIT_MS)
                self._json(200, start_chat(req.get("messages") or [], wait_ms))
            elif self.path == "/result":
                self._json(200, chat_result(str(req.get("id", ""))))
            else:
                self._json(404, {"error": "not found"})
        except Exception as exc:  # noqa: BLE001
            log("error", self.path, type(exc).__name__, exc)
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})


def main():
    threading.Thread(target=load_stt, daemon=True).start()
    threading.Thread(target=load_tts, daemon=True).start()
    threading.Thread(target=load_silero, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log(f"hermes bridge слушает :{PORT}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
