"use strict";

// One connection per page. A silent TCP connection may never emit "close".
function kioskConnection(state, path, handlers) {
  const url = (location.protocol === "https:" ? "wss://" : "ws://") + location.host + path;
  let suspended = false;
  let delay = 1000;
  let timer;
  let awaitingPong = false;

  function later(callback, ms) {
    const id = setTimeout(callback, ms);
    id.unref?.(); // Node test harness
    return id;
  }

  function drop(socket) {
    if (!socket || state.socket !== socket) return;
    state.socket = null;
    clearTimeout(timer);
    awaitingPong = false;
    if (!suspended) {
      state.reconnectTimer = later(connect, delay);
      delay = Math.min(delay * 2, 15000);
    }
    try { socket.close(); } catch { /* Already disconnected */ }
    handlers.close();
  }

  function ping(socket) {
    if (socket !== state.socket || awaitingPong || socket.readyState !== WebSocket.OPEN) return;
    clearTimeout(timer);
    awaitingPong = true;
    timer = later(() => drop(socket), 8000);
    try { socket.send(JSON.stringify({ type: "ping" })); }
    catch { drop(socket); }
  }

  function connect() {
    clearTimeout(state.reconnectTimer);
    state.reconnectTimer = null;
    if (suspended || state.socket) return;
    const socket = new WebSocket(url);
    state.socket = socket;
    let receivedState = false;
    timer = later(() => drop(socket), 10000);
    socket.addEventListener("open", () => {
      if (socket !== state.socket) return;
      // Require the initial state snapshot before declaring recovery.
      handlers.open();
    });
    socket.addEventListener("message", event => {
      if (socket !== state.socket) return;
      let payload;
      try { payload = JSON.parse(event.data); }
      catch { return; }
      if (payload?.type === "state_changed") receivedState = true;
      if (receivedState && (payload?.type === "pong" || payload?.type === "state_changed")) {
        delay = 1000;
        clearTimeout(timer);
        awaitingPong = false;
        timer = later(() => ping(socket), 10000);
      }
      if (payload?.type !== "pong") handlers.message(payload);
    });
    socket.addEventListener("close", () => drop(socket));
    socket.addEventListener("error", () => drop(socket));
  }

  function wake() {
    if (!state.socket) connect();
    else ping(state.socket);
  }
  globalThis.addEventListener?.("offline", () => drop(state.socket));
  globalThis.addEventListener?.("online", wake);
  globalThis.addEventListener?.("pagehide", () => {
    suspended = true;
    clearTimeout(state.reconnectTimer);
    drop(state.socket);
  });
  globalThis.addEventListener?.("pageshow", event => {
    if (event.persisted) { suspended = false; wake(); }
  });
  document.addEventListener?.("visibilitychange", () => { if (!document.hidden) wake(); });
  connect();
  return { reset: () => drop(state.socket) };
}

function kioskTimeout() {
  return globalThis.AbortSignal?.timeout?.(10000);
}
