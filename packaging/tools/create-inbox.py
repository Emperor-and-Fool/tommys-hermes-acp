#!/usr/bin/env python3
"""Open an inbox for a party outside the editor, and say how it writes into it.

The extension reads one log — `<hermes root>/pane-mail/log.ndjson` — and shows every envelope
addressed to an agent's profile as a card with the same Deliver/Dismiss gate a forwarded draft gets.
A party that is not a pane writes into that same log; this script hands it the address, the rule and
one complete example, so nobody has to guess the shape.

It writes the party's README and nothing else: the log is the extension's to read and the writer's to
append to, and a script that rewrote it would cost every reader its place in it.

Linux only, standard library only.
"""

import argparse
import json
import os
import platform
import re
import socket
import sys
import time
import uuid

MAIL_DIR = 'pane-mail'
LOG_NAME = 'log.ndjson'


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


def sanitized(party):
    """The party's name as a file name: the same rule the envelope's addresses follow."""
    return re.sub(r'[^a-zA-Z0-9._-]+', '_', party) or 'party'


def example_envelope(party, to_profile, host, now):
    return {
        'id': str(uuid.uuid4()),
        'writtenAt': now,
        'forwarderProfile': party,
        'forwarderHost': host,
        'forwarderRole': 'external',
        'toProfile': to_profile,
        'body': 'What the agent should read: your message, in plain text or markdown.',
    }


def main(argv):
    parser = argparse.ArgumentParser(
        prog='create-inbox',
        description='Write the README that lets an outside party leave a message for an agent.',
    )
    parser.add_argument('party', help='the name the card will show, e.g. CC')
    parser.add_argument('--to', dest='to_profile', required=True,
                        help="the agent's profile, as the extension shows it, e.g. dev-vsc")
    args = parser.parse_args(argv)

    if platform.system() != 'Linux':
        print('create-inbox: Linux only (this writes a path for the Linux extension)', file=sys.stderr)
        return 1

    party = args.party.strip()
    to_profile = args.to_profile.strip()
    if not party or not to_profile:
        print('create-inbox: party and --to must not be empty', file=sys.stderr)
        return 1

    mail_dir = os.path.join(hermes_root(), MAIL_DIR)
    log = os.path.join(mail_dir, LOG_NAME)
    now = int(time.time() * 1000)
    example = example_envelope(party, to_profile, socket.gethostname(), now)
    receipt = {'receiptFor': '<the id of the message you handled>', 'by': party, 'at': now}
    readme = {
        'party': party,
        'log': log,
        'toProfile': to_profile,
        'rule': [
            'Append one JSON envelope per line, as compact JSON. Only ever append.',
            'Never rewrite, reorder or truncate the log: other writers append to it too, and a '
            'reader that has not reached your line yet loses its place.',
            'toProfile must be the profile named above; the reader ignores everything addressed '
            'elsewhere.',
            'id must be unique per message (uuid4); writtenAt is epoch milliseconds. A line read '
            'twice is shown once, and that is the id doing its work.',
            'The card cannot dress itself as one of the editor\'s own panes, so forwarderRole stays '
            '"external".',
            'The extension does not authenticate the sender. It shows what the envelope says.',
            'The example below is the shape; exampleLine is that same envelope as the single line '
            'to append.',
            'A reply to you arrives as the same kind of line, with toProfile set to your own party '
            'name; read this log for lines addressed that way, and nothing else is delivered to you.',
            f'After you have handled a message addressed to you, append one receipt line: '
            f'{{"receiptFor": "<the id of the message you handled>", "by": "{party}", "at": '
            f'<epoch ms>}}. A message to you with no receipt from you is unread: check for it '
            'before acting on any line. exampleReceiptLine is that line, compact.',
        ],
        'example': example,
        'exampleLine': json.dumps(example, separators=(',', ':')),
        'exampleReceiptLine': json.dumps(receipt, separators=(',', ':')),
    }

    os.makedirs(mail_dir, exist_ok=True)
    path = os.path.join(mail_dir, 'README-{}.json'.format(sanitized(party)))
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(readme, handle, indent=2, ensure_ascii=False)
        handle.write('\n')
    print(path)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
