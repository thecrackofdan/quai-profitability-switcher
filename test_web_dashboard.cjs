"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const html = fs.readFileSync(path.join(__dirname, "web/index.html"), "utf8");
const source = fs.readFileSync(path.join(__dirname, "web/app.js"), "utf8");
const csrf = "fixture-csrf";
const deviceId = "a".repeat(64);
const policy = { threshold: "5", sustain_seconds: 300, interval: 60, cooldown_seconds: 900, min_polls: 2 };

const camelCase = value => value.replace(/-([a-z])/g, (_, letter) => letter.toUpperCase());

class Element {
  // Only the DOM operations the dashboard exercises are emulated here.
  constructor(tag, document) {
    this.tagName = tag.toUpperCase();
    this.document = document;
    this.attrs = {};
    this.dataset = {};
    this.children = [];
    this.parentElement = null;
    this.listeners = new Map();
    this.text = "";
    this.id = this.className = this._value = "";
    this.hidden = this.disabled = this.checked = this.open = false;
  }

  setAttribute(name, value) {
    value = String(value);
    this.attrs[name] = value;
    if (name.startsWith("data-")) this.dataset[camelCase(name.slice(5))] = value;
    else if (name === "class") this.className = value;
    else if (["id", "type", "value", "href"].includes(name)) this[name] = value;
    else if (["hidden", "disabled", "checked", "open"].includes(name)) this[name] = true;
  }

  getAttribute(name) {
    if (name.startsWith("data-")) return this.dataset[camelCase(name.slice(5))] ?? null;
    if (["type", "href"].includes(name)) return this[name] ?? null;
    return this.attrs[name] ?? null;
  }

  hasAttribute(name) { return this.getAttribute(name) !== null; }

  contains(element) {
    for (let node = element; node; node = node.parentElement) if (node === this) return true;
    return false;
  }

  removeAttribute(name) {
    delete this.attrs[name];
  }

  append(...children) {
    for (const child of children) {
      if (child.parentElement) {
        const siblings = child.parentElement.children;
        siblings.splice(siblings.indexOf(child), 1);
      }
      child.parentElement = this;
      this.children.push(child);
    }
  }

  replaceChildren(...children) {
    for (const child of this.children) child.parentElement = null;
    this.children = [];
    this.text = "";
    if (this.tagName === "SELECT") this._value = "";
    this.append(...children);
  }

  set textContent(value) {
    this.replaceChildren();
    this.text = String(value);
  }

  get textContent() {
    return this.text + this.children.map(child => child.textContent).join("");
  }

  set value(value) {
    this._value = String(value);
  }

  get value() {
    if (this.tagName === "SELECT" && !this._value) return this.options[0]?.value || "";
    return this._value;
  }

  get options() {
    return this.children.filter(child => child.tagName === "OPTION");
  }

  focus() { this.document.activeElement = this; }
  scrollIntoView() {}
  setCustomValidity(message) { this.validationMessage = message; }
  reportValidity() { return !this.validationMessage; }

  addEventListener(type, listener) {
    const listeners = this.listeners.get(type) || [];
    listeners.push(listener);
    this.listeners.set(type, listeners);
  }

  async fire(type) {
    const event = { target: this, currentTarget: this, preventDefault() {} };
    for (const listener of this.listeners.get(type) || []) await listener(event);
    // Some listeners launch an async task without returning it.
    await new Promise(resolve => setImmediate(resolve));
  }

  querySelectorAll(selector) {
    const parts = selector.trim().split(/\s+/);
    const finds = [];
    const matches = (element, part) => {
      if (part.startsWith(".")) return element.className.split(/\s+/).includes(part.slice(1));
      if (part.startsWith("#")) return element.id === part.slice(1);
      const match = /^([\w-]*)(?::(checked))?(?:\[([\w-]+)(?:="([^"]*)")?\])?$/.exec(part);
      assert.ok(match && part, `Test DOM does not handle selector ${part}`);
      const [, tag, checked, attr, expected] = match;
      const actual = attr && element.getAttribute(attr);
      return (!tag || element.tagName === tag.toUpperCase()) && (!checked || element.checked)
        && (!attr || (actual !== null && (expected === undefined || actual === expected)));
    };
    const visit = current => {
      for (const child of current.children) {
        if (matches(child, parts.at(-1))) {
          let ancestor = child.parentElement;
          for (let i = parts.length - 2; i >= 0; i--) {
            while (ancestor && !matches(ancestor, parts[i])) ancestor = ancestor.parentElement;
            if (!ancestor) break;
            ancestor = ancestor.parentElement;
            if (i === 0) finds.push(child);
          }
          if (parts.length === 1) finds.push(child);
        }
        visit(child);
      }
    };
    visit(this);
    return finds;
  }

  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

function parseDocument() {
  const document = {
    createElement(tag) { return new Element(tag, this); },
    createTextNode(text) { const node = this.createElement("#text"); node.text = text; return node; },
  };
  const root = document.createElement("#document");
  const stack = [root];
  const voidTags = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr"]);
  const elements = [];
  for (const token of html.match(/<!--[\s\S]*?-->|<[^>]+>|[^<]+/g)) {
    if (token.startsWith("<!")) continue;
    const open = /^<([\w-]+)([\s\S]*?)>$/.exec(token);
    const close = /^<\/([\w-]+)>$/.exec(token);
    if (open) {
      const [, tag, attrs] = open;
      const element = document.createElement(tag);
      for (const match of attrs.matchAll(/([^\s=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s]+)))?/g)) {
        element.setAttribute(match[1], match[2] ?? match[3] ?? match[4] ?? "");
      }
      stack.at(-1).append(element);
      elements.push(element);
      if (!voidTags.has(tag)) stack.push(element);
    } else if (close) {
      assert.equal(stack.at(-1).tagName, close[1].toUpperCase(), `Unexpected closing ${close[1]}`);
      stack.pop();
    } else {
      stack.at(-1).append(document.createTextNode(token));
    }
  }
  assert.equal(stack.length, 1, "Unclosed HTML elements");
  assert.equal(new Set(elements.filter(el => el.id).map(el => el.id)).size,
    elements.filter(el => el.id).length, "HTML IDs must be unique");
  document.querySelectorAll = root.querySelectorAll.bind(root);
  document.querySelector = root.querySelector.bind(root);
  document.getElementById = id => document.querySelector(`#${id}`);
  return document;
}

async function dashboard({ mode = "disabled", payouts = false, ready = true, withDevice = true } = {}) {
  const document = parseDocument();
  const requests = [];
  let interval;
  const listeners = new Map();
  const location = {
    get hash() { return this.value || ""; },
    set hash(value) { this.value = value && !value.startsWith("#") ? `#${value}` : value; },
  };
  const window = {
    addEventListener: (name, fn) => listeners.set(name, fn),
    setInterval: fn => { interval = fn; },
    location,
  };
  const settings = {
    mode, network: { kind: "official" }, devices: {}, profile: null,
    global: { preset: "balanced", policy, tolerance: "0.01", payout: { quai: payouts, qi: payouts } },
  };
  const settingsResponse = {
    csrf, revision: 17, settings,
    choices: Object.fromEntries(Object.entries(policy).map(([k, v]) => [k, [v]])),
    presets: { balanced: policy,
      aggressive: { ...policy, threshold: "0.10", sustain_seconds: 60 },
      conservative: { ...policy, threshold: "1", sustain_seconds: 600 }
    }, firmware_profiles: [],
  };
  const data = {
    mode, devices: withDevice ? [{
      id: deviceId, name: "Test miner", identification: "identified", payout_asset: "QI",
      detection: "QI", configured_match: "QI", active_match: "QI", algorithm: "sha256",
      firmware: "25052801_14a19a2", switch_state: "production_apply_locked",
      managed: false, compatibility: { active_verified: ready, firmware_family: "Avalon stock",
        firmware_status: "simulated", write_simulated: true, automatic_apply_eligible: false },
    }] : [], stratum: { status: ready ? "ok" : "unavailable", connected: ready ? { sha256: 1 } : {} },
    provider: { kind: "official", capability: { status: ready ? "ready" : "unavailable" } },
    evaluation: ready ? { status: "available", preferred_asset: "QUAI",
      actionable: true, action: "HOLD", advantage_pct: "6", reason: "Fixture" } : { status: "stale" },
  };
  const fetch = async (route, options) => {
    const body = options.body ? JSON.parse(options.body) : undefined;
    requests.push({ route, method: options.method || "GET", body, token: options.headers?.["X-CSRF-Token"] });
    if (body !== undefined) assert.equal(options.headers["X-CSRF-Token"], csrf);
    let result;
    if (route === "/api/status") result = data;
    else if (route === "/api/settings" && !body) result = settingsResponse;
    else if (route === "/api/settings") {
      assert.equal(body.revision, settingsResponse.revision);
      if (body.patch.global?.payout?.quai === "wrong") {
        return { ok: false, status: 400, json: async () => ({ error: "Invalid QUAI payout address" }) };
      }
      settingsResponse.revision++;
      const { patch } = body;
      if (patch.mode) data.mode = settings.mode = patch.mode;
      if (patch.global) {
        const { payout, ...other } = patch.global;
        Object.assign(settings.global, other);
        if (payout) for (const [asset, value] of Object.entries(payout)) settings.global.payout[asset] = Boolean(value);
      }
      if (patch.device) {
        settings.devices[patch.device.id] = patch.device;
        const device = data.devices.find(item => item.id === patch.device.id);
        if (device) Object.assign(device, patch.device);
      }
      result = {};
    } else if (route === "/api/identify") result = { observations: [{ status: "identified" }] };
    else if (route === "/api/detect") result = { detection: "QI", configured_match: "QI", active_match: "unavailable" };
    else if (route === "/api/subnets") result = { status: "ok",
      subnets: [{ interface: "fixture", subnet: "192.168.20.0/24", requires_narrower_range: true }] };
    else if (route === "/api/discover") result = { observations: [] };
    else if (route === "/api/register") result = { observations: [{ device_id: deviceId }] };
    else throw new Error(`Unexpected mocked API request ${route}`);
    return { ok: true, json: async () => structuredClone(result) };
  };
  const context = vm.createContext({ document, window, console, fetch });
  vm.runInContext(source, context, { filename: "web/app.js" });
  await new Promise(resolve => setImmediate(resolve));
  const byId = id => document.getElementById(id);
  const page = async name => {
    const link = document.querySelector(`[href="#${name}"]`);
    assert.ok(link, `Page link missing: ${name}`);
    location.hash = link.href;
    listeners.get("hashchange")();
    assert.deepEqual(document.querySelectorAll("[data-page]").filter(panel => !panel.hidden).map(panel => panel.id), [name]);
    assert.equal(document.activeElement?.tagName, "H1");
  };
  const showStep = expected => {
    const visited = document.querySelectorAll("[data-setup-step]").filter(panel => !panel.hidden);
    assert.deepEqual(visited.map(panel => Number(panel.dataset.setupStep)), [expected]);
    const current = document.querySelectorAll(".setup-steps li").filter(item => item.getAttribute("aria-current") === "step");
    assert.equal(current.length, 1, "One wizard step must be announced as current");
  };
  return { document, byId, page, showStep, requests, settings, data, poll: async () => {
    interval();
    await new Promise(resolve => setImmediate(resolve));
  } };
}

test("Overview shows basic status and keeps controls in the requested pages", async () => {
  const app = await dashboard();
  assert.equal(app.document.querySelectorAll("main").length, 1);
  assert.equal(app.document.querySelector('[href="#main-content"]').textContent.trim(), "Skip to content");
  for (const id of ["summary-payout", "summary-profitability", "summary-connected", "summary-switching", "simple-miners"]) {
    assert.ok(app.byId(id), `Missing overview element ${id}`);
    assert.ok(app.byId(id).textContent.trim(), `Empty overview element ${id}`);
  }
  assert.match(app.byId("simple-miners").textContent, /Test miner/);
  assert.doesNotMatch(app.byId("overview").textContent, /25052801_14a19a2|production_apply_locked|Avalon stock/);
  assert.match(app.byId("advanced").textContent, /25052801_14a19a2/);
  assert.match(app.byId("simple-miners").textContent, /Automatic switchingNot available/);
  assert.match(app.byId("summary-payout").textContent, /QI/);
  assert.match(app.byId("summary-profitability").textContent, /QUAI/);
  assert.match(app.byId("summary-switching").textContent, /not available|locked|disabled/i);
  assert.equal(app.byId("summary-connected").textContent, "1");
  assert.deepEqual(app.document.querySelectorAll("[data-page]").map(panel => panel.id),
    ["overview", "setup", "settings", "advanced"]);
  for (const name of ["setup", "settings", "advanced", "overview"]) {
    await app.page(name);
    const link = app.document.querySelector(`[data-page-link="${name}"]`);
    if (link) assert.equal(link.getAttribute("aria-current"), "page");
  }
  assert.ok(app.requests.every(request => request.method === "GET"));
});

test("Setup validates wallets, exposes bounded device actions, then finishes in Shadow", async () => {
  const app = await dashboard();
  await app.page("setup");
  assert.deepEqual(app.document.querySelectorAll("[data-setup-step]").map(el => el.dataset.setupStep), ["0", "1", "2", "3"]);
  app.showStep(0);
  await app.byId("setup-payout-form").fire("submit");
  assert.match(app.byId("setup-message").textContent, /both payout addresses/i);
  app.showStep(0);
  assert.ok(app.requests.every(request => request.method === "GET"));
  const wallets = { quai: "0x0001" + "1".repeat(36), qi: "0x0081" + "2".repeat(36) };
  for (const [asset, address] of Object.entries(wallets)) {
    app.byId("setup-payout").querySelector(`[data-asset="${asset}"]`).value = address;
  }
  await app.byId("setup-payout-form").fire("submit");
  app.showStep(1);
  assert.equal(app.document.activeElement.tagName, "H2");
  const manual = app.document.querySelector('[data-find-method="manual"]');
  await manual.fire("click");
  assert.equal(manual.getAttribute("aria-pressed"), "true");
  assert.equal(app.byId("discovery-tools").parentElement, app.byId("setup-discovery-tools"));
  assert.equal(app.byId("register-form").hidden, false);
  const selection = app.byId("setup-devices").querySelector('input[type="checkbox"]');
  assert.equal(selection.checked, false);
  selection.checked = true;
  await selection.fire("change");
  assert.equal(app.byId("setup-devices").querySelector('input[type="checkbox"]').checked, true);
  await app.document.querySelectorAll('[data-setup-go="2"]').find(button => button.textContent.trim() === "Continue").fire("click");
  app.showStep(2);
  assert.equal(app.byId("discovery-tools").parentElement, app.byId("discovery"));
  await app.byId("setup-policy-form").fire("submit");
  app.showStep(3);
  await app.byId("setup-finish").fire("click");
  assert.equal(app.document.querySelector('[data-page-link="overview"]').getAttribute("aria-current"), "page");
  assert.deepEqual(app.requests.filter(request => request.method === "POST").map(({route, body, token}) =>
    [route, body, token]), [
      ["/api/settings", { revision: 17, patch: { global: { payout: wallets } } }, csrf],
      ["/api/settings", { revision: 18, patch: { device: { id: deviceId, managed: true } } }, csrf],
      ["/api/detect", { id: deviceId }, csrf],
      ["/api/settings", { revision: 19, patch: { mode: "shadow" } }, csrf],
    ]);
});

test("Suggested scans require approval and manual setup identifies the exact registered device", async () => {
  const app = await dashboard({ payouts: true });
  await app.page("setup");
  await app.byId("setup-payout-form").fire("submit");
  const automatic = app.document.querySelector('[data-find-method="automatic"]');
  await automatic.fire("click");
  const picker = app.byId("suggested-scan-range");
  assert.deepEqual(picker.options.map(option => option.value),
    ["", "192.168.20.0/26", "192.168.20.64/26", "192.168.20.128/26", "192.168.20.192/26"]);
  assert.equal(app.document.activeElement, picker);
  picker.value = "192.168.20.64/26";
  await picker.fire("change");
  const discover = app.byId("discover-form");
  const submit = discover.querySelector('button[type="submit"]');
  await discover.fire("submit");
  assert.ok(app.requests.every(request => request.method === "GET"));
  assert.equal(submit.disabled, true);
  app.byId("approved").checked = true;
  await app.byId("approved").fire("change");
  assert.equal(submit.disabled, false);
  await discover.fire("submit");
  assert.equal(app.byId("approved").checked, false);

  await app.document.querySelector('[data-find-method="manual"]').fire("click");
  assert.equal(app.document.activeElement, app.byId("register-address"));
  app.byId("register-address").value = "miner.local";
  await app.byId("register-address").fire("input");
  assert.equal(app.byId("hostname-ip-field").hidden, false);
  app.byId("register-management_ip").value = "192.168.20.75";
  await app.byId("register-form").fire("submit");
  assert.match(app.byId("discovery-message").textContent, /added and identified/i);
  assert.deepEqual(app.requests.filter(request => request.method === "POST").map(({route, body, token}) =>
    [route, body, token]), [
      ["/api/discover", { approved: true, ips: [], ranges: ["192.168.20.64/26"], adapters: ["dg1", "axeos", "avalon"], avalon_pools: false }, csrf],
      ["/api/register", { address: "miner.local", adapter: "auto", management_ip: "192.168.20.75" }, csrf],
      ["/api/identify", { id: deviceId }, csrf],
    ]);
});

test("Finishing existing setup preserves the selected monitoring mode", async () => {
  const app = await dashboard({ mode: "dry-run", payouts: true, withDevice: false });
  await app.page("setup");
  await app.byId("setup-payout-form").fire("submit");
  app.showStep(1);
  await app.document.querySelectorAll('[data-setup-go="2"]').find(button => button.textContent.trim() === "Continue").fire("click");
  await app.byId("setup-policy-form").fire("submit");
  app.showStep(3);
  await app.byId("setup-finish").fire("click");
  assert.equal(app.settings.mode, "dry-run");
  assert.ok(app.requests.every(request => request.method === "GET"));
});

test("Overview distinguishes configured payout from verified work and suppresses stale price preference", async () => {
  const app = await dashboard({ mode: "shadow", ready: false });
  assert.equal(app.byId("summary-payout").textContent, "Not verified yet");
  assert.equal(app.byId("summary-connected").textContent, "0");
  assert.equal(app.byId("summary-profitability").textContent, "Not determined");
  assert.match(app.byId("summary-profitability-note").textContent, /unable to retrieve/i);
  assert.equal(app.byId("summary-switching").textContent, "Monitoring");
  assert.match(app.byId("simple-miners").textContent, /QI.*Active payout unconfirmed/);
  app.data.evaluation = {
    status: "available", actionable: true, preferred_asset: "QUAI",
    prices: { qi_price_kind: "protocol_implied_price" },
  };
  await app.poll();
  assert.equal(app.byId("summary-profitability").textContent, "Not determined");
});

test("Wallet validation preserves the current step and explains a rejected address", async () => {
  const app = await dashboard();
  await app.page("setup");
  const editor = app.byId("setup-payout");
  editor.querySelector('[data-asset="quai"]').value = "wrong";
  editor.querySelector('[data-asset="qi"]').value = "0x0081" + "2".repeat(36);
  await app.byId("setup-payout-form").fire("submit");
  app.showStep(0);
  assert.equal(app.byId("setup-message").dataset.error, true);
  assert.match(app.byId("setup-message").textContent, /check the QUAI mining address/i);
  assert.equal(app.settings.global.payout.quai, false);
});

test("Preferences explain the presets and save custom values through the existing settings API", async () => {
  const app = await dashboard({ payouts: true });
  await app.page("setup");
  await app.byId("setup-payout-form").fire("submit");
  const next = app.document.querySelector('[data-setup-go="2"]');
  await next.fire("click");
  app.showStep(2);
  const picker = app.byId("setup-preset");
  for (const [preset, summary] of [["aggressive", /0\.10%.*1 minute/], ["conservative", /1%.*10 minutes/]]) {
    picker.value = preset;
    await picker.fire("change");
    assert.match(app.byId("setup-preset-policy").textContent, summary);
  }
  picker.value = "custom";
  await picker.fire("change");
  const custom = app.byId("setup-custom-policy");
  assert.equal(custom.hidden, false);
  custom.querySelector("input").value = "0.75";
  await app.byId("setup-policy-form").fire("submit");
  app.showStep(3);
  assert.deepEqual(app.requests.find(request => request.method === "POST").body.patch,
    { global: { preset: "custom", policy: { threshold: "0.75" } } });
  assert.equal(app.settings.global.preset, "custom");
});

test("Responsive styles retain small-screen layout and visible keyboard focus", () => {
  const css = fs.readFileSync(path.join(__dirname, "web/style.css"), "utf8");
  assert.match(css, /:focus-visible\s*\{[^}]*outline/);
  assert.match(css, /@media\s*\(max-width:\s*720px\)[\s\S]*?\.metrics,\s*\.summary-grid\s*\{[^}]*repeat\(2,/);
  assert.match(css, /@media\s*\(max-width:\s*720px\)[\s\S]*?\.miner-row\s*\{[^}]*repeat\(2,/);
  assert.match(html, /<meta name="viewport" content="width=device-width, initial-scale=1">/);
});
