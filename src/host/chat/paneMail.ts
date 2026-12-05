/**
 * The shared-file inbox the two panes trade drafts through.
 *
 * Two extension hosts append to one NDJSON file under the Hermes home; each reads only what is
 * past its own cursor and takes only the envelopes addressed to its profile. Nothing here sends:
 * an envelope becomes text in the recipient's composer, and the recipient decides.
 *
 * Presence is a file per profile, rewritten every few seconds. It answers two questions the
 * extension cannot answer for itself: is the other pane running, and what is it called.
 */
import * as fs from 'fs';
import * as path from 'path';
import * as os from 'os';
import * as crypto from 'crypto';
import type * as vscode from 'vscode';
import { PANE_MAIL_DIR, PANE_MAIL_LOG, PaneMailEnvelope, parseEnvelope, serializeEnvelope } from '../../shared/paneMail';
import type { HistoryRef } from '../../shared/chat';
import { resolveDefaultHermesHome } from '../environment/hermesPaths';

/** A presence file older than this says the other pane is gone, whatever it last wrote. */
const PRESENCE_TTL_MS = 30_000;
const HEARTBEAT_MS = 10_000;

export interface PaneMailHost {
    /** This pane's profile, as the user sees it in the chip. */
    profile(): string;
    /** A draft arrived and is addressed here: put it in the transcript as a peer card. */
    onPeer(envelope: PaneMailEnvelope): void;
    /** Tell the pane whether the other side is live, and what it is called. */
    setOtherPaneLive(live: boolean, profile: string): void;
    /** Long-lived state: the read cursor must survive a reload. */
    state: vscode.Memento;
    log(line: string): void;
}

export function paneMailPaths(hermesHome = resolveDefaultHermesHome()) {
    const dir = path.join(hermesHome, PANE_MAIL_DIR);
    return {
        dir,
        log: path.join(dir, PANE_MAIL_LOG),
        presence: (profile: string) =>
            path.join(dir, `presence-${sanitize(profile)}-${presenceTag(profile)}.json`),
    };
}

/** A profile name is user-chosen; keep it usable as a file name. */
function sanitize(profile: string): string {
    return profile.replace(/[^a-zA-Z0-9._-]+/g, '_');
}

/** A party with an inbox here: the name its card and README show, and the address it answers to. */
export interface MailParty {
    party: string;
    address: string;
}

/**
 * The parties that opened an inbox in this folder: one `README-<party>.json` each.
 *
 * The README is what `packaging/tools/create-inbox.py` writes. Its `party` field is the name the
 * sender chose, and the address is that name sanitized the way every envelope address is — a party
 * reads the log for lines whose `toProfile` is that form. A README that is being written, or is not
 * ours, is not a party yet: it is skipped, and the list is asked again next time.
 */
export function inboxParties(hermesHome = resolveDefaultHermesHome()): MailParty[] {
    const { dir } = paneMailPaths(hermesHome);
    let names: string[];
    try {
        names = fs.readdirSync(dir).filter(name => /^README-.+\.json$/.test(name)).sort();
    } catch {
        return [];
    }
    const parties: MailParty[] = [];
    const seen = new Set<string>();
    for (const name of names) {
        try {
            const value = JSON.parse(fs.readFileSync(path.join(dir, name), 'utf8'));
            const party = typeof value.party === 'string' ? value.party.trim() : '';
            if (!party) {
                continue;
            }
            const address = sanitize(party);
            if (seen.has(address)) {
                continue;
            }
            seen.add(address);
            parties.push({ party, address });
        } catch {
            // Mid-write, or not a README: nothing to offer as a target.
        }
    }
    return parties;
}

/**
 * A short, stable fingerprint of the raw name.
 *
 * Sanitizing is lossy — "Work Laptop" and "Work-Laptop" both become `Work_Laptop` — so the
 * sanitized form alone would let two profiles share one presence file and each think the other
 * pane was itself. The hash goes in the file name only; addressing still uses the sanitized form,
 * which is what envelopes carry.
 */
function presenceTag(profile: string): string {
    return crypto.createHash('sha1').update(profile, 'utf8').digest('hex').slice(0, 8);
}

/** Append-only writer. One `appendFileSync` per envelope keeps lines whole across processes. */
export class PaneMailOutbox {
    constructor(private readonly _host: PaneMailHost) {}

    send(envelope: PaneMailEnvelope): boolean {
        const paths = paneMailPaths();
        try {
            fs.mkdirSync(paths.dir, { recursive: true });
            fs.appendFileSync(paths.log, serializeEnvelope(envelope), 'utf8');
            this._host.log(`Forwarded to ${envelope.toProfile} (${envelope.id})`);
            return true;
        } catch (err) {
            this._host.log(`Forward failed: ${err instanceof Error ? err.message : String(err)}`);
            return false;
        }
    }
}

/** Heartbeat per profile; also the only way a pane learns the other side's name. */
export class PaneMailPresence {
    private _timer?: NodeJS.Timeout;
    private _lastLive = false;
    private _lastProfile = '';

    /** `paths` is injectable so a test's heartbeats land in its own directory, not the user's. */
    constructor(private readonly _host: PaneMailHost, private readonly _paths = paneMailPaths()) {}

    start(): void {
        this.beat();
        this._timer = setInterval(() => this.beat(), HEARTBEAT_MS);
    }

    beat(): void {
        const paths = this._paths;
        const profile = this._host.profile();
        if (!profile) {
            return;
        }
        try {
            fs.mkdirSync(paths.dir, { recursive: true });
            fs.writeFileSync(
                paths.presence(profile),
                JSON.stringify({ liveAt: Date.now(), host: os.hostname(), profile }),
            );
        } catch (err) {
            this._host.log(`Presence write failed: ${err instanceof Error ? err.message : String(err)}`);
        }
        this.refresh();
    }

    /**
     * The newest other profile that has written recently.
     *
     * `address` is the sanitized name the envelopes are keyed by; `profile` is the name the user
     * chose, for anything on screen. They differ whenever sanitizing changed it, and an envelope
     * must be addressed with the first, not the second. (Each presence file's own name carries the
     * address plus a fingerprint of the raw name, so two names can share the address and not the
     * file.)
     */
    other(): { profile: string; address: string; host: string } | null {
        const paths = this._paths;
        const mineName = this._host.profile();
        const mine = sanitize(mineName);
        let best: { profile: string; address: string; host: string; liveAt: number } | null = null;
        try {
            for (const name of fs.readdirSync(paths.dir)) {
                if (!name.startsWith('presence-') || !name.endsWith('.json')) {
                    continue;
                }
                const raw = JSON.parse(fs.readFileSync(path.join(paths.dir, name), 'utf8')) as {
                    liveAt?: number;
                    host?: string;
                    profile?: string;
                };
                const liveAt = typeof raw.liveAt === 'number' ? raw.liveAt : 0;
                // The raw name lives in the file; the legacy form (name only) falls back to the
                // sanitized part of the file name, minus the fingerprint when there is one.
                const recorded = typeof raw.profile === 'string' && raw.profile ? raw.profile : '';
                const profile = recorded
                    || name.slice('presence-'.length, -'.json'.length).replace(/-[0-9a-f]{8}$/, '');
                const address = sanitize(profile);
                // Skip this pane's own heartbeat by its raw name: two profiles whose names
                // sanitize alike share an address, and comparing addresses would hide each pane
                // from the other. A legacy file never recorded a raw name, so its address is all
                // there is to compare.
                if (recorded ? profile === mineName : address === mine) {
                    continue;
                }
                if (!best || liveAt > best.liveAt) {
                    best = {
                        profile,
                        address,
                        host: typeof raw.host === 'string' ? raw.host : '',
                        liveAt,
                    };
                }
            }
        } catch {
            return null;
        }
        if (!best || Date.now() - best.liveAt > PRESENCE_TTL_MS) {
            return null;
        }
        return { profile: best.profile, address: best.address, host: best.host };
    }

    /** Tells the pane only when the answer changed: this runs every ten seconds. */
    refresh(force = false): void {
        const other = this.other();
        const live = !!other;
        const profile = other?.profile ?? '';
        if (!force && live === this._lastLive && profile === this._lastProfile) {
            return;
        }
        this._lastLive = live;
        this._lastProfile = profile;
        this._host.setOtherPaneLive(live, profile);
    }

    dispose(): void {
        if (this._timer) {
            clearInterval(this._timer);
            this._timer = undefined;
        }
    }
}

/** Reader: a byte cursor in global state, one injection per envelope id. */
export class PaneMailInbox {
    private _watcher?: fs.FSWatcher;
    /** Envelopes this profile has settled. Only a decision is written here. */
    private _decided?: Set<string>;
    /** Envelopes currently drawn in the transcript: in memory, because a card is not a row. */
    private _shown = new Set<string>();

    constructor(private readonly _host: PaneMailHost) {}

    private get _cursorKey(): string {
        return `paneMail.cursor.${this._host.profile()}`;
    }

    private get _decidedKey(): string {
        return `paneMail.decided.${this._host.profile()}`;
    }

    /**
     * Envelope ids this profile has decided on, kept across reloads.
     *
     * The old set recorded an envelope when it was *shown*, which is why a card could not come
     * back: the inbox had already written it off while the transcript held the only copy.
     */
    private decided(): Set<string> {
        if (!this._decided) {
            const stored = this._host.state.get<string[]>(this._decidedKey) ?? [];
            this._decided = new Set(stored);
        }
        return this._decided;
    }

    /** Deliver/Dismiss landed: this envelope is finished with, and the cursor may move past it. */
    acknowledge(envelopeId: string): void {
        if (!envelopeId) {
            return;
        }
        const decided = this.decided();
        if (decided.has(envelopeId)) {
            return;
        }
        decided.add(envelopeId);
        void this._host.state.update(this._decidedKey, [...decided].slice(-200));
        this.drain();
    }

    /** The transcript was rebuilt (reload, tab switch): draw the open cards again. */
    reinjectOpen(): void {
        this._shown.clear();
        this.drain();
    }

    start(): void {
        const paths = paneMailPaths();
        try {
            fs.mkdirSync(paths.dir, { recursive: true });
            if (!fs.existsSync(paths.log)) {
                fs.writeFileSync(paths.log, '');
            }
        } catch (err) {
            this._host.log(`Mailbox unavailable: ${err instanceof Error ? err.message : String(err)}`);
            return;
        }
        // Watch the directory: the log can be replaced, and a watcher on a missing path is silent.
        try {
            this._watcher = fs.watch(paths.dir, (_event, file) => {
                if (!file || file === PANE_MAIL_LOG) {
                    this.drain();
                }
            });
        } catch (err) {
            this._host.log(`Mailbox watch failed: ${err instanceof Error ? err.message : String(err)}`);
        }
        this.drain();
    }

    /** Read everything past the cursor and inject what is addressed here. */
    drain(): number {
        const paths = paneMailPaths();
        const stored = this._host.state.get<number>(this._cursorKey) ?? 0;
        let buf: Buffer;
        try {
            buf = fs.readFileSync(paths.log);
        } catch {
            return 0;
        }
        // A shorter file than the cursor means the log was recreated; start over rather than skip.
        // Not replay-safe on its own: if the log is ever rolled while unread envelopes are still
        // in it, the moderator sees duplicates. That is why decided ids are kept in global state
        // and not only in memory. The standing rule stays: never roll a non-empty log.
        const offset = stored > buf.length ? 0 : stored;
        const plan = planDrain(buf.toString('utf8'), offset, this._host.profile(), this.decided());
        let injected = 0;
        for (const envelope of plan.open) {
            if (this._shown.has(envelope.id)) {
                continue;
            }
            this._shown.add(envelope.id);
            this._host.onPeer(envelope);
            injected += 1;
        }
        if (plan.cursor !== stored) {
            void this._host.state.update(this._cursorKey, plan.cursor);
        }
        if (injected) {
            this._host.log(`Received ${injected} forwarded draft(s)`);
        }
        return injected;
    }

    dispose(): void {
        this._watcher?.close();
        this._watcher = undefined;
    }
}

/**
 * What to inject, and how far the cursor may move.
 *
 * The cursor stops at the first envelope addressed here that is not yet decided: that line is the
 * inbox's promise to keep showing the card until a human answers it. Everything before it is
 * someone else's mail, unreadable, or already decided — never looked at again.
 */
export function planDrain(
    log: string,
    offset: number,
    profile: string,
    decided: Set<string>,
): { open: PaneMailEnvelope[]; cursor: number } {
    const open: PaneMailEnvelope[] = [];
    let cursor = Math.max(0, Math.min(offset, log.length));
    let firstOpenAt = -1;
    let pos = cursor;
    while (pos < log.length) {
        const end = log.indexOf('\n', pos);
        if (end === -1) {
            // A half-written last line: leave it for the next drain rather than parse partial JSON.
            break;
        }
        const envelope = parseEnvelope(log.slice(pos, end));
        // Addressing is the sanitized form on both sides: an envelope carries the address its
        // sender read from the other pane's presence file, while `profile` here is the raw name
        // from settings.
        if (envelope && sanitize(envelope.toProfile) === sanitize(profile) && !decided.has(envelope.id)) {
            open.push(envelope);
            if (firstOpenAt === -1) {
                firstOpenAt = pos;
            }
        }
        pos = end + 1;
    }
    return { open, cursor: firstOpenAt === -1 ? pos : firstOpenAt };
}

/** One envelope, built where the host knows all four names. */
export function newEnvelope(input: {
    forwarderProfile: string;
    forwarderRole?: 'primary' | 'secondant';
    toProfile: string;
    body: string;
    /** The messages as the array holds them. They are written with the card's field names. */
    messages?: Array<{ role: string; content: string; sourceMessageId?: string }>;
    sourceMessageId?: string;
    history?: HistoryRef;
}): PaneMailEnvelope {
    return {
        id: crypto.randomUUID(),
        writtenAt: Date.now(),
        forwarderProfile: input.forwarderProfile,
        forwarderHost: os.hostname(),
        forwarderRole: input.forwarderRole,
        toProfile: input.toProfile,
        body: input.body,
        // The array says role/content; the card reads sentBy/text. The one place they meet.
        messages: input.messages
            ? input.messages.map(message => ({
                text: message.content,
                sentBy: message.role,
                sourceMessageId: message.sourceMessageId,
            }))
            : undefined,
        sourceMessageId: input.sourceMessageId,
        history: input.history,
    };
}
