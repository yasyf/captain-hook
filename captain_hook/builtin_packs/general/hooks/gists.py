from __future__ import annotations

import re
from itertools import pairwise
from typing import TYPE_CHECKING

from captain_hook import (
    Allow,
    Block,
    CommandMatches,
    CommandSchema,
    CustomCondition,
    Event,
    Headless,
    Input,
    Or,
    Runs,
    Tool,
    hook,
)
from captain_hook.util import proc

if TYPE_CHECKING:
    from captain_hook import Arguments, BaseHookEvent

WORKER = {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}


def method_word(arg: str, following: str | None, long: str) -> str | None:
    if arg in ("-X", long):
        return following
    if arg.startswith("-X"):
        return arg[2:]
    return arg.partition("=")[2] if arg.startswith(f"{long}=") else None


def explicit_methods(args: tuple[str, ...], long: str) -> list[str]:
    return [
        method.upper()
        for arg, following in zip(args, (*args[1:], None), strict=True)
        if (method := method_word(arg, following, long))
    ]


def creates_gist(arguments: Arguments, *, endpoint: re.Pattern[str], long: str, bodies: tuple[str, ...]) -> bool:
    args = arguments.call.args
    return any(endpoint.fullmatch(arg) for arg in args) and (
        methods[-1] == "POST" if (methods := explicit_methods(args, long)) else any(a.startswith(bodies) for a in args)
    )


def gh_creates_gist(arguments: Arguments) -> bool:
    return creates_gist(
        arguments,
        endpoint=re.compile(r"/?gists/?(\?.*)?|https://api\.github\.com/gists/?(\?.*)?"),
        long="--method",
        bodies=("-f", "-F", "--field", "--raw-field", "--input"),
    )


def curl_creates_gist(arguments: Arguments) -> bool:
    return creates_gist(
        arguments,
        endpoint=re.compile(r"https://api\.github\.com/gists/?(\?.*)?"),
        long="--request",
        bodies=("-d", "--data", "--json", "-F", "--form"),
    )


class PiWorker(CustomCondition):
    def check(self, evt: BaseHookEvent) -> bool:
        from captain_hook.harness.registry import current_provider

        return (
            current_provider() == "pi"
            and (pi := proc.agent_ancestor()) is not None
            and (
                not {"-p", "--print"}.isdisjoint(pi.tokens)
                or any(pair in (("--mode", "rpc"), ("--mode", "json")) for pair in pairwise(pi.tokens))
            )
        )


hook(
    Event.PreToolUse,
    only_if=[
        Tool("Bash"),
        Or(
            Runs("gh", "gist", "create"),
            Runs("gh", "gist", "new"),
            CommandMatches(CommandSchema("gh", subcommand=("api",)), only_if=(gh_creates_gist,)),
            CommandMatches(CommandSchema("curl"), only_if=(curl_creates_gist,)),
        ),
        Or(Headless(), PiWorker()),
    ],
    message=(
        "Worker runs never publish gists, since a secret gist is public to anyone with its URL, and PRs "
        "carry made-up data only. Put real evidence in a file on the owner's Mac or on a private cc-present page."
    ),
    block=True,
    mandatory=True,
    tests={
        Input(command="gh gist create rows.txt", env=WORKER): Block(pattern="never publish gists"),
        Input(command="gh gist create --public -d notes rows.txt", env=WORKER): Block(),
        Input(command="gh gist new rows.txt", env=WORKER): Block(),
        Input(command="cat rows.txt | gh gist create -", env=WORKER): Block(),
        Input(command="sh -c 'gh gist create rows.txt'", env=WORKER): Block(),
        Input(command="gh api gists --input body.json", env=WORKER): Block(),
        Input(command="gh api /gists -f description=x -F 'files[a.txt][content]=@a.txt'", env=WORKER): Block(),
        Input(command="gh api -X POST gists", env=WORKER): Block(),
        Input(command="gh api --method=post https://api.github.com/gists", env=WORKER): Block(),
        Input(command="curl -X POST https://api.github.com/gists -d @body.json", env=WORKER): Block(),
        Input(command="curl --json @body.json https://api.github.com/gists", env=WORKER): Block(),
        Input(command="gh gist create rows.txt"): Allow(),
        Input(command="gh gist list", env=WORKER): Allow(),
        Input(command="gh gist view abc123", env=WORKER): Allow(),
        Input(command="gh gist delete abc123 --yes", env=WORKER): Allow(),
        Input(command="gh api gists", env=WORKER): Allow(),
        Input(command="gh api gists/abc123", env=WORKER): Allow(),
        Input(command="gh api -X DELETE gists/abc123", env=WORKER): Allow(),
        Input(command="gh api --method DELETE /gists/abc123", env=WORKER): Allow(),
        Input(command="gh api gists -f per_page=5 -X GET", env=WORKER): Allow(),
        Input(command="curl -X DELETE https://api.github.com/gists/abc123", env=WORKER): Allow(),
        Input(command="curl https://api.github.com/gists", env=WORKER): Allow(),
        Input(command="gh pr create --title x --body y", env=WORKER): Allow(),
        Input(command="echo gh gist create rows.txt", env=WORKER): Allow(),
    },
)
