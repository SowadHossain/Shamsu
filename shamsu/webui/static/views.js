/* Everything on the page that is not a chat or the side panel: Models, Compare,
 * Memory, Search, what to do next in a project, and the memory bar.
 *
 * Loaded before app.js and only called from it, like panel.js.
 */

const VIEWS = { models: "Models", compare: "Compare", memory: "Memory" };
const DOWNLOAD_POLL_MS = 1500;
const COMPARE_POLL_MS = 1000;
const RESULTS_SHOWN = 6;

const view = {
  name: "",
  epoch: 0,          // a slow answer for a view you already left is dropped
  timer: 0,
  shown: "",         // what Compare last drew
  asking: false,     // the new-test form is open over the last result
};

const gigabytes = (bytes) => {
  const size = bytes / 1024 ** 3;
  return size >= 10 || Math.abs(size - Math.round(size)) < 0.05 ? String(Math.round(size)) : size.toFixed(1);
};

/* --- opening and leaving ------------------------------------------------ */

function openView(name, updateHistory = true) {
  if (!VIEWS[name]) return;
  view.name = name;
  view.epoch += 1;
  view.shown = "";
  view.asking = false;
  clearTimeout(view.timer);
  el("app").classList.add("view-open");
  el("view").hidden = false;
  el("view-title").textContent = VIEWS[name];
  el("view-sub").textContent = el("view-side").textContent = "";
  el("view-action").hidden = true;
  el("view-body").replaceChildren(make("p", "note", "Loading"));
  markView();
  paintPanel();
  closeMobileRail();
  if (updateHistory) {
    const params = new URLSearchParams(location.hash.slice(1));
    params.set("view", name);
    if (location.hash !== `#${params}`) history.pushState({}, "", `#${params}`);
    el("view-title").focus();
  }
  ({ models: showModels, compare: showCompare, memory: showMemoryNotes })[name]();
}

function closeView() {
  if (!view.name) return;
  view.name = "";
  view.epoch += 1;
  clearTimeout(view.timer);
  el("app").classList.remove("view-open");
  el("view").hidden = true;
  markView();
  paintPanel();
}

/* Back to the chat that was open, from a button rather than the sidebar. */
function leaveView() {
  closeView();
  const params = new URLSearchParams(location.hash.slice(1));
  params.delete("view");
  history.pushState({}, "", `#${params}`);
}

function markView() {
  for (const link of document.querySelectorAll("[data-view]")) {
    if (link.dataset.view === view.name) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  markCurrent();
}

function viewAction(label, action) {
  const button = el("view-action");
  button.hidden = !label;
  button.textContent = label;
  button.onclick = action;
}

/* What the view loads, or why it could not. Nothing if you have moved on. */
async function viewData(path) {
  const epoch = view.epoch;
  try {
    const data = await api(path);
    return epoch === view.epoch ? data : null;
  } catch (error) {
    if (epoch !== view.epoch) return null;
    const again = make("button", "btn", "Try again");
    again.addEventListener("click", () => openView(view.name, false));
    el("view-body").replaceChildren(make("p", "note", `Could not load this. ${error.message}`), make("p", "note", again));
    return null;
  }
}

/* --- models ------------------------------------------------------------- */

const FIT_WORDS = {
  tight: "Fits, but leaves little room for long chats.",
  none: "Too big. It would run very slowly.",
};

async function showModels() {
  refreshGraphics();
  const data = await viewData("/api/models");
  if (!data) return;
  const download = state.runtime?.model_download || {};
  const downloading = download.status === "downloading" ? download.model : "";
  const computer = data.computer;
  el("view-side").textContent = !computer ? ""
    : computer.kind === "graphics" ? `${computer.name}, ${gigabytes(computer.total)} GB`
    : `${gigabytes(computer.total)} GB memory`;

  const rank = (model) => (model.name === data.effective ? 0 : model.installed ? 1 : model.name === downloading ? 2 : 3);
  const rows = make("ul", "rows", ...[...data.models]
    .sort((a, b) => rank(a) - rank(b) || a.needs - b.needs)
    .map((model) => modelRow(model, data, download)));
  const body = [rows];
  if (!data.server_running) body.unshift(make("p", "note warn", `Cannot reach Ollama at ${data.base_url}. Start it to download or change models.`));
  if (data.source === "env") body.push(make("p", "note", "The model is fixed by SHAMSU_MODEL on this computer."));
  if (data.workspace_pin_shadows) body.push(make("p", "note", "This project sets its own model, so a choice made here does not apply to it."));
  if (download.status === "failed" && download.model) body.push(make("p", "note danger", `Could not download ${download.model}. ${download.error}`));
  if (computer) {
    body.push(make("p", "note", computer.kind === "graphics"
      ? `The bar shows how much of your ${gigabytes(computer.total)} GB graphics card each model needs, with room for a chat.`
      : "No NVIDIA graphics card was found, so the bar compares each model with this computer's memory. Without a graphics card, answers are much slower."));
  }
  el("view-body").replaceChildren(...body);

  if (downloading) {
    clearTimeout(view.timer);
    view.timer = setTimeout(async () => {
      await refreshRuntime();
      if (view.name !== "models") return;
      if (state.runtime?.model_download?.status === "ready") { notice(`${downloading} is ready to use`); loadModels(); }
      showModels();
    }, DOWNLOAD_POLL_MS);
  }
}

function modelRow(model, data, download) {
  const inUse = model.name === data.effective;
  const share = data.computer && model.needs ? Math.min(100, (100 * model.needs) / data.computer.total) : 0;
  const bar = make("i");
  bar.style.width = `${share}%`;
  const meter = make("span", "meter", bar);
  meter.dataset.fit = model.fit;
  meter.setAttribute("aria-hidden", "true");
  const words = FIT_WORDS[model.fit] || model.about || (model.installed ? "You downloaded this one yourself." : "");
  return make("li", "",
    make("div", "main", make("h2", "", model.name), words ? make("p", "", words) : null),
    make("div", "need", model.needs ? `Needs ${gigabytes(model.needs)} GB` : "Size not known", share ? meter : null),
    modelButton(model, inUse, data, download));
}

function modelButton(model, inUse, data, download) {
  const busy = download.status === "downloading";
  const button = make("button", "btn");
  button.disabled = true;
  if (model.installed) {
    button.textContent = inUse ? "In use" : "Use";
    button.disabled = inUse || data.source === "env";
    if (!inUse) button.setAttribute("aria-label", `Use ${model.name}`);
    button.addEventListener("click", async () => { button.disabled = true; await saveModel(model.name); if (view.name === "models") showModels(); });
  } else if (busy && download.model === model.name) {
    button.textContent = `${download.percent || 0}%`;
    button.setAttribute("aria-label", `Downloading ${model.name}, ${download.percent || 0}%`);
  } else if (model.fit === "none") {
    button.textContent = "Too big";
  } else {
    button.textContent = model.size ? `Download ${(model.size / 1e9).toFixed(1)} GB` : "Download";
    button.setAttribute("aria-label", `Download ${model.name}`);
    button.disabled = !data.server_running || busy;
    button.addEventListener("click", async () => {
      button.disabled = true;
      try { await post("/api/runtime/model", { model: model.name }); await refreshRuntime(); }
      catch (error) { notice(error.message, true); }
      if (view.name === "models") showModels();
    });
  }
  return button;
}

/* --- compare ------------------------------------------------------------ */

async function showCompare() {
  const data = await viewData("/api/compare");
  if (!data) return;
  if (!data.test || view.asking) { compareForm(); return; }
  drawCompare(data.test);
  if (data.test.running) view.timer = setTimeout(() => { if (view.name === "compare") showCompare(); }, COMPARE_POLL_MS);
}

async function compareForm(question = "") {
  view.shown = "";
  viewAction("");
  const data = await viewData("/api/models");
  if (!data) return;
  const installed = data.models.filter((model) => model.installed);
  if (installed.length < 2) {
    const go = make("button", "btn", "Open Models");
    go.addEventListener("click", () => openView("models"));
    el("view-body").replaceChildren(
      make("p", "", "Ask two models the same question and pick the better answer, without knowing which is which."),
      make("p", "note", data.server_running ? "This needs two downloaded models." : `Cannot reach Ollama at ${data.base_url}.`),
      make("p", "note", go));
    return;
  }
  const box = make("textarea");
  box.id = "compare-question"; box.rows = 4; box.value = question; box.required = true;
  box.placeholder = "Write a function that checks if a word is a palindrome.";
  const picks = ["First model", "Second model"].map((label, index) => {
    const pick = make("select", "", ...installed.map((model) => option(model.name, model.name)));
    pick.id = `compare-model-${index}`;
    const first = installed.some((model) => model.name === data.effective) ? data.effective : installed[0].name;
    pick.value = index ? installed.find((model) => model.name !== first).name : first;
    return [pick, make("div", "", labelFor(pick, label), pick)];
  });
  const start = make("button", "btn primary", "Start");
  start.type = "submit";
  const form = make("form", "stack",
    labelFor(box, "Ask two models the same thing. Their names stay hidden until you pick the better answer."),
    box, make("div", "pair", picks[0][1], picks[1][1]), make("div", "row", start));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    start.disabled = true;
    try {
      await post("/api/compare", { question: box.value, models: picks.map(([pick]) => pick.value) });
      view.asking = false;
      showCompare();
    } catch (error) { notice(error.message, true); start.disabled = false; }
  });
  el("view-body").replaceChildren(form);
  box.focus();
}

function labelFor(field, text) {
  const label = make("label", "", text);
  label.htmlFor = field.id;
  return label;
}

function drawCompare(test) {
  viewAction(test.running ? "Stop" : "New test", async () => {
    if (test.running) { try { await post("/api/compare/stop"); } catch (error) { notice(error.message, true); } return; }
    view.asking = true;
    compareForm();
  });
  const key = JSON.stringify(test);
  if (key === view.shown) return;
  view.shown = key;
  el("view-body").replaceChildren(
    userBubble(test.question),
    make("div", "answers", ...test.answers.map((answer, index) => answerCard(answer, "AB"[index], test))),
    compareVerdict(test));
}

function answerCard(answer, letter, test) {
  const text = make("div", "text");
  if (answer.text) renderMarkdown(text, answer.text);
  if (answer.state === "waiting") text.append(make("p", "note", "Starts after the first one."));
  if (answer.state === "running" && !answer.text) text.append(make("p", "note", "Working on it"));
  if (answer.state === "stopped") text.append(make("p", "note", "Stopped."));
  if (answer.state === "failed") text.append(make("p", "problem", answer.error));
  const card = make("section", `answer${test.picked === letter ? " chosen" : ""}`,
    make("header", "", make("h2", "", answer.model ? `${letter}: ${answer.model}` : `Model ${letter}`),
      answer.state === "running" ? make("span", "spinner") : null,
      answer.seconds ? make("span", "when", duration(answer.seconds)) : null),
    text);
  if (!test.running && !test.picked && answer.state === "done") {
    const choose = make("button", "btn", `Choose ${letter}`);
    choose.addEventListener("click", () => pickAnswer(letter));
    card.append(make("footer", "", choose));
  }
  return card;
}

function compareVerdict(test) {
  if (test.running) return make("div", "verdict", make("p", "note", "They answer one after the other. You can leave this page; it carries on."));
  const line = make("div", "verdict");
  if (!test.picked) {
    const both = test.answers.every((answer) => answer.state === "done");
    const same = make("button", "btn", both ? "About the same" : "Show the names");
    same.addEventListener("click", () => pickAnswer("same"));
    line.append(make("p", "note", both ? "Pick the better answer. The model names are hidden until you do." : "Not both of them answered."), same);
    return line;
  }
  const chosen = test.answers["AB".indexOf(test.picked)];
  if (!chosen) { line.append(make("p", "note", "Names are shown above.")); return line; }
  line.append(make("p", "note", `You chose ${chosen.model}.`));
  const use = make("button", "btn", "Use it from now on");
  use.addEventListener("click", async () => { use.disabled = true; await saveModel(chosen.model); });
  line.append(use);
  return line;
}

async function pickAnswer(choice) {
  try { await post("/api/compare/pick", { choice }); } catch (error) { notice(error.message, true); }
  if (view.name === "compare") showCompare();
}

/* --- memory ------------------------------------------------------------- */

async function showMemoryNotes() {
  if (!state.workspace) {
    el("view-body").replaceChildren(make("p", "note", "Add a project first. Shamsu keeps separate notes for each one."));
    return;
  }
  el("view-sub").textContent = state.workspace.name;
  const data = await viewData(projectUrl("memory"));
  if (data) drawNotes(data);
}

function drawNotes(data) {
  viewAction("Add", () => noteForm(data));
  el("view-body").replaceChildren(
    data.notes.length ? make("ul", "rows notes", ...data.notes.map(noteRow)) : make("p", "", "Nothing remembered yet."),
    make("p", "note", "Shamsu adds notes while it works, and uses the ones that fit your question. They stay on this computer."));
}

function noteRow(note) {
  const forget = make("button", "btn", "Forget");
  forget.setAttribute("aria-label", `Forget: ${note.text.slice(0, 60)}`);
  forget.addEventListener("click", async () => {
    forget.disabled = true;
    const url = projectUrl("memory");
    const epoch = view.epoch;
    const redraw = (data) => { if (epoch === view.epoch) drawNotes(data); };
    try {
      redraw(await post(`${url}/forget`, { id: note.id }));
      notice("Forgotten", false, ["Put back", async () => {
        try { redraw(await post(url, { text: note.text, title: note.title, type: note.type })); }
        catch (error) { notice(error.message, true); }
      }]);
    } catch (error) { notice(error.message, true); forget.disabled = false; }
  });
  return make("li", "", make("div", "main", note.title ? make("h2", "", note.title) : null, make("div", "", note.text)), forget);
}

function noteForm(data) {
  if (el("note-form")) { el("note-text").focus(); return; }
  const box = make("textarea");
  box.id = "note-text"; box.rows = 2; box.maxLength = data.limit; box.required = true;
  box.placeholder = "Prices are stored in dollars, not cents";
  const save = make("button", "btn primary", "Save");
  save.type = "submit";
  const cancel = make("button", "btn", "Cancel");
  const form = make("form", "stack", labelFor(box, "What should Shamsu remember about this project?"), box, make("div", "row", save, cancel));
  form.id = "note-form";
  cancel.addEventListener("click", () => { form.remove(); el("view-action").focus(); });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    save.disabled = true;
    const epoch = view.epoch;
    try {
      const saved = await post(projectUrl("memory"), { text: box.value });
      if (epoch === view.epoch) { drawNotes(saved); el("view-action").focus(); }
    } catch (error) { notice(error.message, true); save.disabled = false; }
  });
  el("view-body").prepend(form);
  box.focus();
}

/* --- what to do next ---------------------------------------------------- *
 *
 * On an empty chat: only things that are true of this project right now. The
 * general starters fill whatever room is left.
 */

const next = { project: "", facts: null };

async function loadNext() {
  const project = state.workspace?.id || "";
  if (project !== next.project) Object.assign(next, { project, facts: null });
  paintNext();
  if (!project) return;
  try {
    const facts = await api(projectUrl("next"));
    if (project === state.workspace?.id) { next.facts = facts; paintNext(); }
  } catch { /* The page works without suggestions. */ }
}

function paintNext() {
  const { failed, chat } = next.facts || {};
  const rows = [];
  if (failed) {
    rows.push(nextRow("warn", ["Fix the failing test ", make("span", "mono", failed.test)], agoText("failed", failed.at),
      () => fillPrompt(`Fix the failing test ${failed.test}${failed.file ? ` in ${failed.file}` : ""}, then run: ${failed.command}`)));
  }
  const files = panel.project === next.project && panel.changes?.git ? panel.changes.files.length + (panel.changes.more || 0) : 0;
  if (files) {
    rows.push(nextRow("diff", ["Review your uncommitted changes"], files === 1 ? "1 file" : `${files} files`,
      () => fillPrompt("Review my uncommitted changes and tell me about any mistakes. Do not modify files.")));
  }
  if (chat) {
    rows.push(nextRow("chat", [`Continue \u201c${chatTitle(chat)}\u201d`], chat.waiting ? "waiting for you" : relativeTime(chat.updated_at),
      () => openById(state.workspace.id, chat.session_id), chat.waiting));
  }
  el("next").hidden = !rows.length;
  el("next").replaceChildren(make("h2", "", "From this project"), ...rows);
  document.querySelectorAll("#starters .starter").forEach((starter, index) => { starter.hidden = index >= 3 - rows.length; });
}

function agoText(word, stamp) {
  const ago = relativeTime(stamp);
  return ago === "now" ? `${word} just now` : ago ? `${word} ${ago} ago` : word;
}

function nextRow(name, label, side, action, warn = false) {
  const row = make("button", "starter", icon(name), make("span", "label", ...label), make("span", `when${warn ? " warn" : ""}`, side));
  row.addEventListener("click", action);
  return row;
}

function fillPrompt(text) {
  el("prompt").value = text;
  autoGrow();
  updateButtons();
  el("prompt").focus();
}

/* --- search ------------------------------------------------------------- *
 *
 * Every chat in every project, the files of the one that is open, and what the
 * page can do. Nothing is kept: it is read again each time it opens.
 */

const search = { chats: [], files: [], hits: [], index: 0, epoch: 0, timer: 0 };

async function openSearch() {
  if (document.querySelector("dialog[open]") || !el("drawer").hidden) return;
  Object.assign(search, { files: [], index: 0 });
  const epoch = ++search.epoch;
  el("search-box").value = "";
  drawHits();
  el("search-dialog").showModal();
  const lists = await Promise.all(state.workspaces.map(async (workspace) => {
    try {
      const { sessions } = await api(`/api/workspaces/${workspace.id}/sessions`);
      return sessions.map((session) => ({ session, workspace }));
    } catch { return []; }
  }));
  if (epoch !== search.epoch) return;
  search.chats = lists.flat().sort((a, b) => String(b.session.updated_at).localeCompare(String(a.session.updated_at)));
  drawHits();
}

function pageCommands() {
  const commands = [
    ["edit", "New chat", "", () => startChat()],
    ["chip", "Change model", "", () => openView("models")],
    ["columns", "Compare two models", "", () => openView("compare")],
    ["book", "Memory", "", () => openView("memory")],
    ["gear", "Settings", "", openSettings],
    ["plus", "Add a project", "", () => addWorkspace("")],
  ];
  if (state.workspace) {
    commands.push(["diff", "Changes", "", () => openPanel("changes")], ["folder", "Files", "", () => openPanel("files")],
      ["term", "Terminal", "", () => openPanel("terminal")], ["web", "Preview your app", "", () => openPanel("preview")]);
    for (const file of panel.changes?.files || []) {
      if (file.undo) commands.push(["back", `Undo the changes to ${file.path}`, "", () => undoFile(file.path)]);
    }
  }
  return commands;
}

function findHits() {
  const words = el("search-box").value.toLowerCase().split(/\s+/).filter(Boolean);
  const holds = (text) => words.every((word) => text.toLowerCase().includes(word));
  const chats = search.chats
    .filter(({ session, workspace }) => (words.length ? holds(`${chatTitle(session)} ${session.last_user_prompt} ${workspace.name}`) : session.message_count || session.last_user_prompt))
    .slice(0, words.length ? RESULTS_SHOWN : 4)
    .map(({ session, workspace }) => ["chat", chatTitle(session), workspace.name, () => openSession(session, workspace)]);
  const files = words.length ? search.files.map((path) => ["file", path, "", () => { openPanel("files"); openFile(path); }]) : [];
  const commands = pageCommands().filter(([, label]) => holds(label)).slice(0, words.length ? RESULTS_SHOWN : 6);
  return [...chats, ...files, ...commands];
}

function drawHits() {
  search.hits = findHits();
  search.index = Math.max(0, Math.min(search.index, search.hits.length - 1));
  const list = el("search-results");
  list.replaceChildren(...search.hits.map(([name, label, side, action], index) => {
    const row = make("button", "hit", icon(name), make("span", "label", label), side ? make("span", "when", side) : null);
    row.id = `hit-${index}`;
    row.tabIndex = -1;
    row.title = label;
    row.setAttribute("role", "option");
    row.addEventListener("click", () => runHit(action));
    return row;
  }));
  if (!search.hits.length) list.append(make("p", "", "Nothing found."));
  markHit();
}

function markHit() {
  const rows = el("search-results").querySelectorAll(".hit");
  rows.forEach((row, index) => row.setAttribute("aria-selected", String(index === search.index)));
  rows[search.index]?.scrollIntoView({ block: "nearest" });
  if (rows.length) el("search-box").setAttribute("aria-activedescendant", `hit-${search.index}`);
  else el("search-box").removeAttribute("aria-activedescendant");
}

function runHit(action) {
  el("search-dialog").close();
  action();
}

function onSearchInput() {
  search.index = 0;
  clearTimeout(search.timer);
  const words = el("search-box").value.trim();
  const epoch = search.epoch;
  if (!words) search.files = [];
  else if (state.workspace) {
    search.timer = setTimeout(async () => {
      try {
        const { files } = await api(projectUrl(`files/find?q=${encodeURIComponent(words)}`));
        if (epoch !== search.epoch || words !== el("search-box").value.trim()) return;
        search.files = files;
        drawHits();
      } catch { /* Chats and commands are still there. */ }
    }, 120);
  }
  drawHits();
}

function onSearchKey(event) {
  if (event.isComposing) return;
  const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
  if (step && search.hits.length) {
    event.preventDefault();
    search.index = (search.index + step + search.hits.length) % search.hits.length;
    markHit();
  } else if (event.key === "Enter") {
    event.preventDefault();
    const hit = search.hits[search.index];
    if (hit) runHit(hit[3]);
  }
}

/* --- the memory bar ----------------------------------------------------- *
 *
 * Asking wakes a laptop's graphics card, so it is asked when something may have
 * changed it and not on a timer: on opening the page, coming back to it, and
 * while something runs.
 */

async function refreshGraphics() {
  if (document.hidden) return;
  let computer;
  try { ({ computer } = await api("/api/graphics")); } catch { return; }
  el("graphics").hidden = !computer;
  if (!computer) return;
  el("graphics-label").textContent = computer.kind === "graphics" ? "Graphics memory" : "Computer memory";
  el("graphics-used").textContent = `${gigabytes(computer.used)} / ${gigabytes(computer.total)} GB`;
  el("graphics-bar").style.width = `${Math.min(100, (100 * computer.used) / computer.total)}%`;
  el("graphics").title = computer.name;
}

function wireViews() {
  for (const link of document.querySelectorAll("[data-view]")) link.addEventListener("click", () => openView(link.dataset.view));
  const on = (id, event, action) => el(id).addEventListener(event, action);
  on("view-menu", "click", toggleRail);
  on("view-alert-open", "click", leaveView);
  on("open-search", "click", openSearch);
  on("search-box", "input", onSearchInput);
  on("search-box", "keydown", onSearchKey);
  // The dialog's own box covers all of it, so a click on the dialog itself is the backdrop.
  on("search-dialog", "click", (event) => { if (event.target === el("search-dialog")) el("search-dialog").close(); });
  document.addEventListener("visibilitychange", refreshGraphics);
}
