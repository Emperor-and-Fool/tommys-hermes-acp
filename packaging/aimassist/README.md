# AimAssist toolbox

Three scripted steps a PA (Iris, Kitt, …) may take — nothing improvised, nothing sent to a model.
`toolbox.py` is the library; two thin doors sit on it: `cli.py` for `hermes cron --no-agent` jobs and
by-hand testing, and `mcp_server.py`, the stdio MCP server the agent itself calls from a chat.

Everything Hermes-side goes through the `hermes` launcher, so the profile's own home, databases and
interpreter are what execute. Standard library only; any `python3` will do. Linux only.

```
packaging/aimassist/
  toolbox.py     create_project, create_session, find_sessions
  cli.py         one function per call, one JSON object out
  mcp_server.py  the same three as MCP tools, bound to one profile
```

## Commands

```
python3 cli.py create-project --profile <p> --name "<project>" --folder <dir>
python3 cli.py create-session --profile <p> --title "<title>" --cwd <dir>
python3 cli.py find-sessions  --profile <p> [--title "<title>"] [--project "<name|slug|id>"]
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
      - /home/skdj/_GitProjects/emperorandfools-repos/tommys-hermes-acp/packaging/aimassist/mcp_server.py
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

A tool failure comes back as an MCP tool result with `isError: true` and one readable sentence — not
as a protocol error, so the agent can read it and try again. Run it by hand to check a registration:
`printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | python3 mcp_server.py --profile iris`.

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
