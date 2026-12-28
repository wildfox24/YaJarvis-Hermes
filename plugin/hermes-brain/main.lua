-- Hermes (свой мозг): STT → LLM (Hermes) → TTS через HTTP-мост на домашнем ПК.
-- Настройки плагина: url (адрес моста), token (X-Bridge-Token), voice (irina/natasha/baya/kseniya/xenia/dmitri).
-- Если Hermes не успел за ~9 с, плагин отвечает «Секунду, уточняю.» и договаривает ответ
-- через jarvis.say, когда мост его доделает (опрос /result по таймеру).

local pending_id = nil
local poll_timer = nil

local function cfg()
  local base = tostring(jarvis.settings.url or ""):gsub("/+$", "")
  local token = tostring(jarvis.settings.token or "")
  return base, token
end

local function post(path, payload, timeout_ms)
  local base, token = cfg()
  if base == "" then
    error("Укажите адрес Hermes-моста в настройках плагина")
  end
  if token == "" then
    error("Укажите токен Hermes-моста в настройках плагина")
  end
  local sent, res = pcall(jarvis.fetch, base .. path, {
    method = "POST",
    headers = {
      ["Content-Type"] = "application/json",
      ["X-Bridge-Token"] = token,
    },
    body = jarvis.json.encode(payload),
    timeout_ms = timeout_ms or 15000,
  })
  if not sent then
    error("Мост недоступен: " .. tostring(res))
  end
  if not res.ok then
    error("Мост HTTP " .. tostring(res.status) .. ": " .. string.sub(tostring(res.body or ""), 1, 160))
  end
  local parsed, data = pcall(jarvis.json.decode, res.body or "")
  if not parsed or type(data) ~= "table" then
    error("Мост вернул некорректный ответ")
  end
  return data
end

local function stop_poll()
  if poll_timer then
    pcall(jarvis.timers.cancel, poll_timer)
    poll_timer = nil
  end
  pending_id = nil
end

local function poll()
  if not pending_id then
    return
  end
  local base, token = cfg()
  local sent, res = pcall(jarvis.fetch, base .. "/result", {
    method = "POST",
    headers = { ["Content-Type"] = "application/json", ["X-Bridge-Token"] = token },
    body = jarvis.json.encode({ id = pending_id }),
    timeout_ms = 5000,
  })
  if not sent or not res.ok then
    return
  end
  local ok, data = pcall(jarvis.json.decode, res.body or "")
  if not ok or type(data) ~= "table" then
    return
  end
  if type(data.text) == "string" then
    local text = data.text
    stop_poll()
    if text ~= "" then
      local closed = false
      if jarvis.dialog and jarvis.dialog.active and jarvis.dialog.active() then
        local okc, res = pcall(jarvis.dialog.close, { now = true })
        closed = okc and res == true
      end
      -- даём движку договорить «Секунду, уточняю.» (иначе say молча пропускается, пока идёт разговор)
      jarvis.timers.after(closed and 700 or 2600, function()
        pcall(jarvis.say, text)
      end)
    end
  elseif data.expired then
    stop_poll()
  end
end

local function ready()
  local base, token = cfg()
  return base ~= "" and token ~= ""
end

return {
  init = function()
    jarvis.status(ready() and "Готов: Hermes-мост" or "Укажите адрес и токен моста")
  end,

  configure = function(settings)
    jarvis.status(ready() and "Готов: Hermes-мост" or "Укажите адрес и токен моста")
  end,

  chat = function(request)
    local messages = request.messages or {}
    local data = post("/chat", { messages = messages, wait_ms = 9000 }, 14000)
    if type(data.text) == "string" and data.text ~= "" then
      stop_poll()
      return data.text
    end
    if data.pending then
      stop_poll()
      pending_id = data.pending
      poll_timer = jarvis.timers.every(1200, poll)
      return "Секунду, уточняю."
    end
    error("Hermes вернул пустой ответ")
  end,

  transcribe = function(request)
    local base, token = cfg()
    if base == "" then
      error("Укажите адрес Hermes-моста в настройках плагина")
    end
    if token == "" then
      error("Укажите токен Hermes-моста в настройках плагина")
    end
    -- /stt_raw принимает сырой WAV в теле (body_base64: лимит 3 МБ вместо 1 МБ у body),
    -- иначе длинная фраза (wav ~20+ с) упиралась в «HTTP body больше 1 МБ».
    local sent, res = pcall(jarvis.fetch, base .. "/stt_raw", {
      method = "POST",
      headers = {
        ["Content-Type"] = "audio/wav",
        ["X-Bridge-Token"] = token,
        ["X-Language"] = request.language or "ru",
      },
      body_base64 = request.audio_b64 or "",
      timeout_ms = 25000,
    })
    if not sent then
      error("Мост недоступен: " .. tostring(res))
    end
    if not res.ok then
      error("Мост HTTP " .. tostring(res.status))
    end
    local ok, data = pcall(jarvis.json.decode, res.body or "")
    if not ok or type(data) ~= "table" or type(data.text) ~= "string" then
      error("Мост не вернул текст")
    end
    return data.text
  end,

  speak = function(request)
    local base, token = cfg()
    if base == "" then
      error("Укажите адрес Hermes-моста в настройках плагина")
    end
    if token == "" then
      error("Укажите токен Hermes-моста в настройках плагина")
    end
    -- /tts_raw отдаёт сырой PCM16 16 кГц; response_encoding=base64 поднимает лимит ответа Lua с 1 до 4 МБ
    local sent, res = pcall(jarvis.fetch, base .. "/tts_raw", {
      method = "POST",
      headers = { ["Content-Type"] = "application/json", ["X-Bridge-Token"] = token },
      body = jarvis.json.encode({
        text = request.text or "",
        voice = tostring(jarvis.settings.voice or "xenia"),
        language = request.language or "ru",
      }),
      response_encoding = "base64",
      timeout_ms = 25000,
    })
    if not sent then
      error("Мост недоступен: " .. tostring(res))
    end
    if not res.ok then
      error("Мост HTTP " .. tostring(res.status))
    end
    local audio = res.body_base64
    if type(audio) ~= "string" or audio == "" then
      error("Мост не вернул звук")
    end
    return { audio = audio, rate = 16000 }
  end,
}
