import concurrent.futures
import json
import json
import subprocess
import threading

import pytest

from toucan.cli import main
from toucan.config import Refused, ValidationError, load
from toucan.core import App
from toucan.storage import connect
from conftest import OTHER, OWNER, PHONE


def test_concurrent_claims_exactly_one_wins_and_batch_is_atomic(world):
    world.seed()
    first = world.request('first')
    second = world.request('second')
    barrier = threading.Barrier(2)

    def worker():
        db = connect(world.db_path)
        try:
            app = App(world.cfg, db, world.fx, world.paths)
            barrier.wait()
            try:
                return app.claim([first, second], 'project-a')
            except Refused:
                return None
        finally:
            db.close()

    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: worker(), range(2)))
    winners = [r for r in results if r]
    assert len(winners) == 1
    assert {world.app.get(r)['claim_id'] for r in (first, second)} == set(winners)
    third = world.request('third')
    with pytest.raises(Refused):
        world.app.claim([third, first], 'project-a')
    assert world.app.get(third)['state'] == 'new'


def test_release_invalidates_claim_and_allows_rewake(world):
    world.seed()
    req = world.request()
    old = world.app.claim([req], 'project-a')
    world.app.transition(req, old, 'release')
    world.advance(15 * 60)
    assert world.app.sync()['wakes']
    current = world.app.claim([req], 'project-a')
    with pytest.raises(Refused, match='current claim'):
        world.app.deliver(req, old, text='Wrong claim')
    assert not world.sends
    with pytest.raises(Refused, match='thread'):
        world.app.deliver(req, current, text='Wrong thread', thread='another')
    world.app.transition(req, current, 'done', 'Fixed')
    assert world.app.get(req)['done_note'] == 'Fixed'
    world.app.transition(req, current, 'close', 'No reply needed')
    assert world.app.get(req)['close_reason'] == 'No reply needed'


def test_whatsapp_text_explicit_frozen_jid_and_keep_open(world):
    world.seed()
    req = world.request()
    claim = world.app.claim([req], 'project-a')
    world.cfg['people']['alice']['whatsapp'] = ['15550000003@s.whatsapp.net']
    world.app.deliver(req, claim, text='Resolved', keep_open=True)
    assert world.sends == [['wacli', '--json', 'send', 'text', '--to', PHONE, '--message', 'Resolved']]
    assert world.app.get(req)['state'] == 'claimed'
    delivered = world.app.rows("SELECT detail_json FROM events WHERE kind='delivered' ORDER BY id DESC")[0]
    assert json.loads(delivered['detail_json'])['keep_open'] is True
    result = world.app.deliver(req, claim, text='Final answer')
    assert result['external_id'] == 'sent-id'
    assert world.app.get(req)['state'] == 'closed'
    assert world.app.get(req)['close_reason'] == 'replied'
    with pytest.raises(Refused):
        world.app.deliver(req, claim, text='Duplicate')
    assert len(world.sends) == 2


def test_file_send_uses_caption_and_validates_before_outbox(world):
    world.seed()
    req = world.request()
    claim = world.app.claim([req], 'project-a')
    with pytest.raises(ValidationError):
        world.app.deliver(req, claim, file=world.root / 'absent')
    assert not world.app.rows('SELECT * FROM outbox')
    file = world.root / 'proof.txt'
    file.write_text('Proof')
    world.app.deliver(req, claim, file=file, caption='Evidence')
    assert world.sends == [['wacli', '--json', 'send', 'file', '--to', PHONE, '--file', str(file), '--caption', 'Evidence']]


def test_nonzero_sender_does_not_advance_request_and_can_be_retried(world):
    world.seed()
    req = world.request()
    claim = world.app.claim([req], 'project-a')
    world.send_result = subprocess.CompletedProcess([], 1, '', 'disconnected')
    with pytest.raises(RuntimeError, match='wacli failed'):
        world.app.deliver(req, claim, text='Answer')
    assert world.app.get(req)['state'] == 'claimed'
    out = world.app.rows('SELECT * FROM outbox')[0]
    assert out['state'] == 'failed' and out['error'] == 'disconnected'
    world.send_result = subprocess.CompletedProcess([], 0, '{}', '')
    world.app.deliver(req, claim, text='Answer')
    assert world.app.get(req)['state'] == 'closed'


@pytest.mark.parametrize('state', ['sent', 'pending', 'sending', 'uncertain', 'failed'])
def test_rate_limit_counts_each_live_delivery_state_per_recipient(world, state):
    world.seed()
    first, second = world.request('first'), world.request('second')
    claim = world.app.claim([first, second], 'project-a')
    world.cfg['settings']['rate_per_hour'] = 1
    world.app.deliver(first, claim, text='Answer')
    world.db.execute('UPDATE outbox SET state=?', (state,))
    if state == 'failed':  # a failed attempt reached nobody, so it does not count
        world.app.deliver(second, claim, text='Allowed')
        assert len(world.sends) == 2
        return
    with pytest.raises(Refused, match='rate limit'):
        world.app.deliver(second, claim, text='Too many')
    assert len(world.sends) == 1
    world.advance(3601)
    world.app.deliver(second, claim, text='Allowed now')
    assert len(world.sends) == 2


def test_crash_after_sending_becomes_uncertain_and_never_resends(world):
    world.seed()
    req = world.request()
    claim = world.app.claim([req], 'project-a')
    world.send_error = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        world.app.deliver(req, claim, text='Possibly delivered')
    assert world.app.rows('SELECT state FROM outbox') == [{'state': 'sending'}]
    assert world.app.get(req)['state'] == 'claimed'
    world.advance(121)
    world.app.sync()
    world.app.sync()
    assert world.app.rows('SELECT state FROM outbox') == [{'state': 'uncertain'}]
    assert len(world.sends) == 1
    assert world.alerts()[0]['key'].startswith('uncertain:')
    with pytest.raises(Refused, match='uncertain'):
        world.app.deliver(req, claim, text='No automatic or accidental duplicate')
    assert len(world.sends) == 1


def test_timeout_is_uncertain_rather_than_safe_to_retry(world):
    world.seed()
    req = world.request()
    claim = world.app.claim([req], 'project-a')
    world.send_error = subprocess.TimeoutExpired(['wacli'], 120)
    with pytest.raises(RuntimeError, match='uncertain'):
        world.app.deliver(req, claim, text='Answer')
    assert world.app.rows('SELECT state FROM outbox') == [{'state': 'uncertain'}]


def test_teams_reply_goes_to_askers_whatsapp(world):
    world.seed()
    req = world.request(teams=True)
    claim = world.app.claim([req], 'project-a')
    world.app.deliver(req, claim, text='Finished the fix')
    assert world.sends == [['wacli', '--json', 'send', 'text', '--to', PHONE, '--message', 'Finished the fix']]
    assert world.app.get(req)['state'] == 'closed'


def test_teams_reply_on_bot_route_posts_in_the_chat_as_toucan(world):
    next(r for r in world.cfg['routes'] if r['name'] == 'group')['post_as_bot'] = True
    world.send_result = subprocess.CompletedProcess([], 0, '{"conversation_id": "group:chat", "activity_id": "1730"}', '')
    world.seed()
    req = world.request(teams=True)
    claim = world.app.claim([req], 'project-a')
    assert world.app.deliver(req, claim, text='Finished the fix')['external_id'] == '1730'
    assert world.sends == [['toucan-bot', '--json', 'send', '--conversation', 'group:chat', '--text', 'Finished the fix']]
    assert world.app.rows('SELECT source, kind, to_chat FROM outbox') == [
        {'source': 'teams-bot', 'kind': 'send', 'to_chat': 'group:chat'}]
    assert world.app.get(req)['state'] == 'closed'


@pytest.mark.parametrize('teams,mode,bot', [(False, 'act', False), (True, 'act', False), (True, 'draft', True)])
def test_reaction_refuses_routes_that_cannot_post_as_bot(world, teams, mode, bot):
    route = next(r for r in world.cfg['routes'] if r['name'] == ('group' if teams else 'alice-whatsapp'))
    route.update(mode=mode, post_as_bot=bot)
    world.seed()
    req = world.request(teams=teams)
    claim = world.app.claim([req], 'project-a')
    with pytest.raises(Refused, match='Teams act route with post_as_bot'):
        world.app.react(req, claim, 'eyes')
    assert world.sends == []
    assert world.app.rows("SELECT * FROM events WHERE kind LIKE 'reaction_%'") == []


@pytest.mark.parametrize('claim,thread', [(None, None), ('', None), ('wrong', None), ('current', 'wrong')])
def test_reaction_requires_current_claim_and_checks_thread(world, claim, thread):
    next(r for r in world.cfg['routes'] if r['name'] == 'group')['post_as_bot'] = True
    world.seed()
    req = world.request(teams=True)
    current = world.app.claim([req], 'project-a')
    with pytest.raises(Refused, match='claim|thread'):
        world.app.react(req, current if claim == 'current' else claim, 'eyes', thread=thread)
    assert world.sends == []


def test_react_cli_targets_trigger_or_override_and_logs_without_closing(world, monkeypatch, capsys):
    world.config_path.write_text(world.config_text.replace('\nsource = "teams"\n', '\nsource = "teams"\npost_as_bot = true\n'))
    monkeypatch.setenv('TOUCAN_CONFIG', str(world.config_path))
    monkeypatch.setenv('TOUCAN_DB', str(world.db_path))
    world.seed()
    req = world.request('1730', teams=True)
    claim = world.app.claim([req], 'project-a')
    base = ['react', str(req), '--claim', claim, '--thread', 'project-a', '--json']
    assert main([*base, '--emoji', 'eyes'], effects=world.fx, paths=world.paths) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == dict(request=req, conversation_id='group:chat', message_id='1730', emoji='eyes', removed=False)
    world.app.transition(req, claim, 'done', 'Work finished')
    assert main([*base, '--message', '1731', '--emoji', 'check', '--remove'], effects=world.fx, paths=world.paths) == 0
    assert json.loads(capsys.readouterr().out)['removed']
    assert world.sends == [
        ['toucan-bot', '--json', 'react', '--conversation', 'group:chat', '--message', '1730', '--emoji', 'eyes'],
        ['toucan-bot', '--json', 'react', '--conversation', 'group:chat', '--message', '1731', '--emoji', 'check', '--remove']]
    assert world.app.get(req)['state'] == 'done'
    assert world.app.rows('SELECT * FROM outbox') == []
    assert main(['log', '--request', str(req), '--json'], effects=world.fx, paths=world.paths) == 0
    events = [e for e in json.loads(capsys.readouterr().out) if e['kind'].startswith('reaction_')]
    assert [e['kind'] for e in events] == ['reaction_pending', 'reaction_added', 'reaction_pending', 'reaction_removed']
    assert json.loads(events[-1]['detail_json']) == dict(conversation_id='group:chat', message_id='1731', emoji='check', removed=True)


@pytest.mark.parametrize('interrupted', [False, True])
def test_reaction_failure_is_logged_without_closing_or_retrying(world, interrupted):
    next(r for r in world.cfg['routes'] if r['name'] == 'group')['post_as_bot'] = True
    world.seed()
    req = world.request(teams=True)
    claim = world.app.claim([req], 'project-a')
    world.send_result = subprocess.CompletedProcess([], 1, '', 'HTTP 404: message deleted')
    if interrupted:
        world.send_error = subprocess.TimeoutExpired(['toucan-bot'], 120)
    with pytest.raises(RuntimeError, match='uncertain' if interrupted else 'inspect request log'):
        world.app.react(req, claim, 'eyes')
    assert len(world.sends) == 1 and world.app.get(req)['state'] == 'claimed'
    events = world.app.rows("SELECT kind,detail_json FROM events WHERE kind LIKE 'reaction_%'")
    assert [e['kind'] for e in events] == ['reaction_pending', 'reaction_uncertain' if interrupted else 'reaction_failed']
    if not interrupted:
        assert json.loads(events[-1]['detail_json'])['error'] == 'HTTP 404: message deleted'


def test_teams_reply_without_asker_whatsapp_becomes_owner_draft_then_owner_post_closes(world):
    world.cfg['people']['alice']['whatsapp'] = []
    world.seed()
    req = world.request(teams=True)
    claim = world.app.claim([req], 'project-a')
    # An earlier owner message and messages by other people do not acknowledge a draft.
    world.team('old-owner', sender='owner-entra', ts=world.now - 1)
    world.app.deliver(req, claim, text='Finished the fix')
    assert world.sends == [['wacli', '--json', 'send', 'text', '--to', OWNER, '--message',
                            'Draft for group:chat → reply to Alice Example:\n\nFinished the fix']]
    assert world.app.get(req)['state'] == 'done'
    assert world.app.rows('SELECT kind FROM outbox') == [{'kind': 'draft'}]
    world.advance(1)
    world.team('not-owner', sender='other-entra')
    world.app.sync()
    assert world.app.get(req)['state'] == 'done'
    world.team('owner-post', sender='owner-entra')
    world.app.sync()
    assert world.app.get(req)['state'] == 'closed'
    assert world.app.get(req)['close_reason'] == 'owner posted'


def test_whatsapp_draft_stays_done_until_manually_closed(world):
    world.seed()
    world.cfg['routes'][0]['mode'] = 'draft'
    req = world.request()
    claim = world.app.claim([req], 'project-a')
    file = world.root / 'reply.txt'
    file.write_text('Answer')
    world.app.deliver(req, claim, file=file, caption='A document')
    assert world.sends[0][5] == OWNER
    assert world.sends[0][-1] == 'Draft for WhatsApp: Alice → reply to Alice Example:\n\nA document'
    assert world.app.get(req)['state'] == 'done'
    world.advance(1)
    world.wa('owner', from_me=1, sender=None)
    world.app.sync()
    assert world.app.get(req)['state'] == 'done'
    world.app.transition(req, claim, 'close', 'Delivered manually')
    assert world.app.get(req)['state'] == 'closed'


def test_escalation_sends_owner_excerpt_and_waits_for_answer(world):
    world.seed()
    world.wa('long', text='x' * 600)
    req = world.app.sync()['created'][0]
    claim = world.app.claim([req], 'project-a')
    world.app.deliver(req, claim, text='Need your decision', escalation=True)
    assert world.sends == [['wacli', '--json', 'send', 'text', '--to', OWNER, '--message',
                            f'*T{req}* · project-a · Alice Example\nWants: ' + 'x' * 99 + '…\nDecide: Need your decision\n'
                            f'Reply "T{req} your answer", quote this, or "more"']]
    row = world.app.get(req)
    assert (row['state'], row['closed_at'], row['claim_id']) == ('escalated', None, None)
    assert world.app.rows('SELECT kind FROM outbox') == [{'kind': 'escalation'}]


def escalate(world):
    world.seed()
    req = world.request()
    world.app.deliver(req, world.app.claim([req], 'project-a'), text='Need your decision', escalation=True)
    # wacli's own copy of the escalation, under the ID that send returned
    world.wa('sent-id', chat_jid=OWNER, sender=None, from_me=1, text='Escalation from thread project-a: ...')
    world.advance(3 * 60)
    return req


def owner_says(world, msg_id, text, **values):
    world.wa(msg_id, chat_jid=OWNER, sender=OWNER, sender_name='Example Owner', text=text, **values)
    world.advance(3 * 60)
    return world.app.sync()


def test_owner_answer_reopens_escalation_wakes_thread_and_allows_reply(world):
    req = escalate(world)
    result = owner_says(world, 'answer', 'send it')
    assert result['answers'] == [req] and world.hooks()[-1]['thread'] == 'project-a'
    assert world.app.get(req)['state'] == 'new'
    answers = [m for m in world.app.inbox('project-a') if m['answers_request']]
    assert [(m['text'], m['answers_request'], m['chat']) for m in answers] == [('send it', req, OWNER)]
    world.app.deliver(req, world.app.claim([req], 'project-a'), text='Done')
    assert world.sends[-1][5] == PHONE and world.app.get(req)['state'] == 'closed'
    assert owner_says(world, 'late', 'thanks')['answers'] == []


def test_unquoted_answer_after_other_outbound_goes_to_the_only_open_escalation(world):
    req = escalate(world)
    world.wa('report', chat_jid=OWNER, sender=None, from_me=1, text='The report is ready to forward')
    assert owner_says(world, 'other-quote', 'nice', quoted_msg_id='report')['answers'] == []
    assert world.app.get(req)['state'] == 'escalated'
    assert owner_says(world, 'answer', 'send this to him')['answers'] == [req]
    assert world.app.get(req)['state'] == 'new'


def test_unquoted_answer_with_several_open_escalations_asks_once_and_waits_for_a_quote(world):
    first = escalate(world)
    second = world.request('second')
    world.send_result = subprocess.CompletedProcess([], 0, '{"data":{"MsgID":"second-id"}}', '')
    world.app.deliver(second, world.app.claim([second], 'project-a'), text='Second decision', escalation=True)
    world.wa('second-id', chat_jid=OWNER, sender=None, from_me=1, text='Escalation 2')
    world.wa('bot', chat_jid=OWNER, sender=None, from_me=1, text='Which items are sold out?')
    assert owner_says(world, 'stock', '3, 14')['answers'] == []
    assert not world.db.execute("SELECT 1 FROM messages WHERE msg_id='stock'").fetchone()
    # Not an alert that repeats: one line asking which card, sent once.
    assert world.alerts() == []
    assert world.sends[-1][5:] == [OWNER, '--message', f'Which card is that for? Send it again starting with the ID: T{first}, T{second}.']
    asked = len(world.sends)
    world.advance(3 * 60)
    world.app.sync()
    assert len(world.sends) == asked
    assert owner_says(world, 'quoted', 'send it', quoted_msg_id='sent-id')['answers'] == [first]
    assert world.app.get(second)['state'] == 'escalated'


def test_unquoted_forwards_and_bare_documents_are_not_answers(world):
    req = escalate(world)
    assert owner_says(world, 'fwd', 'Two notes alongside the five answers', is_forwarded=1)['answers'] == []
    assert owner_says(world, 'pdf', '', media_type='document', filename='report.pdf')['answers'] == []
    assert world.app.get(req)['state'] == 'escalated' and world.alerts() == []
    assert owner_says(world, 'file', '', media_type='document', filename='spec.pdf', quoted_msg_id='sent-id')['answers'] == [req]


def test_resume_needs_owner_to_have_written_in_the_owner_thread_since_the_escalation(world):
    req = escalate(world)
    world.t3('before', world.now - 3600, 'unrelated')
    world.t3('wake', world.now, 'Toucan woke you', created_by='agent')
    world.t3('compact', world.now, '/compact')
    with pytest.raises(Refused, match='not written'):
        world.app.resume(req, 'project-a')
    world.t3('go', world.now + 1, 'go ahead, send it')
    result = world.app.resume(req, 'project-a')
    assert result['owner_said'] == ['go ahead, send it']
    world.app.deliver(req, result['claim_id'], text='Done')
    assert world.app.get(req)['state'] == 'closed'
    with pytest.raises(Refused, match='only an escalated'):
        world.app.resume(req, 'project-a')


def test_follow_up_answer_rewakes_claimed_request(world):
    req = escalate(world)
    owner_says(world, 'answer', 'send it')
    claim = world.app.claim([req], 'project-a')
    world.advance(15 * 60)
    assert owner_says(world, 'change', 'actually say tomorrow')['answers'] == [req]
    assert world.app.get(req)['claim_id'] == claim
    assert world.hooks()[-1]['count'] == 1


def test_answer_matches_escalation_text_when_send_returned_no_id(world):
    world.send_result = subprocess.CompletedProcess([], 0, 'not json', '')
    world.seed()
    req = world.request()
    world.app.deliver(req, world.app.claim([req], 'project-a'), text='Need your decision', escalation=True)
    body = world.app.rows('SELECT text FROM outbox')[0]['text']
    world.wa('wa-copy', chat_jid=OWNER, sender=None, from_me=1, text=body)
    assert owner_says(world, 'answer', 'close it')['answers'] == [req]


@pytest.mark.parametrize('teams', [False, True])
def test_import_pending_reads_history_and_skips_already_answered(world, teams):
    message = world.team if teams else world.wa
    message('answered', ts=world.now - 1000)
    owner_kwargs = {'sender': 'owner-entra'} if teams else {'sender': None, 'from_me': 1}
    message('reply', ts=world.now - 900, **owner_kwargs)
    message('pending', ts=world.now - 800)
    message('unknown', sender='unapproved-entra' if teams else '15550000003@s.whatsapp.net', ts=world.now - 700)
    route = 'group' if teams else 'alice-whatsapp'
    world.seed()
    created = world.app.import_pending(route, world.now - 1100)
    assert len(created) == 1
    req = world.app.get(created[0])
    m = world.db.execute('SELECT msg_id FROM messages WHERE id=?', (req['message_id'],)).fetchone()
    assert m['msg_id'] == 'pending'
    assert world.app.import_pending(route, world.now - 1100) == []


@pytest.mark.parametrize('claim', [None, '', 'wrong'])
def test_delivery_requires_current_claim_even_at_application_boundary(world, claim):
    world.seed()
    req = world.request()
    with pytest.raises(Refused, match='claim'):
        world.app.deliver(req, claim, text='Must not send')
    assert world.sends == []
    assert world.app.rows('SELECT * FROM outbox') == []


def test_owner_reply_in_chat_stands_toucan_down_until_it_has_sent(world):
    route = next(r for r in world.cfg['routes'] if r['name'] == 'group')
    route['owner_reply_closes'] = True
    route['post_as_bot'] = True
    world.send_result = subprocess.CompletedProcess([], 0, '{"conversation_id": "group:chat", "activity_id": "1"}', '')
    world.seed()
    answered = world.request('answered', teams=True)
    world.advance(1)
    world.team('owner-answer', sender='owner-entra')
    world.app.sync()
    assert world.app.get(answered)['state'] == 'closed'
    assert world.app.get(answered)['close_reason'] == 'owner replied'
    # Once Toucan has replied, a later owner message leaves the request alone.
    world.advance(1)
    promised = world.request('promised', teams=True)
    claim = world.app.claim([promised], 'project-a')
    world.app.deliver(promised, claim, text='On it', promise='fix it', due=world.now + 2 * 3600)
    world.advance(1)
    world.team('owner-thanks', sender='owner-entra')
    world.app.sync()
    assert world.app.get(promised)['state'] == 'claimed'


def test_reply_to_route_sends_every_reply_to_that_person_with_the_prefix(world):
    group = '120363000000000001@g.us'
    world.config_path.write_text(world.config_text + f'''
[[routes]]
name = "client-group"
source = "whatsapp"
chats = ["{group}"]
thread = "project-a"
mode = "act"
reply_to = "other"
reply_prefix = "Automated reply."
requesters = ["alice"]
active_from = "2026-10-17T00:00:00+05:00"
''')
    world.cfg = load(world.config_path)
    world.app = App(world.cfg, world.db, world.fx, world.paths)
    world.seed()
    world.wa('in-group', chat_jid=group)
    req = world.app.sync()['created'][0]
    claim = world.app.claim([req], 'project-a')
    world.app.deliver(req, claim, text='The answer')
    world.app.send('client-group', 'project-a', text='A follow-up')
    assert world.sends == [['wacli', '--json', 'send', 'text', '--to', OTHER, '--message', 'Automated reply.\n\nThe answer'],
                           ['wacli', '--json', 'send', 'text', '--to', OTHER, '--message', 'Automated reply.\n\nA follow-up']]
    assert world.app.get(req)['state'] == 'closed'


@pytest.mark.parametrize('observe', ['wait', 'inbox'])
def test_edit_survives_successful_webhook_until_thread_observes_it(world, observe):
    import sqlite3
    world.seed()
    req = world.request()
    world.app.claim([req], 'project-a')
    world.advance(121)
    with sqlite3.connect(world.wa_path) as db:
        db.execute("UPDATE messages SET text='Changed request',edited=1 WHERE msg_id='req'")
    assert world.app.sync()['wakes']
    assert world.app.get(req)['change_pending'] == 1
    world.fx.sleep = world.advance
    if observe == 'wait':
        assert world.app.wait('project-a', 1)['requests'] == [req]
    else:
        assert any(m['text'] == 'Changed request' for m in world.app.inbox('project-a'))
    assert world.app.get(req)['change_pending'] == 0
    assert world.app.wait('project-a', 1) is None


@pytest.mark.parametrize('requesters,phones,opt_in,expected', [
    (['alice'], True, True, PHONE),
    (['alice', 'other'], True, True, OWNER),
    (['alice'], False, True, OWNER),
    (['alice'], True, False, OWNER),
])
def test_proactive_teams_send_uses_opted_in_single_requester_phone(world, requesters, phones, opt_in, expected):
    route = next(r for r in world.cfg['routes'] if r['source'] == 'teams')
    route['requesters'] = requesters
    route['reply_via_whatsapp'] = opt_in
    if not phones:
        world.cfg['people']['alice']['whatsapp'] = ['100000000000001@lid']
    world.app.send(route['name'], route['thread'], text='Update')
    assert world.sends[-1][0] == 'wacli'
    assert world.sends[-1][5] == expected
    assert world.app.rows('SELECT kind FROM outbox')[0]['kind'] == ('send' if expected == PHONE else 'draft')


def test_crash_before_sender_marks_pending_never_attempted_and_allows_retry(world, monkeypatch):
    world.seed()
    req = world.request()
    claim = world.app.claim([req], 'project-a')
    send = world.app._send_outbox

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setattr(world.app, '_send_outbox', interrupted)
    with pytest.raises(KeyboardInterrupt):
        world.app.deliver(req, claim, text='Answer')
    assert world.app.rows('SELECT state FROM outbox') == [{'state': 'pending'}]
    world.advance(301)
    report = world.app.sync()
    [out] = world.app.rows('SELECT * FROM outbox')
    assert out['state'] == 'failed'
    assert 'never attempted' in out['error']
    assert f'failed:{out["id"]}' in report['problems']
    assert not world.sends
    with pytest.raises(Refused, match='no longer pending'):
        send(out['id'], 'project-a', req)
    assert not world.sends
    monkeypatch.setattr(world.app, '_send_outbox', send)
    world.app.deliver(req, claim, text='Answer')
    assert len(world.sends) == 1
    assert f'failed:{out["id"]}' not in world.app.sync()['problems']


@pytest.mark.parametrize('kind', ['draft', 'escalation'])
def test_owner_drafts_and_escalations_are_never_held_by_the_hourly_limit(world, kind):
    world.cfg['people']['alice']['whatsapp'] = []
    world.seed()
    requests = [world.request(name, teams=True) for name in ('first', 'second', 'third')]
    claim = world.app.claim(requests, 'project-a')
    world.cfg['settings']['rate_per_hour'] = 1
    for req in requests:
        world.app.deliver(req, claim, text='Answer', escalation=kind == 'escalation')
    assert len(world.sends) == 3 and {argv[5] for argv in world.sends} == {world.cfg['settings']['owner_whatsapp']}


def test_failed_delivery_alerts_once_until_successful_retry(world):
    world.seed()
    req = world.request()
    claim = world.app.claim([req], 'project-a')
    world.send_result = subprocess.CompletedProcess([], 1, '', 'PRIVATE sender error')
    with pytest.raises(RuntimeError):
        world.app.deliver(req, claim, text='Answer')
    out = world.app.rows('SELECT id FROM outbox')[0]['id']
    key = f'failed:{out}'
    report = world.app.sync()
    assert key in report['problems']
    assert 'PRIVATE' not in report['problems'][key]
    posts = len(world.posts)
    world.app.sync()
    assert len(world.posts) == posts
    assert len(world.app.rows("SELECT * FROM events WHERE kind='alert' AND detail_json LIKE ?", ('%"' + key + '"%',))) == 1
    world.send_result = subprocess.CompletedProcess([], 0, '{}', '')
    world.app.deliver(req, claim, text='Answer')
    assert key not in world.app.sync()['problems']
    assert not any(a['key'] == key for a in world.alerts())


def test_ambiguous_bot_exit_blocks_a_duplicate_reply(world):
    route = next(r for r in world.cfg['routes'] if r['name'] == 'group')
    route['post_as_bot'] = True
    world.seed()
    req = world.request(teams=True)
    claim = world.app.claim([req], 'project-a')
    world.send_result = subprocess.CompletedProcess([], 4, '', 'delivery uncertain')
    with pytest.raises(RuntimeError, match='uncertain'):
        world.app.deliver(req, claim, text='hello')
    assert world.app.rows('SELECT state FROM outbox') == [{'state': 'uncertain'}]
    with pytest.raises(Refused, match='uncertain'):
        world.app.deliver(req, claim, text='hello again')
    assert len(world.sends) == 1


@pytest.mark.parametrize('state,closed', [('failed', True), ('sent', False), ('sending', False),
                                         ('uncertain', False), ('pending', False)])
def test_owner_reply_stands_down_after_only_failed_sends(world, state, closed):
    route = next(r for r in world.cfg['routes'] if r['name'] == 'group')
    route['post_as_bot'] = route['owner_reply_closes'] = True
    world.seed()
    req = world.request(teams=True)
    claim = world.app.claim([req], 'project-a')
    world.send_result = subprocess.CompletedProcess([], 1, '', 'forbidden')
    with pytest.raises(RuntimeError):
        world.app.deliver(req, claim, text='hello')
    world.db.execute('UPDATE outbox SET state=?', (state,))
    world.db.commit()
    world.advance(1)
    world.team('owner-answer', sender='owner-entra')
    world.app.sync()
    assert (world.app.get(req)['state'] == 'closed') == closed


def test_send_threads_lets_another_thread_send_on_a_route_it_does_not_own(world):
    text = world.config_text.replace('[[routes]]\nname = "group"', f'[threads.project-b]\nhook_file = "{world.hook}"\n\n[[routes]]\nname = "group"', 1)
    world.config_path.write_text(text.replace('name = "alice-whatsapp"\n', 'name = "alice-whatsapp"\nsend_threads = ["project-b"]\n', 1))
    world.cfg = load(world.config_path)
    world.app = App(world.cfg, world.db, world.fx, world.paths)
    world.app.send('alice-whatsapp', 'project-b', text='Copy for you', chat=PHONE)
    assert world.sends == [['wacli', '--json', 'send', 'text', '--to', PHONE, '--message', 'Copy for you']]
    with pytest.raises(Refused, match='owner thread'):
        world.app.send('group', 'project-b', text='Not allowed')
    assert len(world.sends) == 1


@pytest.mark.parametrize('value', ['project-b', ['nope'], ['project-a']])
def test_send_threads_must_list_other_configured_threads(world, value):
    text = world.config_text.replace('[[routes]]\nname = "group"', f'[threads.project-b]\nhook_file = "{world.hook}"\n\n[[routes]]\nname = "group"', 1)
    world.config_path.write_text(text.replace('reply_via_whatsapp = true\n', f'reply_via_whatsapp = true\nsend_threads = {json.dumps(value)}\n', 1))
    with pytest.raises(ValidationError, match='send_threads'):
        load(world.config_path)


def test_discard_clears_a_failed_delivery_alert_and_keeps_the_row(world, monkeypatch, capsys):
    monkeypatch.setenv('TOUCAN_CONFIG', str(world.config_path))
    monkeypatch.setenv('TOUCAN_DB', str(world.db_path))
    world.seed()
    req = world.request()
    claim = world.app.claim([req], 'project-a')
    world.send_result = subprocess.CompletedProcess([], 1, '', 'store is locked')
    with pytest.raises(RuntimeError):
        world.app.deliver(req, claim, text='Hi, I am here')
    out = world.app.rows('SELECT id FROM outbox')[0]['id']
    assert f'failed:{out}' in world.app.sync()['problems']
    sends = len(world.sends)
    assert main(['discard', str(out), '--reason', 'Request answered another way', '--json'],
                effects=world.fx, paths=world.paths) == 0
    assert json.loads(capsys.readouterr().out) == dict(outbox=out, request=req, action='discard')
    [row] = world.app.rows('SELECT * FROM outbox')
    assert row['state'] == 'failed' and row['discarded_at'] and row['discard_reason'] == 'Request answered another way'
    assert f'failed:{out}' not in world.app.sync()['problems']
    assert len(world.sends) == sends
    assert world.app.get(req)['state'] == 'claimed'
    assert main(['status', '--json'], effects=world.fx, paths=world.paths) == 0
    assert json.loads(capsys.readouterr().out)['outbox'] == []
    [event] = world.app.rows("SELECT * FROM events WHERE kind='delivery_discarded'")
    assert event['request_id'] == req and json.loads(event['detail_json'])['outbox'] == out
    assert main(['discard', str(out), '--reason', 'again'], effects=world.fx, paths=world.paths) == 3
    assert 'already discarded' in capsys.readouterr().err


def test_discard_refuses_anything_but_a_failed_delivery(world, monkeypatch, capsys):
    monkeypatch.setenv('TOUCAN_CONFIG', str(world.config_path))
    monkeypatch.setenv('TOUCAN_DB', str(world.db_path))
    world.seed()
    req = world.request()
    claim = world.app.claim([req], 'project-a')
    world.app.deliver(req, claim, text='Answer', keep_open=True)
    out = world.app.rows('SELECT id FROM outbox')[0]['id']
    assert main(['discard', str(out), '--reason', 'x'], effects=world.fx, paths=world.paths) == 3
    assert 'is sent' in capsys.readouterr().err
    world.app.db.execute("UPDATE outbox SET state='uncertain' WHERE id=?", (out,))
    world.app.db.commit()
    assert main(['discard', str(out), '--reason', 'x'], effects=world.fx, paths=world.paths) == 3
    assert 'check whether it arrived' in capsys.readouterr().err
    assert main(['discard', '999', '--reason', 'x'], effects=world.fx, paths=world.paths) == 2
    assert main(['discard', str(out), '--reason', '  '], effects=world.fx, paths=world.paths) == 2
    assert world.app.rows('SELECT discarded_at FROM outbox') == [{'discarded_at': None}]


def test_discarded_standalone_send_leaves_status(world, monkeypatch, capsys):
    monkeypatch.setenv('TOUCAN_CONFIG', str(world.config_path))
    monkeypatch.setenv('TOUCAN_DB', str(world.db_path))
    world.seed()
    world.send_result = subprocess.CompletedProcess([], 1, '', 'store is locked')
    with pytest.raises(RuntimeError):
        world.app.send('group', 'project-a', text='Update')
    [row] = world.app.rows('SELECT id,request_id FROM outbox')
    assert row['request_id'] is None
    assert main(['discard', str(row['id']), '--reason', 'Out of date'], effects=world.fx, paths=world.paths) == 0
    capsys.readouterr()
    assert main(['status', '--json'], effects=world.fx, paths=world.paths) == 0
    assert json.loads(capsys.readouterr().out)['outbox'] == []


def uncertain_delivery(world, monkeypatch):
    """A sent reply whose receipt never came back, as when Teams returns no message ID."""
    monkeypatch.setenv('TOUCAN_CONFIG', str(world.config_path))
    monkeypatch.setenv('TOUCAN_DB', str(world.db_path))
    world.seed()
    req = world.request()
    claim = world.app.claim([req], 'project-a')
    world.app.deliver(req, claim, text='Progress picture', keep_open=True)
    out = world.app.rows('SELECT id FROM outbox')[0]['id']
    world.app.db.execute("UPDATE outbox SET state='uncertain',external_id=NULL WHERE id=?", (out,))
    world.app.db.commit()
    return req, claim, out


def test_resolve_arrived_marks_an_uncertain_delivery_sent(world, monkeypatch, capsys):
    req, claim, out = uncertain_delivery(world, monkeypatch)
    assert f'uncertain:{out}' in world.app.sync()['problems']
    with pytest.raises(Refused, match='uncertain'):
        world.app.deliver(req, claim, text='Second try', keep_open=True)
    sends = len(world.sends)
    assert main(['resolve', str(out), '--arrived', '--external-id', '1796030762794',
                 '--reason', 'In the chat at 09:18; Bob replied', '--json'], effects=world.fx, paths=world.paths) == 0
    assert json.loads(capsys.readouterr().out) == dict(outbox=out, request=req, action='resolve', state='sent')
    [got] = world.app.rows('SELECT state,external_id FROM outbox')
    assert got == {'state': 'sent', 'external_id': '1796030762794'}
    assert f'uncertain:{out}' not in world.app.sync()['problems']
    assert len(world.sends) == sends and world.app.get(req)['state'] == 'claimed'
    [event] = world.app.rows("SELECT * FROM events WHERE kind='delivery_resolved'")
    detail = json.loads(event['detail_json'])
    assert event['request_id'] == req and detail['outbox'] == out and detail['arrived'] is True
    # Nothing is uncertain any more, so the thread can reply on the request again.
    world.app.deliver(req, claim, text='Second try', keep_open=True)


def test_resolve_not_arrived_makes_it_failed_then_discardable(world, monkeypatch, capsys):
    _, _, out = uncertain_delivery(world, monkeypatch)
    assert main(['resolve', str(out), '--not-arrived', '--reason', 'Not in the chat; a later message covered it'],
                effects=world.fx, paths=world.paths) == 0
    capsys.readouterr()
    [got] = world.app.rows('SELECT state,error FROM outbox')
    assert got['state'] == 'failed' and 'later message covered it' in got['error']
    problems = world.app.sync()['problems']
    assert f'uncertain:{out}' not in problems and f'failed:{out}' in problems
    assert main(['discard', str(out), '--reason', 'Covered by a later message'], effects=world.fx, paths=world.paths) == 0
    assert f'failed:{out}' not in world.app.sync()['problems']


def test_resolve_refuses_anything_but_an_uncertain_delivery(world, monkeypatch, capsys):
    monkeypatch.setenv('TOUCAN_CONFIG', str(world.config_path))
    monkeypatch.setenv('TOUCAN_DB', str(world.db_path))
    world.seed()
    req = world.request()
    claim = world.app.claim([req], 'project-a')
    world.app.deliver(req, claim, text='Answer', keep_open=True)
    out = world.app.rows('SELECT id FROM outbox')[0]['id']
    assert main(['resolve', str(out), '--arrived', '--reason', 'x'], effects=world.fx, paths=world.paths) == 3
    assert 'only an uncertain delivery' in capsys.readouterr().err
    assert main(['resolve', '999', '--arrived', '--reason', 'x'], effects=world.fx, paths=world.paths) == 2
    world.app.db.execute("UPDATE outbox SET state='uncertain' WHERE id=?", (out,))
    world.app.db.commit()
    assert main(['resolve', str(out), '--arrived', '--reason', '  '], effects=world.fx, paths=world.paths) == 2
    with pytest.raises(SystemExit):
        main(['resolve', str(out), '--reason', 'neither'], effects=world.fx, paths=world.paths)
    assert world.app.rows('SELECT state FROM outbox') == [{'state': 'uncertain'}]
