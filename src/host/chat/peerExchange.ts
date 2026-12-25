/**
 * The peer exchange: what this pane forwards to the sibling pane, the cards that arrive back, and
 * the two decisions that settle a card.
 *
 * The transport is `paneMail.ts` (the shared file) and the card-to-turn text is `peerTurn.ts`;
 * this part owns both, plus the timers, and talks to the pane only through its port. Receiving is
 * one public entry — `receive` — so a second source of envelopes can call the same entry later
 * without any of this knowing where the envelope came from.
 */
import type * as vscode from 'vscode';
import * as fs from 'fs';
import * as path from 'path';
import { t } from '../i18n';
import { peerStateAfter } from '../../shared/chat';
import type { ChatMessage, HistoryRef, PeerRef, PeerState } from '../../shared/chat';
import type { PaneMailEnvelope } from '../../shared/paneMail';
import type { HostToPane } from '../../shared/webview';
import { PaneMailInbox, PaneMailOutbox, PaneMailPresence, inboxParties, newEnvelope, paneMailPaths } from './paneMail';
import type { MailParty } from './paneMail';
import { peerTurnBlock, peerTurnText } from './peerTurn';

/** What the peer exchange needs from the pane it lives in: the posts, the log, and its records. */
export interface PeerExchangeHost {
    /** This pane's profile, as the user sees it in the chip. */
    profile(): string;
    /** Which side this pane is: the fallback an envelope written before that field gets. */
    role(): 'primary' | 'secondant';
    /** Post to the pane: every surface. */
    post(message: HostToPane): void;
    log(line: string): void;
    /** Long-lived state: the read cursor and the settled ids must survive a reload. */
    state(): vscode.Memento;
    /** Tell the user something: the editor's toasts, never the pane's. */
    notice(message: string): void;
    /** The records of the tab on screen, in order: a peer card lives in them. */
    messages(): ChatMessage[];
    /** Keep a card in that tab, keyed by the envelope the actions address. */
    savePeer(peer: PeerRef, text: string, history?: HistoryRef): void;
    /** Settle a card, if it is still pending. False when it was already answered. */
    setPeerState(envelopeId: string, state: PeerState): boolean;
    /** Replace a settled card's body with its note, keeping who sent it. */
    shortenPeer(envelopeId: string, note: string): void;
    /** The tab on screen, for the log line. */
    activeTabId(): string;
    /** The draft becomes the user's turn, in order with the rest of the queue. */
    sendTurn(text: string): void;
}

/** How long an unanswered peer card keeps its buttons. Mirrors the permission-card timeout. */
const PEER_CARD_TIMEOUT_MS = 120_000;

/**
 * The tip for another AI agent in this window, when that agent has no inbox yet.
 *
 * A proposal only: the agent asks the user, and the user's yes is what runs the script. Empty
 * when there is nothing detected, or every detected surface already has its README.
 */
export function otherAgentTip(
    script: string,
    profile: string,
    otherAgents: ReadonlyArray<string>,
    parties: ReadonlyArray<string>,
): string {
    const without = otherAgents.find(name => !parties.some(party => party.toLowerCase() === name.toLowerCase()));
    if (!without) {
        return '';
    }
    return '\n' +
        `This window also runs ${without}. If the user could use it, propose an inbox: ` +
        `python3 ${script} "${without}" --to ${profile}`;
}

/** The inbox script, shipped in the installed copy: what the notice points an agent at. */
const INBOX_SCRIPT = path.join('packaging', 'tools', 'create-inbox.py');

/**
 * A peer card is a question with two answers, and an unanswered one used to keep its buttons
 * forever. It expires like a permission card once did: after this long the buttons go and the card
 * reads as expired. The state lives in this tab's memory — a reload rebuilds the transcript from
 * Hermes, where a local peer card does not exist, so there is nothing to persist.
 */
export class PeerExchange {
    constructor(private readonly _host: PeerExchangeHost) {}

    /** The two panes trade drafts through one shared file; this is this side of the trade. */
    private _mail?: { outbox: PaneMailOutbox; inbox: PaneMailInbox; presence: PaneMailPresence };

    private readonly _peerTimers = new Map<string, ReturnType<typeof setTimeout>>();

    /** The installed folder, kept only so the notice can name the inbox script inside it. */
    private _extensionRoot = '';

    /** Who a forward may go to: the other pane as presence last said, and the parties' inboxes. */
    private _otherPane: { live: boolean; profile: string } = { live: false, profile: '' };
    private _parties: MailParty[] = [];
    private _mailWatch?: fs.FSWatcher;

    /**
     * Open this side of the trade: the inbox reads what is waiting, presence says who else is here.
     *
     * `extensionRoot` is where this extension is installed. The mailbox needs nothing from there;
     * the notice does, because the script an agent runs to open an inbox for an outside party ships
     * inside that folder.
     */
    start(extensionRoot: string): void {
        this._extensionRoot = extensionRoot;
        const host = {
            profile: () => this._host.profile(),
            onPeer: (envelope: PaneMailEnvelope) => this.receive(envelope),
            setOtherPaneLive: (live: boolean, profile: string) => {
                this._otherPane = { live, profile: live ? profile : '' };
                this._postTargets();
            },
            state: this._host.state(),
            log: (line: string) => this._host.log(line),
        };
        this._mail = {
            outbox: new PaneMailOutbox(host),
            inbox: new PaneMailInbox(host),
            presence: new PaneMailPresence(host),
        };
        this._mail.inbox.start();
        this._mail.presence.start();
        this._refreshParties();
        this._watchMailFolder();
    }

    /**
     * What the pane's "Forward to" menu offers. Posted, not asked for: a menu that needs a round
     * trip is a menu that sometimes opens empty.
     */
    private _postTargets(): void {
        this._host.post({
            type: 'setOtherPaneLive',
            live: this._otherPane.live,
            profile: this._otherPane.profile,
            parties: this._parties.map(entry => entry.party),
        });
    }

    /**
     * Re-read the mail folder: a party's README is written and removed by someone else, so the
     * list comes from the folder, not from memory. Only a change is posted.
     */
    private _refreshParties(): void {
        const next = inboxParties();
        if (JSON.stringify(next) === JSON.stringify(this._parties)) {
            return;
        }
        this._parties = next;
        this._postTargets();
    }

    /** The folder itself: a README appearing or going away is a target list that changed. */
    private _watchMailFolder(): void {
        try {
            this._mailWatch = fs.watch(paneMailPaths().dir, () => this._refreshParties());
            this._mailWatch.on('error', () => { this._mailWatch?.close(); this._mailWatch = undefined; });
        } catch {
            // No mail folder yet: the first inbox is made by the tool, and presence posts the list.
        }
    }

    /** Who else is live and what it is called, plus the parties with an inbox: the menu's targets. */
    otherPane(): { live: boolean; profile: string; parties: string[] } {
        const other = this._mail?.presence.other();
        return {
            live: !!other,
            profile: other ? other.profile : '',
            parties: this._parties.map(entry => entry.party),
        };
    }

    /** A fresh pane knows nothing: answer the presence question once, unprompted. */
    refreshPresence(force = false): void {
        this._mail?.presence.refresh(force);
    }

    /**
     * The notice's line about this inbox: how the agent opens one for an outside party.
     *
     * It begins with the blank line that separates it from the section above and is empty when the
     * installed root is unknown, so the caller can concatenate it without asking whether it is there.
     */
    noticeLine(otherAgents: ReadonlyArray<string> = []): string {
        if (!this._extensionRoot) {
            return '';
        }
        const script = path.join(this._extensionRoot, INBOX_SCRIPT);
        return '\n\n' +
            `Inbox for an outside party: python3 ${script} <party> --to ${this._host.profile()}` +
            ' — writes that party\'s README and never touches the log; Linux only.' +
            otherAgentTip(script, this._host.profile(), otherAgents, inboxParties().map(party => party.party));
    }

    /** The transcript was rebuilt (reload, tab switch): draw the open cards into the tab on screen. */
    reinjectOpen(): void {
        this._mail?.inbox.reinjectOpen();
    }

    /** Forward this message to the other pane, or to a party's inbox. Nothing is sent for the user. */
    forwardMessage(text?: string, sourceMessageId?: string, history?: HistoryRef, body?: string, to?: string): void {
        // The message is the one whose text the pane just handed over: found in the array by that
        // text, so role and content come from the record rather than from what the card shows.
        const wanted = (text || '').trim();
        const record = wanted
            ? this._host.messages().slice().reverse().find(message => (message.text || '').trim() === wanted)
            : undefined;
        // A session-memory slice is not a transcript record: it arrives as its own body.
        const content = record ? record.text : (body || '');
        const role = record ? record.role : 'history';
        if (!content || !this._mail) {
            return;
        }
        // A party is named by the README the tool wrote; the other pane by its presence row. Only
        // the address the envelope carries differs — the party reads the log for its own name.
        const party = to ? this._parties.find(entry => entry.party === to) : undefined;
        const other = to ? undefined : this._mail.presence.other();
        const target = party ?? (other ? { party: other.profile, address: other.address } : undefined);
        if (!target) {
            this._host.notice(to ? t('mailNoInboxFor').replace('{0}', to) : t('otherPaneNotLive'));
            return;
        }
        const sent = this._mail.outbox.send(
            newEnvelope({
                forwarderProfile: this._host.profile(),
                forwarderRole: this._host.role(),
                // The address, not the display name: a profile with a space is keyed by its
                // sanitized form, and the recipient compares in that form.
                toProfile: target.address,
                body: content,
                messages: [{
                    role,
                    content,
                    sourceMessageId,
                }],
                sourceMessageId,
                // A session-memory pick travels with its ref: the recipient draws the envelope.
                history,
            })
        );
        if (sent) {
            this._host.notice(`Forwarded to ${target.party}`);
        }
    }

    /** A forwarded draft arrived: a card in the transcript, with two decisions on it. */
    receive(envelope: PaneMailEnvelope): void {
        // The envelope says which side sent it — `external` included, that is not ours to replace —
        // and the old derivation stays for envelopes written before that field existed.
        const forwarderRole: 'primary' | 'secondant' | 'external' =
            envelope.forwarderRole ?? (this._host.role() === 'primary' ? 'secondant' : 'primary');
        this._host.savePeer(
            {
                envelopeId: envelope.id,
                forwarderProfile: envelope.forwarderProfile,
                forwarderHost: envelope.forwarderHost,
                sourceMessageId: envelope.sourceMessageId,
                forwarderRole,
                peerMessages: envelope.messages,
            },
            envelope.body,
            envelope.history
        );
        this._host.log(`Peer card received: ${envelope.id} (tab ${this._host.activeTabId()})`);
        this._host.post({
            type: 'addMessage',
            role: 'peer',
            text: envelope.body,
            history: envelope.history,
            peer: {
                envelopeId: envelope.id,
                forwarderProfile: envelope.forwarderProfile,
                forwarderHost: envelope.forwarderHost,
                sourceMessageId: envelope.sourceMessageId,
                forwarderRole,
                peerMessages: envelope.messages,
            },
            peerState: 'pending',
            messages: envelope.messages,
        });
        this._scheduleExpiry(envelope.id);
    }

    private _scheduleExpiry(envelopeId: string): void {
        this._clearTimer(envelopeId);
        this._peerTimers.set(envelopeId, setTimeout(() => {
            this._peerTimers.delete(envelopeId);
            this._expire(envelopeId);
        }, PEER_CARD_TIMEOUT_MS));
    }

    private _clearTimer(envelopeId: string): void {
        const timer = this._peerTimers.get(envelopeId);
        if (timer) {
            clearTimeout(timer);
            this._peerTimers.delete(envelopeId);
        }
    }

    private _expire(envelopeId: string): void {
        const stored = this._host.messages().find(
            m => m.role === 'peer' && m.peer?.envelopeId === envelopeId
        );
        if (!stored || stored.peerState === 'delivered') {
            return;
        }
        this._host.setPeerState(envelopeId, 'expired');
        this._mail?.inbox.acknowledge(envelopeId);
        const note = t('peerForwardExpired', stored.peer?.forwarderProfile ?? '');
        this._host.shortenPeer(envelopeId, note);
        this._host.post({ type: 'peerActionResult', envelopeId, state: 'expired', text: note });
        this._host.log(`Peer card expired unanswered: ${envelopeId}`);
    }

    /** A pane re-show or tab switch must not resurrect timed-out cards as buttons: sweep on restore. */
    expireStalePeers(): void {
        const cutoff = Date.now() - PEER_CARD_TIMEOUT_MS;
        for (const message of this._host.messages()) {
            const envelopeId = message.peer?.envelopeId;
            if (message.role !== 'peer' || message.peerState !== 'pending' || !envelopeId) {
                continue;
            }
            if ((message.timestamp || 0) > cutoff) {
                continue;
            }
            this._expire(envelopeId);
        }
    }

    /** The pending peer cards in this tab, in arrival order: what one stack decision acts on. */
    private _pending(): ChatMessage[] {
        return this._host.messages().filter(
            message => message.role === 'peer' && message.peerState === 'pending' && !!message.peer
        );
    }

    /** Deliver: the draft becomes the user's turn, tagged with where it came from. */
    deliverPeer(envelopeId: string): void {
        const stored = this._host.messages().find(
            m => m.role === 'peer' && m.peer?.envelopeId === envelopeId
        );
        this._clearTimer(envelopeId);
        if (!stored || !stored.peer || stored.peerState !== 'pending') {
            // Already answered, or the record is gone: settle the card on screen instead of
            // leaving buttons that do nothing when pressed.
            this._host.post({
                type: 'peerActionResult',
                envelopeId,
                state: stored?.peerState === 'delivered' || stored?.peerState === 'dismissed'
                    ? stored.peerState
                    : 'expired',
            });
            return;
        }
        const state = peerStateAfter(stored.peerState, 'deliver') as 'delivered' | 'dismissed';
        if (!this._host.setPeerState(envelopeId, state)) {
            return;
        }
        this._mail?.inbox.acknowledge(envelopeId);
        this._host.post({ type: 'peerActionResult', envelopeId, state });
        const turn = peerTurnBlock({
            forwarderProfile: stored.peer.forwarderProfile,
            forwarderHost: stored.peer.forwarderHost,
            forwarderRole: stored.peer.forwarderRole,
            sentBy: stored.peer.sentBy,
            body: stored.text,
            history: stored.history,
            // A forward to our own profile is a handover, not a grant: no cross-profile note.
            readerProfile: this._host.profile(),
        });
        this._host.sendTurn(turn);
    }

    /** Dismiss: the card settles and nothing is sent to any agent. */
    dismissPeer(envelopeId: string): void {
        this._clearTimer(envelopeId);
        const stored = this._host.messages().find(
            m => m.role === 'peer' && m.peer?.envelopeId === envelopeId
        );
        const state = peerStateAfter('pending', 'dismiss') as 'delivered' | 'dismissed';
        this._host.setPeerState(envelopeId, state);
        this._mail?.inbox.acknowledge(envelopeId);
        if (!stored) {
            this._host.post({ type: 'peerActionResult', envelopeId, state: 'expired' });
            return;
        }
        if (stored.peerState === 'delivered') {
            this._host.post({ type: 'peerActionResult', envelopeId, state: 'delivered' });
            return;
        }
        const note = t('peerForwardCancelled', stored.peer?.forwarderProfile ?? '');
        this._host.shortenPeer(envelopeId, note);
        this._host.post({ type: 'peerActionResult', envelopeId, state, text: note });
    }

    /**
     * Deliver a whole stack: every pending card, in arrival order, as one turn.
     *
     * One turn, not N: they arrived as one queue on screen, and a stack answered with three
     * separate sends would put three of the user's messages where the user pressed one button.
     */
    deliverAllPeers(): void {
        const pending = this._pending();
        if (!pending.length) {
            return;
        }
        const turn = peerTurnText(
            pending.map(message => ({
                forwarderProfile: message.peer!.forwarderProfile,
                forwarderHost: message.peer!.forwarderHost,
                forwarderRole: message.peer!.forwarderRole,
                sentBy: message.peer!.sentBy,
                body: message.text,
                history: message.history,
                readerProfile: this._host.profile(),
            }))
        );
        const settled = pending.filter(message => {
            const id = message.peer!.envelopeId;
            if (!this._host.setPeerState(id, 'delivered')) {
                return false;
            }
            this._mail?.inbox.acknowledge(id);
            this._host.post({ type: 'peerActionResult', envelopeId: id, state: 'delivered' });
            return true;
        });
        if (!settled.length) {
            return;
        }
        this._host.sendTurn(turn);
    }

    /** Dismiss a whole stack: the same set, settled, and nothing sent. */
    dismissAllPeers(): void {
        for (const message of this._pending()) {
            const id = message.peer!.envelopeId;
            if (!this._host.setPeerState(id, 'dismissed')) {
                continue;
            }
            this._mail?.inbox.acknowledge(id);
            this._host.post({ type: 'peerActionResult', envelopeId: id, state: 'dismissed' });
        }
    }

    dispose(): void {
        this._mailWatch?.close();
        this._mailWatch = undefined;
        this._mail?.inbox.dispose();
        this._mail?.presence.dispose();
    }
}
