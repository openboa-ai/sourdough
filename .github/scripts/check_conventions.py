"""Check topic names, PR titles and the resulting squash subject."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

TYPES = "feat|fix|docs|refactor|test|ci|build|chore|perf|style|revert"
SUBJECT = re.compile(rf"(?:{TYPES})(?:\([a-z0-9]+(?:[._/-][a-z0-9]+)*\))?!?: (\S.*)")
TOPIC = re.compile(rf"(?:{TYPES}|codex)/([a-z0-9]+(?:-[a-z0-9]+)*)")
FILLER = frozenset(
    "a the wip draft todo tbd fixup temp tmp test tests fix fixes change changes update updates "
    "stuff things misc more some code files cleanup placeholder done ok pass passed works success "
    "none na pending all looks good everything fine successful verified complete changed updated"
    " 작업중 임시 수정 변경 테스트 완료 통과 없음 미정".split()
)


def substantive(value: str) -> bool:
    """Catch blank, unfinished and generic labels without requiring English sentences."""
    words = re.findall(r"[^\W_]+", value.casefold())
    return (
        value.isprintable() and bool(words)
        and words[0] not in {"wip", "draft", "todo", "tbd", "fixup", "작업중", "미정"}
        and any(word not in FILLER and any(c.isalpha() for c in word) for word in words)
        and len(set("".join(words))) >= 3
    )


def valid_subject(subject: str, *, squash: bool = False) -> bool:
    if squash:
        subject = re.sub(r" \(#[1-9][0-9]*\)\Z", "", subject)
    match = SUBJECT.fullmatch(subject)
    return bool(match and len(subject) <= 100 and subject == subject.rstrip() and substantive(match[1])
                and not re.search(r"\b(?:wip|작업중)\b", match[1], re.I))


def dependabot(event: dict) -> bool:
    pr = event["pull_request"]
    author = pr.get("user") or {}
    head = pr.get("head") or {}
    repo_id = (head.get("repo") or {}).get("id")
    return (
        author.get("type") == "Bot" and author.get("login") == "dependabot[bot]"
        and repo_id is not None and repo_id == event.get("repository", {}).get("id")
        and bool(re.fullmatch(r"dependabot/\S+", head.get("ref", "")))
    )


def valid_branch(branch):
    topic = TOPIC.fullmatch(branch)
    return bool(topic and len(branch) <= 80 and substantive(topic[1]))


def errors(event_name, event, *, initial_root=False):
    if event_name == "push":
        commit = event.get("head_commit") or {}
        default = event["repository"]["default_branch"]
        if event.get("ref") != "refs/heads/" + default or not commit.get("id") or commit["id"] != event.get("after"):
            return ["Expected the resulting default-branch commit in the push event."]
        if initial_root and event.get("created") is True and event.get("before") == "0" * 40:
            return []
        subject = commit.get("message", "").partition("\n")[0]
        if not valid_subject(subject, squash=True):
            return ["Keep the conventional PR title in the squash, e.g. fix(queue): retry jobs (#42)."]
        return []

    if event_name != "pull_request":
        return ["Expected a pull_request or main push event."]

    pr = event["pull_request"]
    branch = pr["head"]["ref"]
    problems = []
    if not dependabot(event) and not valid_branch(branch):
        problems.append("Use a descriptive lowercase topic branch up to 80 characters, e.g. fix/42-retry-timeout.")
    if not valid_subject(pr["title"]):
        problems.append("Use a concrete conventional PR title up to 100 characters, e.g. fix(queue): retry jobs.")
    return problems


if __name__ == "__main__":
    payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    event_name = os.environ["GITHUB_EVENT_NAME"]
    initial_root = False
    if event_name == "push" and payload.get("before") == "0" * 40 and payload.get("created") is True:
        # The raw commit headers retain parent IDs even in a shallow checkout.
        obj = subprocess.check_output(["git", "cat-file", "-p", "HEAD"], text=True)
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        initial_root = head == payload.get("after") and not any(
            line.startswith("parent ") for line in obj.partition("\n\n")[0].splitlines()
        )
    problems = errors(event_name, payload, initial_root=initial_root)
    for problem in problems:
        print(problem, file=sys.stderr)
    sys.exit(bool(problems))
