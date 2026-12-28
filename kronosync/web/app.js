"use strict";

const $ = (id) => document.getElementById(id);
const shown = (node, visible) => { node.hidden = !visible; };
const label = (id, value) => { $(id).textContent = value; };
const element = (tag, content, style) => {
  const node = document.createElement(tag);
  if (content !== undefined) node.textContent = content;
  if (style) node.className = style;
  return node;
};

function duration(minutes) {
  if (minutes < 60) return minutes + "m";
  return Math.floor(minutes / 60).toLocaleString() + "h " + String(minutes % 60).padStart(2, "0") + "m";
}

let state, selected, toastTimer, fetching;
let tab = "shared";
let page = "games";
let settingsDirty = false;
let inventoryKey = "";
let first = true;

async function api(path, body) {
  const response = await fetch("/api/" + path, body === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  });
  if (response.status === 204) return {};
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "Kronosync couldn’t complete that action.");
  return data;
}

function toast(message, error = false) {
  const output = $("toast");
  output.textContent = message;
  output.classList.toggle("error", error);
  shown(output, true);
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => shown(output, false), error ? 8500 : 3800);
}

async function refresh() {
  if (fetching) return fetching;
  fetching = (async () => {
    try {
      state = await api("state");
      if (first && state.demo) {
        selected = "Vodka";
        document.querySelector('[name="mode"][value="add"]').checked = true;
      }
      first = false;
      render();
    } catch (error) {
      $("service-status").replaceChildren(element("i"), document.createTextNode("Service unavailable"));
      $("service-status").classList.add("offline");
      label("notice", error.message);
      shown($("notice"), true);
    } finally {
      fetching = null;
    }
  })();
  return fetching;
}

async function action(route, body, message) {
  try {
    const result = await api(route, body);
    if (result.rows) {
      state = result;
      render();
    } else await refresh();
    if (message) toast(message);
    return result;
  } catch (error) {
    toast(error.message, true);
    await refresh();
    return null;
  }
}

function setPage(next) {
  page = next;
  shown($("page-games"), next === "games");
  shown($("page-settings"), next === "settings");
  for (const name of ["games", "settings"]) {
    const button = $("nav-" + name);
    button.classList.toggle("selected", name === next);
    if (name === next) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  if (!state) return;
  if (next === "settings") {
    settingsDirty = false;
    inventoryKey = "";
    renderSettings();
  } else {
    renderGames();
  }
}

function changeTab(next) {
  tab = next;
  for (const name of ["shared", "all"]) {
    $("tab-" + name).classList.toggle("selected", name === next);
    $("tab-" + name).setAttribute("aria-pressed", String(name === next));
  }
  if (state) renderGames();
}

function chooseGame(name) {
  if (selected !== name) {
    selected = name;
    document.querySelector('[name="mode"][value="highest"]').checked = true;
    const row = state.rows.find((item) => item.name === name);
    $("hours").value = Math.floor(row.highest / 60);
    $("minutes").value = row.highest % 60;
  }
  renderGames();
}

function renderGames() {
  const search = $("search").value.trim().toLocaleLowerCase();
  const rows = state.rows.filter((row) => (tab === "all" || row.shared)
    && row.name.toLocaleLowerCase().includes(search));
  const key = JSON.stringify([state.devices.map((device) => [device.id, device.name]),
    rows.map((row) => row.preview), selected]);
  if ($("game-list").dataset.key !== key) {
    const header = element("tr");
    header.append(element("th", "Shortcut"));
    for (const device of state.devices) header.append(element("th", device.name));
    $("game-head").replaceChildren(header);
    const activeName = document.activeElement?.classList.contains("game-button")
      ? document.activeElement.textContent : undefined;
    let focus;
    $("game-list").replaceChildren(...rows.map((row) => {
      const tr = element("tr");
      tr.classList.toggle("active", selected === row.name);
      const cell = element("td");
      const button = element("button", row.name, "game-button");
      button.type = "button";
      button.title = "Calibrate " + row.name;
      button.setAttribute("aria-expanded", String(selected === row.name));
      button.setAttribute("aria-controls", "calibration");
      button.onclick = () => chooseGame(row.name);
      if (activeName === row.name) focus = button;
      cell.append(button);
      tr.append(cell);
      for (const device of state.devices) {
        const game = row.devices[device.id];
        if (row.ambiguous.includes(device.id)) tr.append(element("td", "Duplicate", "duplicate"));
        else tr.append(element("td", game ? duration(game.minutes) : "—", game ? "" : "missing"));
      }
      return tr;
    }));
    if (focus) focus.focus({preventScroll: true});
    $("game-list").dataset.key = key;
  }
  label("filter-line", tab === "shared" ? "On 2+ devices · Played on at least one" : "All scanned non-Steam shortcuts");
  label("empty", search ? "No shortcuts match your search." :
    tab === "shared" ? "No shared games with playtime yet." : "No non-Steam shortcuts found.");
  shown($("empty"), rows.length === 0);
  renderCalibration();
}

function mode() {
  return document.querySelector('[name="mode"]:checked').value;
}

function renderCalibration() {
  const row = state?.rows.find((item) => item.name === selected);
  shown($("calibration"), Boolean(row));
  if (!row) return;
  label("calibration-name", row.name);
  const unavailable = row.sum === null;
  $("add-mode").disabled = unavailable;
  $("add-label").classList.toggle("disabled", unavailable);
  $("add-label").title = unavailable ? "Only independent totals can be added." : "";
  if (unavailable && mode() === "add")
    document.querySelector('[name="mode"][value="highest"]').checked = true;
  const method = mode();
  shown($("exact-fields"), method === "exact");
  const exact = Number($("hours").value) * 60 + Number($("minutes").value);
  const total = method === "add" ? row.sum : method === "exact" ? exact : row.highest;
  const valid = Number.isInteger(total) && total >= 0 && total <= 2147483647
    && (method !== "exact" || ($("hours").checkValidity() && $("minutes").checkValidity()));
  const count = Object.keys(row.devices).length;
  const devices = count + (count === 1 ? " device" : " devices");
  label("calibration-total", valid ? duration(total) : "—");
  label("calibration-target", row.ambiguous.length ? "Rename duplicate shortcuts to calibrate." :
    "New total on " + devices);
  label("apply", "Apply to " + devices);
  $("apply").disabled = !valid || Boolean(row.ambiguous.length) || count === 0;
}

function renderSettings() {
  const key = JSON.stringify([state.settings, state.profiles, state.start_at_login]);
  if (inventoryKey !== key && !settingsDirty) {
    $("device-name").value = state.settings.name;
    const placeholder = element("option", "Auto-select a single profile");
    placeholder.value = "";
    $("profile").replaceChildren(placeholder, ...state.profiles.map((profile) => {
      const option = element("option", profile.label);
      option.value = profile.id;
      return option;
    }));
    $("profile").value = state.settings.profile;
    $("auto-sync").checked = state.settings.auto_sync;
    $("discover").checked = state.settings.discover;
    $("start-at-login").checked = state.start_at_login;
    inventoryKey = key;
  }
  label("profile-path", state.profiles.find((profile) => profile.id === $("profile").value)?.path || "");
  const deviceKey = JSON.stringify(state.devices);
  if ($("devices").dataset.key !== deviceKey) {
    $("devices").replaceChildren(...state.devices.map((device) => {
      const row = element("li");
      const info = element("div");
      info.append(element("strong", device.name), element("span",
        device.local ? "This device" : device.online ? "Online" :
          device.direct ? "Last known · directly paired" : "Last known · via paired device", "subtle"));
      row.append(info);
      if (!device.local) {
        const forget = element("button", "Forget", "outline");
        forget.onclick = () => {
          if (confirm("Forget " + device.name + " on this machine?"))
            action("forget", {id: device.id}, "Device removed.");
        };
        row.append(forget);
      }
      return row;
    }));
    $("devices").dataset.key = deviceKey;
  }
  const known = new Set(state.devices.map((device) => device.id));
  const nearby = state.discoveries.filter((device) => !known.has(device.id));
  label("nearby", nearby.length ? "Nearby: " + nearby.map((device) => device.name).join(", ") : "");
}

function renderSetup() {
  const rows = state.rows.filter((row) => row.shared && !row.ambiguous.length);
  $("setup-add").disabled = !state.setup.add_count;
  if ($("setup-add").disabled)
    document.querySelector('[name="setup-mode"][value="highest"]').checked = true;
  const method = document.querySelector('[name="setup-mode"]:checked').value;
  $("setup-list").replaceChildren(...rows.map((row) => {
    const li = element("li");
    li.append(element("strong", row.name), element("span",
      duration(method === "add" && row.sum !== null ? row.sum : row.highest)));
    return li;
  }));
  if (!rows.length) $("setup-list").append(element("li", "Pair a device with shared games to preview totals."));
  $("setup-submit").disabled = !rows.length || state.started;
}

function render() {
  const online = state.devices.filter((device) => device.online).length;
  label("device-count", online + (online === 1 ? " device online" : " devices online"));
  $("service-status").replaceChildren(element("i"), document.createTextNode(
    state.settings.auto_sync ? "Service running" : "Automatic sync paused"));
  $("service-status").classList.remove("offline");
  shown($("initial"), !state.started && !state.demo);
  label("initial-label", state.setup.count ? "Choose the starting totals for your shared games."
    : "Pair your devices to set up playtime sync.");
  label("setup-open", state.setup.count ? "Initial setup" : "Pair device");
  shown($("notice"), Boolean(state.notice));
  label("notice", state.notice);
  label("backup-status", state.backup ? "JSON backup saved" : "Backups");
  const count = Object.keys(state.pending).length;
  label("pending-status", count ? (state.steam_open ? "Waiting for Steam to exit · " : "Queued · ") +
    count + (count === 1 ? " game" : " games") : "");
  if (page === "games") renderGames();
  else renderSettings();
  if ($("setup-dialog").open) renderSetup();
}

async function backups() {
  $("backup-dialog").showModal();
  try {
    const {backups: items} = await api("backups");
    $("backup-list").replaceChildren();
    if (!items.length) $("backup-list").append(element("li", "No snapshots yet."));
    for (const item of items) {
      const row = element("li");
      const description = element("div");
      description.append(element("strong", new Date(item.time * 1000).toLocaleString()),
        element("span", item.reason, "subtle"));
      const actions = element("div", undefined, "inline");
      const download = element("a", "JSON");
      download.href = "/api/backup?name=" + encodeURIComponent(item.name);
      const restore = element("button", "Restore", "outline");
      restore.onclick = async () => {
        if (confirm("Restore the previous totals to matching shortcuts on your devices?")) {
          const result = await action("restore", {name: item.name}, "Restore queued.");
          if (result) $("backup-dialog").close();
        }
      };
      actions.append(download, restore);
      row.append(description, actions);
      $("backup-list").append(row);
    }
  } catch (error) {
    $("backup-list").replaceChildren(element("li", error.message));
  }
}

$("nav-games").onclick = () => setPage("games");
$("nav-settings").onclick = () => setPage("settings");
$("tab-shared").onclick = () => changeTab("shared");
$("tab-all").onclick = () => changeTab("all");
$("search").oninput = () => { if (state) renderGames(); };
$("sync-now").onclick = async () => {
  $("sync-now").disabled = true;
  await action("sync", {}, "Checked Steam and requested a LAN sync.");
  $("sync-now").disabled = false;
};
$("close-calibration").onclick = () => { selected = undefined; renderGames(); };

for (const control of document.querySelectorAll('[name="mode"], #hours, #minutes'))
  control.addEventListener("input", renderCalibration);

$("apply").onclick = async () => {
  const row = state.rows.find((item) => item.name === selected);
  if (!row) return;
  const minutes = Number($("hours").value) * 60 + Number($("minutes").value);
  $("apply").disabled = true;
  await action("calibrate", {name: row.name, mode: mode(), minutes, preview: row.preview},
    "Playtime calibration saved.");
  renderCalibration();
};

$("pair-open").onclick = () => $("pair-dialog").showModal();
$("setup-open").onclick = () => {
  if (!state.setup.count) return $("pair-dialog").showModal();
  renderSetup();
  $("setup-dialog").showModal();
};
for (const control of document.querySelectorAll('[name="setup-mode"]'))
  control.addEventListener("change", renderSetup);
$("setup-submit").onclick = async () => {
  const method = document.querySelector('[name="setup-mode"]:checked').value;
  $("setup-submit").disabled = true;
  const result = await action("start", {mode: method, preview: state.setup.preview}, "Background sync is set up.");
  if (result) $("setup-dialog").close();
};
for (const button of document.querySelectorAll(".close-dialog"))
  button.onclick = () => button.closest("dialog").close();

$("invite").onclick = async () => {
  const data = await action("invite", {});
  if (!data) return;
  $("invite-code").value = data.invite;
  shown($("invite-code"), true);
  shown($("copy-invite"), true);
  toast("Invite valid for five minutes.");
};
$("copy-invite").onclick = async () => {
  try {
    await navigator.clipboard.writeText($("invite-code").value);
    toast("Invite copied.");
  } catch {
    $("invite-code").select();
  }
};
$("join-form").onsubmit = async (event) => {
  event.preventDefault();
  const submit = event.currentTarget.querySelector("button");
  submit.disabled = true;
  const data = await action("join", {code: $("join-code").value.trim(), address: $("join-address").value.trim()});
  submit.disabled = false;
  if (data) {
    toast("Paired with " + data.name + ".");
    $("join-code").value = "";
    $("pair-dialog").close();
  }
};
$("settings-form").oninput = () => { settingsDirty = true; };
$("profile").onchange = () => renderSettings();
$("settings-form").onsubmit = async (event) => {
  event.preventDefault();
  const result = await action("settings", {
    name: $("device-name").value, profile: $("profile").value,
    auto_sync: $("auto-sync").checked, discover: $("discover").checked,
    start_at_login: $("start-at-login").checked,
  }, "Settings saved.");
  if (result) {
    settingsDirty = false;
    renderSettings();
  }
};
$("open-backups").onclick = backups;
$("open-backups-settings").onclick = backups;

(async () => {
  const ticket = new URLSearchParams(location.hash.slice(1)).get("launch");
  if (ticket) {
    history.replaceState(null, "", location.pathname);
    try {
      await api("session", {ticket});
    } catch (error) {
      toast(error.message, true);
    }
  }
  await refresh();
  setInterval(refresh, 4500);
})();
