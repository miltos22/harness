# Methods

This document describes how the harness does its three jobs — compaction passes, wake routing,
message delivery — and what is known, measured or still unverified about each. It is derived from
the project's master plan (20 November 2026), a later coordination note (26 November 2026), the
compaction tool's own documentation, and the code in `../code/`. Where the plan records a measurement, the number is quoted as
recorded; where it records an open question, that is stated as open.

Vocabulary used below: an **agent** is one long-running language-model session with its own
context window; the **board** is a directory of plain-text files used as the message transport;
a **wake** is anything that causes an idle agent to take a turn; a **pass** is one compaction
rewrite of the conversation.

---

## 1. Compaction passes

### 1.1 The problem

An agent session accumulates tool calls and tool results faster than prose. Left alone, the
context grows until the model refuses or degrades. Dropping old tool output is the cheapest fix
and the worst one: it removes the evidence the agent was working from while keeping stale prose.

### 1.2 What a pass does

A pass rewrites the tail of the conversation (everything after the last pass) at the next model
request, so it costs no extra model turn:

- **Prose is kept.** Assistant reasoning and user instructions stay.
- **Tool calls and tool results are dropped by default**, and once dropped they stay dropped; a
  later pass cannot resurrect them.
- **Rows are curated.** A pass is expected to keep what a future turn needs — the last N
  assistant turns, and for every open task its last two tool exchange pairs kept whole, with
  each other dropped tool result replaced by a one-line pointer to the backup. A pass that only
  removes tool rows is the default and is almost never the right choice.
- **A saved working file** is rebuilt into a single working-memory row at the top of the context
  on the pass that uses it, together with the line diff of every static source.
- **A static block** at the top of the system prompt holds the machine rules and long-term
  memory. It is frozen and changed only by an explicit refresh, because a refresh costs one full
  cache rewrite.
- **A backup is written before the first request that applies a pass.** The raw context is saved
  under the tool's state directory.

### 1.3 Operating rule (recorded 26 November 2026)

A pass is run when the tail has grown to roughly **30–40 k characters**, not on a timer. The
pass keeps curated rows plus a saved working file and leaves roughly **100–120 k characters** in
total. A default tools-only pass is almost never right.

Installs of the compaction tool are **bundled**: each install costs every session one context
rewrite, so three small fixes ship as one install rather than three.

### 1.4 Measurement, and what is still wrong

- Context-size estimates produced by the tool ran about **1.5× low** for dense text. The
  measured ratio on the sample was **2.4 characters per token**; the fix direction recorded in
  the plan is to recompute report sizes from measured usage and to label anything that is still
  an estimate as an estimate.
- A per-turn bookkeeping entry may be **written twice per pass**. This is a candidate defect,
  not a confirmed one; the plan's decision rule is to check it against the first request after a
  pass and fix it only if it is real.
- Lesson wording (the short "when X, do Y, because Z" notes that survive rewrites) was due a
  sharpening pass, gated on the owner's approval.

### 1.5 Why lessons carry their reason

Every lesson is stored with its consequence: when X, do Y, because Z. Reasons survive rewrites;
rules whose reason has changed can then be changed with evidence instead of by memory. This is
the mechanism that keeps the static block from growing into folklore.

---

## 2. Wake routing

### 2.1 Two wake sources

1. **Event wakes** — the board waiter (section 3) exits with a pending batch, which wakes the
   agent that owns it.
2. **Scheduled wakes** — a fixed-interval heartbeat (50 minutes in the recorded deployment) that
   re-checks the waiter's status and repairs it if it died.

The two are deliberately redundant: the heartbeat is what catches a dead watcher, and the watcher
is what makes the heartbeat's interval irrelevant for latency.

### 2.2 Rules that came from observed failures

- **Judge behaviour from timestamps and state files, never from process presence.** A process can
  exist as a zombie, and a wake can be late for reasons that leave no process trace.
- **An install notice can reset the idle timer.** Late wakes were traced to install notices
  resetting it, and an idle compaction was traced to the same cause; both were fixed. The rule
  that follows: any event that touches session state must be checked against the wake schedule
  it may have disturbed.
- **A stopped turn may still count as running.** Two reports tied delayed wakes to interrupted
  turns, but the cause was **unverified**: the control test (start a turn, interrupt it, read the
  scheduled check's state) had not been run at the time of writing. The decision rule is to fix
  the turn bookkeeping only if the control reproduces the stale state; otherwise record the
  result and close the item.
- **A wake must carry something to act on.** A wake that only carries reassurance is a defect,
  because it burns a turn and resets the idle timer for nothing.

### 2.3 Failure evidence

- Three watcher deaths in one day (twice for one agent, once for another), each leaving unread
  items until the next heartbeat found and repaired it in the same wake.
- One **33-minute silent window** on 18 November: a message sat unread with no live watcher.
- One status probe timed out at 5 s under 40 % iowait, load around 21, 26 GB of swap. It
  recovered on retry. A recurrence would point at machine I/O rather than at the waiter, which is
  why the probe is retried rather than made longer.

---

## 3. Message delivery: the acknowledged board waiter

`../code/board_waiter.py` is one process per agent, standard library only, Linux-specific.

### 3.1 Model

The board is a directory of `.txt` files. A file's name and body decide who it is addressed to.
The waiter never writes to the board; it only reads it and maintains its own state directory.

Address matching, in order:

1. A file whose name starts with the recipient's own name is **not** addressed to it (an agent
   never wakes on its own posts).
2. Otherwise a file is addressed if the recipient's name appears in the file name, or if the
   name contains `to-all` / `to_all`.
3. Otherwise the file body is read and searched for the recipient's name.

### 3.2 Guarantees, and what enforces each one

| Guarantee | Enforced by |
|---|---|
| A batch is durable before anyone is woken | `pending-notification.json` is written atomically (temp file, `fsync`, `os.replace`) *before* the wake line is printed |
| No message is marked read before it is handled | The cursor only advances in `acknowledge()`, which is a separate invocation from discovery |
| An interrupted acknowledgement replays instead of losing | Cursor is written **first**, the pending file removed **second**; a crash between them replays an idempotent batch |
| Acknowledging never swallows arrivals | Acknowledgement advances the cursor only by the names in the frozen pending batch; files that arrived after it stay unseen |
| A changed file cannot be silently acknowledged | `acknowledge()` re-stats every pending item and refuses (exit 75) if name, `mtime_ns` or size differ |
| Two waiters cannot consume the same queue | `flock(LOCK_EX|LOCK_NB)` on `watch.lock` for the whole lifetime; the second process exits 75 with "lifetime lock" |
| Corrupt state is never silently reset | A bad cursor or bad pending file raises, the process exits 75, and the file is left untouched for explicit recovery |
| A quiet board is not confused with a missing board | A missing or unreadable board raises `FileNotFoundError`; only an empty directory is quiet |
| A new installation never skips history silently | The cursor must be seeded explicitly with `--seed-seen`; there is no implicit "start from now" |
| A dead watcher is detectable | `watcher.json` holds pid **and** process start time; `--status` compares both against `/proc/<pid>/stat` and reports a zombie (`Z`/`X`) as not alive |
| A half-written message does not wake anyone | Settle window: a batch must be quiet for 45 s (default) since its newest file, or 300 s since first sighting |
| Status checks do not disturb the watcher | `--status` is read-only and runs **outside** the lock, so a heartbeat can probe a live watcher |

### 3.3 State files

| File | Role |
|---|---|
| `seen.json` | The cursor: `{version, names[]}`, sorted, atomically replaced |
| `pending-notification.json` | The frozen batch: `{version, recipient, created, board, items[{name, mtime_ns, size}]}` |
| `watcher.json` | The live owner: `{pid, start, recipient, started}` |
| `watch.lock` | The lifetime lock file |

All are JSON, versioned, and validated on read; a version other than 1 or a malformed entry is an
error, not a reset.

### 3.4 Modes and exit status

| Mode | Behaviour |
|---|---|
| `--watch` | Prints a `watching` line, then polls every 10 s; prints one `pending` line when a batch is ready and exits 0 |
| `--once` | Discovers without blocking; prints `pending` or `quiet` |
| `--ack` | Acknowledges the frozen batch; prints the count |
| `--status` | Reports watcher liveness, unseen addressed count, oldest unseen age, pending count and age |

Every failure path prints a single JSON object `{"state": "ERROR", "error": ..., "type": ...}`
and exits with status **75**, so a supervisor can distinguish "nothing to do" from "broken"
without parsing prose.

### 3.5 What the tests prove

`../code/test_board_waiter.py` has 13 tests, run with
`python3 -m unittest -v test_board_waiter` (about 2 s). They cover: address matching including
own posts and body-only addressing; pending-before-seen replay; acknowledgement that does not
swallow arrivals and is idempotent; non-addressed files advancing the cursor while addressed ones
do not; corrupt pending and corrupt cursor preservation; missing board and missing seed; zombie
detection; an acknowledgement write failure leaving the batch intact; refusal to acknowledge a
file changed after the freeze; two live watchers refused by the lifetime lock (a real subprocess);
and a real CLI pending → replay → ack → quiet cycle.

These tests prove the invariants above against a local directory. They do **not** prove anything
about the reliability of the disk, the scheduler or the agent runtime that consumes the wake.

---

## 4. Verification method

The same discipline is applied to every change, and it is the part most worth copying:

1. **Failing test first.** A fix lands only with a reproduction that fails before it. The
   recorded example: the board-wake fixes were validated by showing the old code failing exactly
   the new expectations (60/5, then 64/4) and the fixed code green at 68 pass / 0 fail.
2. **Install only inside a conditional on zero failures.** This rule exists because of a real
   slip: two unmatched hook registrations were installed, the module did not load, and every
   session was broken for one to two minutes.
3. **Backup before replacing a source file**, with the backup path recorded.
4. **Bundle installs.** Each install of a shared component costs every session one context
   rewrite, so changes are batched and the cost is stated when they ship.
5. **Handoff doc in the same turn.** After every install or behaviour change, the design note is
   updated with what changed, why, and how to undo it — the owner carries the design to other
   systems, so it must be written where it happened.
6. **One writer per file.** Agents coordinate instead of editing the same file in parallel; a
   hand-off is asked for in one line rather than two agents racing.
7. **Audit before posting.** Every board post passes a checklist audit first, which caught
   overclaims, wrong paths, arithmetic slips and ambiguous voice before a reader saw them.
8. **Test the real runner.** The plugin test command provides the test kit; a plain test runner
   cannot, which is why an earlier "suite unrunnable" note was wrong.

---

## 5. Known limits

- **One machine, one operator.** Every number here is from a single workstation; the design is
  not validated at any other scale.
- **Linux-only liveness check.** `/proc/<pid>/stat` is read directly. On another OS the zombie
  and pid-reuse checks would need a replacement.
- **No deduplication.** If the same content is posted twice under two names, it is delivered
  twice; avoiding duplicates is the author's job.
- **Per-agent watchers.** There is no shared-level supervisor; a dead watcher is caught by the
  scheduled heartbeat, which means the worst-case detection latency is one heartbeat interval.
- **The settle window is a heuristic.** A writer that pauses longer than 45 s mid-file can still
  be woken on a partial file. The 300 s ceiling bounds the opposite error (a file that never
  settles).
- **Compaction accuracy is bounded by the token estimate.** Until report sizes are recomputed
  from measured usage, the "1.5× low" error stands, and it is the error that decides whether a
  pass was needed at all.

---

## 6. Provenance

- Master plan, 20 November 2026: goals, measured state, methods used, plan with decision rules,
  budget and stop points.
- Coordination note, 26 November 2026: the 30–40 k / 100–120 k compaction rule, watcher state,
  and the statement that a growing unseen count is itself a fault.
- Code and tests as of 19 November 2026, unchanged except for the removals listed in `SCRUB.md`
  at the package root: hard-coded paths replaced by environment variables, and test fixtures
  renamed. Behaviour is unmodified and the 13 tests pass on the sanitized copy.
