import type { HostToPane } from '../../shared/webview';
import type { Connection } from './connection';
import type { ModelState } from '../models/modelState';
import type { PeerExchange } from './peerExchange';
import type { PromptRunner } from './promptRunner';
import type { TabLifecycle } from '../workspace/lifecycle';
import type { Sessions } from '../workspace/sessions';

/**
 * The extension's own lifecycle: reload the session, reload the window, and the one question both
 * paths ask before they start.
 *
 * The difference between the two reloads is only what happens after the turn is put away: a session
 * reload drops the link and connects again on the same profile, a window reload asks the editor to
 * restart the extension. Both begin by quiescing the turn — stopping it and putting what it produced
 * on disk — because a reload that let a turn die in memory would lose the text the user was reading.
 */

/** What the reload paths need from the window they restart. */
export interface ReloadHost {
    log(line: string): void;
    post(message: HostToPane): void;
    /** The turn in flight: what is stopped, and the epoch that stops it. */
    turn: PromptRunner;
    /** The tabs: what is saved before the window goes. */
    session: Sessions;
    /** The link, its token usage, and the connect a session reload makes again. */
    connection: Connection;
    /** The model choice: reset with the session, kept with the window. */
    models: ModelState;
    /** The draft cards in this window: a reload drops the ones older than the handshake. */
    peers: PeerExchange;
    /** The tab lifecycle, which replays a session's messages after a reload. */
    lifecycle: TabLifecycle;
    /** The profile to reconnect on: the one the window is set to. */
    selectionId(): string;
    /** The editor's own commands: the window reload, and the marketplace check. */
    commands: {
        reloadWindow(): Promise<void>;
        checkForUpdate(extensionId: string): Promise<void>;
    };
    /** This extension, as the marketplace names it. */
    extensionId(): string;
}

export class Reload {
    constructor(private readonly _host: ReloadHost) {}

    /** The ⋯ menu / router: start the session over on the same profile. */
    reloadSession(): void {
        void this._reloadSession();
    }

    /** The ⋯ menu / router: reload the window, which restarts this extension. */
    reloadExtension(): void {
        void this._reloadExtension();
    }

    /** The ⋯ menu's own check: ask the marketplace, then show the extension in the editor's list. */
    async checkForUpdate(): Promise<void> {
        this._host.log('Checking for extension updates');
        await this._host.commands.checkForUpdate(this._host.extensionId());
    }

    /**
     * Is the turn running in a tab that is not the one on screen?
     *
     * It lives here because both reload paths ask it, and the model sync asks it again: while
     * another tab's turn runs, this window must not re-bind the model under it.
     */
    otherSessionIsPrompting(): boolean {
        const { connection, turn, session } = this._host;
        return connection.acp?.status === 'prompting'
            && !!turn.promptSessionId
            && turn.promptSessionId !== session.activeId;
    }

    /**
     * Stop the turn in flight and put what it produced on disk. Both reload paths start here:
     * the window reload and the session reload differ only in what they do next.
     */
    quiesce(): void {
        const { turn, session } = this._host;
        turn.sendEpoch++;
        turn.flushThought();
        turn.saveAssistantText();
        turn.cancelPendingPermissions();
        session.saveCurrent();
        session.persistMessages();
    }

    private async _reloadSession(): Promise<void> {
        const { connection, models, peers, lifecycle } = this._host;
        this._host.log('Reload session requested');
        this.quiesce();

        connection.drop();
        models.reset();
        connection.tokenUsage = null;
        connection.postTokenUsage();

        this._host.post({ type: 'newChat' });
        await connection.connect(this._host.selectionId() || undefined);
        peers.expireStalePeers();
        lifecycle.restoreMessages();
    }

    private async _reloadExtension(): Promise<void> {
        this._host.log('Reload extension requested');
        this.quiesce();
        await this._host.commands.reloadWindow();
    }
}
