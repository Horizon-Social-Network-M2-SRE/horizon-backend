import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_commit_message.py"
_spec = importlib.util.spec_from_file_location("check_commit_message", SCRIPT)
assert _spec and _spec.loader
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)


@pytest.mark.parametrize(
    "message",
    [
        "feat(auth): add logout endpoint (#12)",
        "fix: keep the since cursor after reconnect (#41)",
        "refactor(auth)!: rename the token claims (#5)",
        "build(docker): drop pip from the runtime image\n\nRefs: Horizon-Social-Network-M2-SRE/horizon-infrastructure#1",
        "ci: run the shared workflow\n\nRefs: #2\nCo-Authored-By: Someone <someone@example.com>",
        # git comment lines and the `commit -v` diff are not part of the message
        "docs: explain the hooks (#2)\n# Please enter the commit message\n# ------------------------ >8 ------------------------\nbad",
        # written by git, or folded away by `git rebase --autosquash`
        "Merge branch 'main' into feature/2-commit-checks",
        'Revert "feat(auth): add logout endpoint (#12)"',
        "fixup! feat(auth): add logout endpoint (#12)",
    ],
)
def test_accepted(message):
    assert check.problems(message) == []


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        ("added stuff", "header"),
        ("feat(auth): add logout endpoint", "issue reference"),
        ("Feat(auth): add logout endpoint (#12)", "header"),
        ("feature(auth): add logout endpoint (#12)", "header"),
        ("feat(Auth): add logout endpoint (#12)", "header"),
        ("feat(auth):add logout endpoint (#12)", "header"),
        ("feat(auth): " + "x" * 100 + " (#12)", "limit is 100"),
        ("feat(auth): see https://example.com/a/b/7#top", "issue reference"),
        ("# only a comment\n", "empty"),
    ],
)
def test_rejected(message, reason):
    found = check.problems(message)
    assert found
    assert any(reason in problem for problem in found)


def test_every_commit_on_main_so_far_is_accepted():
    # Messages taken from `git log main` when the hook was added: the rule must not reject them.
    # (Only two commits of 2026-11-21, before the rule existed, have no issue number; CI checks
    # the commits of a pull request, so they never come back.)
    history = [
        "fix(auth): the first Google link takes the account over (#17)",
        "build: regenerate openapi.json with the Google sign-in routes (#17)",
        "test(auth): Google sign-in against a fake Google and signed ID tokens (#17)",
        "refactor(auth): build the UserMe adapter once, not on every register (#4)",
        "build: regenerate openapi.json after #14 (#3)",
        (
            "ci: run the shared Python workflow from horizon-infrastructure\n\n"
            "Refs: Horizon-Social-Network-M2-SRE/horizon-infrastructure#1"
        ),
    ]
    assert [m for m in history if check.problems(m)] == []


def test_command_line_exit_codes(tmp_path):
    good, bad = tmp_path / "good", tmp_path / "bad"
    good.write_text("feat(auth): add logout endpoint (#12)\n", encoding="utf-8")
    bad.write_text("wip\n", encoding="utf-8")
    run = [sys.executable, str(SCRIPT)]
    assert subprocess.run([*run, str(good)], check=False).returncode == 0
    rejected = subprocess.run([*run, str(bad)], check=False, capture_output=True, text=True)
    assert rejected.returncode == 1
    assert "commit message rejected: 'wip'" in rejected.stderr
    assert subprocess.run([*run, "-"], check=False, input="docs: x (#2)", text=True).returncode == 0
