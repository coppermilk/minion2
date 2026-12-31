# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""The batch container hands its environment to the jobs cron starts.

Cron runs a job with a bare PATH and none of the container's variables, so
the compose command saves them and each crontab line sources them. This
runs both real lines through ``sh`` with a stand-in ``python``.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

FAKE_PYTHON = """#!/bin/sh
printf '%s|%s|%s\\n' "$DRIVE" "$DRIVE_NAS" "$TG_TOKEN"
"""


@pytest.mark.skipif(sys.platform == 'win32', reason='needs a POSIX sh')
def test_cron_jobs_find_python_and_see_the_environment(tmp_path: Path) -> None:
    """Every job runs python and gets the variables, spaces and all."""
    sh = shutil.which('sh')
    assert sh
    fake = tmp_path / 'bin' / 'python'
    fake.parent.mkdir()
    fake.write_text(FAKE_PYTHON, encoding='ascii')
    fake.chmod(0o755)
    saved = tmp_path / 'minions.env'
    compose = (ROOT / 'docker-compose.yml').read_text(encoding='utf-8')
    command = re.search(r"command: sh -c '(.*exec cron -f)'", compose)
    assert command
    save = command[1].replace('/etc/minions.env', str(saved))
    container = {
        'PATH': f'{fake.parent}:/usr/bin:/bin',
        'DRIVE': '/data',
        'DRIVE_NAS': "/volume1/Some Drive/it's here",
        'TG_TOKEN_WISHLIST': 'token',
    }
    subprocess.run(  # noqa: S603 -- the repo's own command
        [sh, '-c', save.replace('exec cron -f', 'true')],
        env=container,
        check=True,
    )
    crontab = (ROOT / 'docker' / 'crontab').read_text(encoding='utf-8')
    jobs = [ln for ln in crontab.splitlines() if ln.startswith('*')]
    assert jobs
    for line in jobs:
        job = line.split(maxsplit=6)[6]
        job = job.replace('/etc/minions.env', str(saved))
        job = job.split('>>')[0]
        done = subprocess.run(  # noqa: S603 -- the repo's own crontab
            [sh, '-c', job],
            env={'PATH': '/usr/bin:/bin'},
            capture_output=True,
            text=True,
            check=True,
        )
        token = 'token' if 'wishlist' in line else ''
        assert done.stdout == f'/data|{container["DRIVE_NAS"]}|{token}\n'
