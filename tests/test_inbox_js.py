import json
import shutil
import subprocess
from pathlib import Path

import pytest

INBOX_JS = Path(__file__).parents[1] / "src/steward/inbox/static/inbox.js"
NODE = shutil.which("node")
NODE_TIMEOUT = 30

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

HARNESS = r"""
const vm = require("node:vm");
const fs = require("node:fs");
const source = fs.readFileSync(process.argv[1], "utf8");

function load() {
  const page = { active: null, byId: {}, one: {}, all: {} };
  const listeners = {};
  const timers = [];
  const reloads = [];
  const phone = { matches: false, addEventListener() {} };
  const element = (extra = {}) => ({
    dataset: {},
    attributes: {},
    clicks: 0,
    setAttribute(name, value) { this.attributes[name] = value; },
    removeAttribute(name) { delete this.attributes[name]; },
    getAttribute(name) { return name in this.attributes ? this.attributes[name] : null; },
    matches() { return false; },
    closest() { return null; },
    click() { this.clicks += 1; },
    focus() { page.active = this; },
    scrollIntoView() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    ...extra,
  });
  const body = element();
  const document = {
    body,
    get activeElement() { return page.active || body; },
    addEventListener(type, listener) { listeners[type] = listener; },
    getElementById: (id) => page.byId[id] || null,
    querySelector: (selector) => page.one[selector] || null,
    querySelectorAll: (selector) => page.all[selector] || [],
  };
  const context = {
    document,
    window: { matchMedia: (query) => (query.includes("max-width") ? phone : { matches: false }) },
    navigator: { clipboard: { writeText: async () => {} } },
    htmx: { trigger: (target, name) => reloads.push([target.dataset.itemId, name]) },
    setTimeout: (run) => timers.push({ run, cancelled: false }) - 1,
    clearTimeout: (id) => { if (timers[id]) timers[id].cancelled = true; },
  };
  vm.createContext(context);
  vm.runInContext(source, context);
  const row = (id) => {
    const found = element({ dataset: { id, version: "v1" } });
    found.closest = (selector) => (selector.includes(".row") ? found : null);
    return found;
  };
  const open = row("A");
  const other = row("B");
  page.byId.item = element({ dataset: { itemId: "A", version: "v1", ready: "true" } });
  page.all["#list .row"] = [open, other];
  return { context, page, listeners, timers, reloads, phone, element, open, other };
}

function press(key, focus, modifiers = {}) {
  const run = load();
  const yes = run.element();
  const terminal = run.element();
  const snooze = run.element({ open: false, querySelector: () => run.element() });
  run.page.one['#item [data-key="y"]:not(:disabled)'] = yes;
  run.page.one['#item [data-key="o"]:not(:disabled)'] = terminal;
  run.page.one["#item details.snz"] = snooze;
  run.page.active = { open: run.open, other: run.other, none: null }[focus];
  run.listeners.keydown({
    key,
    target: run.page.active || run.context.document.body,
    repeat: false,
    isComposing: false,
    shiftKey: false,
    ctrlKey: false,
    altKey: false,
    metaKey: false,
    preventDefault() {},
    ...modifiers,
  });
  return { yes: yes.clicks, open: terminal.clicks, snooze: snooze.open };
}

async function copyTwice() {
  const run = load();
  const label = run.element({ textContent: "Copy Continue command" });
  const button = run.element({ dataset: { copy: "uv run steward continue A" }, querySelector: () => label });
  await run.context.copy(button);
  await run.context.copy(button);
  const during = label.textContent;
  for (const timer of run.timers) {
    if (!timer.cancelled) timer.run();
  }
  return { during, after: label.textContent };
}

function poll(run, event = "htmx:afterSwap") {
  run.listeners[event]({ detail: { target: { id: "list" } } });
  return run.reloads.length;
}

function stale(setup, event = "htmx:afterSwap") {
  const run = load();
  run.open.dataset.version = "v2";
  setup(run);
  poll(run, event);
  return run.reloads;
}

function heldThenFreed() {
  const run = load();
  run.open.dataset.version = "v2";
  const note = run.element({ value: "Shorter" });
  run.page.byId.note = note;
  const held = poll(run);
  note.value = "";
  return [held, poll(run)];
}

const held = (selector) => (run) => {
  run.page.one[selector] = run.element();
};

const unchanged = (run) => {
  run.open.dataset.version = "v1";
};

const phoneList = (run) => {
  run.phone.matches = true;
  run.context.document.body.dataset.view = "list";
};

const noteFocus = (run) => {
  run.page.byId.note = run.element({ value: "" });
  run.page.active = run.page.byId.note;
};

const noteText = (run) => {
  run.page.byId.note = run.element({ value: "x" });
};

const rowGone = (run) => {
  run.page.all["#list .row"] = [run.other];
};

const textEdited = (run) => {
  run.page.all["#item .ed textarea"] = [{ value: "b", defaultValue: "a" }];
};

async function pushRun({ agent = "Desktop", standalone = false, supported = true, permission = "default",
  subscribed = false, answer = "granted", tap = false } = {}) {
  const run = load();
  const posts = [];
  const keyLengths = [];
  const browserSubscription = {
    endpoint: "https://push.test/one",
    toJSON() { return { endpoint: this.endpoint }; },
    async unsubscribe() { posts.push("unsubscribed"); },
  };
  let current = subscribed ? browserSubscription : null;
  const pushManager = {
    async getSubscription() { return current; },
    async subscribe(options) {
      keyLengths.push(options.applicationServerKey.length);
      current = browserSubscription;
      return current;
    },
  };
  const text = run.element({ textContent: "" });
  let click = null;
  const button = run.element({
    hidden: true,
    textContent: "",
    addEventListener(type, listener) { click = listener; },
  });
  const box = run.element({
    hidden: true,
    dataset: { key: "B" + "A".repeat(86) },
    querySelector: (selector) => (selector === "button" ? button : text),
  });
  run.page.byId.push = box;
  const device = { userAgent: agent, standalone, platform: "Linux", maxTouchPoints: 0 };
  Object.assign(run.context.navigator, device);
  if (supported) {
    const notification = {
      permission,
      async requestPermission() { notification.permission = answer; return answer; },
    };
    run.context.navigator.serviceWorker = {
      register: async () => ({ pushManager }),
      ready: Promise.resolve({ pushManager }),
    };
    Object.assign(run.context.window, { PushManager() {}, Notification: notification });
    run.context.Notification = notification;
  }
  run.context.atob = (value) => Buffer.from(value, "base64").toString("binary");
  run.context.fetch = async (path, options) => {
    posts.push([path, JSON.parse(options.body)]);
    return { ok: true, status: 204 };
  };
  await run.context.setUpPush();
  if (tap) {
    posts.length = 0;
    await click();
  }
  return {
    state: box.dataset.state,
    text: text.textContent,
    button: button.hidden ? null : button.textContent,
    shown: !box.hidden,
    posts,
    keyLengths,
  };
}

const IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_2 like Mac OS X) AppleWebKit/605.1.15 Safari/604.1";

(async () => {
  console.log(JSON.stringify({
    push: {
      iphoneTab: await pushRun({ agent: IPHONE, supported: false }),
      iphoneApp: await pushRun({ agent: IPHONE, standalone: true }),
      unsupported: await pushRun({ supported: false }),
      denied: await pushRun({ permission: "denied" }),
      on: await pushRun({ permission: "granted", subscribed: true }),
      tapOn: await pushRun({ tap: true }),
      tapRefused: await pushRun({ tap: true, answer: "denied" }),
      tapOff: await pushRun({ permission: "granted", subscribed: true, tap: true }),
    },
    keys: {
      yesOnOpenRow: press("y", "open"),
      yesWithoutRowFocus: press("y", "none"),
      yesOnOtherRow: press("y", "other"),
      snoozeOnOpenRow: press("s", "open"),
      snoozeOnOtherRow: press("s", "other"),
      shiftYes: press("Y", "none", { shiftKey: true }),
      capsLockYes: press("Y", "none"),
      openOnOpenRow: press("o", "open"),
      openOnOtherRow: press("o", "other"),
    },
    copy: await copyTwice(),
    reload: {
      sameVersion: stale(unchanged),
      newerVersion: stale(() => {}),
      outOfBand: stale(() => {}, "htmx:oobAfterSwap"),
      phoneList: stale(phoneList),
      rowGone: stale(rowGone),
      noteText: stale(noteText),
      noteFocus: stale(noteFocus),
      snoozeOpen: stale(held("#item details.snz[open]")),
      editOpen: stale(held("#item .ed:not([hidden])")),
      lineRemoved: stale(held("#item .yact[data-line].excluded")),
      textEdited: stale(textEdited),
      heldThenFreed: heldThenFreed(),
    },
  }));
})();
"""


@pytest.fixture(scope="module")
def outcome() -> dict:
    """What inbox.js did in each scenario, run once in node against a stand-in page."""
    assert NODE is not None
    run = subprocess.run(
        [NODE, "-e", HARNESS, str(INBOX_JS)],
        capture_output=True,
        text=True,
        timeout=NODE_TIMEOUT,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def test_item_shortcuts_act_on_the_open_item(outcome: dict):
    keys = outcome["keys"]
    assert keys["yesOnOpenRow"]["yes"] == 1
    assert keys["yesWithoutRowFocus"]["yes"] == 1
    assert keys["snoozeOnOpenRow"]["snooze"] is True
    assert keys["capsLockYes"]["yes"] == 1
    assert keys["openOnOpenRow"]["open"] == 1


def test_item_shortcuts_do_nothing_while_another_row_has_focus(outcome: dict):
    keys = outcome["keys"]
    assert keys["yesOnOtherRow"]["yes"] == 0
    assert keys["snoozeOnOtherRow"]["snooze"] is False
    assert keys["openOnOtherRow"]["open"] == 0


def test_letter_shortcuts_ignore_shift(outcome: dict):
    assert outcome["keys"]["shiftYes"]["yes"] == 0


def test_copy_label_comes_back_after_a_second_click(outcome: dict):
    assert outcome["copy"] == {"during": "Copied to clipboard", "after": "Copy Continue command"}


def test_list_poll_reloads_a_stale_item(outcome: dict):
    reload = outcome["reload"]
    assert reload["newerVersion"] == [["A", "reload"]]
    assert reload["rowGone"] == [["A", "reload"]]
    assert reload["sameVersion"] == []
    assert reload["outOfBand"] == []
    assert reload["phoneList"] == []


def test_item_with_input_waits_for_a_later_poll(outcome: dict):
    reload = outcome["reload"]
    for held in ("noteText", "noteFocus", "snoozeOpen", "editOpen", "lineRemoved", "textEdited"):
        assert reload[held] == [], held
    assert reload["heldThenFreed"] == [0, 1]


def test_push_hint_on_an_iphone_outside_the_home_screen_app(outcome: dict):
    tab = outcome["push"]["iphoneTab"]
    assert tab["shown"] is True
    assert tab["state"] == "homescreen"
    assert "Add to Home Screen first" in tab["text"]
    assert tab["button"] is None
    assert outcome["push"]["iphoneApp"]["button"] == "Turn on notifications"


def test_push_states(outcome: dict):
    push = outcome["push"]
    assert (push["unsupported"]["state"], push["unsupported"]["button"]) == ("unsupported", None)
    assert (push["denied"]["state"], push["denied"]["button"]) == ("denied", None)
    assert (push["on"]["text"], push["on"]["button"]) == ("Notifications on", "Turn off")
    assert push["on"]["posts"] == [["/push/on", {"endpoint": "https://push.test/one"}]]


def test_push_turns_on_and_off_on_a_tap(outcome: dict):
    push = outcome["push"]
    assert push["tapOn"]["state"] == "on"
    assert push["tapOn"]["keyLengths"] == [65]
    assert push["tapOn"]["posts"] == [["/push/on", {"endpoint": "https://push.test/one"}]]
    assert push["tapRefused"]["state"] == "denied"
    assert push["tapRefused"]["posts"] == []
    assert push["tapOff"]["state"] == "off"
    assert push["tapOff"]["posts"] == [["/push/off", {"endpoint": "https://push.test/one"}], "unsubscribed"]
