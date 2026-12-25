import * as fs from 'fs';
import { soulsPathFor } from '../store/paths';
import { writeAtomic } from '../store/connection';

/**
 * The SOUL links' one door to the data home (ST1).
 *
 * Which folder the user chose, and which link this extension made for whom. Nothing here reads
 * Hermes' own files and nothing here touches the chosen folder: the record is what says the folder
 * is ours to keep in order, and it says nothing else.
 */

/** One link this extension made: for the root SOUL, or for one agent's. */
export interface SoulLinkRow {
    /** `root` for `~/.hermes/SOUL.md`, `profile` for one agent's own file. */
    kind: 'root' | 'profile';
    /** The Hermes profile name, or '' for the root. */
    name: string;
    /** The file name in the folder, after sanitising. */
    link: string;
}

/** Where the folder is, and what this extension put in it. Stored in the data home, never a setting. */
export interface SoulsSetup {
    /** The folder the user chose; the folder itself is `PAs - SOULs` inside it. */
    location: string;
    links: SoulLinkRow[];
}

interface SoulsRecord {
    location?: string;
    links?: SoulLinkRow[];
}

export class SoulsStore {
    constructor(private readonly _historyDir: string) {}

    /** The folder the user chose, or undefined when there is none yet. */
    read(): SoulsSetup | undefined {
        const record = this._readRecord();
        if (!record || typeof record.location !== 'string' || !record.location) {
            return undefined;
        }
        const links = Array.isArray(record.links) ? record.links : [];
        return { location: record.location, links };
    }

    /** Record where the folder is and what is in it, as it stands on disk now. */
    write(setup: SoulsSetup): void {
        writeAtomic(soulsPathFor(this._historyDir), { location: setup.location, links: setup.links });
    }

    /** The file as it is, or undefined when it is missing or unreadable. */
    private _readRecord(): SoulsRecord | undefined {
        try {
            const parsed = JSON.parse(fs.readFileSync(soulsPathFor(this._historyDir), 'utf-8')) as SoulsRecord;
            return parsed && typeof parsed === 'object' ? parsed : undefined;
        } catch {
            return undefined;
        }
    }
}
