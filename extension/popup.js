const els = {
  company: document.getElementById("company"),
  jobTitle: document.getElementById("jobTitle"),
  status: document.getElementById("status"),
  fillBtn: document.getElementById("fillBtn"),
  port: document.getElementById("port"),
  token: document.getElementById("token"),
  saveSettings: document.getElementById("saveSettings"),
  result: document.getElementById("result"),
};

async function getActiveTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return tab;
}

async function loadSettings() {
  const { port, token } = await chrome.storage.local.get({ port: 8000, token: "" });
  els.port.value = port;
  els.token.value = token;
}

async function refreshPing() {
  els.status.textContent = "checking…";
  els.status.className = "";
  const res = await chrome.runtime.sendMessage({ type: "PING" });
  if (res && res.ok) {
    els.status.textContent = "✓ connected to the Autojob dashboard";
    els.status.className = "ok";
  } else {
    els.status.textContent = "✗ not connected — start the dashboard and check the port/token in Settings";
    els.status.className = "err";
  }
}

async function guessFromPage() {
  const tab = await getActiveTab();
  if (!tab || !tab.id) return;
  try {
    const [{ result }] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: () => ({
        title: document.title || "",
        ogSiteName: document.querySelector('meta[property="og:site_name"]')?.content || "",
        h1: (document.querySelector("h1")?.innerText || "").trim(),
      }),
    });
    if (result) {
      els.company.value = result.ogSiteName || "";
      els.jobTitle.value = result.h1 || result.title || "";
    }
  } catch (err) {
    // Restricted page (chrome://, the Chrome Web Store, a PDF viewer, etc.) —
    // executeScript can't run there. Leave the fields blank; harmless.
  }
}

els.saveSettings.addEventListener("click", async () => {
  const port = parseInt(els.port.value, 10) || 8000;
  const token = els.token.value.trim();
  await chrome.storage.local.set({ port, token });
  refreshPing();
});

els.fillBtn.addEventListener("click", async () => {
  const tab = await getActiveTab();
  if (!tab || !tab.id) return;
  els.result.style.display = "none";
  els.fillBtn.disabled = true;
  els.fillBtn.textContent = "Filling…";
  try {
    // allFrames: true — some ATSes (iCIMS especially) embed the actual
    // application form in an iframe, not the top-level page. Each frame runs
    // its own independent copy of content.js and shows its own on-page
    // result banner (the popup closes the instant you click into the form to
    // review it, so that banner — not this text — is the authoritative
    // per-frame result when a page has embedded forms).
    await chrome.scripting.executeScript({ target: { tabId: tab.id, allFrames: true }, files: ["content.js"] });
    const res = await chrome.tabs.sendMessage(tab.id, {
      type: "FILL",
      company: els.company.value.trim(),
      jobTitle: els.jobTitle.value.trim(),
    });
    els.result.style.display = "block";
    if (!res) {
      els.result.textContent = "No response — try again, or check the on-page banner if this site uses an embedded application form.";
    } else if (res.error) {
      els.result.textContent = `Error: ${res.error}`;
    } else if (res.total === 0 && res.fileFilled === 0) {
      els.result.textContent = "No fillable fields found in this frame — check the on-page banner if the form is in an embedded iframe (iCIMS, some Workday setups).";
    } else {
      const bits = [`Filled ${res.filled}/${res.total} field(s)`];
      if (res.guessed) bits.push(`${res.guessed} guessed — check the outlined fields`);
      if (res.fileFilled) bits.push(`${res.fileFilled} file(s) attached`);
      els.result.textContent = bits.join(". ") + ". Review, then submit yourself. Multi-step forms (Workday, iCIMS): click Fill again on each page.";
    }
  } catch (err) {
    els.result.style.display = "block";
    els.result.textContent = `Error: ${err.message || err}`;
  } finally {
    els.fillBtn.disabled = false;
    els.fillBtn.textContent = "Fill this page";
  }
});

loadSettings().then(refreshPing);
guessFromPage();
