"""Reject a commit message that is not a Conventional Commit with an issue number (S1-05).

Same rules as horizon-web's commitlint (docs/process/commits-and-reviews.md in horizon-documentation):

    <type>(<scope>): <summary> (#<issue>)      header of at most 100 characters
    feat(auth): add logout endpoint (#12)

The issue reference may also be in the footer (``Refs: #12`` or ``Refs: owner/repo#12``).

    python scripts/check_commit_message.py .git/COMMIT_EDITMSG   # commit-msg hook (pre-commit)
    git log -1 --format=%B | python scripts/check_commit_message.py -   # CI, one commit
"""

import re
import sys

TYPES = ("feat", "fix", "test", "refactor", "docs", "ci", "build", "chore", "perf")
MAX_HEADER = 100
HEADER = re.compile(rf"^(?:{'|'.join(TYPES)})(?:\([a-z0-9][a-z0-9-]*\))?!?: \S.*$")
REFERENCE = re.compile(r"(?:^|[\s(])(?:[\w.-]+/[\w.-]+)?#\d+\b")
# Messages git writes itself, and the fixup commits that `git rebase --autosquash` folds away.
IGNORED = ("Merge ", 'Revert "', "fixup! ", "squash! ", "amend! ")
SCISSORS = "# ------------------------ >8 ------------------------"


def clean(message: str) -> str:
    """The message as git stores it: without comment lines or the `commit -v` diff."""
    message = message.split(SCISSORS, 1)[0]
    return "\n".join(line for line in message.splitlines() if not line.startswith("#")).strip()


def problems(message: str) -> list[str]:
    """Why the message is rejected; empty when it is accepted."""
    message = clean(message)
    if not message:
        return ["the message is empty"]
    header = message.splitlines()[0]
    if header.startswith(IGNORED):
        return []
    found = []
    if not HEADER.match(header):
        found.append(f"the header is not '<type>(<scope>): <summary>' with a type in: {', '.join(TYPES)}")
    if len(header) > MAX_HEADER:
        found.append(f"the header has {len(header)} characters, the limit is {MAX_HEADER}")
    if not REFERENCE.search(message):
        found.append("no issue reference: end the header with (#<issue>) or add 'Refs: #<issue>'")
    return found


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    if argv[1] == "-":
        message = sys.stdin.read()
    else:
        with open(argv[1], encoding="utf-8") as file:
            message = file.read()
    found = problems(message)
    if found:
        header = clean(message).splitlines()[0] if clean(message) else ""
        print(f"commit message rejected: {header!r}", file=sys.stderr)
        for problem in found:
            print(f"  - {problem}", file=sys.stderr)
        print("  example: feat(auth): add logout endpoint (#12)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
