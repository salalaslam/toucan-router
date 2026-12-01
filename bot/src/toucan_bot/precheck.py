"""The operator's outgoing-message check, run before every send and edit.

The router config's `settings.outgoing_check` names a command. It gets the message on stdin
and `--channel teams --teams-id ENTRA_ID ...` for the chat's members, and exits 0 if the
message may go or 1 with the reasons on stdout. Empty or missing setting: no check. A check
that is configured but cannot run holds the message, so nothing goes out unchecked.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import tomllib
from pathlib import Path

TIMEOUT = 30


def command() -> list[str]:
    path = Path(os.environ.get('TOUCAN_CONFIG', '~/.config/toucan/toucan.toml')).expanduser()
    try:
        with path.open('rb') as f:
            value = tomllib.load(f).get('settings', {}).get('outgoing_check', '')
    except (OSError, ValueError):
        return []
    argv = shlex.split(value) if isinstance(value, str) else []
    if argv:
        argv[0] = os.path.expanduser(argv[0])
    return argv


def run(text: str, member_ids) -> tuple[bool, str]:
    """Return (may send, report). The report is empty when no check is configured."""
    argv = command()
    if not argv or not text.strip():
        return True, ''
    argv += ['--channel', 'teams']
    for member in member_ids:
        argv += ['--teams-id', member]
    try:
        result = subprocess.run(argv, input=text, capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f'outgoing check could not run ({type(error).__name__}); nothing was sent'
    if result.returncode == 0:
        return True, result.stdout.strip()
    if result.returncode == 1:
        return False, result.stdout.strip()
    return False, f'outgoing check failed (exit {result.returncode}): {result.stderr.strip()[:300]}; nothing was sent'
