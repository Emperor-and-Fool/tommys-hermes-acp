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

SERVER_NAME = 'aimassist'
SERVER_VERSION = '1'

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
