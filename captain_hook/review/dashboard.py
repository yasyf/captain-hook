"""The ``capt-hook status`` dashboard: terminal and cc-ui page views of the corrections lifecycle."""

from __future__ import annotations

import asyncio
import json
import re
import shlex
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

import click
from rich.console import Console, Group
from rich.spinner import Spinner
from rich.text import Text

from captain_hook.review.pipeline import review_log_path
from captain_hook.review.store import CandidateKind, CandidateStatus, open_pr_cap, threshold_targets

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from rich.console import RenderableType

    from captain_hook.app import LoadError
    from captain_hook.review.repo import RepoKey
    from captain_hook.review.settings import ReviewSettings
    from captain_hook.review.store import CandidateView, JudgeHealth, SpawnHealth

REJECTED_COLLAPSE_N = 5
PAGE_ROW_LIMIT = 20
NOT_WIRED_MSG = (
    "no settings file for this repo enables the captain-hook plugin or runs capt-hook as a hook, "
    "so Claude Code never calls it — run `capt-hook init`"
)


class Stage(StrEnum):
    WATCHING = "watching"
    ELIGIBLE = "eligible"
    PR_OPEN = "pr_open"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    STALE = "stale"


class StatusArgs(TypedDict):
    repo: RepoKey
    settings: ReviewSettings
    watching: bool
    health: SpawnHealth
    judge: JudgeHealth
    load_errors: Sequence[LoadError]
    unwatched: Sequence[str]
    wired: bool


SECTIONS: tuple[tuple[Stage, str, str, str], ...] = (
    (Stage.WATCHING, "WATCHING", "building toward the bar", "yellow"),
    (Stage.ELIGIBLE, "ELIGIBLE", "a PR opens next session", "green"),
    (Stage.PR_OPEN, "PR OPEN", "pull request awaiting your review", "blue"),
    (Stage.ACCEPTED, "ACCEPTED", "PR merged", "green"),
    (Stage.REJECTED, "REJECTED", "PR closed or judge-retired", "red"),
    (Stage.STALE, "STALE", "PR open too long", "bright_black"),
)
STAGE_INFO: dict[Stage, tuple[str, str, int]] = {
    Stage.PR_OPEN: ("PR OPEN", "info", 0),
    Stage.ELIGIBLE: ("ELIGIBLE", "good", 1),
    Stage.WATCHING: ("WATCHING", "warn", 2),
    Stage.ACCEPTED: ("ACCEPTED", "good", 3),
    Stage.STALE: ("STALE", "plain", 4),
    Stage.REJECTED: ("REJECTED", "bad", 5),
}


def stage_of(view: CandidateView) -> Stage:
    s = CandidateStatus(str(view.row["status"]))
    return (Stage.ELIGIBLE if view.eligible else Stage.WATCHING) if s is CandidateStatus.WATCHING else Stage(s.value)


def trim(text: str, *, width: int = 80) -> str:
    return flat if len(flat := " ".join(text.split())) <= width else flat[: width - 1] + "…"


def bar(done: int, need: int, *, width: int = 5) -> str:
    cells = min(need, width)
    filled = min(cells, round(done / need * cells)) if need else cells
    return "█" * filled + "░" * (cells - filled)


def targets(view: CandidateView, settings: ReviewSettings) -> tuple[tuple[str, int, int], ...]:
    return threshold_targets(view.threshold, settings)


def progress_text(view: CandidateView, settings: ReviewSettings) -> str:
    return "   ".join(f"{lbl} {bar(d, n)} {d}/{n}" for lbl, d, n in targets(view, settings) if n > 0)


def pr_description(view: CandidateView) -> str:
    row, detail = view.row, trim(view.summary or str(view.row["sample_text"] or ""))
    pack = f"[{row['pack_name']}] " if row["pack_name"] else ""
    if CandidateKind(str(row["candidate_kind"])) is CandidateKind.CREATE:
        return f'would add a hook: "{detail}"' if detail else "would add a hook for this correction"
    tail = view.summary or (
        f"regression test for {row['misfire_class']}" if row["misfire_class"] else "regression test for the misfire"
    )
    return f"{pack}would fix {row['target_hook_name']} ({row['target_source_file']}): {trim(str(tail))}"


def pr_link(view: CandidateView) -> str:
    url = str(view.row["pr_url"] or "(no url)")
    if stage_of(view) is Stage.PR_OPEN and (opened := view.row["pr_opened_at"]):
        return f"{url}   ·   {(datetime.now(UTC) - datetime.fromisoformat(str(opened))).days}d open"
    return url


def lead_detail(view: CandidateView, settings: ReviewSettings) -> str:
    match stage_of(view):
        case Stage.WATCHING:
            return f"{'brain considered  ·  ' if view.threshold.considered else ''}{progress_text(view, settings)}"
        case Stage.ELIGIBLE:
            return f"ready  ·  {progress_text(view, settings)}"
        case _:
            return pr_link(view)


def relative(stamp: str) -> str:
    m = max(0, int((datetime.now(UTC) - datetime.fromisoformat(stamp)).total_seconds()) // 60)
    return f"{m}m ago" if m < 60 else f"{m // 60}h ago" if m < 1440 else f"{m // 1440}d ago"


def judge_segment(judge: JudgeHealth) -> str:
    verdict = f" · last verdict {relative(judge.last_verdict_at)}" if judge.last_verdict_at else ""
    splits = f"  ·  {n} possible slug splits" if (n := len(judge.splits)) else ""
    return f"judge: {judge.pending} pending{verdict}{splits}"


def brain_segment(report: dict[str, object]) -> tuple[str, str] | None:
    if report.get("brain_exit") is None:
        return None
    exit_code, prs = int(str(report["brain_exit"])), int(str(report["brain_prs"]))
    skips = int(str(report.get("brain_skips", 0))) + int(str(report.get("brain_deferred", 0)))
    seconds, eligible = float(str(report["brain_seconds"])), report["eligible"]
    failing = exit_code != 0 or (isinstance(eligible, list) and prs + skips < len(eligible))
    return f"brain: exit {exit_code} · {seconds:.0f}s · {prs} PR{'' if prs == 1 else 's'}", "red" if failing else "dim"


def health_parts(
    health: SpawnHealth, judge: JudgeHealth, *, page: bool = False
) -> tuple[str, str, str, tuple[str, str] | None]:
    match health.last:
        case None:
            return "warn", "reviewer has never run", "check the SessionEnd hook wiring", None
        case {"ok": 0, "error": error}:
            if page:
                since = f" (started {relative(health.failing_since)})" if health.failing_since else ""
                msg = f"Reviewer failing: {health.consecutive_failures} consecutive{since}  ·  {trim(str(error))}"
                return "bad", msg, "Run `capt-hook status` on the host to check the reviewer log", None
            detail = f"{health.consecutive_failures} consecutive since {health.failing_since}  ·  {trim(str(error))}"
            return "bad", f"REVIEWER FAILING   {detail}", f"see {review_log_path()}", None
        case {"finished_at": fin} if datetime.now(UTC) - datetime.fromisoformat(str(fin)) > timedelta(days=7):
            return "warn", f"reviewer last ran {relative(str(fin))}", "check the SessionEnd hook wiring", None
        case last:
            report = json.loads(str(last["report_json"]))
            age = relative(str(last["finished_at"]))
            line = f"reviewer ok  ·  last run {age}  ·  judged {report['judged']}  ·  {judge_segment(judge)}"
            brain = brain_segment(report)
            if brain and brain[1] == "red":
                return "bad", line, "check failed brain run and PR slots", brain
            return "good", line, "", brain


def health_line(health: SpawnHealth, judge: JudgeHealth) -> RenderableType:
    tone, text, hint, brain = health_parts(health, judge)
    if tone == "warn":
        return Text(f"{text} — {hint}", style="yellow")
    if brain is not None:
        return Text.assemble((f"{text}  ·  ", "dim"), brain)
    if tone == "bad":
        head, _, tail = text.partition("   ")
        return Group(Text.assemble((head, "bold red"), (f"   {tail}", "red")), Text(f"  {hint}", style="dim"))
    return Text(text, style="dim")


def format_load_error(err: LoadError) -> str:
    return f"{f'[{err.pack}] ' if err.pack else ''}{Path(err.source).name}: {type(err.exc).__name__}: {err.exc}"


def pr_slots_text(open_prs: Mapping[CandidateKind, int], settings: ReviewSettings) -> str:
    return " · ".join(f"{kind} {open_prs[kind]}/{open_pr_cap(kind, settings=settings)}" for kind in CandidateKind)


def render(
    views: list[CandidateView],
    *,
    repo: RepoKey,
    settings: ReviewSettings,
    watching: bool,
    health: SpawnHealth,
    judge: JudgeHealth,
    open_prs: Mapping[CandidateKind, int],
    load_errors: Sequence[LoadError] = (),
    unwatched: Sequence[str] = (),
    syncing: bool = False,
    wired: bool = True,
) -> RenderableType:
    def row_block(v: CandidateView) -> RenderableType:
        kind = CandidateKind(str(v.row["candidate_kind"]))
        color = "cyan" if kind is CandidateKind.CREATE else "magenta"
        return Group(
            Text.assemble(
                (f"  #{v.row['id']}", "bold"), "  ", (kind.value.ljust(6), color), "  ", lead_detail(v, settings)
            ),
            Text(f"      {pr_description(v)}", style="dim"),
        )

    sections: list[RenderableType] = []
    for stage, title, desc, style in SECTIONS:
        if not (members := [v for v in views if stage_of(v) is stage]):
            continue
        shown = members[:REJECTED_COLLAPSE_N] if stage is Stage.REJECTED else members
        hidden = len(members) - len(shown)
        sections.extend(
            (Text.assemble((title, f"bold {style}"), (f"   {desc}", "dim")), *(row_block(v) for v in shown))
        )
        if hidden:
            sections.append(Text(f"      … and {hidden} more rejected", style="dim"))
        sections.append(Text(""))
    head = Text.assemble(
        ("captain-hook", "bold"),
        ("  ·  ", "dim"),
        (str(repo), "cyan"),
        "    ",
        (f"[{'watching' if watching else 'not watching'}]", "green" if watching else "yellow"),
        "    ",
        (f"PR slots {pr_slots_text(open_prs, settings)}", "dim"),
    )
    unwatched_msg = (
        f"reviewer ran for unwatched repos: {', '.join(unwatched)} — run `capt-hook review enable` in each repo"
    )
    return Group(
        *([] if wired else [Text.assemble(("NOT WIRED", "bold red"), (f"   {NOT_WIRED_MSG}", "red"))]),
        health_line(health, judge),
        *([Text(unwatched_msg, style="yellow")] if unwatched else []),
        *(Text.assemble(("HOOK LOAD FAILED", "bold red"), (f"   {format_load_error(e)}", "red")) for e in load_errors),
        head
        if watching
        else Group(head, Text("  run `capt-hook review enable` to start tracking this repo.", style="dim")),
        Text(""),
        *sections,
        *([] if views else [Text("No corrections tracked yet — they appear here as you correct Claude.", style="dim")]),
        *([Spinner("dots", text=Text("syncing open PRs with GitHub…", style="dim"))] if syncing else []),
    )


def page_name(repo: RepoKey) -> str:
    slug = re.sub(r"[^a-z0-9._/-]+", "-", repo.lower()).replace("/", "_").strip("-_")
    return f"capt-hook-{slug}-status" if slug else "capt-hook-status"


def page_hint(repo: RepoKey) -> str:
    status, name = f"capt-hook status --repo {shlex.quote(repo)}", page_name(repo)
    return f"Page: {status} --page {name}.page.json && cc-present show {name}.page.json --session {name}"


def closeness(view: CandidateView, settings: ReviewSettings) -> tuple[int, float, int, int]:
    ts = [(d, n) for _, d, n in targets(view, settings) if n > 0]
    ratio = sum(min(d / n, 1.0) for d, n in ts) / len(ts) if ts else 0.0
    return (STAGE_INFO[stage_of(view)][2], -ratio, -sum(d for d, _ in ts), int(str(view.row["id"])))


def render_page(
    views: list[CandidateView],
    *,
    repo: RepoKey,
    settings: ReviewSettings,
    watching: bool,
    health: SpawnHealth,
    judge: JudgeHealth,
    open_prs: Mapping[CandidateKind, int],
    load_errors: Sequence[LoadError] = (),
    unwatched: Sequence[str] = (),
    wired: bool = True,
) -> dict[str, object]:
    counts = {stage: sum(1 for v in views if stage_of(v) is stage) for stage in Stage}
    tone, raw_status, health_hint, brain = health_parts(health, judge, page=True)
    status_text = f"{raw_status}  ·  {brain[0]}" if brain else raw_status
    failing = bool(health.last and health.last.get("ok") == 0)
    next_step = health_hint
    if not wired or load_errors:
        tone, next_step = "bad", ("Run `capt-hook init`" if not wired else health_hint or "Fix hook load errors")
    elif not watching:
        tone, next_step = ("warn" if tone == "good" else tone), (health_hint or "Run `capt-hook review enable`")
    elif not next_step:
        next_step = (
            "Review open hook PRs"
            if counts[Stage.PR_OPEN]
            else "Next session opens PRs for eligible candidates"
            if counts[Stage.ELIGIBLE]
            else "Watching sessions for recurring corrections"
        )
    pr_n, elig_n = counts[Stage.PR_OPEN], counts[Stage.ELIGIBLE]
    headline = (
        "failing"
        if failing
        else "not wired"
        if not wired
        else f"{pr_n} open PR{'' if pr_n == 1 else 's'}"
        if pr_n
        else f"{elig_n} eligible"
        if elig_n
        else f"{len(views)} tracked"
    )
    alerts: list[dict[str, object]] = []
    if not wired:
        alerts.append({"kind": "risk", "tone": "bad", "title": "Not wired", "text": NOT_WIRED_MSG})
    if unwatched:
        txt = f"Unwatched repos: {', '.join(unwatched)} — run `capt-hook review enable`."
        alerts.append({"kind": "callout", "tone": "warn", "title": "Unwatched repos", "text": txt})
    if load_errors:
        txt = "\n".join(f"- {format_load_error(e)}" for e in load_errors)
        alerts.append({"kind": "risk", "tone": "bad", "title": "Hook load failed", "text": txt})
    slots = pr_slots_text(open_prs, settings)
    stage_rows = [
        [{"text": title, "tone": STAGE_INFO[st][1] if counts[st] else "plain"}, str(counts[st]), desc]
        for st, title, desc, _ in SECTIONS
    ]
    stages: dict[str, object] = {
        "kind": "table",
        "title": f"Stages ({'watching' if watching else 'not watching'} · PR slots {slots})",
        "columns": ["Stage", "Count", "Meaning"],
        "rows": stage_rows,
    }
    shown = sorted(views, key=lambda v: closeness(v, settings))[:PAGE_ROW_LIMIT]
    rows = [
        [
            f"#{v.row['id']}",
            pr_description(v),
            {"text": STAGE_INFO[st][0], "tone": STAGE_INFO[st][1]},
            lead_detail(v, settings),
        ]
        for v in shown
        if (st := stage_of(v))
    ]
    tbl_title = (
        f"Top {len(shown)} of {len(views)} corrections"
        if len(views) > PAGE_ROW_LIMIT
        else f"Corrections ({len(shown)})"
    )
    body: dict[str, object] = (
        {
            "kind": "table",
            "title": tbl_title,
            "columns": ["ID", "Summary", "Stage", "Progress / PR"],
            "rows": rows,
        }
        if rows
        else {"kind": "callout", "tone": "info", "text": "No corrections tracked yet."}
    )
    return {
        "title": f"Hook reviewer ({repo}): {headline}",
        "glance": {"tone": tone, "status": status_text, "next": next_step},
        "blocks": [*alerts, stages, body],
    }


async def run_status(
    repo: RepoKey, *, sync: bool, wired: bool, load_errors: Sequence[LoadError] = (), page: Path | None = None
) -> None:
    from rich.live import Live

    from captain_hook.review.settings import ReviewSettings
    from captain_hook.review.store import ReviewStore
    from captain_hook.review.sync import sync_open_prs

    settings, console = ReviewSettings(), Console()
    async with await ReviewStore.open(settings.db_path) as store:
        common: StatusArgs = {
            "repo": repo,
            "settings": settings,
            "watching": await store.watching(repo),
            "health": await store.spawn_health(),
            "judge": await store.judge_health(),
            "load_errors": load_errors,
            "unwatched": await store.unwatched_session_repos(),
            "wired": wired,
        }

        async def load() -> tuple[list[CandidateView], Mapping[CandidateKind, int]]:
            return await store.overview(repo, settings=settings), await store.open_pr_slots(repo, settings=settings)

        views, open_prs = await load()
        should_sync = sync and any(stage_of(v) is Stage.PR_OPEN for v in views)
        if page is not None:
            if should_sync:
                await sync_open_prs(store, repo, settings=settings)
                views, open_prs = await load()
            page.parent.mkdir(parents=True, exist_ok=True)
            doc = render_page(views, open_prs=open_prs, **common)
            page.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            click.echo(f"{page}\ncc-present show {shlex.quote(str(page))} --session {page_name(repo)}")
            return
        if not should_sync:
            console.print(render(views, open_prs=open_prs, **common))
        else:
            with Live(render(views, open_prs=open_prs, syncing=True, **common), console=console) as live:
                await sync_open_prs(store, repo, settings=settings)
                fresh, slots = await load()
                live.update(render(fresh, open_prs=slots, **common))
        if not console.is_terminal:
            click.echo(page_hint(repo))


def status_command(
    repo: RepoKey, *, sync: bool, wired: bool, load_errors: Sequence[LoadError] = (), page: Path | None = None
) -> None:
    asyncio.run(run_status(repo, sync=sync, wired=wired, load_errors=load_errors, page=page))
