import * as fs from 'fs';
import * as path from 'path';
import { t } from '../i18n';
import { askFolderLocation } from '../notes/locations';
import { resolveHermesRoot } from '../environment/hermesPaths';
import type { EditorChoices } from '../../shared/editor';
import type { SoulsSetup, SoulsStore, SoulLinkRow } from './store';

/**
 * The SOUL links: each agent's `SOUL.md`, reachable from the folder the user reads in.
 *
 * Hermes keeps an agent's personality in `SOUL.md` — the root one for the default profile, one per
 * named profile under `profiles/<name>/` — and today that file lives only inside `~/.hermes`. So the
 * user picks a location once, and this feature keeps `PAs - SOULs` in it: a sibling of the notes
 * mirror, never inside it, with one link per SOUL that points back at the real file. Editing through
 * a link edits that file; that is the whole point.
 *
 * The mirror's three rules hold here too, because they are about the user's own folder:
 * - **A real file is never touched.** Only a link this feature made is ever replaced, and a real
 *   file where a link should stand is reported and left exactly as it is.
 * - **Nothing is deleted to tidy up.** A link whose target is gone is reported, never removed; a
 *   link this extension did not make is reported, never adopted.
 * - **The record is the list.** `souls.json` in the data home says which folder is ours and which
 *   link was made for whom, so a link is ours because the record says so, not because it looks like
 *   ours.
 *
 * No question has an opt-out here: there is nothing to lose by answering later, because closing the
 * notice records nothing and the next start asks again.
 */

/** The folder the links live in. Fixed: a reader who knows the name can find it. */
export const SOULS_FOLDER = 'PAs - SOULs';

/** The root profile's link: `~/.hermes/SOUL.md`. */
export const ROOT_LINK = 'soulmduse-0root.md';

/** What the feature needs from outside: the user's answer, the folder, the editor, the log. */
export interface SoulsHost {
    log(line: string): void;
    info(message: string): void;
    /** The user's answers and the OS's folders, behind the editor's port (F6). */
    choices: EditorChoices;
    /** Every agent we know: Hermes' name is the one its profile folder is named by. */
    agents(): Array<{ sessionProfileId: string; agentName: string }>;
    /** Hermes' name for the agent this window is on. */
    currentAgentName(): string;
    /** Is another window — either extension — already running? */
    otherWindowLive(): boolean;
    /** Open a file in a normal editor tab, so Ctrl+S writes through the link to the real file. */
    openDocument(filePath: string): Promise<void>;
}

/** What one sync did: the rows it made new, and what it left alone. */
export interface SoulsReport {
    created: SoulLinkRow[];
    intact: number;
    findings: string[];
}

/**
 * A profile's link name: fixed prefix, kind marker, and the profile name as the filesystem allows it.
 *
 * `0root` is the root profile and `1profile` a named one, so the two kinds can never share a name —
 * a profile that happens to be called `root` gets `soulmduse-1profile-root.md`, not the root's link.
 */
export function profileLinkName(profileName: string): string {
    return `soulmduse-1profile-${fileSafe(profileName)}.md`;
}

/** The file name for one row: the root's constant, or a profile's. */
export function linkNameFor(row: Pick<SoulLinkRow, 'kind' | 'name'>): string {
    return row.kind === 'root' ? ROOT_LINK : profileLinkName(row.name);
}

/** The real `SOUL.md` a row points at. */
export function soulPathFor(row: Pick<SoulLinkRow, 'kind' | 'name'>, hermesHome: string): string {
    return row.kind === 'root'
        ? path.join(hermesHome, 'SOUL.md')
        : path.join(hermesHome, 'profiles', row.name, 'SOUL.md');
}

/** A profile name as a file name: what Windows forbids replaced, nothing else touched. */
function fileSafe(name: string): string {
    const cleaned = name
        .replace(/[<>:"/\\|?*\u0000-\u001f]/g, '-')
        .replace(/[. ]+$/, '')
        .trim();
    return cleaned || 'profile';
}

/** The path a link names, as a string that can be compared with another path. */
function sameTarget(left: string, right: string, platform: NodeJS.Platform): boolean {
    const a = path.resolve(left);
    const b = path.resolve(right);
    return platform === 'win32' ? a.toLowerCase() === b.toLowerCase() : a === b;
}

/** A short reason for a filesystem error, for a line the user reads. */
function describeError(error: unknown): string {
    return error instanceof Error ? error.message : String(error);
}

export class SoulsLinks {
    /** Whether this window has put the question up in this start: a profile switch is not a start. */
    private _asked = false;

    constructor(
        private readonly _store: SoulsStore,
        private readonly _host: SoulsHost,
        private readonly _platform: NodeJS.Platform = process.platform,
        private readonly _env: Record<string, string | undefined> = process.env,
        private readonly _hermesHome: string = resolveHermesRoot(),
    ) {}

    /** The folder the user chose, and what is recorded in it, or undefined when there is none. */
    current(): SoulsSetup | undefined {
        return this._store.read();
    }

    /**
     * An agent became active: keep the folder in order, and ask for it once if there is none.
     *
     * This is the moment the notes mirror asks too (`profileActive`): before a connect lands every
     * window looks like the only one, and this feature refuses to ask in a crowd.
     */
    async onAgentActive(): Promise<void> {
        if (this._host.otherWindowLive()) {
            this._host.log('SOUL links: another window is running; nothing is done here');
            return;
        }
        const setup = this.current();
        if (!setup) {
            await this._ask();
            return;
        }
        const report = this.sync(setup);
        for (const finding of report.findings) {
            this._host.log(`SOUL links: ${finding}`);
        }
        // A new agent's link is opened for the user: that is the one moment they asked for it, and
        // an editor tab is how the file becomes editable. The first setup opens nothing.
        const current = this._host.currentAgentName();
        const row = report.created.find(one => one.kind === 'profile' && one.name === current);
        if (!row) {
            return;
        }
        try {
            await this._host.openDocument(this.linkPath(setup.location, row.link));
        } catch (error) {
            this._host.log(`SOUL links: could not open "${row.link}" (${describeError(error)})`);
        }
    }

    /**
     * The question, once per start, and the folder it leads to.
     *
     * One button and no opt-out: closing the notice records nothing at all, so the next start asks
     * again. The picker is the notes mirror's, with this folder's name and words.
     */
    private async _ask(): Promise<void> {
        if (this._asked) {
            return;
        }
        this._asked = true;
        const answer = await this._host.choices.ask(t('soulsAskMessage'), [t('soulsAskChoose')]);
        if (answer !== t('soulsAskChoose')) {
            return;
        }
        const location = await askFolderLocation(
            this._host.choices,
            SOULS_FOLDER,
            {
                title: t('soulsFolderTitle'),
                documents: t('notesMirrorDocuments'),
                choose: t('notesMirrorChoose'),
                confirm: folder => t('notesMirrorConfirm', folder),
                createHere: t('notesMirrorCreateHere'),
                back: t('notesMirrorBack'),
            },
            this._platform,
            this._env,
        );
        if (!location) {
            return;
        }
        const report = this._install(location);
        if (!report) {
            return;
        }
        this._host.info(t('soulsCreated', report.created.length, this.linkPath(location, '')));
    }

    /** Make the folder, record it, and fill it. Undefined when the folder could not be made. */
    private _install(location: string): SoulsReport | undefined {
        try {
            fs.mkdirSync(path.join(location, SOULS_FOLDER), { recursive: true });
        } catch (error) {
            this._host.info(t('soulsFolderFailed', path.join(location, SOULS_FOLDER), describeError(error)));
            return undefined;
        }
        this._store.write({ location, links: [] });
        const setup = this.current();
        if (!setup) {
            return undefined;
        }
        const report = this.sync(setup);
        for (const finding of report.findings) {
            this._host.log(`SOUL links: ${finding}`);
        }
        return report;
    }

    /**
     * Bring the folder in line with the agents on this machine, one link at a time.
     *
     * The root profile's SOUL comes first, then every agent that Hermes names differently: the
     * record is rewritten with what stands on disk now, so the next start compares against the
     * truth rather than against what this run hoped for.
     */
    sync(setup: SoulsSetup): SoulsReport {
        const report: SoulsReport = { created: [], intact: 0, findings: [] };
        const folder = path.join(setup.location, SOULS_FOLDER);
        try {
            fs.mkdirSync(folder, { recursive: true });
        } catch (error) {
            report.findings.push(t('soulsFolderFailed', folder, describeError(error)));
            return report;
        }
        const previous = new Map(setup.links.map(row => [`${row.kind}:${row.name}`, row]));
        const seen = new Set<string>();
        const rows: SoulLinkRow[] = [];
        for (const row of this._rows()) {
            const link = linkNameFor(row);
            const key = link.toLowerCase();
            if (seen.has(key)) {
                // Two profile names that sanitise to one file name: the second is reported rather
                // than written over the first link, which belongs to a different agent.
                report.findings.push(t('soulsNameTaken', link));
                continue;
            }
            seen.add(key);
            const recorded = previous.get(`${row.kind}:${row.name}`);
            const entry: SoulLinkRow = { kind: row.kind, name: row.name, link: recorded ? recorded.link : link };
            this._ensureLink(folder, entry, row, report);
            rows.push(entry);
        }
        this._store.write({ location: setup.location, links: rows });
        return report;
    }

    /** Every SOUL this machine has an owner for: the root profile, then the agents. */
    private _rows(): Array<Pick<SoulLinkRow, 'kind' | 'name'>> {
        const rows: Array<Pick<SoulLinkRow, 'kind' | 'name'>> = [{ kind: 'root', name: '' }];
        for (const agent of this._host.agents()) {
            // The default profile's home *is* the root, so its SOUL is the root's link already.
            if (!agent.agentName || agent.agentName === 'default') {
                continue;
            }
            rows.push({ kind: 'profile', name: agent.agentName });
        }
        return rows;
    }

    /**
     * Make sure one row's link is there and points at its SOUL. Never touches a real file.
     *
     * Only a SOUL that exists gets a link: a link to a file nobody has written yet is a dead end in
     * every editor, so the row is reported instead and tried again on the next start.
     */
    private _ensureLink(
        folder: string,
        entry: SoulLinkRow,
        row: Pick<SoulLinkRow, 'kind' | 'name'>,
        report: SoulsReport,
    ): void {
        const linkPath = path.join(folder, entry.link);
        const target = path.resolve(soulPathFor(row, this._hermesHome));
        const state = this._stateOf(linkPath);
        if (state.kind === 'real') {
            report.findings.push(t('soulsRealEntry', entry.link));
            return;
        }
        if (state.kind === 'link') {
            if (!state.target || !sameTarget(state.target, target, this._platform)) {
                report.findings.push(t('soulsNotOurs', entry.link));
                return;
            }
            report.intact++;
            return;
        }
        if (!fs.existsSync(target)) {
            report.findings.push(t('soulsNoSoul', this._labelOf(row)));
            return;
        }
        try {
            fs.symlinkSync(target, linkPath, 'file');
            report.created.push(entry);
        } catch (error) {
            report.findings.push(t('soulsLinkFailed', entry.link, describeError(error)));
        }
    }

    /** Where a link stands in the user's folder. */
    private linkPath(location: string, link: string): string {
        return path.join(location, SOULS_FOLDER, link);
    }

    /** The row as a person reads it: the root, or the agent's name. */
    private _labelOf(row: Pick<SoulLinkRow, 'kind' | 'name'>): string {
        return row.kind === 'root' ? t('soulsRootLabel') : row.name;
    }

    /**
     * What stands at a path: nothing, a link (with what it names), or something real.
     *
     * `lstat` and `readlink` rather than `existsSync`: a link whose target is gone still has to be
     * told apart from an empty place, because one is reported and the other is filled.
     */
    private _stateOf(entryPath: string): { kind: 'missing' } | { kind: 'real' } | { kind: 'link'; target?: string } {
        let entry: fs.Stats;
        try {
            entry = fs.lstatSync(entryPath);
        } catch {
            return { kind: 'missing' };
        }
        if (!entry.isSymbolicLink()) {
            return { kind: 'real' };
        }
        try {
            return { kind: 'link', target: path.resolve(path.dirname(entryPath), fs.readlinkSync(entryPath)) };
        } catch {
            return { kind: 'link' };
        }
    }
}
