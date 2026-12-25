#!/usr/bin/env python3
"""AimAssist toolbox: the three pro-active steps, as code a PA may call and a cron job may run.

A PA (Iris, Kitt, …) needs three things it must never improvise: a Hermes project with a folder,
a named session that really lives in that folder, and a way to find either again. Each function
takes the profile name, so one library serves every PA.

How each one gets where it promises to be:

* **Projects** live in the profile's own `projects.db`. `hermes project create` writes that file
  directly (no gateway, no GUI), and the extension and the Desktop both re-read it, so a project
  made here appears on both sides without further notice.
* **Sessions** live in the profile's `state.db`. The CLI route `chat -c <title> --create-if-missing`
  deliberately leaves the row's `cwd` empty (`gateway_session_store.create_titled_session` sends
  `row_cwd: ""`), and a session with no cwd falls into "Home" instead of the project owning its
  folder. ACP's `session/new` sends the cwd and no `row_cwd`, and
  `persistence/sqlite/authority/_local.py::_row_cwd` stores exactly that cwd on the row — the same
  route the editor's panes use. So: create over ACP, title with `hermes sessions rename` (which also
  marks the title as the user's, so auto-titling will not overwrite it), and send no turn.
* **Finding** is a read-only look in both databases. Nothing here writes a row it did not create.

Standard library only, and Python 3 on the distro is enough: everything Hermes-side runs through
the `hermes` launcher, so Hermes' own interpreter and modules are what execute.
"""

import contextlib
import glob
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse

# The agent's own name in the ACP handshake; it appears in Hermes' log beside the session.
CLIENT_NAME = 'aimassist-toolbox'
CLIENT_VERSION = '1'
# ACP protocol version this client speaks. Hermes answers with its own version and accepts ours.
ACP_PROTOCOL_VERSION = 1
# Creating a session means starting a real Hermes process; a cold start on a loaded machine is slow.
SESSION_TIMEOUT_SECONDS = 120.0
# Anything that only reads or writes a row: seconds are plenty, and a hung call must not hang a job.
COMMAND_TIMEOUT_SECONDS = 60.0


class ToolboxError(Exception):
    """What a caller gets instead of a traceback: one sentence, and what to do about it."""


def hermes_bin():
    """The launcher to call: `HERMES_BIN` wins, then PATH. Everything Hermes-side goes through it."""
    override = os.environ.get('HERMES_BIN', '').strip()
    if override:
        return override
    found = shutil.which('hermes')
    if not found:
        raise ToolboxError('hermes launcher not found on PATH; set HERMES_BIN to it')
    return found


def hermes(args, profile, timeout=COMMAND_TIMEOUT_SECONDS):
    """Run one Hermes command against `profile` and return its output; stderr rides in the error."""
    argv = [hermes_bin(), '-p', profile] + list(args)
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ToolboxError('hermes {} timed out after {:g}s'.format(' '.join(args), timeout))
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or '').strip().splitlines()
        tail = ' / '.join(detail[-3:]) if detail else 'no output'
        raise ToolboxError('hermes {} failed ({}): {}'.format(' '.join(args), done.returncode, tail))
    return done.stdout


def profile_home(profile, _cache={}):
    """The profile's own folder, asked of Hermes rather than guessed.

    `hermes -p <profile> config path` prints the config it would read; its folder is the home every
    database these functions touch lives in. Only cached for the life of one CLI call.
    """
    if profile in _cache:
        return _cache[profile]
    printed = hermes(['config', 'path'], profile).strip()
    if not printed:
        raise ToolboxError('hermes printed no config path for profile {!r}'.format(profile))
    home = os.path.dirname(os.path.abspath(os.path.expanduser(printed)))
    if not os.path.isdir(home):
        raise ToolboxError('profile {!r} has no folder at {}'.format(profile, home))
    _cache[profile] = home
    return home


def _read_only(path):
    """Open an existing database for reading only: a lookup must never create or change a file."""
    if not os.path.isfile(path):
        raise ToolboxError('no database at {} (has that profile ever run?)'.format(path))
    uri = 'file:{}?mode=ro'.format(urllib.parse.quote(path))
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def _norm(path):
    """A folder as it compares: absolute, expanded, no trailing separator."""
    return os.path.normpath(os.path.abspath(os.path.expanduser(str(path).strip())))


def _text(value, what):
    """A caller's string argument, refused when it is missing — `None` must not become a path."""
    if not isinstance(value, str) or not value.strip():
        raise ToolboxError('{} must be a non-empty string'.format(what))
    return value.strip()


def _under(path, folder):
    """Whether `path` is `folder` or inside it — the rule a session's cwd is filed by."""
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def _project_row(conn, wanted):
    """The project named by a name, slug or id; the first match in that order."""
    wanted = str(wanted).strip()
    for column in ('name', 'slug', 'id'):
        row = conn.execute(
            'SELECT id, slug, name, primary_path FROM projects WHERE {} = ?'.format(column), (wanted,)
        ).fetchone()
        if row is not None:
            return row
    return None


def _project_folders(conn, project_id):
    return [row['path'] for row in conn.execute(
        'SELECT path FROM project_folders WHERE project_id = ? ORDER BY is_primary DESC, added_at ASC',
        (project_id,))]


def _project_payload(conn, row, created):
    folders = _project_folders(conn, row['id'])
    return {
        'id': row['id'],
        'slug': row['slug'],
        'name': row['name'],
        'primary': row['primary_path'],
        'folders': folders,
        'created': created,
    }


def create_project(profile, name, folder):
    """A Hermes project called `name` with `folder` as its primary folder.

    The folder is created when it is missing (the CLI accepts a path that does not exist, and a
    project pointing at nothing helps nobody). A project that already carries the name is returned
    as it stands: a second `hermes project create` under the same name is allowed and would leave
    two projects with one name.
    """
    name = ' '.join(_text(name, 'the project name').split())
    folder = _norm(_text(folder, 'the project folder'))
    if not folder or folder == os.sep:
        raise ToolboxError('a project needs a real folder, not {!r}'.format(folder))

    db = os.path.join(profile_home(profile), 'projects.db')
    if os.path.isfile(db):
        with contextlib.closing(_read_only(db)) as conn:
            existing = conn.execute(
                'SELECT id, slug, name, primary_path FROM projects WHERE name = ? AND archived = 0',
                (name,)).fetchone()
            if existing is not None:
                return _project_payload(conn, existing, created=False)

    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as exc:
        raise ToolboxError('cannot create folder {}: {}'.format(folder, exc))

    hermes(['project', 'create', name, folder, '--primary', folder], profile)

    with contextlib.closing(_read_only(db)) as conn:
        row = conn.execute(
            'SELECT id, slug, name, primary_path FROM projects WHERE name = ? AND archived = 0 '
            'ORDER BY created_at DESC LIMIT 1', (name,)).fetchone()
        if row is None:
            raise ToolboxError('hermes project create said it worked but no project named {!r} is in {}'
                               .format(name, db))
        return _project_payload(conn, row, created=True)


def _acp_new_session(profile, cwd):
    """One ACP `session/new` against the profile, and the session id it answers with.

    The handshake is the same one the editor's panes make: initialize, then session/new with the
    folder as `cwd` and no MCP servers. Nothing is prompted, so no turn is spent; the agent's
    process is terminated the moment the new id arrives and the row stays.
    """
    argv = [hermes_bin(), 'acp', '--profile', profile]
    log = tempfile.TemporaryFile(mode='w+b')
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, cwd=cwd)
    stdin, stdout = proc.stdin, proc.stdout
    if stdin is None or stdout is None:  # PIPE above, so never; keeps the typing honest
        proc.kill()
        log.close()
        raise ToolboxError('could not open the ACP pipes')
    deadline = time.monotonic() + SESSION_TIMEOUT_SECONDS
    next_id = [0]

    def send(method, params, answer_id=None):
        if answer_id is None:
            next_id[0] += 1
            answer_id = next_id[0]
        message = {'jsonrpc': '2.0', 'id': answer_id, 'method': method, 'params': params}
        stdin.write((json.dumps(message) + '\n').encode('utf-8'))
        stdin.flush()
        return answer_id

    def wait_for(answer_id):
        while True:
            if time.monotonic() > deadline:
                raise ToolboxError('no answer to {!r} within {:g}s'.format(
                    'ACP request {}'.format(answer_id), SESSION_TIMEOUT_SECONDS))
            line = stdout.readline()
            if not line:
                raise ToolboxError('hermes acp closed its output before answering')
            text = line.decode('utf-8', 'replace').strip()
            if not text:
                continue
            try:
                message = json.loads(text)
            except ValueError:
                continue  # a bare log line on stdout is not part of the protocol
            if message.get('id') == answer_id and ('result' in message or 'error' in message):
                if 'error' in message:
                    error = message['error']
                    detail = error.get('data') or error.get('message') or 'unknown error'
                    raise ToolboxError('hermes acp refused: {}'.format(detail))
                return message['result']
            if 'method' in message and 'id' in message:
                # The agent asking us something mid-handshake (a permission, say): answer empty.
                reply = {'jsonrpc': '2.0', 'id': message['id'], 'result': {}}
                proc.stdin.write((json.dumps(reply) + '\n').encode('utf-8'))
                proc.stdin.flush()

    try:
        init = send('initialize', {
            'protocolVersion': ACP_PROTOCOL_VERSION,
            'clientCapabilities': {},
            'clientInfo': {'name': CLIENT_NAME, 'version': CLIENT_VERSION},
        })
        wait_for(init)
        created = send('session/new', {'cwd': cwd, 'mcpServers': []})
        answer = wait_for(created)
        session_id = answer.get('sessionId')
        if not isinstance(session_id, str) or not session_id:
            raise ToolboxError('session/new answered without a session id: {}'.format(
                json.dumps(answer)[:200]))
        return session_id, None
    except ToolboxError as exc:
        log.seek(0)
        tail = log.read().decode('utf-8', 'replace').strip().splitlines()[-3:]
        return None, '{} ({})'.format(exc, ' / '.join(tail)) if tail else str(exc)
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        log.close()


def _sessions_by_title(profile, title):
    """Every session whose title is exactly `title`, newest first."""
    db = os.path.join(profile_home(profile), 'state.db')
    with contextlib.closing(_read_only(db)) as conn:
        rows = conn.execute(
            "SELECT id, title, cwd FROM sessions WHERE title IS NOT NULL AND TRIM(title) != '' "
            "ORDER BY COALESCE(last_activity_at, started_at) DESC").fetchall()
    wanted = ' '.join(str(title).split())
    return [dict(row) for row in rows if ' '.join(str(row['title']).split()) == wanted]


def _project_owning(profile, path):
    """The project whose folder owns `path`, or None — the same rule the sidebar files by."""
    db = os.path.join(profile_home(profile), 'projects.db')
    if not os.path.isfile(db):
        return None
    wanted = _norm(path)
    with contextlib.closing(_read_only(db)) as conn:
        for row in conn.execute('SELECT id, slug, name FROM projects'):
            folders = [_norm(folder) for folder in _project_folders(conn, row['id']) if folder]
            if any(_under(wanted, folder) for folder in folders):
                return {'id': row['id'], 'slug': row['slug'], 'name': row['name']}
    return None


def _with_project(session, profile):
    """Name the project that will file this session, and warn when none will.

    The session is already made — the caller asked for it — so the warning does not undo anything;
    it says where the session will land, so the agent can still create the missing project and make
    the next one right.
    """
    owner = _project_owning(profile, session.get('cwd') or '')
    session['project'] = owner['name'] if owner else None
    # The id too: names are not unique in Hermes (two projects may share one), so a name alone is
    # not something a caller can key on.
    session['project_id'] = owner['id'] if owner else None
    if owner is None:
        session['warning'] = (
            'cwd is inside no project folder: this session will show under "Home" (or an automatic '
            'repository project) instead of a project of its own. Create the project for that folder '
            'with create_project if the session should belong to one.')
    return session


def create_session(profile, title, cwd):
    """A named session whose working folder is `cwd`, so Hermes files it under the project there.

    The row is created by Hermes over ACP with the folder as its cwd (see the module docstring for
    why the CLI's `--create-if-missing` is not used), then renamed to `title`, which also marks the
    title as the user's own so auto-titling leaves it alone. No message is sent. A session that
    already carries the title is returned untouched.
    """
    title = ' '.join(_text(title, 'the session title').split())
    cwd = _norm(_text(cwd, 'the session folder'))
    if not cwd or cwd == os.sep:
        raise ToolboxError('a session needs a real folder, not {!r}'.format(cwd))

    existing = _sessions_by_title(profile, title)
    if existing:
        found = existing[0]
        found['created'] = False
        return _with_project(found, profile)

    try:
        os.makedirs(cwd, exist_ok=True)
    except OSError as exc:
        raise ToolboxError('cannot create folder {}: {}'.format(cwd, exc))

    session_id, failure = _acp_new_session(profile, cwd)
    if session_id is None:
        raise ToolboxError('could not create session {!r}: {}'.format(title, failure))

    hermes(['sessions', 'rename', session_id, title], profile)
    return _with_project({'id': session_id, 'title': title, 'cwd': cwd, 'created': True}, profile)


def find_sessions(profile, title=None, project=None):
    """Sessions by exact title and/or by the project owning their cwd; newest first.

    One filter is required: the whole list of a used profile is thousands of rows and answers
    nothing. `project` takes a project name, slug or id, and matches a session whose cwd is inside
    any of that project's folders.
    """
    title = ' '.join(_text(title, 'the title').split()) if title is not None else None
    project = _text(project, 'the project') if project is not None else None
    if not title and not project:
        raise ToolboxError('give a title, a project, or both')

    db = os.path.join(profile_home(profile), 'state.db')
    folders = None
    if project:
        projects_db = os.path.join(profile_home(profile), 'projects.db')
        with contextlib.closing(_read_only(projects_db)) as conn:
            row = _project_row(conn, project)
            if row is None:
                raise ToolboxError('no project called {!r} in {}'.format(project, projects_db))
            folders = [_norm(path) for path in _project_folders(conn, row['id']) if path]
        if not folders:
            raise ToolboxError('project {!r} has no folders to match a session against'.format(project))

    with contextlib.closing(_read_only(db)) as conn:
        rows = conn.execute(
            "SELECT id, title, cwd, source FROM sessions WHERE title IS NOT NULL AND TRIM(title) != '' "
            "ORDER BY COALESCE(last_activity_at, started_at) DESC").fetchall()

    found = []
    for row in rows:
        session = dict(row)
        if title and ' '.join(str(session['title']).split()) != title:
            continue
        if folders is not None:
            session_cwd = str(session.get('cwd') or '').strip()
            if not session_cwd:
                continue
            session_cwd = _norm(session_cwd)
            if not any(_under(session_cwd, folder) for folder in folders):
                continue
        found.append(session)
    return found


def _cron_jobs_path(profile):
    """The profile's cron register: the file `hermes cron` writes and the extension reads."""
    return os.path.join(profile_home(profile), 'cron', 'jobs.json')


def _cron_jobs(profile):
    """Every job in that register; a missing file is an empty one, a broken file a refusal."""
    path = _cron_jobs_path(profile)
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            value = json.load(handle)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise ToolboxError('cannot read the cron register {}: {}'.format(path, exc))
    jobs = value.get('jobs') if isinstance(value, dict) else None
    return jobs if isinstance(jobs, list) else []


def _job_named(profile, name):
    wanted = ' '.join(str(name).split())
    for job in _cron_jobs(profile):
        if ' '.join(str(job.get('name') or '').split()) == wanted:
            return job
    return None


def _job_payload(job, created):
    return {
        'id': job.get('id'),
        'name': job.get('name'),
        'schedule': job.get('schedule_display') or job.get('schedule'),
        'script': job.get('script'),
        'no_agent': bool(job.get('no_agent')),
        'prompt': job.get('prompt') or None,
        'workdir': job.get('workdir'),
        'catch_up': job.get('catch_up'),
        'grace_minutes': job.get('grace_minutes'),
        'deliver': job.get('deliver'),
        'paused': str(job.get('state') or '') == 'paused' or job.get('enabled') is False,
        'repeat': (job.get('repeat') or {}).get('times'),
        'created': created,
    }


def _with_delivery_note(payload, requested):
    """Say out loud that Hermes' default delivery target may not exist for this caller.

    Without `--deliver`, `hermes cron create` records "origin" — the chat the creating process ran
    in. A caller that is not in a chat (an MCP tool call, a script) has no such chat: the job runs
    and its output is dropped, and `hermes cron run` reports it as a failure. The job is still made;
    this only stops the silence.
    """
    if requested is None:
        payload['warning'] = (
            'deliver was not given: Hermes recorded "{}", the chat that created the job. A job '
            'created outside a chat (an MCP tool call, a script) may deliver its output nowhere — '
            'name a delivery target if the output matters.'.format(payload.get('deliver') or 'origin'))
    return payload


def create_cron_job(profile, name, schedule, script=None, no_agent=False, prompt=None,
                    workdir=None, catch_up=None, grace_minutes=None, paused=False, deliver=None,
                    repeat=None):
    """A Hermes cron job on this profile, titled `name`, made once.

    Names are the key: a job that already carries this exact name is returned untouched, so an
    installer or an agent may call this every time it starts. Hermes writes the register itself
    (`hermes cron create`), and the extension reads the same file, which is why the name carries a
    recognisable prefix — `AimAssist · …` — that both can list by.

    The job's script must already sit under `<profile>/scripts/` (`hermes cron create` refuses
    anything else) and a `workdir` must exist when it is given. `catch_up` is the on/off answer to
    "run an occurrence missed while the laptop was off"; `grace_minutes` is the window for that.
    """
    name = ' '.join(_text(name, 'the job name').split())
    schedule = _text(schedule, 'the schedule')
    script = _text(script, 'the script') if script is not None else None
    prompt = _text(prompt, 'the prompt') if prompt is not None else None
    if no_agent and not script:
        raise ToolboxError('a --no-agent job IS its script: give one')
    if no_agent and prompt:
        raise ToolboxError('a --no-agent job runs no agent, so a prompt would never be read')
    if workdir is not None:
        workdir = _norm(_text(workdir, 'the work directory'))
        if not os.path.isdir(workdir):
            raise ToolboxError('hermes cron refuses a workdir that does not exist: {}'.format(workdir))
    if repeat is not None:
        try:
            repeat = int(repeat)
        except (TypeError, ValueError):
            raise ToolboxError('repeat must be a whole number of runs')
        if repeat < 1:
            raise ToolboxError('repeat must be at least 1')
    if grace_minutes is not None:
        try:
            grace_minutes = int(grace_minutes)
        except (TypeError, ValueError):
            raise ToolboxError('grace_minutes must be a whole number of minutes')
        if grace_minutes < 0:
            raise ToolboxError('grace_minutes cannot be negative')

    existing = _job_named(profile, name)
    if existing is not None:
        return _with_delivery_note(_job_payload(existing, created=False), deliver)

    argv = ['cron', 'create', schedule]
    if prompt:
        argv.append(prompt)
    argv += ['--name', name]
    if script:
        argv += ['--script', script]
    if no_agent:
        argv.append('--no-agent')
    if workdir:
        argv += ['--workdir', workdir]
    if catch_up is not None:
        argv += ['--catch-up', 'on' if catch_up else 'off']
    if grace_minutes is not None:
        argv += ['--grace-minutes', str(grace_minutes)]
    if paused:
        argv.append('--paused')
    if deliver:
        argv += ['--deliver', _text(deliver, 'the delivery target')]
    if repeat is not None:
        argv += ['--repeat', str(repeat)]

    output = hermes(argv, profile)
    job = _job_named(profile, name)
    if job is None:
        # `hermes cron create` prints its refusal and still exits 0, so absence is the real verdict.
        tail = ' / '.join(line.strip() for line in output.strip().splitlines()[-2:] if line.strip())
        raise ToolboxError('hermes cron create made no job {!r}: {}'.format(name, tail or 'no output'))
    return _with_delivery_note(_job_payload(job, created=True), deliver)


# --------------------------------------------------------------------------------------------
# The PA's own hands: speak, the week session, a message in it, and the Desktop with its mic
# --------------------------------------------------------------------------------------------

SPEAK_VOICE_FALLBACK = 'nl-NL-ColetteNeural'
SPEAK_RETRIES = 3


def _aimassist_config(profile):
    """The filled templates.json beside this module, when the profile has one."""
    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in (os.path.join(here, 'templates.json'),
                      os.path.join(profile_home(profile), 'scripts', 'aimassist', 'templates.json')):
        if os.path.isfile(candidate):
            try:
                with open(candidate, 'r', encoding='utf-8') as handle:
                    value = json.load(handle)
                return value if isinstance(value, dict) else {}
            except (OSError, ValueError):
                return {}
    return {}


def _edge_tts():
    """The edge-tts binary: env override, PATH, or a Hermes environment's venv."""
    override = os.environ.get('AIMASSIST_EDGE_TTS', '').strip()
    if override:
        return override
    found = shutil.which('edge-tts')
    if found:
        return found
    for pattern in (os.path.expanduser('~/.hermes/installs/*/environments/*/venv/bin/edge-tts'),):
        matches = sorted(glob.glob(pattern))
        if matches:
            return matches[-1]
    raise ToolboxError('edge-tts not found (set AIMASSIST_EDGE_TTS to it)')


def speak(profile, text, voice=None):
    """Say one short line out loud on the default sink; cached by voice+text, retried.

    The route the PA's own voice loop proved: edge-tts writes an mp3, pw-play plays it to whatever
    the system default sink is — no device is ever named here. Speech is the ONE spoken thing in a
    desktop_voice trigger: the conversation itself is text.
    """
    text = _text(text, 'the text')
    config = _aimassist_config(profile)
    voice = _text(voice, 'the voice') if voice else (config.get('voice') or SPEAK_VOICE_FALLBACK)
    scratch = os.path.join(profile_home(profile), 'cache', 'scratch')
    os.makedirs(scratch, exist_ok=True)
    digest = hashlib.sha1((voice + text).encode('utf-8')).hexdigest()[:12]
    path = os.path.join(scratch, 'aimassist_speak_{}.mp3'.format(digest))

    if not (os.path.isfile(path) and os.path.getsize(path) > 2000):
        last = ''
        for attempt in range(1, SPEAK_RETRIES + 1):
            done = subprocess.run([_edge_tts(), '--voice', voice, '--text', text,
                                   '--write-media', path], capture_output=True, text=True,
                                  timeout=180)
            if done.returncode == 0 and os.path.isfile(path) and os.path.getsize(path) > 2000:
                break
            last = (done.stderr or done.stdout or '').strip().splitlines()[-1:] or ['no output']
            last = last[0] if isinstance(last, list) else last
            time.sleep(1)
        else:
            raise ToolboxError('edge-tts produced no audio in {} tries ({}); is the network up?'
                               .format(SPEAK_RETRIES, last))

    player = shutil.which('pw-play')
    if not player:
        raise ToolboxError('pw-play not found: no audio route to the default sink')
    played = subprocess.run([player, path], capture_output=True, text=True, timeout=300)
    if played.returncode != 0:
        raise ToolboxError('pw-play failed ({}): {}'.format(
            played.returncode, (played.stderr or '').strip()[:200]))
    return {'ok': True, 'spoke': text[:120], 'voice': voice, 'audio': path}


def week_session(profile, today=None):
    """This week's session, created if missing: "<year> W<week> actions" in "<year> Weeklies Planned"."""
    import datetime as _dt
    day = today or _dt.date.today()
    iso_year, iso_week, _ = day.isocalendar()
    config = _aimassist_config(profile)
    location = config.get('location') or ''
    agent = config.get('agent') or profile
    layout = config.get('layout') or '{location}/AimAssist/{agent}/{year}WEPLA'
    folder = layout.format(location=location, agent=agent, year=iso_year)
    project_name = (config.get('project_name') or '{year} Weeklies Planned').format(year=iso_year)
    title = (config.get('week_title') or '{year} W{week} actions').format(year=iso_year, week=iso_week)
    project = create_project(profile, project_name, folder)
    session = create_session(profile, title, folder)
    return {'year': iso_year, 'week': iso_week, 'folder': folder,
            'project': project, 'session': session}


def write_to_session(profile, session_id, text):
    """Put one message from the PA into a session's transcript, as the assistant's own words.

    The row goes straight into the profile's state.db (the same table the Desktop renders); the
    Desktop shows it when the session is (re-)opened, which is why open_desktop() opens the session
    twice — once to load it, once with the microphone. The gateway's in-memory history learns of it
    only on the next re-read; this is text, not a model turn.
    """
    session_id = _safe_session_id(session_id)
    text = _text(text, 'the text')
    db = os.path.join(profile_home(profile), 'state.db')
    if not os.path.isfile(db):
        raise ToolboxError('no session store at {}'.format(db))
    conn = sqlite3.connect(db, timeout=15.0)
    try:
        row = conn.execute("SELECT id, title FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if row is None:
            raise ToolboxError('no session {} in {}'.format(session_id, db))
        cur = conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, active) "
            "VALUES (?, 'assistant', ?, strftime('%s','now')*1.0, 1)", (session_id, text))
        conn.commit()
        message_id = cur.lastrowid
    finally:
        conn.close()
    return {'ok': True, 'session_id': session_id, 'title': row[1], 'message_id': message_id,
            'note': 'visible when the session is opened or re-opened (open_desktop does that)'}


def _safe_session_id(value):
    text = str(value or '').strip()
    if not text or any(ch not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-'
                       for ch in text):
        raise ToolboxError('{!r} is not a session id'.format(value))
    return text


def desktop_bin(profile=None):
    """The Hermes Desktop binary: env override, then the install's packaged app.

    HERMES_HOME is NOT the install root (under a profile it names the profile folder), so the
    candidates are the home-based install and, when a profile is known, the profile's grandparent +
    ``hermes-agent``.
    """
    override = os.environ.get('AIMASSIST_DESKTOP_BIN', '').strip()
    if override:
        return override
    roots = [os.path.join(os.path.expanduser('~'), '.hermes')]
    if profile:
        with contextlib.suppress(ToolboxError):
            roots.append(os.path.dirname(os.path.dirname(profile_home(profile))))
    candidates = [os.path.join(root, 'hermes-agent', 'apps', 'desktop', 'release', 'linux-unpacked',
                               'Hermes') for root in roots]
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    raise ToolboxError('Hermes Desktop not found (set AIMASSIST_DESKTOP_BIN to it)')


GUI_ENV_KEYS = ('DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'XDG_RUNTIME_DIR',
                'DBUS_SESSION_BUS_ADDRESS', 'XDG_SESSION_TYPE')


def _gui_env():
    """The environment a GUI needs. A cron-run agent has none: no DISPLAY, no bus.

    Harvested from a live GUI process of this user when the calling environment lacks it, because
    XAUTHORITY carries a random file name per session; falls back to the usual per-user paths.
    """
    env = dict(os.environ)
    if env.get('DISPLAY'):
        return env
    uid = os.getuid()
    with contextlib.suppress(OSError):
        for entry in os.listdir('/proc'):
            if not entry.isdigit():
                continue
            try:
                if os.stat('/proc/' + entry).st_uid != uid:
                    continue
                with open('/proc/' + entry + '/environ', 'rb') as handle:
                    raw = handle.read()
            except OSError:
                continue
            pairs = {}
            for item in raw.decode('utf-8', 'replace').split('\x00'):
                if '=' in item:
                    key, value = item.split('=', 1)
                    pairs[key] = value
            if pairs.get('DISPLAY') and (pairs.get('XAUTHORITY') or pairs.get('WAYLAND_DISPLAY')):
                for key in GUI_ENV_KEYS:
                    if pairs.get(key):
                        env[key] = pairs[key]
                return env
    env.setdefault('DISPLAY', ':0')
    env.setdefault('WAYLAND_DISPLAY', 'wayland-0')
    env.setdefault('XDG_RUNTIME_DIR', '/run/user/{}'.format(uid))
    env.setdefault('DBUS_SESSION_BUS_ADDRESS', 'unix:path=/run/user/{}/bus'.format(uid))
    return env


def open_desktop(profile, session_id, voice=True):
    """Open Hermes Desktop on THAT session — and with ``voice``, its microphone too.

    Two launches on purpose: the first (``hermes://open/<id>``) navigates the app to the session,
    which makes it re-read the transcript — that is how a message written with write_to_session
    becomes visible — and the second (``?voice=1``, patch 0004) starts the Desktop's own voice
    conversation on it. A cold start passes ``--profile=<p>`` so the app serves the PA's own
    sessions; the app does not rewrite the user's active profile.
    """
    session_id = _safe_session_id(session_id)
    binary = desktop_bin(profile)
    log = os.path.join(profile_home(profile), 'cache', 'scratch', 'aimassist_desktop.log')
    os.makedirs(os.path.dirname(log), exist_ok=True)
    try:
        log_offset = os.path.getsize(log)
    except OSError:
        log_offset = 0

    def launch(url, cold):
        argv = [binary] + ([f'--profile={profile}'] if cold else []) + [url]
        with open(log, 'a', encoding='utf-8') as handle:
            subprocess.Popen(argv, stdout=handle, stderr=handle, stdin=subprocess.DEVNULL,
                             start_new_session=True, env=_gui_env())

    running = bool(subprocess.run(['pgrep', '-f', 'linux-unpacked/Hermes'],
                                  capture_output=True, text=True).stdout.strip())
    plain = 'hermes://open/{}'.format(session_id)
    launch(plain, cold=not running)
    opened = 'session'
    if voice:
        time.sleep(2.0)
        launch(plain + '?voice=1', cold=False)
        opened = 'session+voice'
    time.sleep(3.0)
    with contextlib.suppress(OSError):
        with open(log, 'r', encoding='utf-8', errors='replace') as handle:
            handle.seek(log_offset)
            tail = handle.read()[-4000:]  # only what THIS call appended
        if 'Missing X server' in tail or 'platform failed to initialize' in tail:
            raise ToolboxError('the Desktop could not start: its environment has no display '
                               '(DISPLAY/XAUTHORITY were not usable). Log: {}'.format(log))
    return {'ok': True, 'session_id': session_id, 'opened': opened,
            'already_running': running, 'binary': binary, 'log': log}


__all__ = ['ToolboxError', 'create_project', 'create_session', 'find_sessions', 'create_cron_job',
           'profile_home', 'speak', 'week_session', 'write_to_session', 'desktop_bin', 'open_desktop']
