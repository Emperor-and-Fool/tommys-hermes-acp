#!/usr/bin/env python3
"""AimAssist triggers: the agent asks, the user approves, the code verifies.

Why this exists: a cron prompt lives in `<profile>/cron/jobs.json`, and every agent on this host runs
as the same OS user with the cronjob tool. So a stored prompt is text the agent could have written
itself. Triggers do not try to lock that out. They DETECT it:

* The **catalogue** (below) is code: it defines the trigger types and the fields each one needs.
* An agent **requests** a trigger through its MCP door (`request_trigger`). The request is validated
  against the catalogue and stored as pending. The agent cannot approve it — approval is not a tool.
* **Only the user approves**, from a shell: `cli.py approve <request-id>`. That writes the message,
  registers its sha256 in a file OUTSIDE every profile, and creates the cron job. The job's prompt
  carries the id and nothing else: "Run AimAssist trigger <id>."
* When the job fires, the agent calls `read_trigger(job_id)`: the message is handed over only when
  its hash still matches the register. An edited message — or a deleted one — is refused, and the
  agent is told to report it instead of acting on text it could have changed.

Adding a behaviour later is adding an entry to TRIGGER_TYPES, not changing this file's logic.

Standard library only.
"""

import hashlib
import hmac
import json
import os
import re
import time
import uuid

import toolbox

# --------------------------------------------------------------------------------------------
# The catalogue: a trigger type is an entry. `fields` are the request's arguments, verbatim.
# --------------------------------------------------------------------------------------------

TRIGGER_TYPES = {
    'reminder': {
        'description': (
            'A one-off reminder: at the given time the agent is woken with only a trigger id, reads '
            'the approved message, and says it in its own words. Use it to make sure something is '
            'told to the user at a moment the agent itself will not be running.'
        ),
        # What the schedule must be: 'once' means a duration or a timestamp, never a cron
        # expression — a reminder that repeats is a different type, not this one.
        'schedule_kind': 'once',
        'fields': {
            'task': {
                'type': 'string',
                'required': True,
                'max_length': 800,
                'description': 'What to do, in the agent\'s own words.',
            },
            'goal': {
                'type': 'string',
                'required': True,
                'max_length': 300,
                'description': 'What should be true when it has worked — how the run knows it succeeded.',
            },
            'schedule': {
                'type': 'string',
                'required': True,
                'max_length': 120,
                'description': (
                    'When it fires — a reminder fires ONCE: a duration measured from approval '
                    "('45m', 'in 45m', '2h') or an ISO timestamp ('2026-12-08T09:00'). Cron "
                    'expressions are for recurring work, not a reminder.'
                ),
            },
            'deliver': {
                'type': 'string',
                'required': False,
                'max_length': 120,
                'description': (
                    'Where the run\'s answer goes (bot-chat:<profile>, local, …). Omit it if unsure; '
                    'the approving user picks the target.'
                ),
            },
        },
    },
}

# One-shot schedule forms Hermes accepts ('in 30m' is the explicit one-shot-by-duration form; a bare
# duration is a recurring interval, so it is normalised to 'in <duration>' at approval).
DURATION_RE = re.compile(r'^(?:in\s+)?(\d+(?:\.\d+)?)\s*(?:s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days)$', re.IGNORECASE)
ISO_RE = re.compile(r'^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2})?)?')

ID_SAFE = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-'


class TriggerRefused(toolbox.ToolboxError):
    """A trigger that must not be acted on: the caller reports this, it does not retry."""


# --------------------------------------------------------------------------------------------
# Locations. The register and the pending requests live in the extension's app folder, NOT in a
# profile: a profile is the agent's own home, and this check only works if the reference sits
# somewhere the agent's home does not imply.
# --------------------------------------------------------------------------------------------

def app_dir():
    """`~/.local/share/emperorandfool.tommys-hermes-acp` unless AIMASSIST_APP_DIR overrides it."""
    override = os.environ.get('AIMASSIST_APP_DIR', '').strip()
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(
        os.path.expanduser('~'), '.local', 'share', 'emperorandfool.tommys-hermes-acp')


def aimassist_dir():
    return os.path.join(app_dir(), 'aimassist')


def register_path():
    return os.path.join(aimassist_dir(), 'register.json')


def pending_dir():
    return os.path.join(aimassist_dir(), 'pending')


def profiles_registry_path():
    return os.path.join(app_dir(), 'profiles.json')


def profile_uuid(profile):
    """The extension's folder id for a profile name, read from its own `profiles.json`.

    The extension keeps `<app>/profiles.json` with one entry per session profile:
    `{"sessionProfileId": "<uuid>", "agentName": "<profile>"}`. The trigger message must sit in that
    folder (`<app>/profiles/<uuid>/triggers/`) beside `notes/`, so the id is looked up, never guessed.
    """
    path = profiles_registry_path()
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            value = json.load(handle)
    except FileNotFoundError:
        raise toolbox.ToolboxError(
            'no {}: the extension has never run for this OS user, so a trigger has nowhere to live'
            .format(path))
    except (OSError, ValueError) as exc:
        raise toolbox.ToolboxError('cannot read {}: {}'.format(path, exc))

    entries = value.get('profiles') if isinstance(value, dict) else None
    found = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        if str(entry.get('agentName') or '').strip() == profile:
            folder = str(entry.get('sessionProfileId') or '').strip()
            if folder and folder not in found:
                found.append(folder)
    if not found:
        raise toolbox.ToolboxError(
            'profile {!r} has no folder in {} — open the extension with that profile once'
            .format(profile, path))
    if len(found) > 1:
        raise toolbox.ToolboxError(
            'profile {!r} maps to {} folders in {} ({}); refusing to guess which one holds its notes'
            .format(profile, len(found), path, ', '.join(found)))
    return found[0]


def triggers_dir(profile):
    return os.path.join(app_dir(), 'profiles', profile_uuid(profile), 'triggers')


def message_path(profile, job_id):
    return os.path.join(triggers_dir(profile), '{}.json'.format(job_id))


# --------------------------------------------------------------------------------------------
# Small shared helpers
# --------------------------------------------------------------------------------------------

def _now_iso():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def canonical(value):
    """The bytes a hash is taken over: stable key order, no incidental whitespace."""
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')


def message_hash(message):
    return hashlib.sha256(canonical(message)).hexdigest()


def _write_json(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = '{}.tmp-{}'.format(path, os.getpid())
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump(value, handle, indent=2, ensure_ascii=False, sort_keys=True)
        handle.write('\n')
    os.replace(tmp, path)


def _read_json(path, what):
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            return json.load(handle)
    except FileNotFoundError:
        raise toolbox.ToolboxError('no {} at {}'.format(what, path))
    except (OSError, ValueError) as exc:
        raise toolbox.ToolboxError('cannot read the {} at {}: {}'.format(what, path, exc))


def _safe_id(value, what):
    text = str(value or '').strip()
    if not text:
        raise toolbox.ToolboxError('{} must be a non-empty id'.format(what))
    if any(char not in ID_SAFE for char in text):
        raise toolbox.ToolboxError('{} is not an id: {!r}'.format(what, text))
    return text


def _register():
    path = register_path()
    if not os.path.isfile(path):
        return {}
    value = _read_json(path, 'trigger register')
    triggers = value.get('triggers') if isinstance(value, dict) else None
    return triggers if isinstance(triggers, dict) else {}


def _save_register(triggers):
    _write_json(register_path(), {'schema': 1, 'triggers': triggers})


# --------------------------------------------------------------------------------------------
# 1. The agent asks
# --------------------------------------------------------------------------------------------

def validate_request(trigger_type, fields):
    """The catalogue's verdict on one request: the stored fields, or a refusal that says why."""
    trigger_type = str(trigger_type or '').strip()
    if trigger_type not in TRIGGER_TYPES:
        raise toolbox.ToolboxError('unknown trigger type {!r}; known types: {}'
                                   .format(trigger_type, ', '.join(sorted(TRIGGER_TYPES))))
    spec = TRIGGER_TYPES[trigger_type]['fields']
    if not isinstance(fields, dict):
        raise toolbox.ToolboxError('fields must be an object with: {}'.format(', '.join(spec)))

    unknown = sorted(set(fields) - set(spec))
    if unknown:
        raise toolbox.ToolboxError('{} takes no field {}; its fields are: {}'
                                   .format(trigger_type, ', '.join(repr(name) for name in unknown),
                                           ', '.join(spec)))
    stored = {}
    for name, rule in spec.items():
        value = fields.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            if rule.get('required'):
                raise toolbox.ToolboxError('{} needs {!r}: {}'
                                           .format(trigger_type, name, rule.get('description', '')))
            continue
        if not isinstance(value, str):
            raise toolbox.ToolboxError('{!r} must be text'.format(name))
        value = value.strip()
        limit = int(rule.get('max_length') or 0)
        if limit and len(value) > limit:
            raise toolbox.ToolboxError('{!r} is {} characters; {} is the limit'
                                       .format(name, len(value), limit))
        if '\n\n' in value:
            value = '\n'.join(line.rstrip() for line in value.splitlines())
        stored[name] = value
    if TRIGGER_TYPES[trigger_type].get('schedule_kind') == 'once' and stored.get('schedule'):
        stored['schedule'] = _once_schedule(stored['schedule'])
    return stored


def _once_schedule(schedule):
    """A one-shot schedule for Hermes: a duration normalised to 'in <d>', or a timestamp as given.

    Hermes reads a bare '45m' as a RECURRING interval and 'in 45m' as one shot; a completed interval
    job cannot be re-armed (`cron resume` calls it recurring, `cron run` calls it disabled), so a
    reminder must never be created as one. Durations are measured from APPROVAL, not from the
    request: the approving user is the one who says "yes, in 45 minutes".
    """
    text = str(schedule).strip()
    if ISO_RE.match(text):
        return text
    match = DURATION_RE.match(text)
    if not match:
        raise toolbox.ToolboxError(
            'a reminder fires once: give a duration like \'45m\' or a timestamp like '
            '\'2026-12-08T09:00\' — {!r} is a recurring schedule, which is not this type'
            .format(text))
    body = re.sub(r'^in\s+', '', text, flags=re.IGNORECASE).strip()
    return 'in ' + body


def request_trigger(profile, trigger_type, fields, source='mcp'):
    """Store one validated request as pending; return what the agent must tell its user.

    Nothing is created here beyond a pending file: no cron job, no message, no register entry. The
    approver is the user, from a shell, and the agent has no tool that approves.
    """
    profile = toolbox._text(profile, 'the profile')
    stored = validate_request(trigger_type, fields)
    request_id = uuid.uuid4().hex[:16]
    record = {
        'schema': 1,
        'request_id': request_id,
        'profile': profile,
        'type': str(trigger_type).strip(),
        'fields': stored,
        'status': 'pending',
        'requested_at': _now_iso(),
        'requested_via': source,
    }
    path = os.path.join(pending_dir(), '{}.json'.format(request_id))
    _write_json(path, record)
    return {
        'request_id': request_id,
        'status': 'pending',
        'type': record['type'],
        'fields': stored,
        'request_file': path,
        'next': ('Only the user can approve this. Ask them to run: cli.py approve {}'
                 .format(request_id)),
    }


# --------------------------------------------------------------------------------------------
# 2. The user approves (a CLI door only — never on the MCP surface)
# --------------------------------------------------------------------------------------------

def pending_requests(profile=None):
    """Every request still waiting for a user, oldest first."""
    folder = pending_dir()
    if not os.path.isdir(folder):
        return []
    waiting = []
    for name in sorted(os.listdir(folder)):
        if not name.endswith('.json'):
            continue
        try:
            record = _read_json(os.path.join(folder, name), 'pending request')
        except toolbox.ToolboxError:
            continue
        if not isinstance(record, dict) or record.get('status') != 'pending':
            continue
        if profile and record.get('profile') != profile:
            continue
        waiting.append(record)
    waiting.sort(key=lambda item: str(item.get('requested_at') or ''))
    return waiting


def _trigger_prompt(job_id, profile):
    cli = os.path.join(toolbox.profile_home(profile), 'scripts', 'aimassist', 'cli.py')
    return (
        'Run AimAssist trigger {job_id}. Call the aimassist tool read_trigger with job_id '
        '"{job_id}"; if that tool is not offered here, run '
        '`python3 {cli} read-trigger --profile {profile} --job {job_id}`. '
        'Do what the verified message says, in your own words. If it refuses, report the refusal and '
        'do nothing else.'
    ).format(job_id=job_id, profile=profile, cli=cli)


def approve(request_id, deliver=None, approve_command=None):
    """Turn one pending request into a registered message plus a paused-then-resumed cron job.

    ORDER MATTERS: the job is created PAUSED with a provisional name, so nothing can fire before the
    message and its hash exist; then it is renamed to carry its own job id, pointed at that id, and
    resumed. Any failure after creation removes the job again and marks the request failed.
    """
    request_id = _safe_id(request_id, 'the request id')
    path = os.path.join(pending_dir(), '{}.json'.format(request_id))
    record = _read_json(path, 'pending request')
    if not isinstance(record, dict) or record.get('status') != 'pending':
        raise toolbox.ToolboxError('request {} is not pending (status: {})'
                                   .format(request_id, (record or {}).get('status')))
    profile = str(record.get('profile') or '').strip()
    trigger_type = str(record.get('type') or '').strip()
    fields = validate_request(trigger_type, record.get('fields') or {})

    deliver = (str(deliver).strip() if deliver else None) or fields.get('deliver') or None
    schedule = fields['schedule']
    provisional = 'AimAssist · trigger approving {}'.format(request_id[:8])

    job = toolbox.create_cron_job(
        profile, provisional, schedule, prompt='awaiting approval', paused=True, deliver=deliver)
    job_id = str(job.get('id') or '').strip()
    if not job_id:
        raise toolbox.ToolboxError('hermes made a job for {} but reported no id'.format(request_id))

    created = []
    try:
        name = 'AimAssist · trigger {}'.format(job_id)
        toolbox.hermes(['cron', 'edit', job_id, '--name', name,
                        '--prompt', _trigger_prompt(job_id, profile)], profile)
        created.append('renamed')

        message = {
            'schema': 1,
            'job_id': job_id,
            'request_id': request_id,
            'type': trigger_type,
            'agent': profile,
            'approved_at': _now_iso(),
            'fields': fields,
        }
        file_path = message_path(profile, job_id)
        _write_json(file_path, message)
        created.append('message written')

        digest = message_hash(message)
        triggers = _register()
        triggers[job_id] = {
            'sha256': digest,
            'profile': profile,
            'type': trigger_type,
            'request_id': request_id,
            'approved_at': message['approved_at'],
            'file': file_path,
        }
        _save_register(triggers)
        created.append('hash registered')

        toolbox.hermes(['cron', 'resume', job_id], profile)
        created.append('resumed')
    except Exception:
        with_last = ', '.join(created) or 'nothing'
        try:
            toolbox.hermes(['cron', 'remove', job_id], profile)
        except toolbox.ToolboxError:
            pass
        record['status'] = 'failed'
        record['failed_at'] = _now_iso()
        _write_json(path, record)
        raise toolbox.ToolboxError(
            'approval of {} stopped after: {}; the job was removed again and the request marked failed'
            .format(request_id, with_last))

    record['status'] = 'approved'
    record['approved_at'] = message['approved_at']
    record['job_id'] = job_id
    _write_json(path, record)

    return {
        'request_id': request_id,
        'job_id': job_id,
        'name': name,
        'schedule': schedule,
        'deliver': deliver,
        'message_file': file_path,
        'sha256': digest,
        'resumed': True,
        'warning': (None if deliver else
                    'no delivery target was given (request or --deliver), so the run has nowhere to '
                    'send its answer; the message itself is still verified and readable'),
    }


# --------------------------------------------------------------------------------------------
# 3. The agent reads — and the code checks
# --------------------------------------------------------------------------------------------

def read_trigger(profile, job_id):
    """The approved message for `job_id`, handed over only if its hash still matches the register.

    A mismatch is not an error to retry: it means the text changed after approval. The caller must
    say so, and must not act on the message.
    """
    profile = toolbox._text(profile, 'the profile')
    job_id = _safe_id(job_id, 'the trigger id')

    triggers = _register()
    entry = triggers.get(job_id)
    if not isinstance(entry, dict):
        raise TriggerRefused(
            'no approved trigger with id {}: nothing was registered for it, so there is no message '
            'to act on. Report this to the user instead of acting.'.format(job_id))
    registered_profile = str(entry.get('profile') or '')
    if registered_profile and registered_profile != profile:
        raise TriggerRefused(
            'trigger {} belongs to profile {!r}, not {!r}; refusing to read it here.'
            .format(job_id, registered_profile, profile))

    path = message_path(profile, job_id)
    if not os.path.isfile(path):
        raise TriggerRefused(
            'the message file for trigger {} is missing ({}): the approved text was deleted or moved. '
            'Report this to the user; do not reconstruct it from memory.'.format(job_id, path))
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            message = json.load(handle)
    except (OSError, ValueError) as exc:
        raise TriggerRefused(
            'the message file for trigger {} cannot be read as JSON ({}): {}. Report this to the '
            'user; do not act.'.format(job_id, path, exc))

    found = message_hash(message)
    expected = str(entry.get('sha256') or '')
    if not expected or not hmac.compare_digest(found, expected):
        raise TriggerRefused(
            'the message for trigger {} does not match the register: approved {}, found {}. The text '
            'was changed after approval. Do not act on it — report this to the user and let them '
            'decide.'.format(job_id, expected[:16] or '(nothing recorded)', found[:16]))

    return {
        'verified': True,
        'job_id': job_id,
        'type': message.get('type'),
        'agent': message.get('agent'),
        'approved_at': message.get('approved_at'),
        'fields': message.get('fields'),
        'sha256': found,
        'note': 'The text above is the approved message, unchanged since approval. Say it in your own words.',
    }


__all__ = ['TRIGGER_TYPES', 'TriggerRefused', 'app_dir', 'profile_uuid', 'triggers_dir',
           'message_path', 'register_path', 'pending_dir', 'canonical', 'message_hash',
           'validate_request', 'request_trigger', 'pending_requests', 'approve', 'read_trigger']
