import * as assert from 'assert';
import { otherAgentTip } from '../../host/chat/peerExchange';

const SCRIPT = '/opt/ext/packaging/tools/create-inbox.py';

describe('the tip for another AI agent in the window', () => {
    it('names the agent and the exact command, addressed to this profile', () => {
        assert.strictEqual(
            otherAgentTip(SCRIPT, 'dev-vsc', ['Claude Code'], []),
            '\nThis window also runs Claude Code. If the user could use it, propose an inbox: ' +
            `python3 ${SCRIPT} "Claude Code" --to dev-vsc`
        );
    });

    it('says nothing when no other agent is detected', () => {
        assert.strictEqual(otherAgentTip(SCRIPT, 'dev-vsc', [], ['CC']), '');
    });

    it('says nothing for an agent that already has its inbox', () => {
        assert.strictEqual(otherAgentTip(SCRIPT, 'dev-vsc', ['Claude Code'], ['claude code']), '');
    });

    it('skips the agent that has one and tips the one that does not', () => {
        const tip = otherAgentTip(SCRIPT, 'dev-vsc', ['Claude Code', 'Cline'], ['Claude Code']);
        assert.ok(tip.includes('This window also runs Cline.'));
        assert.ok(!tip.includes('Claude Code.'));
    });
});
