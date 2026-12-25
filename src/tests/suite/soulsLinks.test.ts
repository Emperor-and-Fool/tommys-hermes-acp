/**
 * The SOUL links: one readable link per SOUL.md, in a folder the user chose.
 *
 * Everything runs on temp folders — never `~/.hermes` and never the real data home. The rules the
 * tests hold to are the ones that protect the user's own files: a real file is never touched, a link
 * of ours is never re-made or deleted, and a link that is not ours is reported rather than adopted.
 */
import { describe, it } from 'mocha';
import assert from 'assert';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { t } from '../../host/i18n';
import { SoulsStore } from '../../host/souls/store';
import { ROOT_LINK, SOULS_FOLDER, SoulsLinks, profileLinkName, soulPathFor } from '../../host/souls/links';
import type { EditorChoices } from '../../shared/editor';

const dir = (): string => fs.mkdtempSync(path.join(os.tmpdir(), 'souls-links-'));

interface AgentRow {
    sessionProfileId: string;
    agentName: string;
}

/** A Hermes home with a SOUL.md for the root and for the named profiles given. */
const hermesHomeWith = (profiles: string[]): string => {
    const home = dir();
    fs.writeFileSync(path.join(home, 'SOUL.md'), 'root soul\n');
    for (const name of profiles) {
        fs.mkdirSync(path.join(home, 'profiles', name), { recursive: true });
        fs.writeFileSync(path.join(home, 'profiles', name, 'SOUL.md'), `${name} soul\n`);
    }
    return home;
};

/** One window's SOUL links over temp folders, with every port answer recorded. */
const windowOn = (options: {
    agents?: AgentRow[];
    hermesHome?: string;
    otherWindow?: boolean;
}) => {
    const home = dir();
    const location = dir();
    const hermesHome = options.hermesHome ?? hermesHomeWith([]);
    const agents: AgentRow[] = options.agents ?? [];
    const logs: string[] = [];
    const infos: string[] = [];
    const opened: string[] = [];
    const asks: Array<{ message: string; actions: string[] }> = [];
    const picks: Array<{ title: string; items: Array<{ id: string; label: string; detail?: string }> }> = [];
    const user = {
        pick: undefined as string | undefined,
        answer: undefined as string | undefined,
        folder: undefined as string | undefined,
    };
    const choices = {
        pick: async (title: string, items: Array<{ id: string; label: string; detail?: string }>) => {
            picks.push({ title, items });
            return user.pick;
        },
        pickFolder: async () => user.folder,
        showInFileManager: async () => undefined,
        ask: async (message: string, actions: string[]) => {
            asks.push({ message, actions });
            return user.answer;
        },
        home: () => home,
    } as unknown as EditorChoices;
    const store = new SoulsStore(home);
    const souls = new SoulsLinks(
        store,
        {
            log: line => logs.push(line),
            info: message => infos.push(message),
            choices,
            agents: () => agents,
            currentAgentName: () => agents[0]?.agentName || 'root',
            otherWindowLive: () => options.otherWindow === true,
            openDocument: async (filePath: string) => {
                opened.push(filePath);
            },
        },
        'linux',
        {},
        hermesHome,
    );
    return { home, location, hermesHome, agents, store, souls, logs, infos, opened, asks, picks, user };
};

const soulsDir = (location: string): string => path.join(location, SOULS_FOLDER);

/** What stands at a path: a link (to what), something real, or nothing. */
const kindOf = (entryPath: string): { kind: 'missing' | 'real' | 'link'; target: string } => {
    let entry: fs.Stats;
    try {
        entry = fs.lstatSync(entryPath);
    } catch {
        return { kind: 'missing', target: '' };
    }
    if (!entry.isSymbolicLink()) {
        return { kind: 'real', target: '' };
    }
    return { kind: 'link', target: fs.readlinkSync(entryPath) };
};

describe('SOUL link names', () => {
    it('the root is a constant and a profile is prefixed with its own kind', () => {
        assert.strictEqual(ROOT_LINK, 'soulmduse-0root.md');
        assert.strictEqual(profileLinkName('dev-vsc'), 'soulmduse-1profile-dev-vsc.md');
    });

    it('a profile called root cannot take the root profile\'s link', () => {
        assert.notStrictEqual(profileLinkName('root'), ROOT_LINK);
    });

    it('a name the filesystem forbids is replaced, never dropped', () => {
        assert.strictEqual(profileLinkName('a/b:c'), 'soulmduse-1profile-a-b-c.md');
        assert.strictEqual(profileLinkName('trailing. '), 'soulmduse-1profile-trailing.md');
    });

    it('each row points at the SOUL.md Hermes keeps for it', () => {
        assert.strictEqual(soulPathFor({ kind: 'root', name: '' }, '/h'), path.join('/h', 'SOUL.md'));
        assert.strictEqual(
            soulPathFor({ kind: 'profile', name: 'dev-vsc' }, '/h'),
            path.join('/h', 'profiles', 'dev-vsc', 'SOUL.md'),
        );
    });
});

describe('the SOUL links ask', () => {
    it('has one button, no opt-out, and says what it is', async () => {
        const w = windowOn({ agents: [{ sessionProfileId: 'p1', agentName: 'dev-vsc' }] });
        await w.souls.onAgentActive();
        assert.strictEqual(w.asks.length, 1);
        assert.deepStrictEqual(w.asks[0].actions, [t('soulsAskChoose')]);
        assert.strictEqual(w.asks[0].message, t('soulsAskMessage'));
        assert.ok(w.asks[0].message.toLowerCase().includes('obsidian'), 'Obsidian is recommended');
    });

    it('a dismissed notice records nothing and nothing is created', async () => {
        const w = windowOn({ agents: [{ sessionProfileId: 'p1', agentName: 'dev-vsc' }] });
        w.user.answer = undefined;
        await w.souls.onAgentActive();
        assert.strictEqual(w.store.read(), undefined, 'nothing recorded');
        assert.deepStrictEqual(w.picks, [], 'the picker was not opened');
        assert.ok(!fs.existsSync(soulsDir(w.location)));
    });

    it('is asked once per start, and asks again in the next one', async () => {
        const w = windowOn({ agents: [{ sessionProfileId: 'p1', agentName: 'dev-vsc' }] });
        await w.souls.onAgentActive();
        await w.souls.onAgentActive();
        assert.strictEqual(w.asks.length, 1, 'a profile switch is not a start');
        assert.strictEqual(w.store.read(), undefined, 'a dismissed notice recorded nothing');
        // A new window is a new start: the same data home, a fresh instance.
        const host = (w.souls as unknown as { _host: ConstructorParameters<typeof SoulsLinks>[1] })['_host'];
        const next = new SoulsLinks(w.store, host, 'linux', {}, w.hermesHome);
        await next.onAgentActive();
        assert.strictEqual(w.asks.length, 2, 'the next start asks again');
    });

    it('another window is running: nothing is asked and nothing is made', async () => {
        const w = windowOn({
            agents: [{ sessionProfileId: 'p1', agentName: 'dev-vsc' }],
            otherWindow: true,
        });
        await w.souls.onAgentActive();
        assert.deepStrictEqual(w.asks, []);
        assert.strictEqual(w.store.read(), undefined);
        assert.ok(w.logs.some(line => line.includes('another window')));
    });
});

describe('the first setup', () => {
    it('makes the folder, records it, links the root and every agent, and opens no tab', async () => {
        const hermesHome = hermesHomeWith(['dev-vsc', 'kitt']);
        const w = windowOn({
            agents: [
                { sessionProfileId: 'p1', agentName: 'dev-vsc' },
                { sessionProfileId: 'p2', agentName: 'kitt' },
            ],
            hermesHome,
        });
        w.user.answer = t('soulsAskChoose');
        w.user.pick = w.location;
        await w.souls.onAgentActive();

        assert.strictEqual(w.picks.length, 1);
        assert.strictEqual(w.picks[0].title, t('soulsFolderTitle'));
        assert.ok(w.picks[0].title.includes(SOULS_FOLDER), 'the title names the folder itself');
        assert.deepStrictEqual(
            w.picks[0].items.map(row => row.id),
            ['documents', 'choose'],
            'the vault rows plus Documents and Choose; there are no vaults in a temp home',
        );

        const folder = soulsDir(w.location);
        assert.ok(fs.existsSync(folder), 'the folder exists');
        assert.deepStrictEqual(fs.readdirSync(folder).sort(), [ROOT_LINK, profileLinkName('dev-vsc'), profileLinkName('kitt')].sort());
        assert.strictEqual(kindOf(path.join(folder, ROOT_LINK)).kind, 'link');
        assert.strictEqual(
            kindOf(path.join(folder, ROOT_LINK)).target,
            path.join(hermesHome, 'SOUL.md'),
        );
        assert.strictEqual(
            kindOf(path.join(folder, profileLinkName('kitt'))).target,
            path.join(hermesHome, 'profiles', 'kitt', 'SOUL.md'),
        );
        assert.deepStrictEqual(w.opened, [], 'no editor tabs on the first setup');
        assert.strictEqual(w.store.read()?.location, w.location);
        assert.strictEqual(w.store.read()?.links.length, 3);
        assert.ok(w.infos.some(line => line.includes(t('soulsCreated', 3, path.join(w.location, SOULS_FOLDER)))));
    });

    it('a chosen folder from the dialog is confirmed, and "Back" returns to the list', async () => {
        const w = windowOn({ agents: [{ sessionProfileId: 'p1', agentName: 'dev-vsc' }], hermesHome: hermesHomeWith(['dev-vsc']) });
        const confirmations: string[] = [];
        const choices = (w.souls as unknown as { _host: { choices: EditorChoices } })['_host'].choices;
        // The user: "Choose a folder…" twice, the OS dialog answering the same folder, and "Back" on
        // the first confirmation — then "Create here".
        choices.ask = async (message: string, actions: string[]) => {
            assert.ok(actions.length > 0);
            if (message === t('soulsAskMessage')) {
                return t('soulsAskChoose');
            }
            confirmations.push(message);
            return confirmations.length === 1 ? t('notesMirrorBack') : t('notesMirrorCreateHere');
        };
        w.user.pick = 'choose';
        w.user.folder = w.location;
        await w.souls.onAgentActive();
        assert.strictEqual(w.picks.length, 2, 'Back goes to the list again');
        assert.strictEqual(confirmations.length, 2);
        assert.ok(confirmations[0].includes(SOULS_FOLDER), 'the confirmation names the folder in full');
        assert.strictEqual(w.store.read()?.location, w.location, 'the second answer created it');
    });

    it('a profile with no SOUL.md yet gets no link, and is told once in the log', async () => {
        const hermesHome = hermesHomeWith([]);
        const w = windowOn({ agents: [{ sessionProfileId: 'p1', agentName: 'dev-vsc' }], hermesHome });
        w.user.answer = t('soulsAskChoose');
        w.user.pick = w.location;
        await w.souls.onAgentActive();
        const folder = soulsDir(w.location);
        assert.deepStrictEqual(fs.readdirSync(folder), [ROOT_LINK]);
        assert.ok(w.logs.some(line => line.includes(t('soulsNoSoul', 'dev-vsc'))));
    });

    it('the default profile is the root: one link, not two', async () => {
        const hermesHome = hermesHomeWith([]);
        fs.mkdirSync(path.join(hermesHome, 'profiles', 'default'), { recursive: true });
        fs.writeFileSync(path.join(hermesHome, 'profiles', 'default', 'SOUL.md'), 'default\n');
        const w = windowOn({ agents: [{ sessionProfileId: 'p1', agentName: 'default' }], hermesHome });
        w.user.answer = t('soulsAskChoose');
        w.user.pick = w.location;
        await w.souls.onAgentActive();
        assert.deepStrictEqual(fs.readdirSync(soulsDir(w.location)), [ROOT_LINK]);
    });
});

describe('a location that is recorded', () => {
    it('a new agent gets its link and its tab, once', async () => {
        const hermesHome = hermesHomeWith(['dev-vsc', 'kitt']);
        const w = windowOn({ agents: [{ sessionProfileId: 'p1', agentName: 'dev-vsc' }], hermesHome });
        w.user.answer = t('soulsAskChoose');
        w.user.pick = w.location;
        await w.souls.onAgentActive();
        assert.deepStrictEqual(w.opened, []);

        // The user adds an agent in Hermes, then talks to it: the link is made, and opened.
        w.agents.push({ sessionProfileId: 'p2', agentName: 'kitt' });
        w.agents.reverse();
        w.user.answer = undefined;
        const before = w.asks.length;
        await w.souls.onAgentActive();
        assert.strictEqual(w.asks.length, before, 'a recorded location is not asked about again');
        assert.strictEqual(
            kindOf(path.join(soulsDir(w.location), profileLinkName('kitt'))).target,
            path.join(hermesHome, 'profiles', 'kitt', 'SOUL.md'),
        );
        assert.deepStrictEqual(w.opened, [path.join(soulsDir(w.location), profileLinkName('kitt'))]);

        // The next connect: the link is there, so nothing happens at all.
        await w.souls.onAgentActive();
        assert.strictEqual(w.opened.length, 1, 'an existing link is not opened again');
    });

    it('a link that is there and points where it should is left alone', async () => {
        const hermesHome = hermesHomeWith(['dev-vsc']);
        const w = windowOn({ agents: [{ sessionProfileId: 'p1', agentName: 'dev-vsc' }], hermesHome });
        w.user.answer = t('soulsAskChoose');
        w.user.pick = w.location;
        await w.souls.onAgentActive();
        const logsBefore = w.logs.length;
        const report = w.souls.sync(w.store.read()!);
        assert.deepStrictEqual(report.created, []);
        assert.strictEqual(report.intact, 2);
        assert.deepStrictEqual(report.findings, []);
        assert.strictEqual(w.logs.length, logsBefore);
    });
});

describe('the rules that protect the user\'s files', () => {
    it('a real file where a link should stand is never touched', async () => {
        const hermesHome = hermesHomeWith(['dev-vsc']);
        const w = windowOn({ agents: [{ sessionProfileId: 'p1', agentName: 'dev-vsc' }], hermesHome });
        fs.mkdirSync(soulsDir(w.location), { recursive: true });
        const ours = path.join(soulsDir(w.location), profileLinkName('dev-vsc'));
        fs.writeFileSync(ours, 'mine\n');
        w.user.answer = t('soulsAskChoose');
        w.user.pick = w.location;
        await w.souls.onAgentActive();
        assert.strictEqual(fs.readFileSync(ours, 'utf-8'), 'mine\n');
        assert.strictEqual(kindOf(ours).kind, 'real');
        assert.ok(w.logs.some(line => line.includes(t('soulsRealEntry', profileLinkName('dev-vsc')))));
        assert.strictEqual(
            kindOf(path.join(soulsDir(w.location), ROOT_LINK)).kind,
            'link',
            'the other rows are still made',
        );
    });

    it('a link this extension did not make is reported, not adopted', async () => {
        const hermesHome = hermesHomeWith(['dev-vsc']);
        const w = windowOn({ agents: [{ sessionProfileId: 'p1', agentName: 'dev-vsc' }], hermesHome });
        fs.mkdirSync(soulsDir(w.location), { recursive: true });
        const foreignTarget = path.join(w.location, 'elsewhere.md');
        fs.writeFileSync(foreignTarget, 'not a soul\n');
        const link = path.join(soulsDir(w.location), ROOT_LINK);
        fs.symlinkSync(foreignTarget, link, 'file');
        w.user.answer = t('soulsAskChoose');
        w.user.pick = w.location;
        await w.souls.onAgentActive();
        assert.strictEqual(kindOf(link).target, foreignTarget, 'the link still points where it did');
        assert.ok(w.logs.some(line => line.includes(t('soulsNotOurs', ROOT_LINK))));
    });

    it('a link whose SOUL went away is left standing, and nothing is deleted', async () => {
        const hermesHome = hermesHomeWith(['dev-vsc']);
        const w = windowOn({ agents: [{ sessionProfileId: 'p1', agentName: 'dev-vsc' }], hermesHome });
        w.user.answer = t('soulsAskChoose');
        w.user.pick = w.location;
        await w.souls.onAgentActive();
        fs.rmSync(path.join(hermesHome, 'profiles', 'dev-vsc', 'SOUL.md'));
        const report = w.souls.sync(w.store.read()!);
        const link = path.join(soulsDir(w.location), profileLinkName('dev-vsc'));
        assert.strictEqual(kindOf(link).kind, 'link', 'the link is still there');
        assert.strictEqual(report.intact, 2, 'it is still ours and still counted');
    });

    it('nothing is ever removed from the folder', async () => {
        const hermesHome = hermesHomeWith(['dev-vsc']);
        const w = windowOn({ agents: [{ sessionProfileId: 'p1', agentName: 'dev-vsc' }], hermesHome });
        w.user.answer = t('soulsAskChoose');
        w.user.pick = w.location;
        await w.souls.onAgentActive();
        const folder = soulsDir(w.location);
        const extra = path.join(folder, 'a note I wrote.md');
        fs.writeFileSync(extra, 'mine\n');
        const before = fs.readdirSync(folder).sort();
        w.souls.sync(w.store.read()!);
        assert.deepStrictEqual(fs.readdirSync(folder).sort(), before);
        assert.ok(fs.existsSync(extra));
    });
});
