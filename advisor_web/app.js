"use strict";

const byId = (id) => document.getElementById(id);
const form = byId("preferences");
const save = form.querySelector("button");
const localTime = new Intl.DateTimeFormat(undefined, {dateStyle: "medium", timeStyle: "short"});
const axisTime = new Intl.DateTimeFormat(undefined, {hour: "numeric", minute: "2-digit"});
const metricNumber = new Intl.NumberFormat(undefined, {maximumSignificantDigits: 8});
const compact = new Intl.NumberFormat(undefined, {notation: "compact", maximumSignificantDigits: 4});
const percent = new Intl.NumberFormat(undefined, {maximumFractionDigits: 2, signDisplay: "exceptZero"});
const networkNames = {live: "RPC live", waiting: "Waiting for RPC", stale: "Stale data", unavailable: "RPC unavailable"};
let current;
let initialized = false;
let dirty = false;
let saving = false;
let loading = false;
let lastNotification;
let saveRevision = 0;
let editRevision = 0;

function show(id, value) {
  byId(id).textContent = value;
}

function chart(id, history, read, color, format) {
  const canvas = byId(id);
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (!width || !height) return;
  const density = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * density);
  canvas.height = Math.round(height * density);
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.scale(density, density);
  ctx.font = '11px system-ui';
  ctx.fillStyle = "#58675f";
  const points = history.map(row => {
    const value = read(row);
    return [row.collected_at, value == null ? NaN : Number(value)];
  });
  const values = points.map(([, value]) => value).filter(Number.isFinite);
  if (values.length < 2) {
    ctx.textAlign = "center";
    ctx.fillText("Waiting for more samples", width / 2, height / 2);
    return;
  }
  const min = Math.min(...values);
  const max = Math.max(...values);
  const top = 15;
  const bottom = height - 27;
  const left = Math.max(ctx.measureText(format.format(min)).width, ctx.measureText(format.format(max)).width) + 9;
  const right = width - 8;
  const start = points[0][0];
  const end = points.at(-1)[0];
  const x = stamp => left + (right - left) * (stamp - start) / (end - start || 1);
  const y = value => min === max ? (bottom + top) / 2 : bottom - (bottom - top) * (value - min) / (max - min);
  const ticks = min === max ? [min] : [min, (max + min) / 2, max];
  ctx.textBaseline = "middle";
  ctx.strokeStyle = "#e2e8e2";
  for (const value of ticks) {
    ctx.beginPath();
    ctx.moveTo(left, y(value));
    ctx.lineTo(right, y(value));
    ctx.stroke();
    ctx.fillText(format.format(value), 0, y(value));
  }
  ctx.textBaseline = "alphabetic";
  ctx.fillText(axisTime.format(start * 1000), left, height - 5);
  ctx.textAlign = "right";
  ctx.fillText(axisTime.format(end * 1000), right, height - 5);
  ctx.beginPath();
  ctx.lineWidth = 2;
  ctx.strokeStyle = color;
  ctx.lineJoin = "round";
  let lastTime;
  for (const [stamp, value] of points) {
    if (!Number.isFinite(value)) {
      lastTime = undefined;
      continue;
    }
    const maxGap = Math.max(180, 3 * (end - start) / (points.length - 1));
    if (lastTime === undefined || stamp - lastTime > maxGap) ctx.moveTo(x(stamp), y(value));
    else ctx.lineTo(x(stamp), y(value));
    lastTime = stamp;
  }
  ctx.stroke();
  ctx.fillStyle = color;
  for (const [stamp, value] of points) {
    if (!Number.isFinite(value)) continue;
    ctx.beginPath();
    ctx.arc(x(stamp), y(value), points.length < 20 ? 2.5 : 1.25, 0, 2 * Math.PI);
    ctx.fill();
  }
}

function drawCharts() {
  if (!current) return;
  const {history, sample} = current;
  const series = byId("difficulty").value;
  const read = row => {
    if (series === "zone") return row.zone_header_difficulty;
    if (series === "effective") return row.effective_reward_difficulty;
    return row.workshare_difficulties[series];
  };
  const difficulty = sample ? read(sample) : null;
  show("difficultyValue", difficulty == null ? "Latest difficulty —" : `Latest difficulty ${compact.format(difficulty)}`);
  chart("quaiChart", history, row => row.quai_reward, "#15634e", metricNumber);
  chart("qiChart", history, row => row.qi_reward, "#5855a6", metricNumber);
  chart("difficultyChart", history, read, "#196882", compact);
}

function notify(prefs, decision) {
  const id = decision.notification_id;
  if (decision.status !== "CONSIDER SWITCHING" || !prefs.notifications || !id ||
      !("Notification" in window) ||
      Notification.permission !== "granted" || lastNotification === id) return;
  lastNotification = id;
  try {
    if (localStorage.getItem("quai-advisor-last-alert") === id) return;
  } catch { /* Local in-memory deduplication remains available. */ }
  try {
    new Notification(`Quai Mining Advisor · ${decision.candidate}`, {
      body: decision.reason, tag: "quai-advisor-payout"
    });
    try {
      localStorage.setItem("quai-advisor-last-alert", id);
    } catch { /* Browser storage can be disabled. */ }
  } catch {
    show("notificationHelp", "This browser could not display the alert. Advisory status remains visible here.");
  }
}

function renderMarket(data) {
  const {market, gross, protocol, observations = []} = data ?? {};
  const time = value => Number.isFinite(value) ? localTime.format(value * 1000) : "unavailable";
  const number = value => value == null ? "—" : metricNumber.format(value);
  const usd = value => value == null ? "—" : `$${number(value)}`;
  const observed = observations.find(row => row.collected_at != null);
  show("marketQuality", {candidate: "Research estimate", degraded: "Degraded", unavailable: "Unavailable"}[data?.quality]
    ?? "Unavailable");
  show("marketValue", gross
    ? `Gross spot value per slot · QUAI payout ${number(gross.quai)} QUAI · QI payout ${number(gross.qi)} QUAI · ${number(gross.ratio)}× QI/QUAI`
    : market ? `Wrapped spot · ${number(market.rate)} WQUAI per WQI` : "No eligible wrapped market quote");
  show("marketSource", market
    ? `${market.source} · trade ${time(market.traded_at)} · ${usd(market.liquidity)} pool liquidity`
    : observed ? `GeckoTerminal · ${observed.dex} ${observed.pair} · observed ${time(observed.collected_at)} · ${usd(observed.liquidity)} pool liquidity`
    : observations.length ? "GeckoTerminal · see observations in Advanced" : "");
  show("marketProtocol", protocol
    ? `Protocol reference · ${number(protocol.rate)} QUAI per native QI · ${number(protocol.ratio)}× QI/QUAI slot value`
    : "Protocol reference unavailable");
  show("marketReason", data?.reason ?? "Waiting for market observations.");
  show("marketDetails", observations.map(row => [
    `${row.dex} ${row.pair} · ${row.warning ?? "Passed spot checks"}`,
    `Quote per base ${number(row.price)} · liquidity ${usd(row.liquidity)} · 24h volume ${usd(row.volume)} · trades ${row.trades ?? "—"} · unique traders ${row.unique_traders ?? "—"}`,
    `Fetched ${time(row.collected_at)} · latest verified trade ${time(row.traded_at)}`,
    `Pool ${row.pool} · base ${row.base} · quote ${row.quote}`,
    row.source
  ].join("\n")).join("\n\n") || "No pool diagnostics available.");
}

function render(payload) {
  current = payload;
  const {network, sample, decision, valuation, preferences, growth, history} = payload;
  byId("network").dataset.status = network.status;
  byId("network").title = network.reason;
  show("network", networkNames[network.status]);
  show("height", sample ? `Height ${sample.height.toLocaleString()}` : "Height —");
  const age = payload.sample_age_seconds;
  const ageLabel = age == null || age < 0 ? "Time unavailable"
    : age < 120 ? `${age}s ago` : `${Math.floor(age / 60)}m ago`;
  show("freshness", sample
    ? `Sample ${ageLabel} · head ${localTime.format(new Date(sample.head_timestamp))}`
    : network.reason);
  byId("freshness").title = sample ? localTime.format(sample.collected_at * 1000) : network.reason;
  byId("decision").dataset.status = decision.status;
  show("decision", decision.status);
  show("reason", decision.reason);
  show("valuation", valuation.source
    ? `${valuation.label} · QUAI ${metricNumber.format(valuation.quai)} ${valuation.quote} · QI ${metricNumber.format(valuation.qi)} ${valuation.quote} · ${valuation.source}`
    : valuation.label);
  renderMarket(payload.market_data);
  show("payout", preferences.payout);
  for (const asset of ["quai", "qi"]) {
    show(`${asset}Reward`, sample ? metricNumber.format(sample[`${asset}_reward`]) : "—");
    show(`${asset}Growth`, growth ? `${percent.format(growth[asset])}% reward change` : "Waiting for reward history");
  }
  show("ratio", sample ? metricNumber.format(sample.conversion.quai_per_qi) : "—");
  show("history-period", history.length
    ? `${history.length} chart samples · ${network.status === "live" ? "last 24 hours" : "through last verified sample"}`
    : "Last 24 hours");
  show("growthBasis", growth ? `Reward change since ${localTime.format(growth.since * 1000)}, the earliest sample in the chart window.`
    : "Reward change compares the latest sample with the earliest sample in the chart window.");
  if (!initialized || (!dirty && !saving)) {
    byId("selectedPayout").value = preferences.payout;
    byId("threshold").value = preferences.threshold;
    byId("duration").value = preferences.duration;
    byId("interval").value = preferences.interval;
    byId("notifications").checked = preferences.notifications;
  }
  if (!initialized) {
    initialized = true;
    save.disabled = false;
  }
  drawCharts();
  notify(preferences, decision);
}

async function fetchJson(url, options) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 4000);
  try {
    const response = await fetch(url, {...options, signal: controller.signal});
    return {ok: response.ok, body: await response.json()};
  } finally {
    clearTimeout(timer);
  }
}

async function refresh() {
  if (loading || saving) return;
  const revision = saveRevision;
  loading = true;
  try {
    const {ok, body} = await fetchJson("/api/status", {cache: "no-store"});
    if (!ok) throw new Error();
    if (!saving && revision === saveRevision) render(body);
  } catch {
    if (saving || revision !== saveRevision) return;
    byId("network").dataset.status = "unavailable";
    byId("network").title = "The local advisor could not be reached.";
    show("network", "Advisor unavailable");
    show("decision", "INSUFFICIENT DATA");
    byId("decision").dataset.status = "INSUFFICIENT DATA";
    show("reason", "Could not refresh the local dashboard. Displayed observations may be out of date.");
    show("valuation", "Profitability not determined");
    renderMarket({quality: "unavailable", reason: "Could not refresh market data."});
  } finally {
    loading = false;
    if (!saving && revision !== saveRevision) refresh();
  }
}

form.addEventListener("input", () => { dirty = true; editRevision++; });
form.addEventListener("submit", async event => {
  event.preventDefault();
  if (!current || saving) return;
  const preferences = {
    payout: byId("selectedPayout").value,
    threshold: byId("threshold").value,
    duration: byId("duration").valueAsNumber,
    interval: byId("interval").valueAsNumber,
    notifications: byId("notifications").checked
  };
  const submittedEdit = editRevision;
  saving = true;
  saveRevision++;
  save.disabled = true;
  let permission;
  try {
    if (preferences.notifications && "Notification" in window && Notification.permission === "default") {
      permission = Notification.requestPermission().catch(() => "denied");
    }
    const {ok, body} = await fetchJson("/api/preferences", {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": current.csrf},
      body: JSON.stringify(preferences)
    });
    if (!ok) throw new Error(body.error || "Could not save preferences.");
    if (submittedEdit === editRevision) dirty = false;
    show("feedback", "Preferences saved.");
    const permissionState = "Notification" in window && Notification.permission;
    const revision = saveRevision;
    Promise.resolve(permission ?? permissionState).then(allowed => {
      if (revision !== saveRevision) return;
      show("notificationHelp", preferences.notifications && allowed !== "granted"
        ? "Browser permission is unavailable. Advisory status remains visible here."
        : "Alerts require browser permission and an open dashboard.");
    });
  } catch (error) {
    show("feedback", error.message || "Could not save preferences.");
  } finally {
    saving = false;
    save.disabled = false;
    refresh();
  }
});
byId("difficulty").addEventListener("change", drawCharts);
window.addEventListener("resize", drawCharts);
refresh();
setInterval(refresh, 5000);
