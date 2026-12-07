# AimAssist toolbox

Three scripted steps a PA (Iris, Kitt, …) may take — nothing improvised, nothing sent to a model.
`toolbox.py` is the library; two thin doors sit on it: `cli.py` for `hermes cron --no-agent` jobs and
by-hand testing, and `mcp_server.py`, the stdio MCP server the agent itself calls from a chat.

Everything Hermes-side goes through the `hermes` launcher, so the profile's own home, databases and
interpreter are what execute. Standard library only; any `python3` will do. Linux only.

```
packaging/aimassist/
  toolbox.py       create_project, create_session, find_sessions, create_cron_job
  cli.py           one function per call, one JSON object out
  mcp_server.py    the same four as MCP tools, bound to one profile
  templates.json   the installer-filled defaults (agent, location, names, times)
  templates.py     the two scripted steps below; reads templates.json beside it
  week_session.py  cron entry: this week's session
  new_year.py      cron entry: next year's project
```

## Commands

```
python3 cli.py create-project --profile <p> --name "<project>" --folder <dir>
python3 cli.py create-session --profile <p> --title "<title>" --cwd <dir>
python3 cli.py find-sessions  --profile <p> [--title "<title>"] [--project "<name|slug|id>"]
python3 cli.py create-cron-job --profile <p> --name "AimAssist · <job>" --schedule "<cron>" \
        [--script <file under the profile's scripts/>] [--no-agent] [--prompt "<text>"] \
        [--workdir <existing folder>] [--catch-up on|off] [--grace-minutes N] [--paused] [--deliver <target>]
```

### create-project

Writes a Hermes project into the profile's `projects.db` (`hermes project create`), with `--folder`
as its primary folder. The folder is created when it is missing. A project that already carries the
exact name is returned as it stands (`"created": false`) — Hermes itself allows two projects with one
name, so the check is this library's.

```json
{"id": "p_1a2b3c4d", "slug": "weeklies-planned-2026", "name": "Weeklies Planned 2026",
 "primary": "/…/_WeekliesPlanned/iris/2026WEPLA",
 "folders": ["/…/_WeekliesPlanned/iris/2026WEPLA"], "created": true}
```

Both the extension and Hermes Desktop re-read `projects.db`, so no further notice is needed.

**A repeated create with different arguments changes nothing.** The name is the key: a call that
names an existing project returns that project with its stored primary folder and folders exactly as
they are, whatever `--folder` says this time (`"created": false`). To move a project, use
`hermes project set-primary` / `add-folder`; to start over, pick another name.

### create-session

Creates an empty titled session whose row carries `--cwd` as its working folder, so the project that
owns that folder files the session under itself. **No turn is sent.**

```json
{"id": "local-…", "title": "Week 49 actions", "cwd": "/…/2026WEPLA", "created": true,
 "project": "Weeklies Planned 2026", "project_id": "p_1a2b3c4d"}
```

`project` names the project that will file the session, `project_id` keys it — Hermes allows two
projects with one name, so the name alone is not something to key on. When `cwd` is inside **no** project folder
the session is still created, `project` is `null`, and the result carries a `warning` saying it will
show under "Home" (or an automatic repository project) — the moment to call create-project, if the
session should belong to one.

**A repeated create with different arguments changes nothing.** The title is the key: a call that
names an existing session returns that session with its stored `cwd` untouched, whatever `--cwd`
says this time (`"created": false`). The folder of a made session is not corrected here.

Why ACP and not `hermes chat -c "<title>" --create-if-missing`: that CLI route sends
`row_cwd: ""`, so the row's `cwd` stays empty and the session lands in "Home" instead of the project.
ACP's `session/new` sends the folder and no `row_cwd`, and Hermes' row writer then stores that
folder (`persistence/sqlite/authority/_local.py::_row_cwd`). The title is set afterwards with
`hermes sessions rename`, which also marks the title as the user's own, so auto-titling will not
overwrite it.

### find-sessions

Read-only. One filter is required — the whole session list of a used profile is thousands of rows.

* `--title` matches exactly (whitespace collapsed).
* `--project` takes a project name, slug or id and matches every session whose `cwd` is that
  project's folder or inside it.

```json
[{"id": "local-…", "title": "Week 49 actions", "cwd": "/…/2026WEPLA", "source": "acp"}]
```

Newest first. `"result": []` is a real answer: nothing matched.

### create-cron-job

Writes one job into the profile's `cron/jobs.json` (`hermes cron create`), made once by its exact
name: a job that already carries the name comes back untouched with `"created": false`, so the
installer or the agent may call it on every start. Names carry the `AimAssist · ` prefix so the
extension can list all of a PA's jobs later.

```json
{"id": "42f25343fdb4", "name": "AimAssist · week session", "schedule": "5 0 * * 1",
 "script": "aimassist/week_session.py", "no_agent": true, "prompt": null,
 "workdir": "/…/2026WEPLA", "catch_up": true, "grace_minutes": 720,
 "deliver": "origin", "paused": false, "created": true}
```

**Delivery is a decision, not a default.** Without `deliver`, Hermes records `origin` — the chat
that created the job. An MCP tool call or a script has no such chat, so the job runs and its output
goes nowhere; `hermes cron run` then reports the run as failed although the work was done. The
result echoes the recorded target and adds a `warning` when you left the target out — name one when
the output matters.

Two rules come from Hermes, not from here: the `script` must already sit under
`<profile>/scripts/` (it is stored as that relative path), and a `workdir` must exist when it is
given. A `--no-agent` job *is* its script — it runs no model and delivers the script's stdout — so a
prompt is refused with it. `catch_up` asks Hermes to run an occurrence missed while the machine was
off, once, on return; `grace_minutes` is how late that still counts.

## The two templates

`week_session.py` and `new_year.py` are the jobs a PA starts with, and they are the first thing the
installer will create. Both are `--no-agent`: no model runs, and their one-line JSON answer is what
the job delivers.

| Job | Script | Default schedule | Does |
|---|---|---|---|
| week session | `aimassist/week_session.py` | `40 4 * * *` (daily 04:40), catch-up on, 720 min | ensure this ISO year's project, then create `<year> W<week> actions` in its folder |
| new year | `aimassist/new_year.py` | `50 4 * * *` (daily 04:50), catch-up on, 720 min | ensure the year's folder and project (no session) |

Both run **daily** and only create what is missing, so a laptop that was off catches up the next
morning without cron's grace window deciding whether a week got skipped. Both are idempotent through
the toolbox (a project by name, a session by title), so a second run creates nothing and answers
`created: false`. The names default to `2026 Weeklies Planned` and `2026 W50 actions` — the year in
the title is the ISO year, so a session in the last days of December belongs to the week it is in.

**Nothing is filled in for an agent.** `templates.json` ships with placeholders, and a value still
holding `<…>` is refused at run time rather than becoming a folder named `<agent>`:

```json
{"agent": "<agent>", "profile": "<profile>", "location": "<location>",
 "layout": "{location}/AimAssist/{agent}/{year}WEPLA",
 "project_name": "{year} Weeklies Planned", "week_title": "{year} W{week} actions",
 "job_prefix": "AimAssist · ",
 "week_session": {"schedule": "40 4 * * *", "catch_up": true, "grace_minutes": 720},
 "new_year":   {"schedule": "50 4 * * *", "catch_up": true, "grace_minutes": 720}}
```

The installer writes the filled file next to the scripts it copies into
`<profile>/scripts/aimassist/`, then creates the two jobs with `create_cron_job`. Running a step by
hand: `python3 templates.py week-session` (or `new-year`) `[--config <filled file>]`.

## The MCP door (the agent's side)

`mcp_server.py` is a stdio MCP server over the same toolbox: no rules of its own, no MCP package —
the handshake is JSON-RPC on stdin/stdout, standard library only. It is bound to **one** profile by
its own command line, so the tools take no profile argument: a PA cannot reach another agent's
projects or sessions through it.

Registered by hand in that profile's `config.yaml`, under `mcp_servers` (Hermes picks the entry up
when the config changes; a running chat may need a fresh session or `/reload-mcp`):

```yaml
mcp_servers:
  aimassist:
    command: python3
    args:
      - /home/skdj/.hermes/profiles/iris/scripts/aimassist/mcp_server.py
      - --profile
      - iris
    enabled: true
```

Tools (identical names to the library, arguments without `profile`):

| Tool | Arguments | Answers |
|---|---|---|
| `create_project` | `name`, `folder` | the project; `created` false when the name already exists (primary folder left as stored) |
| `create_session` | `title`, `cwd` | the session; `project` or a `warning` when the folder belongs to no project; `created` false when the title exists (cwd left as stored) |
| `find_sessions` | `title` and/or `project` (at least one) | the matching sessions, newest first |
| `create_cron_job` | `name`, `schedule`, and optionally `script`, `no_agent`, `prompt`, `workdir`, `catch_up`, `grace_minutes`, `paused`, `deliver`, `repeat` | the job; `created` false when the name already exists |
| `request_trigger` | `type`, `goal` and the type's fields (`task`+`schedule`, or `reports`+`when`) | the pending request and the approval command; creates nothing |
| `read_trigger` | `job_id` | the approved message, verified against the register, with the window state; a refusal otherwise |
| `reschedule_trigger` | `job_id`, `in` or `at` | one follow-up inside the approved window; `allowed: false` past the deadline |
| `mark_trigger_done` | `job_id`, optional `note` | records that today's goal was met |
| `read_bot_chat` | `limit`, `since_minutes` | the tail of the profile's Bot Chat session |
| `trigger_types` | — | the catalogue: blocks, types, intake rules |

A tool failure comes back as an MCP tool result with `isError: true` and one readable sentence — not
as a protocol error, so the agent can read it and try again. Run it by hand to check a registration:
`printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | python3 mcp_server.py --profile iris`.

## Triggers: the agent asks, the user approves, the code verifies

A cron prompt lives in `<profile>/cron/jobs.json`, and every agent on this host runs as the same OS
user with the cronjob tool — so a stored prompt is text the agent could have written itself. Triggers
do not try to lock that out; they make it detectable, and the agent never acts on text it could have
changed.

The **catalogue** is code and plain data (`triggers.py`): building blocks, and types that combine
them. A new behaviour is a new block or a new combination, never a new code path.

| Block | Entries |
|---|---|
| `REPORTS` (what) | `agenda`, `mail`, `watchlist` — each with a `how` line for the agent; `tasks` is declared **not available** (no task store yet) |
| `DELIVERIES` (how) | `one_way` (write it and send it), `briefing` (ask first, then tell, then talk) |
| `WHENS` (window) | `at`, `once_until_done`, `daily_until_done`, `daily_deadline` (start, deadline, retry_every, fallback); `on_watch` is declared **not available** |
| `TYPES` (combinations) | `reminder` = at + one_way + task; `briefing` = report[] + briefing + a dated window |

Every type requires a `goal` — a success condition, not an instruction. Anything the run should be
*told* ("look ahead in the agenda in case I need to prepare something") goes in the optional
`instruction` field, so the goal stays testable. `catalogue()` — the `trigger_types` tool, or
`cli.py trigger-types` —
returns the blocks, the types, and the **INTAKE** rules: interview one question at a time, derive the
questions from the blocks the type uses, skip what is already clear, say when a block is not
available, repeat the whole request back, and only then call `request_trigger`.

1. **Ask** — `request_trigger` (MCP only). Validated against the catalogue, stored as pending in
   `<app>/aimassist/pending/<request-id>.json`. Nothing runs, nothing is scheduled; the answer gives
   the `request_id` and the exact approval command. The agent has no tool that approves.
2. **Approve** — the user, from a shell, never an agent:

   ```
   cli.py pending                                    # what is waiting
   cli.py approve <request-id> --deliver bot-chat:iris
   ```

   Approval creates the job **paused** with a provisional name, renames it to carry its own job id
   (`AimAssist · trigger <job-id>`), writes the message to
   `<app>/profiles/<uuid>/triggers/<job-id>.json`, records its sha256 in `<app>/aimassist/register.json`
   — a file outside every profile — and only then resumes the job. A failure after creation removes
   the job again and marks the request failed.
3. **Read** — `read_trigger` (MCP) / `cli.py read-trigger` when the job fires. The prompt carries the
   id and nothing else: `Run AimAssist trigger <id>.` The message is returned only if its hash still
   matches the register; a changed or deleted message is **refused**, and the refusal says to report
   it and not act.

The `<uuid>` is the extension's folder id for a profile: `<app>/profiles.json` maps
`agentName` → `sessionProfileId` (`<app>` = `~/.local/share/emperorandfool.tommys-hermes-acp`,
overridable with `AIMASSIST_APP_DIR`). That is the editor's own per-profile folder — the same one
holding `notes/` and the window's session tree — so the message sits beside `notes/` in
`profiles/<uuid>/triggers/`, never inside `notes/` (that folder is mirrored to Obsidian). The file is
readable and writable by the agent like any other file of its profile; that it *can* be edited is
exactly what the outside register is there to catch.

Hashes are taken over canonical JSON (sorted keys, no incidental whitespace), so reformatting the
file still verifies and any content change does not.

A reminder's schedule must be a **one-shot**: a duration (`45m`, `in 45m`) or an ISO timestamp. The
catalogue refuses a cron expression for this type, and approval normalises a bare duration to Hermes'
`in <d>` form. Hermes reads a bare duration as a RECURRING interval even with `repeat: 1`, and a
completed interval job cannot be re-armed (`cron resume` calls it recurring, `cron run` calls it
disabled) — a one-shot can (`cron resume <job-id> --run-now`), which is what a re-fire or a tamper
retest needs.

A cron-triggered agent turn is offered the profile's MCP tools like any other turn — *as the running
gateway knows them*. When the gateway's registered manifest predates a tool, the cron turn does not
have it either; the prompt therefore names the CLI door as well, and both doors call the same
function.

### Windows: retries, the deadline, and the answer

A window with a deadline (`daily_deadline`, `daily_until_done`, `once_until_done`) is approved
together with its retries, so a follow-up needs no new approval:

* `reschedule_trigger(trigger_id, in='20m')` (or `at='HH:MM'` / an ISO stamp) asks the CODE for one
  follow-up run. It is allowed only inside the window and never past its deadline; past it, the
  answer is `allowed: false` with the window's `fallback` (default `one_way`) and the instruction to
  deliver now. The code removes the previous follow-up before creating the next, so a retry loop
  never piles up jobs.
* A `daily_deadline` briefing gets a second daily job at the deadline (`… · deadline`). Its prompt
  says "this is the deadline run": if today's report has not been delivered, it goes out one-way.
* `mark_trigger_done(trigger_id)` records that today's goal was met; `read_trigger` then answers
  `already_done_today: true` and the deadline run says nothing.
* `read_bot_chat(limit=8)` returns the tail of the profile's **Bot Chat** session — where a delivered
  question and the user's reply actually live. A cron run cannot see that session by itself, so a
  follow-up reads it there before asking again.

Where the answer lands, measured on this host (2026-12-07): a `bot-chat:<profile>` delivery writes
into the profile's session titled `Bot Chat` (source `local`; iris's session had 246 messages, 36 of
them the user's) and wakes the bot, which replies in that same session. The trigger's own one-off
session is a different session and ends with the run — so the loop closes only by reading `Bot Chat`,
which is what `read_bot_chat` does.

## Output and exit codes

Every call prints exactly one JSON object:

```json
{"ok": true,  "function": "create-session", "result": …}
{"ok": false, "function": "create-session", "error": "one sentence"}
```

Exit code `0` for a result, `1` for a failure (the error is in the JSON), `2` for a usage error from
argparse (missing `--profile`, `--title`, …). A cron job should check the exit code, not parse prose.

## Trying it (Iris)

```
cd <installed extension>/packaging/aimassist         # or this repo's folder
python3 cli.py create-project --profile iris --name "Weeklies Planned 2027" \
        --folder "$HOME/UBSData03/TheCave/_WeekliesPlanned/iris/2027WEPLA"
python3 cli.py create-session --profile iris --title "Week 1 actions" \
        --cwd "$HOME/UBSData03/TheCave/_WeekliesPlanned/iris/2027WEPLA"
python3 cli.py find-sessions  --profile iris --title "Week 1 actions"
python3 cli.py find-sessions  --profile iris --project "Weeklies Planned 2027"
```

The session appears under that project in Hermes Desktop's sidebar (explicit projects own their
folders' sessions). Delete a test session with `hermes -p iris sessions delete --yes <id>`; a test
project has no CLI delete — remove its two rows from the profile's `projects.db` if you made one.

## Levels

`create-session` starts a Hermes process and speaks ACP to it, so allow a few seconds per call;
the other two read or write one database row. If the profile has no host gateway running, Hermes
starts one; on this machine one gateway already serves every profile.
