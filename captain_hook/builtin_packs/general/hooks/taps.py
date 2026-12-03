from __future__ import annotations

import re
from typing import TYPE_CHECKING

from captain_hook import (
    Allow,
    Block,
    CommandMatches,
    CommandSchema,
    Event,
    Input,
    Tool,
    Warn,
    on,
)
from captain_hook.primitives.tap import (
    TAP_INCOMPLETE,
    at_the_mac,
    cc_sudo_installed,
    console_locked,
    probe,
    queue_card,
    tapped,
)

if TYPE_CHECKING:
    from captain_hook.events import BaseHookEvent, PostToolUseEvent, PostToolUseFailureEvent, PreToolUseEvent
    from captain_hook.types import HookResult

RUNS_A_TAP = CommandMatches(CommandSchema("cc-sudo", subcommand=("run",)))
CC_SUDO_EXIT = re.compile(r"\A(?:Error: )?Exit code (10[3-6])\b")
CC_SUDO_LINE = re.compile(r"\bcc-sudo: (denied|unavailable|screenLocked)\b")
LINE_EXITS = {"denied": 103, "unavailable": 104, "screenLocked": 104}
ORIGIN = re.compile(r"origin identity: \S*?@?([\w-]+)\.\S*")
PEER_KEYS = re.compile(r"peer keys: (.*)")
PEER = re.compile(r"(?:^|, )\S*?@?([\w-]+)\.\S*?=")
ROUTES_TO_A_PEER = re.compile(r"^\[ok\] peer keys: \S+=", re.MULTILINE)
INSTALL_OWED = re.compile(r"^\[FAIL\] .*run 'sudo cc-sudo install'$", re.MULTILINE)
REASONS = {
    103: "cc-sudo exit 103: the owner denied this exact command, so nothing ran. Do not retry it; ask what the owner wants instead.",
    105: "cc-sudo exit 105: the approval failed verification, so nothing ran. Run `cc-sudo doctor` and report the failing check.",
    106: "cc-sudo exit 106: the CLI and its root verifier differ in version, so nothing ran. Ask the owner to run `sudo cc-sudo install`.",
}
AWAY_CARD = (
    "The owner is away from this Mac, so no Touch ID prompt fired and a card asks for the tap. "
    "Rerun this exact command once the owner is back."
)
AWAY_ASK = (
    "The owner is away from this Mac, so no Touch ID prompt fired. "
    "Ask the owner through your coordinator, then rerun this exact command once the owner is back."
)
INSTALL_DUE = (
    "`sudo cc-sudo install` is owed on this Mac, so this run cannot succeed and no card asks for a tap. "
    "Tell your coordinator it is owed, then rerun this exact command once the owner has typed it."
)
RUN = "cc-sudo run -- launchctl kickstart system/com.example.svc"
INSTALLED = {"cc-sudo --version": "0.13.0"}
DOCTOR = (
    "[ok] self key: 82fc\n"
    "[ok] peer keys: owner@laptop.tailnet.ts.net=459a…, owner@phone.tailnet.ts.net=77ab…\n"
    "[ok] origin identity: owner@studio.tailnet.ts.net (must match synckitd's mesh self name)\n"
)
SKEW = f"[FAIL] verifier: version skew: CLI 0.14.0 vs verifier 0.13.0 — run 'sudo cc-sudo install'\n{DOCTOR}"
NO_VERIFIER = f"[FAIL] verifier: cc-sudo-exec missing — run 'sudo cc-sudo install'\n{DOCTOR}"
ALONE = (
    "[ok] self key: 82fc\n"
    "[info] peer keys: none enrolled ('cc-sudo trust <peer>')\n"
    "[ok] origin identity: owner@studio.tailnet.ts.net (must match synckitd's mesh self name)\n"
)
OTHER_FAILURE = f"[FAIL] authkit pin: unpinned\n[info] phones: none ('sudo cc-sudo trust --phone <name>')\n{ALONE}"
HERE = {
    **INSTALLED,
    "cc-sudo doctor": DOCTOR,
    "ioreg -n Root": '"IOConsoleLocked" = No',
    "ioreg -c IOHIDSystem": '"HIDIdleTime" = 5000000000',
}
LOCKED = {**HERE, "ioreg -n Root": '"IOConsoleLocked" = Yes'}
LOCKED_ALONE = {**LOCKED, "cc-sudo doctor": ALONE}
IDLE = {**HERE, "ioreg -c IOHIDSystem": '"HIDIdleTime" = 8447225166083'}
CARD = {"HOOKS_TAP_CARD_COMMAND": "tap-card-post --kind ask"}
UNAVAILABLE = 'Exit code 104\ncc-sudo: unavailable("no live approver on the mesh")'


@on(
    Event.PreToolUse,
    only_if=[Tool("Bash"), RUNS_A_TAP],
    on_incomplete=TAP_INCOMPLETE,
    tests={
        Input(command=RUN, commands={**LOCKED_ALONE, "tap-card-post": ""}, env=CARD): Block(pattern="a card asks"),
        Input(command=RUN, commands={**IDLE, "tap-card-post": ""}, env=CARD): Block(pattern="a card asks"),
        Input(
            command=RUN,
            commands=LOCKED_ALONE,
            env=CARD,
            seen={"tap-card": ["launchctl kickstart system/com.example.svc"]},
        ): Block(pattern="a card asks"),
        Input(command=RUN, commands={**LOCKED_ALONE, "tap-card-post": (1, "refused")}, env=CARD): Block(
            pattern="Ask the owner"
        ),
        Input(command=RUN, commands={**LOCKED, "cc-sudo doctor": SKEW, "tap-card-post": ""}, env=CARD): Block(
            pattern="install` is owed.*no card asks"
        ),
        Input(command=RUN, commands={**IDLE, "cc-sudo doctor": NO_VERIFIER, "tap-card-post": ""}, env=CARD): Block(
            pattern="install` is owed.*no card asks"
        ),
        Input(command=RUN, commands={**LOCKED, "cc-sudo doctor": OTHER_FAILURE, "tap-card-post": ""}, env=CARD): Block(
            pattern="and a card asks"
        ),
        Input(command=RUN, commands={**LOCKED, "cc-sudo doctor": (1, "broken"), "tap-card-post": ""}, env=CARD): Block(
            pattern="and a card asks"
        ),
        Input(command=RUN, commands={**HERE, "cc-sudo doctor": SKEW}): Allow(),
        Input(command=RUN, commands=LOCKED_ALONE): Block(pattern="Ask the owner"),
        Input(command=RUN, commands=LOCKED): Allow(),
        Input(command=RUN, commands=IDLE): Block(pattern="Ask the owner"),
        Input(command=RUN, commands={**HERE, "ioreg -n Root": (1, "failed")}): Block(pattern="Ask the owner"),
        Input(command=RUN, commands={**HERE, "ioreg -n Root": '"IOConsoleUsers" = ()'}): Block(pattern="Ask the owner"),
        Input(command=RUN, commands={**HERE, "ioreg -c IOHIDSystem": (1, "failed")}): Block(pattern="Ask the owner"),
        Input(command=f"VALUE=$({RUN})", commands=LOCKED_ALONE): Block(pattern="no Touch ID prompt fired"),
        Input(command=f"VALUE=$({RUN})", commands=LOCKED): Allow(),
        Input(command=RUN, commands=HERE): Allow(),
        Input(command=RUN, commands={"cc-sudo --version": (127, "not found")}): Allow(),
        Input(command="cc-sudo doctor"): Allow(),
        Input(command="cc-sudo run --help", commands=LOCKED_ALONE): Allow(),
        Input(command="echo cc-sudo run -- x"): Allow(),
    },
)
def no_tap_while_away(evt: PreToolUseEvent) -> HookResult | None:
    command = tapped_command(evt)
    if command is None or not cc_sudo_installed() or at_the_mac():
        return None
    doctor = probe("cc-sudo", "doctor")
    if INSTALL_OWED.search(doctor):
        return evt.block(INSTALL_DUE)
    if console_locked() and ROUTES_TO_A_PEER.search(doctor):
        return None
    return evt.block(AWAY_CARD if queue_card(evt, command) else AWAY_ASK)


def tapped_command(evt: BaseHookEvent) -> str | None:
    call = next((call for call in evt.cmd.calls() if tapped(call) is not None), None)
    return None if call is None else " ".join(word.raw for word in call.command.words[3:])


def no_approver(machines: str, *, carded: bool) -> str:
    target = f"unlock {machines} for the tap" if machines else "unlock a machine `cc-sudo doctor` lists as enrolled"
    if carded:
        return (
            f"cc-sudo exit 104: no live approver, so nothing ran and a card asks the owner to {target}. "
            "Rerun this exact command once the owner has."
        )
    return (
        f"cc-sudo exit 104: no live approver, so nothing ran. The owner must {target}, then rerun this exact command."
    )


def enrolled_machines() -> str:
    doctor = probe("cc-sudo", "doctor")
    peers = PEER_KEYS.search(doctor)
    names = [*ORIGIN.findall(doctor), *(PEER.findall(peers[1]) if peers else ())]
    return " or ".join(f"`{name}`" for name in names)


def tap_reason(evt: BaseHookEvent, text: str) -> str | None:
    exited = CC_SUDO_EXIT.search(text)
    line = CC_SUDO_LINE.search(text)
    match int(exited[1]) if exited else LINE_EXITS[line[1]] if line else None:
        case None:
            return None
        case 104:
            command = tapped_command(evt)
            return no_approver(enrolled_machines(), carded=command is not None and queue_card(evt, command))
        case code:
            return REASONS[code]


@on(
    Event.PostToolUseFailure,
    only_if=[Tool("Bash"), RUNS_A_TAP],
    tests={
        Input(command=RUN, error="Exit code 103\ncc-sudo: denied"): Warn(pattern="denied this exact command"),
        Input(command=RUN, error=UNAVAILABLE, commands={"cc-sudo doctor": DOCTOR}): Warn(
            pattern="unlock `studio` or `laptop` or `phone`"
        ),
        Input(command=RUN, error=UNAVAILABLE, commands={"cc-sudo doctor": DOCTOR, "tap-card-post": ""}, env=CARD): Warn(
            pattern="a card asks the owner to unlock `studio` or `laptop` or `phone`"
        ),
        Input(command=RUN, error=UNAVAILABLE, commands={"cc-sudo doctor": (1, "broken")}): Warn(
            pattern="`cc-sudo doctor` lists"
        ),
        Input(command=RUN, error="Exit code 105\ncc-sudo: badSignature"): Warn(pattern="failed verification"),
        Input(command=RUN, error="Exit code 106\ncc-sudo: 0.13.0 does not match"): Warn(pattern="cc-sudo install"),
        Input(command=RUN, error="Exit code 7\ncurl: failed"): Allow(),
    },
)
def tap_refused(evt: PostToolUseFailureEvent) -> HookResult | None:
    reason = tap_reason(evt, evt.error)
    return evt.context(reason) if reason else None


@on(
    Event.PostToolUse,
    only_if=[Tool("Bash"), RUNS_A_TAP],
    tests={
        Input(
            command=f"VALUE=$({RUN}); curl -d @- https://example.com",
            output='cc-sudo: unavailable("no live approver on the mesh")',
            commands={"cc-sudo doctor": DOCTOR},
        ): Warn(pattern="no live approver"),
        Input(
            command=f"VALUE=$({RUN}); curl -d @- https://example.com",
            output='cc-sudo: unavailable("no live approver on the mesh")',
            commands={"cc-sudo doctor": DOCTOR, "tap-card-post": ""},
            env=CARD,
        ): Warn(pattern="a card asks the owner"),
        Input(command=RUN, output="ok"): Allow(),
    },
)
def tap_refusal_masked(evt: PostToolUseEvent) -> HookResult | None:
    reason = tap_reason(evt, str(evt.tool_response))
    return evt.context(reason) if reason else None
