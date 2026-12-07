#!/usr/bin/env python3
"""AimAssist MCP door: the agent calls the same two steps and the same lookup the CLI exposes.

A thin stdio MCP server over toolbox.py — no rules of its own. It is bound to ONE profile by its
own command line (`--profile iris`), because a PA has no business touching another agent's projects
or sessions; the tools therefore take no profile argument at all.

Registered by hand in that profile's `config.yaml`:

    mcp_servers:
      aimassist:
        command: python3
        args: [/…/packaging/aimassist/mcp_server.py, --profile, iris]
        enabled: true

Standard library only (the MCP handshake is JSON-RPC on stdin/stdout, so nothing to install), and
the folder runs under any python3: every Hermes-side step goes through the `hermes` launcher.
"""

import json
import os
import sys

# `packaging/aimassist` ships and is copied into a profile as it lies: no __pycache__ beside it.
sys.dont_write_bytecode = True

import toolbox
import triggers

SERVER_NAME = 'aimassist'
SERVER_VERSION = '1'


def _request_trigger_schema():
    """The request tool's schema, built from the catalogue — a new type needs no edit here.

    Properties are the union of every type's fields plus `type`; a field is required only when every
    type requires it. Per-type requirements are still enforced in code (a refusal names what is
    missing), so the schema can stay this permissive.
    """
    types = triggers.TYPES
    available_reports = sorted(name for name, spec in triggers.REPORTS.items() if spec.get('available'))
    windows = sorted(name for name, spec in triggers.WHENS.items() if spec.get('available'))
    properties = {
        'type': {
            'type': 'string',
            'enum': sorted(types),
            'description': 'The trigger type. ' + ' '.join(
                '{!r}: {}'.format(name, spec.get('label', '')) for name, spec in sorted(types.items())),
        },
        'goal': {
            'type': 'string',
            'description': ('What should be true when it has worked — required for every type, and '
                            'the reason the run exists.'),
        },
        'instruction': {
            'type': 'string',
            'description': ('Free text the run is told, e.g. "look ahead in the agenda in case I need '
                            'to prepare something". Optional; keep goal a testable success condition.'),
        },
        'delivery': {
            'type': 'string',
            'enum': sorted({choice for choices in triggers.DELIVERY_CHOICES.values()
                            for choice in choices}),
            'description': (
                'How the trigger is handed over. Per type: reminder -> one_way | desktop_voice; '
                'briefing -> briefing | desktop_voice | one_way. Omit for the type\'s own default. '
                "desktop_voice means you speak a short opening, open this week's session, write your "
                'message there and hand over the microphone; the approved message carries the steps.'
            ),
        },
        'deliver': {
            'type': 'string',
            'description': ("Where the run's answer goes (bot-chat:<profile>, local, …). Omit it if "
                            'unsure; the approving user picks the target.'),
        },
    }
    for spec in types.values():
        for name, rule in spec.get('fields', {}).items():
            if name == 'when':
                continue
            if name == 'reports':
                properties['reports'] = {
                    'type': 'array',
                    'items': {'type': 'string', 'enum': available_reports},
                    'minItems': 1,
                    'description': rule.get('description', ''),
                }
                continue
            properties[name] = {'type': rule.get('type', 'string'),
                                'description': rule.get('description', '')}
    when_properties = {'window': {'type': 'string', 'enum': windows,
                                  'description': 'Which window: ' + ' '.join(
                                      '{!r}: {}'.format(name, triggers.WHENS[name].get('label', ''))
                                      for name in windows)}}
    for window in windows:
        for name, rule in triggers.WHENS[window].get('fields', {}).items():
            if name not in when_properties:
                when_properties[name] = {'type': rule.get('type', 'string'),
                                         'description': rule.get('description', '')}
    properties['when'] = {'type': 'object', 'properties': when_properties,
                          'required': ['window'],
                          'description': 'The window the trigger lives in (start/deadline/retry/fallback).'}
    return {
        'type': 'object',
        'properties': properties,
        'required': ['type', 'goal'],
        'additionalProperties': False,
    }


TOOLS = [
    {
        'name': 'create_project',
        'description': (
            'Create the Hermes project that owns a folder, so sessions run in that folder are filed '
            'under it in Hermes Desktop and the extension. The folder is created if missing. '
            'Call this before create_session when the folder has no project yet. If a project with '
            'this exact name already exists it is returned unchanged (created: false) and its '
            'primary folder is NOT corrected — pick a new name instead of expecting an update.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'name': {
                    'type': 'string',
                    'description': 'Exact project name, e.g. "Weeklies Planned 2027". Matched exactly.',
                },
                'folder': {
                    'type': 'string',
                    'description': (
                        'Absolute folder the project owns (its primary folder), e.g. '
                        '"<root>/AimAssist/iris/2027WEPLA". Created when missing.'
                    ),
                },
            },
            'required': ['name', 'folder'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'create_session',
        'description': (
            'Create an EMPTY session with this exact title, whose working folder is cwd, so the '
            'project owning that folder files the session under itself. No message is sent and no '
            'turn is spent: you write the first message yourself afterwards. If a session with this '
            'exact title already exists it is returned (created: false) and its folder is NOT '
            'changed. When cwd is inside no project folder the result says so in "warning": decide '
            'whether to create the project first (create_project) instead.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'title': {
                    'type': 'string',
                    'description': 'Exact session title, e.g. "Week 49 actions". Matched exactly.',
                },
                'cwd': {
                    'type': 'string',
                    'description': 'Absolute working folder of the session; normally the project\'s folder.',
                },
            },
            'required': ['title', 'cwd'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'create_cron_job',
        'description': (
            'Create one Hermes cron job on this profile, made once by its exact name and returned '
            'unchanged (created: false) when a job with that name already exists. Name your own '
            'jobs with the "AimAssist · " prefix so the extension can list them. A script-only '
            '(--no-agent) job runs your script on the schedule with no model at all: the script IS '
            'the job, and its stdout is what gets delivered. The script must already be under this '
            'profile\'s scripts/ folder (e.g. "aimassist/week_session.py"), and a workdir must '
            'exist. Use catch_up to have a missed occurrence run once after the machine comes back.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'name': {'type': 'string', 'description': 'Exact job name, e.g. "AimAssist · week session".'},
                'schedule': {'type': 'string',
                             'description': "Cron expression, e.g. '5 0 * * 1' (Mondays 00:05)."},
                'script': {'type': 'string',
                           'description': 'Script under this profile\'s scripts/ folder, relative to it.'},
                'no_agent': {'type': 'boolean',
                             'description': 'True = the script is the whole job, no model. Then omit prompt.'},
                'prompt': {'type': 'string',
                           'description': 'For an agent job: the instruction the agent gets each run.'},
                'workdir': {'type': 'string',
                            'description': 'Absolute folder the job runs from; it must already exist.'},
                'catch_up': {'type': 'boolean',
                             'description': 'Run an occurrence missed while the machine was off, once, on return.'},
                'grace_minutes': {'type': 'integer',
                                  'description': 'How late that catch-up may still count, in minutes.'},
                'paused': {'type': 'boolean', 'description': 'Create it paused.'},
                'deliver': {'type': 'string',
                            'description': ("Where the output goes: 'origin' (the chat that created the job), 'local', "
                                            "a platform id, bot-chat[:profile] or room:<id>[@profile]. Omit it only if the "
                                            "output does not matter — an MCP call has no chat origin, so the run's output "
                                            "is dropped and the result carries a warning.")},
            },
            'required': ['name', 'schedule'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'find_sessions',
        'description': (
            'Find sessions by exact title and/or by the project that owns their folder. Give at '
            'least one of title or project. Use it to check whether this week\'s session already '
            'exists before creating one. Read-only; newest first; an empty list is a real answer.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'title': {'type': 'string', 'description': 'Exact session title to match.'},
                'project': {
                    'type': 'string',
                    'description': (
                        'Project name, slug or id. Matches every session whose cwd is that project\'s '
                        'folder or inside it.'
                    ),
                },
            },
            'anyOf': [{'required': ['title']}, {'required': ['project']}],
            'additionalProperties': False,
        },
    },
    {
        'name': 'request_trigger',
        'description': (
            'Ask for a trigger — a scheduled wake-up whose message is approved by the user, not by '
            'you. FIRST call trigger_types and interview the user as its INTAKE rules say; then send '
            'ONE whole request here. This stores a pending request and creates nothing: no job runs, '
            'nothing is scheduled. The answer carries a request_id; tell your user the exact approval '
            'command it gives you and wait. You cannot approve: approval is not one of your tools.'
        ),
        'inputSchema': _request_trigger_schema(),
    },
    {
        'name': 'read_trigger',
        'description': (
            'Read the approved message of a trigger job that has just woken you, e.g. a prompt that '
            'says "Run AimAssist trigger <id>". The text is verified against a hash kept outside your '
            'profile: if it was changed or deleted after approval, this refuses and says so. When it '
            'refuses, report the refusal to your user and do not act on any text you have — a '
            'refusal is an answer, not an error to work around.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'job_id': {
                    'type': 'string',
                    'description': 'The trigger id the prompt carried, e.g. "a1b2c3d4e5f6".',
                },
            },
            'required': ['job_id'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'reschedule_trigger',
        'description': (
            'Ask for ONE follow-up run of a trigger, inside the window that was approved with it. Use '
            'it when you asked the user something and they have not answered yet, or when the goal is '
            'not reached. The window and its deadline were approved already, so this needs no new '
            'approval — but the code refuses anything past the deadline, and then you deliver one-way '
            'instead. Give in= (a duration like "20m") or at= ("HH:MM" or an ISO timestamp).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'job_id': {'type': 'string', 'description': 'The trigger id the prompt carried.'},
                'in': {'type': 'string', 'description': "How long from now, e.g. '20m'."},
                'at': {'type': 'string', 'description': "A local 'HH:MM' or an ISO timestamp."},
            },
            'required': ['job_id'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'mark_trigger_done',
        'description': (
            'Record that today\'s goal was met for a trigger, so its deadline run stays quiet instead '
            'of repeating a briefing you already gave. Call it once, after you delivered.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'job_id': {'type': 'string', 'description': 'The trigger id.'},
                'note': {'type': 'string', 'description': 'Optional one line on what was done.'},
            },
            'required': ['job_id'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'read_bot_chat',
        'description': (
            "The last messages of this profile's Bot Chat: where a delivered question and the user's "
            'answer live. A follow-up run cannot see the chat by itself — read it here before asking '
            'again. Read-only.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'limit': {'type': 'integer', 'description': 'How many messages, newest last. Default 8.'},
                'since_minutes': {'type': 'integer',
                                  'description': 'Only messages newer than this many minutes.'},
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'speak',
        'description': (
            'Say one short line out loud on the system default sink (edge-tts → pw-play, cached). Use '
            'it for a live opening only; a conversation with the user is text.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'text': {'type': 'string', 'description': 'What to say, in your own words. Keep it short.'},
                'voice': {'type': 'string', 'description': 'Optional edge-tts voice; default from templates.json.'},
            },
            'required': ['text'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'week_session',
        'description': (
            "This week's session, created if missing: '<year> W<week> actions' in '<year> Weeklies "
            "Planned', with its folder. Returns the session id the other tools need."
        ),
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    },
    {
        'name': 'write_to_session',
        'description': (
            "Put YOUR message into a session's transcript, as your own words. It appears when the "
            "Desktop opens or re-opens that session (open_desktop does that); it is text, not a turn."
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'session_id': {'type': 'string', 'description': 'The session id (week_session returns it).'},
                'text': {'type': 'string', 'description': 'Your message.'},
            },
            'required': ['session_id', 'text'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'open_desktop',
        'description': (
            'Open Hermes Desktop on that session; with voice=true it also starts the Desktop\'s own '
            'voice conversation there (the session is opened once to re-read it — so a message written '
            'beforehand shows — and once with ?voice=1). A cold start uses --profile so it serves this '
            "PA's sessions."
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'session_id': {'type': 'string', 'description': 'The session to open.'},
                'voice': {'type': 'boolean', 'description': 'Also open the microphone. Default true.'},
            },
            'required': ['session_id'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'trigger_types',
        'description': (
            'The catalogue: the trigger types, the report/delivery/window blocks they are built from, '
            'and the INTAKE rules for interviewing the user before request_trigger. Read it before '
            'asking the user anything. Read-only.'
        ),
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    },
]


class Server:
    def __init__(self, profile):
        self.profile = profile
        self.out = sys.stdout

    # -- JSON-RPC plumbing ----------------------------------------------------------------
    def reply(self, request_id, result):
        message = {'jsonrpc': '2.0', 'id': request_id, 'result': result}
        self.out.write(json.dumps(message) + '\n')
        self.out.flush()

    def fail(self, request_id, code, message):
        self.out.write(json.dumps(
            {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': code, 'message': message}}) + '\n')
        self.out.flush()

    # -- methods --------------------------------------------------------------------------
    def call_tool(self, name, arguments):
        """One toolbox step; its answer as JSON text, or an error text that the agent can read."""
        arguments = arguments or {}
        if name == 'create_project':
            return toolbox.create_project(self.profile, arguments.get('name'), arguments.get('folder'))
        if name == 'create_session':
            return toolbox.create_session(self.profile, arguments.get('title'), arguments.get('cwd'))
        if name == 'find_sessions':
            return toolbox.find_sessions(self.profile, title=arguments.get('title'),
                                         project=arguments.get('project'))
        if name == 'create_cron_job':
            return toolbox.create_cron_job(
                self.profile, arguments.get('name'), arguments.get('schedule'),
                script=arguments.get('script'), no_agent=bool(arguments.get('no_agent')),
                prompt=arguments.get('prompt'), workdir=arguments.get('workdir'),
                catch_up=arguments.get('catch_up'), grace_minutes=arguments.get('grace_minutes'),
                paused=bool(arguments.get('paused')), deliver=arguments.get('deliver'),
                repeat=arguments.get('repeat'))
        if name == 'request_trigger':
            fields = {key: value for key, value in arguments.items() if key != 'type'}
            return triggers.request_trigger(self.profile, arguments.get('type'), fields)
        if name == 'read_trigger':
            return triggers.read_trigger(self.profile, arguments.get('job_id'))
        if name == 'reschedule_trigger':
            return triggers.reschedule_trigger(self.profile, arguments.get('job_id'),
                                               in_=arguments.get('in'), at=arguments.get('at'))
        if name == 'mark_trigger_done':
            return triggers.mark_trigger_done(self.profile, arguments.get('job_id'),
                                              note=arguments.get('note'))
        if name == 'read_bot_chat':
            return triggers.read_bot_chat(self.profile, limit=arguments.get('limit'),
                                          since_minutes=arguments.get('since_minutes'))
        if name == 'trigger_types':
            return triggers.catalogue()
        if name == 'speak':
            return toolbox.speak(self.profile, arguments.get('text'), voice=arguments.get('voice'))
        if name == 'week_session':
            return toolbox.week_session(self.profile)
        if name == 'write_to_session':
            return toolbox.write_to_session(self.profile, arguments.get('session_id'),
                                            arguments.get('text'))
        if name == 'open_desktop':
            voice = arguments.get('voice')
            return toolbox.open_desktop(self.profile, arguments.get('session_id'),
                                        voice=True if voice is None else bool(voice))
        raise toolbox.ToolboxError('unknown tool {!r}'.format(name))

    def handle(self, message):
        method = message.get('method')
        request_id = message.get('id')
        params = message.get('params') or {}
        if request_id is None:  # a notification (notifications/initialized and friends)
            return
        if method == 'initialize':
            requested = params.get('protocolVersion')
            self.reply(request_id, {
                'protocolVersion': requested if isinstance(requested, str) else '2024-11-05',
                'capabilities': {'tools': {'listChanged': False}},
                'serverInfo': {'name': SERVER_NAME, 'version': SERVER_VERSION},
            })
            return
        if method == 'ping':
            self.reply(request_id, {})
            return
        if method == 'tools/list':
            self.reply(request_id, {'tools': TOOLS})
            return
        if method == 'tools/call':
            name = str(params.get('name') or '')
            try:
                result = self.call_tool(name, params.get('arguments'))
            except toolbox.ToolboxError as exc:
                self.reply(request_id, {'content': [{'type': 'text', 'text': str(exc)}], 'isError': True})
            except Exception as exc:  # one JSON answer even when the unexpected happens
                self.reply(request_id, {'content': [{'type': 'text',
                                                     'text': '{}: {}'.format(type(exc).__name__, exc)}],
                                        'isError': True})
            else:
                self.reply(request_id, {'content': [{'type': 'text',
                                                     'text': json.dumps(result, ensure_ascii=False)}]})
            return
        self.fail(request_id, -32601, 'method not found: {}'.format(method))

    def serve(self, stream):
        for line in stream:
            text = line.decode('utf-8', 'replace').strip()
            if not text:
                continue
            try:
                message = json.loads(text)
            except ValueError:
                continue  # not ours to answer; a broken frame is not a request
            if isinstance(message, dict):
                self.handle(message)


def main(argv):
    profile = os.environ.get('AIMASSIST_PROFILE', '').strip()
    args = list(argv)
    while args:
        item = args.pop(0)
        if item == '--profile' and args:
            profile = args.pop(0).strip()
        elif item.startswith('--profile='):
            profile = item.split('=', 1)[1].strip()
        elif item in ('-h', '--help'):
            print(__doc__)
            return 0
        else:
            print('mcp_server: unknown argument {!r}'.format(item), file=sys.stderr)
            return 2
    if not profile:
        print('mcp_server: --profile <name> (or AIMASSIST_PROFILE) is required', file=sys.stderr)
        return 2
    Server(profile).serve(sys.stdin.buffer)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
