"""settings.outgoing_check: a reply the operator's check refuses is never queued or sent."""
import subprocess

import pytest

from conftest import PHONE
from toucan.config import Refused

REFUSAL = 'outgoing-check: not sent; 1 problem(s) for a plain reader:\n  leak: "on the build box"'


def checker(world, code, out=''):
    calls = []

    def call(argv, text, timeout):
        calls.append((argv, text))
        if isinstance(code, Exception):
            raise code
        return subprocess.CompletedProcess(argv, code, out, '')
    world.fx.call = call
    world.cfg['settings']['outgoing_check'] = '~/bin/outgoing-check --strict'
    return calls


def claimed(world, teams=False):
    world.seed()
    req = world.request(teams=teams)
    return req, world.app.claim([req], 'project-a')


def test_off_by_default(world):
    req, claim = claimed(world)
    world.fx.call = lambda *a: pytest.fail('no check is configured')
    world.app.deliver(req, claim, text='Your invoice is on the test site now.', keep_open=True)
    assert len(world.sends) == 1


def test_whatsapp_reply_goes_through_the_check(world):
    req, claim = claimed(world)
    calls = checker(world, 0, 'outgoing-check: ok (plain reader)')
    world.app.deliver(req, claim, text='Your invoice is on the test site now.', keep_open=True)
    [(argv, text)] = calls
    assert argv[1:] == ['--strict', '--channel', 'whatsapp', '--whatsapp', PHONE] and not argv[0].startswith('~')
    assert text == 'Your invoice is on the test site now.' and len(world.sends) == 1


def test_refused_reply_is_not_queued(world):
    req, claim = claimed(world)
    checker(world, 1, REFUSAL)
    with pytest.raises(Refused, match='leak.*\n.*Nothing was queued'):
        world.app.deliver(req, claim, text='Tested on the build box.', keep_open=True)
    assert world.sends == [] and world.app.rows('SELECT * FROM outbox') == []


def test_bot_reply_is_checked_by_the_bot_dry_run(world):
    next(r for r in world.cfg['routes'] if r['name'] == 'group')['post_as_bot'] = True
    req, claim = claimed(world, teams=True)
    calls = checker(world, 2, REFUSAL)
    with pytest.raises(Refused, match='leak'):
        world.app.deliver(req, claim, text='Tested on the build box.', keep_open=True)
    [(argv, _)] = calls
    assert argv[:3] == ['toucan-bot', 'send', '--conversation'] and argv[-3:] == ['--dry-run', '--text', 'Tested on the build box.']
    assert world.sends == []


@pytest.mark.parametrize('error', [FileNotFoundError('outgoing-check'), subprocess.TimeoutExpired('outgoing-check', 30)])
def test_a_check_that_cannot_run_holds_the_reply(world, error):
    req, claim = claimed(world)
    checker(world, error)
    with pytest.raises(Refused, match='could not run'):
        world.app.deliver(req, claim, text='Your invoice is on the test site now.', keep_open=True)
    assert world.sends == []


def test_escalations_to_the_owner_are_not_checked(world):
    req, claim = claimed(world)
    calls = checker(world, 1, REFUSAL)
    world.app.deliver(req, claim, text='Which build box should this go on?', escalation=True)
    assert calls == []
