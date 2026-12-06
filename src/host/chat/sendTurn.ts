/**
 * The send path: a message from the composer, and text aimed at the turn already running.
 *
 * One queue serialises the chat operations this pane can start — a send, a tab switch, a tab being
 * opened — so a message cannot interleave with the switch that would have carried it elsewhere.
 * Inside that queue a send re-checks where it is at every await: the tab and the send epoch are
 * captured first, because a switch or a reload changes both, and a send that resumed across one
 * would write into the wrong conversation. Nothing here draws a message of its own: the pane echoes
 * what it sent, and this part only says what the agent is doing.
 */
import { t } from '../i18n';
import { blockMessageLines } from './historyAttach';
import type { HistoryStages } from './historyAttach';
import type { AttachmentStore } from '../cache/attachments';
import type { Connection } from './connection';
import type { ModelState } from '../models/modelState';
import type { PromptRunner } from './promptRunner';
import type { Sessions } from '../workspace/sessions';
import type { HostToPane } from '../../shared/webview';

/** What the send path needs from the pane it lives in: its transcript, its turn, and its queue. */
export interface SendTurnHost {
    /** Post to the pane: every surface. */
    post(message: HostToPane): void;
    log(line: string): void;
    /** The tab on screen, its records, and the two writes a send makes to the transcript. */
    session: Sessions;
    /** The send epoch, the session a turn is bound to, and the send itself. */
    turn: PromptRunner;
    /** Readiness, and the live client a steer needs. */
    connection: Connection;
    /** A model switch in flight is waited for; the profile's model is this turn's snapshot. */
    models: ModelState;
    /** This tab's staged history slice: waited for before the send, cleared after it. */
    historyStages: HistoryStages;
    /** Image refs: stored on disk, then indexed against the session the tab is bound to. */
    attachments: AttachmentStore;
}

export class SendTurn {
    constructor(private readonly _host: SendTurnHost) {}

    /** The chat operations, in the order they were asked for: one send at a time, and no overlap. */
    private _chain: Promise<void> = Promise.resolve();

    /**
     * Serialise a chat operation.
     *
     * A failed operation is logged and the chain carries on: one refused send must not wedge every
     * later switch and message behind it.
     */
    enqueue(op: () => Promise<void>): void {
        this._chain = this._chain
            .then(op)
            .catch((err) => {
                const msg = err instanceof Error ? err.message : String(err);
                this._host.log(`Chat operation failed: ${msg}`);
            });
    }

    /** A message from the composer: it becomes the user's turn, or goes back where it came from. */
    async send(text: string, images?: Array<{ mimeType: string; data: string }>): Promise<void> {
        const { session, turn, models, connection } = this._host;
        // The tab whose pane sent this. Captured before any await: `promptSessionId` is only set
        // once the turn is ready, and a switch mid-send must not move the message to the new tab.
        const tabId = session.activeId;
        const epoch = turn.sendEpoch;
        await connection.awaitSessionReady();
        if (epoch !== turn.sendEpoch) {
            return;
        }
        await models.awaitSwitch();
        if (epoch !== turn.sendEpoch) {
            return;
        }
        if (!session.hasOpenChat()) {
            // A chat is open when a tab is on screen, or a blank one `+` minted: an empty window
            // used to refuse here even after `+`, because the check asked for a record that only
            // the first turn writes.
            this._host.log('Send refused: no chat is open in this window');
            this._host.post({ type: 'noActiveTab' });
            return;
        }
        const readiness = await turn.ensureSessionReady();
        if (epoch !== turn.sendEpoch) {
            return;
        }
        if (!readiness.ok) {
            // The pane keeps its history, and the reader gets one reason: the specific one when
            // ensureSessionReady could name it, the generic one only when it could not. Either way
            // the text goes back into the composer: the pane emptied it before the agent answered.
            if (!readiness.notified) {
                this._host.post({ type: 'addMessage', role: 'assistant', text: t('sessionNotWritable') });
            }
            this._host.post({ type: 'insertInput', text });
            return;
        }
        const imageCount = images?.length ?? 0;
        this._host.log(`User message: ${text.slice(0, 80)}${imageCount ? ` [+${imageCount} image(s)]` : ''}`);
        // This tab's staged pick, and only this tab's: a lookup still running is waited for
        // rather than sending the anchor. runHermesCommand caps the export at 15 s.
        const stages = this._host.historyStages;
        if (stages.current(tabId)) {
            await stages.waitFor(tabId);
            if (epoch !== turn.sendEpoch) {
                return;
            }
        }
        // This tab's own session is a legal source: a reset leaves the agent with no memory of
        // the very messages the user wants back.
        const staged = stages.current(tabId);
        models.snapshotFromProfile();
        turn.promptSessionId = tabId;
        const attachments = this._host.attachments;
        const imageRefs = images && images.length ? attachments.storeImages(images) : undefined;
        if (imageRefs && imageRefs.length) {
            // The tab is bound by ensureSessionReady above, so this is the Hermes id the replay
            // for this conversation will look the images up by.
            const record = session.tabs.find(rec => rec.id === tabId);
            attachments.indexAttachments(
                {
                    sessionId: record?.hermesSessionId || tabId,
                    sessionProfileId: session.sessionProfileId,
                },
                imageRefs,
                text,
            );
        }
        if (staged) {
            // The card is part of the transcript before the question it belongs to, both live
            // and in the stored file, so a reload reads the same way.
            const lines = blockMessageLines(staged.ref, staged.messages).join('\n');
            session.saveMessage('history', lines, undefined, undefined, staged.ref);
            this._host.post({
                type: 'addMessage',
                role: 'history',
                text: lines,
                history: staged.ref,
                sessionId: session.activeId,
            });
        }
        session.saveOutgoingUser(text, imageRefs);
        if (epoch !== turn.sendEpoch) {
            return;
        }
        // The turn's own blocks: the attached conversation, the tree notice, what was typed, the
        // images — composed by the runner, which is where the send lives.
        await turn.sendUserTurn(tabId, text, images);
        if (staged) {
            stages.clear(tabId);
            if (session.activeId === tabId) {
                this._host.post({ type: 'historyCleared' });
            }
        }
    }

    /**
     * Text aimed at the running turn.
     *
     * Hermes takes `/steer <text>` during a run and delivers it after the current tool batch.
     * If the turn ended between typing and pressing, the same text goes out as a normal message —
     * which is why the pane shows nothing itself: the row arrives here, marked or not.
     */
    steer(text: string): void {
        const body = (text || '').trim();
        if (!body) {
            return;
        }
        const { connection, session } = this._host;
        const acp = connection.acp;
        if (!acp || acp.status !== 'prompting') {
            this._host.log('Steer: no turn in flight, sending as a message');
            this._host.post({ type: 'addMessage', role: 'user', text: body, sessionId: session.activeId });
            this.enqueue(() => this.send(body));
            return;
        }
        // Not through the chat-op chain: the running turn's own send holds it until the turn
        // ends, so a queued steer would only ever arrive after there is nothing left to steer.
        void (async () => {
            const sessionId = session.activeId;
            if (await acp.steer(body)) {
                session.saveSteerMessage(body);
                this._host.post({ type: 'addMessage', role: 'user', text: body, steer: true, sessionId });
                return;
            }
            this._host.log('Steer refused by the agent, sending as a message');
            this._host.post({ type: 'addMessage', role: 'user', text: body, sessionId });
            this.enqueue(() => this.send(body));
        })();
    }
}
