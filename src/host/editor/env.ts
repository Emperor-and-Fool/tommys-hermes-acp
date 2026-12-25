import * as vscode from 'vscode';
import * as fs from 'fs';
import * as path from 'path';
import type { EditorEnv, EditorExtensionInfo, EditorSelection } from '../../shared/editor';

/** The editor's own name, kept separate because the commands read it too. */
export function appName(): string {
    return vscode.env.appName;
}

/**
 * The editor itself, behind the port the features and the composition root call.
 *
 * Four unrelated answers, one folder: the name of the shell we run in, the theme the pane must
 * match, the text the user has selected, and the extension's own manifest. They share only this —
 * that none of them is one of our views, so none of them belongs in `webview/` (F6).
 */
export function createEditorEnv(): EditorEnv {
    return {
        appName,

        themeKind: () => vscode.window.activeColorTheme.kind,

        selection: () => readSelection(),

        openExternal: (url) => {
            void vscode.env.openExternal(vscode.Uri.parse(url));
        },

        extensionInfo: (extensionId) => readExtensionInfo(extensionId),

        outputChannel: (name, id) => vscode.window.createOutputChannel(name, id),

        otherAgentSurfaces,
    };
}

/** Agent extensions, by the id the editor reports: the name a tip calls them. */
const OTHER_AGENT_EXTENSIONS: Readonly<Record<string, string>> = {
    'anthropic.claude-code': 'Claude Code',
    'github.copilot-chat': 'GitHub Copilot',
    'saoudrizwan.claude-dev': 'Cline',
    'continue.continue': 'Continue',
};

/** Workspace markers of an agent that need not be an extension installed here. */
const OTHER_AGENT_MARKERS: Readonly<Record<string, string>> = {
    'CLAUDE.md': 'Claude Code',
    '.claude': 'Claude Code',
};

/**
 * The other AI agents this window has: an installed agent extension, or a marker in a folder.
 *
 * Heuristic on purpose — a tip, never a decision: an installed extension may be unused and a
 * marker may be stale, so the caller only ever proposes.
 */
function otherAgentSurfaces(): string[] {
    const found: string[] = [];
    const add = (name: string): void => {
        if (!found.includes(name)) {
            found.push(name);
        }
    };
    for (const extension of vscode.extensions.all) {
        const name = OTHER_AGENT_EXTENSIONS[String(extension.id).toLowerCase()];
        if (name) {
            add(name);
        }
    }
    for (const folder of vscode.workspace.workspaceFolders ?? []) {
        for (const [marker, name] of Object.entries(OTHER_AGENT_MARKERS)) {
            if (fs.existsSync(path.join(folder.uri.fsPath, marker))) {
                add(name);
            }
        }
    }
    return found;
}

/**
 * The selection, or nothing.
 *
 * An empty selection is not a selection: the caller used to test both `!editor` and
 * `selection.isEmpty`, and both mean "there is nothing to send".
 */
function readSelection(): EditorSelection | undefined {
    const editor = vscode.window.activeTextEditor;
    if (!editor || editor.selection.isEmpty) {
        return undefined;
    }
    return {
        text: editor.document.getText(editor.selection),
        fileName: editor.document.fileName,
        line: editor.selection.start.line + 1,
    };
}

/** `repository` is an object in most manifests and a bare string in some: both become a URL. */
function readExtensionInfo(extensionId: string): EditorExtensionInfo {
    const pkg = vscode.extensions.getExtension(extensionId)?.packageJSON;
    return {
        displayName: pkg?.displayName || '',
        version: pkg?.version || '',
        publisher: pkg?.publisher || '',
        description: pkg?.description || '',
        repository: pkg?.repository?.url || pkg?.repository || '',
    };
}
