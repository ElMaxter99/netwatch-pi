"use strict";

const el = id => document.getElementById(id);
const put = (id, value, tone = "") => {
  el(id).textContent = value;
  el(id).dataset.tone = tone;
};
const labels = {
  OK: "Todo responde",
  SALIDA_IPV4_FALLA: "Sin salida IPv4",
  SIN_RUTA_IPV4: "Sin ruta IPv4",
  INTERFAZ_NO_ESPERADA: "Interfaz distinta",
  FALLO_LOCAL_O_SALIDA: "Fallo local o de salida",
  SONDA_EXTERNA_PARCIAL: "Una sonda no responde",
  RESOLUCION_FALLA: "Fallo de DNS",
  PING_ROUTER_ANOMALO: "Ping al router anómalo",
  RUTAS_DISTINTAS: "Rutas distintas",
  SIN_RUTA: "Sin ruta IPv4",
  INTERFAZ_DISTINTA: "No salió por Wi‑Fi",
  INTERNET_NO_ACCESIBLE: "Sin salida IPv4",
  RED_LOCAL_O_ROUTER: "No llega al router o a Internet",
  DEGRADADO: "Conexión parcial",
  DNS_FALLO: "Fallo de DNS",
};
const stateLabel = state => labels[state] ?? (state || "Sin lectura");
const stateTone = state => state === "OK" ? "good" : (state === "SALIDA_IPV4_FALLA" ? "bad" : "warn");
const displayStamp = stamp => typeof stamp === "string" ? stamp.replace("T", " ") : "—";
const displayEpoch = ts => typeof ts === "number" && Number.isFinite(ts)
  ? new Intl.DateTimeFormat("es", {dateStyle:"short", timeStyle:"medium"}).format(new Date(ts * 1000))
  : "—";
const duration = s => {
  if (s == null) return "duración no cerrada";
  const n = Math.round(s);
  return n < 60 ? n + " s" : Math.floor(n / 60) + " min " + (n % 60) + " s";
};

async function status() {
  try {
    const reply = await fetch("/status", {cache:"no-store"});
    const d = await reply.json();
    const latest = d.ultima_muestra;
    const healthy = d.monitor === "ok";
    put("monitor", healthy ? "● Monitor activo" : "○ Sin muestra reciente", healthy ? "good" : "warn");
    put("last-sample", latest ? "Última muestra: " + displayStamp(latest.hora_local) : "Esperando la primera muestra.");
    put("lan", latest ? stateLabel(latest.estado) : "Sin muestras", latest ? stateTone(latest.estado) : "");
    put("lan-detail", latest ? "Router: " + latest.ping_router + " · DNS: " + latest.resolucion_sistema : "Sonda principal por cable.");
    renderWifi(d.wifi, latest, healthy);
    renderHeartbeat(d.heartbeat);
  } catch {
    put("monitor", "○ No se pudo consultar", "warn");
    put("last-sample", "Comprueba el servicio o el túnel SSH.");
    put("comparison", "Las lecturas de arriba pueden estar desactualizadas.");
  }
}

function renderWifi(w, lan, monitorFresh) {
  const reading = w?.sample;
  const fresh = reading && w.fresh;
  put("wifi", !w || w.mode === "off" ? "No configurada" : (w.mode === "error_config"
    ? "Configuración incompleta" : !reading ? "Esperando sonda" : fresh ? stateLabel(reading.estado) : "Sin señal reciente"),
    fresh ? stateTone(reading.estado) : "");
  put("wifi-detail", reading ? "Última lectura: " + displayStamp(reading.hora_local) : "Requiere otro equipo conectado solo por Wi‑Fi.");
  let msg = "La ausencia de una muestra Wi‑Fi no demuestra un corte: también puede perderse el enlace con la sonda.";
  if (monitorFresh && fresh && lan && Math.abs(Date.parse(lan.hora_local) - Date.parse(reading.hora_local)) <= 45000) {
    if (lan.estado === "OK" && reading.estado === "OK") msg = "Ethernet y Wi‑Fi responden en muestras cercanas.";
    else if (lan.estado === "OK" && ["RED_LOCAL_O_ROUTER", "INTERNET_NO_ACCESIBLE", "SIN_RUTA"].includes(reading.estado))
      msg = "Ethernet responde y la sonda Wi‑Fi falla. Revisa primero Wi‑Fi o ese dispositivo.";
    else if (lan.estado === "SALIDA_IPV4_FALLA" && reading.estado === "INTERNET_NO_ACCESIBLE")
      msg = "Las dos sondas detectan falta de salida IPv4. Revisa router o WAN; no atribuye la causa al operador.";
    else msg = "Las sondas tienen estados distintos. Contrasta las horas y el estado de cada prueba.";
  }
  put("comparison", msg);
}

function renderHeartbeat(h) {
  const state = h?.state ?? "off";
  const names = {off:"No configurado", disabled:"No configurado", error_config:"Configuración incompleta", waiting:"Esperando muestra", ok:"Pulso enviado", failed:"No se pudo enviar", stale:"Sin muestra reciente"};
  put("heartbeat", names[state] ?? "Configurado", state === "ok" ? "good" : state === "failed" ? "warn" : "");
  put("heartbeat-detail", h?.last_success ? "Último pulso aceptado: " + displayEpoch(h.last_success) : "No confirma por sí solo si falla la Pi o Internet.");
}

let queryIndex = 0;
async function history() {
  const seq = ++queryIndex;
  put("history-msg", "Cargando historial…");
  el("export-range").hidden = true;
  try {
    const choice = el("period").value;
    const since = new Date(el("since").value).getTime() / 1000;
    const until = new Date(el("until").value).getTime() / 1000;
    if (choice === "custom" && (!Number.isFinite(since) || !Number.isFinite(until) || since >= until))
      throw new Error("Indica un inicio anterior al final.");
    const q = choice === "custom" ? new URLSearchParams({from:String(since), to:String(until)})
      : new URLSearchParams({hours:choice});
    const reply = await fetch("/incidents?" + q, {cache:"no-store"});
    const data = await reply.json();
    if (seq !== queryIndex) return;
    if (!reply.ok) throw new Error(data.error ?? "No se pudo cargar el historial.");
    el("export-range").hidden = data.sample_count === 0;
    el("export-range").href = "/evidence.csv?" + new URLSearchParams({from:String(data.from), to:String(data.to)});
    put("history-msg", data.sample_count === 0 ? "No hay muestras en este periodo."
      : (data.incidents.length ? "Cortes detectados: " + (data.incident_count ?? data.incidents.length)
        : "Sin cortes confirmados en este periodo.") + " · Muestras analizadas: " + data.sample_count);
    el("incidents").replaceChildren(...data.incidents.slice().reverse().map(renderIncident));
    put("gap-summary", "Periodos sin datos (" + (data.gap_count ?? data.gaps.length) + ")");
    el("gaps").replaceChildren(...data.gaps.map(gap => {
      const row = document.createElement("li");
      row.textContent = displayEpoch(gap.start_ts) + " → " + displayEpoch(gap.end_ts) + " · " + duration(gap.seconds);
      return row;
    }));
    const wifiRows = data.wifi_history || [];
    el("wifi-history").hidden = !Array.isArray(data.wifi_history);
    put("wifi-summary", wifiRows.length ? "Observaciones Wi‑Fi con problemas (" + wifiRows.length + ")" : "Sin observaciones Wi‑Fi anómalas recibidas en este periodo");
    el("wifi-rows").replaceChildren(...wifiRows.map(item => {
      const row = document.createElement("li");
      row.textContent = displayEpoch(item.ts) + " · " + stateLabel(item.estado);
      return row;
    }));
  } catch (e) {
    if (seq !== queryIndex) return;
    el("incidents").replaceChildren();
    el("gaps").replaceChildren();
    el("wifi-history").hidden = true;
    put("gap-summary", "Periodos sin datos");
    put("history-msg", e.message || "No se pudo cargar el historial.", "warn");
  }
}

function renderIncident(i) {
  const article = document.createElement("article");
  article.className = "incident";
  const h = document.createElement("h3");
  h.textContent = i.state === "recovered" ? "Salida IPv4 recuperada" :
    i.state === "open" ? "Pérdida de salida IPv4 sin recuperación observada" : "Corte detectado; final sin datos concluyentes";
  const p = document.createElement("p");
  p.textContent = "Primera muestra fallida: " + displayStamp(i.start) + " · " +
    (i.recovery ? "Primera recuperada: " + displayStamp(i.recovery) : "Última fallida: " + displayStamp(i.last_failed)) +
    " · " + duration(i.duration_seconds);
  const a = document.createElement("a");
  a.href = "/evidence.csv?" + new URLSearchParams({from:String(Math.max(i.context_start_ts, i.context_end_ts - 31 * 86400)), to:String(i.context_end_ts)});
  a.textContent = i.context_end_ts - i.context_start_ts > 31 * 86400 ? "Descargar últimos 31 días de este corte" : "Descargar CSV para DIGI";
  article.append(h,p,a);
  return article;
}

el("period").addEventListener("change", () => { el("custom-range").hidden = el("period").value !== "custom"; });
el("filters").addEventListener("submit", e => { e.preventDefault(); history(); });
status();
history();
setInterval(status, 15000);
