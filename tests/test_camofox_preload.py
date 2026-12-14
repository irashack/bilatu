"""deploy/camofox/quiet-urls.cjs, the bilatu-camofox preload that keeps query strings out of
camofox-browser's log lines. Runs its node tests where node is installed; CI's camofox-live job
runs them with the image's own node and checks a real tab's log line."""
import shutil
import subprocess
from pathlib import Path

import pytest

TEST = Path(__file__).parent.parent / "deploy" / "camofox" / "quiet-urls.test.cjs"


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_quiet_urls_preload():
    done = subprocess.run(["node", "--test", str(TEST)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
