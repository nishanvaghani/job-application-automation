// Injected on demand (chrome.scripting.executeScript, only when the user
// clicks "Fill this page" in the popup — activeTab-scoped, never runs
// unrequested). Scans the current FRAME for form fields, asks the local
// Autojob bot how to answer each one, fills them in the DOM, and STOPS —
// it never clicks Submit. Low-confidence (guessed) fields are visibly
// outlined so a quick review pass has a clear checklist.
//
// Injected with allFrames:true (see popup.js), so this runs independently in
// every frame of the tab — including iCIMS's common pattern of embedding the
// actual application form in an iframe. Each frame fills only its OWN fields
// and shows its OWN on-page result banner (rather than relying solely on the
// popup, which closes the instant you click into the page to review it).
//
// Beyond plain <input>/<textarea>/<select>, this also handles the custom
// ARIA widgets Workday (and similar React-driven ATSes) use instead of native
// form controls: a role="combobox"/aria-haspopup="listbox" trigger that opens
// a role="listbox" of role="option" items, and role="radiogroup" containers
// of role="radio" elements with no backing <input> at all. These are best-
// effort — every ATS's exact markup differs and this hasn't been tuned
// against a live Workday/iCIMS tenant, so expect to iterate after trying it
// for real.
(function () {
  if (window.__autojobContentLoaded) return; // re-injection guard (popup can be reopened)
  window.__autojobContentLoaded = true;

  const GUESS_OUTLINE = "3px solid #e2a33d";
  const GUESS_TITLE = "Autojob: this answer is a guess — please double-check it.";
  const MAX_LABEL_HOPS = 4;
  const MAX_LABEL_LEN = 300;
  const MAX_COMBOBOXES = 40;
  const MAX_ARIA_RADIOGROUPS = 40;
  const WIDGET_WAIT_MS = 1500;

  // ---------------------------------------------------------------- utilities
  function isVisible(el) {
    if (!el || !el.isConnected) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width === 0 && rect.height === 0) return false;
    const style = window.getComputedStyle(el);
    return style.display !== "none" && style.visibility !== "hidden" && !el.disabled;
  }

  function cleanText(s) {
    return (s || "").replace(/\s+/g, " ").trim();
  }

  function waitFor(check, timeoutMs) {
    return new Promise((resolve) => {
      const start = Date.now();
      (function poll() {
        let val;
        try { val = check(); } catch (err) { val = null; }
        if (val) { resolve(val); return; }
        if (Date.now() - start >= timeoutMs) { resolve(null); return; }
        setTimeout(poll, 100);
      })();
    });
  }

  // Workday-style: a sibling element explicitly marked as this field's label
  // via data-automation-id="...label..." — checked as an EXTRA fallback (real
  // <label>/aria-labelledby wiring, tried first in labelFor(), usually already
  // covers this, but not always).
  function nearbyDataAutomationLabel(el) {
    let node = el;
    for (let hop = 0; hop < 3 && node; hop++) {
      const container = node.parentElement;
      if (container) {
        for (const child of container.children) {
          const id = child.getAttribute && child.getAttribute("data-automation-id");
          if (id && /label/i.test(id)) {
            const txt = cleanText(child.innerText || "");
            if (txt) return txt;
          }
        }
      }
      node = container;
    }
    return "";
  }

  // Label resolution: label[for] -> closest <label> -> aria-label/labelledby ->
  // data-automation-id label -> placeholder -> nearest ancestor's legend ->
  // nearest preceding text/sibling. Generalizes the same fallback chain
  // apply.py's _label_for/radio-group climbing already uses for Greenhouse/
  // Ashby/Lever's differing markup.
  function labelFor(el) {
    if (el.id) {
      const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      const txt = lbl && cleanText(lbl.innerText);
      if (txt) return txt;
    }
    const closest = el.closest("label");
    if (closest) {
      const txt = cleanText(closest.innerText);
      if (txt) return txt;
    }
    const ariaLabel = cleanText(el.getAttribute("aria-label") || "");
    if (ariaLabel) return ariaLabel;
    const labelledBy = el.getAttribute("aria-labelledby");
    if (labelledBy) {
      const parts = labelledBy
        .split(/\s+/)
        .map((id) => cleanText(document.getElementById(id)?.innerText || ""))
        .filter(Boolean);
      if (parts.length) return parts.join(" ");
    }
    const autoLabel = nearbyDataAutomationLabel(el);
    if (autoLabel) return autoLabel;
    const placeholder = cleanText(el.placeholder || "");
    if (placeholder) return placeholder;
    const fieldset = el.closest("fieldset");
    if (fieldset) {
      const legend = fieldset.querySelector("legend");
      const txt = legend && cleanText(legend.innerText);
      if (txt) return txt;
    }
    // Nearest preceding text: walk up a few ancestors, checking previous
    // siblings at each level for short-ish visible text (a common
    // "<div>Question text</div><div><input></div>" wrapper shape).
    let node = el;
    for (let hop = 0; hop < MAX_LABEL_HOPS && node; hop++) {
      let sib = node.previousElementSibling;
      while (sib) {
        const txt = cleanText(sib.innerText || "");
        if (txt && txt.length < MAX_LABEL_LEN) return txt;
        sib = sib.previousElementSibling;
      }
      node = node.parentElement;
    }
    return "";
  }

  // For a radio/checkbox-style OPTION (as opposed to a text-input field), the
  // element's own visible text almost always IS its answer label (a
  // role="radio" div's textContent, or a native <input>'s associated
  // <label>) — try that before labelFor()'s generic ancestor-walk fallback,
  // which is tuned for finding a whole GROUP's question text and can climb
  // too far up the DOM and grab unrelated preceding content when called on
  // an individual option that has no label/aria-label of its own (native
  // radio inputs have no own text, so this still falls through to labelFor
  // for them exactly as before).
  function optionLabel(el) {
    return cleanText(el.innerText || el.textContent || "") || labelFor(el);
  }

  const INLINE_TAGS = new Set(["SPAN", "B", "STRONG", "I", "EM", "A", "SUP"]);

  function accessibleName(el) {
    const own = cleanText(el.getAttribute("aria-label") || "");
    if (own) return own;
    return cleanText((el.getAttribute("aria-labelledby") || "").split(/\s+/).filter(Boolean)
      .map((id) => document.getElementById(id)?.innerText || "").join(" "));
  }

  // The QUESTION a group of native radios/checkboxes answers. labelFor() on the
  // first input would return that option's own label ("Yes"), so look at the
  // group's accessible name, its legend, then the nearest text BEFORE the first
  // option. "" (leave the group for the user) if another field comes first.
  function groupQuestion(group) {
    const holder = group[0].closest('[role="radiogroup"], [role="group"]');
    if (holder && group.every((g) => holder.contains(g))) {
      const name = accessibleName(holder);
      if (name) return name;
    }
    const legend = group[0].closest("fieldset")?.querySelector("legend");
    const legendText = legend && cleanText(legend.innerText);
    if (legendText) return legendText;

    const lbl = group[0].closest("label") ||
      (group[0].id && document.querySelector(`label[for="${CSS.escape(group[0].id)}"]`));
    let node = group[0];
    if (lbl && (lbl.contains(node) || lbl.compareDocumentPosition(node) & Node.DOCUMENT_POSITION_FOLLOWING)) node = lbl;
    for (let hop = 0; hop < 6 && node && node !== document.body; hop++) {
      let text = "";
      for (let sib = node.previousSibling; sib; sib = sib.previousSibling) {
        const isText = sib.nodeType === Node.TEXT_NODE;
        if (!isText && sib.nodeType !== Node.ELEMENT_NODE) continue;
        if (!isText && !sib.getClientRects().length) continue; // not rendered
        if (!isText && (sib.matches("input, select, textarea") || sib.querySelector("input, select, textarea"))) {
          if (!text) return "";
          break;
        }
        const t = cleanText(isText ? sib.textContent : sib.innerText);
        const inline = isText || INLINE_TAGS.has(sib.tagName);
        if (text && !inline) break;
        if (t) text = cleanText(t + " " + text);
        if (text && !inline) break;
      }
      if (/[a-z]/i.test(text)) return text;
      node = node.parentElement;
    }
    return "";
  }

  function setNativeValue(el, value) {
    const proto = el.tagName === "TEXTAREA" ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
    if (setter) setter.call(el, value);
    else el.value = value;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }

  // Which option says `want`? Same rules as pick_option() in src/apply.py: an
  // exact match anywhere first, then whole words only ("Male" is not "Female",
  // "No" is not "Not sure"), and null rather than a guess when it's unclear.
  function bestOption(texts, want) {
    const norm = (s) => cleanText(s).toLowerCase();
    const w = norm(want);
    const opts = texts.map(norm);
    if (!w) return null;
    if (opts.includes(w)) return opts.indexOf(w);
    const at = (text, part) => { // -1, or where `part` stands in `text` as whole words
      if (!part) return -1;
      const m = new RegExp("(?<![\\p{L}\\p{N}_])" + part.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "(?![\\p{L}\\p{N}_+#])", "u").exec(text);
      return m ? m.index : -1;
    };
    const hits = (test) => opts.map((o, i) => (test(o) ? i : -1)).filter((i) => i >= 0);
    const opens = hits((o) => at(o, w) === 0);
    if (opens.length) return opens[0];
    const inside = hits((o) => at(o, w) > 0);
    if (inside.length) return inside.length === 1 ? inside[0] : null;
    const shorter = hits((o) => at(w, o) === 0); // answer "Yes, I am authorized", option "Yes"
    return shorter.length === 1 ? shorter[0] : null;
  }

  function setSelectValue(el, text) {
    const opts = Array.from(el.options);
    const i = bestOption(opts.map((o) => o.text), text);
    if (i === null) return false;
    el.value = opts[i].value;
    el.dispatchEvent(new Event("change", { bubbles: true }));
    return true;
  }

  function clickBestRadio(inputs, text) {
    const i = bestOption(inputs.map((inp) => optionLabel(inp)), text);
    if (i === null) return false;
    inputs[i].click();
    inputs[i].dispatchEvent(new Event("change", { bubbles: true }));
    return true;
  }

  async function clickBestAriaRadio(radios, text) {
    const i = bestOption(radios.map((r) => optionLabel(r)), text);
    if (i === null) return false;
    radios[i].click();
    radios[i].dispatchEvent(new Event("change", { bubbles: true }));
    await waitFor(() => radios[i].getAttribute("aria-checked") === "true", 300);
    return true;
  }

  // ---------------------------------------------------- custom ARIA dropdowns
  // Workday-style: a button/div (role="combobox" or aria-haspopup="listbox")
  // that, when clicked, opens a role="listbox" of role="option" items — no
  // native <select> involved. aria-expanded (near-universal on these widgets)
  // makes open/close idempotent so reading options doesn't leave two clicks
  // fighting a toggle.
  async function ensureOpen(trigger) {
    if (trigger.getAttribute("aria-expanded") !== "true") trigger.click();
    return waitFor(() => {
      const menu = document.querySelector('[role="listbox"]');
      return menu && menu.querySelectorAll('[role="option"]').length ? menu : null;
    }, WIDGET_WAIT_MS);
  }

  async function ensureClosed(trigger) {
    if (trigger.getAttribute("aria-expanded") === "true") {
      trigger.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
      await waitFor(() => trigger.getAttribute("aria-expanded") !== "true", 500);
    }
  }

  function comboLooksEmpty(trigger) {
    const txt = cleanText(trigger.innerText || trigger.textContent || "");
    if (!txt) return true;
    return /^(select one|select\.{0,3}|choose one|choose\.{0,3}|please select|--+)$/i.test(txt);
  }

  async function readComboboxOptions(trigger) {
    const menu = await ensureOpen(trigger);
    let options = [];
    if (menu) {
      options = Array.from(menu.querySelectorAll('[role="option"]')).map((o) => cleanText(o.innerText)).filter(Boolean);
    }
    await ensureClosed(trigger);
    return options;
  }

  async function clickComboboxOption(trigger, text) {
    const menu = await ensureOpen(trigger);
    if (!menu) return false;
    const opts = Array.from(menu.querySelectorAll('[role="option"]'));
    const i = bestOption(opts.map((o) => o.innerText), text);
    if (i === null) { await ensureClosed(trigger); return false; }
    opts[i].click();
    await waitFor(() => trigger.getAttribute("aria-expanded") !== "true", 500);
    return true;
  }

  // ------------------------------------------------------------- field scan
  // Returns [{ el|els, question, field_type, options, kind }]. kind drives
  // which apply* path fills it: "text" (input/textarea), "select" (native
  // <select>), "radiogroup" (native input[type=radio/checkbox]), "combobox"
  // (custom ARIA dropdown), "ariaradiogroup" (custom ARIA radio group).
  async function discoverFields() {
    const found = [];
    const seenNames = new Set();

    // Plain text / textarea / native select / native radio-checkbox groups.
    document.querySelectorAll("input, textarea, select").forEach((el) => {
      if (!isVisible(el)) return;
      const tag = el.tagName.toLowerCase();
      if (tag === "select") {
        if (el.value && cleanText(el.options[el.selectedIndex]?.text || "").toLowerCase() !== "select...") return; // already chosen
        const options = Array.from(el.options)
          .map((o) => cleanText(o.text))
          .filter((t) => t && !/^select\.*$/i.test(t));
        if (!options.length) return;
        found.push({ kind: "select", el, question: labelFor(el), field_type: "select", options });
        return;
      }
      if (tag === "textarea") {
        if (cleanText(el.value)) return; // don't clobber something the user already typed
        found.push({ kind: "text", el, question: labelFor(el), field_type: "textarea", options: null });
        return;
      }
      // input
      const type = (el.type || "text").toLowerCase();
      if (["radio", "checkbox"].includes(type)) {
        if (!el.name || seenNames.has(el.name)) return;
        seenNames.add(el.name);
        const group = Array.from(document.querySelectorAll(`input[name="${CSS.escape(el.name)}"]`)).filter(isVisible);
        if (group.length < 2) return; // a lone checkbox is out of scope for v1 — too easy to mis-click
        if (group.some((g) => g.checked)) return; // already answered
        const options = group.map((g) => optionLabel(g)).filter(Boolean);
        if (options.length < 2) return;
        found.push({ kind: "radiogroup", els: group, question: groupQuestion(group), field_type: "select", options });
        return;
      }
      if (["submit", "button", "hidden", "file", "image", "reset"].includes(type)) return;
      if (cleanText(el.value)) return; // don't clobber
      found.push({ kind: "text", el, question: labelFor(el), field_type: "text", options: null });
    });

    // Custom ARIA dropdowns (Workday-style react/custom-component selects) —
    // opened one at a time to read their options, so this loop is sequential
    // and adds real wall-clock time on option-heavy forms; acceptable given
    // the LLM calls in the batch request afterward already add latency.
    const comboTriggers = Array.from(
      document.querySelectorAll('[role="combobox"], [aria-haspopup="listbox"]')
    ).filter((el) => isVisible(el) && el.tagName.toLowerCase() !== "select");
    let comboCount = 0;
    for (const trigger of comboTriggers) {
      if (comboCount >= MAX_COMBOBOXES) break;
      if (!comboLooksEmpty(trigger)) continue; // already has a real value — don't clobber
      const question = labelFor(trigger);
      if (!question) continue;
      const options = await readComboboxOptions(trigger);
      if (options.length < 1) continue;
      comboCount++;
      found.push({ kind: "combobox", el: trigger, question, field_type: "select", options });
    }

    // Custom ARIA radio groups (role="radiogroup" > role="radio", no <input>).
    const radioGroupEls = Array.from(document.querySelectorAll('[role="radiogroup"]')).filter(isVisible);
    let ariaGroupCount = 0;
    for (const groupEl of radioGroupEls) {
      if (ariaGroupCount >= MAX_ARIA_RADIOGROUPS) break;
      const radios = Array.from(groupEl.querySelectorAll('[role="radio"]')).filter(isVisible);
      if (radios.length < 2) continue;
      if (radios.some((r) => r.getAttribute("aria-checked") === "true")) continue; // already answered
      const options = radios.map((r) => optionLabel(r)).filter(Boolean);
      if (options.length < 2) continue;
      ariaGroupCount++;
      found.push({ kind: "ariaradiogroup", els: radios, question: labelFor(groupEl), field_type: "select", options });
    }

    return found.filter((f) => f.question && f.question.length <= 500);
  }

  function discoverFileInputs() {
    return Array.from(document.querySelectorAll('input[type="file"]')).filter(isVisible);
  }

  function scoreFileInput(el, wantKind) {
    const blob = cleanText(
      [el.id, el.name, el.getAttribute("aria-label"), labelFor(el)].filter(Boolean).join(" ")
    ).toLowerCase();
    const resumeHit = /resume|cv\b/.test(blob);
    const coverHit = /cover|letter/.test(blob);
    if (wantKind === "resume") return resumeHit && !coverHit;
    return coverHit;
  }

  // ------------------------------------------------------------ fill orchestration
  async function fetchFile(kind) {
    return chrome.runtime.sendMessage({ type: "FETCH_FILE", kind });
  }

  async function attachFile(input, kind) {
    const res = await fetchFile(kind);
    if (!res || res.error) return false;
    try {
      const bytes = new Uint8Array(res.data);
      const file = new File([bytes], res.filename, { type: res.contentType });
      const dt = new DataTransfer();
      dt.items.add(file);
      input.files = dt.files;
      input.dispatchEvent(new Event("change", { bubbles: true }));
      return true;
    } catch (err) {
      return false;
    }
  }

  async function fillFileInputs() {
    let filled = 0;
    for (const input of discoverFileInputs()) {
      if (scoreFileInput(input, "resume")) {
        if (await attachFile(input, "resume")) filled++;
      } else if (scoreFileInput(input, "cover_letter")) {
        if (await attachFile(input, "cover_letter")) filled++;
      }
    }
    return filled;
  }

  async function applyAnswer(field, answer, confidence) {
    if (!answer) return false;
    let ok = false;
    if (field.kind === "select") {
      ok = setSelectValue(field.el, answer);
    } else if (field.kind === "radiogroup") {
      ok = clickBestRadio(field.els, answer);
    } else if (field.kind === "ariaradiogroup") {
      ok = await clickBestAriaRadio(field.els, answer);
    } else if (field.kind === "combobox") {
      ok = await clickComboboxOption(field.el, answer);
    } else {
      setNativeValue(field.el, answer);
      ok = true;
    }
    if (ok && confidence === "guess") {
      const targets = field.els || [field.el];
      targets.forEach((t) => {
        t.style.outline = GUESS_OUTLINE;
        t.title = GUESS_TITLE;
      });
    }
    return ok;
  }

  function showToast(result) {
    try {
      document.querySelectorAll("[data-autojob-toast]").forEach((n) => n.remove()); // one at a time per frame
      const box = document.createElement("div");
      box.setAttribute("data-autojob-toast", "1");
      box.style.cssText = "position:fixed;z-index:2147483647;bottom:16px;right:16px;max-width:280px;" +
        "background:#1f2937;color:#f9fafb;font:13px/1.4 -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;" +
        "padding:12px 14px;border-radius:10px;box-shadow:0 6px 20px rgba(0,0,0,.35);";
      const close = document.createElement("span");
      close.textContent = "✕";
      close.style.cssText = "float:right;cursor:pointer;opacity:.6;margin-left:8px;";
      close.addEventListener("click", () => box.remove());
      const text = document.createElement("div");
      if (result.error) {
        text.textContent = `Autojob: ${result.error}`;
      } else {
        const bits = [`Autojob filled ${result.filled}/${result.total} field(s)`];
        if (result.guessed) bits.push(`${result.guessed} guessed — check the outlined fields`);
        if (result.fileFilled) bits.push(`${result.fileFilled} file(s) attached`);
        bits.push("Review, then submit yourself.");
        text.textContent = bits.join(". ");
      }
      box.appendChild(close);
      box.appendChild(text);
      document.body.appendChild(box);
      setTimeout(() => box.remove(), 15000);
    } catch (err) {
      // the toast is a nicety — never let it break the fill result
    }
  }

  async function fillPage(company, jobTitle) {
    const fields = await discoverFields();
    const fileFilled = await fillFileInputs();
    if (!fields.length) {
      return { filled: 0, guessed: 0, fileFilled, total: 0 };
    }
    const payloadFields = fields.map((f) => ({
      question: f.question,
      field_type: f.field_type,
      options: f.options,
    }));
    const res = await chrome.runtime.sendMessage({
      type: "ANSWER_BATCH",
      company,
      jobTitle,
      fields: payloadFields,
    });
    if (!res || res.error) {
      return { error: (res && res.error) || "no response from local server" };
    }
    let filled = 0;
    let guessed = 0;
    for (let i = 0; i < fields.length; i++) {
      const r = res.results && res.results[i];
      if (!r) continue;
      if (await applyAnswer(fields[i], r.answer, r.confidence)) {
        filled++;
        if (r.confidence === "guess") guessed++;
      }
    }
    return { filled, guessed, fileFilled, total: fields.length };
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg.type === "FILL") {
      fillPage(msg.company || "", msg.jobTitle || "").then((result) => {
        if (result && (result.total > 0 || result.fileFilled > 0 || result.error)) {
          showToast(result);
        }
        sendResponse(result);
      });
      return true; // async
    }
    if (msg.type === "GUESS_CONTEXT") {
      sendResponse({
        title: document.title || "",
        ogSiteName: document.querySelector('meta[property="og:site_name"]')?.content || "",
        h1: cleanText(document.querySelector("h1")?.innerText || ""),
      });
    }
  });
})();
