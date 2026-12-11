#!/usr/bin/env python3
"""Next gate version from the latest vMAJOR.MINOR.PATCH tag and the commit subjects since it (SVW-239).

Subjects follow the squash-title rule `[ID-n] type(scope): ...`. `feat` -> minor; `type!:` or a
"BREAKING CHANGE" line -> major; anything else -> patch. Highest bump wins.

    next_version.py LATEST_TAG < subjects.txt   ->  prints e.g. v1.11.0
"""
import re
import sys

TYPE = re.compile(r"^(?:\[[A-Za-z0-9]+-[0-9]+\]\s*)?([a-z]+)(\([^)]*\))?(!)?:")


def bump(latest: str, messages: list[str]) -> str:
    match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", latest.strip())
    if not match:
        raise SystemExit(f"latest tag {latest!r} is not vMAJOR.MINOR.PATCH")
    major, minor, patch = map(int, match.groups())
    level = 0
    for message in messages:
        lines = [line for line in message.strip().splitlines() if line.strip()]
        subject = lines[0] if lines else ""
        if subject.startswith("Merge pull request") and len(lines) > 1:
            subject = lines[1]  # a merge commit carries the PR title on its first body line
        found = TYPE.match(subject)
        if (found and found.group(3)) or "BREAKING CHANGE" in message:
            level = max(level, 2)
        elif found and found.group(1) == "feat":
            level = max(level, 1)
        else:
            level = max(level, 0)
    if level == 2:
        return f"v{major + 1}.0.0"
    if level == 1:
        return f"v{major}.{minor + 1}.0"
    return f"v{major}.{minor}.{patch + 1}"


if __name__ == "__main__":
    text = sys.stdin.read()
    print(bump(sys.argv[1], [m for m in text.split("\x00") if m.strip()]))
