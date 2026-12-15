const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync("advisor_web/app.js", "utf8");
const prefs = {payout: "QUAI", threshold: "7.5", duration: 900, interval: 60, notifications: false};
const initial = {
  network: {status: "live", reason: "Verified"}, sample: null, history: [], growth: null,
  preferences: prefs, decision: {status: "INSUFFICIENT DATA", reason: "No independent value"},
  valuation: {label: "Profitability not determined"}, csrf: "test-token"
};

async function mockDashboard() {
  const nodes = new Map();
  const requests = [];
  const alerts = [];
  const storage = new Map();
  const button = {};
  let payload = initial;
  let permissionRequests = 0;
  const get = id => {
    if (!nodes.has(id)) {
      nodes.set(id, {
        dataset: {}, events: {}, querySelector: () => button,
        addEventListener(event, callback) { this.events[event] = callback; }
      });
    }
    return nodes.get(id);
  };
  function Notification(title, options) { alerts.push({title, ...options}); }
  Notification.permission = "default";
  Notification.requestPermission = async () => {
    permissionRequests++;
    return Notification.permission = "granted";
  };
  const context = vm.createContext({
    document: {getElementById: get},
    window: {addEventListener() {}, Notification},
    localStorage: {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value)},
    Notification,
    setInterval() {},
    AbortController, setTimeout, clearTimeout,
    async fetch(url, options) {
      requests.push({url, options});
      if (options.method === "POST") {
        payload = {...payload, preferences: JSON.parse(options.body)};
      }
      return {ok: true, json: async () => payload};
    }
  });
  vm.runInContext(script, context);
  const idle = () => new Promise(resolve => setImmediate(resolve));
  await idle();
  return {get, requests, alerts, Notification, idle,
          permissionRequests: () => permissionRequests,
          render: data => {
            context.data = data;
            vm.runInContext("render(data)", context);
          }};
}

test("renders missing valuation and preserves unsaved preferences on refresh", async () => {
  const {get, render} = await mockDashboard();
  assert.equal(get("decision").textContent, "INSUFFICIENT DATA");
  assert.equal(get("valuation").textContent, "Profitability not determined");
  assert.equal(get("selectedPayout").value, "QUAI");
  get("selectedPayout").value = "QI";
  get("preferences").events.input();
  render(initial);
  assert.equal(get("selectedPayout").value, "QI");
});

test("saves validated preferences with CSRF and prompts for notifications after opt-in", async () => {
  const {get, requests, idle, permissionRequests} = await mockDashboard();
  get("selectedPayout").value = "QI";
  get("threshold").value = "4";
  get("duration").valueAsNumber = 120;
  get("interval").valueAsNumber = 30;
  get("notifications").checked = true;
  await get("preferences").events.submit({preventDefault() {}});
  await idle();
  const post = requests.find(entry => entry.options.method === "POST");
  assert.equal(post.url, "/api/preferences");
  assert.equal(post.options.headers["X-CSRF-Token"], "test-token");
  assert.deepEqual(JSON.parse(post.options.body),
    {payout: "QI", threshold: "4", duration: 120, interval: 30, notifications: true});
  assert.equal(permissionRequests(), 1);
  assert.equal(get("payout").textContent, "QI");
});

test("notifies only for opted-in switching episodes and deduplicates repeated observations", async () => {
  const {render, alerts, Notification} = await mockDashboard();
  const decision = {status: "CONSIDER SWITCHING", reason: "Sustained advantage",
                    candidate: "QI", notification_id: "episode-a"};
  const enabled = {...prefs, notifications: true};
  render({...initial, decision, preferences: enabled});
  assert.equal(alerts.length, 0);
  Notification.permission = "granted";
  render({...initial, decision});
  assert.equal(alerts.length, 0);
  render({...initial, preferences: enabled, decision: {...decision, status: "INSUFFICIENT DATA"}});
  assert.equal(alerts.length, 0);
  render({...initial, decision, preferences: enabled});
  render({...initial, decision, preferences: enabled});
  assert.equal(alerts.length, 1);
  render({...initial, preferences: enabled, decision: {...decision, notification_id: "episode-b"}});
  assert.equal(alerts.length, 2);
});

test("shows wrapped spot separately from protocol value without issuing a market alert", async () => {
  const {get, render, alerts, Notification} = await mockDashboard();
  Notification.permission = "granted";
  render({...initial, preferences: {...prefs, notifications: true}, market_data: {
    quality: "degraded", reason: "Redemption evidence missing",
    market: {rate: "133", source: "GeckoTerminal", traded_at: 1795352400, liquidity: "55000"},
    gross: null, protocol: {rate: "113", ratio: "1"}, observations: []
  }});
  assert.match(get("marketValue").textContent, /133 WQUAI per WQI/);
  assert.match(get("marketProtocol").textContent, /113 QUAI per native QI/);
  assert.equal(get("marketReason").textContent, "Redemption evidence missing");
  assert.equal(alerts.length, 0);
});
