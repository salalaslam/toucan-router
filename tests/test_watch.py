"""Watch routes: every message in their chats is stored as context, and Toucan never acts on them."""
import json
import sqlite3

import pytest

from conftest import OTHER, PHONE
from toucan import ledger
from toucan.cli import main
from toucan.config import Refused, ValidationError, load
from toucan.core import App
from test_ledger import setup as ledger_setup

WA_ACT = 'mode = "act"\nrequesters = ["alice"]\n'
GROUP_ACT = 'mode = "act"\nreply_via_whatsapp = true\n'


def configure(world, text):
    world.config_path.write_text(text)
    world.cfg = load(world.config_path)
    world.app = App(world.cfg, world.db, world.fx, world.paths)


def watching(world, bare=False):
    """Both routes in watch mode. bare: without the requesters, thread and active_from that acting needs."""
    text = world.config_text.replace(WA_ACT, 'mode = "watch"\nrequesters = ["alice"]\n', 1).replace(GROUP_ACT, 'mode = "watch"\n', 1)
    if bare:
        for line in ('thread = "project-a"\n', 'requesters = ["alice"]\n', 'requesters = ["alice", "other"]\n',
                     'active_from = "2026-10-17T00:00:00+00:00"\n', 'active_from = "2026-10-17T00:00:00+05:00"\n'):
            text = text.replace('\n' + line, '\n')
    return text


def cli(world, monkeypatch, capsys, *args):
    monkeypatch.setenv('TOUCAN_CONFIG', str(world.config_path))
    capsys.readouterr()
    code = main(list(args), effects=world.fx, paths=world.paths)
    return code, capsys.readouterr()


def test_watch_route_stores_every_message_and_acts_on_none(world, monkeypatch, capsys):
    text = watching(world, bare=True).replace('[settings]\n', '[settings]\ntranscribe = "transcribe-test"\n', 1)
    configure(world, text)
    route = next(r for r in world.cfg['routes'] if r['name'] == 'alice-whatsapp')
    assert route['requesters'] == [] and route['thread'] is None
    world.seed()
    world.wa('ask', text='Please fix the login page')
    world.wa('stranger', sender='999999@lid', text='Who is this?')
    world.wa('note', sender='15550000003@s.whatsapp.net', text='', display_text='[Audio]', media_type='audio')
    world.wa('mine', sender=None, from_me=1, text='Earlier reply')
    world.team('team-ask', text='Can someone check the build?')
    world.team('team-other', sender='other-entra', text='Release is Friday')
    for _ in range(2):
        report = world.app.sync()
        assert report['created'] == [] and report['wakes'] == []
        world.advance(60)
    assert world.app.rows('SELECT * FROM requests') == []
    assert world.hooks() == [] and world.sends == []
    assert not [a for a in world.alerts() if a['key'].startswith('identity:')]
    stored = {m['msg_id']: m for m in world.app.rows('SELECT * FROM messages')}
    assert set(stored) == {'ask', 'stranger', 'note', 'mine', 'team-ask', 'team-other'}
    assert all(m['deferred_cutoff'] is None for m in stored.values())
    # Voice notes from anyone on a watch route are transcribed, not only from requesters.
    assert 'Please check the invoice' in stored['note']['text']
    assert world.app.inbox('project-a') == []

    code, out = cli(world, monkeypatch, capsys, 'status', '--json')
    assert code == 0
    assert [(w['route'], w['messages_24h']) for w in json.loads(out.out)['watching']] == [('alice-whatsapp', 4), ('group', 2)]

    code, out = cli(world, monkeypatch, capsys, 'messages', '--route', 'alice-whatsapp')
    assert code == 0
    lines = out.out.splitlines()
    assert lines[0].endswith('  Alice Example') and lines[1] == '| Please fix the login page'
    assert '| Who is this?' in lines and any(line.endswith('  toucan') for line in lines)
    assert any(line.startswith('| [audio') for line in lines)
    code, out = cli(world, monkeypatch, capsys, 'messages', '--route', 'group', '--since', '1h', '--json')
    found = json.loads(out.out)
    assert code == 0 and [m['text'] for m in found] == ['Can someone check the build?', 'Release is Friday']
    assert found[0]['sender'] == 'Alice Example' and found[0]['ts'] <= found[1]['ts']
    assert cli(world, monkeypatch, capsys, 'messages', '--route', 'missing')[0] == 2
    assert world.sends == []


def test_reply_send_react_and_import_refuse_a_watch_route(world, monkeypatch, capsys):
    world.seed()
    req = world.request()
    claim = world.app.claim([req], 'project-a')
    configure(world, watching(world))
    monkeypatch.setenv('TOUCAN_DB', str(world.db_path))
    attempts = [
        ('reply', str(req), '--claim', claim, '--thread', 'project-a', '--final', '--text', 'Fixed'),
        ('send', '--route', 'alice-whatsapp', '--thread', 'project-a', '--chat', PHONE, '--text', 'Hello'),
        ('import-pending', '--route', 'alice-whatsapp', '--since', '2026-10-01T00:00:00+00:00'),
    ]
    for argv in attempts:
        code, out = cli(world, monkeypatch, capsys, *argv)
        assert code == 3 and 'watch mode' in out.err
    with pytest.raises(Refused, match='watch mode'):
        world.app.react(req, claim, 'eyes')
    assert world.sends == [] and world.app.rows('SELECT * FROM outbox') == []
    assert [r['id'] for r in world.app.rows('SELECT id FROM requests')] == [req]


@pytest.mark.parametrize('extra', ['post_as_bot = true', 'reply_to = "alice"', 'reply_via_whatsapp = true',
                                   'owner_reply_closes = true', 'stage_reactions = true', 'quote_replies = true',
                                   'router = "shadow"', 'send_threads = ["project-a"]'])
def test_watch_route_refuses_options_that_act(world, extra):
    text = watching(world).replace('mode = "watch"\nrequesters = ["alice"]\n',
                                   f'mode = "watch"\nrequesters = ["alice"]\n{extra}\n', 1)
    with pytest.raises(ValidationError, match=extra.split()[0] + '.*only apply when Toucan acts'):
        configure(world, text)


def test_email_routes_cannot_watch(world):
    text = world.config_text + '''
[[routes]]
name = "mail"
source = "email"
chats = ["support@example.com"]
mode = "watch"
'''
    with pytest.raises(ValidationError, match='watch mode is for WhatsApp and Teams'):
        configure(world, text)


def test_switching_back_to_act_keeps_the_watched_backlog_as_context(world):
    configure(world, watching(world))
    world.seed()
    world.advance(60)
    during = world.now - 30
    world.wa('watched')
    world.team('incomplete', sender=None)
    with sqlite3.connect(world.paths.bot_db) as db:
        db.execute("UPDATE messages SET ts=NULL WHERE id='incomplete'")
    assert world.app.sync()['created'] == []
    world.advance(60)
    configure(world, world.config_text)  # back to act
    # A WhatsApp message sent while watching that reaches the archive only now, and the Teams
    # message whose creation time and sender only now arrive: both are from the watched period.
    world.wa('delivered-late', ts=during)
    world.team('incomplete', ts=during)
    assert world.app.sync()['created'] == []
    world.advance(60)
    world.wa('after-switch')
    created = world.app.sync()['created']
    assert len(created) == 1
    assert world.app.rows('SELECT m.msg_id FROM requests r JOIN messages m ON m.id=r.message_id') == [{'msg_id': 'after-switch'}]


def test_ledger_leaves_out_watch_routes(world):
    ledger_setup(world)
    since = world.now
    configure(world, world.config_path.read_text().replace('mode = "act"\nrequesters = ["other"]',
                                                           'mode = "watch"\nrequesters = ["other"]', 1))
    world.wa('bob-says', chat_jid=OTHER, sender=OTHER, text='Sprint 1.2 is ready for review')
    world.app.sync()
    assert world.app.rows("SELECT 1 FROM messages WHERE msg_id='bob-says'")
    assert [i for i in ledger.timeline(world.app, 'project-a', since - 60, github=False) if i['direction'] == 'in'] == []
