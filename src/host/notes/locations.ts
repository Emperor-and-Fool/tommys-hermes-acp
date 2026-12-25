import * as path from 'path';
import { readObsidianVaults } from './obsidian';
import type { EditorChoices } from '../../shared/editor';

/**
 * Where a folder goes: Obsidian's vaults, Documents, or a folder of the user's own.
 *
 * Shared by the two features that keep a folder in the user's own space — the agent notes mirror and
 * the SOUL links — because the question is the same one and the answers are the same three. Only the
 * folder's name and the words differ, and both are the caller's.
 */

/** One row the user chooses between when a folder is set up. */
export interface LocationChoice {
    id: string;
    label: string;
    /** What the row says beside the label: the folder it will use. */
    detail?: string;
    /** The one this extension suggests. */
    suggested?: boolean;
}

/** The words the picker and its confirmation speak, in the feature's own language. */
export interface LocationStrings {
    /** "Where should the folder 'X' be created?" — the title names the folder itself. */
    title: string;
    documents: string;
    choose: string;
    /** "Create <folder>?" — the folder in full, as it will exist afterwards. */
    confirm(folderInFull: string): string;
    createHere: string;
    back: string;
}

/**
 * Ask where a folder goes. Resolves to the *parent* the caller creates its folder in, or undefined.
 *
 * Every row answers with the folder that will exist afterwards — the chosen folder is the parent of
 * the one the feature makes, and a picker that shows only the parent leaves the user guessing which
 * of the two they are choosing. A folder from the OS dialog is confirmed with that same path before
 * anything is created; "Back" returns to the list.
 */
export async function askFolderLocation(
    choices: EditorChoices,
    folderName: string,
    strings: LocationStrings,
    platform: NodeJS.Platform = process.platform,
    env: Record<string, string | undefined> = process.env,
): Promise<string | undefined> {
    const home = choices.home();
    const documents = path.join(home, 'Documents');
    for (;;) {
        const rows: LocationChoice[] = readObsidianVaults(platform, home, env)
            .map((vault, index) => ({
                id: vault.path,
                label: vault.name,
                detail: path.join(vault.path, folderName),
                suggested: index === 0,
            }));
        rows.push({
            id: 'documents',
            label: strings.documents,
            detail: path.join(documents, folderName),
        });
        rows.push({ id: 'choose', label: strings.choose });

        const picked = await choices.pick(strings.title, rows);
        if (!picked) {
            return undefined;
        }
        if (picked === 'documents') {
            return documents;
        }
        if (picked !== 'choose') {
            return picked;
        }
        const chosen = await choices.pickFolder(strings.choose, home);
        if (!chosen) {
            return undefined;
        }
        const answer = await choices.ask(strings.confirm(path.join(chosen, folderName)), [
            strings.createHere,
            strings.back,
        ]);
        if (answer === strings.createHere) {
            return chosen;
        }
        if (!answer) {
            return undefined;
        }
        // "Back": the list again, with nothing created.
    }
}
