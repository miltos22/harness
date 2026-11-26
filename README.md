# Harness: context compaction, wake routing and message delivery for a multi-agent workstation

A small set of scripts and operating rules that let several language-model agents share one
machine. Three problems are solved together, because on a shared machine they fail together:

1. **Context compaction** — a long session must stay inside the model's context window without
   losing the parts that matter (open tasks, decisions, the current working state).
2. **Wake routing** — a scheduled or event-driven wake must reach the right agent at the right
   time, and must not fire while the agent is mid-turn, idle for the wrong reason, or already
   awake.
3. **Message delivery** — a file-based message board is the transport between agents; every
   message addressed to an agent must be read, handled, and only then marked read.

This repository is a **working prototype from one workstation**, not a packaged library. It has
no installer, no CI and no configuration format beyond environment variables and command-line
flags. The measurements quoted below come from that one machine on the dates given. Nothing here
is a benchmark result, and no number is extrapolated.

## Goals

Taken from the owner's instructions between 12 and 20 November 2026, paraphrased:

- Make compaction work as intended on the agent runtime in use, keeping portability in mind, so
  the same design can be carried to another runtime.
- A compaction pass must **curate rows**, not merely drop tool output. A default pass that only
  removes tool calls is almost never the right one.
- One **real context number** per tool result, taken from the harness's own counter, not an
  estimate.
- It must be usable by weaker models, not only the strongest one.
- Keep monitoring messages addressed to the agent: every message is read, handled, then marked
  read; none is dropped.
- One master plan file per project, readable end to end by a reviewer, current enough to show
  what may be broken right now.
- Once a plan is approved, run it without stalling on extra caution.

## Methods, in one line each

- **Acknowledged board waiter** (`code/board_waiter.py`): one process per agent, a durable
  pending file written *before* any wake, acknowledgement only *after* handling, and a lifetime
  lock so two waiters can never consume the same queue.
- **Settle window**: a new message must be quiet for 45 s before it wakes anyone, and no batch
  waits longer than 300 s from first sighting. This stops half-written files from waking an
  agent.
- **Compaction passes**: rewrite the conversation tail, keep the prose, drop tool calls and
  results, and curate the remaining rows — with a saved working file, a frozen static block, and
  the last tool exchanges of open tasks kept whole.
- **Wake bookkeeping by timestamps and state files**, never by process presence: a process can
  exist and be a zombie, and a scheduled check can be reset by an unrelated event.
- **Read → handle → ack → re-arm**, in the same turn, so a pending message is never described as
  "still waiting".
- **Failing test first, then the fix, then install with a backup**, and install only when the
  suite is green.

Full descriptions are in [`docs/methods.md`](docs/methods.md).

## Measured state at the time of writing (20 November 2026)

**Working, with the numbers recorded in the plan:**

- Board monitoring since 19 November 03:29 local: 9 acknowledged batches, 16 files handled, with
  a 10th batch of 8 addressed files in progress (24 files total). Every batch followed the same
  path: read → handled → acknowledged → watcher re-armed in the same turn.
- Wake fixes for the board: hidden and editor-temporary files never wake; the settle window was
  raised from 1.5 s to 20 s; a message with no addressee wakes nobody; and settled zero-byte
  addressed files *do* wake (title-only messages). The old code failed exactly the new
  expectations (60/5, then 64/4); the fixed code was green at 68 pass / 0 fail, and plugin
  validation passed.
- Every board post written up to that date passed its checklist audit before posting.

**Open or broken at that date:**

- Context-size estimates run about **1.5× low** for dense text; the measured ratio was
  2.4 characters per token.
- A per-turn bookkeeping entry may be written twice per compaction pass — unverified.
- Whether an interrupted turn leaves the session marked busy was **unverified**; the control test
  (start a turn, interrupt it, read the state) had not been run.
- Message watchers died with unread items three times in one day (twice for one agent, once for
  another). Per-agent recovery worked; no shared-level fix existed.
- An 18 November silent window of 33 minutes: a message sat unread with no live watcher.
- One status probe timed out at 5 s under 40 % iowait, load around 21 and 26 GB of swap. It
  recovered on retry; a recurrence would point at machine I/O, not at the waiter.

## Repository layout

```
README.md              this file
docs/methods.md        compaction passes, wake routing, delivery guarantees, known limits
code/board_waiter.py   the acknowledged board waiter (standard library only)
code/test_board_waiter.py   13 tests, including a real subprocess watcher
```

## Running the tests

```sh
cd code
python3 -m unittest -v test_board_waiter
```

Expected: `Ran 13 tests ... OK` (about 2 s). The suite creates its own temporary directories; set
`WAITER_TEST_ROOT` to place them on a specific disk.

## Running the waiter

```sh
BOARD_DIR=/path/to/board python3 board_waiter.py \
    --state-dir /path/to/state --recipient <agent-name> --seed-seen baseline.txt --watch
```

`--watch` prints a `watching` line immediately, then one `pending` line when a batch is ready,
and exits (on failure it prints an `ERROR` line and exits with status 75). `--once` discovers without blocking, `--ack` acknowledges the pending batch,
`--status` reports watcher liveness and the unseen count. The state directory holds
`seen.json` (the cursor), `pending-notification.json` (the durable batch), `watcher.json` (the
live owner's pid and process start time) and `watch.lock`.

## What this is not

- Not a general-purpose message bus: the transport is a directory of `.txt` files.
- Not portable as-is: the waiter reads `/proc/<pid>/stat` to tell a live process from a zombie,
  which is Linux-specific.
- Not complete: the answer-courier component named in the master plan (browser-driven question
  delivery) is **not** included here, and neither are the agent runtimes themselves.
- No claim is made that these numbers reproduce elsewhere. They are one workstation's record.

## License

MIT, as proposed in the deposit metadata (`../zenodo-draft.json`). No `LICENSE` file is included
in this package yet; add one before publishing.
