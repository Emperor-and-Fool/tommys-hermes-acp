import type { ChatMessage, HistoryRef, PeerState, SessionInfo, StoredImageRef } from '../../shared/chat';
import type { HostToPane } from '../../shared/webview';
import type { CatalogSession, PermissionRequest } from '../acp/AcpClient';
import { TabStore } from './store';
import { applyCatalogRows } from '../cache/catalog';
import { PendingUserStore } from '../cache/pendingUsers';
import {
    normalizeStickyOrder,
    stickSession,
    registerSession,
    reorderSessions,
} from './sessionTab';
import { tabsInWorkspace } from './workSpace';
import { mintId } from './workSpace';
import { canAggregateToolTexts, rebuildAggregatedToolText } from '../../shared/toolAggregate';
import { buildSessionExportPayload } from '../chat/sessionExport';
import { t } from '../i18n';

/** What the sessions state needs from the provider: the pane, the log, the title, the model label. */
export interface SessionsHost {
    post(msg: HostToPane): void;
    log(line: string): void;
    updatePanelTitle(): void;
    modelLabel(): string | undefined;
    /** The id of the workspace this window is, written onto a tab when its record is created. */
    currentWorkspaceId(): string;
    /** Every workspace id the registry holds. */
    knownWorkspaceIds(): string[];
    /**
     * The tab on screen changed — everywhere, through one setter.
     *
     * The active project is the workspace feature's, not ours: this says the fact and lets the
     * composition root hand it on, so neither feature has to know the other (F5).
     */
    activeChanged(): void;
}

/**
 * Session state: the tab list, the active id, the transcript, the hidden rows, the scope and
 * the store that persists them. Methods moved here keep their bodies unchanged; the provider
 * reaches them through one-line delegates until Part B closes the seam.
 */
export class Sessions {
    activeId: string = '';
    /** The project a blank chat was opened in; it becomes the record's own at the first message. */
    private _blankProject: string = '';
    /**
     * The id of a chat `+` minted and no record has claimed yet.
     *
     * A blank chat is a chat you can send in, so this is half of "is anything open". It is
     * cleared the moment a record exists — by `ensureRegistered`, by `saveCurrent`'s first turn,
     * by leaving the tab, or by a profile switch.
     */
    private _blankId: string = '';
    /** The pending-user entry of the turn that is in flight, settled when the agent takes it. */
    private _pendingId: string = '';
    /** Which tab wrote it: the active tab can change while a turn is in flight. */
    private _pendingSessionId: string = '';
    messages: ChatMessage[] = [];
    tabs: SessionInfo[] = [];
    /**
     * Hermes' catalog as last read. In memory only: the count lives here, where it is as fresh
     * as the last read, and never in `sessions.json`, where it would outlive its source.
     */
    catalogRows: CatalogSession[] = [];
    hiddenSessions: CatalogSession[] = [];
    sessionProfileId: string;
    store: TabStore;
    /** Last few user turns: the one state Hermes cannot hold for us. */
    pendingUsers: PendingUserStore;

    constructor(
        private readonly historyDir: string,
        sessionProfileId: string,
        private readonly host: SessionsHost,
        store: TabStore,
    ) {
        this.sessionProfileId = sessionProfileId;
        this.store = store;
        this.pendingUsers = new PendingUserStore(this.historyDir);
    }

    /** Load the catalog, restore the active id, and register it. Its transcript is Hermes'. */
    init(): void {
        this.loadCatalog();
        // Restoring a tab is not a tab change: the workspace feature reads its own saved pair on
        // the first post, and this would overwrite it with the restored tab's folder.
        this.setActiveId(this.restoreActive(), { quiet: true });
        this.ensureRegistered();
    }

    /**
     * The one assignment of `activeId`, and the notification that comes with it.
     *
     * Every path that puts another tab on screen funnels through here — restore, catalog adopt,
     * profile rebind, a click, a close, a move — so the workspace feature hears about each one
     * the same way (funnel kept on purpose: `activeId` is written nowhere else).
     *
     * `keepActiveProject` is `createBlankTab`'s: `+` is not a tab change, it opens a chat *in* the
     * folder the pane is already working in. `quiet` is for a caller that must move the id before
     * the tab list it reads is consistent, and notifies once it is.
     */
    setActiveId(id: string, options?: { keepActiveProject?: boolean; quiet?: boolean }): void {
        this.activeId = id;
        if (options?.keepActiveProject || options?.quiet) {
            return;
        }
        this.host.activeChanged();
    }

    /**
     * Is there a chat a send can land in?
     *
     * A tab on screen, or the blank chat `+` minted and nothing has written a record for yet.
     * A window whose last tab was closed has neither — the id still names the tab that left, and
     * that is not a chat.
     */
    hasOpenChat(): boolean {
        if (this.tabs.some(tab => tab.id === this.activeId)) {
            return true;
        }
        return !!this._blankId && this._blankId === this.activeId;
    }

    /**
     * A tab's permission root folder id: the folder Hermes works in for that session, or '' when it
     * has not chosen one (and when there is no such tab). Finding a tab's root is tab logic, so it
     * is answered here and not by whoever asks.
     */
    rootFolderIdOf(sessionId: string): string {
        return this.tabs.find(tab => tab.id === sessionId)?.permissionRootFolderId || '';
    }

    /** The tabs this window shows: the slice the pane gets, and the one a reader is given. */
    tabsInWindow(): SessionInfo[] {
        return tabsInWorkspace(this.tabs, this.host.currentWorkspaceId());
    }

    private restoreActive(): string {
        const visible = this.tabsInWindow();
        const id = this.store.readActiveId(this.host.currentWorkspaceId());
        if (id && visible.some(s => s.id === id)) {
            return id;
        }
        return visible.length ? visible[0].id : mintId();
    }

    private saveActive(): void {
        this.store.writeActiveId(this.host.currentWorkspaceId(), this.activeId);
    }

    /** The first user turn's opening words, or undefined while the tab has none. */
    private _tabTitle(): string | undefined {
        return this.messages.find(m => m.role === 'user')?.text.slice(0, 40);
    }

    saveCurrent(): void {
        const firstUser = this._tabTitle();
        const existing = this.tabs.find(s => s.id === this.activeId);
        if (existing) {
            existing.updatedAt = Date.now();
            // Hermes owns the title of any session it knows about: the catalog supplies it,
            // and this cache must not overwrite it with the first user message (which here is
            // usually the injected memory preamble). Only a purely local chat, which Hermes
            // has never seen, derives a title from its own text.
            if (firstUser && !existing.hermesSessionId) {
                existing.title = firstUser;
            }
        } else if (firstUser) {
            // Only a chat that has said something becomes a record; a blank one leaves nothing.
            const workspaceId = this.host.currentWorkspaceId();
            this.tabs.unshift({
                id: this.activeId,
                title: firstUser,
                createdAt: parseInt(this.activeId, 36) || Date.now(),
                updatedAt: Date.now(),
                ...(workspaceId ? { workspaceId } : {}),
                ...(this._blankProject ? { project: this._blankProject } : {}),
            });
            this._blankProject = '';
            // The chat has a record now: it is a tab, not the placeholder `+` minted.
            this._blankId = '';
        }
        if (this.saveCatalog()) {
            this.saveActive();
        }
        this.postList();
    }

    /** A new chat carries the project it was opened in until it becomes a session. */
    beginBlank(project: string): void {
        this._blankProject = project;
        // A chat you can send in: the send check asks this, not the tab list.
        this._blankId = this.activeId;
    }

    /**
     * Make sure the active tab has a record.
     *
     * A blank chat is not a session: no message, no record. Two things make one — the first user
     * turn, or a Hermes session being bound to it — and either way it is born in the project the
     * blank chat was opened in. `force` is the binding: at that moment the title is still unknown,
     * so the catalog's own title replaces the placeholder.
     */
    ensureRegistered(force: boolean = false): void {
        if (!force && !this._tabTitle()) {
            return;
        }
        const next = registerSession(this.tabs, {
            id: this.activeId,
            title: this._tabTitle() || t('newChat'),
            workspaceId: this.host.currentWorkspaceId(),
            project: this._blankProject,
        });
        this._blankProject = '';
        this._blankId = '';
        if (next === this.tabs) {
            return;
        }
        this.tabs = next;
        this.saveCatalog();
    }

    postList(): void {
        this.host.updatePanelTitle();
        this.host.post({
            type: 'sessionList',
            sessions: this.tabsInWindow(),
            activeSessionId: this.activeId,
        });
    }

    /**
     * Give a session to this window — the one act that does.
     *
     * Opening it from Closed Sessions is deliberate, so it is the only caller: a session is never
     * claimed because its cwd happens to sit here. False when it already belongs to a window (a
     * known tag) or there is nothing to claim.
     */
    claim(sessionId: string): boolean {
        const workspaceId = this.host.currentWorkspaceId();
        if (!workspaceId) {
            return false;
        }
        const known = new Set(this.host.knownWorkspaceIds());
        const tab = this.tabs.find(rec => rec.id === sessionId || rec.hermesSessionId === sessionId);
        if (!tab || (tab.workspaceId && known.has(tab.workspaceId))) {
            return false;
        }
        tab.workspaceId = workspaceId;
        this.saveCatalog();
        this.postList();
        this.host.log(`Claimed session ${sessionId} for this window`);
        return true;
    }

    /**
     * Sessions this window cannot show because no window owns them: written before tags existed, or
     * created by the TUI, the CLI or Desktop. They reach a window only through Closed Sessions.
     */
    unownedSessions(): CatalogSession[] {
        const known = new Set(this.host.knownWorkspaceIds());
        return this.tabs
            .filter(tab => !tab.workspaceId || !known.has(tab.workspaceId))
            .map(tab => ({
                sessionId: tab.hermesSessionId || tab.id,
                title: tab.title,
                hidden: false,
                messageCount: 0,
                updatedAt: tab.updatedAt,
            }));
    }

    /**
     * What Closed Sessions offers: Hermes' hidden rows, and every session no window owns.
     *
     * The two are one list because the pane asks one question — "what can I open that I cannot
     * see?" — and a session that is hidden in Hermes and one that never had a window are the same
     * answer to it.
     */
    postHidden(): void {
        const seen = new Set<string>();
        const rows: CatalogSession[] = [];
        for (const row of [...this.hiddenSessions, ...this.unownedSessions()]) {
            if (!row.sessionId || seen.has(row.sessionId)) {
                continue;
            }
            seen.add(row.sessionId);
            rows.push(row);
        }
        this.host.post({
            type: 'hiddenSessions',
            sessions: rows,
        });
    }

    /**
     * One write point for the session catalog: the same snapshot was assembled in
     * eleven places, and the store that owns this file needs a single seam to cut along.
     * Returns whether the write happened, for the one caller that does more on success.
     */
    saveCatalog(): boolean {
        const ok = this.store.writeCatalog(this.tabs);
        if (!ok) {
            this.host.log(`sessions.json write failed: ${this.store.catalogPath}`);
        }
        return ok;
    }

    private loadCatalog(): void {
        this.tabs = this.store.readCatalog();
        this.normalizeSticky();
    }

    private normalizeSticky(): void {
        this.tabs = normalizeStickyOrder(this.tabs);
    }

    /**
     * Rebuild the tab list from Hermes' catalog.
     *
     * A tab *is* an unhidden session, so the list is a projection of `sessions.hidden`
     * rather than a second store: nothing here can drift from Hermes, a close is the same
     * operation as an open with a different value, and a session created by the TUI or the
     * dashboard appears without any adoption step.
     */
    applyCatalog(rows: CatalogSession[]): void {
        this.catalogRows = rows;
        const result = applyCatalogRows({
            previous: this.tabs,
            rows,
            activeId: this.activeId,
            activeLinked: this.activeIsLinked(),
        });
        this.tabs = result.sessions;
        this.hiddenSessions = result.hiddenRows;
        if (result.activeChanged) {
            // The tab the pane showed is gone from the catalog, so it points at the newest. Moved
            // after the list it describes, so whoever follows the tab reads the list it moved in.
            this.messages = [];
            this.setActiveId(result.activeId);
        }
        this.saveCatalog();
        this.postList();
        this.postHidden();
    }

    /**
     * The link, proven from the source: this tab is bound to a Hermes id, and Hermes lists it.
     *
     * The one predicate that replaces "does the local copy have content". A tab with no binding
     * is new; a tab whose id no longer appears in the catalog points at a session that is gone.
     * Neither is a fact about any message, so neither can go stale behind the transcript's back.
     */
    activeIsLinked(): boolean {
        const record = this.tabs.find(s => s.id === this.activeId);
        return !!record?.hermesSessionId && !!this.catalogRow(record.hermesSessionId);
    }

    /** The catalog's row for a Hermes session: where the count is read from. */
    catalogRow(hermesSessionId: string | undefined): CatalogSession | undefined {
        if (!hermesSessionId) {
            return undefined;
        }
        return this.catalogRows.find(row => row.sessionId === hermesSessionId);
    }

    bindProfileScope(sessionProfileId: string): void {
        if (sessionProfileId === this.sessionProfileId) {
            return;
        }
        this.saveCurrent();
        this.sessionProfileId = sessionProfileId;
        this.store.setProfile(sessionProfileId);
        this.tabs = [];
        this.loadCatalog();
        this._blankId = '';
        // The saved pair for this profile is the truth here too: a rebind restores a tab, it does
        // not choose a folder.
        this.setActiveId(this.restoreActive(), { quiet: true });
        this.messages = [];
        this.ensureRegistered();
        this.postList();
    }

    /**
     * Put a tab's permission root: the folder Hermes works in for that session, and the boundary for
     * edits. Only the last choice is kept (00.02 §3), and the tab is written at once so a reload
     * starts where the user left it.
     */
    setPermissionRoot(sessionId: string, folderId: string): boolean {
        const tab = this.tabs.find(record => record.id === sessionId);
        if (!tab) {
            return false;
        }
        tab.permissionRootFolderId = folderId || undefined;
        return this.saveCatalog();
    }

    /** Point the pane at another tab: save the old one, and let the replay fill the new one. */
    activate(sessionId: string, options?: { skipSaveCurrent?: boolean }): void {
        this.host.log(`Switch to session: ${sessionId}`);
        if (!options?.skipSaveCurrent) {
            this.saveCurrent();
        }
        // Leaving a blank chat discards it: it carried a project and nothing else.
        this._blankProject = '';
        this._blankId = '';
        this.setActiveId(sessionId);
        this.messages = [];
        this.host.post({ type: 'newChat' });
        this.postList();
    }

    /** A steer is a user message the run has already taken: kept for the transcript, marked. */
    saveSteerMessage(text: string): void {
        this.messages.push({ role: 'user', text, timestamp: Date.now(), steer: true });
        this.persistMessages();
    }

    /** A forwarded draft: stored like any message, with who sent it and where it stands. */
    savePeerMessage(envelope: {
        id: string;
        forwarderProfile: string;
        forwarderHost: string;
        sourceMessageId?: string;
        forwarderRole?: 'primary' | 'secondant' | 'external';
        sentBy?: string;
        peerMessages?: Array<{ text: string; sentBy?: string; sourceMessageId?: string }>;
    }, text: string, history?: HistoryRef): void {
        const record: ChatMessage = {
            role: 'peer',
            text,
            timestamp: Date.now(),
            peer: {
                envelopeId: envelope.id,
                forwarderProfile: envelope.forwarderProfile,
                forwarderHost: envelope.forwarderHost,
                sourceMessageId: envelope.sourceMessageId,
                forwarderRole: envelope.forwarderRole,
                sentBy: envelope.sentBy,
                peerMessages: envelope.peerMessages,
            },
            peerState: 'pending',
        };
        // The envelope a session-memory pick arrived with: kept so the card can redraw it after a
        // reload, and so delivering it can tell the agent which conversation the text came from.
        if (history) {
            record.history = history;
        }
        this.messages.push(record);
        this.persistMessages();
    }

    /**
     * Dismissed or expired: nothing was delivered, so the body has no place in this tab's
     * conversation. The note keeps the fact and the sender; the original text still lives in the
     * sender's own session, so nothing is lost by dropping this copy.
     *
     * No persistMessages() here on purpose: a transcript is Hermes', and a local peer card is not
     * part of it. The shortened text lives as long as this tab does — a pane re-show or a tab
     * switch inside this window shows the note, a window reload rebuilds from Hermes and the card
     * is simply gone, which is the intended end state for an undelivered forward.
     */
    shortenPeerMessage(envelopeId: string, note: string): void {
        const stored = this.messages.find(m => m.role === 'peer' && m.peer?.envelopeId === envelopeId);
        if (!stored || stored.peerState === 'delivered') {
            return;
        }
        stored.text = note;
    }

    /** Deliver or Dismiss: the first decision stands, and it survives a reload. */
    setPeerState(envelopeId: string, state: PeerState): boolean {
        const stored = this.messages.find(m => m.role === 'peer' && m.peer?.envelopeId === envelopeId);
        if (!stored || stored.peerState === state || stored.peerState !== 'pending') {
            return false;
        }
        stored.peerState = state;
        this.persistMessages();
        return true;
    }

    saveMessage(role: string, text: string, toolCallId?: string, imageRefs?: StoredImageRef[], history?: HistoryRef): void {
        const record: ChatMessage = { role, text, timestamp: Date.now(), toolCallId };
        if (imageRefs && imageRefs.length) {
            record.imageRefs = imageRefs;
        }
        if (history) {
            record.history = history;
        }
        this.messages.push(record);
        this.persistMessages();
    }

    upsertToolMessage(toolCallId: string, text: string): void {
        const stored = this.findToolMessage(toolCallId);
        if (stored) {
            if (stored.aggregatedTools?.length) {
                const entry = stored.aggregatedTools.find(t => t.toolCallId === toolCallId);
                if (entry) {
                    entry.text = text;
                }
                stored.text = rebuildAggregatedToolText(stored.aggregatedTools);
            } else {
                stored.text = text;
            }
            stored.timestamp = Date.now();
            this.persistMessages();
            return;
        }

        const last = this.messages[this.messages.length - 1];
        if (last?.role === 'tool' && canAggregateToolTexts(last.text, text)) {
            if (!last.aggregatedTools?.length) {
                last.aggregatedTools = [{
                    toolCallId: last.toolCallId || `tool_${last.timestamp}`,
                    text: last.text,
                }];
                delete last.toolCallId;
            }
            last.aggregatedTools.push({ toolCallId, text });
            last.text = rebuildAggregatedToolText(last.aggregatedTools);
            last.timestamp = Date.now();
            this.persistMessages();
            return;
        }

        this.saveMessage('tool', text, toolCallId);
    }

    private findToolMessage(toolCallId: string): ChatMessage | undefined {
        return this.messages.find(m => {
            if (m.role !== 'tool') {
                return false;
            }
            if (m.toolCallId === toolCallId) {
                return true;
            }
            return m.aggregatedTools?.some(t => t.toolCallId === toolCallId) ?? false;
        });
    }

    /**
     * The only write left: the tab index and the active id.
     *
     * It used to take `(role, text)` and append user turns to the sidecar, but no caller ever
     * passed them — so the sidecar was never written and `findUndelivered` always read nothing.
     * The append now happens where the send happens (`saveOutgoingUser`), which is the only place
     * that can tell a real send from a replayed user row.
     */
    persistMessages(): void {
        this.saveCurrent();
    }

    /**
     * A message the user actually sent — not a replay echoing one back.
     *
     * The sidecar exists to answer one question when a replay arrives: did Hermes ever receive
     * this? Only a send can answer it, so only a send writes it.
     */
    saveOutgoingUser(text: string, imageRefs?: StoredImageRef[]): void {
        this.saveMessage('user', text, undefined, imageRefs);
        this._pendingId = this.pendingUsers.append(this.activeId, text);
        this._pendingSessionId = this.activeId;
    }

    /**
     * The agent has the prompt: the record that guarded it is no longer needed.
     *
     * This is the receipt the sidecar was always waiting for. Clearing here means a pending file
     * survives only when the message genuinely died between the pane and the agent.
     */
    settlePendingTurn(): void {
        if (!this._pendingId) {
            return;
        }
        this.pendingUsers.settle(this._pendingSessionId || this.activeId, this._pendingId);
        this._pendingId = '';
    }

    private permissionBodyText(title?: string, detail?: string): string {
        const parts: string[] = [];
        if (title?.trim()) {
            parts.push(title.trim());
        }
        if (detail?.trim()) {
            parts.push(detail.trim());
        }
        return parts.join('\n\n');
    }

    savePermissionRequest(id: string, request: PermissionRequest): void {
        this.messages.push({
            role: 'permission',
            text: this.permissionBodyText(request.title, request.detail),
            timestamp: Date.now(),
            permissionId: id,
            title: request.title,
            detail: request.detail,
            options: request.options.map(o => ({
                optionId: o.optionId,
                name: o.name,
                kind: o.kind,
            })),
            resolved: false,
        });
        this.persistMessages();
    }

    resolvePermissionHistory(
        id: string,
        outcome: 'selected' | 'cancelled',
        selectedOptionId?: string,
        selectedLabel?: string
    ): void {
        const stored = this.messages.find(m => m.permissionId === id && m.role === 'permission');
        if (!stored) {
            return;
        }
        stored.resolved = true;
        stored.outcome = outcome;
        stored.selectedOptionId = selectedOptionId;
        stored.selectedLabel = selectedLabel;
        if (outcome === 'selected' && selectedLabel) {
            stored.text = `${stored.text}\n\n${t('permissionSelected', selectedLabel)}`;
        } else if (outcome === 'cancelled') {
            stored.text = `${stored.text}\n\n${t('permissionCancelled')}`;
        }
        this.persistMessages();
    }

    handleDeleteMessages(indices: unknown): void {
        if (!Array.isArray(indices) || indices.length === 0) {
            return;
        }
        const sorted = [...new Set(indices.map((value) => Number(value)).filter((value) => Number.isInteger(value) && value >= 0))]
            .sort((a, b) => b - a);
        for (const index of sorted) {
            if (index < this.messages.length) {
                this.messages.splice(index, 1);
            }
        }
        this.persistMessages();
    }

    handleReorderSessions(sessionIds: unknown): void {
        if (!Array.isArray(sessionIds) || sessionIds.length === 0) {
            return;
        }
        const next = reorderSessions(this.tabs, sessionIds);
        if (!next) {
            return;
        }
        this.tabs = next;
        this.host.log(`Reorder sessions: ${this.tabs.map(s => s.id).join(', ')}`);
        this.saveCatalog();
        this.postList();
    }

    handleToggleStickySession(sessionId: string): void {
        const next = stickSession(this.tabs, sessionId);
        if (next === this.tabs) {
            return;
        }
        this.tabs = next;
        const stickyNow = !!next.find(record => record.id === sessionId)?.sticky;
        this.host.log(`${stickyNow ? 'Sticky' : 'Drop'} session ${sessionId}`);
        this.saveCatalog();
        this.postList();
    }

    /**
     * Replace the tab index: the one write another part of the extension may ask for.
     *
     * The project group edits membership and hands the result back here, so the index keeps a
     * single writer and the catalog is saved the moment it changes.
     */
    setTabs(next: SessionInfo[], options?: { keepActive?: boolean }): void {
        this.tabs = next;
        // A move the window is about to follow leaves the active id alone: the reload is what
        // decides what this window shows next.
        if (!(options && options.keepActive)) {
            this.keepActiveVisible();
        }
        this.saveCatalog();
        this.postList();
    }

    /** The pane can only be pointed at a tab this window owns; moving the active one away switches. */
    private keepActiveVisible(): void {
        const visible = this.tabsInWindow();
        if (visible.some(tab => tab.id === this.activeId)) {
            return;
        }
        this.setActiveId(visible.length ? visible[0].id : mintId());
        this.saveActive();
    }

    handleSessionExport(sessionId: string, action: unknown, indices?: unknown): void {
        if (action !== 'copy' && action !== 'export') {
            return;
        }
        const session = this.tabs.find(s => s.id === sessionId);
        if (!session) {
            return;
        }
        if (sessionId !== this.activeId) {
            // Only the tab on screen has a transcript in hand; Hermes owns the rest.
            this.host.log(`Export: ${sessionId} is not the open tab; nothing local to export`);
            return;
        }
        let messages = this.messages;
        if (Array.isArray(indices) && indices.length > 0) {
            const pick = new Set(
                indices.filter((index): index is number => typeof index === 'number' && index >= 0)
            );
            messages = messages.filter((_, index) => pick.has(index));
        }
        const payload = buildSessionExportPayload(session, messages, this.host.modelLabel());
        this.host.post({
            type: 'sessionExport',
            action,
            ...payload,
        });
    }
}
