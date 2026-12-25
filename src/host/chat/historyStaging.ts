import type { ChatMessage, HistoryRef } from '../../shared/chat';
import type { HistoryPick } from '../webview/historyViewer';
import type { HistoryStages } from './historyAttach';
import { historySliceBody } from './historyAttach';
import { exportSessionMessages, matchMessageIds, toChatMessages } from './historyLookup';
import type { HostToPane } from '../../shared/webview';

/**
 * History staging: another conversation's transcript, ticked and carried into this composer.
 *
 * A pick is staged per tab — a slice ticked in one tab must never ride along with another tab's
 * send — and it reaches the agent as part of the next message, in `HistoryStages`. Two things are
 * slow here and neither may block the composer: the export the lookup reads the real Hermes ids
 * from, and the export a session with no tab here is read through. Both are best-effort: a failed
 * lookup falls back to the anchor, and the block still travels.
 *
 * The part owns no view. The viewer is an editor tab of its own (`HistoryViewer`); this says what a
 * tick means and where the chip's state comes from.
 */

/** What staging needs from the pane it lives in. */
export interface HistoryStagingHost {
    post(message: HostToPane): void;
    log(line: string): void;
    /** The staged slices, one per local tab. */
    stages: HistoryStages;
    /** The tab on screen now. */
    activeTabId(): string;
    /** The executable the connection would start: the configured path first, then the search. */
    resolveExecutable(): Promise<string | undefined>;
    /** A ticked slice sent to the other pane, or to a party with an inbox. */
    forward(ref: HistoryRef, body: string, to?: string): void;
}

export class HistoryStaging {
    constructor(private readonly _host: HistoryStagingHost) {}

    /**
     * A session with no tab here: read it from Hermes, never cache it.
     *
     * Both failures throw: no executable here, or an export that could not be read. The viewer
     * catches either and says "could not read it"; an empty list travels as empty, because Hermes
     * really can return a session with nothing in it.
     */
    async loadRemote(hermesSessionId: string, profile: string): Promise<ChatMessage[]> {
        const executable = await this._host.resolveExecutable();
        if (!executable) {
            this._host.log('History viewer: no Hermes executable found; cannot fetch the transcript');
            throw new Error('no Hermes executable found');
        }
        const exported = await exportSessionMessages(executable, profile, hermesSessionId);
        const messages = toChatMessages(exported);
        this._host.log(
            `History viewer: export for ${hermesSessionId} returned ${exported.length} row(s), ` +
                `${messages.length} usable`
        );
        return messages;
    }

    /** The viewer came back with ticks: the chip first, the real ids when the lookup answers. */
    pick(pick: HistoryPick): void {
        const tabId = this._host.activeTabId();
        const staged = this._host.stages.stage(tabId, pick.ref, pick.messages);
        this._host.post({ type: 'historyStaged', ref: staged.ref, pending: true });
        this._host.stages.begin(tabId, this._lookupIds(tabId, pick));
    }

    /**
     * A slice ticked in the viewer, sent to the sibling pane instead of into this composer.
     *
     * It lands there as a draft card — envelope plus body — and nothing reaches either agent until
     * that pane's user delivers it. The ref travels as data, so the card draws its envelope rather
     * than reading a description of itself.
     */
    forwardPick(pick: HistoryPick, to?: string): void {
        this._host.forward(pick.ref, historySliceBody(pick.ref, pick.messages), to);
    }

    /** The chip's X: drop the active tab's pick and say so. */
    clear(): void {
        this._host.stages.clear(this._host.activeTabId());
        this._host.post({ type: 'historyCleared' });
    }

    /** The pane is showing another tab now: restate that tab's own pick, or that it has none. */
    postState(tabId: string): void {
        const staged = this._host.stages.current(tabId);
        if (!staged) {
            this._host.post({ type: 'historyCleared' });
            return;
        }
        this._host.post({
            type: 'historyStaged',
            ref: staged.ref,
            pending: this._host.stages.isPending(tabId),
        });
    }

    /**
     * The real Hermes ids for the picked lines, read from the export at Attach time.
     * A failed or slow export is not an error: the block falls back to the anchor.
     */
    private async _lookupIds(tabId: string, pick: HistoryPick): Promise<void> {
        let match: { ids: Array<number | null>; from?: number; to?: number } | null = null;
        try {
            const executable = await this._host.resolveExecutable();
            if (executable) {
                const exported = await exportSessionMessages(executable, pick.ref.profile, pick.ref.sessionId);
                if (exported.length) {
                    match = matchMessageIds(pick.messages, exported);
                } else {
                    this._host.log('History lookup: the export returned no messages; attaching by anchor');
                }
            } else {
                this._host.log('History lookup: no Hermes executable found; attaching by anchor');
            }
        } catch (err) {
            const message = err instanceof Error ? err.message : String(err);
            this._host.log(`History lookup failed: ${message}`);
        }
        this._finish(tabId, pick, match);
    }

    /** Stage what the lookup gave (the anchor when it gave nothing) and restate the chip. */
    private _finish(
        tabId: string,
        pick: HistoryPick,
        match: { ids: Array<number | null>; from?: number; to?: number } | null
    ): void {
        const current = this._host.stages.current(tabId);
        // A different pick staged in this tab while the lookup ran: only the live one is restated.
        if (!current || current.ref.sessionId !== pick.ref.sessionId || current.ref.title !== pick.ref.title) {
            return;
        }
        const ref = match ? { ...pick.ref, from: match.from, to: match.to } : pick.ref;
        const staged = this._host.stages.stage(tabId, ref, pick.messages, match ? match.ids : undefined);
        const matched = (staged.ref.messageIds || []).some(id => id !== null);
        // The entry is this tab's; the pane is only told when this tab is the one on screen.
        if (this._host.activeTabId() === tabId) {
            this._host.post({ type: 'historyStaged', ref: staged.ref, pending: false });
        }
        this._host.log(`History staged in ${tabId}: ${staged.messages.length} message(s), ${matched ? 'ids found' : 'anchor only'}`);
    }
}
