# Changelog

All notable SHAMSU release changes are documented here.

## Unreleased

### Changed - Telegram uses a webhook only, and repairs its connection (2026-12-27)

Polling is gone, and so is `SHAMSU_TELEGRAM_TRANSPORT`. Telegram now needs
`cloudflared` or your own address in `SHAMSU_TELEGRAM_WEBHOOK_URL`; if neither is
there, Shamsu says how to get one.

When the connection drops, Shamsu opens a new one by itself and Telegram delivers
the messages that were waiting. The settings page shows whether the bot is
connected, and says so if another program has taken it.

### Fixed - files sent through Telegram arrive (2026-12-27)

A file sent from the phone used to be saved empty, and the model was never told
about it. It is now downloaded (up to 10 MB) and named in your next message, or
in the same one if you add a caption. If the download fails, Telegram says so.
The model can also read `.csv`, `.tsv` and `.log` files now, from any screen.

### Changed - command questions say what a command can reach (2026-12-27)

When Shamsu asks before running a command, the question now says "This command
can reach files outside your project." in the terminal, web page and Telegram.
Commands on the safe list, such as running your tests, still run without asking.

### Fixed - two jobs running at once (2026-12-27)

Only the web page waited for its turn. The terminal, Telegram and `shamsu run`
now wait too, say "Waiting: the web page is running a job", and can be cancelled
while they wait. If a Shamsu is closed or crashes halfway, the next job starts.
For `shamsu run`, waiting counts against `--timeout`.

### Fixed - "done" while your tests fail (2026-12-27)

After changing code, Shamsu runs your project's own tests. A failure used to be
noted and then ignored. It now goes back to the model, which gets up to two more
tries, and if the tests still fail the answer opens with "Not finished" and names
them. The terminal, web page, Telegram and the exit code of `shamsu run` agree.
Tests that could not run are reported as not run, not as failing.
`SHAMSU_AUTO_TEST=0` still turns the check off.

### Fixed - fresh installs, and commands without a model server (2026-12-26)

A fresh install picked up `tokenizers` 1.0, which removed the call used to count
text, and every turn failed. It is held below 1.0. `/django fix-tests` and `/web`
no longer close the terminal when Ollama is not running. On Mac and Linux, a
background server that has stopped is no longer listed as running.
The web page no longer loads with dead buttons when the computer is busy.

### Removed - the old routing mode (2026-12-26)

`SHAMSU_LEGACY_ROUTING=1` no longer does anything. The router, planner,
orchestrator and tool loop behind it are gone, with 36 settings only they read
(such as `SHAMSU_CHAT_PLANNER`, `SHAMSU_CHAT_ROLE`, `SHAMSU_AUTO_REPAIR`,
`SHAMSU_ASK_UPFRONT`, `SHAMSU_VERIFY_GATE`). Everyday use does not change: the
terminal, web page and Telegram already used the other loop.

### Added - check_page can use a page, not only load one (2026-08-31)

Loading a page and playing one give different answers, and the harness could
only ask the first question. `check_page(url, click="#startBtn", wait_seconds=3)`
now clicks, waits, and reports what happened - including how much of the canvas
is drawn on and how much of it changed while watching.

No vision model is involved and none is needed: the browser reads its own pixels
and returns two numbers, which the harness turns into a sentence. The model
supplies a CSS selector it can read off the HTML it just wrote, and gets back
prose. The screenshot is for the person, not the model.

The measurement that made this necessary. The asteroid game of 2026-08-31 loaded
with no console errors, a canvas with a real drawing surface, and every element
the page promised - so every check this tool had said it was fine. Clicking START
and playing for three seconds moved the ink from **1.22% to 1.23%**: the stars
and the ship, and not one asteroid. The cause, which took reading the source to
find, was that half the asteroids spawn moving away from the screen and are never
cleaned up. Those two numbers state it outright.

The numbers go in the SENTENCE, not only the data. A canvas 1.3% covered that
changed 0.3% in three seconds passes every threshold and is still a game in which
nothing happens - and only the model knows what it was trying to build. Hiding
that behind a verdict is how "the page loaded and drew something" came to be the
whole account of an asteroid game with no asteroids.

A blank canvas is only called a problem once the page has been GIVEN a chance -
clicked, or waited on. A canvas blank the instant it loads is one nothing has
drawn to yet, which is ordinary.

### Added - a turn is asked to look before its rounds run out (2026-08-31)

The budget went entirely on production. That build spent all 24 rounds of both
turns writing, ran nothing, and stopped at the ceiling - there was never a moment
where the turn stopped adding code and asked whether any of it worked, because
nothing suggested one.

With three rounds left, a turn that has written something and run nothing is now
told so, once, and given the calls: `run_tests`, `run_command`, or `check_page`
with a click. A steer and not a stop - the model may reasonably spend its last
rounds finishing a file, but it should decide that having been asked.

### Added - a plan that was asked for and never written is reported (2026-08-31)

`ask_for_a_plan` is a nudge and stopped there; nothing noticed when the model
did not act on it. That build ran two turns and finished with no
`.shamsu/contract.json` at all, so there was no Definition of Done, nothing to
check the work against, and every verdict was computed from files and syntax
alone. The turn reported four files changed and could not have reported anything
else. Now noted to the user and to the run record at turn end - a note, not a
nudge: the model has already spent the turn, and it is the NEXT message that can
usefully be "write the contract first" instead of "continue".

### Added - the harness says when the model is running from system RAM (2026-08-31)

A silent failure, and the reason a session was reported as stuck. Ollama does not
error when a model does not fit on the card: it loads what it can and runs the
rest from system RAM, and every token then crosses that boundary.
`looks_like_out_of_memory` only ever sees the HARD refusal, and this is not that.

Measured on an 8GB card with the desktop running Chrome, Edge, VS Code, OBS, Word
and Telegram: **7,632 MiB of 8,188 in use**, `qwen3.5:9b` resident at 6.8GB with
5.5GB on the GPU, and a single model call that took **536 seconds**. SHAMSU said
nothing, so from outside it looked like a hang - and the first question asked was
whether it was stuck.

`/api/ps` reports `size` against `size_vram`; the turn now checks once and says
so, naming the two things that fix it. 256MB of overhang is ignored, because a
warning that fires on a small one is a warning that gets ignored; a `size_vram`
of 0 is a machine with no GPU rather than a spill.

### Fixed - two defects the first live run of check_page found (2026-08-31)

`F:oice-demo`, an asteroid game, on the day `check_page` shipped. The build
worked - the page loads, the canvas draws, no console errors - and the run still
turned up two things.

**A server that was still binding was reported as a broken page.** The agent
started `python -m http.server 8000`, called `check_page` seconds later and got
`net::ERR_EMPTY_RESPONSE`; `curl` fetched the same URL ten seconds on. That is
the most expensive answer this tool can give - it tells the model to go and fix
working code - and it sent the model back to `curl`, which can say a page was
served but nothing about whether it renders.

Connection-level failures (`ERR_EMPTY_RESPONSE`, `ERR_CONNECTION_REFUSED`,
`ERR_CONNECTION_RESET`, ...) are now retried three times over ~3s. A real failure
- `ERR_NAME_NOT_RESOLVED`, a timeout, a denied approval - still fails at once,
three seconds sooner than a retry would allow. Approval is asked ONCE across the
retries: a retry is the same decision, and prompting three times per check is how
a capability becomes unusable.

**A command that died on the way up was logged as a started server.**
`command.detached` was written unconditionally, so `cd /workspace && python -m
http.server 8000` - a Linux path that exits 1 on Windows - was recorded as
"Started in the background" with `exit_code: 1`. Nothing leaked; the registry
correctly forgets a process that exits. But the session log showed two servers on
port 8000 when there had only ever been one, which is a false record of exactly
the kind that makes a later reader diagnose the wrong thing. `_run_command_
detached` now reports whether it stayed up, and a command that did not is logged
as `command.failed`.

### Note - what that run got right (2026-08-31)

Recorded because it is the first evidence any of this week's work helps.

`use_skill(planner)` was called by the model once, and the harness INJECTED a
situation-matched skill twice more on top of it, triggered by a five-append chain
into one file - the mechanism that existed to fire exactly there. The write
guards held: an 18.5KB whole-file rewrite refused, a `delete_file` on a file the
model could not edit refused twice, and after all of that the model read the file
and patched it successfully. That sequence - destructive shortcut refused, model
finds the right route - is the behaviour the guards were written for, observed
end to end for the first time.

### Added - check_page: the tool the model invented because it did not exist (2026-08-31)

Live 2026-08-31 in `F:oice-demo`, building a browser game, the model called
`verify_web_app` repeatedly - a name that has never existed anywhere in this
codebase - got "There is no tool called verify_web_app" every time, and then told
the user:

    "verify_web_app keeps reporting 'no canvas found' even though the game runs
     successfully... an environment limitation where the browser tool cannot
     properly detect WebGL canvases."

None of that happened. It invented the tool, invented its output, and skipped
twelve contract assertions on the strength of the invention.

It was reaching for something real. `BrowserTool` has existed for weeks, with a
passing test that drives actual Chromium and captures console output and a
screenshot - and **zero `_tool_schema` entries**. It was never made into an agent
tool, so for any browser project the contract's `BY_RUN` evidence was unreachable
by construction and `contract_assert_skip` was the only exit available.

`check_page(url)` loads the page in a real browser and reports what happened:
console errors and uncaught exceptions, which elements rendered, whether a canvas
has an actual drawing surface, the visible text, and a screenshot. It answers the
three failures that look identical from outside - a page that throws, a page that
renders nothing, and a canvas that is present in the DOM at 0x0 and therefore
invisible.

One tool rather than six. `open`/`click`/`type_text`/`read`/`screenshot` is a
driving API for something with a plan; what a coding agent needs after writing a
page is one question - did it load, did it draw, did it throw - and one answer it
can put in a contract.

**Local pages do not ask.** A prompt per check is what would have made this
unusable in the place it is needed, and loading a page the agent just served,
headlessly, on this machine, is the same kind of act as reading a file it just
wrote. `localhost`, `127.0.0.1` and `file:` go through; anything else is network
egress and still asks, which is the same line `_web_is_reachable` draws for the
web tools.

Verified against the real asteroid game from that session: `The page loaded and
drew something` - canvas 1, buttons 6, h1 3, canvas_drawn true, no console
errors. Fifteen tests drive real Chromium against real files, because there is no
point mocking the thing whose entire job is to report what a real browser did.

Two existing tests caught the integration and are why this is wired properly:
`check_page` had no routing category (so narrowing could never offer it) and was
not in the non-registry set (so the argument probe sent it to a registry that has
no browser).

### Fixed - the turn verdict says what the turn cost (2026-08-31)

`done in 8m12s - 4 files changed` was the whole account of a turn whose only
contract assertion had sat `pending` since the first minute, in which the loop
had corrected the model ten times - five of them on one stuck file - and which
had thrown seventeen tool payloads out of the window to make room. Every one of
those numbers was measured and none of them reached the line anyone reads.

The verdict now carries three more: outstanding contract checks, how many times
the harness had to steer, and how often the context was trimmed. A plain
question-and-answer turn is unchanged - `done in 12s` - because none of the
three fire on one.

Counting the corrections needed a seam: thirteen places called
`state.append_user(..., origin=ORIGIN_LOOP)` directly, so the number existed
only as however many of them had run. They now go through `_steer`.

### Fixed - cross-file checks reached three suffixes out of ten (2026-08-31)

`_cross_file_problems` gated on `{".html", ".htm", ".js"}` while `verify.wiring`
has handled `.py`, `.ts`, `.tsx`, `.jsx`, `.vue`, `.svelte`, `.sql` and
`.prisma` for months. Every Python and TypeScript project therefore got per-file
syntax checks and nothing else - no duplicate declaration, no missing asset, no
frontend call with no backend route behind it. The gate now reads the suffix set
from the verifier rather than restating it, so the two cannot drift again.

### Fixed - three surfaces built the same loop three ways (2026-08-31)

**Telegram skipped the shared approval wiring.** It built `AgentToolRegistry`
directly, so `make_approval_func` never wrapped it - and the registry raises an
`ApprovalRequest` for every file write, which the broker turns into a card with
a 900-second timeout. A turn writing three files could spend its whole budget
waiting for taps the CLI never asks for, because the sandbox has already fenced
those writes. It also meant `get_approval_override()` was never consulted, which
is the omission that took `run_command_verify` from 3/3 to 0/3 on the CLI. Simple
mode now goes through `build_simple_tools`; the legacy branch keeps its own
registry, because `make_approval_func` encodes simple mode's policy specifically.

**The web runner passed no ledger.** A turn started in the browser or from the
remote queue journalled no mutations, so there was nothing for `/undo` to undo
and nothing in `/runs`. It now starts a run like the CLI and Telegram do.

### Changed - sampling is decided here, not by the server (2026-08-31)

The request carried `temperature`, `num_ctx`, `num_predict` and `num_keep`, and
let `top_p`, `top_k` and `repeat_penalty` fall through to whatever Ollama
defaults to. Two costs: a benchmark that moves when a default changes cannot
attribute a delta to this repo, and `repeat_penalty` defaults to 1.1 applied to
CODE - where the tokens a repetition penalty punishes are the tokens source is
made of. Pinned, with `repeat_penalty` at 1.0. The actual repetition failure - a
model repeating a whole wrong answer - is already handled by
`adapted_temperature` and `IDENTICAL_FAILURES_BEFORE_REFUSING`.

### Fixed - the release gate could never go green (2026-08-31)

`cold_first_answer_under_1_5s` and `warm_answer_under_1s` bound a turn that
calls a local LLM. No local model answers in 1.5 seconds, so the gate reported
FAIL on every stack on every run - and was red while five real defects sat
behind it. Re-based to 60s cold and 30s warm, which still catch a harness that
has started thrashing without failing on physics.

### Fixed - one hung test could take the suite with it (2026-08-31)

`pytest-timeout` was not installed and no ceiling was set.
`test_command_runner_installs_only_through_created_project_venv` creates a real
venv and runs ensurepip; it normally takes 12s and once wedged at 0% CPU for 35
minutes with the whole run stuck behind it. 300s per test, `thread` method
because signal-based timeouts do not fire on Windows.

### Changed - the file skeleton is computed once, not twice a round (2026-08-31)

`_messages` and `_fixed_overhead` both want it and both run every round, so up
to twelve files were parsed twice a round - 0.73s cold, 0.036s warm on an
80-file project, ~1.7s a turn, on the event loop. Memoised on the file list
rather than per turn, so a turn that writes a new file still gets a fresh answer.

### Fixed - a background server outlived the session that started it (2026-08-31)

Measured in `F:oice-demo`: `python -m http.server 8000`, started at 06:19 by a
session that ended at 01:59, was still listening on port 8000 at 08:20. Two
processes, one port, two hours after anything was using them.

The cleanup existed and was correctly written - a `_DETACHED` registry and a
`_reap_detached` that kills the whole process tree. It had two holes, and both
of them are the same hole.

**`atexit` was its only trigger.** That runs on a clean interpreter exit. It does
not run when a console window is closed, when the process is killed, or when it
crashes - which are the ordinary ways a terminal session ends on Windows.

**The registry lived in memory.** Nothing was written down, so the moment the
process was gone the server could not be found again by anything: the only trace
on disk was a log named `<timestamp>-<hash>.log`, which does not name the
process. Nothing outside `executor.py` could even see the registry, so there was
no way to list a stray, no sweep on startup, and no command to stop one.

Now each background process gets `.shamsu/processes/<pid>.json` - command, cwd,
port, log, start time - written BEFORE the readiness wait, so a crash during
those twelve seconds still leaves it findable. Opening a workspace sweeps that
directory, forgets the dead, and reports the live ones rather than killing them:
a server someone deliberately left up is a normal thing to come back to, and
taking it out from under them would be its own failure. What was missing was
ever being told.

`/processes` lists them, `/processes stop <pid>` and `/processes stop all` end
them, and `_kill_pid_tree` does it from a bare pid because a process stranded by
a previous session has no `Popen` handle - which is precisely the case the
on-disk record exists to serve.

`dev_server.py` has kept a proper record all along (`.shamsu/dev-servers.json`,
with liveness checks and duplicate detection). It is simply not on the path
`run_command` takes, which is the path every `npm run dev` actually goes down -
the same shape as the browser tools, built and not wired to the path that runs.

### Fixed - three defects one live session exposed (2026-08-31)

`F:oice-demo`, five turns, two hours, a game that showed the victory screen
the moment you pressed Start. Every guard in the harness fired correctly and the
run still failed, which makes it the most useful session recorded here.

**The contract was void from the first minute.** `contract_create` was called
with `assertions` as a printed Python list - one string, single-quoted - in a
field the schema declares as an array. Nothing rejected it, so the contract was
created with ONE assertion whose text was the whole blob: eight requirements
collapsed into a single unsatisfiable claim that stayed `pending` all session.
The Definition of Done is the harness's only answer to "did it do what was
asked", and it was inert before the first file was written. Nothing later could
have noticed - a contract with one pending assertion looks exactly like a
contract with one pending assertion.

`normalize_arguments` now recovers a printed list, trying JSON and then Python's
own literal syntax (the model wrote single quotes, which JSON will not read).
Applied to `contract_create`, `contract_from_plan`, `ask_user.options` and
`memory_remember.tags` - the same mistake reaches all four, and a fix per tool
is four chances to fix three of them. A string that is not a printed list is
untouched, so a single assertion sent as plain text still works.

**A correct diagnosis nobody could act on.** The wiring verifier found the
duplicate `SoundManager` across `game.js` and `sounds.js` and reported it four
times. The model answered with twenty-six refused edits - seventeen
`patch_file`, nine `replace_symbol`, every refusal correct - and four turns
ending on "I tried 4 edits in a row that changed nothing".

The message named the fault and never the next call, which is the one lesson
this project keeps relearning: naming the exact call took 42s where vague
guidance cost 674s and a failure. It now says which copy to delete, with which
tool, and which file must load first - and says not to edit both copies to
match, since two copies IS the fault.

**A file written and never loaded.** Asked to split the JS into parts, the agent
wrote `sounds.js` - 74 lines, correct, parsing - and left `index.html` loading
`game.js` alone. Nothing 404s and nothing throws; the file simply never runs and
the feature it holds is silently absent. `missing_asset` catches a `<script src>`
pointing at nothing; the new `unreferenced_script` catches the reverse, which is
the more expensive direction because it is silent. Quiet for bundler projects, a
page with no scripts, and any workspace with no HTML - none of those owe a file
a script tag.

### Fixed - a skill trigger is a word, not a substring (2026-08-31)

The matcher added earlier the same day used `phrase in text`, so `ui` matched the
middle of "b**ui**ld": "Let's build an asteroid game with multiple levels and
sound effects" scored `ui-designer` at 3.0 and would have injected a page-layout
skill into a game build. `test` matches "la**test**" the same way. Matching is on
word boundaries now, with `re.escape`, because a trigger is author-supplied text
rather than a pattern and one containing `c++` must match itself.

Caught by running the new matcher against the real prompts from the session
above - it had passed its own unit tests, which used triggers that happened not
to collide.

### Fixed - one context window, and budgets that follow it (2026-08-31)

A window is a VRAM reservation every call in the process has to agree on, and
three places were free to disagree about it.

**A window set from inside SHAMSU reached the chat call and nothing else.**
`shared_num_ctx` read `SHAMSU_CHAT_MAX_CTX` and the per-model table;
`simple_chat.max_ctx` read the environment AND `settings.json`. So `/context
window 16384` applied to the chat and not to memory, summaries or health
checks - and Ollama reloads a ~6GB model whenever `num_ctx` changes. Found live:
a saved `chat_max_ctx` of **32786**, one key away from 32768, against a manager
asking for 32768. The precedence now lives once, in `budget.chat_ctx_ceiling`,
and both readers call it.

**`/context window 32k` computed 32024.** The `k` suffix was
`.replace("k", "024")` - string surgery wearing arithmetic's clothes, correct
for `1k` and wrong for every other value. `4k` became 4024, below the floor, and
was refused with a message about 4096. It is arithmetic now, any input snaps to
one of the four offered windows and says so, a window past what the model holds
is refused, and the argument completes from a dropdown that shows what each one
costs. You cannot type 32786 any more.

**Three budgets ignored the window the session actually had.** `_budgeted` -
which caps every tool result in the system - called `tool_result_budget()` with
no ceiling, so it always used the install-wide maximum: on a session walked down
to 8k by `_shrink_for_oom`, one tool result was allowed 8,000 tokens, 98% of the
context. Same for the rolling digest and the file skeletons. The function has
taken a `ceiling` parameter since it stopped being a flat number - its own
comment says why, "97.7% of an 8k window" - and the one call site that mattered
never passed it. All three now take `self._ceiling()`, and every budget is a
share of the live window at every size.

### Added - limits you can change without a restart (2026-08-31)

`max_rounds`, `turn_budget_s` and `approval_timeout_s` join `settings.json`
behind a new `/set` command, with the same env > settings > default precedence
the context window uses and the same completion treatment. `max_rounds` was
previously reachable only by editing the source.

Deliberately ceilings and NOT shares: `tool_result_budget` and the skeleton
ratio stay fractions of the live window, because a share follows a window that
moves and an absolute number does not - which is the defect fixed above.

### Changed - the model's own limits come from the server (2026-08-31)

`MODEL_CONTEXT_WINDOWS` is thirty hand-written entries and `qwen3:8b` was listed
at 32,768 when it really holds 40,960. `gemma3:4b` reports no tool-calling
capability at all, which a table of window sizes cannot express - so a model
that cannot call a tool was being sent 37 schemas, ~4,300 tokens of a window it
then had to answer in. Ollama reports both on `/api/tags`.

Cached, refreshed in the background, never fetched on the hot path
(`ctx_window_for_model` runs inside `_ceiling()`, every round). The table is the
offline fallback and a dead server keeps the last good answer. The 32k VRAM cap
stays on top of whatever the server says: that is a hardware decision.

### Fixed - four capabilities that only existed if the model thought of them (2026-08-31)

The same finding as 2026-08-29, in the four places it survived.

**Skills were never used.** `use_skill` was called ZERO times across every
session logged - the index shipped in every prompt and the capability was
reachable only by a judgment call a 7B does not make. The harness now matches
one skill to the request and injects it, the way `render_memory` has always put
memory back without being asked. One skill, never a shelf: specific triggers
outscore general ones, so `developer` cannot win every coding request by breadth,
and a single bare verb is below the threshold entirely.

**The graph never got built.** `_refresh_code_graph` refreshed an existing graph
and returned early otherwise, and nothing else under `shamsu/agents/` indexed
anything - so the tools stayed withheld forever on any workspace nobody had
indexed by hand. It now builds the first one too, only on a turn that wrote
something, only where the indexer is installed, and `index_workspace` still
refuses a disposable directory on its own.

**The prompt named tools it had not been given.** Two probes for one capability:
the `graph` section was gated on the MCP binary being healthy while the schemas
were gated on the workspace being indexed. The binary is installed almost
always and the workspace indexed almost never, so `graph_search` was advertised
on nearly every turn and sent on nearly none - smallcode issue #58, which every
conditional section in that file exists to prevent. `recall` had it too, naming
three tools withheld on a fresh workspace. Both now read the same
`available_tool_families` the roster does.

**And narrowing could withhold what the prompt promises.** The general form of
the same bug: the system prompt heads the KV prefix so it cannot change per
message, which means everything it names is named on every turn - including
turns the scorer narrowed. `plan how you would change it` lost `write_file`,
`patch_file`, `replace_symbol` and `append_file` while the prompt went on
describing all four, and every category but `write` lost `memory_remember` and
`contract_create`. A floor of ten prompt-named tools is now put back after
narrowing. Whatever the prompt promises, the roster keeps.

### Changed - the contract tools are charged for when they can act (2026-08-31)

Five of the six contract tools need a contract to act on, and 515 tokens of
schema describing operations on a thing that does not exist shipped on every
first turn of every build. They join `CONDITIONAL_TOOL_FAMILIES`, gated on
`.shamsu/contract.json`. `contract_create` and `contract_from_plan` are
deliberately NOT gated - they are how a contract comes to exist, and gating them
on one existing is the bootstrap trap the family is otherwise the cure for.

The system prompt splits to match, so the assert tools are described only once
there is a contract to assert against. Net on a fresh workspace: the prompt drops
from 594 to 526 tokens and the roster from 3,399 to 3,000.

### Added - the eval suite draws the same samples twice (2026-08-31)

There was no seed anywhere in `evals/harness.py`. Every benchmark this project
has produced carries FLAKY rows and `BENCHMARK.md` has to warn its own readers
not to read a delta by eye, because two runs of the same suite over the same
code sampled different tokens - a 3/7 against a 5/7 could be a fix, a
regression, or nothing.

Each attempt now gets a seed derived from the case NAME and the sample index, so
a re-run draws the same seven attempts and a difference between two runs is a
difference in the code. Variance ACROSS the seven is untouched, which is the
point of running seven. Derived from the name rather than the position so adding
a case does not silently re-roll every case after it. `SHAMSU_EVAL_SEEDED=0`
measures the old way.

### Note - what the write-roster fix does and does not explain (2026-08-29)

Recorded because the first account of it was wrong, and the correction matters
more than the fix.

`create_and_run` is a member of BOTH the `write` and `run` families, and it
writes a file. So a request scored `run` never actually lost the ability to
write - it lost `write_file`, `patch_file`, `replace_symbol` and `append_file`
while keeping a general-purpose writer. That is why a defect present since
2026-08-20 went eight days unnoticed, and it is why the reported failure is not
explained by the roster: the model that answered "Would you like me to write
this updated code to the file?" was holding a tool that would have written it.

Measured three ways on the default tier, at 3 and at 7 samples, baseline
`adcf7a6` against the fix: 100% -> 100%, 33% -> 100% (flaky), 71% -> 100%
(flaky). Every verdict NOISE. The one consistent signal is cost - the fix ran
36% faster on the isolating case, because a model without patch_file burns
rounds working around its absence - and cost does not count toward the verdict.

The eval that was meant to settle it was itself built on a wrong number. Its
seed was sized against the tool description's "60 lines / 8KB per call", but
`WRITE_LINES_GUIDANCE = 60` is prompt guidance the code calls belt-and-braces,
while the cap that refuses a call is `max_write_chars`, 2,000-8,000 characters.
The 174-line seed was 2,096 characters, so `create_and_run` rewrote it whole and
the baseline scored 5/7 on a case built to be impossible for it. The seed is now
15,038 characters, past `WRITE_CHARS_CEILING`.

So: the roster defect is real, deterministic, and worth fixing on its own terms.
It is not the cause of the reported bug. The changes with evidence behind them
are the ones drawn from the transcript - harness corrections outliving their
turn, and an unmade-edit check that needed the model to name a file.

### Fixed - the harness kept its own capabilities behind a decision (2026-08-29)

Four changes with one shape. A capability existed, was reachable only if the
model thought to reach for it, and so was reached on a 9B and not on a 7B.

**Harness corrections outlived their turn.** A nudge is written in the user role
because that is the role the model must read it in, and then it stayed there for
the session. After three empty replies the transcript held "That reply was
empty" twice and "You have already been working on something in this turn" twice
- and every later turn was generated against a conversation that read as a user
repeatedly complaining. The model answered four consecutive snake-game requests
with byte-identical replies; it was copying its own transcript. They are now
dropped at the start of the next turn. The on-disk record keeps them.

**The code graph went stale the moment the agent wrote.** `index_repository`
appeared nowhere under `shamsu/agents/`, so a build turn that wrote ten files
left the graph wrong about all ten. Survivable while the graph was only reached
through `graph_search`, where a stale answer is one the model asked for and can
weigh. Not survivable now that a write reads it. Turns that changed files
re-sync before returning.

**A write into another file's namespace said nothing.** 2026-08-24 a build wrote
nine modules and then spent four turns on `Identifier 'GameState' has already
been declared` and `isOccupied is not defined` - both one file writing into
another's namespace, both plain from two outlines side by side, and neither
noticed because looking required a tool call the model had to think to make. The
write result now names the clash while the model is still in the turn that
caused it.

**The window said which files existed, never what was in them.**
`codebase_brief` covered the files a request NAMED, at most three, and only when
the user typed the path. Everything else had to be read one call at a time,
having first been thought of. Every turn now carries the top-level names each
file declares, budgeted at ~6% of the window so a small context degrades to a
few files rather than crowding out the conversation. Names only - a name is what
a collision is made of, and a full outline of a dozen modules would cost more
than the whole tool catalogue.

### Changed - the skill index is charged for where it could be used (2026-08-29)

Across every session logged to 2026-08-28 - two workspaces, eleven turns, a 9B
and a 7B - `use_skill` was called zero times, while its index shipped on every
turn. It is now keyed on the workspace: a Python project stops paying for
`react-vite`, and an empty one gets the general skills rather than all twelve.

Keyed on the WORKSPACE and not the request, which was built first and reverted:
the system prompt heads the KV prefix, so a roster that changes per message
re-prefills the whole prompt, and saving 147 tokens that way is a loss. With the
new line in `act` - "showing code is not changing code" - the prompt still came
out smaller than before: 615 to 598 tokens on an empty workspace.

### Fixed - a change request could be answered in prose and graded a success (2026-08-28)

Three defects, one symptom: asked to build or modify something, the agent
printed the code into the chat, wrote nothing, and the turn was recorded as a
success. Reported after a session where "Can you modify the file and make it
print 200 numbers?" produced a perfect answer and an unchanged file.

**The roster could withhold the write tools outright.** `categories_for` only
added the `write` family when `_UNAMBIGUOUS_CHANGE` matched, and the `write`
signal required "build" to be followed literally by "a". "build me a snake
game" therefore scored `run` 2.5 against `write` 0.0 - a *confident* wrong
answer at 0.833 - and the turn went out with no way to create a file.
Measured across 22 ordinary phrasings, 6 lost every write tool this way; the
pattern was any request where "build" was the verb and was not followed by "a".

The fix is not a better scorer, it is a corrected cost matrix. Four write
schemas nothing calls cost ~733 tokens, about 2.3% of a 32k window; not sending
them when they were needed costs the whole turn, silently. The write family now
rides with every category except `plan`, whose exemption is the point of the
category. This also ends an incoherence: the system prompt names `write_file`,
`patch_file` and `replace_symbol` on every turn regardless of the roster, so a
narrowed turn was instructing the model to call tools it had not been given.
Strong models ignored the roster and called them anyway - qwen3.5:9b did, eight
times in one turn - which is why this only ever showed up on smaller models.

**The safety net needed the model to name a file.** `describes_an_unmade_edit`
catches a reply that shows code instead of writing it, but only if the reply
names a real workspace file. In a one-file workspace the user said "the file"
and the model said "the file" back, so the net never fired. That requirement
correlates with project size, not with correctness: on a ten-file project the
model says `js/game.js` constantly and the net works. `answered_a_change_request_with_prose`
adds a filename-free path, guarded by "nothing changed in this entire turn" -
strictly stronger than the guard added on 2026-08-23, after a looser nudge told
a model that had just written 106 lines that it had not changed the file. A
planning request is exempt, compared on scores rather than on the winner,
because `plan` and `write` tie on "plan how you would change it".

**Nothing said the write tools had been withheld.** The turn now records which
tool families it was given, because the failure was silent by construction and
the only way to find it was to dump the raw request payload and count schemas.

### Added - eval cases that speak the way users speak (2026-08-28)

Every write-shaped case in the suite named its target file - "Create a file
hello.py", "In calc.py, change the add function", "broken.py has a syntax
error" - and naming the file is exactly what the unmade-edit detector needed in
order to fire. The blind spot and the eval coverage had the same shape, so the
suite could not have caught any of the above. Three cases now use vague
pronouns, no filenames, and casual verbs, and are tagged `small-model`.

### Added - `/logs migrate` brings the old unredacted chat-logs forward (2026-08-22)

Deleting `simple_log.py` stopped new leaks; it did nothing about the files
already written, and those files are also the only readable record of every
session that ran before the session log existed. `/logs migrate` replays them
through `TurnLogWriter` - not a copy, the same rendering path a live turn uses -
so the result is redacted, oversized payloads spill to `attachments/`, and the
output is indistinguishable from a log written today. Original timestamps are
kept, because a migrated turn stamped with today's date would make the document
lie about the one thing it is ordered by.

Originals are never touched. They are the unredacted copy, they may be the only
record of a session someone still wants, and removing them is the user's call.
A session that already has a live log is skipped rather than clobbered.

Two things the parser has to get right. The model's own replies contain
markdown headings - the real files hold `## Project Review Summary` and
`# Original content:` - so only the exact known prefixes are structural, and
only outside a fence. And the old writer lengthened its fence until the body no
longer contained it, so a four-backtick block can hold a three-backtick one and
a closer must be at least as long as its opener.

### Fixed - the harness poisoned the model's own patches (2026-08-22)

`_shorten_arguments` shortened long values in the model's past tool calls to 80
characters plus a ` ...[elided]` marker. A `patch_file` `old_string` is always
longer than the 100-char threshold, so every past patch was shown back to the
model as a stub - and the model retried by copying that stub, marker included.
`patch_file` could only answer "old_string not found", which reads as a stale
copy, so it retried the same text again. Live on qwen3.5:9b that was the same
function attempted three times and half of all patch failures in the session.

Content arguments - `old_string`, `new_string`, `content`, `body`, `text` - are
now dropped rather than trimmed. The keys stay, so a call still reads as
`patch_file(filepath=js/PlayerShip.js, old_string=<omitted...>)` rather than a
hole in the history; it is the values that had to go, because a trimmed value
still reads like the code it came from and a missing one cannot be copied.
Everything else that is merely long is still trimmed: a path cut mid-way is
obviously truncated and nobody tries to use it.

`edit_file` also refuses an incoming `old_string` or `new_string` carrying
either marker - the new one, or the legacy ` ...[elided]` still present in
transcripts written before this fix - and says to call `read_file` rather than
returning "not found", because the two answers send the model to different
places.

### Fixed - context telemetry belonged to the process, not the conversation (2026-08-22)

`SESSION_COUNTERS` was a module-level global. Its own docstring said "per
session"; it was per process, so `/sessions resume` into a second thread kept
reporting the first thread's numbers as if they were the new one's - silently.
It is now keyed by session id, with an explicit active pointer set when a turn
starts and when the user switches threads, which makes the contamination
structurally impossible rather than something the REPL has to remember.

`/context meter` on a resumed conversation now estimates from the transcript on
disk instead of reporting "no model calls yet", which was true about the process
and useless about the thread. It reports the ratio rather than a percentage: an
archive larger than the window is normal, and "505% full" would be alarming and
wrong, while "this thread is 5.1x the window" is the diagnosis.

`/context status` showed a model's own context window - 256k for the 9B - beside
a turn that was running in 32k and degrading, with nothing explaining the gap.
It now shows the window actually used, the model's capability beside it, and why
the cap exists.

### Security - prompts were written to disk unredacted (2026-08-21)

`shamsu/agents/simple_log.py` wrote the exact prompt, system message included,
and the raw model reply for every turn of every session to
`.shamsu/chat-logs/<session>.md`. The module contained no calls to `redact`.
Every other path that puts text on disk goes through one shared secret-pattern
list; that one did not, so any API key, token or password a prompt mentioned
was stored in clear text, at every log level, with no way to turn it off.

Found by running a turn whose prompt contained a fake key and then searching
every file under `.shamsu/` for it - rather than checking the files we expected
to be involved. That search turned up a second leak nobody knew about:
`.shamsu/logs/<id>/model-transcript.csv`. Its markdown twin has always gone
through `_markdown_cell`, which redacts; the CSV writer wrote the row dict
straight out, so the `.md` said `[REDACTED]` while the `.csv` beside it held
the key. Both are fixed, and the whole-tree search is now a test.

`simple_log.py` is deleted along with its twenty call sites in the agent loop.
`log_turns` and `SHAMSU_NO_CHAT_LOG` existed only to gate it and now control
nothing, so they are gone too - a constructor flag named "log turns" that
silently does not is worse than no flag.

Nothing was lost with it. `chat-logs/` kept the full prompt at every level
while `log-detailed.md` kept it only at `verbose`, so the prompt is now written
at both levels, through the redactor, with the overflow rule keeping a large
one out of the document body. The line between the levels now sits at:
`essential` keeps the record - prompt, response, reasoning; `verbose` adds the
context pack.

A workspace that still has the old folder gets one panel at startup saying what
is in it and that it should be deleted. SHAMSU does not delete it: the files
may be the only record of sessions someone still wants, and removing a user's
logs to fix our bug is not ours to decide. An empty leftover folder is not a
leak and gets no panel.

### Changed - the terminal paints a turn instead of listing it (2026-08-21)

Every action row was `[dim]{text}[/dim]`: one grey for a successful read and a
failed `run_tests` alike, and a live 3B that called `contract_status` eight
times was eight identical lines you had to count. The CLI renderer now paints:

- An icon, a verb, the file and a duration per row, with failures in loud red
  and the reason beside them.
- A colourised diff snippet under a write, so you can see it did the right
  thing without opening the file.
- Reasoning traces dim and italic, indented, so they never compete with the
  actions.
- Approvals announced in yellow and answered in green or red.
- A `SUCCESS` / `FAILED` badge closing the turn. The verdict was previously not
  printed at all - a turn ended by scrolling off with no statement of whether
  it had worked.
- A run of identical calls collapsed to one row plus `x8`, held ACROSS the
  model replies between them, which is the shape a real contract loop has.
- A spinner that names the current action and carries the context meter and the
  round budget: `read_file calc.py | ctx 68% (22.3k/32.8k) | rnd 4/24`. Both
  numbers already existed and were shown nowhere; you found out you had filled
  the window by watching the run degrade. The meter goes yellow at 60% and red
  at 80%.

There is no `rich.Live` layout and no pinned input box. `simple_feedback.py`
reads raw keystrokes from the same terminal during a turn so a run can be
steered mid-flight, and a display that owns and repaints the screen from
another thread fights it. `console.status` coexists because it is transient.

The renderer reads the turn stream, not the ActionLedger. The ledger is a disk
writer whose every call site swallows exceptions, so a UI built on it turns a
rendering bug into a blank screen; it also carries no status events, so the
spinner would have no source. What the request behind that actually wanted -
the terminal and `log-summary.md` never disagreeing - is now asserted by
`test_the_terminal_the_phone_and_the_session_log_agree`, which runs one turn
and checks all three surfaces report the same actions in the same order.

### Added - four things the turn stream never carried (2026-08-21)

You cannot render what nothing emits. `simple_chat.py` gained emit calls only,
no change to loop logic:

- `tool.result` now carries `duration_ms`, `target` and the unified `diff`.
- A `reasoning` kind: the thinking channel reached the ledger but never the
  stream, so no surface could show it.
- `approval` events: the loop never published one. The question went straight
  to its own Console from inside a tool, so every surface watching a turn saw a
  gap where a human was being asked something - and on the terminal that is
  exactly why the prompt and the spinner used to collide.
- A status tick at the start of each tool and after each model call. Heartbeats
  only fire every five seconds, so on a fast model the spinner said
  "thinking..." straight through a file read and never named what it was doing.

`reasoning` and `approval` are deliberately not body kinds: a trace belongs to
the response that produced it and an approval to the write it gated, so neither
is a separate action. The CLI renders both from `data`. Parity is untouched.

### Changed — the log is two Markdown files per session (2026-08-21)

The readable log was nine places at once: one `report.md` per run, and beside
it eight typed subfolders under `.evidence/` — `prompts/`, `reasoning/`,
`responses/`, `tool-results/`, `commands/`, `contexts/`, `diagnostics/`,
`mutations/`. Eight folders is not eight times the information; it is one story
cut into eight piles sorted by payload type, which is the one key nobody
searches on. A session now carries:

    .shamsu/sessions/<session-id>/
        log-summary.md     every action, one line each, in order
        log-detailed.md    the same actions, with the payloads, anchored
        attachments/       flat; only what was too big to inline
        session.json
        messages.jsonl

`log-summary.md` is the index you skim — icon, title, surface, outcome,
duration, and a `detail` link where there is more to see. `log-detailed.md` is
the same sequence with prompts, diffs, command output and reasoning traces
attached, each under an anchor the summary links to. Both are appended as the
turn runs, so a session killed mid-turn keeps everything up to the moment it
died.

Five things the old report could not show:

- **Reasoning** renders as a collapsed sub-panel *inside* the model's own
  entry, not a separate file in another folder. A `<think>`, `<thought>` or
  `<reasoning>` block leaked into the visible answer is pulled out and rendered
  there too, so the trace reads the same way whichever way the model returned
  it.
- **Approvals** are their own row, with the request and its resolution paired
  into one line and both timestamps in the panel — a run that sat four minutes
  waiting for a human used to look identical to one that spent four minutes
  thinking.
- **Retries** group: consecutive attempts on one file emit as
  `↺ Write attempts — config.py · 1 of 2 kept`, with the superseded attempt
  struck through. They were two unrelated rows and the reader had to notice the
  filename matched.
- **Surface badges** name where a row's input came from, so a message steered
  in from a phone is distinguishable from the local prompt that started the run.
- **Overflow**: a payload over 2,400 characters is written to `attachments/`
  and linked, with eight lines of head kept inline.

The eight typed subfolders became one flat `.evidence/attachments/`. The kind
that used to be the folder moved into the filename (`model_0000.prompt.txt`,
`.reasoning.txt`, `.response.txt`) — all three used to be `model_0000.txt` and
would otherwise have collided. The JSONL evidence files stay where they are:
`evidence_outcome()` computes every run's terminal status from them.

`report.md` is gone. `store.report_path()` returns the session's
`log-summary.md`, falling back to a run's own `report.md` (or the older
`narrative.md`) when one exists, so `/run report` still works on runs recorded
before this change. `/run prompt` and `/run cot` read the flat folder first and
the typed folders second, for the same reason.

`essential` and `verbose` still differ, but the line moved. With one document,
`essential` had to withhold the model's own words to stay readable; with two,
the summary stays skimmable on its own, so the response and the reasoning trace
— the two things you debug a small model with — are kept at both levels.
`verbose` adds the prompt that was sent and the context payload.

### Changed — the summary is titles-only (2026-08-21)

Aligned to the Turn Log Viewer design, whose governing rule is that
`log-summary.md` is "deliberately titles-only - each line is a link, not a
description". A tool call and its result are one action to a reader and are now
one row; they were two, and the second quoted the result, which turned a
24-round turn into a fifty-row wall half of it pasted diffs. One word survives
past titles-only: a failed tool is marked on its row, because a live 3B run
called `contract_assert_pass` seven times and was refused every time, and
without the marker those are seven identical rows.

Four smaller gaps closed at the same time: "Building context" is a row at both
levels (the pack itself stays verbose-only); system notices such as "context is
filling; eliding older tool payloads" are a row type in both files, never a
link, and now reach the log at all rather than only the console; the verdict
carries its one-line reason ("2 files changed, checks passed"); and the turn
header carries the full timestamp and the surface it came from.

### Fixed — a self-executed write never reached `changed_files` (2026-08-21)

`replace_symbol` and `append_file` are run by the chat loop itself rather than
handed to the tool registry, and the registry is what journals a mutation. So a
turn whose only edit was a `replace_symbol` recorded no mutation at all: live
2026-08-21, `calc.py` was correctly fixed and the run closed `failed` with
`changed_files: []`. That also blinded `evidence_outcome()` and meant the retry
grouping could never fire for those tools. They now journal an `applied`
mutation with `rollback_available=False` - there is no transaction and no
backup, so promising a rollback would be a lie. Registry writes are untouched
and are not double-counted.

The verdict reason was fixed with it: it now always states the changed-files
fact, so a failed turn can no longer report "checks passed" as its whole story
when the check in question was a syntax verdict on a file it only read.

### Fixed — simple mode never recorded its tools or model calls (2026-08-21)

The readable log is built entirely from the ActionLedger, on the documented
promise that every execution path records its tools there. Simple mode, the
DEFAULT path, never did: it called `log_event` for verification verdicts and
nothing else. The first live run of the new log came back with approvals and
file writes in it and no sign of what the agent read, ran, or said. Tool calls,
tool results, model calls, and reasoning traces are now recorded from
`_run_tools` and `_call_model`.

`messages.jsonl` is untouched, so `evals/harness.py::_turn_telemetry` still
counts rounds and tool calls exactly as before — held down by a test that runs
a full turn beside a transcript and asserts the counts still come back.

### Fixed (the reported failure, from a live transcript, 2026-08-21)

Run against the file it was reported on - `test-shamsu/test1/js/main.js`, 582
lines, over the write cap - on qwen3.5:9b. The report reproduced exactly: 24
rounds, 319 seconds, nothing changed. The file's defect was never a syntax
error; four functions are declared TWICE, and in JavaScript the later
declaration silently wins, which no parser can see.

The transcript named the cause. The model had diagnosed it correctly and tried
the right fix - `replace_symbol(symbol="handlePauseMenuAction(action)",
content="
")`, delete the duplicate - and was refused twice with
"replace_symbol needs a filepath, a symbol and content", then ran out of rounds.
Two defects behind one refusal: the symbol carried the signature the outline had
just shown it, and empty content read as a missing argument rather than an
intent. There is no other way to remove a function - `patch_file` would need the
exact text of a thirty-line body.

- **`replace_symbol` deletes when given empty content**, and accepts a name with
  its signature. Deleting a DUPLICATE is allowed; deleting the last definition
  is refused and names the deliberate route, because two legal steps otherwise
  removed every definition of a function on a live run - a hole opened by this
  fix, not one it inherited.
- **The contract tools answer to the names the model uses.** 23 calls, none
  using `assertion_id`, 17 carrying the right id under `assertion_index`,
  `contract_id`, `claim`, `claim_id` or `assertion` - the `search_files` defect
  again. With exactly one assertion open, evidence alone now resolves to it.
- **Overlapping re-reads are answered from what was already sent.** The old
  guard compared signatures, so `105-210` twice was caught and `100-215` against
  `100-250` was not. 90% of the newly requested range, not of the union.
- **`read_symbol` returns EVERY definition of a name.** A tool that cannot
  express "show me both" cannot be used to remove a duplicate.
- **`run_command` is no longer silently denied** to any caller using
  `approval_override` - the headless runner, `shamsu run`, the eval harness.
  File writes were auto-approved while every shell command hit a console prompt
  with no TTY behind it. The benchmark had recorded that as model failure for
  five days.
- **`patch_file` cannot delete the last definition of a symbol**, and
  `read_file` is withdrawn for the turn after three reads of one path come back
  from cache - announced once, pointing at `replace_symbol`, restored by the
  first edit that lands.

### Added (efficiency is measurable now, 2026-08-21)

- **`EvalResult` carries `rounds` and `tool_calls`**, read from the session
  transcript rather than reported by a driver. `duration_s` conflated model
  speed with round count, so "correct in 16 rounds" and "correct in 24" scored
  identically and the only way to tell them apart was reading transcripts by
  hand.
- **`evals.diff` prints cost per ATTEMPT and below the line.** The verdict never
  reads it: getting cheaper while breaking a case that used to pass is still
  REGRESSED, and spending more rounds to fix a case you used to fail is still
  IMPROVED.
- **`removes_duplicate_definitions_without_losing_anything`** - the real file's
  shape, reproduced rather than copied. Its check counts declarations INCLUDING
  INDENTED ONES: a `grep "^function"` reads a nested definition as absent, which
  produced a false data-loss alarm on one day and missed a real one on the next.

### Added (context control and honest context reporting, 2026-08-21)

- **`/context window [tokens]`** - read or set the context window from the chat.
  The setting has existed install-wide since the web portal needed it
  (`runtime/settings.chat_max_ctx`, read live by `simple_chat.max_ctx`) and the
  terminal, the surface people actually use, had no way to reach it: changing a
  window meant exporting an environment variable and restarting. Says where the
  current value came from, and says so when an environment variable is
  overriding what was just saved, rather than reporting success for a change
  that will not take effect.

### Fixed (three status commands were reporting the legacy loop, 2026-08-21)

- **`/context show` reported a 2,000-token per-tool-result cap while the default
  loop used 8,000.** It read `chat_loop._CHAT_MAX_CTX` and
  `_TOOL_RESULT_MAX_TOKENS` - constants belonging to the legacy path, frozen at
  import, and disagreeing with simple mode. A status command that lies about the
  number most responsible for filling the window is worse than no status
  command. It now reads simple mode's live values and shows the reply reserve
  as a share.
- **`/context compact` described `ContextBudgetManager`'s threshold**, which is
  the legacy compaction, not the one running. It now reports the real thing:
  window, summary cap, compaction count, elision count, and the distinction
  between them.

### Fixed (context construction: shares, not flat constants, 2026-08-21)

- **The reply reserve could be the entire window.** `max(4096, ceiling // 4)`
  returned 4096 at every window below 16k - 50% of an 8k window and **100% of a
  4k one**, leaving nothing for the prompt. Unreachable while 32k was the only
  setting anyone used; `/context window` makes it reachable and
  `_shrink_for_oom` was already walking sessions down into it. The floor now
  gives way rather than eating the window, capped at a third.
- **One tool result could be 97.7% of an 8k window.** `MAX_TOOL_RESULT_TOKENS`
  was flat at 8,000 - a quarter of a 32k window and nearly all of an 8k one.
  Now a share with that value as its ceiling. This is the same defect
  `output_reserve` already fixed once: *"a fixed 4096 reserve is what starved
  simple mode."*
- **The prompt no longer claims a past on a fresh thread.** *"Earlier messages
  in this conversation are real... including turns you can no longer see"* was
  sent on every turn including the first. Now a conditional section, gated on
  the session having turns behind it. (Honest note: this removed a false claim
  but did NOT fix the reply that exposed it - a 3B still opens with an apology
  when given a non-coding instruction, and the same model on the same fresh
  thread answers a CODING request cleanly. The prompt was wrong; it was not the
  cause.)
- **A reply that is nothing but a tool-call object is no longer the answer.**
  `parse_model_turn` salvages a leaked call only on an exact name match, which
  is right for prose - an unregistered name mid-explanation is an example, not
  a call. But when the whole reply is the object there is no prose for it to be
  an example in, and live 2026-08-21 a turn answered
  `{"name": "run_file", "arguments": {"filepath": "hello.py"}}` as its finished
  answer, for a tool that does not exist. The closest-match correction never
  fired because the call never reached dispatch. Now nudged, with the nearest
  real names.

### Added (agent loop phase 3 - a plan that is written down and shown again, 2026-08-20)

- **A job with parts is asked to write them down.** `contract_create` has been
  offered all along and a model that does not think to call it never does; new
  `agents/plan_anchor.py` asks once, naming the call rather than stating a rule.
  ("Plan before you start" has been in this project's prompts before and did not
  survive contact with a 3B.) Conservative on purpose: a false positive costs a
  round AND anchors the model to a plan it had no reason to write, while a false
  negative costs nothing.
- **And shown it again every turn.** This is the half that was missing. The
  contract has held ordered, persisted, individually-checkable items for weeks,
  and reached the model only if it called `contract_status` - so the thing meant
  to keep a multi-step task on the rails was invisible to precisely the model
  that had lost the thread and stopped asking. It is now re-injected into the
  grounding block, capped, and dropped once every item is resolved, because a
  finished contract is history rather than a plan.
- **A read-only `plan` category.** smallcode's `planner.md` persona is a strong
  planner for one reason visible in its frontmatter - `tools: [read_file,
  find_files, search, ...]`, no write tools, so it *cannot* skip to
  implementing. That discipline needs no sub-agent and no second model call
  here: it is a tool category with the write tools left out. "how should we
  approach the refactor?" now routes there rather than being handed the write
  tools because `refactor` outscored the question.

  On smallcode's step cursor, which is NOT ported: their own code says *"Don't
  auto-advance - let the model explicitly mark completion. Auto-advance leads to
  drift in long traces."* `contract_assert_pass` already is that mechanism.

- **Adaptive retry temperature** (`src/model/adaptive_temp.js`): first retry
  colder, second warmer, then back to the configured value. At one fixed
  temperature a retry produces the same strategy and the same mistake, which is
  how one payload went out nine times byte-for-byte.

### Changed (the eval diff stops being too blunt, 2026-08-20)

- A movement is now withheld only if it is flaky **and** not statistically
  significant (one-tailed Fisher exact, p <= 0.05, enumerated directly so the
  tool still runs in a bare checkout). The flat exclusion shipped that morning
  proved too blunt within hours of real use: it meant a case that was flaky
  BEFORE could never be shown to have been FIXED, however solid it became. The
  live case that exposed it - `4/7 -> 7/7` - is still correctly withheld at
  p~0.19; `1/20 -> 20/20` no longer is. Regressions are judged by the same test
  in the other direction, so a guard that quietly destroys a case cannot hide
  behind "it was flaky anyway".

### Added (read path and onboarding, 2026-08-20)

- **Both ends of a file nothing can outline.** Outline-first answered large CODE
  files; everything else - `.md`, `.txt`, `.csv` - still got a head clip, which
  is precisely what starts the dead end in SMALLCODE_GAP_ANALYSIS.md §2: the
  model patches against a half it was never shown. A 900-line changelog was read
  as its oldest entries, and then the model was asked to add one at the bottom.
  Now the first and last 60 lines arrive with the gap named and a pointer to
  `start_line`/`end_line`. Code is untouched: an outline shows the whole shape,
  which beats two arbitrary slices.
- **`This project: Python, tests: `pytest -q`.`** - smallcode's bootstrap, one
  line in the grounding block. Every piece already existed: the manifests are
  one `exists()` each and `detect_test_command` already read package.json
  scripts and pytest layouts. Nothing had ever summarised them into the prompt,
  so a model opening a fresh workspace spent three to five calls working out
  what kind of project it was and how to run its tests - every session. Silent
  when it knows nothing, because "Project: unknown" looks like an answer.
- **Claude/OpenAI-shaped tool names resolve.** smallcode's `normalizeToolCall`.
  A model trained on those transcripts reaches for `Edit`, `Bash` or `Grep` by
  reflex, and those are far enough from a SHAMSU name that even the new fuzzy
  matching found nothing - live, `Edit` fell all the way through to a re-listing
  of the whole roster.

### Added (agent loop phase 2 - the guards simple mode did not have, 2026-08-20)

New module `agents/loop_guards.py`, adapted from smallcode
`src/governor/early_stop.js` and `quality_monitor.js`. Simple mode already had
eight detectors - prose, promise and empty-turn nudges, the contract nudge,
truncation refusals, the unproductive-edit ceiling, repeated reads, the per-file
edit ceiling - every one written inline in a `_run_turn` now past 2,600 lines.
They work, and none could be tested without standing up a whole loop. The four
below are the ones that did NOT exist; the older eight stay inline for now,
because moving working, tested code is risk with no behaviour to show for it.

- **Read-loop detection** - soft at 5 consecutive read/search calls that produce
  nothing, firm at 8. Simple mode already caught the same read repeated three
  times, which is a different fault: that is a model losing track of what it
  has. Eight DIFFERENT reads producing nothing is a task with no terminal state
  - "review X" can always justify one more file - and no counter saw it. Reset
  by producing ANYTHING, not only by writing: an answer is production too.
- **Greeting regression** - a model replying "How can I help you today?" after
  eleven tool calls has lost the conversation. Deliberately matched on whole
  phrases and only when work has already happened this turn, so "Hi - I've added
  the handler" stays a normal answer.
- **Closest-match on an invented tool name.** `There is no tool called X.
  Available: <thirty names>` re-listed a roster already in the prompt the model
  had just shown it was not reading. It now answers with the nearest few, and
  with the exact name when only a `functions.` prefix was wrong.
- **Per-tool trust decay** - three consecutive failures demote, five withhold
  for the session. **A writing tool is never withheld**, which is the deliberate
  difference from smallcode: theirs may drop any tool, and dropping `patch_file`
  leaves a model that cannot edit anything - a worse state than the loop it
  prevents. A search returning nothing can be taken away; the ability to change
  a file cannot. Never empties the roster either.

### Fixed (a third exit before the turn gives up, 2026-08-20)

- **Four failed edits now change the approach instead of ending the turn.**
  The ceiling used to stop with *"I have stopped rather than keep guessing. It
  would help to tell me the exact text to look for, or to paste the few lines
  around the problem"* - an apology that hands the work back to the user, and
  the thing users actually reported when asking the agent to fix a syntax error
  it had introduced. Patching was one strategy and it was the only one tried.

  The loop now says so once, and names the call: read the file's outline,
  `read_symbol` the one function that is wrong, then `replace_symbol` with its
  complete new body. That is the tool which does NOT require reproducing the
  old text byte-for-byte - precisely the step that has been failing four times
  in a row. smallcode's equivalent forces a whole-file rewrite; here that would
  be a harder version of what the model is already failing at, and
  `MAX_WRITE_CHARS` would refuse it for any sizeable file, so it would swap one
  dead end for another.

  Once per turn. Offered twice it stops being a change of strategy and becomes
  the loop repeating itself at the model, so the second time it really does
  stop.

### Added (tools simple mode could not reach, 2026-08-20)

An audit of the registry against simple mode's roster found **36 of 43 tools
were never offered to the model** - built, tested, and unreachable. The clearest
symptom was already sitting in `BENCHMARK.md`: `rename_file_via_move_tool`, an
eval case NAMED after `move_file`, failing and annotated as model variance. The
only route to a pass was guessing `mv` against `move` against `ren` through
`run_command` and getting it approved.

- **`move_file`** - renaming is not a write plus a delete, and simple mode had
  neither half.
- **`delete_file`** - the other half of editing a project. Ships WITH `ask_user`
  deliberately: its own description tells the model to ask rather than guess
  between candidate targets, and until now that pointed at a tool simple mode
  did not offer.
- **`ask_user`, and the loop half that was missing.** The tool never blocked -
  it returns a structured question and expects the loop to end the turn on it.
  The legacy loop did; simple mode did not, so the tool sat unreachable while
  the prompt told the model to ask whenever a decision was the user's to make.
  A question now ends the turn as a normal answer (not a `stop` - nothing went
  wrong), and stands in the transcript as an assistant turn, so the next thing
  the user types reads as its answer. No pending-question store: the
  conversation is the store.
- **Read-only `git_status`, `git_diff`, `git_log`** - so the model can see what
  it actually did rather than what it believes it did. `_with_diff` shows one
  edit; these show the turn. Gated on the workspace being a repository, by the
  same rule as every other conditional family. The 19 mutating git tools stay
  out: `run_command` reaches them with approval and the risk classifier.

Web search and page fetch were **deliberately not wired**. They depend on an
auto-started SearXNG instance, and offering a tool that may always fail
contradicts the rule this codebase already committed under the title *"Offer
only the tools that have something to answer from."* They need a reachability
probe first, like the other conditional families have.

### Added (deterministic tool-category routing, 2026-08-20)

- **`agents/tool_classifier.py`** - a weighted regex scorer over the user's
  message that narrows the tool roster with no extra round, ported from
  smallcode `src/compiled/tool_router.js`.

  Simple mode had two ways to shrink the roster and neither covered the models
  this project ships on. `select_category` costs a full round trip and engages
  only at or below 16,384 tokens of context; `_without_unavailable_families`
  is free but asks *"could this tool answer at all?"*, never *"does THIS
  request need it?"* Above 16k the catalogue therefore went out whole -
  measured at **26 schemas and 3,196 tokens on every turn** of a 32k window,
  about a tenth of it, growing with every tool added. That tax is what made
  the seven tools above look expensive.

  Measured after: `fix the missing brace in game.js` sends 14 schemas / 1,885
  tokens, `run the tests` sends 10 / 1,200.

  **One deliberate difference from smallcode.** Their direct mode has no
  escape: a wrong guess strands the model with the wrong tools and no way to
  say so. Every narrowed roster here carries `select_category`, so a
  misclassification costs one round trip to correct - and an explicit choice by
  the model outranks the scorer. A guess with a way back is a different
  proposition from a guess without one. Low confidence, a near-tie, a greeting,
  or a request over 300 characters all send everything: a classifier unsure
  what a request wants is not evidence that it wants little.

### Added (agent loop phase 1, 2026-08-20)

- **`python -m evals.diff <baseline> <feature>`** - a mechanical verdict on
  whether a change helped, adapted from smallcode `bench/diff.js`. Exit 0
  improved, 1 regressed, 2 noise, 3 error, so it can gate CI. It exists because
  §31.1 scored anywhere from 1/7 to 5/7 across nine runs of identical code: at
  that variance nobody can read a delta out of two BENCHMARK.md tables by eye,
  and every behavioural change from here on is a change to a stochastic system.
  Three departures from smallcode, all forced by the fact that our harness runs
  N samples per case where theirs runs one:
  - A case's reward is its PASS FRACTION, not a boolean. `2/3 -> 3/3` is a real
    movement their model cannot express, and it is the size of movement a guard
    change actually produces.
  - A case flaky in EITHER run is reported and then held out of the verdict, on
    both sides of the delta. `render_report`'s footer has said *"a delta that
    lives entirely inside the flaky set is no delta"* for months and nothing
    enforced it.
  - Unequal sample counts REFUSE to compare instead of printing a caveat.
  A case that passed every attempt and now fails every attempt overrides a
  positive average outright - no mean should be able to buy back a behaviour
  that used to work every time.

### Fixed (agent loop phase 0, 2026-08-20)

- **A file a patch broke is no longer reported as one still being written.**
  An open block means two opposite things - the first section of a chunked
  write, or a closing brace a patch just ate - and nothing distinguished them.
  So `node --check: SyntaxError: Unexpected end of input` was thrown away,
  replaced with "that is expected part-way through - continue with
  `append_file`", and the whole report returned `ok: true`. A user asking the
  model to fix the file was asking it to fix something it had just been told
  was fine, and the advice it did get - append to the END - cannot close a
  brace missing in the MIDDLE. The exemption now requires that the write which
  last landed ADDED to the file: `append_file`, a creation, or any write whose
  diff shows a net gain in lines. A patch never qualifies. Where the file
  genuinely was being built in sections earlier in the turn, the real error is
  reported *and* says so, rather than one fact being suppressed to protect the
  other.
- **An unclosed block points at the innermost opener, not line 1.**
  `open_blocks` is the stack still standing, so its first entry is the file's
  outermost block - for a module wrapped in a class, line 1 - which sent a
  model repairing a missing brace to the top of a file whose damage was three
  hundred lines lower. The last entry is the nearest to where the text stops.
- **Two failures no longer cost a reasoning model its reasoning for the rest of
  the turn.** smallcode's rule is `isRepair && attempt > 1` - the model already
  overthought THIS solution. Ours read a turn-wide tally incremented by ten
  different things, including nudges that are not repairs, and never reset. Any
  write that lands now clears it.
- **The write-refusal and OOM stops stop replaying into history.** Audited
  against every message `_stop` can emit; these three were the only harness text
  still hydrating as assistant turns. "I refused all of them. Nothing was
  changed." is not something a model should learn is a normal way to end a turn.

### Added

- A per-call content cap for every tool that carries a payload
  (`write_file`, `append_file`, `patch_file`, `read_and_patch`,
  `create_and_run`): `clamp(2,000 | 0.85 x reply_cap | 8,000)` characters. This
  restores smallcode's 4x headroom ratio, where the model is never permitted to
  attempt a write large enough to exhaust its own output budget. The ceiling is
  llama.cpp's ~13KB tool-argument wall, which does NOT report
  `done_reason: "length"` and so was invisible to the existing truncation
  guard; the floor says the window is the wrong shape for the task rather than
  degrading to useless chunk sizes. `MAX_REPLY_TOKENS` is deliberately
  unchanged - the unit of work is bounded, not the budget.
- The number 60 lines is now stated in the system prompt AND in the schema
  description of every payload argument, not only enforced in the tool. A
  refusal names the strategy ("write the first 60 lines, then append_file each
  section") rather than only the limit, which turns an unrecoverable failure
  into a recoverable one: the content was fully generated and is merely
  rejected at the door.
- A pre-write gate that tests for TRUNCATION SIGNATURES rather than validity -
  an unterminated string or comment, a dangling operator, a bracket opened on
  the last line - for new files and for every language, closing the hole where
  both write-time gates bailed out when the target did not already exist and
  only understood Python. A first section with unclosed blocks passes, because
  a gate testing for validity would refuse every legitimate chunk.
- Continue-from-the-tail recovery in simple mode, language-agnostic: a file
  found stopping mid-construct is asked for ONLY the missing remainder, quoted
  against its own last twelve lines, instead of being resent whole.

### Added (read path, 2026-08-20)

- **Outline-first reading.** `read_file` on a file over 200 lines returns its
  outline - every class and function, its signature and its exact line range,
  bodies omitted - instead of the first 24,000 bytes. Head-clipping is what
  started the dead end in §2: the model patched from what it saw, `old_string`
  was in the half it never saw, the fuzzy retry missed too, and the whole-file
  rewrite was refused for being a partial read. Deterministic - Python through
  `ast`, braced languages through a declaration scan - rather than smallcode's
  LLM summary of the first 8KB, which derives a 2,000-line file's outline from
  its first ~200 lines and costs a full generation.
- **`read_symbol`**, the follow-up an outline earns: one function or class,
  exactly, from the same parse that produced the outline, so the range cannot
  drift from what the model was shown.
- **Line numbers on every read**, smallcode's gutter. `start_line` is arithmetic
  on a wall of text until the model has seen which line is which. The gutter is
  stripped back out of `patch_file` arguments, so copying what you were shown is
  safe.
- **`run_tests`**, which detects the project's test command (npm script, pytest
  layout, Cargo, go.mod, Makefile) instead of leaving the model to guess it, and
  runs it through `run_command` so approval and the risk classifier still apply.
- **`use_skill` and a skill index in the prompt.** The skill loader, its
  frontmatter parsing and its override rules all existed and nothing in simple
  mode had ever called them. Adds a `large-file-surgery` skill for the
  outline -> symbol -> patch -> verify workflow.
- **The system prompt is now `agents/prompts/simple_system.md`**, section by
  section, so the most-edited and least code-like thing in the agent can be read
  and changed without opening Python. Adds smallcode's acting rule: a model that
  writes one section and asks "what would you like next?" spends the turn on a
  question the user already answered.

### Added (symbol editing + Definition of Done, 2026-08-20)

- **`replace_symbol(filepath, symbol, content)`** - replace a whole function or
  class by NAME. `patch_file` could never do this cheaply: replacing a function
  means reproducing every line of the old one exactly, and a model that can
  write the new one will still fail to retype the old one. Three guards, live
  proven: content is re-indented to the original's column (a small model sends a
  method at column zero far more often than not); an edit that would stop a
  working file parsing is refused; and an edit that would silently DELETE
  members of a container is refused by name.
- **Definition-of-Done contracts** - `contract_create`, `contract_status`,
  `contract_assert_pass` / `_fail` / `_skip`, and a done-guard that sends a
  premature "the task is complete" back with the list of unchecked assertions.
  Stored on disk, because a `SimpleChatLoop` is rebuilt for every user message
  and a contract that does not outlive one turn is not a contract. `passed`
  requires evidence; `failed` counts as resolved, so the model can still REPORT
  a failure. `SHAMSU_CONTRACT=0` disables it.
  (Distinct from `verify/contract.py`, which DERIVES a contract from the
  prompt, and from `verify/dod.py`, which runs registry-declared checks. This
  one is authored by the model for the task in hand.)
- `read_symbol` on a container returns ITS outline rather than its body. Live
  2026-08-20 the model did exactly as told - read the outline, then read_symbol
  the class it needed - and got 313 lines back, because `export class Player`
  spanned lines 34-347. The outline had just saved the window and the next call
  spent it.
- A missing symbol now suggests the closest matches before listing the roster.
  The model asked for `initializePlayer`, `updatePlayerState` and `renderPlayer`
  in three consecutive calls; each time it was handed thirty names in one line
  and invented a fourth.

### Fixed

- **An append that breaks a working file is rolled back.** Live 2026-08-20 the
  model was shown a REPLACEMENT for `takeDamage` and appended it past the
  closing brace of the class, leaving the module unparseable - then appended the
  same eleven lines again. Structural counting cannot catch this (the block is
  perfectly brace-balanced), so the write happens, is judged by the real
  checker, and is undone. Silent when the file was already unfinished, or the
  guard would break chunked writing.
- **The prose nudge no longer leads with `append_file`.** It said "call
  append_file to add it to the end", and a model showing a replacement took that
  literally - which is what produced the corruption above. It now leads with
  `replace_symbol`, then `patch_file`, and offers append only for content that
  belongs at the end.
- `read only the functions you need` is no longer classified as read-only MODE.
  A run that fixed a real bug reported `contract violation: prompt forbade file
  changes but 2 changed`, because the spaced form matched. `read-only` and
  `readonly` still match unconditionally; the spaced form now has to prove it is
  not governing an object.

- **The truncation gate no longer judges a fragment as a file.** It ran on
  `patch_file.new_string` and refused a legitimate JSDoc block three times with
  "it ends inside a /* comment opened on line 23", then ended the turn blaming
  an output limit that had never fired. A patch replaces a region that may start
  inside one block and end inside another, and an append chunk is unfinished by
  design. The gate now runs only on `write_file` and `create_and_run`, where the
  payload really is a whole file; the size cap still applies to all five.
  smallcode caps payload size and checks nothing else.
- Reading an unchanged file again says so instead of resending it - eight
  `read_file js/game.js` calls in one turn were eliding the window to make room
  for copies of a file that had not changed. Unlike smallcode's version, the
  memory is dropped whenever an elision sweep runs, so the claim is true
  whenever it is made.
- Ranged reads are no longer counted as repeated reads. `_argument_summary`
  returned the filepath alone, so section 3 of a file read in pieces was
  answered with "you have already called this" - firing on exactly the strategy
  the outline now tells the model to use.
- The stop message after three refused writes names the cause it actually had,
  instead of blaming the output limit for a content refusal.
- The bundled `developer` skill said "Default to `write_file` with the COMPLETE
  file content" - the exact opposite of the 60-line rule the tool enforces. A
  skill that fights the harness is worse than no skill.

- A file still being built now reports its open blocks as PROGRESS ("3 block(s)
  still open - continue with append_file") instead of as a fault. Verifying
  after every chunk was correct and had to stay; reporting an unfinished
  section as broken would have sent the model repairing a file that was simply
  not finished yet. A file left open when the turn ENDS is still failed, so the
  run outcome cannot read a half-written file as a success.
- A write that GROWS a file no longer counts toward the repeated-edit ceiling.
  Live 2026-08-20, told to build a 1,500-line file, qwen2.5:3b chunked as asked
  but carried each section with `write_file`; five verified-clean sections in,
  the turn was stopped for "5 blind edits I cannot confirm". The exemption
  already existed for `append_file` and now follows the shape rather than the
  tool.
- Unknown models no longer silently drop to an 8,192-token window. The table
  was exact-match only, so `qwen2.5:3b-instruct-q4_K_M` - one quantisation
  suffix from a listed model - asked for 8k, which collapses the reply cap and
  shrinks every write cap derived from it. Family patterns are consulted before
  the fallback.
- `test_count_tokens_falls_back_when_asset_missing` left the tokenizer cache
  memoised on a missing asset, so every later `count_tokens` in the session
  silently used chars/4.

## 0.4.0b1 - 2026-07-20

### Added

- Full-request noninteractive harness with deterministic approval policy,
  dry-run, timeout, JSON result contract, and persisted-evidence validation.
- Canonical ActionLedger run folders for every prompt, including structured
  decisions, tool/model calls, context records, command output, diagnostics,
  mutations, verification, final output, and concise `/run show` inspection.
- Composite routing, mentioned-document normalization, shared workspace file
  policy, asynchronous memory finalization, TaskFlow PRD acceptance, and
  complete PRD-to-Django generation/browser checks.
- Web provider fallback and browser capability status, one-time first-run
  readiness report, expanded `/doctor`, and idempotent workspace schema
  upgrades that preserve historical evidence.
- Three-OS CI lifecycle validation and a deterministic Python/Django/Node/
  React/mixed release dogfood benchmark.

### Fixed

- False-success outcomes, swallowed patch/fallback errors, ungrounded compound
  routing, malformed approval semantics, and non-actionable Git probe errors.
- Missing optional run artifacts on read-only requests and incomplete run
  summaries.
- Unix lifecycle scripts failing under Bash because of CRLF line endings.
- SQLite web-cache connections remaining open until garbage collection on
  Windows; cache creation is now lazy for non-web prompts.

### Measured

- 1.266s import startup, 1.071s cold first answer, 0.307s slowest warm answer,
  90.9 MB peak RSS, and 52,128 bytes of run-log growth across five deterministic
  dogfood sessions on the release workstation.
- Default model tier: 11/12 cases at three samples; light tier: 9/12. Stochastic
  cases and tier limitations are documented rather than hidden.

## MVP Release

This MVP focuses on a local-first path from workspace understanding to
approval-backed project work on low-resource machines.

### Added

- CLI REPL with workspace-scoped `index`, `status`, `log`, `search`,
  `symbols`, `parse-prd`, `models`, and `django setup` commands.
- SQLite-backed workspace index with Python symbol extraction, snippets, and
  stale-file cleanup.
- Markdown PRD parsing, rule-based entity extraction, and `ProjectSpec`
  assembly.
- Deterministic Django fixed templates for generated projects using Django,
  DRF, Simple JWT, crispy forms, DaisyUI, HTMX, and SQLite.
- Natural-language routing for QA, code edit, bug fix, audit, test generation,
  documentation, and project-generation intents.
- Approval-backed command runner with workspace checks, command risk
  classification, blocked-command rejection, timeouts, captured output, and
  secret redaction.
- Django generated-project setup runner for `pip install -r requirements.txt`,
  `makemigrations`, and `migrate`.
- Approval-backed patch validation, Rich preview, apply, rollback, backups,
  failure restore, and post-patch re-indexing.
- Read-only git dirty-worktree helpers for safer edits.
- Local JSONL audit trail under `.shamsu/` for safety-sensitive events.
- Local Ollama runtime status and repair helpers.

### Changed

- README now includes the PRD format guide, generated Django project run guide,
  demo script, and explicit known limitations.
- CLI help now presents workflow examples and generated-project setup commands.
- Local logs and command outputs are redacted before display.

### Known Limitations

- SHAMSU is a workspace sandbox, not an OS sandbox or Docker isolation layer.
- Full PRD-to-Django project generation is branch-dependent until the complete
  pipeline lands on the default branch.
- Generated Django projects target local development with SQLite.
- PostgreSQL, Docker deployment, React SPA generation, file uploads, email
  delivery, and background workers are outside the MVP scope.
- Local model quality and speed depend on the installed Ollama models and host
  hardware.
