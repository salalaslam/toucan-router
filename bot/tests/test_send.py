import asyncio

import httpx
import microsoft_teams.apps
import pytest

from toucan_bot import cli, config

CREDS = config.Credentials("11111111-2222-3333-4444-555555555555", "secret")


def fake_app(monkeypatch, statuses):
    """App whose send answers with the given HTTP statuses in turn; 201 succeeds."""
    calls = []

    class App:
        def __init__(self, **kw):
            pass

        async def initialize(self):
            pass

        async def send(self, conversation_id, text, *, service_url):
            status = statuses[len(calls)]
            calls.append(status)
            if status != 201:
                request = httpx.Request("POST", service_url)
                raise httpx.HTTPStatusError("failed", request=request, response=httpx.Response(status, request=request))
            return type("Sent", (), {"id": "activity-1"})()

    async def no_sleep(_):
        pass

    monkeypatch.setattr(microsoft_teams.apps, "App", App)
    monkeypatch.setattr(cli.asyncio, "sleep", no_sleep)
    return calls


def send():
    return asyncio.run(cli._send(CREDS, "19:chat", "https://smba.example", "hello"))


def test_send_retries_a_401_until_teams_accepts(monkeypatch):
    calls = fake_app(monkeypatch, [401, 401, 201])
    assert send() == "activity-1"
    assert calls == [401, 401, 201]


def test_send_gives_up_after_the_last_401(monkeypatch):
    calls = fake_app(monkeypatch, [401] * 4)
    with pytest.raises(httpx.HTTPStatusError):
        send()
    assert len(calls) == len(cli.RETRY_401_DELAYS) + 1


def test_send_does_not_retry_other_errors(monkeypatch):
    calls = fake_app(monkeypatch, [403])
    with pytest.raises(httpx.HTTPStatusError):
        send()
    assert calls == [403]


@pytest.fixture
def send_environment(tmp_path, monkeypatch):
    from toucan_bot import store
    monkeypatch.setenv('TOUCAN_BOT_STATE_DIR', str(tmp_path / 'state'))
    monkeypatch.setenv('TOUCAN_CONFIG', str(tmp_path / 'absent.toml'))
    monkeypatch.setattr(config, 'load_credentials', lambda: CREDS)
    with store.connect(config.db_path()) as con:
        store.upsert_conversation(con, id='chat', type='groupChat', name='Project A',
                                  service_url='https://smba.example.com', tenant_id=None)


@pytest.mark.parametrize('failure,expected', [
    ('read-timeout', 4), ('write-error', 4), ('disconnect', 4), ('empty-503', 4),
    ('connect-error', 1), ('auth-timeout', 1), ('initialize-timeout', 1), ('forbidden', 1),
])
def test_cli_send_reports_whether_delivery_is_uncertain(send_environment, monkeypatch, failure, expected):
    request = httpx.Request('POST', 'https://login.microsoftonline.com/token' if failure == 'auth-timeout'
                            else 'https://smba.example.com/v3/conversations/chat/activities')
    error = {
        'read-timeout': httpx.ReadTimeout('response lost', request=request),
        'write-error': httpx.WriteError('connection lost', request=request),
        'disconnect': httpx.RemoteProtocolError('response lost', request=request),
        'connect-error': httpx.ConnectError('cannot connect', request=request),
        'auth-timeout': httpx.ReadTimeout('token response lost', request=request),
        'initialize-timeout': httpx.ReadTimeout('initialization failed', request=request),
        'empty-503': httpx.HTTPStatusError('unavailable', request=request, response=httpx.Response(503, request=request)),
        'forbidden': httpx.HTTPStatusError('forbidden', request=request, response=httpx.Response(403, request=request)),
    }[failure]
    calls = []

    class App:
        def __init__(self, **kwargs):
            pass

        async def initialize(self):
            if failure == 'initialize-timeout':
                raise error

        async def send(self, *args, **kwargs):
            calls.append(args)
            raise error

    monkeypatch.setattr(microsoft_teams.apps, 'App', App)
    assert cli.main(['send', '--conversation', 'chat', '--text', 'hello']) == expected
    assert len(calls) == (0 if failure == 'initialize-timeout' else 1)


@pytest.mark.parametrize('argv', [
    ['serve'], ['status'], ['setup-url'], ['send', '--conversation', 'chat'],
    ['delete', '--conversation', 'chat', '--activity', 'm1'],
    ['react', '--conversation', 'chat', '--message', 'm1', '--emoji', 'eyes'],
    ['conversations'], ['messages'], ['app-type', 'SingleTenant'], ['reset'],
])
@pytest.mark.parametrize('global_json', [False, True])
def test_every_subcommand_accepts_json(monkeypatch, capsys, argv, global_json):
    import json
    def command(args):
        print(json.dumps({'json': args.json}))
        return 0
    monkeypatch.setattr(cli, 'cmd_' + argv[0].replace('-', '_'), command)
    args = ['--json', *argv] if global_json else [*argv, '--json']
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == {'json': True}


def test_accepted_send_with_failed_local_record_is_uncertain(send_environment, monkeypatch):
    import sqlite3
    from toucan_bot import store
    calls = fake_app(monkeypatch, [201])

    def cannot_record(*args, **kwargs):
        raise sqlite3.OperationalError('disk full')

    monkeypatch.setattr(store, 'record_sent', cannot_record)
    assert cli.main(['send', '--conversation', 'chat', '--text', 'hello']) == 4
    assert calls == [201]


def capture_sends(monkeypatch):
    sent = []

    class App:
        def __init__(self, **kwargs):
            pass

        async def initialize(self):
            pass

        async def send(self, conversation_id, activity, *, service_url):
            sent.append(activity)
            return type('Sent', (), {'id': 'activity-1'})()

    monkeypatch.setattr(microsoft_teams.apps, 'App', App)
    return sent


def test_cli_send_posts_a_resized_inline_image_with_caption(send_environment, monkeypatch, tmp_path):
    import base64, io
    from PIL import Image
    from toucan_bot import store
    path = tmp_path / 'screenshot.png'
    Image.new('RGB', (2400, 1200), 'navy').save(path)
    sent = capture_sends(monkeypatch)
    assert cli.main(['send', '--conversation', 'chat', '--image', str(path), '--text', 'The new page']) == 0
    body = sent[0].model_dump(by_alias=True, exclude_none=True)
    assert body['text'] == '<p>The new page</p>'
    [attachment] = body['attachments']
    assert attachment['contentType'] == 'image/png'
    header, data = attachment['contentUrl'].split(',', 1)
    assert header == 'data:image/png;base64'
    assert Image.open(io.BytesIO(base64.b64decode(data))).size == (1024, 512)
    with store.connect(config.db_path()) as con:
        assert con.execute('SELECT text FROM sent').fetchone()[0] == 'The new page\n[image: screenshot.png]'


@pytest.mark.parametrize('kind', ['animated', 'not-an-image', 'missing'])
def test_cli_send_refuses_images_teams_cannot_show_before_sending(send_environment, monkeypatch, tmp_path, kind, capsys):
    from PIL import Image
    path = tmp_path / 'file.gif'
    if kind == 'animated':
        frames = [Image.new('RGB', (20, 20), c) for c in ('red', 'blue')]
        frames[0].save(path, save_all=True, append_images=frames[1:])
    elif kind == 'not-an-image':
        path.write_text('plain text')
    sent = capture_sends(monkeypatch)
    assert cli.main(['send', '--conversation', 'chat', '--image', str(path)]) == 2
    assert sent == []
    assert {'animated': 'animated', 'not-an-image': 'not a readable image', 'missing': 'does not exist'}[kind] in capsys.readouterr().err


def test_large_photos_are_reencoded_under_the_size_cap(tmp_path):
    import os
    from PIL import Image
    from toucan_bot import outbound
    path = tmp_path / 'photo.png'
    Image.frombytes('RGB', (2000, 1500), os.urandom(2000 * 1500 * 3)).save(path)
    image = outbound.prepare(path)
    assert image.content_type == 'image/jpeg' and image.name == 'photo.jpg'
    assert len(image.data) <= outbound.MAX_BYTES and max(image.width, image.height) <= outbound.MAX_SIDE


ALICE_AAD = '00000000-0000-0000-0000-00000000000a'


def add_alice():
    from types import SimpleNamespace
    from toucan_bot import store
    with store.connect(config.db_path()) as con:
        store.remember_member(con, 'chat', SimpleNamespace(id='29:alice', aad_object_id=ALICE_AAD.upper(), name='Alice & Co'))


def test_cli_send_turns_entra_tags_into_teams_mentions(send_environment, monkeypatch):
    add_alice()
    sent = capture_sends(monkeypatch)
    assert cli.main(['send', '--conversation', 'chat', '--text', f'@[{ALICE_AAD}] the build is ready, @[{ALICE_AAD}]']) == 0
    body = sent[0].model_dump(by_alias=True, exclude_none=True)
    assert body['text'] == '<p><at>Alice &amp; Co</at> the build is ready, <at>Alice &amp; Co</at></p>'
    assert [(e['type'], e['text'], e['mentioned']['id']) for e in body['entities']] == [
        ('mention', '<at>Alice &amp; Co</at>', '29:alice')]


@pytest.mark.parametrize('tag,error', [
    ('00000000-0000-0000-0000-00000000000b', "not in this chat's member list"),
    ('alice', 'not an Entra object ID'),
])
def test_cli_send_refuses_tags_it_cannot_resolve_before_sending(send_environment, monkeypatch, capsys, tag, error):
    add_alice()
    sent = capture_sends(monkeypatch)
    assert cli.main(['send', '--conversation', 'chat', '--text', f'Hi @[{tag}]']) == 2
    assert sent == [] and error in capsys.readouterr().err


@pytest.mark.parametrize('receipt', [None, '', 'DO_NOT_USE_PLACEHOLDER_ID'])
def test_send_without_a_real_receipt_is_never_success(send_environment, monkeypatch, receipt):
    class App:
        def __init__(self, **kwargs):
            pass
        async def initialize(self):
            pass
        async def send(self, *args, **kwargs):
            return type('Sent', (), {'id': receipt})()
    monkeypatch.setattr(microsoft_teams.apps, 'App', App)
    assert cli.main(['send', '--conversation', 'chat', '--text', 'hello']) == 4


@pytest.mark.parametrize('operation', ['send', 'react'])
@pytest.mark.parametrize('phase,expected', [('initialize', 1), ('token', 1), ('dispatch', 4), ('retry', 1)])
def test_delivery_deadline_distinguishes_dispatch_from_setup_and_rejected_retries(
        send_environment, monkeypatch, operation, phase, expected):
    from types import SimpleNamespace
    import time
    calls = []
    async def hang():
        await asyncio.Event().wait()
    class App:
        def __init__(self, **kwargs):
            self.token_provider = SimpleNamespace(get_app_token=self.token)
            self.api = SimpleNamespace(from_service_url=lambda url: SimpleNamespace(
                conversations=SimpleNamespace(add_reaction=self.send)))
        async def initialize(self):
            if phase == 'initialize':
                await hang()
        async def token(self):
            if phase == 'token':
                await hang()
            return 'test-token'
        async def send(self, *args, **kwargs):
            calls.append(1)
            if phase == 'retry':
                request = httpx.Request('POST', 'https://smba.example.com')
                raise httpx.HTTPStatusError('rejected', request=request,
                                            response=httpx.Response(401, request=request))
            await hang()
    monkeypatch.setattr(microsoft_teams.apps, 'App', App)
    monkeypatch.setattr(cli, 'OPERATION_TIMEOUT', .02)
    args = ['--text', 'hello'] if operation == 'send' else ['--message', 'm1', '--emoji', 'eyes']
    started = time.monotonic()
    assert cli.main([operation, '--conversation', 'chat', *args]) == expected
    assert time.monotonic() - started < 1
    assert len(calls) == (1 if phase in ('dispatch', 'retry') else 0)


@pytest.mark.parametrize('receipt,expected,quotes', [
    ('activity-1', 0, ()), (None, 4, ()), ('malformed', 4, ()),
    ('activity-1', 0, ('1730', '1731')),
])
def test_real_sdk_send_uses_cancellable_auth_and_requires_connector_receipt(
        send_environment, monkeypatch, receipt, expected, quotes):
    import base64
    import json
    import time
    from urllib.parse import parse_qs
    requests = []
    def encoded(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip('=')
    token = encoded({'alg': 'none'}) + '.' + encoded({'exp': int(time.time()) + 3600}) + '.'
    def handler(request):
        requests.append(request)
        if request.url.host == 'login.microsoftonline.com':
            form = parse_qs(request.content.decode())
            assert form['scope'] == ['https://api.botframework.com/.default']
            assert form['client_id'] == [CREDS.client_id]
            return httpx.Response(200, json={'access_token': token})
        assert request.method == 'POST'
        body = json.loads(request.content)
        assert body['textFormat'] == 'xml'
        assert body['text'] == ''.join(f'<quoted messageId="{quote}"/>' for quote in quotes) + '<p>hello</p>'
        assert [entity['quotedReply']['messageId'] for entity in body.get('entities', [])
                if entity['type'] == 'quotedReply'] == list(quotes)
        assert str(request.url) == 'https://smba.example.com/v3/conversations/chat/activities'
        assert request.headers['Authorization'] == 'Bearer ' + token
        if receipt == 'malformed':
            return httpx.Response(201, content=b'not JSON')
        return httpx.Response(201, json={'id': receipt} if receipt else {})
    async def send_http(self, request, **kwargs):
        response = handler(request)
        response.request = request
        return response
    # Patch the shared class method, including SDK modules that import an alias.
    monkeypatch.setattr(httpx.AsyncClient, 'send', send_http)
    args = ['send', '--conversation', 'chat', '--text', 'hello']
    for quote in quotes:
        args.extend(['--quote', quote])
    assert cli.main(args) == expected
    assert len(requests) == 2


@pytest.mark.parametrize('with_image', [False, True])
def test_cli_send_preserves_line_breaks_and_formatting(send_environment, monkeypatch, tmp_path, with_image):
    from PIL import Image
    add_alice()
    sent = capture_sends(monkeypatch)
    text = (f'@[{ALICE_AAD}] status:\nReady to retest\nWorking as intended\n\n'
            '- First bullet\n- Second bullet\n\n**7.** Seven\n**8.** Eight\n\n'
            '[Link](https://example.com) & <check>')
    args = ['send', '--conversation', 'chat', '--text', text]
    if with_image:
        path = tmp_path / 'image.png'
        Image.new('RGB', (20, 20), 'navy').save(path)
        args += ['--image', str(path)]
    assert cli.main(args) == 0
    body = sent[0].model_dump(by_alias=True, exclude_none=True)
    assert body['textFormat'] == 'xml'
    assert body['text'] == (
        '<p><at>Alice &amp; Co</at> status:<br />Ready to retest<br />Working as intended</p>'
        '<ul><li>First bullet</li><li>Second bullet</li></ul>'
        '<p><strong>7.</strong> Seven<br /><strong>8.</strong> Eight</p>'
        '<p><a href="https://example.com">Link</a> &amp; &lt;check&gt;</p>')
    assert body['entities'][0]['text'] == '<at>Alice &amp; Co</at>'
    assert body['entities'][0]['mentioned']['id'] == '29:alice'
    assert bool(body.get('attachments')) == with_image


@pytest.mark.parametrize('text,expected', [
    ('https://example.com/path?a=1&b=2',
     '<p><a href="https://example.com/path?a=1&amp;b=2">https://example.com/path?a=1&amp;b=2</a></p>'),
    ('First\r\nSecond', '<p>First<br />Second</p>'),
    ('```\nfirst\nsecond\n```', '<pre><code>first&#10;second&#10;</code></pre>'),
    ('<script>alert(1)</script>', '<p>&lt;script&gt;alert(1)&lt;/script&gt;</p>'),
])
def test_cli_send_encodes_line_breaks_without_raw_newlines(send_environment, monkeypatch, text, expected):
    sent = capture_sends(monkeypatch)
    assert cli.main(['send', '--conversation', 'chat', '--text', text]) == 0
    body = sent[0].model_dump(by_alias=True, exclude_none=True)
    assert body['textFormat'] == 'xml'
    assert body['text'] == expected


BOB_AAD = '00000000-0000-0000-0000-0000000000aa'
CAROL_AAD = '00000000-0000-0000-0000-0000000000bb'


def add_members(*people):
    from types import SimpleNamespace
    from toucan_bot import store
    with store.connect(config.db_path()) as con:
        for member_id, aad, name in people:
            store.remember_member(con, 'chat', SimpleNamespace(id=member_id, aad_object_id=aad, name=name))


def test_cli_send_tags_people_written_as_plain_at_names(send_environment, monkeypatch):
    # Typed "@Full Name" reached nobody in November 2026 (20 messages to one group).
    add_members(('29:bob', BOB_AAD, 'Bob Example'), ('29:carol', CAROL_AAD, 'Carol  Sample'))
    sent = capture_sends(monkeypatch)
    text = '@Bob Example @Carol Sample From now on, please test on dev. Write to billing at bob dot example, @bob.'
    assert cli.main(['send', '--conversation', 'chat', '--text', text]) == 0
    body = sent[0].model_dump(by_alias=True, exclude_none=True)
    assert body['text'].startswith('<p><at>Bob Example</at> <at>Carol  Sample</at> From now on')
    assert 'bob dot example, <at>Bob Example</at>.' in body['text']
    assert sorted(e['mentioned']['id'] for e in body['entities']) == ['29:bob', '29:carol']


def test_a_first_name_two_members_share_is_left_alone(send_environment, monkeypatch):
    add_members(('29:a', BOB_AAD, 'Dana One'), ('29:b', CAROL_AAD, 'Dana Two'))
    sent = capture_sends(monkeypatch)
    assert cli.main(['send', '--conversation', 'chat', '--text', '@Dana please retest; @Dana Two too']) == 0
    body = sent[0].model_dump(by_alias=True, exclude_none=True)
    assert body['text'] == '<p>@Dana please retest; <at>Dana Two</at> too</p>'


def outgoing_check(tmp_path, monkeypatch, code, report):
    """A configured check that records its arguments and answers with `code`."""
    script = tmp_path / 'check'
    script.write_text(f'#!/bin/sh\necho "$@" > {tmp_path}/args\ncat > {tmp_path}/text\necho "{report}"\nexit {code}\n')
    script.chmod(0o755)
    router = tmp_path / 'toucan.toml'
    router.write_text(f'[settings]\noutgoing_check = "{script}"\n')
    monkeypatch.setenv('TOUCAN_CONFIG', str(router))
    return tmp_path


def test_dry_run_prints_the_outgoing_check_and_fails_with_it(send_environment, monkeypatch, tmp_path, capsys):
    add_members(('29:bob', BOB_AAD, 'Bob Example'))
    seen = outgoing_check(tmp_path, monkeypatch, 1, 'outgoing-check: not sent; length: 1361 characters')
    sent = capture_sends(monkeypatch)
    assert cli.main(['send', '--conversation', 'chat', '--text', '@Bob here is everything', '--dry-run']) == 2
    out = capsys.readouterr().out
    assert out.startswith('would send to Project A: chat, tagging Bob Example\n') and 'length: 1361 characters' in out
    assert (seen / 'args').read_text().split() == ['--channel', 'teams', '--teams-id', BOB_AAD]
    assert (seen / 'text').read_text() == '<at>Bob Example</at> here is everything'
    assert sent == []


def test_send_refused_by_the_outgoing_check_sends_nothing(send_environment, monkeypatch, tmp_path, capsys):
    outgoing_check(tmp_path, monkeypatch, 1, 'outgoing-check: not sent; leak: on the build box')
    sent = capture_sends(monkeypatch)
    assert cli.main(['send', '--conversation', 'chat', '--text', 'Tested on the build box.']) == 2
    assert sent == [] and 'leak: on the build box' in capsys.readouterr().err


def test_send_passed_by_the_outgoing_check_goes_out(send_environment, monkeypatch, tmp_path):
    outgoing_check(tmp_path, monkeypatch, 0, 'outgoing-check: ok')
    sent = capture_sends(monkeypatch)
    assert cli.main(['send', '--conversation', 'chat', '--text', 'It is on the test site now.']) == 0
    assert len(sent) == 1


def test_a_configured_check_that_cannot_run_holds_the_message(send_environment, monkeypatch, tmp_path, capsys):
    router = tmp_path / 'toucan.toml'
    router.write_text(f'[settings]\noutgoing_check = "{tmp_path}/missing-check"\n')
    monkeypatch.setenv('TOUCAN_CONFIG', str(router))
    sent = capture_sends(monkeypatch)
    assert cli.main(['send', '--conversation', 'chat', '--text', 'It is on the test site now.']) == 2
    assert sent == [] and 'could not run' in capsys.readouterr().err
