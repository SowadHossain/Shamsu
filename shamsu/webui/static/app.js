/* The Shamsu web page. No framework, no build step, no CDN - this file is the
 * whole client.
 *
 * Two rules worth naming, because both are easy to get wrong and both were got
 * wrong somewhere before:
 *
 * 1. STICKY BOTTOM. Auto-scroll only when the view is already at the bottom.
 *    If you have scrolled up to read something, an arriving line must not yank
 *    you back down; it shows "New activity below" instead. During a long turn
 *    output is near-continuous, which is exactly when holding your place
 *    matters most.
 *
 * 2. NEVER innerHTML. Every string here is somebody's file path, prompt or
 *    model output. `textContent` throughout, so a transcript containing markup
 *    is text, not markup.
 */

const BOTTOM_SLACK_PX = 48;
const QUEUE_POLL_MS = 2500;
const APPROVAL_POLL_MS = 2000;

const state = {
  token: "",
  workspace: null,
  workspaces: [],
  session: null,
  base: "",
  stream: null,
  pendingNew: false,
  turnId: "",
  running: false,
  approvals: [],
  approvalsShown: "",
  deciding: new Set(),
  runningChats: new Map(),
  finishedChats: new Set(),
  commands: [],
  paletteIndex: 0,
  telegram: null,
  selectionEpoch: 0,
  pendingPrompts: [],
  sending: false,
  drafts: new Map(),
  runtime: null,
  verbose: false,
};

const el = (id) => document.getElementById(id);

/* Small builder so a row of markup reads as one: make("p", "note", "text"). */
function make(tag, className = "", ...children) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.append(...children.filter((child) => child !== null && child !== undefined));
  if (tag === "button") node.type = "button";
  return node;
}

function icon(name, className = "") {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("aria-hidden", "true");
  if (className) svg.setAttribute("class", className);
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}

/* --- transport ---------------------------------------------------------- */

function resolveToken() {
  const fromUrl = new URLSearchParams(location.search).get("t");
  if (fromUrl) {
    sessionStorage.setItem("shamsu-token", fromUrl);
    // Out of the address bar, the history entry and any Referer.
    history.replaceState({}, "", location.pathname);
    return fromUrl;
  }
  return sessionStorage.getItem("shamsu-token") || "";
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: {
      "X-Shamsu-Token": state.token,
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...(options.headers || {}),
    },
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) { const error = new Error(payload.error || `HTTP ${response.status}`); error.status = response.status; throw error; }
  return payload;
}

const post = (path, body) =>
  api(path, { method: "POST", body: JSON.stringify(body || {}) });

/* --- sidebar ------------------------------------------------------------ *
 *
 * A project loads its chats the first time it is opened, and not before. With
 * 126 chats in one project, fetching every list at startup dominated it.
 */

const THREADS_SHOWN = 25;
const OPEN_KEY = "shamsu-open-workspaces";

function openGroups() {
  try {
    return new Set(JSON.parse(localStorage.getItem(OPEN_KEY) || "[]"));
  } catch {
    return new Set();
  }
}

function rememberGroups(open) {
  try {
    localStorage.setItem(OPEN_KEY, JSON.stringify([...open]));
  } catch {
    /* private mode, or a full quota. The sidebar still works, it just forgets. */
  }
}

/* "Untitled Session (3)" tells nobody anything. Say what was asked, if known. */
function chatTitle(session) {
  const title = (session?.title || "").trim();
  if (title && !/^(Untitled|SHAMSU) Session( \(\d+\))?$/.test(title)) return title;
  const asked = (session?.last_user_prompt || "").trim().split("\n")[0];
  return asked ? asked.slice(0, 60) : "New chat";
}

async function loadWorkspaces() {
  const { workspaces } = await api("/api/workspaces");
  state.workspaces = workspaces;
  if (state.workspace) {
    state.workspace =
      workspaces.find((workspace) => workspace.id === state.workspace.id) || state.workspace;
  }
  el("new-thread").hidden = !workspaces.length;
  const tree = el("tree");
  tree.replaceChildren();
  if (!workspaces.length) {
    tree.append(make("p", "ws-empty", "No projects yet."));
    return;
  }

  const open = openGroups();
  // Nothing remembered yet: open the one you worked in last, which is first.
  if (!open.size) open.add(workspaces[0].id);
  if (state.workspace) open.add(state.workspace.id);
  rememberGroups(open);

  for (const workspace of workspaces) {
    const name = make("span", "ws-name", workspace.name);
    const header = make("button", "ws", icon("chev", "chev"), name);
    header.title = workspace.path;
    const add = make("button", "icon-btn", icon("plus"));
    add.title = add.ariaLabel = `New chat in ${workspace.name}`;
    add.addEventListener("click", () => startChat(workspace));

    const body = make("div", "group-body");
    const group = make("section", "group", make("div", "ws-row", header, add), body);
    group.dataset.workspaceId = workspace.id;
    setGroupOpen(group, open.has(workspace.id));
    if (open.has(workspace.id)) loadGroup(workspace, body);

    header.addEventListener("click", () => {
      const nowOpen = !group.classList.contains("open");
      setGroupOpen(group, nowOpen);
      const remembered = openGroups();
      if (nowOpen) {
        remembered.add(workspace.id);
        if (!body.dataset.loaded) loadGroup(workspace, body);
      } else {
        remembered.delete(workspace.id);
      }
      rememberGroups(remembered);
    });
    tree.append(group);
  }
}

function setGroupOpen(group, open) {
  group.classList.toggle("open", open);
  group.querySelector(".ws").setAttribute("aria-expanded", String(open));
  group.querySelector(".group-body").hidden = !open;
}

async function loadGroup(workspace, body) {
  if (!body.childElementCount) body.append(make("p", "ws-empty", "Loading\u2026"));
  body.dataset.loaded = "1";
  let sessions;
  try {
    ({ sessions } = await api(`/api/workspaces/${workspace.id}/sessions`));
  } catch (error) {
    delete body.dataset.loaded;
    body.replaceChildren(make("p", "ws-empty", `Could not load chats: ${error.message}`));
    return;
  }
  const current = sessions.find((session) => session.session_id === state.session?.session_id);
  if (current) {
    state.session = current;
    el("thread-title").textContent = chatTitle(current);
  }
  if (!sessions.length) {
    body.replaceChildren(make("p", "ws-empty", "No chats yet."));
    return;
  }
  renderThreads(body, sessions, workspace);
}

/* After a turn: the chat may have been named, and the order has changed. */
function reloadGroup(workspaceId) {
  const workspace = state.workspaces.find((item) => item.id === workspaceId);
  const body = document.querySelector(`.group[data-workspace-id="${workspaceId}"] .group-body`);
  if (workspace && body?.dataset.loaded) loadGroup(workspace, body);
}

function renderThreads(body, sessions, workspace) {
  const showAll = body.dataset.all === "1";
  body.replaceChildren(
    ...sessions.slice(0, showAll ? undefined : THREADS_SHOWN)
      .map((session) => threadButton(session, workspace)),
  );
  if (!showAll && sessions.length > THREADS_SHOWN) {
    const more = make("button", "more", `Show all ${sessions.length}`);
    more.addEventListener("click", () => {
      body.dataset.all = "1";
      renderThreads(body, sessions, workspace);
    });
    body.append(more);
  }
  applyFilter();
  paintDots();
}

function threadButton(session, workspace) {
  const title = chatTitle(session);
  const button = make(
    "button", "thread",
    make("span", "dot"),
    make("span", "label", title),
    make("span", "when", relativeTime(session.updated_at)),
  );
  button.dataset.sessionId = session.session_id;
  button.dataset.search = `${title} ${session.last_user_prompt} ${workspace.name}`.toLowerCase();
  button.title = session.last_user_prompt || title;
  button.setAttribute("aria-current", String(session.session_id === state.session?.session_id));
  button.addEventListener("click", () => openSession(session, workspace));
  return button;
}

const DOT_LABELS = { waiting: "Needs your permission", running: "Working", done: "Finished" };

function paintDots() {
  const waiting = new Set(state.approvals.map((item) => item.session_id));
  for (const button of document.querySelectorAll(".thread")) {
    const id = button.dataset.sessionId;
    const mark = waiting.has(id) ? "waiting"
      : state.runningChats.has(id) ? "running"
      : state.finishedChats.has(id) ? "done" : "";
    const dot = button.querySelector(".dot");
    if (mark) {
      dot.dataset.state = mark;
      dot.role = "img";
      dot.title = dot.ariaLabel = DOT_LABELS[mark];
    } else {
      delete dot.dataset.state;
      for (const name of ["role", "title", "aria-label"]) dot.removeAttribute(name);
    }
  }
}

function relativeTime(stamp) {
  if (!stamp) return "";
  const then = Date.parse(stamp);
  if (Number.isNaN(then)) return "";
  const seconds = Math.max(0, (Date.now() - then) / 1000);
  if (seconds < 90) return "now";
  const minutes = seconds / 60;
  if (minutes < 60) return `${Math.round(minutes)}m`;
  const hours = minutes / 60;
  if (hours < 24) return `${Math.round(hours)}h`;
  const days = hours / 24;
  if (days < 7) return `${Math.round(days)}d`;
  return new Date(then).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

function onFilter() {
  // A search has to cover the projects that were never opened, too.
  if (el("filter").value.trim()) {
    for (const workspace of state.workspaces) {
      const body = document.querySelector(`.group[data-workspace-id="${workspace.id}"] .group-body`);
      if (body && !body.dataset.loaded) loadGroup(workspace, body);
    }
  }
  applyFilter();
}

function applyFilter() {
  const needle = el("filter").value.trim().toLowerCase();
  const remembered = openGroups();
  for (const group of document.querySelectorAll(".group")) {
    let visible = 0;
    for (const button of group.querySelectorAll(".thread")) {
      button.hidden = Boolean(needle) && !button.dataset.search.includes(needle);
      if (!button.hidden) visible += 1;
    }
    group.hidden = Boolean(needle) && visible === 0;
    setGroupOpen(group, needle ? visible > 0 : remembered.has(group.dataset.workspaceId));
  }
}

/* --- a new chat --------------------------------------------------------- *
 *
 * Only the empty page. The chat itself is created by the first message, so
 * pressing the button and changing your mind leaves nothing behind.
 */

function startChat(workspace = state.workspace || state.workspaces[0]) {
  if (!workspace) { addWorkspace(""); return; }
  selectWorkspace(workspace);
  closeMobileRail();
  el("prompt").focus();
}

async function openWorkspace(workspace) {
  selectWorkspace(workspace);
  const group = document.querySelector(`.group[data-workspace-id="${workspace.id}"]`);
  if (!group) return;
  const body = group.querySelector(".group-body");
  setGroupOpen(group, true);
  if (!body.dataset.loaded) await loadGroup(workspace, body);
}

function selectWorkspace(workspace, updateHistory = true) {
  beginSelection();
  el("main").classList.remove("no-project");
  state.workspace = workspace;
  state.session = null;
  state.base = "";
  rememberGroups(openGroups().add(workspace.id));
  markCurrent();
  showHead("New chat", workspace);
  el("prompt").value = state.drafts.get(draftKey()) || "";
  el("prompt").disabled = false;
  el("conversation").replaceChildren(welcome(`What should we do in ${workspace.name}?`));
  setHome(true);
  autoGrow();
  updateButtons();
  panelProject();
  if (updateHistory) rememberLocation(workspace.id, "");
}

function showNoProjects() {
  const block = welcome("Add a project to start");
  const pick = make("button", "btn primary", "Add your first project");
  pick.addEventListener("click", () => addWorkspace(""));
  block.append(make("p", "", "Shamsu works inside one folder at a time, on this computer."), pick);
  el("conversation").replaceChildren(block);
  setHome(true);
  el("main").classList.add("no-project");
}

function welcome(title) {
  return make("div", "welcome", make("h2", "", title));
}

function setHome(home) {
  el("main").classList.toggle("home", home);
}

function showHead(title, workspace) {
  el("thread-title").textContent = title;
  el("thread-sub").textContent = workspace.name;
  el("thread-sub").title = workspace.path;
}

function markCurrent() {
  for (const button of document.querySelectorAll(".thread")) {
    button.setAttribute("aria-current", String(button.dataset.sessionId === state.session?.session_id));
  }
}

/* --- opening a chat ----------------------------------------------------- */

async function openSession(session, workspace, updateHistory = true) {
  const epoch = beginSelection();
  state.session = session;
  state.workspace = workspace;
  const base = `/api/workspaces/${workspace.id}/sessions/${session.session_id}`;
  state.base = base;
  state.finishedChats.delete(session.session_id);
  markCurrent();
  paintDots();
  renderApprovals();
  showHead(chatTitle(session), workspace);
  el("prompt").disabled = false;
  el("prompt").value = state.drafts.get(base) || "";
  autoGrow();
  updateButtons();
  const loading = make("p", "note", "Loading chat");
  el("conversation").replaceChildren(loading);
  setHome(false);
  panelProject();
  if (updateHistory) rememberLocation(workspace.id, session.session_id);
  try {
    const { messages, stream_cursor } = await api(`${base}/messages`);
    if (epoch !== state.selectionEpoch || base !== state.base) return;
    renderMessages(messages);
    state.streamCursor = stream_cursor;
    scrollToBottom(true);
    subscribe();
    refreshQueue();
    closeMobileRail();
    el("prompt").focus();
  } catch (error) {
    if (epoch !== state.selectionEpoch) return;
    loading.textContent = `Could not load this chat: ${error.message}`;
    const retry = make("button", "btn", "Try again");
    retry.addEventListener("click", () => openSession(session, workspace, false));
    el("conversation").append(retry);
  }
}

async function openById(workspaceId, sessionId, updateHistory = true) {
  const workspace = state.workspaces.find((item) => item.id === workspaceId);
  if (!workspace) return;
  if (!sessionId) { selectWorkspace(workspace, updateHistory); return; }
  try {
    const { sessions } = await api(`/api/workspaces/${workspace.id}/sessions`);
    const found = sessions.find((item) => item.session_id === sessionId);
    if (found) await openSession(found, workspace, updateHistory);
    else selectWorkspace(workspace, updateHistory);
  } catch (error) { notice(error.message, true); }
}

function renderMessages(messages) {
  const pane = el("conversation");
  pane.replaceChildren();
  // The server already decided what counts as conversation - see
  // `api.session_messages`. Filtering again here would be a second opinion
  // about which messages are real, and the two would drift.
  setHome(!messages.length);
  if (!messages.length) {
    pane.append(welcome(`What should we do in ${state.workspace.name}?`));
    return;
  }
  for (const message of messages) {
    if (message.role === "user") { pane.append(userBubble(message.content, message)); continue; }
    const turn = newTurn(message.turn_id);
    pane.append(turn);
    for (const step of message.steps || []) {
      if (step.kind === "tool") addStep(turn, { ...step, state: step.ok ? "done" : "failed" });
      else addNote(turn, step.text);
    }
    if (message.pending) {
      state.turnId = message.turn_id || "";
      startTurn(turn, Date.parse(message.timestamp));
    } else {
      setAnswer(turn, message.content);
      endTurn(turn, message.verdict);
    }
  }
}

function userBubble(text, info = {}) {
  const block = make("article", "msg user", make("div", "body", text || ""));
  if (info.turn_id) block.dataset.turnId = info.turn_id;
  // Said only when it came from somewhere OTHER than this page. The question a
  // reader has is "did I send this, or did it arrive from my phone?"
  if (info.source && info.source !== "web") {
    block.append(make("span", "from", `Sent from ${info.source === "cli" ? "the terminal" : info.source === "telegram" ? "Telegram" : info.source}`));
  }
  return block;
}

/* --- one turn ----------------------------------------------------------- *
 *
 * What Shamsu did, then what it said. The same block is built from history and
 * filled in live, so a chat looks identical whether or not you were watching.
 *
 * Steps are in plain words. The loop's own notes ("context is filling",
 * "model responded in 4s") are kept, folded under "Technical log": they are
 * how a strange run gets explained, and noise the rest of the time.
 */

// tool: [icon, done, doing, tried to]
const STEP_WORDS = {
  read_file: ["file", "Read", "Reading", "read"],
  read_symbol: ["file", "Read", "Reading", "read"],
  find_and_read: ["file", "Found and read", "Finding", "find"],
  search_and_read: ["search", "Searched for", "Searching for", "search for"],
  list_files: ["file", "Looked through the files", "Looking through the files", "list the files"],
  find_files: ["search", "Looked for files matching", "Looking for files matching", "find files matching"],
  search_files: ["search", "Searched for", "Searching for", "search for"],
  graph_search: ["search", "Searched the code for", "Searching the code for", "search the code for"],
  explain_symbol: ["search", "Looked up", "Looking up", "look up"],
  history_search: ["chat", "Searched earlier chats", "Searching earlier chats", "search earlier chats"],
  write_file: ["edit", "Wrote", "Writing", "write"],
  append_file: ["edit", "Added to", "Adding to", "add to"],
  patch_file: ["edit", "Edited", "Editing", "edit"],
  read_and_patch: ["edit", "Edited", "Editing", "edit"],
  replace_symbol: ["edit", "Edited", "Editing", "edit"],
  move_file: ["edit", "Moved", "Moving", "move"],
  delete_file: ["close", "Deleted", "Deleting", "delete"],
  create_and_run: ["term", "Wrote and ran", "Writing and running", "write and run"],
  run_command: ["term", "Ran", "Running", "run"],
  run_tests: ["term", "Ran the tests", "Running the tests", "run the tests"],
  check_page: ["web", "Checked the page", "Checking the page", "check the page"],
  git_status: ["file", "Checked what changed", "Checking what changed", "check what changed"],
  git_diff: ["file", "Looked at the changes", "Looking at the changes", "look at the changes"],
  git_log: ["file", "Looked at the history", "Looking at the history", "look at the history"],
  web_search: ["web", "Searched the web", "Searching the web", "search the web"],
  fetch_url: ["web", "Opened a web page", "Opening a web page", "open a web page"],
  ask_user: ["chat", "Asked you a question", "Asking you a question", "ask you a question"],
  use_skill: ["book", "Read a project guide", "Reading a project guide", "read a project guide"],
  memory_remember: ["book", "Saved a note", "Saving a note", "save a note"],
  memory_load: ["book", "Read its notes", "Reading its notes", "read its notes"],
  memory_list: ["book", "Read its notes", "Reading its notes", "read its notes"],
  memory_forget: ["book", "Removed a note", "Removing a note", "remove a note"],
  select_category: ["gear", "Picked its tools", "Picking its tools", "pick its tools"],
  contract_create: ["check", "Wrote a checklist", "Writing a checklist", "write a checklist"],
  contract_from_plan: ["check", "Wrote a checklist", "Writing a checklist", "write a checklist"],
  contract_from_spec: ["check", "Wrote a checklist", "Writing a checklist", "write a checklist"],
  contract_status: ["check", "Went over the checklist", "Going over the checklist", "go over the checklist"],
  contract_assert_pass: ["check", "Ticked off a checklist item", "Ticking off a checklist item", "tick off a checklist item"],
  contract_assert_fail: ["check", "Marked a checklist item as failed", "Marking a checklist item", "mark a checklist item"],
  contract_assert_skip: ["check", "Skipped a checklist item", "Skipping a checklist item", "skip a checklist item"],
};

function newTurn(turnId = "") {
  const summary = make("summary", "", icon("chev", "chev"), make("span", "sum", ""));
  const tech = make("details", "tech", make("summary", "", "Technical log"), make("ul"));
  tech.hidden = true;
  const steps = make("details", "steps", summary, make("ol", "step-list"), tech);
  const turn = make("article", "msg assistant", steps, make("div", "body"));
  turn.dataset.turnId = turnId;
  return turn;
}

function findTurn(turnId) {
  return [...document.querySelectorAll(".msg.assistant")].find((node) => node.dataset.turnId === turnId);
}

function liveTurn() {
  let turn = findTurn(state.turnId);
  if (!turn) {
    dropWelcome();
    turn = newTurn(state.turnId);
    el("conversation").append(turn);
  }
  return turn;
}

function startTurn(turn, startedAt) {
  turn.startedAt = Number.isFinite(startedAt) ? startedAt : Date.now();
  turn.dataset.running = "true";
  turn.querySelector(".steps").open = true;
  turn.querySelector(".tech").open = state.verbose;
  tickTurn();
}

function tickTurn() {
  const turn = document.querySelector('.msg.assistant[data-running="true"]');
  if (!turn) return;
  const waiting = state.approvals.some((item) => item.session_id === state.session?.session_id);
  const seconds = Math.max(0, Math.floor((Date.now() - turn.startedAt) / 1000));
  turn.querySelector(".sum").textContent = waiting
    ? "Waiting for your permission"
    : `Working for ${duration(seconds)}`;
}

function duration(seconds) {
  return seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
}

/* "done in 12s - 1 file changed - steered 2 times" is written for every
   surface at once. Here it becomes a sentence; how often the loop corrected
   the model goes to the technical log. */
function readVerdict(verdict) {
  const [head, ...rest] = (verdict || "").split(" - ");
  const technical = rest.filter((part) => /^(steered|context trimmed)/.test(part));
  const plain = rest
    .filter((part) => !technical.includes(part))
    .map((part) => part.replace(/tool call(s?) failed/, "step$1 failed"));
  const time = head.match(/^(done in|stopped after) (.+)$/);
  const start = time ? `${time[1] === "done in" ? "Worked for" : "Stopped after"} ${time[2]}` : sentence(head);
  return {
    text: [start, ...plain].join(", "),
    bad: !time || time[1] !== "done in" || plain.some((part) => /failed|not allowed|cut off/.test(part)),
    technical,
  };
}

const sentence = (text) => text.charAt(0).toUpperCase() + text.slice(1);

function endTurn(turn, verdict) {
  delete turn.dataset.running;
  const steps = turn.querySelector(".steps");
  for (const step of turn.querySelectorAll('.step[data-state="doing"]')) step.remove();
  const read = readVerdict(verdict);
  read.technical.forEach((text) => addNote(turn, text));
  turn.querySelector(".sum").textContent = verdict ? read.text : "What Shamsu did";
  steps.classList.toggle("bad", Boolean(verdict) && read.bad);
  steps.open = false;
  // A plain question and answer has nothing to unfold.
  steps.hidden = !turn.querySelector(".step") && !(verdict && read.bad);
}

function setAnswer(turn, text) {
  const body = turn.querySelector(".body");
  body.replaceChildren();
  if (text) renderMarkdown(body, withoutErrorType(text));
}

// "ConnectionError: Ollama is not running" - the first word helps nobody here.
const withoutErrorType = (text) => text.replace(/^[A-Z]\w*Error: /, "");

function addNote(turn, text) {
  if (!text) return;
  const tech = turn.querySelector(".tech");
  tech.hidden = false;
  tech.querySelector("ul").append(make("li", "", text));
}

function addStep(turn, step) {
  const row = stepRow(step);
  const doing = turn.querySelector('.step[data-state="doing"]');
  if (doing) doing.replaceWith(row);
  else turn.querySelector(".step-list").append(row);
}

function stepRow(step) {
  const [glyph, done, doing, tried] = STEP_WORDS[step.tool]
    || ["term", `Used ${step.tool || "a tool"}`, `Using ${step.tool || "a tool"}`, `use ${step.tool || "a tool"}`];
  const failed = step.state === "failed";
  const words = step.state === "doing" ? doing : failed ? `Tried to ${tried}` : done;
  const text = make("span", "step-text", words);
  if (step.target) text.append(" ", make("span", "mono", step.target));

  const side = make("span", "step-side");
  const rows = step.diff ? parseDiff(step.diff) : [];
  const added = rows.filter((line) => line.kind === "add").length;
  const removed = rows.filter((line) => line.kind === "del").length;
  if (failed) side.append(/denied|not allowed/i.test(step.detail || "") ? "Not allowed" : "Failed");
  else if (rows.length) {
    if (added) side.append(make("span", "plus", `+${added}`));
    if (added && removed) side.append(" ");
    if (removed) side.append(make("span", "minus", `-${removed}`));
  } else if (step.ms >= 1000) side.append(duration(Math.round(step.ms / 1000)));

  const line = make(rows.length ? "summary" : "div", "step-row",
    step.state === "doing" ? make("span", "spinner") : icon(glyph), text, side);
  const item = make("li", failed ? "step failed" : "step");
  item.dataset.state = step.state;
  item.append(rows.length ? make("details", "", line, diffView(rows, step.target)) : line);
  // The rest of the message is advice written for the model, not for you.
  if (failed && step.detail) item.append(make("p", "step-why", step.detail.split(/(?<=[.!?])\s/)[0]));
  return item;
}

/* --- diffs -------------------------------------------------------------- */

function parseDiff(text) {
  const rows = [];
  let before = 0, after = 0;
  for (const line of text.split("\n")) {
    const hunk = line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
    if (hunk) {
      if (rows.length) rows.push({ kind: "gap", text: "\u22ef" });
      before = Number(hunk[1]); after = Number(hunk[2]);
    } else if (!rows.length && !before && !after) {
      continue; // the "--- / +++" heading, before the first hunk
    } else if (line.startsWith("+")) rows.push({ kind: "add", num: after++, text: line.slice(1) });
    else if (line.startsWith("-")) rows.push({ kind: "del", num: before++, text: line.slice(1) });
    else if (line.startsWith(" ")) { rows.push({ kind: "same", num: after++, text: line.slice(1) }); before += 1; }
    else if (line) rows.push({ kind: "gap", text: line });
  }
  markChangedWords(rows);
  return rows;
}

/* A line replaced by a similar line: mark only the part that differs. */
function markChangedWords(rows) {
  for (let i = 0; i < rows.length; i += 1) {
    if (rows[i].kind !== "del") continue;
    let mid = i;
    while (rows[mid]?.kind === "del") mid += 1;
    let end = mid;
    while (rows[end]?.kind === "add") end += 1;
    if (end - mid === mid - i) {
      for (let k = 0; k < mid - i; k += 1) {
        const a = rows[i + k], b = rows[mid + k];
        const short = Math.min(a.text.length, b.text.length);
        let head = 0, tail = 0;
        while (head < short && a.text[head] === b.text[head]) head += 1;
        while (tail < short - head && a.text.at(-1 - tail) === b.text.at(-1 - tail)) tail += 1;
        if ((head + tail) * 2 > short) for (const row of [a, b]) row.mark = [head, row.text.length - tail];
      }
    }
    i = end - 1;
  }
}

function diffView(rows, path) {
  const view = make("div", "diff");
  view.tabIndex = 0;
  view.setAttribute("aria-label", "Changes");
  view.setAttribute("role", "group");
  for (const row of rows) {
    if (row.kind === "gap") { view.append(make("div", "gap", row.text)); continue; }
    const sign = { add: "+", del: "-", same: " " }[row.kind];
    const code = make("span", "", ...colourCode(row.text, path));
    const [from, to] = row.mark || [0, 0];
    if (to > from) markRange(code, from, to);
    view.append(make("div", row.kind, make("span", "num", String(row.num)), `${sign} `, code));
  }
  return view;
}

/* --- live events -------------------------------------------------------- */

function subscribe() {
  if (state.stream) state.stream.close();
  const base = state.base;
  const epoch = state.selectionEpoch;
  const cursor = Number.isSafeInteger(state.streamCursor) ? `&after=${state.streamCursor}` : "";
  const stream = new EventSource(`${base}/stream?t=${encodeURIComponent(state.token)}${cursor}`);
  state.stream = stream;
  stream.onopen = () => {
    if (epoch === state.selectionEpoch) setConnection("Connected");
  };
  stream.onmessage = (event) => {
    if (epoch !== state.selectionEpoch || base !== state.base) return;
    try { handleEvent(JSON.parse(event.data)); } catch { /* A malformed event cannot switch sessions. */ }
  };
  stream.onerror = () => {
    if (epoch === state.selectionEpoch) setConnection("Reconnecting", true);
  };
}

function handleEvent(event) {
  if (event.turn_id) state.turnId = event.turn_id;
  const data = event.data || {};
  const wasAtBottom = isAtBottom();
  let worthSeeing = true;

  switch (event.kind) {
    case "turn.start": {
      dropWelcome();
      if (event.text) {
        const pending = state.pendingPrompts.find((item) => item.base === state.base && item.text === event.text && !item.echoed);
        const existing = event.turn_id && [...document.querySelectorAll(".msg.user")].some((node) => node.dataset.turnId === event.turn_id);
        if (pending) {
          pending.echoed = true;
          pending.node.classList.remove("pending");
          pending.node.dataset.turnId = event.turn_id || "";
        } else if (!existing) el("conversation").append(userBubble(event.text, event));
      }
      startTurn(liveTurn());
      setRunning(true);
      reloadGroup(state.workspace.id);
      break;
    }
    case "activity":
      addNote(liveTurn(), event.text);
      worthSeeing = false;
      break;
    case "tool.call":
      addStep(liveTurn(), { tool: data.tool, target: data.summary, state: "doing" });
      break;
    case "tool.result":
      addStep(liveTurn(), {
        tool: data.tool, target: data.target, ms: data.duration_ms, diff: data.diff,
        detail: data.message, state: data.ok ? "done" : "failed",
      });
      if (data.diff || data.tool === "run_command") loadChanges();
      break;
    case "error":
      liveTurn().querySelector(".body").append(make("p", "problem", withoutErrorType(event.text)));
      break;
    case "status":
      showMemory(data);
      worthSeeing = false;
      break;
    case "assistant":
      if (event.text) setAnswer(liveTurn(), event.text);
      break;
    case "turn.end":
      setRunning(false);
      endTurn(liveTurn(), event.text);
      state.pendingPrompts = state.pendingPrompts.filter((item) => !item.echoed);
      refreshQueue();
      reloadGroup(state.workspace.id);
      loadChanges();
      break;
    default:
      return;
  }

  if (wasAtBottom) scrollToBottom(false);
  else if (worthSeeing) { state.pendingNew = true; updateJump(); }
}

function dropWelcome() {
  el("conversation").querySelector(".welcome")?.remove();
  setHome(false);
}

function setRunning(running) {
  state.running = running;
  if (!running) el("stop").disabled = false;
  updateButtons();
  paintBusy();
}

/* Stop while it works, Send once there is something to send - a message sent
   during a run waits its turn, so both can be useful at the same time. */
function updateButtons() {
  const typed = Boolean(el("prompt").value.trim());
  el("stop").hidden = !state.running;
  el("send").hidden = state.running && !typed;
  el("send").disabled = state.sending || el("prompt").disabled || !typed;
}

function showMemory(data) {
  if (typeof data.ctx_pct !== "number") return;
  const chip = el("memory-used");
  chip.hidden = false;
  chip.style.setProperty("--used", `${Math.min(100, data.ctx_pct)}%`);
  chip.lastElementChild.textContent = `${data.ctx_pct}%`;
  const speed = data.tokens_per_second > 0 ? `. ${Math.round(data.tokens_per_second)} tokens per second` : "";
  chip.title = `Chat memory used: ${data.ctx_pct}%${speed}`;
}

async function stopRun() {
  const base = state.base;
  if (!base) return;
  el("stop").disabled = true;
  try {
    const { stopped } = await post(`${base}/stop`, {});
    if (!stopped) {
      notice("This run was started somewhere else. Stop it there.", true);
      el("stop").disabled = false;
    }
  } catch (error) { notice(error.message, true); el("stop").disabled = false; }
}

/* --- sending ------------------------------------------------------------ */

async function send(event) {
  event.preventDefault();
  if (state.sending) return;
  const box = el("prompt");
  const text = box.value.trim();
  if (!text) return;
  if (text.startsWith("/") && (await runCommand(text))) { box.value = ""; autoGrow(); return; }
  if (!state.workspace) { addWorkspace(""); return; }
  const intendedWorkspace = state.workspace.id;
  const intendedBase = state.base;
  if (state.creatingSession) await state.creatingSession;
  if (state.workspace?.id !== intendedWorkspace || (intendedBase && state.base !== intendedBase)) return;
  if (!state.base) await newThread("");
  if (state.workspace?.id !== intendedWorkspace) return;
  if (!state.base) return;
  const base = state.base;
  const epoch = state.selectionEpoch;
  state.sending = true;
  el("send").setAttribute("aria-busy", "true");
  box.value = "";
  state.drafts.delete(base);
  state.drafts.delete(`new:${intendedWorkspace}`);
  autoGrow();
  updateButtons();
  el("palette").hidden = true;
  dropWelcome();
  const node = userBubble(text);
  node.classList.add("pending");
  el("conversation").append(node);
  const pending = { text, base, node, echoed: false };
  state.pendingPrompts.push(pending);
  scrollToBottom(false);
  try {
    const result = await post(`${base}/prompt`, { text });
    if (epoch === state.selectionEpoch && result.queued) notice("Added to the queue. It starts when the current task ends.");
  } catch (error) {
    if (pending.echoed) return;
    node.classList.remove("pending"); node.classList.add("failed");
    const retry = make("button", "btn", "Send again");
    retry.addEventListener("click", () => {
      if (state.base !== base) return;
      node.remove(); box.value = text; send({ preventDefault() {} });
    });
    node.append(retry);
    state.pendingPrompts = state.pendingPrompts.filter((item) => item !== pending);
    if (epoch === state.selectionEpoch) { if (!box.value) box.value = text; notice(`Could not send: ${error.message}`, true); }
  } finally {
    state.sending = false;
    el("send").removeAttribute("aria-busy");
    updateButtons();
    if (base === state.base) refreshQueue();
  }
}

function notice(message, bad, action) {
  const button = el("toast-action");
  button.hidden = !action;
  if (action) { button.textContent = action[0]; button.onclick = () => { el("toast").hidden = true; action[1](); }; }
  el("toast-text").textContent = message;
  el("toast").classList.toggle("bad", Boolean(bad));
  el("toast").hidden = false;
  clearTimeout(notice.timer);
  // A problem stays until it is dismissed; good news does not need reading twice.
  if (!bad) notice.timer = setTimeout(() => { el("toast").hidden = true; }, action ? 12000 : 5000);
}

function autoGrow() {
  const box = el("prompt");
  box.style.height = "auto";
  box.style.height = `${box.scrollHeight}px`;
}

/* --- the queue ---------------------------------------------------------- */

async function refreshQueue() {
  const base = state.base;
  if (!base) return;
  let payload;
  try { payload = await api(`${base}/queue`); } catch { return; }
  if (base !== state.base) return;
  const strip = el("queue-strip");
  strip.replaceChildren();
  strip.hidden = payload.queued.length === 0;
  for (const item of payload.queued) {
    const drop = make("button", "icon-btn", icon("close"));
    drop.title = drop.ariaLabel = "Remove from queue";
    drop.addEventListener("click", async () => {
      try {
        await post(`${base}/cancel`, { queue_id: item.queue_id });
        const sent = state.pendingPrompts.findLast((one) => one.base === base && one.text === item.text && !one.echoed);
        sent?.node.remove();
        state.pendingPrompts = state.pendingPrompts.filter((one) => one !== sent);
        if (base === state.base) refreshQueue();
      }
      catch (error) { notice(error.message, true); }
    });
    strip.append(make("div", "queued", make("span", "", `Next: ${item.text}`), drop));
  }
  setRunning(Boolean(payload.running_on));
}

/* --- permissions -------------------------------------------------------- *
 *
 * Asked right above the message box, where you are already looking. "Always
 * allow" is not offered: everything that asks here is a command, a delete, a
 * search or an outside tool, and `safety/commands.py` never lets those be
 * remembered.
 */

async function pollApprovals() {
  let payload;
  try {
    payload = await api("/api/approvals");
  } catch {
    return;
  }
  // Anything answered elsewhere - the phone and the terminal can answer the
  // same question - drops off here, so nobody answers it twice.
  state.approvals = payload.approvals;
  renderApprovals();
  noteRunning(payload.running || []);
  tickTurn();
  document.title = state.approvals.length ? "Permission needed - Shamsu" : "Shamsu";
}

function noteRunning(running) {
  const now = new Map(running.map((item) => [item.session_id, item.workspace_id]));
  for (const [id, workspaceId] of state.runningChats) {
    if (now.has(id) || id === state.session?.session_id) continue;
    state.finishedChats.add(id);
    reloadGroup(workspaceId);
  }
  state.runningChats = now;
  paintDots();
  paintBusy();
}

function renderApprovals() {
  const here = state.session?.session_id || "";
  const key = `${here}|${state.approvals.map((item) => item.approval_id).join()}`;
  if (key === state.approvalsShown) return;
  state.approvalsShown = key;
  el("panel-alert").hidden = !state.approvals.length;
  const wasAtBottom = isAtBottom();
  el("approval-list").replaceChildren(...state.approvals.map(approvalCard));
  if (wasAtBottom) scrollToBottom(true);
}

const APPROVAL_TITLES = {
  run_command: "Allow this command?",
  file_delete: "Delete this file?",
  file_edit: "Allow this change?",
  file_write: "Allow this change?",
  web_search: "Allow this web search?",
  mcp_tool: "Allow this outside tool?",
};

function approvalCard(approval) {
  const head = make("header", "", make("h3", "", APPROVAL_TITLES[approval.action_type] || "Allow this?"));
  if (approval.risk_level) head.append(make("span", "risk", `${sentence(approval.risk_level)} risk`));
  const card = make("section", "approval", head);
  card.id = `approval-${approval.approval_id}`;

  if (approval.session_id && approval.session_id !== state.session?.session_id) {
    const project = state.workspaces.find((item) => item.id === approval.workspace_id);
    const open = make("button", "", "Open that chat");
    open.addEventListener("click", () => openById(approval.workspace_id, approval.session_id));
    card.append(make("p", "where", `From another chat in ${project?.name || approval.workspace || "another project"}. `, open));
  }

  const preview = approval.preview || "";
  const what = approval.description || approval.action_type || "";
  // "Run command: pytest" above a box holding "pytest" says it twice.
  if (what && what !== `Run command: ${preview}`) card.append(make("p", "what", what));
  if (preview) {
    const rows = /^@@ /m.test(preview) ? parseDiff(preview) : [];
    card.append(rows.length ? diffView(rows) : make("pre", "", preview));
  }

  const allow = make("button", "btn primary", "Allow once");
  const deny = make("button", "btn", "Deny");
  const lock = (locked) => { allow.disabled = deny.disabled = locked; };
  lock(state.deciding.has(approval.approval_id));
  for (const [button, decision] of [[allow, "allow"], [deny, "deny"]]) {
    button.addEventListener("click", async () => {
      state.deciding.add(approval.approval_id);
      lock(true);
      try {
        const result = await post(`/api/approvals/${approval.approval_id}`, { decision });
        if (!result.resolved) notice("Already answered somewhere else.");
        state.approvals = state.approvals.filter((item) => item.approval_id !== approval.approval_id);
        renderApprovals();
        paintDots();
        tickTurn();
        if (!state.approvals.length) el("prompt").focus();
      } catch (error) {
        notice(error.message, true);
        lock(false);
      } finally {
        state.deciding.delete(approval.approval_id);
      }
    });
  }
  card.append(make("div", "row", allow, deny));
  return card;
}

function onComposerKey(event) {
  if (event.isComposing || event.keyCode === 229) return;
  const matches = paletteMatches();
  const open = !el("palette").hidden && matches.length > 0;

  if (open && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
    event.preventDefault();
    const step = event.key === "ArrowDown" ? 1 : -1;
    state.paletteIndex = (state.paletteIndex + step + matches.length) % matches.length;
    refreshPalette();
    return;
  }
  if (open && (event.key === "Tab" || (event.key === "Enter" && !event.shiftKey))) {
    event.preventDefault();
    acceptCommand(matches[state.paletteIndex]);
    return;
  }
  if (event.key === "Escape" && open) {
    event.preventDefault();
    el("palette").hidden = true;
    return;
  }
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    el("composer").requestSubmit();
  }
}

/* --- sticky bottom ------------------------------------------------------ */

function isAtBottom() {
  const scroller = el("scroller");
  return scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <= BOTTOM_SLACK_PX;
}

function scrollToBottom(instant) {
  const scroller = el("scroller");
  const calm = instant || window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  scroller.scrollTo({ top: scroller.scrollHeight, behavior: calm ? "auto" : "smooth" });
  state.pendingNew = false;
  updateJump();
}

function updateJump() {
  el("jump").hidden = !state.pendingNew;
}

/* --- commands ----------------------------------------------------------- *
 *
 * A "/" at the START of the message box opens the list. Deliberately only at
 * the start: a path or a regex inside a message contains slashes, and popping
 * a menu over those would get in the way of exactly the text this tool is for.
 */

async function loadCommands() {
  try {
    ({ commands: state.commands } = await api("/api/commands"));
  } catch {
    state.commands = [];
  }
}

function paletteMatches() {
  const value = el("prompt").value;
  if (!value.startsWith("/") || value.includes("\n")) return [];
  const word = value.split(/\s+/)[0].toLowerCase();
  return state.commands.filter((command) => command.name.startsWith(word));
}

function refreshPalette() {
  const matches = paletteMatches();
  const palette = el("palette");
  palette.hidden = !matches.length;
  state.paletteIndex = Math.max(0, Math.min(state.paletteIndex, matches.length - 1));
  palette.replaceChildren(...matches.map((command, index) => {
    const row = make(
      "button", "cmd",
      make("span", "name", command.name),
      make("span", "args", command.args || ""),
      make("span", "help", command.help),
    );
    row.setAttribute("role", "option");
    row.setAttribute("aria-selected", String(index === state.paletteIndex));
    row.addEventListener("click", () => acceptCommand(command));
    return row;
  }));
}

function acceptCommand(command) {
  const box = el("prompt");
  // Commands that take an argument keep the cursor after a space, so you can
  // type the path or the title without retyping the command.
  box.value = command.args ? `${command.name} ` : "";
  box.focus();
  if (!command.args) runCommand(command.name);
  autoGrow();
  refreshPalette();
  updateButtons();
}

async function runCommand(line) {
  const [name, ...rest] = line.split(/\s+/);
  const argument = rest.join(" ").trim();
  switch (name) {
    case "/help":
      showHelp();
      return true;
    case "/settings":
      openSettings();
      return true;
    case "/threads":
      focusSearch();
      return true;
    case "/new":
      if (argument) await newThread(argument);
      else startChat();
      return true;
    case "/workspace":
      await addWorkspace(argument);
      return true;
    case "/queue":
      await refreshQueue();
      if (el("queue-strip").hidden) notice("Nothing is waiting in this chat.");
      return true;
    case "/approvals":
      await pollApprovals();
      if (!state.approvals.length) notice("Nothing needs your permission.");
      return true;
    default:
      return false;
  }
}

function showHelp() {
  dropWelcome();
  const list = make("ul");
  for (const command of state.commands) {
    list.append(make("li", "", make("code", "", `${command.name} ${command.args}`.trim()), ` ${command.help}`));
  }
  el("conversation").append(make("article", "msg assistant", make("div", "body", list)));
  scrollToBottom(false);
}

/* --- chats and projects ------------------------------------------------- */

async function newThread(title) {
  if (state.creatingSession) return state.creatingSession;
  const workspace = state.workspace || state.workspaces[0];
  if (!workspace) { addWorkspace(""); return; }
  const epoch = state.selectionEpoch;
  const task = (async () => {
    try {
      const { session } = await post(`/api/workspaces/${workspace.id}/sessions`, { title });
      await loadWorkspaces();
      if (state.workspace?.id !== workspace.id || epoch !== state.selectionEpoch) return;
      const freshWorkspace = state.workspaces.find((item) => item.id === workspace.id) || workspace;
      await openSession(session, freshWorkspace);
    } catch (error) { notice(`Could not start a chat: ${error.message}`, true); }
  })();
  state.creatingSession = task;
  try { await task; } finally { state.creatingSession = null; }
}

async function addWorkspace(path) {
  if (!path) {
    el("project-error").textContent = "";
    el("project-dialog").showModal();
    if (!state.runtime) await refreshRuntime();
    const root = state.runtime?.workspace_root;
    el("project-create").disabled = !root;
    el("project-create").parentElement.hidden = !root;
    el("project-help").textContent = root
      ? `Type a folder name. Projects live in ${root}.`
      : "Paste the full path of a folder on this computer.";
    return;
  }
  try {
    const { workspace } = await post("/api/workspaces", { path });
    await loadWorkspaces(); await openWorkspace(workspace); notice(`Added ${workspace.name}`);
  } catch (error) { notice(error.message, true); }
}

/* --- settings ------------------------------------------------------------ *
 *
 * The drawer opens on ONE cheap request. Everything that costs a round trip to
 * Ollama, to Telegram or to the control database loads afterwards and fills in,
 * because a settings page that hangs because a model server is down is a
 * settings page you cannot use to notice the model server is down.
 */

async function openSettings() {
  state.settingsFocus = document.activeElement;
  el("app").inert = true;
  el("drawer").hidden = false;
  el("close-settings").focus();
  renderTheme();
  refreshRuntime();
  try {
    renderSettings(await api("/api/settings"));
  } catch (error) {
    notice(error.message, true);
    return;
  }
  loadModels();
  loadTelegram();
  loadLocks();
}

function closeSettings() {
  el("drawer").hidden = true;
  el("app").inert = false;
  state.settingsFocus?.focus();
}

function renderSettings(settings) {
  el("set-model").textContent = settings.model || "No model chosen";
  renderContext(settings.context);
  renderVerbosity(settings.verbosity);
  el("set-telegram").textContent = settings.telegram.configured
    ? "Bot token saved"
    : "No bot token yet";
  fillList(el("set-tools"), settings.tools, (tool) => tool);
}

function renderContext(context) {
  const size = (tokens) => `${Math.round(tokens / 1024)}k`;
  const automatic = !context.saved && !context.env_override;
  el("ctx-buttons").replaceChildren(
    choice(automatic ? `Automatic (${size(context.max_ctx)})` : "Automatic", automatic, context.env_override, () =>
      saveSetting({ chat_max_ctx: null }, "Chat memory is automatic")),
    ...context.buckets.map((bucket) =>
      choice(size(bucket), !automatic && bucket === context.max_ctx, context.env_override, () =>
        saveSetting({ chat_max_ctx: bucket }, `Chat memory set to ${size(bucket)}`))),
  );
  el("ctx-env").hidden = !context.env_override;
  el("ctx-meter").textContent = context.last_window ? `The last message used ${context.pct}% of it.` : "";
}

const DETAIL_LABELS = { quiet: "Less", normal: "Normal", verbose: "Everything" };

function renderVerbosity(verbosity) {
  state.verbose = verbosity.level === "verbose";
  el("verb-buttons").replaceChildren(...verbosity.levels.map((level) =>
    choice(DETAIL_LABELS[level] || level, level === verbosity.level, false, () =>
      saveSetting({ verbosity: level }, "Detail saved"))));
}

function choice(label, pressed, disabled, onClick) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "choice";
  button.textContent = label;
  button.setAttribute("aria-pressed", String(pressed));
  button.disabled = Boolean(disabled);
  button.addEventListener("click", onClick);
  return button;
}

function fillList(list, items, label) {
  list.replaceChildren();
  for (const item of items) {
    const row = document.createElement("li");
    row.textContent = label(item);
    list.append(row);
  }
}

async function saveSetting(change, message) {
  try {
    renderSettings(await post("/api/settings", change));
    notice(message);
  } catch (error) {
    notice(error.message, true);
  }
}

/* --- models -------------------------------------------------------------- */

async function loadModels() {
  let models;
  try {
    models = await api("/api/models");
  } catch (error) {
    el("model-source").textContent = error.message;
    return;
  }
  el("set-model").textContent = models.effective || "No model chosen";
  el("model-source").textContent = models.server_running
    ? sentence(models.source_label)
    : `Cannot reach Ollama at ${models.base_url}`;
  // A project's own setting outranks anything chosen here. Saying so is the
  // difference between a picker that looks broken and one that is outranked.
  el("model-shadow").hidden = !models.workspace_pin_shadows;

  const chosenHere = models.source === "install";
  for (const [id, fallback] of [
    ["model-pick", models.source === "env" ? models.effective : "Best for this computer"],
    ["model-quick", chosenHere ? "Best for this computer" : models.effective || "Choose a model"],
  ]) {
    const pick = el(id);
    pick.replaceChildren(option("", fallback), ...models.models
      .filter((model) => chosenHere || id === "model-pick" || model.name !== models.effective)
      .map((model) => option(model.name, model.installed ? model.name : `${model.name} (not downloaded)`)));
    pick.value = chosenHere ? models.effective : "";
    pick.disabled = models.source === "env";
    pick.hidden = false;
  }
  renderOllama(models);
}

function option(value, label) {
  const item = document.createElement("option");
  item.value = value;
  item.textContent = label;
  return item;
}

async function saveModel(chosen) {
  try {
    renderSettings(await post("/api/settings", { model: chosen || null }));
    notice(chosen ? `Now using ${chosen}` : "Using the best model for this computer");
  } catch (error) {
    notice(error.message, true);
  }
  await Promise.all([loadModels(), refreshRuntime()]);
}

async function downloadModel() {
  el("model-download").disabled = true;
  try { await post("/api/runtime/model"); await refreshRuntime(); }
  catch (error) { el("model-download-status").textContent = error.message; el("model-download").disabled = false; }
}

/* --- ollama -------------------------------------------------------------- */

function renderOllama(models) {
  el("ol-state").textContent = models.server_running
    ? `Running at ${models.base_url}`
    : `Not reachable at ${models.base_url}`;
  el("ol-loaded").textContent = models.loaded.length
    ? `In use by ${models.loaded.join(", ")}`
    : "No model loaded";
  el("ol-unload").disabled = !models.loaded.length;
}

async function unloadModels() {
  try {
    const { unloaded } = await post("/api/ollama/unload", {});
    notice(unloaded.length ? `Unloaded ${unloaded.join(", ")}` : "Shamsu had no model loaded");
    await loadModels();
  } catch (error) {
    notice(error.message, true);
  }
}

/* --- telegram ------------------------------------------------------------ */

async function loadTelegram() {
  let telegram;
  try {
    ({ telegram } = await api("/api/telegram"));
  } catch (error) {
    el("tg-run").textContent = error.message;
    return;
  }
  state.telegram = telegram;
  renderTelegram(telegram);
}

function renderTelegram(telegram) {
  el("set-telegram").textContent = telegram.configured
    ? "Bot token saved"
    : "No bot token yet";

  el("tg-run").textContent = telegram.running
    ? `Running${telegram.is_this_process ? "" : ` in another Shamsu window (process ${telegram.owner_pid})`}`
    : "Not running";

  const facts = el("tg-facts");
  facts.replaceChildren();
  // Stated, not detected: SHAMSU only ever long-polls, and leaving that
  // ambiguous is how a registered webhook went unnoticed.
  addFact(facts, "Transport", telegram.transport);
  addFact(facts, "Project", telegram.workspace || "not started yet");
  addFact(facts, "Paired", String(telegram.paired_count));
  addFact(facts, "Sent", String(telegram.messages_sent));
  addFact(facts, "Failures", String(telegram.send_failures));
  if (telegram.last_error) addFact(facts, "Last error", telegram.last_error);

  el("tg-start").disabled = !telegram.configured || telegram.running;
  el("tg-stop").disabled = !telegram.running || !telegram.is_this_process;
  el("tg-test").disabled = !telegram.configured;

  fillWorkspacePicker(telegram.workspace);
  renderPairings(telegram.pairings || []);
}

function addFact(list, name, value) {
  const key = document.createElement("dt");
  key.textContent = name;
  const detail = document.createElement("dd");
  detail.textContent = value;
  list.append(key, detail);
}

function fillWorkspacePicker(current) {
  const pick = el("tg-workspace");
  pick.replaceChildren();
  for (const workspace of state.workspaces) {
    pick.append(option(workspace.id, workspace.name));
    if (workspace.path === current) pick.value = workspace.id;
  }
}

function renderPairings(pairings) {
  const list = el("tg-pairings");
  list.replaceChildren();
  if (!pairings.length) {
    const empty = document.createElement("li");
    empty.className = "note";
    empty.textContent = "No devices paired yet";
    list.append(empty);
    return;
  }
  for (const pairing of pairings) {
    const row = document.createElement("li");
    const who = document.createElement("span");
    who.textContent = `${pairing.display_name || pairing.user_id} (${pairing.permission_level})`;
    const drop = document.createElement("button");
    drop.type = "button";
    drop.className = "btn";
    drop.textContent = "Unpair";
    drop.addEventListener("click", () => unpair(pairing.user_id));
    row.append(who, drop);
    list.append(row);
  }
}

async function startBot() {
  try {
    const payload = await post("/api/telegram/start", {});
    renderTelegram(payload.telegram);
    notice(payload.detail || "Bot started");
  } catch (error) {
    notice(error.message, true);
    loadTelegram();
  }
}

async function stopBot() {
  try {
    const { telegram } = await post("/api/telegram/stop", {});
    renderTelegram(telegram);
    notice("Bot stopped");
  } catch (error) {
    notice(error.message, true);
  }
}

async function bindBot() {
  const workspace_id = el("tg-workspace").value;
  if (!workspace_id) return;
  try {
    const payload = await post("/api/telegram/bind", { workspace_id });
    renderTelegram(payload.telegram);
    notice("The bot now works on this project");
  } catch (error) {
    notice(error.message, true);
  }
}

async function testBot() {
  try {
    const { probe } = await post("/api/telegram/test", {});
    renderProbe(probe);
  } catch (error) {
    notice(error.message, true);
  }
}

function renderProbe(probe) {
  const line = el("tg-webhook");
  if (!probe.ok) {
    line.hidden = false;
    line.textContent = `Telegram refused: ${probe.error}`;
    el("tg-fix").hidden = true;
    return;
  }
  if (probe.webhook_blocks_polling) {
    // The failure this whole panel exists for: getUpdates returns 409 while a
    // webhook stands, the poll loop retries forever, and the bot looks fine.
    line.hidden = false;
    line.textContent =
      `A webhook is registered (${probe.webhook_url}), so long polling cannot ` +
      `receive anything. ${probe.pending_updates} update(s) are waiting.`;
    el("tg-fix").hidden = false;
    return;
  }
  line.hidden = false;
  line.textContent = `@${probe.bot_username} answered, no webhook registered.`;
  el("tg-fix").hidden = true;
}

async function deleteWebhook() {
  try {
    const payload = await post("/api/telegram/webhook/delete", {});
    notice(payload.message);
    if (payload.probe && payload.probe.ok) renderProbe(payload.probe);
    loadTelegram();
  } catch (error) {
    notice(error.message, true);
  }
}

async function pairDevice() {
  try {
    const { pairing } = await post("/api/telegram/pairings", {});
    const slot = el("tg-code");
    slot.hidden = false;
    slot.textContent = pairing.code;
    notice("Send this code to the bot within 5 minutes");
  } catch (error) {
    notice(error.message, true);
  }
}

async function unpair(userId) {
  try {
    const { pairings } = await post(`/api/telegram/pairings/${userId}/unpair`, {});
    renderPairings(pairings);
    notice("Device unpaired");
  } catch (error) {
    notice(error.message, true);
  }
}

async function saveTelegramToken() {
  const box = el("tg-token");
  const token = box.value.trim();
  if (!token) return;
  try {
    await post("/api/telegram", { token });
    box.value = "";
    notice("Bot token saved");
    loadTelegram();
  } catch (error) {
    notice(error.message, true);
  }
}

/* --- locks --------------------------------------------------------------- */

async function loadLocks() {
  let locks;
  try {
    locks = await api("/api/locks");
  } catch (error) {
    notice(error.message, true);
    return;
  }
  renderLocks(locks);
}

function renderLocks(locks) {
  const list = el("lock-list");
  list.replaceChildren();
  // The machine-wide slot is held by whichever chat below is running.
  const runs = locks.leases.filter((lease) => !lease.is_machine_slot);
  if (!runs.length) list.append(make("li", "note", "Nothing is running"));
  for (const run of runs) {
    list.append(make("li", "", make("span", "", `${shortPath(run.workspace)}, started from ${run.owner_surface}`)));
  }
}

function shortPath(path) {
  const parts = String(path).split(/[\\/]/).filter(Boolean);
  return parts.slice(-2).join("/") || path;
}

async function clearStaleLocks() {
  try {
    const locks = await post("/api/locks/clear-stale", {});
    renderLocks(locks);
    notice(locks.released ? `Cleared ${locks.released} stuck run${locks.released === 1 ? "" : "s"}` : "Nothing was stuck");
  } catch (error) {
    notice(error.message, true);
  }
}

/* --- look --------------------------------------------------------------- */

function renderTheme() {
  const chosen = document.documentElement.dataset.theme || "system";
  el("theme-buttons").replaceChildren(...[["system", "Same as computer"], ["light", "Light"], ["dark", "Dark"]]
    .map(([look, label]) => choice(label, look === chosen, false, () => {
      if (look === "system") delete document.documentElement.dataset.theme;
      else document.documentElement.dataset.theme = look;
      try { localStorage.setItem("shamsu-theme", look); } catch { /* It lasts until the page closes. */ }
      renderTheme();
    })));
}

/* --- sidebar on small screens -------------------------------------------- */

const narrow = window.matchMedia("(max-width: 759px)");

function toggleRail() {
  const app = el("app");
  const open = narrow.matches ? app.classList.toggle("rail-open") : !app.classList.toggle("rail-hidden");
  el("rail-toggle").setAttribute("aria-expanded", String(open));
  // Not the search box: on a phone that would open the keyboard over the list.
  if (open && narrow.matches) el("open-settings").focus({ preventScroll: true });
}

function closeMobileRail() {
  if (!narrow.matches) return;
  el("app").classList.remove("rail-open");
  el("rail-toggle").setAttribute("aria-expanded", "false");
}

function fitRail() {
  const app = el("app");
  app.classList.remove("rail-open");
  el("rail-toggle").setAttribute("aria-expanded", String(!narrow.matches && !app.classList.contains("rail-hidden")));
}

function focusSearch() {
  const app = el("app");
  if (narrow.matches ? !app.classList.contains("rail-open") : app.classList.contains("rail-hidden")) toggleRail();
  el("filter").focus();
  el("filter").select();
}

/* --- where you are ------------------------------------------------------ */

const draftKey = () => state.base || (state.workspace ? `new:${state.workspace.id}` : "");

function beginSelection() {
  if (draftKey()) state.drafts.set(draftKey(), el("prompt").value);
  state.selectionEpoch += 1;
  state.stream?.close(); state.stream = null;
  state.turnId = ""; state.pendingNew = false;
  el("queue-strip").replaceChildren(); el("queue-strip").hidden = true;
  el("memory-used").hidden = true;
  el("palette").hidden = true;
  setRunning(false); updateJump();
  return state.selectionEpoch;
}

function rememberLocation(project, session) {
  const hash = new URLSearchParams({ project, ...(session ? { session } : {}) }).toString();
  if (location.hash !== `#${hash}`) history.pushState({}, "", `#${hash}`);
}

async function restoreLocation() {
  const params = new URLSearchParams(location.hash.slice(1));
  await openById(params.get("project"), params.get("session"), false);
}

/* --- service state ------------------------------------------------------ */

function setConnection(message, bad = false) {
  el("service-state").textContent = message;
  el("service-state").dataset.state = bad ? "error" : "ready";
}

async function refreshRuntime() {
  try {
    const runtime = await api("/api/runtime"); state.runtime = runtime;
    const downloading = runtime.model_download?.status === "downloading";
    el("worker-state").textContent = runtime.worker === "busy" ? "Working on a task" : "Ready";
    el("runtime-queue").textContent = String(runtime.queued);
    el("banner").hidden = runtime.ready;
    el("runtime-message").textContent = runtime.ready ? ""
      : downloading ? `Downloading ${runtime.model}. You can close this page; it carries on.`
      : runtime.model_connected ? `The model ${runtime.model} is not on this computer yet.`
      : "Cannot reach Ollama, the program that runs the model. Start Ollama to begin.";
    el("runtime-setup").hidden = !runtime.model_connected || downloading;
    el("model-download").hidden = runtime.model_installed;
    el("model-download").disabled = downloading || !runtime.model_connected;
    el("model-download").textContent = downloading ? "Downloading" : `Download ${runtime.model}`;
    el("model-download-status").textContent = runtime.model_download?.error || (downloading ? "The download carries on when you close this page." : "");
    if (!state.stream || state.stream.readyState === EventSource.OPEN) setConnection("Connected");
  } catch (error) { setConnection("Shamsu is not running", true); }
}

async function connectWorkbench() {
  try {
    await api("/api/health");
    setConnection("Connected");
    await loadWorkspaces();
    await loadCommands();
    el("prompt").disabled = false;
    updateButtons();
    if (location.hash) await restoreLocation();
    if (!state.workspace) {
      if (state.workspaces.length) selectWorkspace(state.workspaces[0], false);
      else showNoProjects();
    }
    el("add-workspace").disabled = false;
    if (el("connect-dialog").open) el("connect-dialog").close();
    loadModels();
    await refreshRuntime(); await pollApprovals();
  } catch (error) {
    if (error.status === 401) { setConnection("Access token needed", true); if (!el("connect-dialog").open) el("connect-dialog").showModal(); }
    else { setConnection("Shamsu is not running", true); notice(`Could not connect: ${error.message}. Reload to try again.`, true); }
    throw error;
  }
}

/* --- start -------------------------------------------------------------- */

function wire() {
  const on = (id, event, action) => el(id).addEventListener(event, action);
  on("filter", "input", onFilter);
  on("jump", "click", () => scrollToBottom(false));
  on("composer", "submit", send);
  on("stop", "click", stopRun);
  on("rail-toggle", "click", toggleRail);
  on("rail-scrim", "click", closeMobileRail);
  on("prompt", "input", () => { autoGrow(); refreshPalette(); updateButtons(); });
  on("prompt", "keydown", onComposerKey);
  on("new-thread", "click", () => startChat());
  on("add-workspace", "click", () => addWorkspace(""));
  on("open-settings", "click", openSettings);
  on("runtime-setup", "click", openSettings);
  on("close-settings", "click", closeSettings);
  on("drawer-scrim", "click", closeSettings);
  on("toast-close", "click", () => { el("toast").hidden = true; });
  on("tg-save", "click", saveTelegramToken);
  on("model-pick", "change", (event) => saveModel(event.target.value));
  on("model-quick", "change", (event) => saveModel(event.target.value));
  on("model-download", "click", downloadModel);
  on("tg-start", "click", startBot);
  on("tg-stop", "click", stopBot);
  on("tg-bind", "click", bindBot);
  on("tg-test", "click", testBot);
  on("tg-fix", "click", deleteWebhook);
  on("tg-pair", "click", pairDevice);
  on("ol-unload", "click", unloadModels);
  on("lock-clear", "click", clearStaleLocks);
  on("project-cancel", "click", () => el("project-dialog").close());
  on("project-form", "submit", async (event) => {
    event.preventDefault(); const submit = el("project-submit"); submit.disabled = true;
    el("project-error").textContent = "";
    try {
      const { workspace } = await post("/api/workspaces", { path: el("project-path").value, create: el("project-create").checked });
      await loadWorkspaces(); await openWorkspace(workspace); el("project-dialog").close();
      el("project-form").reset();
    } catch (error) { el("project-error").textContent = error.message; }
    finally { submit.disabled = false; }
  });
  on("connect-form", "submit", async (event) => {
    event.preventDefault(); state.token = el("access-token").value.trim(); sessionStorage.setItem("shamsu-token", state.token);
    try { await connectWorkbench(); el("connect-error").textContent = ""; }
    catch { el("connect-error").textContent = "Could not connect. Check the token and try again."; }
  });
  for (const button of document.querySelectorAll("[data-prompt]")) button.addEventListener("click", () => {
    if (!state.workspace) { addWorkspace(""); return; }
    el("prompt").value = button.dataset.prompt;
    autoGrow(); updateButtons(); el("prompt").focus();
  });
  on("scroller", "scroll", () => {
    if (state.pendingNew && isAtBottom()) { state.pendingNew = false; updateJump(); }
  });
  document.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k" && el("drawer").hidden) {
      event.preventDefault(); focusSearch(); return;
    }
    if (event.key === "Tab" && !el("drawer").hidden) {
      const fields = [...el("drawer-panel").querySelectorAll('button, input, select, textarea, a[href], [tabindex="0"]')].filter((node) => !node.disabled && node.offsetParent !== null);
      const first = fields[0], last = fields[fields.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    }
    if (event.key !== "Escape") return;
    if (!el("drawer").hidden) closeSettings();
    else if (panel.open && !roomForBoth.matches && !el("app").classList.contains("rail-open")) closePanel();
    closeMobileRail();
  });
  narrow.addEventListener("change", fitRail);
  window.addEventListener("popstate", restoreLocation);
}

async function boot() {
  state.token = resolveToken();
  fitRail();
  wire();
  wirePanel();
  await connectWorkbench();
  setInterval(refreshQueue, QUEUE_POLL_MS);
  setInterval(pollApprovals, APPROVAL_POLL_MS);
  setInterval(refreshRuntime, 10000);
  setInterval(tickTurn, 1000);
}

/* --- answers ------------------------------------------------------------ */

function codeBlock() {
  const code = make("code");
  const box = make("div", "code", make("pre", "", code));
  // Browsers only offer the clipboard on this computer or over HTTPS.
  if (navigator.clipboard) {
    const copy = make("button", "icon-btn copy", icon("copy"));
    copy.title = copy.ariaLabel = "Copy code";
    copy.addEventListener("click", async () => {
      try { await navigator.clipboard.writeText(code.textContent); notice("Copied"); }
      catch { notice("Could not copy. Select the text instead.", true); }
    });
    box.append(copy);
  }
  return [box, code];
}

function renderMarkdown(container, text) {
  let code = null, list = null;
  const inline = (target, value) => {
    for (const part of value.split(/(`[^`]+`|\*\*[^*]+\*\*)/g)) {
      if (part.startsWith("`") && part.endsWith("`") && part.length > 2) target.append(make("code", "", part.slice(1, -1)));
      else if (part.startsWith("**") && part.endsWith("**") && part.length > 4) target.append(make("strong", "", part.slice(2, -2)));
      else target.append(part);
    }
  };
  for (const line of text.split("\n")) {
    if (line.trim().startsWith("```")) {
      if (code) code = null;
      else { const [box, inner] = codeBlock(); code = inner; container.append(box); }
      list = null; continue;
    }
    if (code) { code.append(line + "\n"); continue; }
    const item = line.match(/^\s*(?:[-*]|(\d+)[.)])\s+(.+)/);
    if (item) {
      const kind = item[1] ? "OL" : "UL";
      if (list?.tagName !== kind) {
        list = make(kind.toLowerCase());
        if (item[1]) list.start = Number(item[1]);
        container.append(list);
      }
      const row = make("li"); inline(row, item[2]); list.append(row); continue;
    }
    if (!line.trim()) continue; // a blank line inside a list does not end it
    list = null;
    const heading = line.match(/^#{1,4}\s+(.+)/);
    const node = make(heading ? "h3" : "p"); inline(node, heading ? heading[1] : line); container.append(node);
  }
}

boot().catch(() => {});
