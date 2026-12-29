from __future__ import annotations

import gc
import os
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from captain_hook.turn import unmarked_origin
from captain_hook.util import reqenv


def overrides(env: dict[str, str], *, cwd: str = "/work", session_id: str = "sess") -> reqenv.RequestOverrides:
    return reqenv.RequestOverrides(env=env, cwd=cwd, client_ppid=17, session_id=session_id)


class TestWhitelist:
    @pytest.mark.parametrize(
        "key",
        [
            "CAPT_HOOK_X",
            "CAPTAIN_HOOK_STATE_DIR",
            "HOOKS_PROFILE",
            "CLAUDE_PROJECT_DIR",
            "FACTORY_A",
            "XDG_CACHE_HOME",
            "CEREBRAS_API_KEY",
            "ORCA_TERMINAL_HANDLE",
            "CURSOR_VERSION",
            "CURSOR_AGENT_SOCKET",
            "CURSOR_TRACE_ID",
            "CLAUDECODE",
            "AI_AGENT",
            "PI_SESSION_ID",
            "PI_PROJECT_DIR",
        ],
    )
    def test_prefixed_and_exact_keys_are_whitelisted(self, key: str) -> None:
        assert reqenv.is_whitelisted(key)

    @pytest.mark.parametrize(
        "key",
        [
            "PATH",
            "HOME",
            "XDG_DATA_HOME",
            "PWD",
            "SHELL",
            "CODEX_API_KEY",
            "CODEX_HOME",
            "CODEX_THREAD_ID",
            "CODEX_CI",
            "CODEX_SANDBOX",
        ],
    )
    def test_unrelated_keys_are_not_whitelisted(self, key: str) -> None:
        assert not reqenv.is_whitelisted(key)


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, False),
        ({"PI_CODING_AGENT_MODE": "tui"}, False),
        ({"PI_CODING_AGENT_MODE": "rpc"}, True),
        ({"PI_CODING_AGENT_MODE": "json"}, True),
        ({"PI_CODING_AGENT_MODE": "print"}, True),
        ({"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}, True),
    ],
)
def test_request_mode_determines_headless_execution(
    env: dict[str, str], expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PI_CODING_AGENT_MODE", "json")
    with reqenv.use_request(overrides(env)):
        assert reqenv.is_headless() is expected


@pytest.mark.parametrize(
    ("mode", "expected"), [("tui", "typed"), ("json", "sdk_brief"), ("print", "sdk_brief"), ("rpc", "sdk_brief")]
)
def test_pi_prompt_without_marker_is_owner_typed_only_in_tui(mode: str, expected: str) -> None:
    with reqenv.use_request(overrides({"PI_CODING_AGENT_MODE": mode})):
        assert unmarked_origin(first=False, has_root=False) == expected


class TestGetenv:
    def test_unbound_reads_process_environ(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/cold")
        assert reqenv.current() is None
        assert reqenv.getenv("CLAUDE_PROJECT_DIR") == "/cold"

    def test_bound_whitelisted_key_resolves_from_request_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/cold")
        with reqenv.use_request(overrides({"CLAUDE_PROJECT_DIR": "/warm"})):
            assert reqenv.getenv("CLAUDE_PROJECT_DIR") == "/warm"

    def test_bound_whitelisted_absent_is_authoritatively_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A daemon-inherited whitelisted var must never leak into a request that omits it.
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/daemon-inherited")
        with reqenv.use_request(overrides({"CAPT_HOOK_CLIENT_TIMEOUT": "1s"})):
            assert reqenv.getenv("CLAUDE_PROJECT_DIR") is None
            assert reqenv.getenv("CLAUDE_PROJECT_DIR", "fallback") == "fallback"

    def test_bound_non_whitelisted_key_passes_through_to_process_environ(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PATH", "/bin:/usr/bin")
        with reqenv.use_request(overrides({"PATH": "/should-be-ignored"})):
            assert reqenv.getenv("PATH") == "/bin:/usr/bin"

    def test_default_survives_typed_non_string(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
        assert reqenv.getenv("CLAUDE_PROJECT_DIR", 10.0) == 10.0


class TestProvider:
    @pytest.mark.parametrize("value", ["claude", "codex", "cursor", "cursor_cloud", "pi"])
    def test_reads_explicit_request_provider(self, value: str) -> None:
        with reqenv.use_request(overrides({"CAPT_HOOK_PROVIDER": value})):
            assert reqenv.provider() == value

    def test_omitted_provider_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CAPT_HOOK_PROVIDER", "codex")
        with reqenv.use_request(overrides({})):
            assert reqenv.provider() is None

    @pytest.mark.parametrize(
        ("key", "value", "expected"),
        [
            ("CLAUDE_PROJECT_DIR", "/repo", "claude"),
            ("CLAUDECODE", "1", "claude"),
            ("PI_SESSION_ID", "pi-1", "pi"),
            ("AI_AGENT", "pi", "pi"),
        ],
    )
    def test_detects_provider_from_harness_env(self, key: str, value: str, expected: str) -> None:
        with reqenv.use_request(overrides({key: value})):
            assert reqenv.provider() == expected

    @pytest.mark.parametrize("key", ["CODEX_HOME", "CODEX_THREAD_ID", "CODEX_CI", "CODEX_SANDBOX"])
    def test_codex_env_vars_never_autodetect_codex(self, key: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(key, "1")
        with reqenv.use_request(overrides({key: "1"})):
            assert reqenv.provider() is None

    @pytest.mark.parametrize(
        "other_env",
        [
            {"PI_SESSION_ID": "pi-1"},
            {"AI_AGENT": "pi"},
            {"CURSOR_VERSION": "1.0"},
            {"CURSOR_AGENT_SOCKET": "/run/cursor/api.sock"},
            {"CODEX_HOME": "/codex", "CODEX_THREAD_ID": "t-1"},
        ],
    )
    def test_claude_env_wins_over_other_harness_env(self, other_env: dict[str, str]) -> None:
        with reqenv.use_request(overrides(other_env | {"CLAUDECODE": "1"})):
            assert reqenv.provider() == "claude"
        with reqenv.use_request(overrides(other_env | {"CLAUDE_PROJECT_DIR": "/repo"})):
            assert reqenv.provider() == "claude"
        with reqenv.use_request(overrides(other_env | {"CLAUDECODE": "1", "CAPT_HOOK_PROVIDER": "pi"})):
            assert reqenv.provider() == "pi"

    def test_cursor_trace_id_autodetects_cursor(self) -> None:
        with reqenv.use_request(overrides({"CURSOR_TRACE_ID": "trace-abc"})):
            assert reqenv.provider() == "cursor"

    def test_default_agent_socket_on_disk_autodetects_cursor_cloud(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sock = tmp_path / "api.sock"
        monkeypatch.setattr(reqenv, "DEFAULT_AGENT_SOCKET", str(sock))
        with reqenv.use_request(overrides({})):
            assert reqenv.provider() is None

        sock.touch()
        with reqenv.use_request(overrides({})):
            assert reqenv.provider() == "cursor_cloud"

        with reqenv.use_request(overrides({"CAPT_HOOK_PROVIDER": "claude"})):
            assert reqenv.provider() == "claude"

    @pytest.mark.parametrize("value", ["", "unknown", "Codex"])
    def test_unknown_provider_is_rejected(self, value: str) -> None:
        with reqenv.use_request(overrides({"CAPT_HOOK_PROVIDER": value})):
            with pytest.raises(ValueError, match="unsupported hook provider"):
                reqenv.provider()


class TestSessionEnv:
    @pytest.mark.parametrize(
        ("env", "expected"),
        [
            pytest.param({}, "CLAUDE_CODE_SESSION_ID", id="default"),
            pytest.param({"CLAUDECODE": "1"}, "CLAUDE_CODE_SESSION_ID", id="claude_env"),
            pytest.param({"CAPT_HOOK_PROVIDER": "claude"}, "CLAUDE_CODE_SESSION_ID", id="explicit_claude"),
            pytest.param({"PI_SESSION_ID": "pi-1"}, "PI_SESSION_ID", id="pi_session_env"),
            pytest.param({"AI_AGENT": "pi"}, "PI_SESSION_ID", id="pi_ai_agent"),
            pytest.param({"CAPT_HOOK_PROVIDER": "pi"}, "PI_SESSION_ID", id="explicit_pi"),
        ],
    )
    def test_session_env_var_matches_harness(self, env: dict[str, str], expected: str) -> None:
        with reqenv.use_request(overrides(env)):
            assert reqenv.session_env_var() == expected

    def test_session_env_var_respects_explicit_provider_argument(self) -> None:
        with reqenv.use_request(overrides({"CLAUDECODE": "1"})):
            assert reqenv.session_env_var("pi") == "PI_SESSION_ID"
            assert reqenv.session_env_var("claude") == "CLAUDE_CODE_SESSION_ID"

    @pytest.mark.parametrize(
        ("env", "environment", "expected"),
        [
            pytest.param({}, " HOME=/Users/dev CLAUDE_CODE_SESSION_ID=s1 CLAUDECODE=1", {"s1"}, id="claude_default"),
            pytest.param(
                {"CLAUDECODE": "1"},
                " CLAUDE_CODE_SESSION_ID=s1 PI_SESSION_ID=p1",
                {"s1"},
                id="claude_ignores_pi_var",
            ),
            pytest.param(
                {"CAPT_HOOK_PROVIDER": "claude"},
                " HOME=/Users/dev PI_SESSION_ID=p1 PI_CODING_AGENT=1",
                set(),
                id="claude_does_not_match_pi_only",
            ),
            pytest.param(
                {"CAPT_HOOK_PROVIDER": "pi"},
                " HOME=/Users/dev PI_SESSION_ID=p1 PI_CODING_AGENT=1",
                {"p1"},
                id="pi",
            ),
            pytest.param(
                {"PI_CODING_AGENT": "1"},
                " CLAUDE_CODE_SESSION_ID=s1 PI_SESSION_ID=p1",
                {"p1"},
                id="pi_inferred_ignores_claude_var",
            ),
            pytest.param(
                {"CAPT_HOOK_PROVIDER": "pi", "CLAUDECODE": "1"},
                " CLAUDE_CODE_SESSION_ID=s1 PI_SESSION_ID=p1",
                {"p1"},
                id="pi_started_from_claude_ignores_claude_var",
            ),
            pytest.param(
                {"CAPT_HOOK_PROVIDER": "pi"},
                " HOME=/Users/dev CLAUDE_CODE_SESSION_ID=s1 CLAUDECODE=1",
                set(),
                id="pi_does_not_match_claude_only",
            ),
            pytest.param({}, " XCLAUDE_CODE_SESSION_ID=s1", set(), id="claude_prefixed_name"),
            pytest.param({"CAPT_HOOK_PROVIDER": "pi"}, " XPI_SESSION_ID=p1", set(), id="pi_prefixed_name"),
            pytest.param({}, "", set(), id="empty"),
        ],
    )
    def test_session_env_ids_matches_only_active_harness_var(
        self, env: dict[str, str], environment: str, expected: set[str]
    ) -> None:
        with reqenv.use_request(overrides(env)):
            assert reqenv.session_env_ids(environment) == expected


class TestEnvMap:
    def test_unbound_is_the_process_environ(self) -> None:
        assert reqenv.env_map() is os.environ

    def test_bound_overlays_request_env_on_process_environ(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PATH", "/bin")
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/cold")
        with reqenv.use_request(overrides({"CLAUDE_PROJECT_DIR": "/warm"})):
            env = reqenv.env_map()
            assert env["PATH"] == "/bin"
            assert env["CLAUDE_PROJECT_DIR"] == "/warm"

    def test_bound_strips_whitelisted_key_absent_from_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The B1 probe: a worker started with CLAUDE_CONFIG_DIR=/account-a must not leak it into a
        # request that omitted it — call_cli children would otherwise inherit account-a's config.
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/account-a")
        monkeypatch.setenv("PATH", "/bin")
        with reqenv.use_request(overrides({"CLAUDE_PROJECT_DIR": "/warm"})):
            env = reqenv.env_map()
            assert "CLAUDE_CONFIG_DIR" not in env  # whitelisted + absent from request → stripped, not inherited
            assert env["CLAUDE_PROJECT_DIR"] == "/warm"  # request-provided whitelisted key survives
            assert env["PATH"] == "/bin"  # non-whitelisted daemon env still inherited verbatim


class TestCwd:
    def test_unbound_is_process_cwd(self) -> None:
        assert reqenv.cwd() == Path.cwd()

    def test_bound_uses_request_cwd(self) -> None:
        with reqenv.use_request(overrides({}, cwd="/req/dir")):
            assert reqenv.cwd() == Path("/req/dir")


class TestUseRequest:
    def test_binding_is_scoped_and_resets_on_exit(self) -> None:
        assert reqenv.current() is None
        with reqenv.use_request(overrides({})) as bound:
            assert reqenv.current() is bound
        assert reqenv.current() is None


class TestShared:
    def test_unbound_computes_on_every_call(self) -> None:
        runs: list[str] = []

        def compute() -> int:
            runs.append("scan")
            return len(runs)

        assert [reqenv.shared("scan", compute), reqenv.shared("scan", compute)] == [1, 2]

    def test_bound_computes_once_and_hands_every_caller_the_same_object(self) -> None:
        first: list[str] = []
        with reqenv.use_request(overrides({})):
            held = reqenv.shared("scan", lambda: first)
            again = reqenv.shared("scan", lambda: ["a later caller's compute never runs"])
        assert (held is first, again is first) == (True, True)

    def test_keys_are_computed_separately(self) -> None:
        with reqenv.use_request(overrides({})):
            lanes = reqenv.shared("lanes", lambda: 1)
            other = reqenv.shared(("lanes", "other"), lambda: 2)
            again = reqenv.shared("lanes", lambda: 3)
        assert (lanes, other, again) == (1, 2, 1)

    def test_each_request_computes_its_own(self) -> None:
        runs: list[str] = []
        results: list[int] = []

        def compute() -> int:
            runs.append("scan")
            return len(runs)

        for _ in range(2):
            with reqenv.use_request(overrides({}, session_id="same")):
                results += [reqenv.shared("scan", compute), reqenv.shared("scan", compute)]
        assert results == [1, 1, 2, 2]

    def test_a_failed_compute_is_not_kept(self) -> None:
        attempts: list[str] = []

        def flaky() -> str:
            attempts.append("scan")
            if len(attempts) == 1:
                raise OSError("disk")
            return "lanes"

        with reqenv.use_request(overrides({})):
            with pytest.raises(OSError, match="disk"):
                reqenv.shared("scan", flaky)
            kept = (reqenv.shared("scan", flaky), reqenv.shared("scan", flaky))
        assert (kept, attempts) == (("lanes", "lanes"), ["scan", "scan"])

    def test_a_finished_compute_is_released_while_its_result_is_kept(self) -> None:
        class Scanned:
            pass

        def scan(scanned: Scanned) -> str:
            return "lanes"

        source = Scanned()
        seen = weakref.ref(source)
        with reqenv.use_request(overrides({})):
            first = reqenv.shared("scan", partial(scan, source))
            del source
            gc.collect()
            assert (first, seen(), reqenv.shared("scan", lambda: "rescanned")) == ("lanes", None, "lanes")

    def test_a_failed_compute_is_released_and_the_next_caller_runs_its_own(self) -> None:
        class Scanned:
            pass

        attempts: list[str] = []

        def scan(scanned: Scanned) -> str:
            attempts.append("scan")
            raise OSError("disk")

        source = Scanned()
        seen = weakref.ref(source)
        with reqenv.use_request(overrides({})):
            with pytest.raises(OSError, match="disk"):
                reqenv.shared("scan", partial(scan, source))
            del source
            gc.collect()
            assert (seen(), reqenv.shared("scan", lambda: "another caller"), attempts) == (
                None,
                "another caller",
                ["scan"],
            )

    def test_a_later_hook_reads_its_own_live_branch_after_the_first_hook_released_its_branch(self) -> None:
        from captain_hook.transcripts import TranscriptPins

        pins = TranscriptPins(lambda: "transcript")
        first, second = pins.branch(), pins.branch()

        def failing() -> str:
            try:
                first.resolve()
                raise ValueError("scan failed")
            finally:
                first.release()

        with reqenv.use_request(overrides({})):
            with pytest.raises(ValueError, match="scan failed"):
                reqenv.shared("lanes", failing)
            assert (
                reqenv.shared("lanes", lambda: f"{second.resolve()} on the live branch")
                == "transcript on the live branch"
            )

    def test_concurrent_hooks_of_one_request_run_one_compute(self) -> None:
        entered, release = threading.Event(), threading.Event()
        runs: list[str] = []

        def compute() -> tuple[str, ...]:
            runs.append("scan")
            entered.set()
            assert release.wait(10)
            return ("desk",)

        with reqenv.use_request(overrides({})), ThreadPoolExecutor(max_workers=4) as pool:
            hooks = [pool.submit(copy_context().run, reqenv.shared, "scan", compute) for _ in range(4)]
            assert entered.wait(10)
            release.set()
            results = [hook.result(timeout=10) for hook in hooks]
        assert (runs, [result is results[0] for result in results], results[0]) == (["scan"], [True] * 4, ("desk",))

    def test_a_running_compute_does_not_hold_the_request_memo(self) -> None:
        entered, release = threading.Event(), threading.Event()

        def slow() -> str:
            entered.set()
            assert release.wait(10)
            return "slow"

        with reqenv.use_request(overrides({})) as bound, ThreadPoolExecutor(max_workers=2) as pool:
            scan = pool.submit(copy_context().run, reqenv.shared, "slow", slow)
            assert entered.wait(10)
            fast = pool.submit(copy_context().run, reqenv.shared, "fast", lambda: "fast")
            during = (fast.result(timeout=10), bound.memo.lock.locked())
            release.set()
            assert (during, scan.result(timeout=10)) == (("fast", False), "slow")

    def test_a_compute_may_ask_for_another_key(self) -> None:
        with reqenv.use_request(overrides({})):
            assert reqenv.shared("outer", lambda: reqenv.shared("inner", lambda: 1) + 1) == 2

    def test_waiting_hooks_run_their_own_compute_after_the_first_one_fails_and_share_one_success(self) -> None:
        entered, release = threading.Event(), threading.Event()
        ran: list[str] = []

        def failing() -> tuple[str, ...]:
            ran.append("first")
            entered.set()
            assert release.wait(10)
            raise OSError("disk")

        def waiter(name: str) -> tuple[str, ...]:
            ran.append(name)
            return (name,)

        with reqenv.use_request(overrides({})), ThreadPoolExecutor(max_workers=4) as pool:
            first = pool.submit(copy_context().run, reqenv.shared, "scan", failing)
            assert entered.wait(10)
            waiting = [
                pool.submit(copy_context().run, reqenv.shared, "scan", partial(waiter, f"waiter-{n}")) for n in range(3)
            ]
            release.set()
            with pytest.raises(OSError, match="disk"):
                first.result(timeout=10)
            results = [hook.result(timeout=10) for hook in waiting]
        assert (
            len(ran),
            ran[0],
            ran[1] in {"waiter-0", "waiter-1", "waiter-2"},
            results[0],
            [result is results[0] for result in results],
        ) == (
            2,
            "first",
            True,
            (ran[1],),
            [True] * 3,
        )


class TestCheckpoint:
    def test_is_a_no_op_outside_a_fan_out(self) -> None:
        reqenv.checkpoint()

    def test_passes_until_the_flag_is_set_then_raises(self) -> None:
        flag = reqenv.Cutoff()
        with reqenv.abandonable(flag):
            reqenv.checkpoint()
            flag.set()
            with pytest.raises(reqenv.Abandoned):
                reqenv.checkpoint()
        reqenv.checkpoint()

    def test_an_abandoned_hook_stops_walking_a_tree(self, tmp_path: Path) -> None:
        from captain_hook.util.globbing import walked_paths
        from captain_hook.util.vcs import scanned_names

        (tmp_path / "nested").mkdir()
        flag = reqenv.Cutoff()
        flag.set()
        with reqenv.abandonable(flag):
            with pytest.raises(reqenv.Abandoned):
                list(walked_paths(tmp_path))
            with pytest.raises(reqenv.Abandoned):
                list(scanned_names(tmp_path))
        assert [path.name for path in walked_paths(tmp_path)] == ["nested"]

    def test_abandoned_escapes_a_handlers_broad_except(self) -> None:
        assert not issubclass(reqenv.Abandoned, Exception)

    def test_publish_runs_until_the_cutoff_closes_then_refuses(self) -> None:
        cutoff = reqenv.Cutoff()
        published: list[str] = []
        with reqenv.abandonable(cutoff):
            assert reqenv.publish(lambda: published.append("verdict")) is None
            cutoff.close()
            with pytest.raises(reqenv.Abandoned):
                reqenv.publish(lambda: published.append("late"))
        assert published == ["verdict"]
        assert reqenv.publish(lambda: "unbound") == "unbound"

    def test_close_refuses_a_publisher_it_stopped_waiting_for(self) -> None:
        cutoff = reqenv.Cutoff()
        entered, release = threading.Event(), threading.Event()

        def hold() -> str:
            entered.set()
            assert release.wait(timeout=5.0)
            return "held"

        with ThreadPoolExecutor(max_workers=1) as pool:
            holder = pool.submit(cutoff.publish, hold)
            assert entered.wait(timeout=5.0)
            assert cutoff.close(timeout=0.0) is False
            assert cutoff.is_set()
            release.set()
            with pytest.raises(reqenv.Abandoned):
                holder.result(timeout=5.0)
        with reqenv.abandonable(cutoff), pytest.raises(reqenv.Abandoned):
            reqenv.publish(lambda: "late")
        assert reqenv.Cutoff().close(timeout=0.0) is True

    def test_a_publisher_the_closure_waited_for_is_counted(self) -> None:
        cutoff = reqenv.Cutoff()
        entered, release = threading.Event(), threading.Event()

        def hold() -> str:
            entered.set()
            assert release.wait(timeout=5.0)
            return "held"

        with ThreadPoolExecutor(max_workers=2) as pool:
            holder = pool.submit(cutoff.publish, hold)
            assert entered.wait(timeout=5.0)
            closer = pool.submit(cutoff.close)
            release.set()
            assert holder.result(timeout=5.0) == "held"
            assert closer.result(timeout=5.0) is True

    def test_a_settlement_crossing_the_cutoff_is_refused_and_fails_a_later_close(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = [1_000.0]
        monkeypatch.setattr(reqenv, "time", SimpleNamespace(time=lambda: now[0]))
        cutoff = reqenv.Cutoff(deadline_unix_ms=1_000_500)
        settled: list[str] = []

        def settle_past_the_cutoff() -> str:
            settled.append("late")
            now[0] += 1.0
            return "late"

        assert cutoff.publish(lambda: "timely") == "timely"
        with pytest.raises(reqenv.Abandoned):
            cutoff.publish(settle_past_the_cutoff)
        assert settled == ["late"]
        assert cutoff.close(timeout=0.0) is False


class TestAbandoned:
    def test_unbound_is_a_scratch_list(self) -> None:
        reqenv.abandoned().append("hook")
        assert reqenv.abandoned() == []

    def test_bound_collects_on_the_request(self) -> None:
        with reqenv.use_request(overrides({})) as bound:
            reqenv.abandoned().append("hook")
        assert bound.abandoned == ["hook"]
