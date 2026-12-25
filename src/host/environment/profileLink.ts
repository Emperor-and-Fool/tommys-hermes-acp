import type { HostToPane } from '../../shared/webview';
import type { Connection } from '../chat/connection';
import type { Profiles } from './profiles';

/**
 * The link between the two extensions' profiles: who the other pane runs, and the rule that neither
 * may run the same profile.
 *
 * The two panes are separate extensions in separate windows, and the only thing they share is the
 * fact of which profile each is on. So the other pane's is remembered here when it announces itself,
 * withheld from this pane's picker, and dropped when the two turn out to have met on one profile.
 * A change of profile is announced to listeners — the secondant listens — through this part rather
 * than through `App`, so the rule lives in one place.
 */

/** What the link reads from the window it belongs to. */
export interface ProfileLinkHost {
    log(line: string): void;
    post(message: HostToPane): void;
    /** This pane's own profile: the CLI profile, and the picker's list. */
    profiles: Profiles;
    /** The link to Hermes: what a shared profile has to let go. */
    connection: Connection;
}

export class ProfileLink {
    /**
     * The profile the *other* extension is on, when it has told us. Withheld from this pane's
     * picker for the same reason it withholds ours: the two may not share one profile, and the
     * rule should not depend on which side the user is looking at.
     */
    private _sibling = '';

    /** Fires when this extension's agent moves to another profile; the secondant listens. */
    private readonly _listeners = new Set<(name: string) => void>();

    constructor(private readonly _host: ProfileLinkHost) {}

    /** The other pane's profile as it last announced it, or ''. */
    sibling(): string {
        return this._sibling;
    }

    /** The Hermes CLI profile this pane runs, not the label the chip shows. */
    active(): string {
        // Two agents can be named anything; what they must never share is the profile the agent
        // actually runs on.
        return this._host.profiles.resolveTarget().cliProfile;
    }

    /** Called by the secondant: the profile it just connected to, or moved to. */
    register(profile: string): void {
        const next = profile || '';
        if (next === this._sibling) {
            return;
        }
        this._sibling = next;
        this._host.log(`Sibling profile is "${next}"; withholding it from the picker`);
        // The open picker lists from the last post, so re-post or it keeps offering it.
        this._host.profiles.postList();
    }

    /** A plain set, not `vscode.EventEmitter`: the root holds no `vscode.*` value (F6). */
    readonly onDidChange = (listener: (name: string) => void): { dispose(): void } => {
        this._listeners.add(listener);
        return { dispose: () => { this._listeners.delete(listener); } };
    };

    /** Tell every listener, each once: a listener added while firing hears the next change. */
    fire(name: string): void {
        for (const listener of Array.from(this._listeners)) {
            listener(name);
        }
    }

    /**
     * The secondant may not share the primary's profile. Returns true when it had to let go, so
     * the caller can say so: the link is dropped and the pane's picker opens on its own.
     */
    dropIfShared(primaryProfile: string): boolean {
        if (!primaryProfile || this.active() !== primaryProfile) {
            return false;
        }
        this._host.connection.drop();
        this._host.log(`Profile "${primaryProfile}" belongs to the primary; disconnected`);
        this._host.post({ type: 'openProfilePicker' });
        return true;
    }

    /** The window is going: a listener held by a disposed pane must not be called again. */
    dispose(): void {
        this._listeners.clear();
    }
}
