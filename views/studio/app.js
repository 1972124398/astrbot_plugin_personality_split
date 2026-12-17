const bridge = window.AstrBotPluginView;
const form = document.querySelector("#settings");
const fields = document.querySelector("#fields");
const save = document.querySelector("#save");
const refresh = document.querySelector("#refresh");
const notice = document.querySelector("#notice");
const guestList = document.querySelector("#guests");
const guestTemplate = document.querySelector("#guest-template");
const targetList = document.querySelector("#targets");
const originInput = document.querySelector("#origin");
const interop = form.elements.interop_enabled;

let targets = [];
let guests = [];
let dirty = false;
let writing = false;
let loaded = false;

function notify(message, error = false) {
  notice.hidden = !message;
  notice.textContent = message;
  notice.classList.toggle("error", error);
}

function updateButtons() {
  save.disabled = !loaded || !dirty || writing;
  fields.disabled = !loaded || writing;
  interop.disabled = !loaded || writing;
}

function changed() {
  dirty = true;
  updateButtons();
}

function button(label, action) {
  const element = document.createElement("button");
  element.type = "button";
  element.textContent = label;
  element.addEventListener("click", action);
  return element;
}

function showTargets() {
  const items = targets.map((origin) => {
    const item = document.createElement("li");
    item.append(origin, button("×", () => {
      targets = targets.filter((value) => value !== origin);
      changed();
      showTargets();
      showGuests();
    }));
    item.lastChild.setAttribute("aria-label", "移除 " + origin);
    return item;
  });
  targetList.replaceChildren(...items);
}

function addTarget(value) {
  const origin = value.trim();
  if (!origin) return;
  if (!/^[^:]+:(FriendMessage|GroupMessage):.+$/.test(origin)) {
    notify("请从目标会话用 /sid 复制完整的 UMO。", true);
    return;
  }
  if (!targets.includes(origin)) {
    targets.push(origin);
    changed();
    notify("已加入列表，保存后生效。");
    showTargets();
    showGuests();
  }
  if (originInput.value.trim() === origin) originInput.value = "";
}

function showGuests() {
  document.querySelector("#count").textContent = guests.length;
  guestList.setAttribute("aria-busy", "false");
  if (!guests.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "这会儿没有分身在场。在群聊或私聊发 /人格分裂，邀请一位搭档。";
    guestList.replaceChildren(empty);
    return;
  }
  guestList.replaceChildren(...guests.map((guest) => {
    const row = guestTemplate.content.cloneNode(true);
    const name = guest.name;
    row.querySelector(".avatar").textContent = Array.from(name)[0] || "人";
    row.querySelector(".guest-name").textContent = name;
    const portrait = row.querySelector(".guest-portrait");
    portrait.textContent = guest.portrait || "";
    portrait.hidden = !guest.portrait;
    row.querySelector(".guest-session").textContent = guest.origin;
    const time = row.querySelector(".guest-time");
    time.dataset.expiresAt = guest.expiresAt;
    updateTime(time);
    const add = row.querySelector(".add-guest");
    add.hidden = targets.includes(guest.origin);
    add.disabled = writing;
    add.addEventListener("click", () => addTarget(guest.origin));
    const dismiss = row.querySelector(".dismiss");
    dismiss.setAttribute("aria-label", "送别 " + name);
    dismiss.addEventListener("click", async () => {
      dismiss.disabled = true;
      try {
        await bridge.apiPost("dismiss", { id: guest.id });
        guests = guests.filter((item) => item.id !== guest.id);
        showGuests();
        notify("已送别「" + name + "」。");
      } catch (error) {
        dismiss.disabled = false;
        notify(error.message || "送别失败，请重试。", true);
      }
    });
    return row;
  }));
}

function updateTime(element) {
  const milliseconds = Number(element.dataset.expiresAt) - Date.now();
  element.textContent = milliseconds < 60000
    ? "即将离开" : "约 " + Math.ceil(milliseconds / 60000) + " 分钟后离开";
}

function showLinks(links, enabled) {
  for (const row of document.querySelectorAll("[data-link]")) {
    const status = row.querySelector(".link-status");
    const connected = enabled && links[row.dataset.link];
    status.textContent = connected ? "已联动" : enabled ? "未启用" : "已关闭";
    status.classList.toggle("connected", Boolean(connected));
  }
}

function setProvider(field, providers, selected) {
  const listed = providers.map(({id, model}) => new Option(model && model !== id ? id + " · " + model : id, id));
  const offline = selected && !providers.some(({ id }) => id === selected)
    ? [new Option(selected + "（当前不可用）", selected)] : [];
  field.replaceChildren(new Option("跟随会话模型", ""), ...listed, ...offline);
  field.value = selected;
}

async function load(background = false) {
  if (refresh.disabled || writing) return;
  refresh.disabled = true;
  try {
    const state = await bridge.apiGet("state");
    guests = state.active.map((guest) => ({
      ...guest, expiresAt: Date.now() + guest.seconds * 1000,
    }));
    if (!dirty) {
      targets = state.settings.idle_targets;
      for (const [name, value] of Object.entries(state.settings)) {
        const field = form.elements[name];
        if (!field) continue;
        if (field.type === "checkbox") field.checked = value;
        else if (field.tagName === "SELECT") setProvider(field, state.providers, value);
        else field.value = value;
      }
      showTargets();
    }
    showGuests();
    showLinks(state.links, state.settings.interop_enabled);
    loaded = true;
  } catch (error) {
    guestList.setAttribute("aria-busy", "false");
    if (!loaded) guestList.querySelector(".empty").textContent = "暂时无法读取分身状态。";
    if (!background) notify(error.message || "读取失败，请刷新重试。", true);
  } finally {
    refresh.disabled = false;
    updateButtons();
  }
}

form.addEventListener("change", changed);
form.addEventListener("input", (event) => {
  if (event.target.name) changed();
});
interop.addEventListener("change", changed);
document.querySelector("#add").addEventListener("click", () => addTarget(originInput.value));
originInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    addTarget(originInput.value);
  }
});
refresh.addEventListener("click", () => { notify(""); void load(); });

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!dirty || writing) return;
  const settings = { idle_targets: targets };
  for (const field of form.elements) {
    if (!field.name) continue;
    settings[field.name] = field.type === "checkbox" ? field.checked
      : field.type === "number" ? field.valueAsNumber : field.value;
  }
  writing = true;
  updateButtons();
  try {
    await bridge.apiPost("settings", settings);
    dirty = false;
    notify("设置已保存。");
  } catch (error) {
    notify(error.message || "保存失败，请重试。", true);
  } finally {
    writing = false;
    updateButtons();
  }
  if (!dirty) await load();
});

if (bridge) {
  await bridge.ready();
  await load();
  window.setInterval(() => {
    const active = guests.filter((guest) => guest.expiresAt > Date.now());
    if (active.length !== guests.length) {
      guests = active;
      showGuests();
    }
    document.querySelectorAll(".guest-time").forEach(updateTime);
  }, 1000);
  window.setInterval(() => {
    if (!document.hidden && !guestList.contains(document.activeElement)) void load(true);
  }, 15000);
} else {
  guestList.setAttribute("aria-busy", "false");
  guestList.querySelector(".empty").textContent = "请在 AstrBot 插件页面打开分身小屋。";
  refresh.disabled = true;
}
