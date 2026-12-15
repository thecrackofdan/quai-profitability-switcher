"use strict";

const byId = id => document.getElementById(id);
const adapters = { dg1: "DragonBall DG Home", axeos: "AxeOS / Bitaxe", avalon: "Canaan Avalon", gpu: "GPU / Stratum" };
const providerLabels = { official: "Official Quai RPC", custom: "Custom remote RPC", local: "Local Quai node" };
const registrationHints = ["manufacturer", "model", "firmware_family", "firmware_version", "transport"];
const policyFields = {
  threshold: ["Minimum profitability advantage", value => `${value}%`],
  sustain_seconds: ["Required advantage duration", value => `${value / 60} min`],
  interval: ["Evaluation interval", value => `${value} sec`],
  cooldown_seconds: ["Switching cooldown", value => `${value / 60} min`],
  min_polls: ["Minimum qualifying observations", String]
};
let status;
let settingsResponse;
let busy = false;
let statusRefreshing = false;
let statusRequest = 0;
let inventorySignature;
let setupDeviceSignature;
const previews = new Map();

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function message(id, text, error = false) {
  const target = byId(id);
  target.textContent = text;
  target.dataset.error = error;
}

function display(value) {
  if (value === null || value === undefined || value === "") return "Unavailable";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (Array.isArray(value)) return value.length ? value.map(display).join(", ") : "None";
  if (typeof value === "object") {
    const entries = Object.entries(value);
    return entries.length ? entries.map(([key, item]) => `${key}: ${display(item)}`).join(" · ") : "None";
  }
  return String(value);
}

function unit(value, suffix) {
  return value == null ? null : `${value}${suffix}`;
}

function upstreamFacts(device) {
  return [
    ["Upstream type", device.upstream?.kind], ["Upstream destination", device.upstream?.destination],
    ["Upstream compatibility", device.upstream?.compatibility]
  ];
}

function payoutMatchFacts(device) {
  return [
    ["Configured payout match", device.configured_match], ["Active payout match", device.active_match],
    ["Payout detection result", device.detection], ["Detection basis", device.detection_basis]
  ];
}

function compatibilityFacts(device) {
  const compatibility = device.compatibility || {};
  return [
    ["Observed firmware version", device.firmware],
    ["Firmware family", compatibility.firmware_family],
    ["Firmware status", compatibility.firmware_status],
    ["Evidence level", compatibility.evidence_level || compatibility.levels],
    ["Configuration readable", compatibility.configuration_readable],
    ["Active pool verifiable", compatibility.active_pool_verifiable],
    ["Documented write interface", compatibility.write_documented],
    ["Write interface tested in simulation", compatibility.write_simulated],
    ["Active pool independently verified", compatibility.active_verified],
    ["Rollback tested in simulation", compatibility.rollback_simulated],
    ["Rollback qualified on hardware", compatibility.rollback_qualified],
    ["Owned lifecycle", compatibility.owned_lifecycle],
    ["Hardware switching qualified", compatibility.hardware_switching_qualified],
    ["Supervised testing approved", compatibility.supervised_approved],
    ["Automatic switching eligible", compatibility.automatic_apply_eligible],
    ["Pilot blockers", compatibility.blockers]
  ];
}

function facts(target, rows) {
  target.replaceChildren(...rows.flatMap(([label, value]) => [node("dt", label), node("dd", display(value))]));
}

async function api(route, payload) {
  const options = { cache: "no-store", credentials: "same-origin" };
  if (payload !== undefined) {
    options.method = "POST";
    options.headers = { "Content-Type": "application/json", "X-CSRF-Token": settingsResponse.csrf };
    options.body = JSON.stringify(payload);
  }
  const response = await fetch(route, options);
  const content = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(content.error || `Request failed (HTTP ${response.status}).`);
  return content;
}

function renderEvaluation() {
  const selected = byId("evaluation-device").value;
  const evaluations = status?.evaluations || [];
  const evaluation = (selected === "" ? status?.evaluation : evaluations[Number(selected)]) || {};
  const prices = evaluation.prices || {};
  const last = evaluation.last_successful;
  const modelPreference = evaluation.model_preferred_asset ?? evaluation.preferred_asset;
  const decision = evaluation.action || (evaluation.actionable === false ? "HOLD" : null);
  facts(byId("evaluation"), [
    ["Availability", evaluation.status], ["Device", evaluation.name || evaluation.device],
    ["Confidence", evaluation.confidence], ["Actionable", evaluation.actionable],
    ["Model preference", modelPreference], ["QUAI value", evaluation.quai_value],
    ["QI value", evaluation.qi_value], ["Advantage", evaluation.advantage_pct == null ? null : `${evaluation.advantage_pct}%`],
    ["Switching threshold", unit(evaluation.threshold_pct, "%")],
    ["Sustain remaining", unit(evaluation.sustain_remaining, " sec")],
    ["Cooldown remaining", unit(evaluation.cooldown_remaining, " sec")],
    ["Decision", decision], ["Reason", evaluation.reason],
    ["Last successful", typeof last === "object" && last !== null ? (last.observed_at ?? last.height ?? last.status) : last]
  ]);
  facts(byId("market"), [
    ["QUAI price", prices.quai], ["QI price", prices.qi], ["Quote currency", prices.quote_currency],
    ["Price source", prices.source], ["QI price basis", prices.qi_price_kind],
    ["Chain data provider", providerLabels[status?.provider?.kind]],
    ["Price availability", evaluation.price_status], ["Prices observed", prices.observed_at], ["Price age", prices.age_seconds == null ? null : `${prices.age_seconds} sec`],
    ["Block height", evaluation.height], ["Zone header difficulty", evaluation.zone_header_difficulty],
    ["Workshare difficulties", evaluation.workshare_difficulties]
  ]);
}

function capabilityMessage(capability) {
  if (!capability || capability.status === "unchecked") return "RPC capability has not been checked.";
  if (capability.status === "ready") return "RPC capability checks passed.";
  return capability.reason || "RPC capability is unavailable.";
}

function renderConnectionStatus() {
  const provider = status?.provider;
  const capability = provider?.capability;
  const available = capability?.status === "ready";
  facts(byId("connection-status"), [
    ["Provider", providerLabels[provider?.kind]], ["Network", provider?.network], ["Zone", provider?.zone],
    ["RPC capability", capability?.status], ["Connectivity", capability?.connectivity],
    ["Checked at", capability?.checked_at], ["Reason", capability?.reason], ["Actionable", provider?.actionable]
  ]);
  facts(byId("connection-methods"), Object.entries(capability?.methods || {}));
  byId("connection-methods").hidden = !Object.keys(capability?.methods || {}).length;
  const summary = provider ? capabilityMessage(capability) : "Chain data connection status unavailable.";
  message("connection-summary", summary, Boolean(capability && !available && capability.status !== "unchecked"));
  byId("setup-connection-help").hidden = capability?.status !== "unavailable";
}

function updateConnectionFields() {
  const kind = byId("connection-kind").value;
  for (const [id, visible] of [
    ["connection-custom", kind === "custom"], ["connection-remote", kind !== "local"],
    ["connection-local", kind === "local"]
  ]) {
    const fieldset = byId(id);
    fieldset.hidden = !visible;
    fieldset.disabled = !visible;
  }
}

function renderConnectionSettings(network) {
  byId("connection-kind").value = network?.kind || "official";
  byId("connection-url").value = network?.url || "";
  byId("connection-secondary").value = network?.secondary || "";
  byId("connection-chain-id").value = network?.chain_id ?? "";
  byId("connection-genesis-hash").value = network?.genesis_hash || "";
  byId("connection-rpc-port").value = network?.rpc_port ?? "";
  byId("connection-stats-port").value = network?.stats_port ?? "";
  updateConnectionFields();
}

function networkFromForm() {
  const kind = byId("connection-kind").value;
  const network = { kind };
  const fields = kind === "local"
    ? { rpc_port: "rpc-port", stats_port: "stats-port" }
    : kind === "custom"
      ? { url: "url", secondary: "secondary", chain_id: "chain-id", genesis_hash: "genesis-hash" }
      : { secondary: "secondary" };
  for (const [key, id] of Object.entries(fields)) {
    const value = byId(`connection-${id}`).value.trim();
    if (value) network[key] = kind === "local" ? Number(value) : value;
  }
  return network;
}

byId("connection-kind").addEventListener("change", updateConnectionFields);
byId("setup-connection-link").addEventListener("click", () => { byId("connection").open = true; });

byId("connection-form").addEventListener("submit", event => {
  event.preventDefault();
  if (!settingsResponse || busy) return;
  const network = networkFromForm();
  const saved = settingsResponse.settings.network;
  const entries = Object.entries(network);
  const unchanged = saved && Object.keys(saved).length === entries.length && entries.every(([key, value]) => (
    key === "chain_id" ? String(saved[key]) === value : saved[key] === value
  ));
  void saveSettings(unchanged ? {} : { network }, "connection-message");
});

byId("connection-check").addEventListener("click", async () => {
  if (!settingsResponse || busy) return;
  busy = true;
  syncControls();
  message("connection-message", "Checking the saved RPC connection…");
  try {
    const result = await api("/api/check-rpc", {});
    await loadStatus();
    const capability = result.capability || result.provider?.capability || (result.status ? result : status?.provider?.capability);
    message("connection-message", capabilityMessage(capability), capability?.status === "unavailable");
  } catch (error) {
    message("connection-message", error.message, true);
  } finally {
    busy = false;
    syncControls();
  }
});

function addOption(target, value, title) {
  const option = node("option", title);
  option.value = value;
  target.append(option);
  return option;
}

function renderPreview(target, preview) {
  if (!preview) return;
  const list = node("dl", undefined, "facts");
  facts(list, [
    ["Preview status", preview.status], ["Observed asset", preview.observed_asset],
    ["Intended asset", preview.intended_asset], ["Operations", preview.operations]
  ]);
  target.append(list);
}

function renderInventory() {
  const devices = status?.devices || [];
  const target = byId("inventory-list");
  const signature = JSON.stringify([status?.mode, devices, [...previews]]);
  if (signature === inventorySignature) return;
  inventorySignature = signature;
  byId("inventory-count").textContent = status ? `${devices.length} registered ${devices.length === 1 ? "device" : "devices"}` : "Inventory unavailable";
  target.replaceChildren();
  for (const device of devices) {
    const panel = node("article", undefined, "panel");
    const list = node("dl", undefined, "facts");
    facts(list, [
      ["Management IP", device.address], ["Registered address", device.registered_address],
      ["Manufacturer", device.manufacturer], ["Model", device.model],
      ["Algorithm", device.algorithm], ["Identification", device.identification],
      ["Operator-supplied hints", device.operator_hints],
      ["Configuration", device.configuration], ["Verification", device.verification],
      ...payoutMatchFacts(device),
      ["Management selected", device.managed],
      ["Switch state", device.switch_state], ["Last switch", device.last_switch],
      ["Cooldown remaining", unit(device.cooldown_remaining, " sec")], ...upstreamFacts(device),
      ["Payout asset", device.payout_asset], ["Discovery capabilities", device.capabilities],
      ["Switching capability", device.switching], ...compatibilityFacts(device), ["Shadow eligible", device.shadow_eligible]
    ]);
    panel.append(node("h3", device.name || device.id), list);
    if (device.address && device.algorithm !== "kawpow") {
      const read = node("button", device.identification === "identified" ? "Check payout" : "Verify miner",
        "setup-device-action");
      read.type = "button";
      read.disabled = !settingsResponse || busy;
      read.addEventListener("click", () => void detectIdentity(
        device.id, device.identification !== "identified", "advanced-message"));
      panel.append(read);
    }
    const preview = node("div");
    preview.setAttribute("aria-live", "polite");
    if (status.mode === "dry-run" && device.preview) {
      renderPreview(preview, previews.get(device.id));
      const button = node("button", "Preview switch", "preview-button");
      button.type = "button";
      button.disabled = !settingsResponse || busy;
      button.addEventListener("click", async () => {
        busy = true;
        syncControls();
        preview.replaceChildren(node("p", "Preparing preview…"));
        try {
          const result = await api("/api/preview", { id: device.id });
          previews.set(device.id, result);
          preview.replaceChildren();
          renderPreview(preview, result);
        } catch (error) {
          const failure = node("p", error.message);
          failure.dataset.error = true;
          preview.replaceChildren(failure);
        } finally {
          busy = false;
          syncControls();
        }
      });
      panel.append(button);
    } else if (status.mode === "dry-run") {
      panel.append(node("p", "Dry-run preview unavailable for this device."));
    }
    panel.append(preview);
    target.append(panel);
  }
}

function setPage(page, { updateHash = true, focus = true } = {}) {
  const target = byId(page);
  if (!target?.hasAttribute("data-page")) return;
  if (page !== "setup") restoreSetupDiscovery();
  for (const panel of document.querySelectorAll("[data-page]")) panel.hidden = panel !== target;
  for (const link of document.querySelectorAll("[data-page-link]")) {
    if (link.dataset.pageLink === page) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (updateHash && window.location.hash !== `#${page}`) window.location.hash = page;
  if (focus) target.querySelector("h1")?.focus();
}

function showLocation(focus = true) {
  const anchor = window.location.hash.slice(1);
  if (anchor === "main-content") return;
  const advanced = ["inventory", "discovery", "connection", "diagnostics", "technical-errors"];
  const page = advanced.includes(anchor) ? "advanced" :
    ["settings", "setup", "advanced"].includes(anchor) ? anchor : "overview";
  setPage(page, { updateHash: false, focus: focus && !advanced.includes(anchor) });
  if (advanced.includes(anchor)) {
    if (byId(anchor).tagName === "DETAILS") byId(anchor).open = true;
    byId(anchor).scrollIntoView();
  }
}

function payoutAsset(value) {
  return value === "QUAI" || value === "QI" ? value : null;
}

function verifiedPayout(device) {
  if (device.compatibility?.active_verified !== true) return null;
  return payoutAsset(device.active_match) ||
    (device.detection_basis === "active" ? payoutAsset(device.detection) : null) ||
    payoutAsset(device.payout_asset);
}

function plainPayout(device) {
  const verified = verifiedPayout(device);
  if (verified) return { value: verified, note: "Verified active payout" };
  const configured = payoutAsset(device.configured_match) ||
    (device.detection_basis === "configured" ? payoutAsset(device.detection) : null);
  if (configured) return { value: configured, note: "Saved on miner. Active payout unconfirmed." };
  return { value: "Not verified yet", note: "We can’t confirm its active payout yet." };
}

function algorithmLabel(value) {
  return { sha256: "SHA-256", scrypt: "Scrypt", kawpow: "KawPoW" }[value] || "Algorithm unknown";
}

function switchingSupported(device) {
  return device.compatibility?.automatic_apply_eligible === true &&
    device.compatibility?.hardware_switching_qualified === true &&
    device.switch_state !== "production_apply_locked";
}

function renderDashboard() {
  const devices = status?.devices || [];
  const connected = devices.filter(device => device.compatibility?.active_verified === true);
  const payouts = [...new Set(connected.map(verifiedPayout).filter(Boolean))];
  const evaluation = status?.evaluation;
  const preferred = evaluation?.status === "available" && evaluation.actionable === true &&
    evaluation.prices?.qi_price_kind !== "protocol_implied_price" ? payoutAsset(evaluation.preferred_asset) : null;
  const networkUnavailable = status?.provider?.capability?.status === "unavailable";
  const active = status?.mode === "apply" && devices.some(switchingSupported);
  const monitoring = status?.mode === "shadow" || status?.mode === "dry-run";

  byId("summary-payout").textContent = payouts.join(" and ") || "Not verified yet";
  byId("summary-payout-note").textContent = payouts.length ? "Verified active payouts." : "Waiting for verified mining activity.";
  byId("summary-profitability").textContent = preferred || "Not determined";
  byId("summary-profitability-note").textContent = preferred ? "Based on current profitability data." :
    networkUnavailable ? "Unable to retrieve current Quai network information." :
      "We can’t reliably determine which payout is more profitable right now.";
  byId("summary-connected").textContent = status ? String(connected.length) : "—";
  byId("summary-switching").textContent = active ? "Active" : monitoring ? "Monitoring" : "Not available";
  byId("summary-switching-note").textContent = active ? "Enabled for qualified miners." :
    monitoring ? "Checking payouts without changing your miners." : "Automatic payout changes aren’t available.";
  const ready = settingsResponse?.settings?.global?.payout;
  byId("open-setup").hidden = Boolean(ready?.quai && ready?.qi && devices.some(device => device.managed));
  const miners = byId("simple-miners");
  miners.replaceChildren();
  if (!devices.length) {
    const item = node("li", undefined, "empty-state");
    item.append(node("h3", "No miners added yet"), node("p", "Use setup to find a miner or add one by its address."));
    const link = node("a", "Find or add miners");
    link.href = "#setup";
    item.append(link);
    miners.append(item);
  }
  for (const device of devices) {
    const row = node("li", undefined, "miner-row");
    const identity = node("div", undefined, "miner-identity");
    identity.append(node("h3", device.name || "Unnamed miner", "miner-name"),
      node("p", algorithmLabel(device.algorithm), "miner-meta"));
    const payout = plainPayout(device);
    const verified = device.compatibility?.active_verified === true;
    const fields = [
      ["Current payout", payout.value, payout.note],
      ["Connection", verified ? "Verified" : "Unconfirmed"],
      ["Automatic switching", switchingSupported(device) ? "Supported" : "Not available"]
    ];
    row.append(identity);
    for (const [label, value, note] of fields) {
      const field = node("div", undefined, "miner-field");
      const heading = node("strong", value, label === "Connection" ? "status-badge" : undefined);
      if (label === "Connection") heading.dataset.status = verified ? "online" : "warning";
      field.append(node("span", label), heading);
      if (note) field.append(node("small", note));
      row.append(field);
    }
    miners.append(row);
  }
}

function renderStatus() {
  renderDashboard();
  const metricValues = [
    ["Mode", status?.mode], ["Profile", status ? status.profile || "Local (default)" : null], ["Evaluation", status?.evaluation?.status],
    ["Stratum", [status?.stratum?.status, status?.stratum?.connected && display(status.stratum.connected)].filter(Boolean).join(" · ")]
  ];
  byId("metrics").replaceChildren(...metricValues.map(([label, value]) => {
    const card = node("div", undefined, "metric");
    card.append(node("span", label), node("strong", display(value)));
    return card;
  }));
  const picker = byId("evaluation-device");
  const selected = picker.value;
  const evaluations = status?.evaluations || [];
  picker.replaceChildren();
  addOption(picker, "", "Latest evaluation");
  evaluations.forEach((entry, index) => addOption(picker, index, entry.name || entry.device || `Device ${index + 1}`));
  if (Array.from(picker.options).some(option => option.value === selected)) picker.value = selected;
  byId("evaluation-picker").hidden = !evaluations.length;
  renderEvaluation();
  renderConnectionStatus();
  renderInventory();
  renderSetupStatus();
}

async function loadStatus() {
  const request = ++statusRequest;
  try {
    const next = await api("/api/status");
    if (request !== statusRequest) return;
    status = next;
    message("status-message", "See what your miners are doing and how payouts compare.");
    message("advanced-message", status.notice || "");
  } catch (error) {
    if (request !== statusRequest) return;
    status = undefined;
    message("status-message", "Unable to load current mining status. Try again in a moment.", true);
    message("advanced-error", error.message, true);
  }
  renderStatus();
}

function optionLabel(format, value) {
  return `Saved value (${format(value)})`;
}

function policyEditor(target, settings, globalPolicy, customThreshold = false) {
  target.replaceChildren();
  for (const [key, [title, format]] of Object.entries(policyFields)) {
    const label = node("label", title);
    if (key === "threshold" && customThreshold) {
      const input = node("input");
      const initial = settings?.threshold == null ? "" : String(settings.threshold);
      input.value = initial;
      input.dataset.initial = initial;
      input.dataset.field = "threshold";
      input.inputMode = "decimal";
      const suggestions = node("datalist");
      suggestions.id = `${target.id}-thresholds`;
      input.setAttribute("list", suggestions.id);
      input.placeholder = globalPolicy ? `Inherit (${format(globalPolicy.threshold)})` : "Percent";
      input.addEventListener("input", () => input.setCustomValidity(""));
      for (const value of settingsResponse.choices.threshold) addOption(suggestions, value, format(value));
      label.append(input, suggestions);
      target.append(label);
      continue;
    }
    const select = node("select");
    select.dataset.field = key;
    const saved = settings?.[key];
    const values = settingsResponse.choices[key] || [];
    if (globalPolicy) addOption(select, "", `Inherit (${globalPolicy[key] == null ? "unavailable" : format(globalPolicy[key])})`);
    for (const value of values) addOption(select, value, format(value));
    let initial = "";
    if (saved != null) {
      const equivalent = values.find(value => Number(value) === Number(saved));
      initial = String(equivalent ?? saved);
      if (equivalent === undefined) addOption(select, initial, optionLabel(format, saved));
    } else if (!globalPolicy) {
      addOption(select, "", "Unavailable").disabled = true;
    }
    select.value = initial;
    select.dataset.initial = initial;
    if (!globalPolicy && saved != null) select.title = `Effective value: ${format(saved)}`;
    if (globalPolicy) {
      const effective = saved ?? globalPolicy[key];
      label.append(node("small", `Effective: ${effective == null ? "Unavailable" : format(effective)}`, "payout-state"));
    }
    label.append(select);
    target.append(label);
  }
}

function payoutEditor(target, payout, globalPayout, permitClear = true) {
  target.replaceChildren();
  for (const asset of ["quai", "qi"]) {
    const row = node("div", undefined, "form-grid");
    const configured = Boolean(payout?.[asset]);
    const label = node("label", `${asset.toUpperCase()} mining address`);
    const input = node("input");
    input.dataset.asset = asset;
    input.autocomplete = "off";
    input.spellcheck = false;
    input.placeholder = configured ? "Enter a new address" : "Paste mining address";
    const detail = configured ? "Configured" : globalPayout?.[asset] ? "Inherits configured global address" : "Unset";
    label.append(node("small", detail, "payout-state"), input);
    const clearLabel = node("label", undefined, "check");
    const clear = node("input");
    clear.type = "checkbox";
    clear.dataset.clear = asset;
    clear.disabled = !configured;
    clear.addEventListener("change", () => { input.disabled = clear.checked; });
    clearLabel.append(clear, document.createTextNode(globalPayout ? "Inherit global address" : "Clear address"));
    row.append(label, clearLabel);
    clearLabel.hidden = !permitClear;
    target.append(row);
  }
}

function editedPolicy(id, allowInherit) {
  const policy = {};
  const threshold = byId(id).querySelector("input");
  if (threshold) {
    const value = threshold.value.trim();
    if (value !== threshold.dataset.initial) {
      const valid = (!value && allowInherit) || (/^[0-9]{1,4}(?:\.[0-9]{1,4})?$/.test(value) && Number(value) <= 1000);
      threshold.setCustomValidity(valid ? "" : "Enter a percentage from 0 to 1000 with up to four decimal places.");
      if (!threshold.reportValidity()) return null;
      policy.threshold = value || null;
    }
  }
  for (const select of byId(id).querySelectorAll("select")) {
    const { field, initial } = select.dataset;
    if (select.value === initial) continue;
    if (!select.value && allowInherit) {
      policy[field] = null;
    } else {
      const selected = settingsResponse.choices[field].find(value => String(value) === select.value);
      if (selected !== undefined) policy[field] = selected;
    }
  }
  return policy;
}

function editedPayout(id) {
  const result = {};
  const target = byId(id);
  for (const input of target.querySelectorAll("[data-asset]")) {
    const asset = input.dataset.asset;
    if (target.querySelector(`[data-clear="${asset}"]`).checked) result[asset] = null;
    else if (input.value.trim()) result[asset] = input.value.trim();
  }
  return result;
}

function savedDevice(settings, id) {
  if (!id) return undefined;
  return (Object.hasOwn(settings.devices, id) ? settings.devices[id] : undefined)
    || (status?.devices?.some(device => device.id === id) ? {} : undefined);
}

function renderDeviceSettings() {
  const settings = settingsResponse?.settings;
  const device = settings && savedDevice(settings, byId("settings-device").value);
  const fields = byId("device-fields");
  fields.disabled = !device || busy;
  if (!device) return;
  byId("device-name").value = device.name || "";
  byId("current").value = device.current || "";
  byId("device-preset").value = device.preset || "";
  byId("device-tolerance").value = device.tolerance ?? "";
  byId("device-managed").checked = Boolean(device.managed);
  policyEditor(byId("device-policy"), device.policy, settings.global.policy, true);
  renderDevicePreset();
  payoutEditor(byId("device-payout"), device.payout, settings.global.payout);
}

function renderDevicePreset() {
  const { settings, presets } = settingsResponse;
  const device = savedDevice(settings, byId("settings-device").value);
  if (!device) return;
  const preset = byId("device-preset").value;
  displayCustomPolicy("device-policy", preset === "custom");
  const policy = preset === "custom" || preset === device.preset
    ? { ...settings.global.policy, ...device.policy }
    : presets?.[preset] || settings.global.policy;
  const target = byId("device-effective-policy");
  target.hidden = preset === "custom";
  facts(target, formattedPolicy(policy));
}

function syncControls() {
  const enabled = Boolean(settingsResponse) && !busy;
  byId("global-fields").disabled = !enabled;
  byId("settings-device").disabled = !enabled || !byId("settings-device").options.length;
  byId("device-fields").disabled = !enabled || !byId("settings-device").value;
  byId("refresh").disabled = !enabled || statusRefreshing;
  byId("register-submit").disabled = !enabled;
  byId("discover-form").querySelector('button[type="submit"]').disabled = !enabled || !byId("approved").checked;
  for (const button of document.querySelectorAll(".preview-button")) button.disabled = !enabled;
  byId("setup-payout-fields").disabled = !enabled;
  byId("setup-finish").disabled = !enabled;
  byId("setup-policy-fields").disabled = !enabled;
  byId("connection-fields").disabled = !enabled;
  for (const button of document.querySelectorAll(".setup-device-action")) button.disabled = !enabled;
}

function renderSettings() {
  const settings = settingsResponse.settings;
  byId("mode").value = settings.mode;
  const profiles = byId("profile");
  profiles.replaceChildren();
  addOption(profiles, "", "Local (default)");
  for (const name of new Set([settings.profile, ...(status?.profiles || [])].filter(Boolean))) addOption(profiles, name, name);
  profiles.value = settings.profile || "";
  byId("global-preset").value = settings.global.preset || "custom";
  policyEditor(byId("global-policy"), settings.global.policy, undefined, true);
  displayCustomPolicy("global-policy", byId("global-preset").value === "custom");
  payoutEditor(byId("global-payout"), settings.global.payout);
  renderDeviceOptions(settings);
  renderSetupSettings(settings);
  renderConnectionSettings(settings.network);
  renderRegistrationHints(settingsResponse.firmware_profiles || []);
  renderDashboard();
  syncControls();
}

function renderRegistrationHints(profiles) {
  const values = {
    manufacturer: profiles.map(profile => profile.manufacturer),
    model: profiles.map(profile => profile.model),
    firmware_family: profiles.map(profile => profile.family),
    firmware_version: profiles.flatMap(profile => profile.versions || []),
    transport: profiles.map(profile => profile.transport)
  };
  for (const key of registrationHints) {
    const target = byId(`hint-${key}`);
    target.replaceChildren();
    for (const value of new Set(values[key].filter(Boolean))) addOption(target, value, value);
  }
  byId("firmware-reader-gaps").replaceChildren(...profiles
    .filter(profile => profile.evidence_level === "documentation only")
    .map(profile => node("li", `${profile.family}. ${profile.blocker}`)));
}

function renderDeviceOptions(settings) {
  const picker = byId("settings-device");
  const current = picker.value;
  picker.replaceChildren();
  const devices = new Map((status?.devices || []).map(device => [device.id, device.name || device.id]));
  for (const [id, device] of Object.entries(settings.devices)) {
    devices.set(id, device.name || devices.get(id) || id);
  }
  for (const [id, name] of devices) addOption(picker, id, name);
  if (devices.has(current)) picker.value = current;
  renderDeviceSettings();
}

async function loadSettings() {
  settingsResponse = await api("/api/settings");
  renderSettings();
}

async function saveSettings(patch, target = "settings-message") {
  if (!Object.keys(patch).length) {
    message(target, "No changes to save.");
    return true;
  }
  busy = true;
  syncControls();
  let saved = false;
  try {
    await api("/api/settings", { revision: settingsResponse.revision, patch });
    saved = true;
    previews.clear();
    await loadStatus();
    await loadSettings();
    message(target, "Settings saved.");
    return true;
  } catch (error) {
    message("advanced-error", error.message, true);
    let explanation = error.message;
    if (/payout address.*same zone/i.test(explanation)) explanation = "Use QUAI and QI addresses from the same mining zone.";
    else if (/invalid (quai|qi) payout address/i.test(explanation)) {
      const asset = explanation.match(/invalid (quai|qi)/i)[1].toUpperCase();
      explanation = `Check the ${asset} mining address and paste it again.`;
    } else if (/payout address must use the (quai|qi) ledger/i.test(explanation)) {
      const asset = explanation.match(/the (quai|qi) ledger/i)[1].toUpperCase();
      explanation = `Enter a ${asset} address in the ${asset} mining address field.`;
    }
    message(target, saved ? "Settings saved. Reload the dashboard to resume editing." : explanation, true);
    if (saved) settingsResponse = undefined;
    return false;
  } finally {
    busy = false;
    syncControls();
  }
}

function toleranceValue(id) {
  const input = byId(id);
  const value = input.value.trim();
  input.setCustomValidity(value && (!/^[0-9]{1,4}(?:\.[0-9]{1,4})?$/.test(value) || Number(value) > 5)
    ? "Enter a percentage from 0 to 5 with up to four decimal places." : "");
  return input.reportValidity() ? value || null : undefined;
}

function goToSetupStep(step) {
  for (const panel of document.querySelectorAll("[data-setup-step]")) {
    panel.hidden = Number(panel.dataset.setupStep) !== step;
    if (!panel.hidden) {
      panel.querySelector("h2")?.focus();
    }
  }
  for (const [index, indicator] of document.querySelectorAll(".setup-steps li").entries()) {
    if (index === step) indicator.setAttribute("aria-current", "step");
    else indicator.removeAttribute("aria-current");
  }
  byId("setup-return").hidden = step !== 1;
  if (step !== 1) restoreSetupDiscovery();
}

function restoreSetupDiscovery() {
  const tools = byId("discovery-tools");
  if (tools.parentElement !== byId("setup-discovery-tools")) return;
  byId("discovery").append(tools);
  byId("discover-form").parentElement.hidden = false;
  byId("register-form").hidden = false;
  for (const button of document.querySelectorAll("[data-find-method]")) button.setAttribute("aria-pressed", "false");
}

function chooseDiscoveryMethod(method) {
  const automatic = method === "automatic";
  byId("setup-discovery-tools").append(byId("discovery-tools"));
  byId("discover-form").parentElement.hidden = !automatic;
  byId("register-form").hidden = automatic;
  for (const button of document.querySelectorAll("[data-find-method]")) {
    button.setAttribute("aria-pressed", String(button.dataset.findMethod === method));
  }
  byId("approved").checked = false;
  syncControls();
  if (automatic) {
    byId("suggested-scan-range").focus();
    void loadSubnetSuggestions();
  } else {
    byId("register-address").focus();
  }
}

function formattedPolicy(policy) {
  return Object.entries(policyFields)
    .map(([key, [label, format]]) => [label, policy[key] == null ? null : format(policy[key])]);
}

function displayCustomPolicy(id, visible) {
  const editor = byId(id);
  editor.hidden = !visible;
  editor.querySelector("input").disabled = !visible;
}

function renderSetupPreset() {
  const preset = byId("setup-preset").value;
  displayCustomPolicy("setup-custom-policy", preset === "custom");
  const target = byId("setup-preset-policy");
  const global = settingsResponse.settings.global;
  const policy = settingsResponse.presets?.[preset] || (preset === global.preset ? global.policy : null);
  target.hidden = preset === "custom" || !policy;
  if (policy) {
    target.textContent = `Look for a payout at least ${policy.threshold}% better for ${policy.sustain_seconds / 60} ${policy.sustain_seconds === 60 ? "minute" : "minutes"}.`;
  }
}

function renderSetupSettings(settings) {
  const global = settings.global;
  payoutEditor(byId("setup-payout"), global.payout, undefined, false);
  byId("setup-preset").value = global.preset || "custom";
  byId("setup-tolerance").value = global.tolerance ?? "0.01";
  policyEditor(byId("setup-custom-policy"), global.policy, undefined, true);
  renderSetupPreset();
  renderSetupStatus();
}

function renderSetupStatus() {
  const devices = status?.devices || [];
  const global = settingsResponse?.settings?.global;
  const selected = devices.filter(device => device.managed);
  const preference = { balanced: "Balanced", aggressive: "Aggressive",
    conservative: "Conservative", custom: "Custom settings" }[global?.preset];
  message("setup-discovery-status", devices.length ? "Select the miners you want to monitor." : "");
  facts(byId("setup-review"), [
    ["QUAI mining address", global?.payout?.quai ? "Configured" : "Still needed"],
    ["QI mining address", global?.payout?.qi ? "Configured" : "Still needed"],
    ["Switching preference", preference],
    ["Selected miners", selected.length ? selected.map(device => {
      const payout = plainPayout(device);
      return `${device.name || "Unnamed miner"} · ${payout.value} · ${payout.note} Automatic switching ${switchingSupported(device) ? "supported" : "unavailable"}.`;
    }) : "No miners selected"]
  ]);
  const signature = JSON.stringify([devices, Boolean(settingsResponse)]);
  if (signature === setupDeviceSignature) return;
  const target = byId("setup-devices");
  const focused = document.activeElement;
  const focusId = target.contains(focused) ? focused.dataset?.deviceAction : null;
  setupDeviceSignature = signature;
  target.replaceChildren();
  for (const device of devices) {
    const panel = node("article", undefined, "setup-device");
    const label = node("label", undefined, "check");
    const input = node("input");
    input.type = "checkbox";
    input.checked = device.managed;
    input.className = "setup-device-action";
    input.dataset.deviceAction = `select-${device.id}`;
    input.disabled = !settingsResponse || busy;
    input.addEventListener("change", async () => {
      const managed = input.checked;
      const saved = await saveSettings({ device: { id: device.id, managed } }, "setup-message");
      if (!saved) input.checked = !managed;
      if (saved && managed && device.identification === "identified" && device.configuration !== "unavailable or stale") {
        await detectIdentity(device.id);
      }
      if (!byId("setup").hidden && !target.parentElement.hidden &&
          (document.activeElement === document.body || document.activeElement === input)) {
        Array.from(target.querySelectorAll("[data-device-action]"))
          .find(control => control.dataset.deviceAction === input.dataset.deviceAction)?.focus();
      }
    });
    label.append(input, document.createTextNode(device.name || "Unnamed miner"));
    const payout = plainPayout(device);
    const identified = device.identification === "identified";
    panel.append(label, node("p", `${algorithmLabel(device.algorithm)} · ${payout.value}`), node("p", payout.note));
    if (!identified) panel.append(node("p", "We couldn’t confirm this miner’s identity. It may have limited monitoring information."));
    if (!switchingSupported(device)) panel.append(node("p", "Automatic switching isn’t available for this miner yet."));
    const details = node("details");
    const list = node("dl", undefined, "facts");
    facts(list, [...compatibilityFacts(device), ...payoutMatchFacts(device)]);
    details.append(node("summary", "Advanced miner details"), list);
    const actions = node("div", undefined, "setup-actions");
    for (const [isIdentify, title] of (!identified ? [[true, "Verify miner"]] : [[false, "Check payout"]])) {
      const button = node("button", title, "setup-device-action");
      button.type = "button";
      button.disabled = !settingsResponse || busy;
      button.addEventListener("click", () => void detectIdentity(device.id, isIdentify));
      actions.append(button);
    }
    panel.append(actions, details);
    target.append(panel);
  }
  if (focusId) {
    const replacement = Array.from(target.querySelectorAll("[data-device-action]"))
      .find(input => input.dataset.deviceAction === focusId);
    if (replacement && !replacement.disabled) replacement.focus();
  }
}

async function detectIdentity(id, identify = false, target = "setup-message") {
  if (!settingsResponse || busy) return;
  busy = true;
  syncControls();
  message(target, identify ? "Refreshing device identification…" : "Reading the device configuration…");
  try {
    const result = await api(identify ? "/api/identify" : "/api/detect", { id });
    await loadStatus();
    const found = result.observations?.some(row => row.status === "identified");
    const active = payoutAsset(result.active_match);
    const configured = payoutAsset(result.configured_match);
    message(target, identify ? (found ? "Miner identified." : "We couldn’t confirm this miner’s identity.") :
      active && result.verification === "verified" ? `Verified active payout: ${active}.` :
        configured ? `Saved payout: ${configured}. Active payout unconfirmed.` : "We can’t confirm this miner’s payout yet.");
  } catch (error) {
    message("advanced-error", error.message, true);
    if (target !== "advanced-message") message(target, "We couldn’t check this miner. Check its address and try again.", true);
  } finally {
    busy = false;
    syncControls();
  }
}

for (const button of document.querySelectorAll("[data-setup-go]")) {
  button.addEventListener("click", () => goToSetupStep(Number(button.dataset.setupGo)));
}

for (const button of document.querySelectorAll("[data-find-method]")) {
  button.addEventListener("click", () => chooseDiscoveryMethod(button.dataset.findMethod));
}

byId("setup-finish").addEventListener("click", async event => {
  if (!settingsResponse || busy) return;
  const settings = settingsResponse.settings;
  if (!settings.global.payout.quai || !settings.global.payout.qi) {
    goToSetupStep(0);
    message("setup-message", "Enter both payout addresses to finish setup.", true);
    return;
  }
  const button = event.currentTarget;
  button.disabled = true;
  try {
    if (settings.mode === "disabled" && !await saveSettings({ mode: "shadow" }, "setup-message")) return;
    goToSetupStep(0);
    setPage("overview");
  } finally {
    syncControls();
  }
});

for (const id of ["setup-tolerance", "device-tolerance"]) {
  byId(id).addEventListener("input", event => event.target.setCustomValidity(""));
}

byId("setup-preset").addEventListener("change", renderSetupPreset);
byId("setup-payout-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (!settingsResponse || busy) return;
  const payout = editedPayout("setup-payout");
  const saved = settingsResponse.settings.global.payout;
  if (["quai", "qi"].some(asset => !payout[asset] && !saved[asset])) {
    message("setup-message", "Enter both payout addresses to continue.", true);
    return;
  }
  if (!Object.keys(payout).length || await saveSettings({ global: { payout } }, "setup-message")) {
    message("setup-message", "");
    goToSetupStep(1);
  }
});

byId("setup-policy-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (!settingsResponse || busy) return;
  const global = {};
  const saved = settingsResponse.settings.global;
  const preset = byId("setup-preset").value;
  const tolerance = toleranceValue("setup-tolerance");
  if (tolerance == null) return;
  if (preset !== saved.preset) global.preset = preset;
  if (Number(tolerance) !== Number(saved.tolerance)) global.tolerance = tolerance;
  if (preset === "custom") {
    const policy = editedPolicy("setup-custom-policy", false);
    if (!policy) return;
    if (Object.keys(policy).length) {
      global.preset = preset;
      global.policy = policy;
    }
  }
  if (!Object.keys(global).length || await saveSettings({ global }, "setup-message")) {
    message("setup-message", "");
    goToSetupStep(3);
  }
});

byId("global-form").addEventListener("submit", event => {
  event.preventDefault();
  if (!settingsResponse || busy) return;
  const settings = settingsResponse.settings;
  const patch = {};
  const mode = byId("mode").value;
  const profile = byId("profile").value || null;
  if (mode && mode !== "apply" && mode !== settings.mode) patch.mode = mode;
  if (profile !== (settings.profile || null)) patch.profile = profile;
  const global = {};
  const preset = byId("global-preset").value;
  if (preset !== settings.global.preset) global.preset = preset;
  if (preset === "custom") {
    const policy = editedPolicy("global-policy", false);
    if (!policy) return;
    if (Object.keys(policy).length) Object.assign(global, { preset, policy });
  }
  const payout = editedPayout("global-payout");
  if (Object.keys(payout).length) global.payout = payout;
  if (Object.keys(global).length) patch.global = global;
  void saveSettings(patch);
});

byId("device-form").addEventListener("submit", event => {
  event.preventDefault();
  if (!settingsResponse || busy) return;
  const id = byId("settings-device").value;
  const saved = savedDevice(settingsResponse.settings, id);
  if (!saved) return;
  const device = {};
  const name = byId("device-name").value.trim();
  const current = byId("current").value || null;
  const preset = byId("device-preset").value || null;
  const tolerance = toleranceValue("device-tolerance");
  const managed = byId("device-managed").checked;
  if (tolerance === undefined) return;
  if (name !== (saved.name || "")) device.name = name || null;
  if (current !== (saved.current || null)) device.current = current;
  if (preset !== (saved.preset || null)) device.preset = preset;
  if (tolerance !== (saved.tolerance == null ? null : String(saved.tolerance))) device.tolerance = tolerance;
  if (managed !== Boolean(saved.managed)) device.managed = managed;
  if (preset === "custom") {
    const policy = editedPolicy("device-policy", true);
    if (!policy) return;
    if (Object.keys(policy).length) {
      device.preset = preset;
      device.policy = policy;
    }
  }
  const payout = editedPayout("device-payout");
  if (Object.keys(payout).length) device.payout = payout;
  void saveSettings(Object.keys(device).length ? { device: { id, ...device } } : {});
});

byId("global-preset").addEventListener("change", () => {
  displayCustomPolicy("global-policy", byId("global-preset").value === "custom");
});
byId("settings-device").addEventListener("change", renderDeviceSettings);
byId("device-preset").addEventListener("change", renderDevicePreset);
byId("evaluation-device").addEventListener("change", renderEvaluation);
byId("approved").addEventListener("change", syncControls);
for (const id of ["ips", "ranges", "adapters"]) {
  byId(id).addEventListener("input", () => {
    byId("approved").checked = false;
    syncControls();
  });
}
byId("refresh").addEventListener("click", async () => {
  statusRefreshing = true;
  syncControls();
  byId("refresh-message").hidden = false;
  message("refresh-message", "Refreshing Stratum observations…");
  try {
    const result = await api("/api/refresh", {});
    previews.clear();
    await loadStatus();
    if (result.status === "ok") message("refresh-message", "Stratum observations refreshed.");
    else message("refresh-message", `Stratum refresh: ${display(result.status)}`, true);
  } catch (error) {
    message("refresh-message", error.message, true);
  } finally {
    statusRefreshing = false;
    syncControls();
  }
});

addOption(byId("register-adapter"), "auto", "Auto");
for (const [key, title] of Object.entries(adapters)) {
  addOption(byId("register-adapter"), key, title);
  if (key === "gpu") continue;
  const label = node("label", undefined, "check");
  const input = node("input");
  input.type = "checkbox";
  input.value = key;
  input.checked = true;
  label.append(input, document.createTextNode(title));
  byId("adapters").append(label);
}

async function loadSubnetSuggestions() {
  const button = byId("subnets-load");
  button.disabled = true;
  try {
    const { subnets, status: subnetStatus } = await api("/api/subnets");
    const unavailable = subnetStatus === "unavailable";
    const picker = byId("suggested-scan-range");
    const previous = picker.value;
    picker.replaceChildren();
    addOption(picker, "", "Choose a local range");
    const ranges = [...new Set(subnets.flatMap(suggestedRanges))];
    for (const range of ranges) addOption(picker, range, range);
    if (ranges.includes(previous)) picker.value = previous;
    else if (ranges.length === 1) picker.value = ranges[0];
    if (picker.value !== previous) byId("approved").checked = false;
    const description = ranges.length ? "Choose the range where your miners are connected." :
      "We couldn’t suggest a small local range. Add a miner manually or enter specific addresses in Advanced.";
    message("suggested-scan-help", description, unavailable);
    syncControls();
    byId("subnets").replaceChildren(...subnets.map(item => node("li", `${item.interface} · ${item.subnet}${item.requires_narrower_range ? " · Choose a narrower range" : ""}`)));
  } catch (error) {
    discoveryError(error, "We couldn’t find your local network ranges. You can still add a miner manually.");
  } finally {
    button.disabled = false;
  }
}

function suggestedRanges(item) {
  if (!item.requires_narrower_range) return [item.subnet];
  const match = /^(\d+\.\d+\.\d+)\.(\d+)\/(2[4-5])$/.exec(item.subnet);
  if (!match) return [];
  const size = 2 ** (32 - Number(match[3]));
  return Array.from({ length: size / 64 }, (_, index) => `${match[1]}.${Number(match[2]) + index * 64}/26`);
}

function discoveryError(error, friendly) {
  message("advanced-error", error.message, true);
  message("discovery-message", byId("discovery-tools").parentElement === byId("setup-discovery-tools")
    ? friendly : error.message, true);
}

byId("subnets-load").addEventListener("click", loadSubnetSuggestions);
byId("suggested-scan-range").addEventListener("change", () => {
  byId("approved").checked = false;
  syncControls();
});

function tokens(id) {
  return byId(id).value.trim().split(/[\s,]+/).filter(Boolean);
}

byId("discover-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (busy || !settingsResponse || !byId("approved").checked) return;
  const ips = tokens("ips");
  const explicit = tokens("ranges");
  const suggested = byId("suggested-scan-range").value;
  const ranges = !ips.length && !explicit.length && suggested ? [suggested] : explicit;
  const selected = Array.from(byId("adapters").querySelectorAll("input:checked"), input => input.value);
  if ((!ips.length && !ranges.length) || !selected.length) {
    message("discovery-message", "Choose a local range or enter specific addresses in Advanced.", true);
    return;
  }
  const avalonPools = byId("avalon-pools").checked;
  if (avalonPools && (ranges.length || !selected.includes("avalon"))) {
    message("discovery-message", "Avalon Q pool status requires explicit IP addresses and the Avalon adapter.", true);
    return;
  }
  busy = true;
  byId("approved").checked = false;
  syncControls();
  byId("discover-results").replaceChildren();
  message("discovery-message", "Scanning the selected addresses…");
  try {
    const result = await api("/api/discover", { approved: true, ips, ranges, adapters: selected, avalon_pools: avalonPools });
    const observations = result.observations || [];
    const found = observations.filter(row => row.status === "identified").length;
    message("discovery-message", found ? `Found ${found} ${found === 1 ? "miner" : "miners"} in this search.` :
      "We couldn’t identify any miners in this search. Try another range or add one manually.");
    const target = byId("discover-results");
    if (!observations.length) target.append(node("p", "No device observations returned."));
    for (const observation of observations) {
      const entry = node("details");
      entry.append(node("summary", [observation.address, observation.adapter, observation.status].filter(Boolean).join(" · ")));
      const list = node("dl", undefined, "facts");
      facts(list, Object.entries(observation).map(([name, value]) => [name.replaceAll("_", " "), value]));
      entry.append(list);
      target.append(entry);
    }
    await loadStatus();
    renderDeviceOptions(settingsResponse.settings);
  } catch (error) {
    discoveryError(error, "The search couldn’t finish. Check the selected range or add a miner manually.");
  } finally {
    busy = false;
    syncControls();
  }
});

function registerAddressChanged() {
  const value = byId("register-address").value.trim();
  const isHostname = /[a-z]/i.test(value) && !value.includes(":");
  const input = byId("register-management_ip");
  byId("hostname-ip-field").hidden = !isHostname;
  input.required = isHostname;
  if (!isHostname) input.value = "";
}

byId("register-address").addEventListener("input", registerAddressChanged);
byId("register-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (busy || !settingsResponse) return;
  busy = true;
  syncControls();
  let registered = false;
  try {
    const payload = { address: byId("register-address").value.trim(), adapter: byId("register-adapter").value };
    for (const key of ["management_ip", ...registrationHints]) {
      const value = byId(`register-${key}`).value.trim();
      if (value) payload[key] = value;
    }
    const result = await api("/api/register", payload);
    registered = true;
    const registeredId = result.observations?.[0]?.device_id;
    const inSetup = byId("discovery-tools").parentElement === byId("setup-discovery-tools");
    let found = false;
    if (inSetup && registeredId && payload.adapter !== "gpu") {
      try {
        const checked = await api("/api/identify", { id: registeredId });
        found = checked.observations?.some(row => row.status === "identified") || false;
      } catch (error) {
        message("advanced-error", error.message, true);
      }
    }
    byId("register-address").value = "";
    for (const key of ["management_ip", ...registrationHints]) byId(`register-${key}`).value = "";
    await loadStatus();
    await loadSettings();
    registerAddressChanged();
    message("discovery-message", found ? "Miner added and identified." :
      inSetup ? "Miner added. We couldn’t confirm its identity yet." : "Miner added.");
  } catch (error) {
    discoveryError(error, registered ? "Miner added. Reload the page to see it." :
      "We couldn’t add this miner. Check its address and try again.");
  } finally {
    busy = false;
    syncControls();
  }
});

window.addEventListener("hashchange", () => showLocation());
async function start() {
  showLocation(false);
  renderStatus();
  syncControls();
  await loadStatus();
  try {
    await loadSettings();
    message("settings-message", "Use global policy defaults or set overrides for an individual device.");
    message("setup-message", "");
  } catch (error) {
    message("settings-message", error.message, true);
    message("setup-message", error.message, true);
  }
}

void start();
window.setInterval(() => { if (!busy && !statusRefreshing) void loadStatus(); }, 30000);
