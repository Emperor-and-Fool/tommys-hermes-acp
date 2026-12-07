# AimAssist toolbox

Three scripted steps a PA (Iris, Kitt, …) may take — nothing improvised, nothing sent to a model.
`toolbox.py` is the library; `cli.py` is the command-line door used by `hermes cron --no-agent` jobs
and by anyone testing by hand. The agent-facing MCP door (later stage) runs the same toolbox.

Everything Hermes-side goes through the `hermes` launcher, so the profile's own home, databases and
interpreter are what execute. Standard library only; any `python3` will do. Linux only.

```
packaging/aimassist/
  toolbox.py   create_project, create_session, find_sessions
  cli.py       one function per call, one JSON object out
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

### create-session

Creates an empty titled session whose row carries `--cwd` as its working folder, so the project that
owns that folder files the session under itself. **No turn is sent.**

```json
{"id": "local-…", "title": "Week 49 actions", "cwd": "/…/2026WEPLA", "created": true}
```

A session already carrying that exact title is returned untouched (`"created": false`).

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
