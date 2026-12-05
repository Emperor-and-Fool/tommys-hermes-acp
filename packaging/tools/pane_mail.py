#!/usr/bin/env python3
"""What both inbox tools share: where the mail is, how an address is spelled, and how a line is read.

The folder sits beside the Hermes profiles, not inside one — Hermes points `HERMES_HOME` at the
profile folder for the agent it starts — so the root is found structurally, the same way the
extension finds it.

The file is one JSON object per line, appended and never rewritten. Nothing here writes an envelope:
`create-inbox.py` hands a party the shape, `read-inbox.py` reads and receipts.

Standard library only, Linux only, importable from both tools that ship beside it.
"""

import json
import os
import re

MAIL_DIR = 'pane-mail'
LOG_NAME = 'log.ndjson'
README_PREFIX = 'README-'


def hermes_root():
    """The Hermes root, not the profile folder.

    Hermes points `HERMES_HOME` at the profile's own directory for the agent it starts, and the
    mailbox sits beside the profiles rather than inside one. Structural check, the same one the
    extension makes: a home inside a `profiles/` folder is a profile, and its root is the parent.
    """
    home = os.path.expanduser(os.environ.get('HERMES_HOME', '').strip() or '~/.hermes')
    if os.path.basename(os.path.dirname(home)) == 'profiles':
        home = os.path.dirname(os.path.dirname(home))
    return home


def sanitized(name):
    """A name as an address and as a file name: the rule every pane compares in."""
    return re.sub(r'[^a-zA-Z0-9._-]+', '_', name) or 'party'


def mail_paths():
    """The mail folder, and the log inside it."""
    directory = os.path.join(hermes_root(), MAIL_DIR)
    return directory, os.path.join(directory, LOG_NAME)


def read_objects(path):
    """Every line that parses to a JSON object, oldest first; anything else is skipped.

    A broken or half-written line is not an error: the file is append-only and more than one writer
    appends to it, so a reader that stopped at the first tear would stop for good.
    """
    objects = []
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    value = json.loads(text)
                except ValueError:
                    continue
                if isinstance(value, dict):
                    objects.append(value)
    except OSError:
        return objects
    return objects


def append_object(path, value):
    """Append one compact JSON object as one line, and leave every byte before it alone.

    A last line with no newline — a writer that died mid-line — would swallow this one, so a
    newline goes in first when the file does not already end with one.
    """
    line = json.dumps(value, separators=(',', ':'), ensure_ascii=False)
    with open(path, 'a+b') as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() > 0:
            handle.seek(-1, os.SEEK_END)
            if handle.read(1) != b'\n':
                handle.seek(0, os.SEEK_END)
                handle.write(b'\n')
        handle.write((line + '\n').encode('utf-8'))
