"use strict";

const limit = 250;
const groups = {
  system: "Система", tx: "Видео TX", rx: "Видео RX",
  radio: "Радиоканал", packets: "Пакеты", errors: "Ошибки",
};
const aliases = { log: "system", dbg: "system", pkt: "packets", ber: "radio", mfo: "radio", frq: "radio", att: "radio", err: "errors" };
const demoLogs = [
  { type: "system", line: "Приёмник запущен. Веб-интерфейс доступен по локальной сети." },
  { type: "vid", source: "tx", line: "FFmpeg закодировал кадр № 128 в H.264." },
  { type: "vid", source: "rx", line: "Кадр № 127 собран и передан браузеру." },
  { type: "radio", line: "Канал 76, подключение по SPI." },
  { type: "pkt", level: "warn", line: "Фрагмент кадра № 128 ожидает повторной отправки." },
];
const histories = new Map(Object.keys(groups).map((key) => [key, []]));
const panels = new Map();
const filters = document.getElementById("filters");
const logs = document.getElementById("logs");
const connection = document.getElementById("connection");
const pauseButton = document.getElementById("pause");
const demoButton = document.getElementById("demo");
const sessionForm = document.getElementById("session");
const sessionAction = document.getElementById("session-action");
const codecApply = document.getElementById("codec-apply");
const activeCodec = document.getElementById("active-codec");
let shownCodec = "";
const sessionStatus = document.getElementById("session-status");
const sessionError = document.getElementById("session-error");
const radioSettings = document.getElementById("radio-settings");
const txSettings = document.getElementById("tx-settings");
const videoSource = document.getElementById("video-source");
const fileInput = document.getElementById("video-file");
const filePreview = document.getElementById("file-preview");
const uploadStatus = document.getElementById("upload-status");
let previewUrl = "";
const resolution = sessionForm.elements.namedItem("size");
const customResolution = document.getElementById("custom-resolution");
const media = document.getElementById("feed-video");
const placeholder = document.querySelector(".placeholder");
const pattern = document.querySelector(".test-pattern");
const views = {
  rx: { title: "Приём", label: "Видео приёмника", source: "После радиоканала", demo: { fps: 4.2, frameId: 127 } },
  tx: { title: "Передача", label: "Предпросмотр передатчика", source: "После кодирования", demo: { fps: 5, frameId: 128 } },
};
const viewButtons = document.querySelectorAll("[data-view]");
let activeView = "rx";
let latestStatus = {};
let changingSession = false;
let sessionRevision = 0;

media.addEventListener("load", () => { placeholder.hidden = true; });
media.addEventListener("error", () => {
  if (media.hasAttribute("src")) {
    media.hidden = true;
    placeholder.hidden = false;
    placeholder.textContent = "Поток недоступен";
  }
});

let activeGroup = "all";
let paused = false;
let demo = false;
let live = null;

for (const [key, label] of Object.entries({ all: "Все группы", ...groups })) {
  const button = document.createElement("button");
  button.type = "button";
  button.dataset.group = key;
  button.textContent = label;
  button.addEventListener("click", () => {
    activeGroup = key;
    renderFilters();
  });
  filters.append(button);
  if (key === "all") continue;

  const details = document.createElement("details");
  details.open = true;
  details.dataset.logGroup = key;
  const summary = document.createElement("summary");
  summary.textContent = label;
  const count = document.createElement("span");
  const body = document.createElement("pre");
  body.setAttribute("aria-label", label);
  summary.append(count);
  details.append(summary, body);
  logs.append(details);
  panels.set(key, { details, count, body });
}

function renderFilters() {
  const inactiveVideoGroup = activeView === "rx" ? "tx" : "rx";
  logs.dataset.filtered = String(activeGroup !== "all");
  for (const button of filters.children) {
    button.hidden = button.dataset.group === inactiveVideoGroup;
    button.setAttribute("aria-pressed", String(button.dataset.group === activeGroup));
  }
  for (const [key, panel] of panels) {
    panel.details.hidden = key === inactiveVideoGroup || (activeGroup !== "all" && activeGroup !== key);
  }
}

function renderLog(key) {
  const { count, body } = panels.get(key);
  const entries = histories.get(key);
  count.textContent = String(entries.length);
  const tail = body.scrollHeight - body.scrollTop - body.clientHeight < 12;
  const lines = entries.map(({ line, level, time }) => {
    const row = document.createElement("span");
    row.className = level === "warn" || level === "error" ? level : "";
    row.textContent = time ? `[${time}] ${line}` : line;
    return row;
  });
  body.replaceChildren(...lines.length ? lines : ["Нет событий"]);
  if (tail) body.scrollTop = body.scrollHeight;
}

function appendLog(event, render = true) {
  if (!event || typeof event.line !== "string") return;
  const videoGroup = event.source === "tx" ? "tx" : event.source === "rx" ? "rx" : "system";
  const category = event.type === "vid" ? videoGroup : (aliases[event.type] ?? event.type);
  const key = histories.has(category) ? category : "system";
  const history = histories.get(key);
  if (event.id != null && history.some((entry) => entry.id === event.id)) return;
  const cleanLine = event.line.replace(/\u001b\[[0-?]*[ -/]*[@-~]/g, "").slice(0, 4000);
  history.push({ ...event, line: cleanLine });
  if (history.length > limit) history.shift();
  if (!paused && render) renderLog(key);
}

function setConnection(text, state) {
  connection.textContent = text;
  connection.dataset.state = state;
}

function setMediaUrl(url) {
  if (url === (media.getAttribute("src") || "")) return;
  media.removeAttribute("src");
  media.hidden = !url;
  placeholder.hidden = demo;
  placeholder.textContent = url ? "Открываем поток…" : "Ожидание потока";
  if (url) {
    media.src = url;

  }
}

function renderFeed() {
  const view = views[activeView];
  const source = latestStatus[activeView];
  const running = source?.running === true;
  const url = source?.url;
  const localUrl = typeof url === "string" && url[0] === "/" && url[1] !== "/" && url[1] !== "\\";
  setMediaUrl(localUrl ? url : "");
  pattern.hidden = !(demo && running);
  if (!localUrl) {
    placeholder.hidden = !pattern.hidden;
    placeholder.textContent = running ? "Ожидание потока" : `${view.title} остановлен${activeView === "tx" ? "а" : ""}`;
  }

  renderFrames(source);
  const items = [];
  if (Number.isFinite(source?.fps)) items.push(`${source.fps.toLocaleString("ru-RU")} к/с`);
  if (Number.isInteger(source?.frameId)) items.push(`кадр № ${source.frameId}`);
  document.getElementById("feed-metrics").textContent = items.join(" · ") || "—";
}

function renderFrames(source) {
  const q = latestStatus.tx?.queue;
  const queued = q?.pending?.map(f => `${f.key ? "IDR" : "P"} · ${f.size} Б · ${f.waitMs} мс`).join(", ");
  document.getElementById("radio-queue").textContent = q
    ? `Очередь TX: ${q.depth}/${q.limit} кадров · ${q.bytes} Б. В передаче: ${q.inFlightBytes} Б. Последняя отправка: ${q.radioMs} мс. Подтверждено: ${q.sent}. Ошибок доставки: ${q.failed}. Сброшено до радио: ${q.dropped}.${queued ? " Ожидают: " + queued : ""}`
    : "Очередь TX · нет данных";
  const rx = activeView === "rx";
  document.getElementById("frame-caption").textContent = rx ? "Последние кадры после радиоканала" : "Последние кадры кодера TX";
  const ageHeading = document.getElementById("age-heading");
  ageHeading.textContent = rx ? "До RX, мс" : "До превью, мс";
  ageHeading.title = "От сборки H.264 на TX до готовности JPEG на выбранной плате. Для RX часы обеих Pi должны быть синхронизированы.";
  const rows = [...(source?.history ?? [])].reverse().map(f => {
    const row = document.createElement("tr");
    for (const value of [f.id, f.key ? "IDR" : "P", f.size, Math.ceil((f.size + 25) / 27), f.ageMs, f.captureMs ? f.timestampMs + f.ageMs - f.captureMs : "—"]) {
      row.insertCell().textContent = value;
    }
    return row;
  });
  document.getElementById("frame-history").replaceChildren(...rows);
}

function renderSession() {
  const transmitting = activeView === "tx";
  const running = latestStatus[activeView]?.running === true;
  const role = transmitting ? "передачу" : "приём";
  const action = running ? "Остановить" : "Запустить";
  txSettings.hidden = !transmitting;
  txSettings.disabled = !transmitting || changingSession;
  codecApply.hidden = !(transmitting && running);
  codecApply.disabled = changingSession;
  const codec = latestStatus.tx?.codec;
  activeCodec.hidden = !(transmitting && running && codec);
  if (codec) {
    activeCodec.textContent = `Сейчас: ${codec.width} × ${codec.height} · ${codec.fps} к/с · ${codec.bitrateKbps} кбит/с · GOP ${codec.gop} · ${codec.profile} · ${codec.preset}`;
    const signature = JSON.stringify(codec);
    if (signature !== shownCodec) {
      shownCodec = signature;
      const size = `${codec.width}x${codec.height}`;
      resolution.value = [...resolution.options].some(option => option.value === size) ? size : "custom";
      for (const [name, value] of Object.entries(codec)) sessionForm.elements.namedItem(name).value = value;
    }
  } else {
    shownCodec = "";
  }
  videoSource.disabled = running;
  document.getElementById("video-mirror").disabled = running;
  document.getElementById("file-loop").disabled = running;
  sessionForm.elements.queueFrames.disabled = running;
  const fileMode = transmitting && videoSource.value === "file";
  document.getElementById("file-source").hidden = !fileMode;
  fileInput.required = fileMode && !running;
  fileInput.disabled = !fileMode || running;
  if (!fileMode || running) filePreview.pause();
  const custom = resolution.value === "custom";
  customResolution.hidden = !custom;
  for (const input of customResolution.querySelectorAll("input")) {
    input.disabled = !custom;
  }
  radioSettings.disabled = running || changingSession;
  sessionAction.disabled = changingSession;
  sessionAction.formNoValidate = running;
  demoButton.disabled = changingSession;
  sessionAction.dataset.running = String(running);
  sessionAction.textContent = `${action} ${role}`;
  sessionStatus.textContent = changingSession ? "Выполняем команду…" : running ? "Запущено" : "Остановлено";
}

function uploadVideo(file) {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("POST", "/api/video-file");
    request.responseType = "json";
    request.upload.onprogress = event => {
      if (event.lengthComputable) uploadStatus.textContent = `Загрузка · ${Math.round(100 * event.loaded / event.total)} %`;
    };
    request.upload.onload = () => { uploadStatus.textContent = "Проверка видео на TX…"; };
    request.onload = () => {
      if (request.status === 200 && request.response?.fileId) resolve(request.response.fileId);
      else reject(new Error(request.response?.error || `Ошибка загрузки HTTP ${request.status}`));
    };
    request.onerror = () => reject(new Error("Связь прервалась во время загрузки"));
    request.send(file);
  });
}

fileInput.addEventListener("change", () => {
  filePreview.pause();
  filePreview.removeAttribute("src");
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  const file = fileInput.files[0];
  previewUrl = file ? URL.createObjectURL(file) : "";
  filePreview.hidden = !previewUrl;
  if (previewUrl) filePreview.src = previewUrl;
  filePreview.load();
  fileInput.setCustomValidity(file?.size > 128 * 1024 * 1024 ? "Максимальный размер файла — 128 МиБ" : "");
});
videoSource.addEventListener("change", renderSession);

async function changeSession(event) {
  event.preventDefault();
  if (changingSession) return;
  const mode = activeView;
  const start = latestStatus[mode]?.running !== true;
  const apply = event.submitter === codecApply;
  const params = new FormData(sessionForm);
  const payload = { mode };
  if (start || apply) {
    if (start) payload.channel = Number(params.get("channel"));
    if (mode === "tx") {
      const [width, height] = params.get("size") === "custom"
        ? [Number(params.get("width")), Number(params.get("height"))]
        : params.get("size").split("x").map(Number);
      payload.video = {
        codec: "h264", width, height, source: videoSource.value,
        mirror: document.getElementById("video-mirror").checked,
        fps: Number(params.get("fps")),
        bitrateKbps: Number(params.get("bitrateKbps")),
        gop: Number(params.get("gop")),
        queueFrames: Number(params.get("queueFrames")),
        profile: params.get("profile"),
        preset: params.get("preset"),
      };
    }
  }

  sessionError.hidden = true;
  changingSession = true;
  sessionRevision++;
  renderSession();
  try {
    if (start && payload.video?.source === "file") {
      filePreview.pause();
      payload.video.startMs = filePreview.ended ? 0 : Math.round(filePreview.currentTime * 1000) || 0;
      payload.video.loop = document.getElementById("file-loop").checked;
      if (!demo) {
        uploadStatus.textContent = "Загрузка на передатчик…";
        uploadStatus.hidden = false;
        payload.video.fileId = await uploadVideo(fileInput.files[0]);
      }
    }
    if (demo) {
      if (!apply) latestStatus[mode] = start ? { ...views[mode].demo, running: true } : { running: false };
      if (payload.video) {
        const { width, height, fps, bitrateKbps, gop, profile, preset } = payload.video;
        latestStatus.tx.codec = { width, height, fps, bitrateKbps, gop, profile, preset };
      }
      if (payload.video) latestStatus.tx.fps = payload.video.fps;
      const description = payload.video
        ? `, H.264 ${payload.video.width} × ${payload.video.height}, ${payload.video.fps} к/с, ${payload.video.bitrateKbps} кбит/с, GOP ${payload.video.gop}, ${payload.video.profile}, ${payload.video.preset}`
        : "";
      appendLog({ type: mode, line: apply ? `Демо: обновление H.264${description}.` : start ? `Демо: запуск на канале ${payload.channel}${description}.` : "Демо: остановка." });
    } else {
      const response = await fetch(apply ? "/api/codec" : start ? "/api/start" : "/api/stop", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal: AbortSignal.timeout(10000),
      });
      const state = await response.json().catch(() => null);
      if (!response.ok) throw new Error(state?.error || `HTTP ${response.status}`);
      if (typeof state?.running !== "boolean") throw new Error("нет статуса запуска");
      latestStatus[mode] = state;
    }
  } catch (error) {
    sessionError.textContent = `Команда для radio-${mode} не выполнена (${error.message}).`;
    sessionError.hidden = false;
  } finally {
    uploadStatus.hidden = true;
    changingSession = false;
    renderFeed();
    renderSession();
  }
}

function selectView(key) {
  if (key === activeView) return;
  setMediaUrl("");
  if (activeGroup === activeView) activeGroup = key;
  activeView = key;
  const view = views[key];
  document.getElementById("feed-title").textContent = view.title;
  document.getElementById("feed-node").textContent = `radio-${key}`;
  document.getElementById("feed-source").textContent = view.source;
  media.alt = view.label;
  for (const button of viewButtons) {
    button.setAttribute("aria-pressed", String(button.dataset.view === key));
  }
  renderFeed();
  renderSession();
  renderFilters();
}

async function startLive() {
  const session = { events: new EventSource("/api/events"), abort: new AbortController(), pending: [], timer: null };
  live = session;
  const { events, abort } = session;
  async function getJson(path) {
    const response = await fetch(path, { signal: abort.signal, cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return response.json();
  }
  events.onopen = () => setConnection("Журнал подключён", "ok");
  events.onerror = () => setConnection("Журнал недоступен · повторяем подключение", "offline");
  events.onmessage = ({ data }) => {
    try {
      const entry = JSON.parse(data);
      if (session.pending) {
        session.pending.push(entry);
        if (session.pending.length > limit * Object.keys(groups).length) session.pending.shift();
      } else {
        appendLog(entry);
      }
    } catch {
      appendLog({ type: "errors", level: "warn", line: "Сервер отправил событие в неверном формате." });
    }
  };

  async function poll() {
    const revision = sessionRevision;
    try {
      const status = await getJson("/api/status");
      if (live === session && !changingSession && revision === sessionRevision) {
        latestStatus = status ?? {};
        renderFeed();
        renderSession();
      }
    } catch {
      // Keep the last media state during a temporary request failure.
    } finally {
      if (live === session) session.timer = setTimeout(poll, 600);
    }
  }
  poll();

  try {
    const snapshot = await getJson("/api/logs");
    if (live !== session) return;
    for (const [type, entries] of Object.entries(snapshot)) {
      if (!Array.isArray(entries)) continue;
      for (const entry of entries.slice(-limit)) {
        appendLog(typeof entry === "string" ? { type, line: entry } : { type, ...entry }, false);
      }
    }
  } catch {
    // The event stream can still receive new entries.
  } finally {
    if (live === session) {
      for (const entry of session.pending) appendLog(entry, false);
      session.pending = null;
      if (!paused) for (const key of histories.keys()) renderLog(key);
    }
  }
}

function switchMode(useDemo) {
  if (live) {
    live.events.close();
    live.abort.abort();
    clearTimeout(live.timer);
    live = null;
  }
  demo = useDemo;
  demoButton.setAttribute("aria-pressed", String(demo));
  for (const history of histories.values()) history.length = 0;
  latestStatus = {};
  setMediaUrl("");
  sessionError.hidden = true;
  renderFeed();
  renderSession();

  if (demo) {
    setConnection("Демонстрационные данные", "demo");
    for (const entry of demoLogs) appendLog(entry, false);
  } else {
    setConnection("Подключение…", "offline");
    startLive();
  }
  for (const key of histories.keys()) renderLog(key);
}

pauseButton.addEventListener("click", () => {
  paused = !paused;
  pauseButton.setAttribute("aria-pressed", String(paused));
  pauseButton.textContent = paused ? "Продолжить" : "Пауза";
  if (!paused) for (const key of histories.keys()) renderLog(key);
});
demoButton.addEventListener("click", () => switchMode(!demo));
sessionForm.addEventListener("submit", changeSession);
resolution.addEventListener("change", renderSession);
for (const button of viewButtons) {
  button.addEventListener("click", () => selectView(button.dataset.view));
}
renderFilters();
switchMode(location.protocol === "file:" || new URLSearchParams(location.search).has("demo"));
