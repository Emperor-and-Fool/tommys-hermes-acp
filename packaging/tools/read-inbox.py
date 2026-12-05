#!/usr/bin/env python3
"""Read a party's inbox, and acknowledge what it has handled — with the code that ships.

An inbox is opened by `create-inbox.py` and read here: every envelope addressed to the party,
oldest first, minus the ones it has already receipted. A receipt is the same append-only line the
README describes — `{"receiptFor": <id>, "by": <party>, "at": <epoch ms>}` — so acknowledging writes
one line and changes nothing before it, and every other reader keeps its place.

Three forms, one rule: this script writes receipts and nothing else, and only for a message that is
addressed to this party and not yet acknowledged.

  read-inbox.py <party>                  what is unread, oldest first
  read-inbox.py <party> --ack <id>       append this party's receipt for that message
  read-inbox.py <party> --wait [--timeout S]   block until something is unread

Linux only, standard library only.
"""

import argparse
import json
import os
import platform
import sys
import time

# `packaging/tools` is copied into the installed extension verbatim, so the shared module must not
# leave a __pycache__ beside itself: the folder ships as it lies.
sys.dont_write_bytecode = True

from pane_mail import append_object, mail_paths, read_objects, sanitized

# Seconds between looks: the log is a local file, and a writer appends one line at a time.
POLL_SECONDS = 1.0


def addressed(objects, party):
    """The envelopes written to this party: the same sanitized comparison the panes make."""
    wanted = sanitized(party)
    return [
        obj for obj in objects
        if isinstance(obj.get('id'), str)
        and isinstance(obj.get('toProfile'), str)
        and isinstance(obj.get('body'), str)
        and sanitized(obj['toProfile']) == wanted
    ]


def receipted(objects, party, envelope_id):
    """Whether this party has already acknowledged that message.

    `by` is compared as written: it is the party's own name, not an address, and two names that
    sanitize alike are still two parties.
    """
    return any(
        obj.get('receiptFor') == envelope_id and obj.get('by') == party
        for obj in objects
    )


def unread(party):
    """The envelopes addressed to this party with no receipt of theirs, oldest first."""
    _, log = mail_paths()
    objects = read_objects(log)
    return [obj for obj in addressed(objects, party) if not receipted(objects, party, obj['id'])]


def when(epoch_ms):
    """A timestamp a reader can place: the log stores epoch ms, so give both forms."""
    if not isinstance(epoch_ms, (int, float)):
        return 'unknown'
    stamp = time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(epoch_ms / 1000))
    return '{} ({} ms)'.format(stamp, int(epoch_ms))


def describe(envelope, out):
    """One envelope in the plain form: who wrote it, when, then the body as it arrived."""
    sender = str(envelope.get('forwarderProfile') or '?')
    host = str(envelope.get('forwarderHost') or '')
    role = envelope.get('forwarderRole')
    origin = '{}@{}'.format(sender, host) if host else sender
    if role:
        origin += ' ({})'.format(role)
    out.write('id: {}\nfrom: {}\nwritten: {}\n\n'.format(envelope['id'], origin, when(envelope.get('writtenAt'))))
    out.write(envelope['body'].rstrip('\n') + '\n')


def render(envelopes, as_json):
    """Print the envelopes: plain blocks, or one compact envelope per line."""
    if as_json:
        for envelope in envelopes:
            print(json.dumps(envelope, separators=(',', ':'), ensure_ascii=False))
        return
    for index, envelope in enumerate(envelopes):
        if index:
            print()
        describe(envelope, sys.stdout)


def ack(party, envelope_id):
    """Append this party's receipt, once, for a message that is theirs."""
    directory, log = mail_paths()
    objects = read_objects(log)
    if not any(obj.get('id') == envelope_id for obj in addressed(objects, party)):
        print('read-inbox: {} is not addressed to {}'.format(envelope_id, party), file=sys.stderr)
        return 1
    if receipted(objects, party, envelope_id):
        print('read-inbox: {} is already receipted by {}'.format(envelope_id, party), file=sys.stderr)
        return 1
    os.makedirs(directory, exist_ok=True)
    append_object(log, {'receiptFor': envelope_id, 'by': party, 'at': int(time.time() * 1000)})
    print('receipt appended for {}'.format(envelope_id))
    return 0


def wait(party, timeout, as_json):
    """Block until something is unread, then print it; a timeout is one line and a failure."""
    deadline = None if timeout is None else time.monotonic() + timeout
    seen = None
    while True:
        _, log = mail_paths()
        try:
            size = os.path.getsize(log)
        except OSError:
            size = -1
        # Only re-read when the file moved: a poll that reads a file nobody wrote is a tax on a
        # watcher that may wait for hours.
        if size != seen:
            seen = size
            pending = unread(party)
            if pending:
                render(pending, as_json)
                return 0
        if deadline is not None and time.monotonic() >= deadline:
            print('read-inbox: nothing unread for {} after {:g}s'.format(party, timeout), file=sys.stderr)
            return 1
        time.sleep(POLL_SECONDS)


def main(argv):
    parser = argparse.ArgumentParser(
        prog='read-inbox',
        description="List a party's unread messages, acknowledge one, or wait for the next.",
    )
    parser.add_argument('party', help='the name this party opened its inbox with, e.g. CC')
    parser.add_argument('--ack', metavar='ID', help="append this party's receipt for that envelope")
    parser.add_argument('--wait', action='store_true', help='block until something is unread')
    parser.add_argument('--timeout', type=float, metavar='S', help='with --wait: give up after S seconds')
    parser.add_argument('--json', action='store_true', help='one compact envelope per line')
    args = parser.parse_args(argv)

    if args.ack and (args.wait or args.timeout is not None):
        parser.error('--ack takes nothing to wait for')
    if args.timeout is not None and not args.wait:
        parser.error('--timeout belongs to --wait')

    if platform.system() != 'Linux':
        print('read-inbox: Linux only (the log this reads is the Linux extension\'s)', file=sys.stderr)
        return 1

    if args.ack:
        return ack(args.party, args.ack)
    if args.wait:
        return wait(args.party, args.timeout, args.json)

    pending = unread(args.party)
    if not pending:
        # A JSON reader is told nothing by a sentence, so silence is the empty answer there; the
        # plain form says it, because a person needs to know the run was not a failure.
        if not args.json:
            print('nothing unread for {}'.format(args.party))
        return 0
    render(pending, args.json)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
