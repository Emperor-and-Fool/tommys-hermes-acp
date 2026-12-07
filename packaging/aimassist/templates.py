#!/usr/bin/env python3
"""AimAssist templates: the two scripted steps a PA starts with, driven by one small config file.

* `week_session.py` — for the ISO week the run happens in: make sure this year's project exists and
  create `Week <nr> actions` inside its folder. Monday 00:05, catch-up on.
* `new_year.py` — make sure the year's folder and project exist, for the year the run happens in:
  at the 1 January 00:10 schedule that is the new year. Catch-up on.

Both are cron `--no-agent` scripts: no model runs, and their one-line JSON answer is what the job
delivers. Both are idempotent through toolbox.py (a project by name, a session by title), so a second
run — or a catch-up after a week off — creates nothing and says `created: false`.

Nothing here is filled in twice: the agent, the profile, the root location and the naming patterns
live in `templates.json` beside this file, which the installer writes per agent. Placeholders left in
it (`<agent>`, `<location>`, …) are refused instead of silently becoming a folder called "<agent>".
"""

import datetime
import json
import os
import sys

# The folder ships and is copied into a profile as it lies: no __pycache__ beside it.
sys.dont_write_bytecode = True

import toolbox

CONFIG_NAME = 'templates.json'
# A key that still holds "<something>" was never filled in by the installer.
PLACEHOLDER_MARKS = ('<', '>')
REQUIRED_KEYS = ('agent', 'profile', 'location', 'layout', 'project_name', 'week_title')


def config_path(explicit=None):
    """`templates.json` beside these scripts, unless the caller names one (for trying things out)."""
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), CONFIG_NAME)


def load_config(path):
    """The filled-in template config, or a refusal naming what is still missing."""
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            config = json.load(handle)
    except FileNotFoundError:
        raise toolbox.ToolboxError('no template config at {}'.format(path))
    except (OSError, ValueError) as exc:
        raise toolbox.ToolboxError('cannot read {}: {}'.format(path, exc))
    if not isinstance(config, dict):
        raise toolbox.ToolboxError('{} is not a JSON object'.format(path))
    for key in REQUIRED_KEYS:
        value = config.get(key)
        if not isinstance(value, str) or not value.strip():
            raise toolbox.ToolboxError('{} has no {}'.format(path, key))
        if any(mark in value for mark in PLACEHOLDER_MARKS):
            raise toolbox.ToolboxError(
                '{} still holds the placeholder {!r} for {}; fill it in first'.format(path, value, key))
    return config


def _year_plan(config, year, week=None):
    """Where this year's folder and project go, and what the week session is called."""
    folder = config['layout'].format(location=config['location'], agent=config['agent'], year=year)
    folder = os.path.normpath(os.path.abspath(os.path.expanduser(folder)))
    project = config['project_name'].format(year=year)
    title = None
    if week is not None:
        title = config['week_title'].format(week=week, year=year)
    return folder, project, title


def check_year(config, year, week=None):
    """Ensure the year's project (and its folder) exists; answer what was made or found."""
    folder, project_name, title = _year_plan(config, year, week)
    project = toolbox.create_project(config['profile'], project_name, folder)
    return {'year': year, 'week': week, 'folder': folder, 'project_name': project_name,
            'project': project, 'week_title': title}


def run_week_session(config):
    """This week's session: the year project first, then `Week <nr> actions` in its folder."""
    today = datetime.date.today()
    iso_year, iso_week = today.isocalendar()[0], today.isocalendar()[1]
    plan = check_year(config, iso_year, iso_week)
    session = toolbox.create_session(config['profile'], plan['week_title'], plan['folder'])
    return {'ok': True, 'kind': 'week-session',
            'date': today.isoformat(),
            'year': plan['year'], 'week': plan['week'],
            'folder': plan['folder'],
            'project': plan['project'],
            'session': session}


def run_new_year(config):
    """The year's project and folder, for the year the run happens in.

    The job is scheduled for 1 January 00:10, so "today's year" at that moment is the new year. A
    catch-up run a few days later still names the same year; one delayed past its grace window does
    not run at all.
    """
    year = datetime.date.today().year
    plan = check_year(config, year)
    return {'ok': True, 'kind': 'new-year',
            'date': datetime.date.today().isoformat(),
            'year': plan['year'],
            'folder': plan['folder'],
            'project': plan['project']}


RUNNERS = {'week-session': run_week_session, 'new-year': run_new_year}


def main(argv, kind=None):
    """One JSON object on stdout; a failure is `ok: false` and exit 1, so a cron run can show it."""
    args = list(argv)
    config_file = None
    if kind is None:
        if not args:
            print('usage: templates.py {week-session,new-year} [--config PATH]', file=sys.stderr)
            return 2
        kind = args.pop(0)
    while args:
        item = args.pop(0)
        if item == '--config' and args:
            config_file = args.pop(0)
        elif item.startswith('--config='):
            config_file = item.split('=', 1)[1]
        else:
            print('templates.py: unknown argument {!r}'.format(item), file=sys.stderr)
            return 2
    runner = RUNNERS.get(kind)
    if runner is None:
        print('templates.py: unknown step {!r}'.format(kind), file=sys.stderr)
        return 2
    try:
        result = runner(load_config(config_path(config_file)))
    except toolbox.ToolboxError as exc:
        json.dump({'ok': False, 'kind': kind, 'error': str(exc)}, sys.stdout, ensure_ascii=False)
        sys.stdout.write('\n')
        return 1
    except Exception as exc:
        json.dump({'ok': False, 'kind': kind, 'error': '{}: {}'.format(type(exc).__name__, exc)},
                  sys.stdout, ensure_ascii=False)
        sys.stdout.write('\n')
        return 1
    json.dump(result, sys.stdout, ensure_ascii=False)
    sys.stdout.write('\n')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
