#!/usr/bin/env python3
"""AimAssist triggers: building blocks, an intake, and messages the code verifies.

Why this exists: a cron prompt lives in `<profile>/cron/jobs.json`, and every agent on this host runs
as the same OS user with the cronjob tool — so a stored prompt is text the agent could have written
itself. Triggers do not try to lock that out. They DETECT it:

* The **catalogue** below is code and plain data: REPORTS (what to include), DELIVERIES (how it is
  handed over), WHENS (which window it lives in) and TYPES (a combination of those blocks). A new
  behaviour is a new block or a new combination — not a new code path.
* An agent **requests** a trigger through its MCP door (`request_trigger`), after interviewing the
  user as the catalogue's INTAKE rules say. The request is validated against the blocks its type
  uses and stored as pending. The agent cannot approve it — approval is not a tool.
* **Only the user approves**, from a shell: `cli.py approve <request-id>`. That writes the message,
  registers its sha256 in a file OUTSIDE every profile, and creates the cron job(s). A job's prompt
  carries the id and nothing else: "Run AimAssist trigger <id>."
* When a job fires the agent calls `read_trigger(<id>)`: the message is handed over only while its
  hash still matches the register. An edited, deleted or unregistered message is refused, and the
  agent is told to report it instead of acting on text it could have changed.
* A window with retries (`daily_deadline`, `daily_until_done`, `once_until_done`) lets the agent ask
  for a **follow-up** with `reschedule_trigger(<id>, in=/at=)`. The code allows that only inside the
  approved window and never past its deadline; a run that is refused delivers one-way instead.
  `mark_trigger_done` records that today's goal was met (so the deadline run stays quiet), and
  `read_bot_chat` lets a follow-up see what the user answered in the profile's Bot Chat.

Standard library only.
"""

import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime, timedelta

import toolbox

# --------------------------------------------------------------------------------------------
# THE CATALOGUE — plain data. Adding behaviour is adding an entry, not a code path.
# --------------------------------------------------------------------------------------------

REPORTS = {
    'agenda': {
        'label': "today's agenda (tomorrow if asked)",
        'available': True,
        'how': ('Read the calendar with the m365 tools this profile has (the m365-calendar skill or '
                'the ms365 MCP server). Name the day and the hours you covered.'),
    },
    'mail': {
        'label': 'unread and important mail',
        'available': True,
        'how': ('Read the mailbox with the m365 tools (m365-mail skill or the ms365 MCP server): '
                'count what is unread, then only what needs an answer or a decision.'),
    },
    'watchlist': {
        'label': 'the watchlist report',
        'available': True,
        'how': ('Run the profile\'s watchlist script (scripts/watchlist_watch.py) and use its lines; '
                'never invent entries.'),
    },
    'tasks': {
        'label': 'open tasks',
        'available': False,
        'why': 'there is no task store yet, so this report cannot be asked for',
    },
}

DELIVERIES = {
    'one_way': {
        'label': 'write it and send it',
        'available': True,
        'interactive': False,
        'how': 'No question and no waiting: compose the report and send it as your answer.',
    },
    'briefing': {
        'label': 'ask, then tell, then stay in the conversation',
        'available': True,
        'interactive': True,
        'how': ('First ask — one short question — whether the user has time for a briefing. Then give '
                'the report in your own words, and be there for their questions.'),
    },
    'desktop_voice': {
        'label': "say hello, open this week's session, write there, hand over the microphone",
        'available': True,
        'interactive': True,
        'how': ('You do it yourself, one tool call after another, aware of each step: speak a short '
                'opening out loud, make sure this week\'s session exists, write your message into it, '
                'then open the Desktop on that session with its microphone. After that the user talks '
                'and you answer in TEXT in that session — nothing is spoken back. The target is the '
                'week session ("<year> W<week> actions"), never Bot Chat.'),
    },
}

# The step list a desktop_voice message carries: tools in the order they are meant to be called.
DESKTOP_VOICE_STEPS = [
    {'step': 1, 'tool': 'speak',
     'do': 'Say your short opening out loud, in your own words — two sentences at most. '
           'This is the only spoken part of the whole trigger.'},
    {'step': 2, 'tool': 'week_session',
     'do': "Make sure this week's session exists ('<year> W<week> actions' in '<year> Weeklies "
           "Planned'); it returns the session id you need next."},
    {'step': 3, 'tool': 'write_to_session',
     'do': 'Put YOUR message into that session — your own words in the transcript, before the '
           'microphone opens, so it is the first thing he sees.'},
    {'step': 4, 'tool': 'open_desktop',
     'do': "Open the Desktop on that session with voice=True: it navigates there (so the session is "
           "re-read and your message shows), then starts the Desktop's own voice conversation."},
    {'step': 5, 'tool': '(nothing)',
     'do': 'Stop and be there. He talks, you answer in TEXT in that session. Say nothing out loud; '
           'if he says "stop" the voice conversation ends.'},
]

WHENS = {
    'at': {
        'label': 'once, at a moment',
        'available': True,
        'fields': {
            'at': {'type': 'string', 'required': True,
                   'description': ("When it fires: a duration measured from approval ('45m', "
                                   "'in 45m') or an ISO timestamp ('2026-12-08T09:00').")},
        },
    },
    'once_until_done': {
        'label': 'once, then keep trying until the goal is met',
        'available': True,
        'fields': {
            'deadline': {'type': 'string', 'required': True,
                         'description': "When the window closes ('2h' from approval, or an ISO timestamp)."},
            'retry_every': {'type': 'string', 'required': False,
                            'description': "How long to wait before a follow-up ('30m'). Default 30m."},
        },
    },
    'daily_until_done': {
        'label': 'every day at a start time, until the goal is met',
        'available': True,
        'fields': {
            'start': {'type': 'string', 'required': True, 'description': "Local time, 'HH:MM'."},
            'deadline': {'type': 'string', 'required': False,
                         'description': "Local time the day's window closes, 'HH:MM' (optional)."},
            'retry_every': {'type': 'string', 'required': False,
                            'description': "How long to wait before a follow-up. Default 30m."},
        },
    },
    'daily_deadline': {
        'label': 'every day at a start time, with a deadline and retries',
        'available': True,
        'fields': {
            'start': {'type': 'string', 'required': True, 'description': "Local time, 'HH:MM'."},
            'deadline': {'type': 'string', 'required': True,
                         'description': "Local time the day's window closes, 'HH:MM'."},
            'retry_every': {'type': 'string', 'required': False,
                            'description': "How long to wait before a follow-up. Default 30m."},
            'fallback': {'type': 'string', 'required': False,
                         'description': ("Delivery used at the deadline if the goal is not met: "
                                         "'one_way' (default).")},
        },
    },
    'on_watch': {
        'label': 'when a watched source changes',
        'available': False,
        'why': 'no watch source is wired to triggers yet',
    },
}

TYPES = {
    'reminder': {
        'label': 'a one-off reminder',
        'goal': True,
        'when': ['at'],
        'delivery': 'one_way',
        'fields': {
            'task': {'type': 'string', 'required': True, 'max_length': 800,
                     'description': "What to do, in the agent's own words."},
            'schedule': {'type': 'string', 'required': True, 'max_length': 120,
                         'description': ("When it fires — ONCE: a duration ('45m', 'in 45m') or an "
                                         "ISO timestamp. A reminder never repeats.")},
        },
    },
    'briefing': {
        'label': 'a report handed over as a conversation',
        'goal': True,
        'when': ['daily_deadline', 'daily_until_done', 'once_until_done'],
        'delivery': 'briefing',
        'fields': {
            'reports': {'type': 'array', 'required': True, 'min_items': 1,
                        'items': ['agenda', 'mail', 'watchlist'],
                        'description': 'Which reports to include, in the order you will give them.'},
            'when': {'type': 'object', 'required': True,
                     'description': ('The window: {"window": "daily_deadline", "start": "08:00", '
                                     '"deadline": "11:00", "retry_every": "60m"} — see WHENS.')},
        },
    },
}

INTAKE = {
    'rules': [
        'Interview the user ONE question at a time; never send a list of questions.',
        'Derive your questions from the blocks this type uses: the goal first, then what to report, '
        'then how it is handed over, then the window. Skip anything the user already said.',
        'State plainly when a block is not available (the catalogue marks it) instead of pretending.',
        'When nothing is left to ask, repeat the WHOLE request back in one short block — type, goal, '
        'reports, delivery, window — and ask for one confirmation.',
        'Only after that confirmation call request_trigger. Its answer gives a request id and the '
        'approval command; the user approves, never you.',
    ],
    'per_block': {
        'reports': 'Ask which reports to include, offering only the available ones.',
        'delivery': ('Ask how the user wants it handed over: written and sent (one_way), or asked '
                     'first and talked through (briefing).'),
        'when': ('Ask when it should run and by when it must be done; a window with a deadline lets '
                 'the run retry and fall back.'),
    },
}


# How each type may be handed over; the type names its default, the requester may pick another.
DELIVERY_CHOICES = {
    'reminder': ('one_way', 'desktop_voice'),
    'briefing': ('briefing', 'desktop_voice', 'one_way'),
}
DELIVERY_DEFAULT = {'reminder': 'one_way', 'briefing': 'briefing'}


class TriggerRefused(toolbox.ToolboxError):
    """A trigger that must not be acted on: the caller reports this, it does not retry."""


# Schedule shapes. Hermes reads a bare '45m' as a RECURRING interval and 'in 45m' as one shot; a
# completed interval job cannot be re-armed, so a one-shot is always written as 'in <d>' or a stamp.
DURATION_RE = re.compile(
    r'^(?:in\s+)?(\d+(?:\.\d+)?)\s*'
    r'(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days)$',
    re.IGNORECASE)
ISO_RE = re.compile(r'^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2})?)?')
HHMM_RE = re.compile(r'^([01]\d|2[0-3]):([0-5]\d)$')
ID_SAFE = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-'
UNIT_MINUTES = {'s': 1 / 60, 'm': 1, 'h': 60, 'd': 1440}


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


def message_path(profile, trigger_id):
    return os.path.join(triggers_dir(profile), '{}.json'.format(trigger_id))


# --------------------------------------------------------------------------------------------
# Small shared helpers
# --------------------------------------------------------------------------------------------

def _local_now():
    return datetime.now().astimezone()


def _now_iso():
    return _local_now().isoformat(timespec='seconds')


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
    _write_json(register_path(), {'schema': 2, 'triggers': triggers})


def _minutes(text, what):
    match = DURATION_RE.match(str(text or '').strip())
    if not match:
        raise toolbox.ToolboxError("{} must be a duration like '30m' or '2h', not {!r}"
                                   .format(what, text))
    unit = match.group(2).lower()[0]
    return int(round(float(match.group(1)) * UNIT_MINUTES[unit]))


def _once_schedule(schedule):
    """A one-shot schedule for Hermes: a duration normalised to 'in <d>', or a timestamp as given."""
    text = str(schedule or '').strip()
    if ISO_RE.match(text):
        return text
    if DURATION_RE.match(text):
        return 'in ' + re.sub(r'^in\s+', '', text, flags=re.IGNORECASE).strip()
    raise toolbox.ToolboxError(
        "a one-shot schedule is a duration like '45m' or a timestamp like '2026-12-08T09:00'; "
        '{!r} is neither'.format(text))


def _hhmm(text, what):
    value = str(text or '').strip()
    if not HHMM_RE.match(value):
        raise toolbox.ToolboxError("{} must be a local time 'HH:MM', not {!r}".format(what, value))
    return value


def _cron_from_hhmm(value):
    hour, minute = value.split(':')
    return '{} {} * * *'.format(int(minute), int(hour))


def _at_hhmm(value, now=None):
    now = now or _local_now()
    hour, minute = (int(part) for part in value.split(':'))
    return now.replace(hour=hour, minute=minute, second=0, microsecond=0)


def catalogue():
    """The whole catalogue as the agent sees it, with the intake rules that go with it."""
    return {
        'types': TYPES,
        'common': {
            'goal': {'required': True,
                     'description': 'What should be true when it has worked — a success condition, '
                                    'not an instruction.'},
            'instruction': {'required': False, 'max_length': 600,
                            'description': ('Free text the run is told, e.g. "look ahead in the agenda '
                                            'in case I need to prepare something". Optional; keep the '
                                            'goal a testable statement.')},
            'deliver': {'required': False,
                        'description': 'Where the answer goes (bot-chat:<profile>, local, …).'},
        },
        'reports': REPORTS,
        'deliveries': DELIVERIES,
        'whens': WHENS,
        'delivery_choices': DELIVERY_CHOICES,
        'delivery_default': DELIVERY_DEFAULT,
        'intake': INTAKE,
        'approval': ('The user approves from a shell: cli.py pending, then cli.py approve '
                     '<request-id>. You cannot approve; request_trigger only stores the request.'),
    }


# --------------------------------------------------------------------------------------------
# 1. The agent asks
# --------------------------------------------------------------------------------------------

def _validate_reminder(fields):
    task = fields.get('task')
    if not isinstance(task, str) or not task.strip():
        raise toolbox.ToolboxError("reminder needs 'task': what to do, in the agent's own words")
    schedule = fields.get('schedule') or fields.get('at')
    if not schedule:
        raise toolbox.ToolboxError("reminder needs 'schedule': when it fires ('45m' or an ISO timestamp)")
    stored = {'task': task.strip(), 'schedule': _once_schedule(schedule)}
    deliver = fields.get('deliver')
    if deliver:
        stored['deliver'] = str(deliver).strip()
    return stored


def _validate_briefing(fields):
    reports = fields.get('reports')
    if not isinstance(reports, list) or not reports:
        raise toolbox.ToolboxError(
            "briefing needs 'reports': a list from {}".format(
                ', '.join(TYPES['briefing']['fields']['reports']['items'])))
    chosen = []
    for item in reports:
        name = str(item).strip()
        if name not in REPORTS:
            raise toolbox.ToolboxError('unknown report {!r}; known: {}'.format(name, ', '.join(REPORTS)))
        if not REPORTS[name].get('available'):
            raise toolbox.ToolboxError('report {!r} is not available: {}'
                                       .format(name, REPORTS[name].get('why')))
        if name not in chosen:
            chosen.append(name)

    when_in = fields.get('when')
    if not isinstance(when_in, dict):
        raise toolbox.ToolboxError("briefing needs 'when': an object with a window from {}"
                                   .format(', '.join(TYPES['briefing']['when'])))
    window = str(when_in.get('window') or '').strip()
    if window not in TYPES['briefing']['when']:
        raise toolbox.ToolboxError('unknown window {!r}; a briefing takes one of: {}'
                                   .format(window, ', '.join(TYPES['briefing']['when'])))

    stored_when = {'window': window, 'retry_every': '{}m'.format(
        _minutes(when_in.get('retry_every') or '30m', "'retry_every'"))}
    if window in ('daily_deadline', 'daily_until_done'):
        stored_when['start'] = _hhmm(when_in.get('start'), "the window's start")
        if when_in.get('deadline') or window == 'daily_deadline':
            stored_when['deadline'] = _hhmm(when_in.get('deadline'), "the window's deadline")
    elif window == 'once_until_done':
        deadline = str(when_in.get('deadline') or '').strip()
        if not deadline:
            raise toolbox.ToolboxError("once_until_done needs 'deadline': '2h' or an ISO timestamp")
        stored_when['deadline'] = deadline
    fallback = str(when_in.get('fallback') or 'one_way').strip()
    if fallback not in DELIVERIES or not DELIVERIES[fallback].get('available'):
        raise toolbox.ToolboxError('unknown fallback delivery {!r}'.format(fallback))
    stored_when['fallback'] = fallback

    stored = {'reports': chosen, 'when': stored_when}
    deliver = fields.get('deliver')
    if deliver:
        stored['deliver'] = str(deliver).strip()
    return stored


def validate_request(trigger_type, fields):
    """The catalogue's verdict on one request: the stored fields, or a refusal that says why."""
    trigger_type = str(trigger_type or '').strip()
    if trigger_type not in TYPES:
        raise toolbox.ToolboxError('unknown trigger type {!r}; known types: {}'
                                   .format(trigger_type, ', '.join(sorted(TYPES))))
    if not isinstance(fields, dict):
        raise toolbox.ToolboxError('fields must be an object')
    goal = fields.get('goal')
    if not isinstance(goal, str) or not goal.strip():
        raise toolbox.ToolboxError("every trigger needs 'goal': what should be true when it has worked")
    stored = {'goal': ' '.join(goal.split())}
    if len(stored['goal']) > 300:
        raise toolbox.ToolboxError("'goal' is {} characters; 300 is the limit".format(len(stored['goal'])))

    # Free text the run should be told, not a success condition: the goal stays testable, this
    # carries "and look ahead in the agenda in case I have to prepare something".
    instruction = fields.get('instruction')
    if instruction is not None:
        if not isinstance(instruction, str):
            raise toolbox.ToolboxError("'instruction' must be text")
        instruction = ' '.join(instruction.split())
        if instruction:
            if len(instruction) > 600:
                raise toolbox.ToolboxError("'instruction' is {} characters; 600 is the limit"
                                           .format(len(instruction)))
            stored['instruction'] = instruction

    delivery = str(fields.get('delivery') or '').strip()
    if delivery:
        choices = DELIVERY_CHOICES.get(trigger_type, ())
        if delivery not in choices:
            raise toolbox.ToolboxError('{} can be delivered as {}; not {!r}'
                                       .format(trigger_type, ', '.join(choices), delivery))
        stored['delivery'] = delivery

    if trigger_type == 'reminder':
        stored.update(_validate_reminder(fields))
        allowed = {'goal', 'instruction', 'task', 'schedule', 'at', 'deliver', 'delivery'}
    else:
        stored.update(_validate_briefing(fields))
        allowed = {'goal', 'instruction', 'reports', 'when', 'deliver', 'delivery'}
    unknown = sorted(set(fields) - allowed)
    if unknown:
        raise toolbox.ToolboxError('{} takes no field {}; its fields are: {}'
                                   .format(trigger_type, ', '.join(repr(name) for name in unknown),
                                           ', '.join(sorted(allowed))))
    return stored


def request_trigger(profile, trigger_type, fields, source='mcp'):
    """Store one validated request as pending; return what the agent must tell its user.

    Nothing is created here beyond a pending file: no cron job, no message, no register entry. The
    approver is the user, from a shell, and the agent has no tool that approves.
    """
    profile = toolbox._text(profile, 'the profile')
    stored = validate_request(trigger_type, fields)
    request_id = uuid.uuid4().hex[:16]
    record = {
        'schema': 2,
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


def _trigger_prompt(trigger_id, profile, kind='main'):
    cli = os.path.join(toolbox.profile_home(profile), 'scripts', 'aimassist', 'cli.py')
    text = (
        'Run AimAssist trigger {trigger_id}. Call the aimassist tool read_trigger with job_id '
        '"{trigger_id}"; if that tool is not offered here, run '
        '`python3 {cli} read-trigger --profile {profile} --job {trigger_id}`. '
        'Do what the verified message says, in your own words. If it refuses, report the refusal and '
        'do nothing else.'
    ).format(trigger_id=trigger_id, profile=profile, cli=cli)
    if kind == 'deadline':
        text += (' This is the DEADLINE run of the window: if today\'s report has not been delivered, '
                 'deliver it now one-way without asking; if it has, say nothing.')
    elif kind == 'followup':
        text += (' This is a follow-up inside the approved window: check the user\'s answer with '
                 'read_bot_chat; if there is one, act on it; if not, either reschedule_trigger again '
                 'inside the window or deliver one-way.')
    return text


def _new_paused_job(profile, name, schedule, prompt, deliver):
    # catch_up ON: a one-shot due while the host is down is otherwise booked "missed" and retired,
    # and the run never happens (proved 2026-12-07: a reminder due 19:46 during a machine move was
    # dropped at the 20:25 boot). With catch-up on, the same one-shot fired 6 minutes late.
    job = toolbox.create_cron_job(profile, name, schedule, prompt=prompt, paused=True,
                                 deliver=deliver, catch_up=True)
    job_id = str(job.get('id') or '').strip()
    if not job_id:
        raise toolbox.ToolboxError('hermes made no job {!r}'.format(name))
    return job_id


def approve(request_id, deliver=None):
    """Turn one pending request into registered message(s) plus cron job(s).

    ORDER MATTERS: jobs are created PAUSED, so nothing can fire before the message and its hash
    exist; then the main job is renamed to carry the trigger id, and everything is resumed. Any
    failure after creation removes the jobs again and marks the request failed.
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
    delivery_block = str(fields.get('delivery') or DELIVERY_DEFAULT[trigger_type])
    deliver = ((str(deliver).strip() if deliver else None) or fields.get('deliver')
               or ('bot-chat:{}'.format(profile) if delivery_block == 'briefing' else None))

    jobs = {}
    created = []
    trigger_id = ''
    message = None
    try:
        if trigger_type == 'reminder':
            jobs['main'] = _new_paused_job(
                profile, 'AimAssist · trigger approving {}'.format(request_id[:8]),
                fields['schedule'], 'awaiting approval', deliver)
            created.append('main job')
            trigger_id = jobs['main']
            window_note = {'window': 'at', 'at': fields['schedule'], 'fallback': 'one_way'}
        else:
            when = fields['when']
            window_note = dict(when)
            if when['window'] in ('daily_deadline', 'daily_until_done'):
                main_schedule = _cron_from_hhmm(when['start'])
            else:  # once_until_done: fire now, then the follow-ups do the work until the deadline
                main_schedule = 'in 1m'
                text = str(when['deadline']).strip()
                if ISO_RE.match(text):
                    deadline_at = datetime.fromisoformat(text)
                    if deadline_at.tzinfo is None:
                        deadline_at = deadline_at.replace(tzinfo=_local_now().tzinfo)
                else:
                    deadline_at = _local_now() + timedelta(minutes=_minutes(text, "'deadline'"))
                window_note['deadline_at'] = deadline_at.isoformat(timespec='seconds')
            jobs['main'] = _new_paused_job(
                profile, 'AimAssist · trigger approving {}'.format(request_id[:8]),
                main_schedule, 'awaiting approval', deliver)
            created.append('main job')
            trigger_id = jobs['main']

        toolbox.hermes(['cron', 'edit', jobs['main'], '--name',
                        'AimAssist · trigger {}'.format(trigger_id),
                        '--prompt', _trigger_prompt(trigger_id, profile)], profile)
        created.append('main renamed')

        if trigger_type == 'briefing' and window_note.get('deadline') and \
                str(window_note.get('window', '')).startswith('daily'):
            jobs['deadline'] = _new_paused_job(
                profile, 'AimAssist · trigger {} · deadline'.format(trigger_id),
                _cron_from_hhmm(window_note['deadline']),
                _trigger_prompt(trigger_id, profile, kind='deadline'), deliver)
            created.append('deadline job')

        message = {
            'schema': 2,
            'trigger_id': trigger_id,
            'request_id': request_id,
            'type': trigger_type,
            'agent': profile,
            'approved_at': _now_iso(),
            'goal': fields['goal'],
            'instruction': fields.get('instruction'),
            'delivery': {'block': delivery_block, 'how': DELIVERIES[delivery_block]['how']},
            'window': window_note,
        }
        if delivery_block == 'desktop_voice':
            message['steps'] = DESKTOP_VOICE_STEPS
        if trigger_type == 'reminder':
            message['fields'] = fields
        else:
            message['reports'] = [{'block': name, 'label': REPORTS[name]['label'],
                                   'how': REPORTS[name]['how']} for name in fields['reports']]
            message['fields'] = fields
            message['followup'] = {
                'tool': 'reschedule_trigger',
                'hint': ("To ask again inside the window, call reschedule_trigger with job_id '{0}' "
                         "and in='{1}'. Past the deadline it refuses and you deliver one-way."
                         .format(trigger_id, window_note.get('retry_every') or '30m')),
                'answer': "read_bot_chat shows what the user answered in this profile's Bot Chat.",
                'done': ('mark_trigger_done records that today\'s goal was met, so the deadline run '
                         'stays quiet.'),
            }
        file_path = message_path(profile, trigger_id)
        _write_json(file_path, message)
        created.append('message written')

        digest = message_hash(message)
        triggers = _register()
        triggers[trigger_id] = {
            'sha256': digest,
            'profile': profile,
            'type': trigger_type,
            'request_id': request_id,
            'approved_at': message['approved_at'],
            'file': file_path,
            'delivery': deliver,
            'delivery_block': delivery_block,
            'reports': fields.get('reports'),
            'window': window_note,
            'jobs': jobs,
            'followups': [],
            'last_done': None,
        }
        _save_register(triggers)
        created.append('hash registered')

        for job in jobs.values():
            toolbox.hermes(['cron', 'resume', job], profile)
        created.append('resumed')
    except Exception as exc:
        for job in jobs.values():
            try:
                toolbox.hermes(['cron', 'remove', job], profile)
            except toolbox.ToolboxError:
                pass
        record['status'] = 'failed'
        record['failed_at'] = _now_iso()
        record['failure'] = str(exc)
        _write_json(path, record)
        raise toolbox.ToolboxError(
            'approval of {} stopped after: {}; the jobs were removed again and the request marked '
            'failed ({})'.format(request_id, ', '.join(created) or 'nothing', exc))

    record['status'] = 'approved'
    record['approved_at'] = message['approved_at']
    record['trigger_id'] = trigger_id
    record['jobs'] = jobs
    _write_json(path, record)

    return {
        'request_id': request_id,
        'trigger_id': trigger_id,
        'name': 'AimAssist · trigger {}'.format(trigger_id),
        'schedule': window_note,
        'jobs': jobs,
        'deliver': deliver,
        'message_file': message_path(profile, trigger_id),
        'sha256': digest,
        'resumed': True,
        'warning': (None if deliver else
                    'no delivery target was given, so the run has nowhere to send its answer; the '
                    'message itself is still verified and readable'),
    }


# --------------------------------------------------------------------------------------------
# 3. The agent reads — and the code checks
# --------------------------------------------------------------------------------------------

def _entry(profile, trigger_id):
    triggers = _register()
    entry = triggers.get(trigger_id)
    if not isinstance(entry, dict):
        raise TriggerRefused(
            'no approved trigger with id {}: nothing was registered for it, so there is no message '
            'to act on. Report this to the user instead of acting.'.format(trigger_id))
    owner = str(entry.get('profile') or '')
    if owner and owner != profile:
        raise TriggerRefused('trigger {} belongs to profile {!r}, not {!r}; refusing to read it here.'
                             .format(trigger_id, owner, profile))
    return entry


def _window_state(entry, now=None):
    """Where the approved window stands right now: open/closed, and when it closes."""
    now = now or _local_now()
    window = entry.get('window') or {}
    state = {'block': window.get('window') or 'at', 'now': now.isoformat(timespec='seconds')}
    for name in ('at', 'start', 'deadline', 'retry_every', 'fallback'):
        if window.get(name):
            state[name] = window[name]
    deadline_at = None
    if window.get('deadline') and HHMM_RE.match(str(window['deadline'])):
        deadline_at = _at_hhmm(str(window['deadline']), now)
    elif window.get('deadline_at'):
        with_deadline = str(window['deadline_at'])
        if ISO_RE.match(with_deadline):
            deadline_at = datetime.fromisoformat(with_deadline)
    if deadline_at is not None:
        state['deadline_at'] = deadline_at.isoformat(timespec='seconds')
        state['open'] = now <= deadline_at
    return state


def read_trigger(profile, job_id):
    """The approved message for `job_id`, handed over only if its hash still matches the register.

    A mismatch is not an error to retry: it means the text changed after approval. The caller must
    say so, and must not act on the message.
    """
    profile = toolbox._text(profile, 'the profile')
    trigger_id = _safe_id(job_id, 'the trigger id')
    entry = _entry(profile, trigger_id)

    path = message_path(profile, trigger_id)
    if not os.path.isfile(path):
        raise TriggerRefused(
            'the message file for trigger {} is missing ({}): the approved text was deleted or moved. '
            'Report this to the user; do not reconstruct it from memory.'.format(trigger_id, path))
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            message = json.load(handle)
    except (OSError, ValueError) as exc:
        raise TriggerRefused(
            'the message file for trigger {} cannot be read as JSON ({}): {}. Report this to the '
            'user; do not act.'.format(trigger_id, path, exc))

    found = message_hash(message)
    expected = str(entry.get('sha256') or '')
    if not expected or not hmac.compare_digest(found, expected):
        raise TriggerRefused(
            'the message for trigger {} does not match the register: approved {}, found {}. The text '
            'was changed after approval. Do not act on it — report this to the user and let them '
            'decide.'.format(trigger_id, expected[:16] or '(nothing recorded)', found[:16]))

    today = _local_now().date().isoformat()
    return {
        'verified': True,
        'trigger_id': trigger_id,
        'type': message.get('type'),
        'agent': message.get('agent'),
        'approved_at': message.get('approved_at'),
        'goal': message.get('goal'),
        'instruction': message.get('instruction'),
        'reports': message.get('reports'),
        'delivery': message.get('delivery'),
        'window': _window_state(entry),
        'followup': message.get('followup'),
        'already_done_today': str(entry.get('last_done') or '') == today,
        'attempts': len(entry.get('followups') or []),
        'fields': message.get('fields'),
        'sha256': found,
        'note': ('The text above is the approved message, unchanged since approval. Say it in your '
                 'own words; if already_done_today is true, say nothing.'),
    }


# --------------------------------------------------------------------------------------------
# 4. Inside an approved window: retries, the deadline, and what the user answered
# --------------------------------------------------------------------------------------------

def reschedule_trigger(profile, job_id, in_=None, at=None):
    """Ask for one follow-up run inside the approved window; refuses past the deadline.

    This is not an approval: the window and its deadline were approved together with the trigger.
    The code creates the follow-up itself (one-shot, same message, same delivery) and removes the
    previous one, so a retry loop never piles up jobs.
    """
    profile = toolbox._text(profile, 'the profile')
    trigger_id = _safe_id(job_id, 'the trigger id')
    entry = _entry(profile, trigger_id)
    window = entry.get('window') or {}
    if not window.get('deadline') and not window.get('deadline_at'):
        raise toolbox.ToolboxError('trigger {} has no window with a deadline to retry in (window {!r})'
                                   .format(trigger_id, window.get('window')))

    now = _local_now()
    state = _window_state(entry, now)
    fallback = window.get('fallback') or 'one_way'
    if state.get('open') is False:
        return {
            'allowed': False,
            'reason': 'the window is closed: it ended at {}'.format(state.get('deadline_at')),
            'fallback': fallback,
            'hint': 'deliver the report now, one-way, without asking',
        }

    if in_ and at:
        raise toolbox.ToolboxError('give either in= (a duration) or at= (a time), not both')
    if in_:
        target = now + timedelta(minutes=_minutes(in_, "'in'"))
    elif at:
        text = str(at).strip()
        if HHMM_RE.match(text):
            target = _at_hhmm(text, now)
        elif ISO_RE.match(text):
            target = datetime.fromisoformat(text)
            if target.tzinfo is None:
                target = target.replace(tzinfo=now.tzinfo)
        else:
            raise toolbox.ToolboxError("'at' must be 'HH:MM' or an ISO timestamp, not {!r}".format(text))
    else:
        target = now + timedelta(minutes=_minutes(window.get('retry_every') or '30m', 'retry_every'))

    deadline = state.get('deadline_at')
    if deadline and target > datetime.fromisoformat(deadline):
        return {
            'allowed': False,
            'reason': 'a run at {} would be past the deadline ({})'.format(
                target.isoformat(timespec='seconds'), deadline),
            'fallback': fallback,
            'hint': 'deliver the report now, one-way, without asking',
        }

    triggers = _register()
    for old in list(entry.get('followups') or []):
        try:
            toolbox.hermes(['cron', 'remove', str(old)], profile)
        except toolbox.ToolboxError:
            pass
    followup = toolbox.create_cron_job(
        profile, 'AimAssist · trigger {} · follow-up'.format(trigger_id),
        target.isoformat(timespec='seconds'),
        prompt=_trigger_prompt(trigger_id, profile, kind='followup'),
        deliver=entry.get('delivery') or None, catch_up=True)
    followup_id = str(followup.get('id') or '')
    if not followup_id:
        raise toolbox.ToolboxError('hermes made no follow-up job for {}'.format(trigger_id))

    entry['followups'] = [followup_id]
    triggers[trigger_id] = entry
    _save_register(triggers)
    return {
        'allowed': True,
        'trigger_id': trigger_id,
        'followup_job': followup_id,
        'at': target.isoformat(timespec='seconds'),
        'deadline_at': deadline,
        'note': 'the follow-up carries the same approved message; nothing new was approved',
    }


def mark_trigger_done(profile, job_id, note=None):
    """Record that today's goal was met, so the deadline run of the same day stays quiet."""
    profile = toolbox._text(profile, 'the profile')
    trigger_id = _safe_id(job_id, 'the trigger id')
    _entry(profile, trigger_id)
    triggers = _register()
    entry = triggers[trigger_id]
    today = _local_now().date().isoformat()
    already = str(entry.get('last_done') or '') == today
    entry['last_done'] = today
    entry['last_done_at'] = _now_iso()
    if note:
        entry['last_done_note'] = str(note)[:300]
    triggers[trigger_id] = entry
    _save_register(triggers)
    return {'trigger_id': trigger_id, 'done_on': today, 'already_marked': already}


def read_bot_chat(profile, limit=8, since_minutes=None):
    """The last messages of this profile's Bot Chat — where a delivered question and its answer live.

    A delivered briefing lands in the session titled 'Bot Chat'; the user's reply is a `user` message
    in that same session. A follow-up run cannot see it by itself, so it reads it here.
    """
    profile = toolbox._text(profile, 'the profile')
    try:
        limit = max(1, min(int(limit or 8), 50))
    except (TypeError, ValueError):
        raise toolbox.ToolboxError('limit must be a whole number')
    db = os.path.join(toolbox.profile_home(profile), 'state.db')
    with sqlite3.connect('file:{}?mode=ro'.format(db.replace('?', '%3F')), uri=True, timeout=10.0) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, title FROM sessions WHERE title = 'Bot Chat' "
            "ORDER BY COALESCE(last_activity_at, started_at) DESC LIMIT 1").fetchone()
        if row is None:
            raise toolbox.ToolboxError(
                "this profile has no 'Bot Chat' session yet: open it once with "
                "`hermes -p {} chat -c \"Bot Chat\"`".format(profile))
        params = [row['id']]
        where = "session_id = ? AND role IN ('user','assistant') AND TRIM(COALESCE(content,'')) != ''"
        if since_minutes:
            where += ' AND timestamp >= ?'
            params.append(time.time() - _minutes(since_minutes, 'since_minutes') * 60)
        rows = conn.execute(
            "SELECT role, content, timestamp FROM messages WHERE {} ORDER BY timestamp DESC, id DESC "
            "LIMIT {}".format(where, limit), params).fetchall()
    messages = [{
        'role': str(item['role']),
        'at': datetime.fromtimestamp(item['timestamp']).astimezone().isoformat(timespec='seconds'),
        'text': ' '.join(str(item['content']).split())[:400],
    } for item in reversed(rows)]
    return {'session': {'id': row['id'], 'title': row['title']}, 'messages': messages,
            'note': 'oldest first; count only what is newer than your own question'}


__all__ = ['REPORTS', 'DELIVERIES', 'WHENS', 'TYPES', 'INTAKE', 'TriggerRefused', 'catalogue',
           'app_dir', 'profile_uuid', 'triggers_dir', 'message_path', 'register_path', 'pending_dir',
           'canonical', 'message_hash', 'validate_request', 'request_trigger', 'pending_requests',
           'approve', 'read_trigger', 'reschedule_trigger', 'mark_trigger_done', 'read_bot_chat']
