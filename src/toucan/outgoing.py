"""The operator's outgoing-message check, run before a reply is queued.

`settings.outgoing_check` names a command (for example `~/bin/outgoing-check`). It gets the
message on stdin and `--channel whatsapp --whatsapp JID`, and exits 0 if the message may go
or 1 with the reasons on stdout. Teams replies are checked by `toucan-bot send --dry-run`,
which runs the same command with the chat's members, so both channels apply one set of rules.
Empty setting: no check.
"""
import os
import shlex
import subprocess

from .config import Refused

TIMEOUT = 30


def check(app, source, recipient, body):
    """Raise Refused with the check's reasons when the message must not go."""
    command = app.settings.get('outgoing_check', '')
    if not command or not (body or '').strip():
        return
    if source == 'teams-bot':
        argv, text = ['toucan-bot', 'send', '--conversation', recipient, '--dry-run', '--text', body], ''
    else:
        argv = shlex.split(command)
        argv[0] = os.path.expanduser(argv[0])
        argv, text = [*argv, '--channel', 'whatsapp', '--whatsapp', recipient], body
    try:
        result = app.fx.call(argv, text, TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Refused(f'outgoing check could not run ({type(error).__name__}); nothing was queued') from None
    if result.returncode != 0:
        reasons = (result.stdout.strip() or result.stderr.strip() or f'exit {result.returncode}')
        raise Refused(f'{reasons}\nNothing was queued. Rewrite the message and send it again.')
