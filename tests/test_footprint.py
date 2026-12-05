"""docs/operations.md lists every file and unit Toucan writes; a new path needs a row there."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ('src/toucan', 'bot/src/toucan_bot', 'tools/src/toucan_router_tools')
PATTERNS = (
    re.compile(r"""['"](~/[\w./-]+)['"]"""),                     # '~/.config/toucan-bot'
    re.compile(r"""Path\.home\(\)\s*/\s*['"]([\w./-]+)['"]"""),  # Path.home() / '.config/toucan/loom'
    re.compile(r"""[\w)\]]\s*/\s*['"]([\w./-]+)['"]"""),         # config_dir() / 'credentials.json'
    re.compile(r"""['"]([\w.-]+\.(?:json|toml|db|zip|lock|hook|sqlite|service|timer))['"]"""),
)
# Literals the patterns catch that aren't files on the operator's machine: doctor item IDs,
# files inside the package or the Teams app zip, and the repo's unit templates.
NOT_PATHS = {'t3.db', 'sync.timer', 'teams.service', 'assets', 'manifest.json', 'contrib/systemd',
             'toucan.example.toml'}


def section():
    text = (ROOT / 'docs/operations.md').read_text()
    return text.split('## What Toucan writes on your machine', 1)[1].split('\n## ', 1)[0]


def literals():
    found = {}
    for package in PACKAGES:
        for path in sorted((ROOT / package).rglob('*.py')):
            source = path.read_text()
            for pattern in PATTERNS:
                for match in pattern.finditer(source):
                    found.setdefault(match.group(1), path.relative_to(ROOT))
    return found


def test_every_path_in_the_code_is_in_the_footprint_table():
    table = section()
    missing = {literal: str(where) for literal, where in literals().items()
               if literal not in NOT_PATHS and literal.removeprefix('~/') not in table}
    assert not missing, f'add these to "What Toucan writes on your machine" in docs/operations.md: {missing}'

