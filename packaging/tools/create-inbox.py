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
import socket
import sys
import time
import uuid

# `packaging/tools` is copied into the installed extension verbatim, so the shared module must not
# leave a __pycache__ beside itself: the folder ships as it lies.
sys.dont_write_bytecode = True

from pane_mail import LOG_NAME, MAIL_DIR, README_PREFIX, hermes_root, sanitized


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
    # The reader beside this file: the party runs it where it is installed, so the notice can name
    # it by absolute path without knowing anything about the extension's layout.
    reader = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'read-inbox.py')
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
            f'Read and acknowledge with {reader}: "{reader} <party>" prints what is unread, '
            '--json prints them as one compact envelope per line, --ack <id> appends your receipt '
            'for that one, and --wait [--timeout S] blocks until something is unread. Do not scan '
            'or acknowledge by hand: the receipt that script appends is the one described above.',
        ],
        'example': example,
        'exampleLine': json.dumps(example, separators=(',', ':')),
        'exampleReceiptLine': json.dumps(receipt, separators=(',', ':')),
        'claudeCodeListener': {
            'what': 'A Claude Code session can stay reachable. Its Monitor tool runs a background '
                    'shell command, and every line that command prints becomes a notification in '
                    'that session.',
            'start': [
                'Start one Monitor per inbox. Its command loops: every 5 seconds run '
                f'"{reader} <party> --json".',
                'The reader prints nothing when nothing is unread, and one compact envelope per '
                'line otherwise. For each envelope, print one short line of your own — sender, '
                'id, and the first ~150 characters of the body — but only for an id you have not '
                'printed before. The log is append-only, so the ids already seen are enough to '
                'stop repeats.',
                'Print an error line for output that is neither an envelope nor the "nothing '
                'unread" notice (the plain form prints that notice; --json prints nothing at all '
                'when empty). A reader that breaks silently looks exactly like an empty inbox.',
                'A Monitor expires after at most 30 minutes (timeout_ms 1800000): the session '
                'gets one notice, and starts it again.',
                'A Monitor lives only as long as its session. A new chat has no listener until '
                'that chat starts one.',
            ],
            'oneReply': 'For a single expected reply, one Monitor — or one foreground call — '
                        f'running "{reader} <party> --wait --timeout <S> --json" is enough: it '
                        'prints the message and exits.',
            'acknowledge': 'A listener only notifies. The message stays unread until the session '
                           f'runs "{reader} <party> --ack <id>", so acknowledge as the receipt '
                           'rule above says once you have handled it.',
        },
    }

    os.makedirs(mail_dir, exist_ok=True)
    path = os.path.join(mail_dir, README_PREFIX + sanitized(party) + '.json')
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(readme, handle, indent=2, ensure_ascii=False)
        handle.write('\n')
    print(path)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
