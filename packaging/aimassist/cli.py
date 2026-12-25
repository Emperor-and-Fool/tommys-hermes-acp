#!/usr/bin/env python3
"""AimAssist CLI: the command-line door onto toolbox.py, one JSON object per call.

Cron jobs with `--no-agent` call this; so can a shell. It adds nothing but argument parsing and the
envelope — every step lives in toolbox.py, so the agent-facing MCP door (later) runs the same code.

  cli.py create-project --profile iris --name "Weeklies Planned 2026" --folder <path>
  cli.py create-session --profile iris --title "Week 49 actions" --cwd <path>
  cli.py find-sessions  --profile iris --title "Week 49 actions"
  cli.py find-sessions  --profile iris --project "Weeklies Planned 2026"
  cli.py create-cron-job --profile iris --name "AimAssist · week session" --schedule "5 0 * * 1" \
         --script aimassist/week_session.py --no-agent --catch-up on --grace-minutes 720
  cli.py pending                                     # trigger requests waiting for the user
  cli.py approve <request-id> --deliver bot-chat:iris  # the user only; never an agent
  cli.py read-trigger --profile iris --job <trigger-id>
  cli.py trigger-types [--type briefing]             # the catalogue, blocks and intake rules
  cli.py reschedule  --profile iris --job <id> --in 20m
  cli.py mark-done   --profile iris --job <id> --note "delivered"
  cli.py read-bot-chat --profile iris --limit 6

Answers, on stdout, always one object:

  {"ok": true,  "function": "create-session", "result": {...}}
  {"ok": false, "function": "create-session", "error": "one sentence"}

Exit code 0 for a result, 1 for a failure (the error is in the JSON, not only on stderr), 2 for a
usage error from argparse. Standard library only; runs under any python3 on PATH.
"""

import argparse
import json
import sys

# The folder ships as it lies (and S3 copies it into a profile verbatim), so the import below must
# not leave a __pycache__ beside it.
sys.dont_write_bytecode = True

import toolbox
import triggers


def build_parser():
    parser = argparse.ArgumentParser(
        prog='aimassist-cli',
        description='Create and find the Hermes project and session a PA works in.',
    )
    commands = parser.add_subparsers(dest='function', required=True)

    project = commands.add_parser('create-project', help='a Hermes project with a folder')
    project.add_argument('--profile', required=True, help="the agent's profile, e.g. iris")
    project.add_argument('--name', required=True, help='the project name, e.g. "Weeklies Planned 2026"')
    project.add_argument('--folder', required=True,
                         help='primary folder; created when missing, e.g. <root>/iris/2026WEPLA')

    session = commands.add_parser('create-session', help='a titled session that lives in a folder')
    session.add_argument('--profile', required=True, help="the agent's profile, e.g. iris")
    session.add_argument('--title', required=True, help='the exact title, e.g. "Week 49 actions"')
    session.add_argument('--cwd', required=True,
                         help="the session's folder; a project owning it files the session under itself")

    find = commands.add_parser('find-sessions', help='sessions by exact title and/or project')
    find.add_argument('--profile', required=True, help="the agent's profile, e.g. iris")
    find.add_argument('--title', help='exact title to match')
    find.add_argument('--project', help='project name, slug or id; matches sessions whose cwd is inside it')

    cron = commands.add_parser('create-cron-job', help='a Hermes cron job, made once by name')
    cron.add_argument('--profile', required=True, help="the agent's profile, e.g. iris")
    cron.add_argument('--name', required=True, help='exact job name; "AimAssist · …" marks it as ours')
    cron.add_argument('--schedule', required=True, help="cron expression, e.g. '5 0 * * 1'")
    cron.add_argument('--script', help='script under <profile>/scripts/, e.g. aimassist/week_session.py')
    cron.add_argument('--no-agent', action='store_true', help='the script IS the job (no LLM)')
    cron.add_argument('--prompt', help='prompt for an agent job (never with --no-agent)')
    cron.add_argument('--workdir', help='absolute folder the job runs from; must exist')
    cron.add_argument('--catch-up', choices=['on', 'off'], help='run an occurrence missed while the machine was off')
    cron.add_argument('--grace-minutes', type=int, help='window for that catch-up, in minutes')
    cron.add_argument('--paused', action='store_true', help='create it paused')
    cron.add_argument('--deliver', help='delivery target; omit for Hermes\' default (origin)')

    pending = commands.add_parser('pending', help='trigger requests waiting for the user')
    pending.add_argument('--profile', help='only this profile\'s requests')

    approve = commands.add_parser(
        'approve', help='approve a pending trigger request (the user runs this, never an agent)')
    approve.add_argument('request_id', help='the request id request_trigger answered')
    approve.add_argument('--deliver', help='delivery target for the run\'s answer, e.g. bot-chat:iris')

    read = commands.add_parser('read-trigger', help='the approved message for a trigger job')
    read.add_argument('--profile', required=True, help="the agent's profile, e.g. iris")
    read.add_argument('--job', required=True, help='the trigger id the prompt carried')

    types = commands.add_parser('trigger-types', help='the catalogue: blocks, types and intake rules')
    types.add_argument('--type', help='one type only')

    resched = commands.add_parser('reschedule', help='a follow-up inside an approved window')
    resched.add_argument('--profile', required=True, help="the agent's profile, e.g. iris")
    resched.add_argument('--job', required=True, help='the trigger id')
    resched.add_argument('--in', dest='minutes', help="how long from now, e.g. '20m'")
    resched.add_argument('--at', help="a local 'HH:MM' or an ISO timestamp")

    done = commands.add_parser('mark-done', help="record that today's goal was met")
    done.add_argument('--profile', required=True, help="the agent's profile, e.g. iris")
    done.add_argument('--job', required=True, help='the trigger id')
    done.add_argument('--note', help='one line on what was done')

    say = commands.add_parser('speak', help='say one short line on the default sink')
    say.add_argument('--profile', required=True, help="the agent's profile, e.g. iris")
    say.add_argument('--text', required=True, help='what to say')
    say.add_argument('--voice', help='edge-tts voice; default from templates.json')

    week = commands.add_parser('week-session', help="this week's session, created if missing")
    week.add_argument('--profile', required=True, help="the agent's profile, e.g. iris")

    write = commands.add_parser('write-to-session', help="your message into a session's transcript")
    write.add_argument('--profile', required=True, help="the agent's profile, e.g. iris")
    write.add_argument('--session', required=True, help='the session id')
    write.add_argument('--text', required=True, help='your message')

    openx = commands.add_parser('open-desktop', help='open the Desktop on a session (and its mic)')
    openx.add_argument('--profile', required=True, help="the agent's profile, e.g. iris")
    openx.add_argument('--session', required=True, help='the session id')
    openx.add_argument('--no-voice', action='store_true', help='open the session without the microphone')

    chat = commands.add_parser('read-bot-chat', help="the tail of this profile's Bot Chat")
    chat.add_argument('--profile', required=True, help="the agent's profile, e.g. iris")
    chat.add_argument('--limit', type=int, help='how many messages, default 8')
    chat.add_argument('--since-minutes', type=int, help='only newer than this many minutes')

    return parser


def main(argv):
    args = build_parser().parse_args(argv)
    try:
        if args.function == 'create-project':
            result = toolbox.create_project(args.profile, args.name, args.folder)
        elif args.function == 'create-session':
            result = toolbox.create_session(args.profile, args.title, args.cwd)
        elif args.function == 'create-cron-job':
            result = toolbox.create_cron_job(
                args.profile, args.name, args.schedule, script=args.script,
                no_agent=args.no_agent, prompt=args.prompt, workdir=args.workdir,
                catch_up=None if args.catch_up is None else args.catch_up == 'on',
                grace_minutes=args.grace_minutes, paused=args.paused, deliver=args.deliver)
        elif args.function == 'pending':
            result = triggers.pending_requests(args.profile)
        elif args.function == 'approve':
            result = triggers.approve(args.request_id, deliver=args.deliver)
        elif args.function == 'read-trigger':
            result = triggers.read_trigger(args.profile, args.job)
        elif args.function == 'trigger-types':
            catalogue = triggers.catalogue()
            result = catalogue if args.type is None else {
                'type': catalogue['types'].get(args.type, 'unknown type'),
                'common': catalogue['common'],
                'intake': catalogue['intake'],
                'blocks': {name: catalogue[name] for name in ('reports', 'deliveries', 'whens')}}
        elif args.function == 'reschedule':
            result = triggers.reschedule_trigger(args.profile, args.job, in_=args.minutes, at=args.at)
        elif args.function == 'mark-done':
            result = triggers.mark_trigger_done(args.profile, args.job, note=args.note)
        elif args.function == 'speak':
            result = toolbox.speak(args.profile, args.text, voice=args.voice)
        elif args.function == 'week-session':
            result = toolbox.week_session(args.profile)
        elif args.function == 'write-to-session':
            result = toolbox.write_to_session(args.profile, args.session, args.text)
        elif args.function == 'open-desktop':
            result = toolbox.open_desktop(args.profile, args.session, voice=not args.no_voice)
        elif args.function == 'read-bot-chat':
            result = triggers.read_bot_chat(args.profile, limit=args.limit,
                                            since_minutes=args.since_minutes)
        else:
            result = toolbox.find_sessions(args.profile, title=args.title, project=args.project)
    except toolbox.ToolboxError as exc:
        json.dump({'ok': False, 'function': args.function, 'error': str(exc)}, sys.stdout)
        sys.stdout.write('\n')
        return 1
    except Exception as exc:  # anything unexpected still leaves one JSON object behind
        json.dump({'ok': False, 'function': args.function,
                   'error': '{}: {}'.format(type(exc).__name__, exc)}, sys.stdout)
        sys.stdout.write('\n')
        return 1
    json.dump({'ok': True, 'function': args.function, 'result': result}, sys.stdout)
    sys.stdout.write('\n')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
