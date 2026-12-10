"""Every GitHub Action a workflow uses is pinned by commit, not by a tag that can move."""
import re
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"


def test_actions_are_pinned_by_sha():
    uses = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for line in path.read_text().splitlines():
            m = re.match(r"\s*-?\s*uses:\s*(\S+)", line)
            if m:
                uses.append((path.name, m.group(1)))
    assert uses, "no workflow uses an action"
    loose = [(name, ref) for name, ref in uses
             if not ref.startswith("./") and not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref)]
    assert not loose, f"actions not pinned by commit: {loose}"
