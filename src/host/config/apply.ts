import type { HostToPane } from '../../shared/webview';
import { getLocale, getWebviewLocale, initI18n } from '../i18n';
import { normalizeHermesCliProfile } from '../environment/hermesProfile';
import type { SupportedLocale } from '../../shared/i18n';
import type { Approvals } from '../permissions/approvals';
import type { Connection } from '../chat/connection';
import type { ModelState } from '../models/modelState';
import type { Profiles } from '../environment/profiles';
import type { Sessions } from '../workspace/sessions';

/**
 * What a settings change or a language change does to the window that is already open.
 *
 * Three subjects, one cause: the user (or the editor) changed something the pane draws from. The
 * config message carries the settings the webview reads; the locale is pushed when the editor's
 * display language moved; the model is re-synced and, when no other tab's turn holds the agent, this
 * tab's own preference is applied again. A change that would leave the agent on another profile or
 * path reconnects, because the link it has no longer points where the settings say.
 *
 * Nothing here decides anything: each answer is the part that owns it (`ModelState`, `Approvals`,
 * `Profiles`, `Connection`), and this file is where the change is turned into those calls.
 */

/** What applying a change needs from the window. */
export interface ConfigApplyHost {
    post(message: HostToPane): void;
    /** The webview's config message, built from the settings it reads. */
    postConfig(): void;
    settings: { get<T>(key: string): T | undefined };
    /** The picker's selection, and the profile a reconnect lands on. */
    profiles: Profiles;
    /** Another profile means another approvals.mode. */
    approvals: Approvals;
    /** The link: a change of profile or path is a reconnect. */
    connection: Connection;
    /** The model choice: reset when the source changed, re-synced always. */
    models: ModelState;
    /** The tabs on screen: the list is re-posted when the locale changes. */
    session: Sessions;
    /** Is a turn running in another tab? Then this window must not re-bind the model. */
    otherSessionIsPrompting(): boolean;
    /** The session the agent is bound to now. */
    boundSessionId(): string;
}

export class ConfigApply {
    /** Which locale the pane was last told about, so a re-render does not repeat it. */
    private _webviewLocale?: SupportedLocale;

    constructor(private readonly _host: ConfigApplyHost) {}

    /**
     * The settings changed. Each key is asked for by name, and only the parts that care are told.
     *
     * `affects` answers "did this key (not) change?" — the editor's own comparison — so a change to
     * a setting nobody reads here costs nothing.
     */
    async applyChange(affects: (key: string) => boolean): Promise<void> {
        const { models, approvals, profiles, connection, settings } = this._host;
        if (affects('showThoughts') || affects('showToolCalls')) {
            this._host.postConfig();
        }
        if (affects('models') || affects('defaultModel')) {
            if (!models.isRuntimeSource()) {
                models.reset();
            }
            void models.sync();
        }
        const reconnectKeys = ['path', 'profile'];
        if (affects('profile')) {
            // Another profile means another approvals.mode.
            approvals.onProfileChanged();
        }
        if (reconnectKeys.some(key => affects(key))) {
            if (affects('profile')) {
                profiles.selectionId = normalizeHermesCliProfile(settings.get<string>('profile'));
            }
            await connection.reconnectForConfig();
        }
    }

    /** A view was resolved: note the locale it drew with, so `syncWebviewLocale` knows if it moved. */
    viewResolved(): void {
        this._webviewLocale = getLocale();
    }

    /** Push updated locale strings when the editor's display language changes. */
    updateLocale(): void {
        this._webviewLocale = undefined;
        this.syncWebviewLocale();
    }

    /** The pane may be showing: tell it the locale, and re-post the tab list that carries names. */
    syncWebviewLocale(): void {
        const current = initI18n();
        if (current === this._webviewLocale) {
            return;
        }
        this._webviewLocale = current;
        this._host.post({ type: 'setLocale', locale: getWebviewLocale() });
        this._host.session.postList();
    }

    /**
     * The agent is ready for this tab's model choice: apply it, unless another tab's turn is running.
     *
     * The bound-session check is the guard against a stale replay: a turn started under another tab
     * must not have its model changed underneath it.
     */
    async syncModelState(): Promise<void> {
        const { models, session } = this._host;
        await models.sync();
        if (this._host.otherSessionIsPrompting()) {
            return;
        }
        if (this._host.boundSessionId() === session.activeId) {
            await models.applySessionPreference();
        }
    }
}
