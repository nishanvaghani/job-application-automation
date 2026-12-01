// Relays requests to the local Autojob dashboard's /api/ext/* routes. This is
// the ONLY place in the extension that talks to 127.0.0.1 — content scripts
// run in the page's origin and would otherwise be subject to that page's CSP
// (which can block connecting to localhost); the background service worker
// has its own host_permissions for http://127.0.0.1/* and isn't subject to
// the page's CSP at all.

const DEFAULT_SETTINGS = { port: 8000, token: "" };

async function getSettings() {
  const settings = await chrome.storage.local.get(DEFAULT_SETTINGS);
  return {
    port: settings.port || DEFAULT_SETTINGS.port,
    token: settings.token || "",
  };
}

async function apiFetch(path, opts = {}) {
  const { port, token } = await getSettings();
  const url = `http://127.0.0.1:${port}${path}`;
  const headers = Object.assign({ "X-Ext-Token": token }, opts.headers || {});
  return fetch(url, Object.assign({}, opts, { headers }));
}

async function handlePing() {
  try {
    const res = await apiFetch("/api/ext/ping");
    const data = await res.json().catch(() => ({ ok: false }));
    return { ok: res.ok && data.ok === true };
  } catch (err) {
    return { ok: false, error: String(err) };
  }
}

async function handleAnswerBatch(msg) {
  const res = await apiFetch("/api/ext/answer_batch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      company: msg.company || "",
      job_title: msg.jobTitle || "",
      fields: msg.fields || [],
    }),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    return { error: body.error || `server returned ${res.status}` };
  }
  return res.json();
}

async function handleFetchFile(msg) {
  const path = msg.kind === "cover_letter" ? "/api/ext/cover_letter" : "/api/ext/resume";
  const res = await apiFetch(path);
  if (!res.ok) {
    return { error: res.status === 404 ? "not configured" : `server returned ${res.status}` };
  }
  const filename = res.headers.get("X-Filename") || (msg.kind === "cover_letter" ? "cover_letter" : "resume");
  const contentType = res.headers.get("Content-Type") || "application/octet-stream";
  const buf = await res.arrayBuffer();
  // Plain number array (not the raw ArrayBuffer) — keeps this message JSON-safe
  // across every Chrome version's runtime.sendMessage implementation instead of
  // relying on structured-clone support for binary types.
  return { filename, contentType, data: Array.from(new Uint8Array(buf)) };
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  (async () => {
    try {
      if (msg.type === "PING") {
        sendResponse(await handlePing());
      } else if (msg.type === "ANSWER_BATCH") {
        sendResponse(await handleAnswerBatch(msg));
      } else if (msg.type === "FETCH_FILE") {
        sendResponse(await handleFetchFile(msg));
      } else {
        sendResponse({ error: `unknown message type: ${msg.type}` });
      }
    } catch (err) {
      sendResponse({ error: String(err && err.message ? err.message : err) });
    }
  })();
  return true; // keep the message channel open for the async sendResponse above
});
