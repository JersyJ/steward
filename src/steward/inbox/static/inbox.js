"use strict";

const COPIED_FOR_MS = 3000;
const FOLD_LINES = 12;
const SEEN_KEY = "steward-seen-investigations";
const SEEN_LIMIT = 200;
const PHONE = window.matchMedia("(max-width: 899px)");
const WIDE = window.matchMedia("(min-width: 1400px)");
const ITEM_KEYS = ["y", "i", "e", "c", "o"];
const OPEN_ITEM_KEYS = ["y", "i", "e", "s", "c", "o"];
const LETTER = /^[a-z]$/i;
const RELOAD_EVENT = "reload";
const HOLDS_INPUT = ["#item details.snz[open]", "#item .ed:not([hidden])", "#item .yact[data-line].excluded"];
const NOTE_MAX_HEIGHT = 172;
const VIEW_MARGIN = 12;
const KEYBOARD_SETTLE_MS = 80;
const FIELDS = "#note, .ed textarea";
const copyTimers = new Map();

let openPanel = null;
let openDrafts = { item: "", shown: [] };
let focusedRow = null;
let noticeScroll = 0;

function rows() {
  return [...document.querySelectorAll("#list .row")];
}

function currentItem() {
  const item = document.getElementById("item");
  return item ? item.dataset.itemId || "" : "";
}

function showsList() {
  return !PHONE.matches || document.body.dataset.view !== "item";
}

function showsItem() {
  return !PHONE.matches || document.body.dataset.view === "item";
}

function markSelected() {
  const id = showsItem() ? currentItem() : "";
  for (const row of rows()) {
    if (id && row.dataset.id === id) {
      row.setAttribute("aria-current", "true");
    } else {
      row.removeAttribute("aria-current");
    }
  }
}

function seenKeys() {
  try {
    const keys = JSON.parse(localStorage.getItem(SEEN_KEY) || "[]");
    return Array.isArray(keys) ? keys : [];
  } catch {
    return [];
  }
}

function markSeen(key) {
  const keys = seenKeys().filter((seen) => seen !== key);
  keys.push(key);
  try {
    localStorage.setItem(SEEN_KEY, JSON.stringify(keys.slice(-SEEN_LIMIT)));
  } catch {
    /* Private browsing may refuse storage; the mark then shows again next time. */
  }
}

function showNew(item) {
  const marks = item.querySelectorAll(".newtag[data-seen]");
  if (!marks.length) {
    return;
  }
  const key = marks[0].dataset.seen;
  if (seenKeys().includes(key)) {
    for (const mark of marks) {
      mark.hidden = true;
    }
  } else if (WIDE.matches) {
    markSeen(key);
  }
}

function fold(item) {
  for (const body of item.querySelectorAll(".dbody")) {
    if (body.closest("[hidden]")) {
      continue;
    }
    const button = body.closest(".yact").querySelector(".fold");
    body.classList.remove("folded");
    const lineHeight = parseFloat(getComputedStyle(body).lineHeight);
    const long = PHONE.matches && body.scrollHeight > lineHeight * (FOLD_LINES + 1);
    button.hidden = !long;
    setFold(button, body, long && !shownDraft(item, body));
  }
}

function draftIndex(body) {
  return [...document.querySelectorAll("#item .dbody")].indexOf(body);
}

function shownDraft(item, body) {
  return openDrafts.item === item.dataset.itemId && openDrafts.shown.includes(draftIndex(body));
}

function setFold(button, body, folded) {
  body.classList.toggle("folded", folded);
  button.setAttribute("aria-expanded", String(!folded));
  button.querySelector("span").textContent = folded ? "Show all" : "Show less";
}

function toggleFold(button) {
  const body = button.closest(".yact").querySelector(".dbody");
  const expanded = button.getAttribute("aria-expanded") !== "true";
  setFold(button, body, !expanded);
  const item = currentItem();
  const index = draftIndex(body);
  const shown = openDrafts.item === item ? openDrafts.shown.filter((other) => other !== index) : [];
  openDrafts = { item, shown: expanded ? [...shown, index] : shown };
}

function setTab(tab, open) {
  tab.setAttribute("aria-selected", String(open));
  const panel = document.getElementById(tab.getAttribute("aria-controls"));
  if (panel) {
    panel.hidden = !open;
  }
}

function tabsOf(tab) {
  return [...tab.closest('[role="tablist"]').querySelectorAll('[role="tab"]')];
}

function toggleTab(tab) {
  const open = tab.getAttribute("aria-selected") !== "true";
  for (const other of tabsOf(tab)) {
    setTab(other, false);
    other.tabIndex = other === tab ? 0 : -1;
  }
  setTab(tab, open);
  openPanel = open ? { item: currentItem(), tab: tab.id } : null;
  const mark = tab.querySelector(".newtag[data-seen]");
  if (open && mark) {
    markSeen(mark.dataset.seen);
    mark.hidden = true;
  }
}

function moveTab(tab, key) {
  const tabs = tabsOf(tab);
  const index = tabs.indexOf(tab);
  const next = {
    ArrowRight: (index + 1) % tabs.length,
    ArrowLeft: (index - 1 + tabs.length) % tabs.length,
    Home: 0,
    End: tabs.length - 1,
  }[key];
  for (const other of tabs) {
    other.tabIndex = -1;
  }
  tabs[next].tabIndex = 0;
  tabs[next].focus();
}

function planLines() {
  return [...document.querySelectorAll("#item .yact[data-line]")];
}

function editing(line) {
  const editor = line.querySelector(".ed");
  return Boolean(editor && !editor.hidden);
}

function whyYesIsOff(lines, kept) {
  if (lines.some((line) => !line.classList.contains("excluded") && editing(line))) {
    return "Save or cancel your edit first.";
  }
  if (!kept.length) {
    return "Every line is excluded. Check a line to include it, or tell the steward what to do.";
  }
  const empty = kept.find((line) => {
    const text = line.querySelector('textarea[name="text"]');
    return text && !text.value.trim();
  });
  return empty ? `Write the text for ${empty.dataset.what}, or exclude that line.` : "";
}

function updateYes() {
  const yes = document.querySelector('#yes-form button[value="yes"]');
  const lines = planLines();
  if (!yes || !lines.length) {
    return;
  }
  const kept = lines.filter((line) => !line.classList.contains("excluded"));
  const why = whyYesIsOff(lines, kept);
  yes.disabled = Boolean(why);
  const label = kept.length === 1 ? kept[0].dataset.yes : kept.length ? `Yes, do all ${kept.length}` : "Yes";
  yes.querySelector(".label").textContent = label;
  const line = document.getElementById("why");
  if (line) {
    line.hidden = !why;
    line.querySelector("span").textContent = why;
  }
}

function startEdit(line) {
  const editor = line.querySelector(".ed");
  const text = editor.querySelector("textarea");
  text.dataset.before = text.value;
  editor.hidden = false;
  line.querySelector(".draft").hidden = true;
  line.querySelector(".dtools").hidden = true;
  text.focus();
  updateYes();
}

function finishEdit(line, keep) {
  const editor = line.querySelector(".ed");
  const text = editor.querySelector("textarea");
  if (!keep) {
    text.value = text.dataset.before;
  }
  const edited = text.value !== text.defaultValue;
  const draft = line.querySelector(".draft");
  const mine = draft.querySelector(".dmine");
  for (const original of draft.querySelectorAll(".dbody, .nodraft")) {
    original.hidden = edited;
  }
  mine.textContent = text.value;
  mine.hidden = !edited;
  draft.classList.toggle("mine-d", edited);
  line.querySelector(".mine").hidden = !edited;
  editor.hidden = true;
  draft.hidden = false;
  line.querySelector(".dtools").hidden = false;
  line.querySelector("[data-edit]").focus();
  updateYes();
}

function toggleKeep(checkbox) {
  const line = checkbox.closest(".yact");
  const kept = checkbox.checked;
  if (!kept && editing(line)) {
    finishEdit(line, false);
  }
  line.classList.toggle("excluded", !kept);
  for (const field of line.querySelectorAll("[form]")) {
    field.disabled = !kept;
  }
  updateYes();
}

function keepInView() {
  const active = document.activeElement;
  if (!active || !active.matches || !active.matches(FIELDS)) {
    return;
  }
  const box = active.id === "note" ? active.closest(".fieldrow") : active.closest(".ed");
  const visible = window.visualViewport;
  const top = visible ? visible.offsetTop : 0;
  const bottom = visible ? visible.offsetTop + visible.height : window.innerHeight;
  let shift = 0;
  const rect = box.getBoundingClientRect();
  if (rect.bottom > bottom - VIEW_MARGIN) {
    shift = rect.bottom - bottom + VIEW_MARGIN;
  }
  const fieldTop = active.getBoundingClientRect().top;
  if (fieldTop - shift < top + VIEW_MARGIN) {
    shift = fieldTop - top - VIEW_MARGIN;
  }
  if (Math.abs(shift) < 2) {
    return;
  }
  if (PHONE.matches) {
    window.scrollBy(0, shift);
  } else {
    document.querySelector(".pane").scrollTop += shift;
  }
}

function noteChanged(note) {
  note.style.height = "auto";
  note.style.height = `${Math.min(note.scrollHeight + 2, NOTE_MAX_HEIGHT)}px`;
  const filled = Boolean(note.value.trim());
  note.form.querySelector('button[value="instruct"]').disabled = !filled;
  const hint = document.getElementById("note-hint");
  if (hint) {
    hint.hidden = !filled;
  }
  keepInView();
}

function focusNote(text) {
  const note = document.getElementById("note");
  if (!note) {
    return;
  }
  if (text !== undefined) {
    note.value = text;
    noteChanged(note);
  }
  note.focus();
  const gap = note.value.indexOf("…");
  if (text !== undefined && gap >= 0) {
    note.setSelectionRange(gap, gap + 1);
  } else {
    note.setSelectionRange(note.value.length, note.value.length);
  }
}

function leaveNote() {
  const target = document.querySelector('#yes-form button[value="yes"]:not(:disabled)') || document.querySelector("#item .pre.own");
  if (target) {
    target.focus();
  }
}

function fieldKeys(event) {
  const target = event.target;
  if (event.isComposing || !target.matches || !target.matches(FIELDS)) {
    return false;
  }
  if (target.id === "note") {
    if (event.key === "Enter" && !event.shiftKey && !event.ctrlKey && !event.altKey && !event.metaKey) {
      event.preventDefault();
      if (target.value.trim()) {
        target.form.querySelector('button[value="instruct"]').click();
      }
    } else if (event.key === "Escape") {
      event.preventDefault();
      leaveNote();
    }
    return true;
  }
  const line = target.closest(".yact");
  if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
    event.preventDefault();
    finishEdit(line, true);
  } else if (event.key === "Escape") {
    event.preventDefault();
    finishEdit(line, false);
  }
  return true;
}

function prepareItem() {
  const item = document.getElementById("item");
  if (!item || item.dataset.ready) {
    return;
  }
  item.dataset.ready = "true";
  const note = document.getElementById("note");
  if (note) {
    noteChanged(note);
  }
  updateYes();
  fold(item);
  showNew(item);
  if (openPanel && openPanel.item === item.dataset.itemId) {
    const tab = document.getElementById(openPanel.tab);
    if (tab) {
      setTab(tab, true);
    }
  }
}

function swapsList(event) {
  return Boolean(event.detail && event.detail.target && event.detail.target.id === "list");
}

function afterSwap(event) {
  prepareItem();
  markSelected();
  const notes = swapsList(event) ? document.querySelector("#list .nlist") : null;
  if (notes) {
    notes.scrollTop = noticeScroll;
  }
  if (!swapsList(event) || focusedRow === null) {
    return;
  }
  if (!document.activeElement || document.activeElement === document.body) {
    const row = rows().find((candidate) => candidate.dataset.id === focusedRow);
    if (row) {
      row.focus({ preventScroll: true });
    }
  }
  focusedRow = null;
}

function holdsInput() {
  const note = document.getElementById("note");
  if (note && (note.value || document.activeElement === note)) {
    return true;
  }
  if (HOLDS_INPUT.some((selector) => document.querySelector(selector))) {
    return true;
  }
  return [...document.querySelectorAll("#item .ed textarea")].some((text) => text.value !== text.defaultValue);
}

function reloadStaleItem() {
  const item = document.getElementById("item");
  if (!item || !item.dataset.version || !showsItem() || holdsInput()) {
    return;
  }
  const row = rows().find((candidate) => candidate.dataset.id === item.dataset.itemId);
  if (!row || row.dataset.version !== item.dataset.version) {
    htmx.trigger(item, RELOAD_EVENT);
  }
}

function focusOnOtherRow() {
  const active = document.activeElement;
  const row = active && active.closest ? active.closest("#list .row") : null;
  return Boolean(row && row.dataset.id !== currentItem());
}

function rememberFocus(event) {
  if (!swapsList(event)) {
    return;
  }
  const active = document.activeElement;
  const row = active && active.closest ? active.closest("#list .row") : null;
  focusedRow = row ? row.dataset.id : null;
  const notes = document.querySelector("#list .nlist");
  noticeScroll = notes ? notes.scrollTop : 0;
}

function moveRow(step) {
  const all = rows();
  if (!all.length) {
    return;
  }
  const active = document.activeElement && document.activeElement.closest && document.activeElement.closest(".row");
  let index = all.indexOf(active);
  if (index < 0) {
    index = all.findIndex((row) => row.getAttribute("aria-current") === "true");
  }
  const next = index < 0 ? (step > 0 ? 0 : all.length - 1) : Math.min(all.length - 1, Math.max(0, index + step));
  all[next].focus();
  all[next].scrollIntoView({ block: "nearest" });
}

async function copy(button) {
  try {
    await navigator.clipboard.writeText(button.dataset.copy);
  } catch {
    window.prompt("Copy this command:", button.dataset.copy);
    return;
  }
  const label = button.querySelector(".label") || button;
  if (!copyTimers.has(button)) {
    label.dataset.original = label.textContent;
  }
  clearTimeout(copyTimers.get(button));
  label.textContent = "Copied to clipboard";
  copyTimers.set(
    button,
    setTimeout(() => {
      label.textContent = label.dataset.original;
      copyTimers.delete(button);
    }, COPIED_FOR_MS),
  );
}

function closeMenus(except) {
  for (const menu of document.querySelectorAll("details.snz[open]")) {
    if (menu !== except) {
      menu.open = false;
    }
  }
}

document.addEventListener("click", (event) => {
  const copyButton = event.target.closest("button[data-copy]");
  if (copyButton) {
    copy(copyButton);
    return;
  }
  const tab = event.target.closest('[role="tab"]');
  if (tab) {
    toggleTab(tab);
    return;
  }
  const foldButton = event.target.closest(".fold");
  if (foldButton) {
    toggleFold(foldButton);
    return;
  }
  closeMenus(event.target.closest("details.snz"));
  const button = event.target.closest("#item button");
  if (!button) {
    return;
  }
  const line = button.closest(".yact");
  if (button.matches("[data-edit]")) {
    startEdit(line);
  } else if (button.matches("[data-save]")) {
    finishEdit(line, true);
  } else if (button.matches("[data-cancel]")) {
    finishEdit(line, false);
  } else if (button.matches("[data-preset]")) {
    focusNote(button.dataset.preset);
  } else if (button.matches(".pre.own")) {
    focusNote();
  }
});

document.addEventListener("change", (event) => {
  if (event.target.matches("[data-keep]")) {
    toggleKeep(event.target);
  }
});

document.addEventListener("input", (event) => {
  if (event.target.id === "note") {
    noteChanged(event.target);
  } else if (event.target.matches(".ed textarea")) {
    keepInView();
  }
});

document.addEventListener("focusin", (event) => {
  if (event.target.matches && event.target.matches(FIELDS)) {
    setTimeout(keepInView, KEYBOARD_SETTLE_MS);
  }
});

document.addEventListener("keydown", (event) => {
  if (fieldKeys(event) || event.repeat || event.ctrlKey || event.metaKey || event.altKey) {
    return;
  }
  const target = event.target;
  if (target.closest && target.closest("input, textarea, select, [contenteditable]:not([contenteditable='false'])")) {
    return;
  }
  if (target.getAttribute && target.getAttribute("role") === "tab" && ["ArrowRight", "ArrowLeft", "Home", "End"].includes(event.key)) {
    event.preventDefault();
    moveTab(target, event.key);
    return;
  }
  const menu = document.querySelector("#item details.snz[open]");
  if (menu && /^[1-9]$/.test(event.key)) {
    const choice = menu.querySelectorAll('button[name="span"]')[Number(event.key) - 1];
    if (choice) {
      event.preventDefault();
      choice.click();
    }
    return;
  }
  if (event.shiftKey && LETTER.test(event.key)) {
    return;
  }
  const key = event.key.toLowerCase();
  if (key === "escape") {
    if (menu) {
      event.preventDefault();
      menu.open = false;
      menu.querySelector("summary").focus();
    } else if (PHONE.matches && document.body.dataset.view === "item") {
      event.preventDefault();
      document.querySelector(".back").click();
    }
    return;
  }
  if ((key === "j" || key === "k") && showsList()) {
    event.preventDefault();
    moveRow(key === "j" ? 1 : -1);
    return;
  }
  if (!showsItem() || (OPEN_ITEM_KEYS.includes(key) && focusOnOtherRow())) {
    return;
  }
  if (key === "a" && document.getElementById("note")) {
    event.preventDefault();
    focusNote();
    return;
  }
  if (key === "s") {
    const snooze = document.querySelector("#item details.snz");
    if (snooze) {
      event.preventDefault();
      snooze.open = true;
      snooze.querySelector('button[name="span"]').focus();
    }
    return;
  }
  if (ITEM_KEYS.includes(key)) {
    const button = document.querySelector(`#item [data-key="${key}"]:not(:disabled)`);
    if (button) {
      event.preventDefault();
      button.click();
    }
  }
});

document.addEventListener("htmx:beforeSwap", rememberFocus);
document.addEventListener("htmx:oobBeforeSwap", rememberFocus);
document.addEventListener("htmx:afterSwap", (event) => {
  if (event.detail.target && event.detail.target.id === "detail") {
    document.body.dataset.view = "item";
    if (PHONE.matches) {
      window.scrollTo(0, 0);
    }
  }
  afterSwap(event);
  if (swapsList(event)) {
    reloadStaleItem();
  }
});
document.addEventListener("htmx:oobAfterSwap", afterSwap);
document.addEventListener("DOMContentLoaded", afterSwap);
if (window.visualViewport) {
  window.visualViewport.addEventListener("resize", keepInView);
}
PHONE.addEventListener("change", () => {
  const item = document.getElementById("item");
  if (item) {
    fold(item);
  }
});

const PUSH_WORKER = "/sw.js";
const PUSH_TEXT = {
  on: "Notifications on",
  off: "Notifications off",
  denied: "Notifications are blocked in the browser settings",
  unsupported: "Notifications are not supported in this browser",
  homescreen: "Notifications: Add to Home Screen first, then open Steward from there",
  failed: "Notifications could not be changed",
};
const PUSH_BUTTON = { on: "Turn off", off: "Turn on notifications", failed: "Try again" };
let pushWorker = null;

function showPush(box, state) {
  const button = box.querySelector("button");
  box.dataset.state = state;
  box.querySelector(".push-state").textContent = PUSH_TEXT[state];
  button.textContent = PUSH_BUTTON[state] || "";
  button.hidden = !(state in PUSH_BUTTON);
  button.disabled = false;
  box.hidden = false;
}

function appleOutsideApp() {
  const apple = /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const standalone = navigator.standalone === true || window.matchMedia("(display-mode: standalone)").matches;
  return apple && !standalone;
}

function pushSupported() {
  return "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
}

function serverKey(text) {
  const base64 = text.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (text.length % 4)) % 4);
  return Uint8Array.from(atob(base64), (char) => char.charCodeAt(0));
}

async function postPush(path, body) {
  const response = await fetch(path, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    throw new Error(`${path} answered ${response.status}`);
  }
}

async function subscription() {
  const registration = await pushWorker;
  return registration.pushManager.getSubscription();
}

async function turnPushOn(box) {
  const permission = await Notification.requestPermission();
  if (permission !== "granted") {
    return permission === "denied" ? "denied" : "off";
  }
  await pushWorker;
  const registration = await navigator.serviceWorker.ready;
  const current = (await registration.pushManager.getSubscription())
    || (await registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: serverKey(box.dataset.key) }));
  await postPush("/push/on", current.toJSON());
  return "on";
}

async function turnPushOff() {
  const current = await subscription();
  if (current) {
    await postPush("/push/off", { endpoint: current.endpoint });
    await current.unsubscribe();
  }
  return "off";
}

async function togglePush(box) {
  box.querySelector("button").disabled = true;
  try {
    showPush(box, box.dataset.state === "on" ? await turnPushOff() : await turnPushOn(box));
  } catch {
    showPush(box, "failed");
  }
}

async function setUpPush() {
  const box = document.getElementById("push");
  if (!box) {
    return;
  }
  if (appleOutsideApp()) {
    showPush(box, "homescreen");
    return;
  }
  if (!pushSupported()) {
    showPush(box, "unsupported");
    return;
  }
  box.querySelector("button").addEventListener("click", () => togglePush(box));
  try {
    pushWorker = navigator.serviceWorker.register(PUSH_WORKER);
    const current = Notification.permission === "granted" ? await subscription() : null;
    showPush(box, Notification.permission === "denied" ? "denied" : current ? "on" : "off");
    if (current) {
      /* Sent again on every load, so the inbox has it back after it dropped or lost it. */
      postPush("/push/on", current.toJSON()).catch(() => {});
    }
  } catch {
    showPush(box, "failed");
  }
}

setUpPush();
