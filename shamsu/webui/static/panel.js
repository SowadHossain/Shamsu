/* The side panel: what changed, the project's files, a terminal and a preview.
 *
 * Loaded before app.js and only called from it. It shares `state`, `api` and
 * the builders (`make`, `icon`, `diffView`) that app.js defines.
 */

const JOBS_POLL_MS = 1000;
const WAIT_FOR_APP_SECONDS = 60;
const TABS = ["changes", "files", "terminal", "preview"];

const panel = {
  open: false,
  tab: "changes",
  project: "",       // the project everything below belongs to
  changes: null,
  changesShown: "",
  closedFiles: new Set(),
  folder: "",        // where the terminal is
  typed: [],
  typedAt: 0,
  jobsShown: "",
  jobsTimer: 0,
  cleared: new Set(),
  clearNext: false,
  saving: false,
  address: "",
};

const projectUrl = (rest) => `/api/workspaces/${state.workspace.id}/${rest}`;

/* --- opening it --------------------------------------------------------- */

const roomForBoth = window.matchMedia("(min-width: 1200px)");

function openPanel(tab = panel.tab) {
  if (!state.workspace) return;
  if (view.name) leaveView();
  panel.open = true;
  paintPanel();
  showTab(tab);
}

function closePanel() {
  panel.open = false;
  paintPanel();
  clearTimeout(panel.jobsTimer);
  (roomForBoth.matches ? el("panel-open") : el("prompt")).focus();
}

function paintPanel() {
  const showing = panel.open && !view.name;
  el("app").classList.toggle("panel-open", showing);
  el("panel").hidden = !showing;
  el("panel-open").setAttribute("aria-expanded", String(panel.open));
  autoGrow();
  if (roomForBoth.matches) {
    try { localStorage.setItem("shamsu-panel", panel.open ? panel.tab : ""); } catch { /* It opens closed next time. */ }
  }
}

function showTab(tab) {
  panel.tab = tab;
  for (const name of TABS) {
    const button = el(`tab-${name}`);
    button.setAttribute("aria-selected", String(name === tab));
    button.tabIndex = name === tab ? 0 : -1;
    el(`pane-${name}`).hidden = name !== tab;
  }
  paintPanel();
  clearTimeout(panel.jobsTimer);
  if (tab === "changes") loadChanges();
  if (tab === "files" && !el("files-tree").childElementCount) loadFiles();
  if (tab === "terminal") { pollJobs(); if (!matchMedia("(pointer: coarse)").matches) el("command").focus(); }
  if (tab === "preview") loadPreview();
}

function onTabKey(event) {
  const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
  if (!step) return;
  event.preventDefault();
  showTab(TABS[(TABS.indexOf(panel.tab) + step + TABS.length) % TABS.length]);
  el(`tab-${panel.tab}`).focus();
}

/* Another project was opened: nothing on the panel is about it yet. */
function panelProject() {
  const id = state.workspace?.id || "";
  // You picked a chat, and there is only room for one of the two.
  if (panel.open && !roomForBoth.matches) closePanel();
  if (panel.project !== id) {
    Object.assign(panel, { project: id, changes: null, changesShown: "", folder: "", jobsShown: "", address: "" });
    panel.closedFiles.clear();
    el("changes-list").replaceChildren();
    el("commit-form").hidden = el("keep-bar").hidden = true;
    el("files-tree").replaceChildren();
    closeFile();
    el("jobs").replaceChildren();
    el("command-folder").textContent = `${state.workspace?.name || ""} $`;
    el("preview-frame").removeAttribute("src");
    el("preview-frame").hidden = true;
    el("address").value = "";
    if (panel.open) showTab(panel.tab);
  }
  paintChangeCount();
  if (id) loadChanges();
}

/* --- changes ------------------------------------------------------------ */

async function loadChanges() {
  if (!state.workspace) return;
  const id = state.workspace.id;
  let changes;
  try {
    changes = await api(projectUrl("changes"));
  } catch (error) {
    if (id !== state.workspace?.id) return;
    panel.changes = null;
    panel.changesShown = "";
    paintChangeCount();
    paintNext();
    el("changes-list").replaceChildren(make("p", "pane-note", `Could not read the changes. ${error.message}`));
    return;
  }
  if (id !== state.workspace?.id) return;
  panel.changes = changes;
  paintChangeCount();
  paintNext();
  // Drawing the same list again would throw away your place in it.
  const key = JSON.stringify(changes);
  if (key === panel.changesShown) return;
  panel.changesShown = key;
  drawChanges(changes);
}

function plusMinus(added, removed) {
  const side = make("span", "counts");
  if (added) side.append(make("span", "plus", `+${added}`));
  if (added && removed) side.append(" ");
  if (removed) side.append(make("span", "minus", `-${removed}`));
  return side;
}

function paintChangeCount() {
  const changes = panel.changes;
  const total = changes ? changes.files.length + changes.more : 0;
  el("panel-label").replaceChildren(
    ...(total ? [`${total} file${total === 1 ? "" : "s"} `, plusMinus(changes.added, changes.removed)] : ["Changes"]),
  );
  if (state.workspace) {
    el("thread-sub").textContent = changes?.branch ? `${state.workspace.name} / ${changes.branch}` : state.workspace.name;
  }
}

const FILE_NOTES = {
  secret: "This file may hold passwords, so it is not shown or committed.",
  binary: "Not a text file, or too big to show.",
  long: "This change is too long to show here.",
};

function drawChanges(changes) {
  const list = el("changes-list");
  if (!changes.files.length) {
    list.replaceChildren(make("p", "pane-note", changes.git
      ? "Nothing has changed since the last commit."
      : "Nothing to review. Files Shamsu edits show up here."));
  } else {
    list.replaceChildren(...changes.files.map(changedFile));
    if (changes.more) list.append(make("p", "pane-note", `And ${changes.more} more files. Commit or keep these to see them.`));
  }
  const waiting = committable(changes);
  el("commit-form").hidden = !changes.git || !waiting.length;
  el("commit").textContent = waiting.length < changes.files.length ? `Commit ${waiting.length}` : "Commit";
  el("keep-bar").hidden = changes.git || !changes.files.length;
  paintBusy();
}

/* Files are not taken away from under a running task: the server refuses it, so
   the buttons wait too. The answer is on screen a moment before the task ends. */
function paintBusy() {
  const busy = state.running || [...state.runningChats.values()].includes(state.workspace?.id);
  for (const button of document.querySelectorAll(".undo, #commit, #keep")) {
    button.disabled = busy || panel.saving;
    button.title = busy ? "Wait until Shamsu is done, or stop it" : button.dataset.title || "";
  }
}

const committable = (changes) => changes.files.filter((file) => file.note !== "secret").map((file) => file.path);

function changedFile(file) {
  const name = make("span", "mono file-name", file.path);
  name.title = file.path;
  const word = { added: "New", deleted: "Deleted" }[file.status];
  const head = make("summary", "file-head", icon("chev", "chev"), name,
    word ? make("span", "file-word", word) : null, plusMinus(file.added, file.removed));
  const box = make("details", "changed", head);
  box.open = !panel.closedFiles.has(file.path);
  box.addEventListener("toggle", () => {
    if (box.open) panel.closedFiles.delete(file.path); else panel.closedFiles.add(file.path);
  });
  if (file.undo) {
    const undo = make("button", "btn small undo", "Undo");
    undo.setAttribute("aria-label", `Undo Shamsu's changes to ${file.path}`);
    undo.dataset.title = "Take back what Shamsu did to this file";
    undo.addEventListener("click", (event) => { event.preventDefault(); undoFile(file.path); });
    head.append(undo);
  }
  if (file.edited_since) box.append(make("p", "pane-note", "Changed again after Shamsu edited it, so there is no undo here: it would lose that work."));
  const rows = file.diff ? parseDiff(file.diff) : [];
  box.append(rows.length ? diffView(rows, file.path) : make("p", "pane-note", FILE_NOTES[file.note] || "Nothing to show: the file is empty or only its settings changed."));
  return box;
}

function setSaving(saving) {
  panel.saving = saving;
  paintBusy();
}

async function undoFile(path) {
  setSaving(true);
  try {
    const { undone } = await post(projectUrl("changes/undo"), { path });
    const project = state.workspace.id;
    notice(`Undid the changes to ${path}`, false, ["Put back", async () => {
      try {
        await post(`/api/workspaces/${project}/changes/redo`, { id: undone });
        notice(`${path} has Shamsu's changes again`);
      } catch (error) { notice(error.message, true); }
      loadChanges();
    }]);
  } catch (error) { notice(error.message, true); }
  setSaving(false);
  await loadChanges();
  el("tab-changes").focus();
}

async function commitChanges(event) {
  event.preventDefault();
  const box = el("commit-message");
  if (!box.value.trim()) { box.focus(); return; }
  setSaving(true);
  try {
    const done = await post(projectUrl("changes/commit"), { message: box.value, paths: committable(panel.changes) });
    box.value = "";
    notice(`Committed ${done.files} file${done.files === 1 ? "" : "s"} as ${done.commit}`);
  } catch (error) { notice(error.message, true); }
  setSaving(false);
  loadChanges();
}

async function keepChanges() {
  try { await post(projectUrl("changes/keep")); notice("Kept"); }
  catch (error) { notice(error.message, true); }
  loadChanges();
}

/* --- files -------------------------------------------------------------- */

async function loadFiles() {
  const id = state.workspace.id;
  const tree = el("files-tree");
  tree.replaceChildren(make("p", "pane-note", "Loading"));
  const rows = await folderRows("", 0);
  if (id === state.workspace?.id) tree.replaceChildren(...rows);
}

async function folderRows(path, depth) {
  let listing;
  try { listing = await api(projectUrl(`files?path=${encodeURIComponent(path)}`)); }
  catch (error) { return [make("p", "pane-note", error.message)]; }
  const changed = new Map((panel.changes?.files || []).map((file) => [file.path, file.status === "added" ? "New" : "Changed"]));
  const rows = listing.entries.map((entry) => {
    const row = make("button", "file-row", icon(entry.folder ? "folder" : "file"), make("span", "mono file-name", entry.name));
    row.style.setProperty("--depth", depth);
    if (!entry.folder) {
      if (changed.has(entry.path)) row.append(make("span", "warn small-text", changed.get(entry.path)));
      row.addEventListener("click", () => openFile(entry.path));
      return row;
    }
    const inside = make("div");
    inside.hidden = true;
    row.setAttribute("aria-expanded", "false");
    row.addEventListener("click", async () => {
      inside.hidden = !inside.hidden;
      row.setAttribute("aria-expanded", String(!inside.hidden));
      if (!inside.hidden) inside.replaceChildren(...await folderRows(entry.path, depth + 1));
    });
    return make("div", "", row, inside);
  });
  if (!rows.length) rows.push(make("p", "pane-note", path ? "Empty folder" : "This project has no files yet."));
  if (listing.more) rows.push(make("p", "pane-note", `And ${listing.more} more`));
  return rows;
}

async function openFile(path) {
  let file;
  try { file = await api(projectUrl(`file?path=${encodeURIComponent(path)}`)); }
  catch (error) { notice(error.message, true); return; }
  panel.file = path;
  el("file-title").textContent = path;
  const body = el("file-body");
  if (file.note) body.replaceChildren(make("p", "pane-note", file.note === "secret" ? "This file may hold passwords, so it is not shown." : "This is not a text file."));
  else {
    const lines = file.text.replace(/\n$/, "").split("\n");
    const code = make("div", "diff file-text");
    code.tabIndex = 0;
    code.setAttribute("role", "group");
    code.setAttribute("aria-label", path);
    code.append(...lines.map((line, index) => make("div", "", make("span", "num", String(index + 1)), ...colourCode(line, path))));
    body.replaceChildren(code);
    if (file.cut) body.append(make("p", "pane-note", "Only the start of this file is shown."));
  }
  el("files-tree").hidden = true;
  el("file-view").hidden = false;
  body.scrollTop = 0;
  el("file-back").focus();
}

function closeFile() {
  el("file-view").hidden = true;
  el("files-tree").hidden = false;
}

function mentionFile() {
  const box = el("prompt");
  box.value += `${box.value && !/\s$/.test(box.value) ? " " : ""}${panel.file} `;
  if (!roomForBoth.matches) closePanel();
  box.focus();
  autoGrow();
  updateButtons();
}

/* --- code colours ------------------------------------------------------- *
 *
 * One line at a time, so a text that runs over several lines is only coloured
 * where it starts. Good enough to read by, and nothing to download.
 */

const HASH_COMMENTS = /\.(py|rb|sh|ya?ml|toml|ini|cfg|ps1|r)$|(^|\/)(Dockerfile|Makefile|\.gitignore)$/i;
const PLAIN_TEXT = /\.(md|txt|csv|log|rst)$/i;
const CODE_WORDS = new Set(("and as assert async await break case catch class const continue def default del delete do elif else enum "
  + "except export extends false False finally fn for from func function global if impl import in instanceof interface is lambda let match "
  + "mut new nil None nonlocal not null or package pass private protected pub public raise return self static struct super switch this throw "
  + "true True try type typeof undefined use var void while with yield").split(" "));

function colourCode(line, path = "") {
  if (!path || PLAIN_TEXT.test(path) || line.length > 2000) return [line];
  const comment = HASH_COMMENTS.test(path) ? "#.*" : /\.sql$/i.test(path) ? "--.*" : /\.(html?|xml|svg)$/i.test(path) ? "<!--.*?(?:-->|$)" : "\\/\\/.*|\\/\\*.*?(?:\\*\\/|$)";
  const parts = new RegExp(`(${comment})|("(?:\\\\.|[^"\\\\])*"|'(?:\\\\.|[^'\\\\])*'|\`(?:\\\\.|[^\`\\\\])*\`)|(\\b\\d[\\w.]*)|([A-Za-z_$][\\w$]*)(?=(\\s*\\()?)`, "g");
  const out = [];
  let end = 0;
  for (const found of line.matchAll(parts)) {
    const [text, note, string, number, word, call] = found;
    const kind = note ? "c-note" : string ? "c-text" : number ? "c-num" : CODE_WORDS.has(word) ? "c-word" : call ? "c-call" : "";
    if (!kind) continue;
    if (found.index > end) out.push(line.slice(end, found.index));
    out.push(make("span", kind, text));
    end = found.index + text.length;
  }
  if (end < line.length) out.push(line.slice(end));
  return out;
}

/* Put <mark> around characters from..to of what is already in the line. */
function markRange(line, from, to) {
  const walker = document.createTreeWalker(line, NodeFilter.SHOW_TEXT);
  const pieces = [];
  for (let at = 0, node = walker.nextNode(); node; node = walker.nextNode()) {
    const start = Math.max(from - at, 0), stop = Math.min(to - at, node.length);
    if (start < stop) pieces.push([node, start, stop]);
    at += node.length;
  }
  for (const [node, start, stop] of pieces) {
    const range = document.createRange();
    range.setStart(node, start);
    range.setEnd(node, stop);
    range.surroundContents(make("mark"));
  }
}

/* --- terminal ----------------------------------------------------------- */

async function pollJobs() {
  clearTimeout(panel.jobsTimer);
  if (!state.workspace || !panel.open || panel.tab !== "terminal") return;
  const id = state.workspace.id;
  try {
    const { jobs } = await api(projectUrl("terminal"));
    if (id === state.workspace?.id) drawJobs(jobs);
  } catch { /* The line under the sidebar already says the connection is gone. */ }
  clearTimeout(panel.jobsTimer);
  panel.jobsTimer = setTimeout(pollJobs, JOBS_POLL_MS);
}

function drawJobs(all) {
  if (panel.clearNext) for (const job of all) if (!job.running) panel.cleared.add(job.id);
  panel.clearNext = false;
  const jobs = all.filter((job) => !panel.cleared.has(job.id));
  const key = JSON.stringify(jobs);
  if (key === panel.jobsShown) return;
  panel.jobsShown = key;
  const box = el("jobs");
  const atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  // Update what is there, so text you are selecting is not replaced under you.
  const old = new Map([...box.querySelectorAll(".job")].map((node) => [node.dataset.id, node]));
  box.replaceChildren(...(jobs.length ? jobs.map((job) => jobBlock(job, old.get(job.id)))
    : [make("p", "pane-note", "Run a command in this project, like its tests or its start command. It keeps running if you close this page.")]));
  if (atEnd) box.scrollTop = box.scrollHeight;
}

function jobBlock(job, block) {
  if (!block) {
    const stop = make("button", "btn small", "Stop");
    stop.setAttribute("aria-label", `Stop ${job.command}`);
    stop.addEventListener("click", async () => {
      stop.disabled = true;
      try { await post(projectUrl("terminal/stop"), { id: job.id }); } catch (error) { notice(error.message, true); stop.disabled = false; }
      pollJobs();
    });
    block = make("section", "job",
      make("header", "", make("span", "dot"), make("span", "mono job-command", `${job.folder ? `${job.folder} ` : ""}$ ${job.command}`), make("span", "job-state"), stop),
      make("pre", ""));
    block.dataset.id = job.id;
  }
  const [header, output] = block.children;
  const [dot, , word, stop] = header.children;
  if (job.running) dot.dataset.state = "running"; else delete dot.dataset.state;
  word.textContent = job.running ? (job.by === "shamsu" ? "Started by Shamsu" : "")
    : job.note || (job.exit_code === 0 ? "Done" : `Failed (${job.exit_code})`);
  word.className = !job.running && job.exit_code !== 0 && !job.note ? "job-state danger" : "job-state";
  stop.hidden = !job.running;
  const text = (job.cut ? "Only the end is shown.\n" : "") + job.output.replace(/\n+$/, "");
  if (output.textContent !== text) output.textContent = text;
  output.hidden = !text;
  return block;
}

async function runTyped(event) {
  event.preventDefault();
  const box = el("command");
  const command = box.value.trim();
  if (!command) return;
  box.value = "";
  panel.typed = [...panel.typed.filter((item) => item !== command), command].slice(-50);
  panel.typedAt = panel.typed.length;
  if (/^(clear|cls)$/i.test(command)) { panel.clearNext = true; panel.jobsShown = ""; pollJobs(); return; }
  if (!await runInProject(command)) box.value = command;
  box.focus();
}

async function runInProject(command) {
  try {
    const { folder } = await post(projectUrl("terminal"), { command, folder: panel.folder });
    panel.folder = folder;
    el("command-folder").textContent = `${folder || state.workspace.name} $`;
    el("jobs").scrollTop = el("jobs").scrollHeight;
    pollJobs();
    return true;
  } catch (error) { notice(error.message, true); return false; }
}

function onCommandKey(event) {
  const step = { ArrowUp: -1, ArrowDown: 1 }[event.key];
  if (!step || !panel.typed.length) return;
  event.preventDefault();
  panel.typedAt = Math.max(0, Math.min(panel.typed.length, panel.typedAt + step));
  el("command").value = panel.typed[panel.typedAt] || "";
}

/* --- preview ------------------------------------------------------------ */

async function loadPreview() {
  const id = state.workspace.id;
  let preview;
  try { preview = await api(projectUrl("preview")); }
  catch (error) { previewNote(error.message); return; }
  if (id !== state.workspace?.id || panel.address) return;
  if (preview.running.length) { showPage(preview.running.at(-1).url); return; }
  if (!preview.command) {
    previewNote("Start your app in the Terminal tab, then type its address above.");
    return;
  }
  const start = make("button", "btn primary", "Start the app");
  start.addEventListener("click", () => startApp(preview.command, start));
  previewNote("Runs ", make("code", "mono", preview.command), make("div", "row", start));
}

function previewNote(...parts) {
  el("preview-frame").hidden = true;
  el("preview-note").replaceChildren(...parts);
  el("preview-note").hidden = false;
}

async function startApp(command, button) {
  button.disabled = true;
  const id = state.workspace.id;
  let started;
  try { started = await post(projectUrl("terminal"), { command, folder: "" }); }
  catch (error) { notice(error.message, true); button.disabled = false; return; }
  previewNote(make("span", "spinner"), " Starting the app");
  for (let waited = 0; waited < WAIT_FOR_APP_SECONDS; waited += 1) {
    await new Promise((done) => setTimeout(done, 1000));
    if (id !== state.workspace?.id || panel.address) return;
    try {
      const { jobs } = await api(projectUrl("terminal"));
      const job = jobs.find((item) => item.id === started.id);
      if (!job?.running) break;
      if (job.url && (await api(projectUrl(`preview/check?url=${encodeURIComponent(job.url)}`))).up) { showPage(job.url); return; }
    } catch { /* Ask again in a second. */ }
  }
  const look = make("button", "btn", "See what it said");
  look.addEventListener("click", () => showTab("terminal"));
  previewNote("The app did not start.", make("div", "row", look));
}

/* Type "localhost:3000" and mean "http://localhost:3000". */
function fullAddress(text) {
  const typed = text.trim();
  return typed && !/^[a-z][a-z\d+.-]*:\/\//i.test(typed) ? `http://${typed}` : typed;
}

async function showPage(text) {
  const address = fullAddress(text);
  if (!address) return;
  let page;
  try { page = await api(projectUrl(`preview/check?url=${encodeURIComponent(address)}`)); }
  catch (error) { panel.address = ""; previewNote(error.message); return; }
  panel.address = page.up ? address : "";
  el("address").value = address;
  if (!page.up) { previewNote("Nothing is answering at this address. Is the app running?"); return; }
  const link = make("a", "btn", "Open in a new tab");
  Object.assign(link, { href: address, target: "_blank", rel: "noopener noreferrer" });
  if (page.refuses) {
    previewNote("The app is running, but it does not allow being shown inside another page. Django does this by default.", make("div", "row", link));
    return;
  }
  if (!["localhost", "127.0.0.1", "[::1]"].includes(location.hostname)) {
    previewNote("The app is running. Preview only works in a browser on the computer that runs Shamsu.");
    return;
  }
  el("preview-note").hidden = true;
  el("preview-frame").hidden = false;
  el("preview-frame").src = address;
}

/* --- wiring ------------------------------------------------------------- */

function wirePanel() {
  const on = (id, event, action) => el(id).addEventListener(event, action);
  on("panel-open", "click", () => (panel.open ? closePanel() : openPanel("changes")));
  on("panel-back", "click", closePanel);
  on("panel-alert-open", "click", closePanel);
  for (const name of TABS) on(`tab-${name}`, "click", () => showTab(name));
  on("panel-tabs", "keydown", onTabKey);
  on("commit-form", "submit", commitChanges);
  on("keep", "click", keepChanges);
  on("file-back", "click", () => { closeFile(); el("files-tree").querySelector("button")?.focus(); });
  on("file-mention", "click", mentionFile);
  on("command-form", "submit", runTyped);
  on("command", "keydown", onCommandKey);
  on("address-form", "submit", (event) => { event.preventDefault(); showPage(el("address").value); });
  roomForBoth.addEventListener("change", paintPanel);
  // You may have edited something in your own editor meanwhile.
  window.addEventListener("focus", () => { if (state.workspace) loadChanges(); });
  let last = "";
  try { last = localStorage.getItem("shamsu-panel") || ""; } catch { /* Starts closed. */ }
  if (roomForBoth.matches && TABS.includes(last)) { panel.open = true; panel.tab = last; paintPanel(); }
}
