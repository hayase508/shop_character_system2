const { test } = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const path = require("node:path");

function setup() {
  const sockets = [], timers = new Map(), browser = new EventTarget();
  let id = 0;
  class Socket extends EventTarget {
    static OPEN = 1;
    constructor(url) {
      super();
      this.url = url;
      this.sent = [];
      this.readyState = 0;
      sockets.push(this);
    }
    open() {
      this.readyState = 1;
      this.dispatchEvent(new Event("open"));
    }
    message(payload) {
      this.dispatchEvent(Object.assign(new Event("message"), { data: JSON.stringify(payload) }));
    }
    send(raw) { this.sent.push(JSON.parse(raw)); }
    close() { this.readyState = 3; } // No close event, as on a stalled network
  }
  const element = () => Object.assign(new EventTarget(), {
    dataset: {}, querySelectorAll: () => [], setAttribute() {}, append() {},
    replaceChildren() {}, querySelector: () => ({}), hidden: true,
  });
  const context = vm.createContext({
    WebSocket: Socket, location: { protocol: "https:", host: "localhost", pathname: "/standby/touch" },
    addEventListener: browser.addEventListener.bind(browser),
    setTimeout(fn, ms) { timers.set(++id, { fn, ms }); return id; },
    clearTimeout(key) { timers.delete(key); },
    document: Object.assign(new EventTarget(), {
      getElementById: element, documentElement: {}, querySelectorAll: () => [], createElement: element,
    }),
    localStorage: { getItem() {} }, console: { warn() {}, error() {} },
  });
  const run = code => vm.runInContext(code, context);
  const load = file => run(fs.readFileSync(path.join(__dirname, "../static", file), "utf8"));
  load("connection.js");
  function fire(ms) {
    const task = [...timers].find(([, v]) => v.ms === ms);
    assert.ok(task, "expected timeout " + ms);
    timers.delete(task[0]);
    task[1].fn();
  }
  return { run, load, context, sockets, fire, browser };
}

test("silent connection expires, reconnects once, and ignores stale messages", () => {
  const { run, sockets, fire, browser } = setup();
  run('const s = {}; let n = 0; kioskConnection(s,"/ws",{open(){},close(){},message(){n++}})');
  const first = sockets[0];
  first.open();
  first.message({ type: "state_changed" });
  fire(10000);
  assert.equal(first.sent[0].type, "ping");
  first.message({ type: "pong" });
  fire(10000);
  fire(8000);
  assert.equal(first.readyState, 3);
  browser.dispatchEvent(new Event("online"));
  browser.dispatchEvent(new Event("online"));
  first.message({ type: "state_changed" });
  first.dispatchEvent(new Event("close"));
  assert.equal(run("n"), 1);
  assert.equal(sockets.length, 2);
  assert.equal(run("s.socket"), sockets[1]);
  fire(10000); // second socket never opened
  fire(2000); // Second consecutive failure backs off from 1s to 2s
  assert.equal(sockets.length, 3);
});

test("touch reloads a failed catalog and never replays an uncertain POST", async () => {
  const { run, sockets, fire, context, load } = setup();
  const flush = () => new Promise(resolve => setImmediate(resolve));
  let loads = 0, posts = 0;
  context.fetch = async (_, options) => {
    if (options.method === "POST") { posts++; return { ok: true }; }
    return { ok: ++loads > 1, json: async () => ({ enabled: true, questions: [] }) };
  };
  load("touch.js");
  assert.equal(sockets[0].url, "wss://localhost/standby/ws");
  sockets[0].open();
  sockets[0].message({ type: "state_changed", state: "IDLE" });
  await flush();
  assert.equal(run("canSubmitTouchQuestion()"), false);
  fire(4000);
  await flush();
  assert.equal(run("canSubmitTouchQuestion()"), true);
  await run('submitQuestion({id:"set-meal"})');
  fire(12000);
  fire(1000);
  sockets[1].open();
  await flush();
  assert.equal(run("canSubmitTouchQuestion()"), false);
  sockets[1].message({ type: "state_changed", state: "SPEAKING" });
  assert.equal(run("canSubmitTouchQuestion()"), false);
  sockets[1].message({ type: "state_changed", state: "READY" });
  assert.equal(run("canSubmitTouchQuestion()"), true);
  assert.equal(posts, 1);
});
