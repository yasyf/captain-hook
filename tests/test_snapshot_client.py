import hashlib
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest

from captain_hook.snapshots.client import (
    CORE_SCHEMA,
    DEFAULT_LIMITS,
    GATE_WORK_SECONDS,
    GRAPH_WORK_SECONDS,
    HOST_SCHEMA,
    EvidenceIncomplete,
    GraphEvidenceExpired,
    GraphSources,
    Lease,
    RegisteredWarmState,
    RemoteSession,
    RootWarmState,
    SnapshotClient,
    fails_open,
    foreground_seconds,
    graph_deadline,
)
from captain_hook.testing.snapshots import empty_usage, failure


def response(request, data, *, cursor=None):
    return {
        "schema": HOST_SCHEMA,
        "response": {
            "schema": CORE_SCHEMA,
            "id": request["id"],
            "status": "incomplete" if cursor else "ok",
            "complete": cursor is None,
            "data": data,
            "cursor": cursor,
            "reason": "page bound" if cursor else None,
            "usage": empty_usage(),
        },
    }


def description(lease="lease", classifier=None):
    return {
        "handle": {"owner_epoch": "owner", "snapshot_id": "snapshot", "generation": "generation", "lease_id": lease},
        "lease_expires_unix_ms": 9_000_000_000_000_000,
        "canonical_path": "/tmp/fixture.jsonl",
        "source_id": "source",
        "device": "1",
        "inode": "2",
        "mtime_ns": "3",
        "ctime_ns": "4",
        "provider": "claude",
        "parser_version": "1",
        "source_bytes": 100,
        "window_start": 0,
        "window_started_unix_ms": None,
        "model": None,
        "committed_bytes": 100,
        "event_count": 1,
        "turn_count": 1,
        "classifier": classifier or {"id": "native", "version": "1"},
        "provisional_tail": False,
    }


def test_local_queries_do_not_send_registered_attachments():
    requests = []

    def exchange(wrapper):
        request = wrapper["request"]
        requests.append(request)
        if request["operation"] == "activity_probe":
            return response(
                request,
                {
                    "kind": "activity_probe",
                    "waiting": False,
                    "reason": "no waiting tool",
                    "tool_registry_generation": "fixture",
                },
            )
        value = 1 if request["query"]["kind"] == "event_count" else True
        return response(request, {"kind": "scalar", "value": value})

    client = SnapshotClient(exchange)
    client.bind_tool_registry({})
    source = description()
    session = RemoteSession(
        client, Lease(client, source), Path(source["canonical_path"]), source["classifier"]
    ).with_registered_sources(GraphSources(thread_ids=tuple(f"thread-{index}" for index in range(918))))

    assert len(session) == 1
    assert session.has_edit_to("src/**", subagents=False) is True
    assert session.activity_probe(waiting_tools=[], tool_registry_generation="fixture") is False
    assert all(request["view"]["attachments"] == [] for request in requests)


def test_deep_query_sends_every_registration_scoped_to_the_root_window():
    prepared = []

    def exchange(wrapper):
        prepared.append(wrapper["request"])
        return {
            "schema": HOST_SCHEMA,
            "response": failure(wrapper["request"]["id"], "incomplete", "registered membership is not warmed"),
        }

    client = SnapshotClient(exchange)
    client.bind_tool_registry({})
    source = description() | {"window_start": 40, "window_started_unix_ms": 1_767_323_045_000}
    session = RemoteSession(
        client, Lease(client, source), Path(source["canonical_path"]), source["classifier"]
    ).with_registered_sources(GraphSources(thread_ids=tuple(f"thread-{index}" for index in range(1281))))

    with pytest.raises(EvidenceIncomplete, match="registered membership is not warmed"):
        session.has_edit_to("src/**")
    assert [(r["operation"], len(r["thread_ids"]), r["active_since_unix_ms"]) for r in prepared] == [
        ("prepare_graph", 1281, 1_767_323_045_000)
    ]


def test_real_owner_reuses_prepared_graph(tmp_path, monkeypatch):
    from captain_hook.testing.snapshots import FixtureOwner
    from tests.helpers import raw_text
    from tests.test_snapshot_fixture_owner import write_messages

    monkeypatch.setenv("TMPDIR", str(tmp_path))
    source = tmp_path / "root.jsonl"
    write_messages(source, raw_text("user", "root"))
    attachment_count = 9
    attachments = tuple(tmp_path / f"attachment-{index}.jsonl" for index in range(attachment_count))
    for path in attachments:
        write_messages(path, raw_text("user", "attached"))
    fixture = FixtureOwner()
    fixture.client.bind_tool_registry({})
    try:
        sources = GraphSources(direct_paths=attachments)
        cold = fixture.load(source).with_registered_sources(sources)
        before_cold = fixture.client.call("stats")["data"]["counters"]
        try:
            assert cold.has_edit_to("src/**") is False
        except EvidenceIncomplete as incomplete:
            assert incomplete.status in {"incomplete", "deadline"}
        after_cold = fixture.client.call("stats")["data"]["counters"]
        assert after_cold["source_bytes_read"] - before_cold["source_bytes_read"] <= 1024 * 1024
        cold.release()

        warmer = RegisteredWarmState(sources, fixture.client)
        fixture.context["work_class"] = "background"
        for _ in range(attachment_count // 8 + 16):
            if warmer.step(read_bytes=8 * 1024 * 1024, deadline_seconds=3):
                break
        else:
            pytest.fail("registered fixture did not finish warming")
        fixture.context["work_class"] = "foreground"

        session = fixture.load(source).with_registered_sources(sources)
        requests = []
        exchange = fixture.client._exchange

        def record(request):
            requests.append(request["request"])
            return exchange(request)

        fixture.client._exchange = record
        before = fixture.client.call("stats")["data"]["counters"]
        session.graph.require(session)
        prepared = fixture.client.call("stats")["data"]["counters"]
        assert prepared["source_bytes_read"] == before["source_bytes_read"]
        assert session.has_edit_to("src/**") is False
        assert session.has_read("README.md") is False
        after = fixture.client.call("stats")["data"]["counters"]
        assert after["source_bytes_read"] == prepared["source_bytes_read"]
        assert after["nonincremental_lowering_calls"] == prepared["nonincremental_lowering_calls"]
        assert after["nonincremental_lowering_source_bytes"] == prepared["nonincremental_lowering_source_bytes"]
        graph_preparations = [request for request in requests if request["operation"] == "prepare_graph"]
        graph_queries = [request for request in requests if request["operation"] == "query_graph"]
        assert len(graph_preparations) == 1
        assert len(graph_queries) == 2
        assert graph_preparations[0]["direct_paths"] == [str(path) for path in attachments]
        assert all("view" not in request and "direct_paths" not in request for request in graph_queries)
        session.release()
        warm = fixture.load(source).with_registered_sources(sources)
        before_warm = fixture.client.call("stats")["data"]["counters"]
        warm.graph.require(warm)
        assert warm.has_edit_to("src/**") is False
        after_warm = fixture.client.call("stats")["data"]["counters"]
        assert after_warm["source_bytes_read"] == before_warm["source_bytes_read"]
        assert after_warm["nonincremental_lowering_calls"] == before_warm["nonincremental_lowering_calls"]
        warm.release()
    finally:
        fixture.close()


def test_registered_warming_reuses_facts_across_claimants_only_under_the_same_authority(tmp_path, monkeypatch):
    from captain_hook.testing.snapshots import FixtureOwner
    from tests.helpers import raw_text
    from tests.test_snapshot_fixture_owner import write_messages

    monkeypatch.setenv("TMPDIR", str(tmp_path))
    source = tmp_path / "root.jsonl"
    attachment = tmp_path / "attachment.jsonl"
    write_messages(source, raw_text("user", "root"))
    write_messages(attachment, raw_text("user", "attached"))
    fixture = FixtureOwner()
    fixture.client.bind_tool_registry({})
    warm = RegisteredWarmState(GraphSources(direct_paths=(attachment,)), fixture.client)
    try:
        fixture.context["claimant"] = "operator"
        fixture.context["work_class"] = "background"
        assert warm.step(read_bytes=8 * 1024 * 1024, deadline_seconds=3) is True
        fixture.context["claimant"] = "foreground"
        fixture.context["work_class"] = "foreground"
        session = fixture.load(source).with_registered_sources(GraphSources(direct_paths=(attachment,)))
        before = fixture.client.call("stats")["data"]["counters"]
        assert session.has_edit_to("src/**") is False
        after = fixture.client.call("stats")["data"]["counters"]
        assert after["source_bytes_read"] == before["source_bytes_read"]
        session.release()
        fixture.context["work_class"] = "background"
        assert warm.step(read_bytes=8 * 1024 * 1024, deadline_seconds=3) is True
        writes = warm.fact_cache_writes

        authority = fixture.context["authority"]
        fixture.context["authority"] = {
            "kind": "restricted_roots",
            "effective_uid": authority["effective_uid"],
            "roots": [str(tmp_path)],
        }
        fixture.context["claimant"] = "restricted"
        fixture.context["work_class"] = "background"
        restricted = RegisteredWarmState(GraphSources(direct_paths=(attachment,)), fixture.client)
        before_restricted = fixture.client.call("stats")["data"]["counters"]
        assert restricted.step(read_bytes=8 * 1024 * 1024, deadline_seconds=3) is True
        after_restricted = fixture.client.call("stats")["data"]["counters"]
        assert after_restricted["source_bytes_read"] == before_restricted["source_bytes_read"]
        assert restricted.fact_cache_writes == writes + 1
        fixture.context["claimant"] = "restricted-repeat"
        repeated = RegisteredWarmState(GraphSources(direct_paths=(attachment,)), fixture.client)
        assert repeated.step(read_bytes=8 * 1024 * 1024, deadline_seconds=3) is True
        assert repeated.fact_cache_writes == restricted.fact_cache_writes

        excluded = tmp_path / "excluded"
        excluded.mkdir()
        fixture.context["authority"] = {
            "kind": "restricted_roots",
            "effective_uid": authority["effective_uid"],
            "roots": [str(excluded)],
        }
        denied = RegisteredWarmState(GraphSources(direct_paths=(attachment,)), fixture.client)
        with pytest.raises(EvidenceIncomplete) as error:
            denied.step(read_bytes=8 * 1024 * 1024, deadline_seconds=3)
        assert error.value.status == "permission_denied"
    finally:
        fixture.close()


def test_native_root_warming_reuses_source_and_append_facts(tmp_path, monkeypatch):
    from captain_hook.testing.helpers import fixture_line
    from captain_hook.testing.snapshots import FixtureOwner
    from tests.helpers import raw_text
    from tests.test_snapshot_fixture_owner import write_messages

    monkeypatch.setenv("TMPDIR", str(tmp_path))
    source = tmp_path / "root.jsonl"
    write_messages(source, raw_text("user", "x" * (1024 * 1024)))
    fixture = FixtureOwner()
    fixture.client.bind_tool_registry({})
    warm_client = fixture.client_for_context(work_class="background", claimant="warmer")
    warm_client.bind_tool_registry({})

    def warm_root(classifier):
        state = RootWarmState(source, classifier, warm_client)
        for _ in range(16):
            if state.step(read_bytes=8 * 1024 * 1024, deadline_seconds=3):
                return
        pytest.fail("root fixture did not finish warming")

    def foreground_p95():
        samples = []
        for _ in range(12):
            started = time.perf_counter()
            session = fixture.load(source)
            try:
                assert session.has_read("missing") is False
            finally:
                session.release()
            samples.append(time.perf_counter() - started)
        return sorted(samples)[11]

    try:
        warm_root({"id": "native", "version": "1"})
        first = fixture.load(source)
        classifier = first.classifier
        first.release()
        warm_root(classifier)
        before = fixture.client.call("stats")["data"]["counters"]
        warm_p95 = foreground_p95()
        after = fixture.client.call("stats")["data"]["counters"]
        assert after["source_bytes_read"] == before["source_bytes_read"]
        print(f"prepared root foreground p95_ms={warm_p95 * 1000:.1f}")
        assert warm_p95 < 0.75

        with source.open("a") as stream:
            stream.write(json.dumps(fixture_line(1, raw_text("user", "tail"))) + "\n")
        before_append = fixture.client.call("stats")["data"]["counters"]
        warm_root({"id": "native", "version": "1"})
        warm_root(classifier)
        append_p95 = foreground_p95()
        after_append = fixture.client.call("stats")["data"]["counters"]
        assert after_append["source_bytes_read"] - before_append["source_bytes_read"] < 512 * 1024
        print(f"prepared root append foreground p95_ms={append_p95 * 1000:.1f}")
        assert append_p95 < 0.75
    finally:
        warm_client.close()
        fixture.close()


def test_foreground_graph_latency_stays_bounded_while_registry_warms(tmp_path, monkeypatch):
    from captain_hook.testing.snapshots import FixtureOwner
    from tests.helpers import raw_text
    from tests.test_snapshot_fixture_owner import write_messages

    monkeypatch.setenv("TMPDIR", str(tmp_path))
    source = tmp_path / "root.jsonl"
    write_messages(source, raw_text("user", "root"))
    attachments = tuple(tmp_path / f"attachment-{index}.jsonl" for index in range(923))
    for index, path in enumerate(attachments):
        write_messages(path, raw_text("user", "x" * (1024 * 1024 if index == 0 else 1024)))
    fixture = FixtureOwner()
    fixture.client.bind_tool_registry({})
    warm_client = fixture.client_for_context(work_class="background", claimant="warmer")
    warm_client.bind_tool_registry({})
    sources = GraphSources(direct_paths=attachments)
    start_together = threading.Barrier(2)

    def warm():
        start_together.wait()
        state = RegisteredWarmState(sources, warm_client)
        for _ in range(len(attachments) // 8 + 16):
            if state.step(read_bytes=8 * 1024 * 1024, deadline_seconds=3):
                return
        pytest.fail("registered fixture did not finish warming")

    try:
        samples = []
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(warm)
            start_together.wait()
            for _ in range(30):
                # One sample is one hook dispatch. The worker gives each dispatch a fresh foreground client
                # whose budget starts at its first call (captain_hook/worker/service.py), so loading the
                # transcript spends the same budget as the graph query.
                foreground = SnapshotClient(fixture.exchange, foreground_seconds=GRAPH_WORK_SECONDS)
                foreground.bind_tool_registry({})
                started = time.perf_counter()
                session = None
                try:
                    try:
                        session = fixture.load(source, foreground).with_registered_sources(sources)
                        assert session.has_edit_to("src/**") is False
                    except EvidenceIncomplete as exc:
                        assert exc.status in {"incomplete", "deadline"} or (
                            isinstance(exc, GraphEvidenceExpired) and exc.status in {"stale_cursor", "stale_handle"}
                        )
                finally:
                    if session is not None:
                        session.release()
                samples.append(time.perf_counter() - started)
                foreground.close()
            future.result(timeout=30)
        p95 = sorted(samples)[28]
        print(f"prepared graph foreground p95_ms={p95 * 1000:.1f}")
        assert p95 < 1.0
        monkeypatch.setattr("captain_hook.snapshots.client.GRAPH_WORK_SECONDS", 3.0)
        requests = []
        exchange = fixture.client._exchange

        def record(request):
            requests.append(request["request"]["operation"])
            return exchange(request)

        fixture.client._exchange = record
        before_warm_query = fixture.client.call("stats")["data"]["counters"]
        session = fixture.load(source).with_registered_sources(sources)
        try:
            assert session.has_edit_to("src/**") is False
            assert session.has_read("README.md") is False
        finally:
            session.release()
        after_warm_query = fixture.client.call("stats")["data"]["counters"]
        assert after_warm_query["source_bytes_read"] == before_warm_query["source_bytes_read"]
        assert requests.count("prepare_graph") == 1
        assert requests.count("query_graph") == 2
    finally:
        warm_client.close()
        fixture.close()


def test_a_graph_query_after_the_prepared_graph_lapsed_prepares_it_again(tmp_path, monkeypatch):
    from captain_hook.testing.snapshots import FixtureOwner
    from tests.helpers import raw_text
    from tests.test_snapshot_fixture_owner import write_messages

    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr("captain_hook.snapshots.client.GRAPH_WORK_SECONDS", 0.5)
    source = tmp_path / "root.jsonl"
    attachment = tmp_path / "attachment.jsonl"
    write_messages(source, raw_text("user", "root"))
    write_messages(attachment, raw_text("user", "attached"))
    fixture = FixtureOwner()
    fixture.client.bind_tool_registry({})
    sent = []
    exchange = fixture.client._exchange

    def record(wrapper):
        request = wrapper["request"]
        reply = exchange(wrapper)
        if request["operation"] in {"prepare_graph", "query_graph"}:
            sent.append((request["operation"], request["deadline_unix_ms"], reply["response"]["status"]))
        return reply

    fixture.client._exchange = record
    session = fixture.load(source).with_registered_sources(GraphSources(direct_paths=(attachment,)))
    try:
        assert session.has_edit_to("src/**") is False
        prepared_until = sent[0][1]
        time.sleep(max(0.0, prepared_until / 1000 - time.time()) + 0.1)
        assert session.has_read("README.md") is False
        assert session.has_edit_to("src/**") is False
    finally:
        session.release()
        fixture.close()

    assert [(operation, status) for operation, _, status in sent] == [
        ("prepare_graph", "ok"),
        ("query_graph", "ok"),
        ("query_graph", "stale_handle"),
        ("prepare_graph", "ok"),
        ("query_graph", "ok"),
        ("query_graph", "ok"),
    ]
    assert all(deadline > prepared_until for _, deadline, _ in sent[2:])
    assert not fixture.client._graphs


def test_a_graph_query_after_a_subagent_append_prepares_it_again(tmp_path, monkeypatch):
    from captain_hook.testing.helpers import fixture_line
    from captain_hook.testing.snapshots import FixtureOwner
    from tests.helpers import raw_assistant, raw_text, raw_tool_use
    from tests.test_snapshot_fixture_owner import write_messages

    monkeypatch.setenv("TMPDIR", str(tmp_path))
    source = tmp_path / "session.jsonl"
    children = tmp_path / "session" / "subagents"
    children.mkdir(parents=True)
    child = children / "agent-child.jsonl"
    write_messages(source, raw_text("user", "root"))
    write_messages(child, raw_text("user", "subagent"))
    fixture = FixtureOwner()
    fixture.client.bind_tool_registry({})
    sent = []
    exchange = fixture.client._exchange

    def record(wrapper):
        request = wrapper["request"]
        reply = exchange(wrapper)
        if request["operation"] in {"prepare_graph", "query_graph"}:
            sent.append((request["operation"], request["deadline_unix_ms"], reply["response"]["status"]))
        return reply

    fixture.client._exchange = record
    session = fixture.load(source)
    try:
        assert session.has_read("README.md") is False
        edit = raw_tool_use("Edit", {"file_path": "src/app.py", "old_string": "a", "new_string": "b"})
        with child.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(fixture_line(1, raw_assistant(edit))) + "\n")
        assert session.has_edit_to("src/**") is True
        assert session.has_read("README.md") is False
        assert session.graph.lapses == 1
    finally:
        session.release()
        fixture.close()

    assert [(operation, status) for operation, _, status in sent] == [
        ("prepare_graph", "ok"),
        ("query_graph", "ok"),
        ("query_graph", "changed"),
        ("prepare_graph", "ok"),
        ("query_graph", "ok"),
        ("query_graph", "ok"),
    ]
    assert sent[3][1] == sent[2][1]
    assert sent[4][1] == sent[2][1]
    assert not fixture.client._graphs


def test_codex_append_warming_does_not_lower_the_whole_source(tmp_path, monkeypatch):
    from captain_hook.testing.snapshots import FixtureOwner
    from tests.helpers import raw_text
    from tests.test_snapshot_fixture_owner import write_messages

    monkeypatch.setenv("TMPDIR", str(tmp_path))
    source = tmp_path / "root.jsonl"
    active = tmp_path / "active.jsonl"
    write_messages(source, raw_text("user", "root"))
    metadata = {
        "timestamp": "2026-01-01T00:00:00Z",
        "type": "session_meta",
        "payload": {"id": "thread-append", "cwd": str(tmp_path), "originator": "codex_exec", "source": "exec"},
    }
    initial = {
        "timestamp": "2026-01-01T00:00:01Z",
        "type": "event_msg",
        "payload": {"type": "user_message", "message": "x" * (1024 * 1024)},
    }
    active.write_text(json.dumps(metadata) + "\n" + json.dumps(initial) + "\n")
    fixture = FixtureOwner()
    fixture.client.bind_tool_registry({})
    warm_client = fixture.client_for_context(work_class="background", claimant="warmer")
    warm_client.bind_tool_registry({})
    sources = GraphSources(direct_paths=(active,))
    state = RegisteredWarmState(sources, warm_client)

    try:
        for _ in range(16):
            if state.step(read_bytes=8 * 1024 * 1024, deadline_seconds=3):
                break
        else:
            pytest.fail("active source did not finish initial warming")
        before_append = fixture.client.call("stats")["data"]["counters"]
        appended_samples = []
        append_cpu_ms = []
        for index in range(12):
            with active.open("a") as stream:
                stream.write(
                    json.dumps(
                        {
                            "timestamp": f"2026-01-01T00:00:{index + 2:02}Z",
                            "type": "event_msg",
                            "payload": {
                                "type": "user_message" if index % 2 == 0 else "agent_message",
                                "message": f"new-{index}",
                            },
                        }
                    )
                    + "\n"
                )
            cpu_started = time.process_time()
            for _ in range(16):
                if state.step(read_bytes=8 * 1024 * 1024, deadline_seconds=3):
                    break
            else:
                pytest.fail("appended source did not finish warming")
            started = time.perf_counter()
            session = fixture.load(source).with_registered_sources(sources)
            try:
                assert session.has_edit_to("src/**") is False
            finally:
                session.release()
            appended_samples.append(time.perf_counter() - started)
            append_cpu_ms.append((time.process_time() - cpu_started) * 1000)
        after_append = fixture.client.call("stats")["data"]["counters"]
        append_p95 = sorted(appended_samples)[11]
        lowered_bytes = (
            after_append["nonincremental_lowering_source_bytes"] - before_append["nonincremental_lowering_source_bytes"]
        )
        source_bytes = after_append["source_bytes_read"] - before_append["source_bytes_read"]
        print(f"prepared graph warm append foreground p95_ms={append_p95 * 1000:.1f}")
        print(f"prepared graph warm append cpu_total_ms={sum(append_cpu_ms):.1f}")
        print(f"prepared graph warm append source_bytes_read={source_bytes}")
        print(f"prepared graph warm append nonincremental_lowering_source_bytes={lowered_bytes}")
        assert append_p95 < 1.0
        assert source_bytes < 2 * 1024 * 1024
        assert lowered_bytes < 1024 * 1024
    finally:
        warm_client.close()
        fixture.close()


def test_abandoned_page_releases_cursor_through_cleanup_exchange():
    foreground = []
    cleanup = []

    def exchange(wrapper):
        req = wrapper["request"]
        foreground.append(req)
        return response(req, {"kind": "strings", "values": ["first"]}, cursor="cursor")

    def release(wrapper):
        req = wrapper["request"]
        cleanup.append(req)
        return response(req, {"kind": "released", "released": True})

    client = SnapshotClient(exchange, cleanup_exchange=release)
    pages = client.pages("query", view={}, query={})
    assert next(pages) == {"kind": "strings", "values": ["first"]}
    pages.close()
    assert len(foreground) == 1
    assert cleanup[0]["operation"] == "release"
    assert cleanup[0]["kind"] == "cursor"
    assert "owner_epoch" not in cleanup[0]


def test_abandoned_foreground_cursor_waits_until_after_reply_for_cleanup():
    cleanup_started = threading.Event()
    finish_cleanup = threading.Event()

    def exchange(wrapper):
        return response(wrapper["request"], {"kind": "strings", "values": ["first"]}, cursor="cursor")

    def cleanup(wrapper):
        cleanup_started.set()
        assert finish_cleanup.wait(2)
        return response(wrapper["request"], {"kind": "released", "released": True})

    client = SnapshotClient(exchange, cleanup_exchange=cleanup, defer_cleanup=True)
    client.bind_tool_registry({})
    pages = client.pages("query", view={}, query={})
    assert next(pages) == {"kind": "strings", "values": ["first"]}
    pages.close()
    assert not cleanup_started.is_set()

    future = ThreadPoolExecutor(max_workers=1)
    try:
        settled = future.submit(client.close_pending)
        assert cleanup_started.wait(3)
        assert not settled.done()
        finish_cleanup.set()
        settled.result(timeout=3)
    finally:
        finish_cleanup.set()
        future.shutdown()


def test_foreground_reads_carry_no_source_byte_budget():
    requests = []

    def exchange(wrapper):
        request = wrapper["request"]
        requests.append(request)
        if request["operation"] == "acquire":
            result = response(request, {"kind": "acquired", "description": description()})
            result["response"]["usage"]["source_bytes_read"] = 80 * 1024 * 1024
            return result
        return response(request, {"kind": "scalar", "value": False})

    client = SnapshotClient(exchange, foreground_seconds=0.75)
    client.bind_tool_registry({})
    session = client.acquire("/tmp/fixture.jsonl")
    client.call("query", view=session.view(), query={"kind": "has_read", "pattern": "x", "subagents": False})

    assert [request["operation"] for request in requests] == ["acquire", "query"]
    assert all(request["limits"] == DEFAULT_LIMITS for request in requests)
    assert len({request["deadline_unix_ms"] for request in requests}) == 1
    assert requests[0]["deadline_unix_ms"] <= int(time.time() * 1000) + 750


def test_expired_foreground_budget_never_sends_a_native_request():
    client = SnapshotClient(
        lambda _: pytest.fail("expired foreground request was sent"),
        foreground_seconds=0,
    )
    client.bind_tool_registry({})

    with pytest.raises(EvidenceIncomplete, match="foreground transcript deadline exhausted"):
        client.call("acquire", path="/tmp/root.jsonl", classifier={"id": "native", "version": "1"})


def test_an_exhausted_shared_foreground_deadline_records_each_refused_request(logcap):
    private = "/Users/fixture-user/private/root.jsonl"
    client = SnapshotClient(lambda _: pytest.fail("expired foreground request was sent"), foreground_seconds=0)
    client.bind_tool_registry({})

    for _ in range(2):
        with pytest.raises(EvidenceIncomplete, match="foreground transcript deadline exhausted") as caught:
            client.call("acquire", path=private, classifier={"id": "native", "version": "1"})
        assert caught.value.status == "deadline"
        assert fails_open(caught.value)

    digest = hashlib.sha256(json.dumps({"path": private}, sort_keys=True).encode()).hexdigest()[:16]
    records = [record for record in logcap.records if record.message.startswith("foreground transcript deadline")]
    assert [record.levelno for record in records] == [20, 20]
    for index, record in enumerate(records, start=1):
        for field in (
            "status='deadline'",
            f"foreground_deadline_unix_ms={client.foreground_deadline_unix_ms}",
            "foreground_seconds=0",
            "operation='acquire'",
            f"request_id='{client._prefix}-{index}'",
            " deadline_unix_ms=None",
            "resource_kind='path'",
            "resource_count=1",
            f"resource_sha256='{digest}'",
        ):
            assert field in record.message
        assert "elapsed_ms=" in record.message
    assert private not in logcap.text
    assert "native" not in logcap.text


def test_a_returned_missing_response_records_safe_context_and_keeps_its_verdict(logcap):
    private = "/Users/fixture-user/private/session.jsonl"
    reason = "No such file or directory (os error 2) sk-fixture-secret"
    requests = []

    def exchange(wrapper):
        request = wrapper["request"]
        requests.append(request)
        usage = empty_usage() | {"source_opens": 1, "discovery_entries_examined": 3}
        return {"schema": HOST_SCHEMA, "response": failure(request["id"], "missing", reason, usage)}

    client = SnapshotClient(exchange, foreground_seconds=5)
    client.bind_tool_registry({})

    with pytest.raises(EvidenceIncomplete) as caught:
        client.acquire(private)

    assert (caught.value.status, caught.value.reason) == ("missing", reason)
    assert fails_open(caught.value)
    [request] = requests
    assert request["deadline_unix_ms"] == client.foreground_deadline_unix_ms
    digest = hashlib.sha256(json.dumps({"path": private}, sort_keys=True).encode()).hexdigest()[:16]
    [record] = [record for record in logcap.records if record.message.startswith("snapshot request failed")]
    assert record.levelno == 20
    for field in (
        "status='missing'",
        f"foreground_deadline_unix_ms={client.foreground_deadline_unix_ms}",
        "output_bytes=0",
        "'source_opens': 1",
        "'discovery_entries_examined': 3",
        "'requests_failed': 1",
        "operation='acquire'",
        f"request_id='{request['id']}'",
        " deadline_unix_ms=None",
        "resource_kind='path'",
        "resource_count=1",
        f"resource_sha256='{digest}'",
    ):
        assert field in record.message
    assert private not in logcap.text
    assert "os error" not in logcap.text
    assert "sk-fixture-secret" not in logcap.text


def test_a_failed_resume_records_its_request_context_without_private_values(logcap):
    private = "/Users/fixture-user/private/session.jsonl"
    cursor = "private-cursor-value"
    reason = "No such file or directory (os error 2) sk-fixture-secret"
    requests = []

    def exchange(wrapper):
        request = wrapper["request"]
        requests.append(request)
        match request["operation"]:
            case "acquire":
                return response(request, {"kind": "strings", "values": ["first"]}, cursor=cursor)
            case "resume":
                return {"schema": HOST_SCHEMA, "response": failure(request["id"], "missing", reason)}
            case _:
                pytest.fail("unexpected snapshot request")

    client = SnapshotClient(exchange, foreground_seconds=5)
    client.bind_tool_registry({})
    pages = client.pages("acquire", path=private, classifier={"id": "native", "version": "1"})
    assert next(pages) == {"kind": "strings", "values": ["first"]}

    with pytest.raises(EvidenceIncomplete) as caught:
        next(pages)

    assert (caught.value.status, caught.value.reason) == ("missing", reason)
    assert fails_open(caught.value)
    [initial, resumed] = requests
    assert initial["operation"] == "acquire"
    assert initial["deadline_unix_ms"] == client.foreground_deadline_unix_ms
    assert resumed["operation"] == "resume"
    assert resumed["cursor"] == cursor
    assert "deadline_unix_ms" not in resumed
    assert initial["id"] != resumed["id"]
    [record] = [record for record in logcap.records if record.message.startswith("snapshot request failed")]
    assert record.levelno == 20
    for field in (
        "status='missing'",
        "operation='resume'",
        f"request_id='{resumed['id']}'",
        " deadline_unix_ms=None",
        f"foreground_deadline_unix_ms={client.foreground_deadline_unix_ms}",
        "resource_kind='cursor'",
        "resource_count=None",
        "resource_sha256=None",
        "output_bytes=37",
    ):
        assert field in record.message
    assert f"request_id='{initial['id']}'" not in record.message
    for value in (private, cursor, "os error", "sk-fixture-secret"):
        assert value not in logcap.text


def test_a_retained_limit_resume_raises_that_refusal_without_replaying_its_consumed_cursor(logcap):
    cursor = "consumed-resume-cursor"
    consumed = set()
    requests = []

    def exchange(wrapper):
        request = wrapper["request"]
        requests.append(request)
        match request["operation"]:
            case "acquire":
                return response(request, {"kind": "strings", "values": ["first"]}, cursor=cursor)
            case "resume" if request["cursor"] in consumed:
                return {
                    "schema": HOST_SCHEMA,
                    "response": failure(request["id"], "stale_cursor", "cursor expired or belongs to another owner"),
                }
            case "resume":
                consumed.add(request["cursor"])
                usage = {"source_bytes_read": 7, "prepared_cache_bytes_read": 4096}
                return {"schema": HOST_SCHEMA, "response": failure(request["id"], "retained_limit", "busy", usage)}
            case _:
                pytest.fail("unexpected snapshot request")

    client = SnapshotClient(exchange, foreground_seconds=5)
    client.bind_tool_registry({})

    with pytest.raises(EvidenceIncomplete) as caught:
        client.acquire("/tmp/root.jsonl")

    assert (caught.value.status, caught.value.reason) == ("retained_limit", "busy")
    assert [request["operation"] for request in requests] == ["acquire", "resume"]
    assert [request for request in requests if cursor in (request.get("cursor"), request.get("token"))] == [requests[1]]
    assert not client._leases
    [record] = [record for record in logcap.records if record.message.startswith("snapshot request failed")]
    for field in (
        "status='retained_limit'",
        "operation='resume'",
        f"request_id='{requests[1]['id']}'",
        "'source_bytes_read': 7",
        "'prepared_cache_bytes_read': 4096",
        "'requests_failed': 1",
    ):
        assert field in record.message


def test_exitstack_lease_cleanup_retries_retained_limit():
    requests = []

    def cleanup(wrapper):
        request = wrapper["request"]
        requests.append(request)
        if len(requests) == 1:
            return {"schema": HOST_SCHEMA, "response": failure(request["id"], "retained_limit", "busy")}
        return response(request, {"kind": "released", "released": True})

    client = SnapshotClient(lambda _: pytest.fail("foreground exchange used"), cleanup_exchange=cleanup)
    client.bind_tool_registry({})
    lease = Lease(client, description())
    with ExitStack() as stack:
        stack.callback(lease.release)

    assert lease.released
    assert len(requests) == 2
    assert requests[0]["id"] != requests[1]["id"]
    assert all(request["operation"] == "release" for request in requests)


def test_exhausted_release_capacity_preserves_original_error(monkeypatch):
    from captain_hook.snapshots import client as snapshot_client

    monkeypatch.setattr(snapshot_client, "CLEANUP_SECONDS", 0)
    requests = []

    def cleanup(wrapper):
        request = wrapper["request"]
        requests.append(request)
        if len(requests) == 1:
            return {"schema": HOST_SCHEMA, "response": failure(request["id"], "retained_limit", "busy")}
        return response(request, {"kind": "released", "released": True})

    client = SnapshotClient(lambda _: pytest.fail("foreground exchange used"), cleanup_exchange=cleanup)
    client.bind_tool_registry({})
    lease = Lease(client, description())
    with pytest.raises(ValueError, match="original failure"):
        with ExitStack() as stack:
            stack.callback(lease.release)
            raise ValueError("original failure")
    assert not lease.released
    client.close()
    assert lease.released
    assert len(requests) == 2


def test_acquire_queues_for_admission_until_a_slot_frees():
    requests = []

    def exchange(wrapper):
        request = wrapper["request"]
        requests.append(request)
        if len(requests) < 3:
            return {"schema": HOST_SCHEMA, "response": failure(request["id"], "retained_limit", "busy")}
        return response(request, {"kind": "acquired", "description": description()})

    client = SnapshotClient(exchange, foreground_seconds=5)
    client.bind_tool_registry({})

    result = client.call("acquire", path="/tmp/root.jsonl", classifier={"id": "native", "version": "1"})

    assert result["data"]["kind"] == "acquired"
    assert len({request["id"] for request in requests}) == 3


@pytest.mark.parametrize("client_options", [{"foreground_seconds": 0.5}, {"preparation_seconds": 0.5}])
def test_admission_queueing_stops_at_the_first_request_deadline(monkeypatch, client_options):
    from captain_hook.snapshots import client as snapshot_client

    clock = SimpleNamespace(now=0.0)

    def sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(
        snapshot_client,
        "time",
        SimpleNamespace(monotonic=lambda: clock.now, time=lambda: 1_700_000_000 + clock.now, sleep=sleep),
    )
    requests = []

    def exchange(wrapper):
        requests.append(wrapper["request"])
        return {"schema": HOST_SCHEMA, "response": failure(wrapper["request"]["id"], "retained_limit", "busy")}

    client = SnapshotClient(exchange, **client_options)
    client.bind_tool_registry({})

    result = client.call("acquire", path="/tmp/root.jsonl", classifier={"id": "native", "version": "1"})

    assert (result["status"], result["reason"]) == ("retained_limit", "busy")
    assert 0.5 <= clock.now < 0.6
    assert len(requests) > 5
    assert len({request["deadline_unix_ms"] for request in requests}) == 1


def test_retain_queues_for_admission_within_the_foreground_deadline():
    requests = []

    def exchange(wrapper):
        request = wrapper["request"]
        requests.append(request)
        if len(requests) < 3:
            return {"schema": HOST_SCHEMA, "response": failure(request["id"], "retained_limit", "busy")}
        return response(request, {"kind": "acquired", "description": description()})

    client = SnapshotClient(exchange, foreground_seconds=5)
    client.bind_tool_registry({})

    assert client.call("retain", handle={"owner_epoch": "owner", "lease_id": "lease"})["status"] == "ok"
    assert len(requests) == 3


def test_a_client_that_does_not_retry_admission_refuses_after_one_request():
    requests = []

    def exchange(wrapper):
        request = wrapper["request"]
        requests.append(request)
        return {"schema": HOST_SCHEMA, "response": failure(request["id"], "retained_limit", "busy")}

    client = SnapshotClient(exchange, retry_retained=False)
    client.bind_tool_registry({})

    with pytest.raises(EvidenceIncomplete) as refused:
        client.review_events(Path("/tmp/root.jsonl"), watermark=None, context_events=1, max_pages=1)

    assert refused.value.status == "retained_limit"
    assert [request["operation"] for request in requests] == ["review_events"]


def test_a_client_that_does_not_retry_admission_still_retries_a_release():
    requests = []

    def exchange(wrapper):
        request = wrapper["request"]
        requests.append(request)
        if len(requests) < 3:
            return {"schema": HOST_SCHEMA, "response": failure(request["id"], "retained_limit", "busy")}
        return response(request, {"kind": "released", "released": True})

    client = SnapshotClient(exchange, retry_retained=False)
    client.bind_tool_registry({})

    assert client.call("release", handle={"owner_epoch": "owner", "lease_id": "lease"})["status"] == "ok"
    assert len(requests) == 3


def test_call_returns_the_usage_of_every_reply_it_retried():
    requests = []
    busy_usage = {"source_bytes_read": 7, "prepared_cache_bytes_read": 4096}

    def exchange(wrapper):
        request = wrapper["request"]
        requests.append(request)
        if len(requests) < 3:
            return {"schema": HOST_SCHEMA, "response": failure(request["id"], "retained_limit", "busy", busy_usage)}
        return response(request, {"kind": "acquired", "description": description()})

    client = SnapshotClient(exchange, foreground_seconds=5)
    client.bind_tool_registry({})

    usage = client.call("retain", handle={"owner_epoch": "owner", "lease_id": "lease"})["usage"]
    assert len(requests) == 3
    assert (usage["source_bytes_read"], usage["prepared_cache_bytes_read"], usage["requests_failed"]) == (14, 8192, 2)
    assert usage.keys() == empty_usage().keys()


def queueing_client(monkeypatch, *, advance):
    from captain_hook.snapshots import client as snapshot_client

    clock = SimpleNamespace(now=0.0)

    def sleep(seconds):
        clock.now += advance

    monkeypatch.setattr(
        snapshot_client,
        "time",
        SimpleNamespace(monotonic=lambda: clock.now, time=lambda: 1_700_000_000 + clock.now, sleep=sleep),
    )
    requests = []

    def exchange(wrapper):
        request = wrapper["request"]
        requests.append(request)
        busy_usage = {"source_bytes_read": 7, "prepared_cache_bytes_read": 4096}
        return {"schema": HOST_SCHEMA, "response": failure(request["id"], "retained_limit", "busy", busy_usage)}

    client = SnapshotClient(exchange, foreground_seconds=0.5)
    client.bind_tool_registry({})
    return client, requests


def test_a_deadline_before_any_reply_raises_deadline_with_no_usage(monkeypatch):
    client, requests = queueing_client(monkeypatch, advance=1.0)
    client.foreground_deadline_unix_ms = 1_700_000_000_000

    with pytest.raises(EvidenceIncomplete) as raised:
        client.call("warm_root", path="/tmp/root.jsonl", classifier={"id": "native", "version": "1"})

    assert raised.value.status == "deadline"
    assert requests == []
    assert not any(raised.value.usage.values())


@pytest.mark.parametrize(
    ("advance", "refusals"),
    [
        pytest.param(1.0, 1, id="one-refusal-then-a-sleep-past-the-deadline"),
        pytest.param(0.2, 3, id="three-refusals-then-a-sleep-past-the-deadline"),
    ],
)
def test_a_deadline_while_queueing_returns_the_refusal_it_queued_behind(monkeypatch, advance, refusals):
    client, requests = queueing_client(monkeypatch, advance=advance)

    result = client.call("warm_root", path="/tmp/root.jsonl", classifier={"id": "native", "version": "1"})

    assert (result["status"], result["reason"]) == ("retained_limit", "busy")
    assert len(requests) == refusals
    assert {name: count for name, count in result["usage"].items() if count} == {
        "source_bytes_read": 7 * refusals,
        "prepared_cache_bytes_read": 4096 * refusals,
        "requests_failed": refusals,
    }


@pytest.mark.parametrize(
    ("foreground", "want"),
    [
        pytest.param(105_000, 105_000, id="a-dispatch-budget-outlasts-the-graph-seconds"),
        pytest.param(100_500, 100_500, id="a-dispatch-budget-inside-the-graph-seconds"),
        pytest.param(None, 100_750, id="no-dispatch-budget-takes-the-graph-seconds"),
    ],
)
def test_a_graph_query_runs_to_the_end_of_the_dispatch_budget(monkeypatch, foreground, want):
    monkeypatch.setattr("captain_hook.snapshots.client.time.time", lambda: 100.0)
    client = SnapshotClient(lambda _: pytest.fail("a deadline needs no request"))
    client.foreground_deadline_unix_ms = foreground

    assert graph_deadline(client) == want


@pytest.mark.parametrize(
    ("now", "status"),
    [
        pytest.param(100.5, "stale_cursor", id="before-the-query-deadline"),
        pytest.param(101.0, "deadline", id="at-the-query-deadline"),
    ],
)
def test_a_cursor_lost_at_its_query_deadline_reports_the_deadline(monkeypatch, now, status):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr("captain_hook.snapshots.client.time.time", lambda: clock.now)

    def exchange(wrapper):
        request = wrapper["request"]
        if request["operation"] != "resume":
            return response(request, {"kind": "records"}, cursor="next")
        clock.now = now
        reason = "cursor expired or belongs to another owner"
        return {"schema": HOST_SCHEMA, "response": failure(request["id"], "stale_cursor", reason)}

    client = SnapshotClient(exchange)
    client.bind_tool_registry({})

    with pytest.raises(EvidenceIncomplete) as caught:
        list(client.pages("query_graph", query={"kind": "events"}, deadline_unix_ms=101_000))

    assert caught.value.status == status


@pytest.mark.parametrize(
    ("event", "seconds"),
    [
        ("Stop", GATE_WORK_SECONDS),
        ("SubagentStop", GATE_WORK_SECONDS),
        ("UserPromptSubmit", GATE_WORK_SECONDS),
        ("PreToolUse", GRAPH_WORK_SECONDS),
    ],
)
def test_turn_level_gates_get_more_foreground_seconds(event, seconds):
    assert foreground_seconds(event) == seconds


def test_release_does_not_retry_other_failures():
    from captain_hook.snapshots.client import EvidenceIncomplete

    requests = []

    def cleanup(wrapper):
        request = wrapper["request"]
        requests.append(request)
        return {"schema": HOST_SCHEMA, "response": failure(request["id"], "invalid_request", "bad token")}

    client = SnapshotClient(lambda _: pytest.fail("foreground exchange used"), cleanup_exchange=cleanup)
    client.bind_tool_registry({})
    lease = Lease(client, description())
    with pytest.raises(EvidenceIncomplete, match="bad token"):
        lease.release()
    assert len(requests) == 1
    assert not lease.released


def test_configured_classifier_runs_in_callers_context_for_each_preparation(monkeypatch):
    from captain_hook.util import reqenv
    from tests.test_classifiers import user_event

    event = user_event("message")
    module = SimpleNamespace(
        decode_projection=lambda schema, records, *, tool_registry: [event],
        SnapshotIncomplete=type("SnapshotIncomplete", (Exception,), {}),
    )
    monkeypatch.setitem(sys.modules, "cc_transcript.snapshots", module)
    labels = []
    operations = []

    def exchange(wrapper):
        req = wrapper["request"]
        operations.append(req["operation"])
        if req["operation"] == "prepare_classifier":
            return response(
                req,
                {
                    "kind": "classification",
                    "record_schema": "cc-transcript.event/1",
                    "records_json": ["owned fixture"],
                    "event_start": 4,
                },
                cursor="classifier-cursor",
            )
        if req["operation"] == "submit_classifier":
            labels.append(req["labels"])
            return response(
                req,
                {
                    "kind": "acquired",
                    "description": description(
                        f"derived-{len(labels)}", {"id": "derived", "version": str(len(labels))}
                    ),
                },
            )
        assert req["operation"] == "release"
        return response(req, {"kind": "released", "released": True})

    client = SnapshotClient(exchange)
    for value in ("yes", "no"):
        session = RemoteSession(
            client, Lease(client, description()), Path("/tmp/fixture.jsonl"), {"id": "native", "version": "1"}
        )
        scope = reqenv.RequestOverrides({"HOOKS_CLASSIFY": value}, "/tmp", 0, "fixture")
        with reqenv.use_request(scope):
            classified = client.classify(
                session,
                lambda _: reqenv.getenv("HOOKS_CLASSIFY") == "yes",
                {"id": "configured", "version": "unchanged-code"},
            )
            assert classified.classifier == {"id": "derived", "version": str(len(labels))}
            assert session.lease.released
            classified.release()
    assert labels == [[True], [False]]
    assert not client._leases


def test_classifier_callback_failure_releases_its_cursor(monkeypatch):
    from tests.test_classifiers import user_event

    module = SimpleNamespace(
        decode_projection=lambda schema, records, *, tool_registry: [user_event("message")],
        SnapshotIncomplete=type("SnapshotIncomplete", (Exception,), {}),
    )
    monkeypatch.setitem(sys.modules, "cc_transcript.snapshots", module)
    cleanup = []

    def exchange(wrapper):
        req = wrapper["request"]
        if req["operation"] == "release":
            cleanup.append(req)
            return response(req, {"kind": "released", "released": True})
        return response(
            req,
            {
                "kind": "classification",
                "record_schema": "cc-transcript.event/1",
                "records_json": ["owned fixture"],
                "event_start": 0,
            },
            cursor="classifier-cursor",
        )

    def callback(event):
        raise ValueError("configured callback failed")

    client = SnapshotClient(exchange)
    session = RemoteSession(
        client, Lease(client, description()), Path("/tmp/fixture.jsonl"), {"id": "native", "version": "1"}
    )
    with pytest.raises(ValueError, match="configured callback failed"):
        client.classify(session, callback, {"id": "configured", "version": "fixture"})
    assert cleanup[0]["kind"] == "cursor"
    session.release()


def test_a_retained_limit_classifier_submit_raises_that_refusal_without_replaying_its_consumed_cursor(monkeypatch):
    from tests.test_classifiers import user_event

    module = SimpleNamespace(
        decode_projection=lambda schema, records, *, tool_registry: [user_event("message")],
        SnapshotIncomplete=type("SnapshotIncomplete", (Exception,), {}),
    )
    monkeypatch.setitem(sys.modules, "cc_transcript.snapshots", module)
    cursor = "consumed-classifier-cursor"
    consumed = set()
    requests = []

    def exchange(wrapper):
        request = wrapper["request"]
        requests.append(request)
        match request["operation"]:
            case "prepare_classifier":
                return response(
                    request,
                    {
                        "kind": "classification",
                        "record_schema": "cc-transcript.event/1",
                        "records_json": ["owned fixture"],
                        "event_start": 0,
                    },
                    cursor=cursor,
                )
            case "submit_classifier" if request["cursor"] in consumed:
                return {
                    "schema": HOST_SCHEMA,
                    "response": failure(request["id"], "stale_cursor", "classifier cursor expired or was consumed"),
                }
            case "submit_classifier":
                consumed.add(request["cursor"])
                return {"schema": HOST_SCHEMA, "response": failure(request["id"], "retained_limit", "busy")}
            case "release":
                return response(request, {"kind": "released", "released": True})
            case _:
                pytest.fail("unexpected snapshot request")

    client = SnapshotClient(exchange)
    session = RemoteSession(
        client, Lease(client, description()), Path("/tmp/fixture.jsonl"), {"id": "native", "version": "1"}
    )

    with pytest.raises(EvidenceIncomplete) as caught:
        client.classify(session, lambda _: True, {"id": "configured", "version": "fixture"})
    session.release()

    assert (caught.value.status, caught.value.reason) == ("retained_limit", "busy")
    assert [request["operation"] for request in requests] == ["prepare_classifier", "submit_classifier", "release"]
    assert [request for request in requests if cursor in (request.get("cursor"), request.get("token"))] == [requests[1]]
    assert requests[1]["labels"] == [True]
    assert (requests[2]["kind"], requests[2]["token"]) == ("lease", "lease")
    assert session.lease.released
    assert not client._leases


def test_tool_registry_is_captured_once_and_cannot_change_during_preparation():
    from captain_hook.snapshots.client import EvidenceIncomplete

    captured = []

    def exchange(wrapper):
        captured.append(wrapper["tool_registry"])
        return response(wrapper["request"], {"kind": "released", "released": False})

    fields = {"path": "file", "content": "replacement"}
    client = SnapshotClient(exchange)
    client.bind_tool_registry({"mcp_edit": ("Edit", fields)})
    fields["content"] = "changed"
    client.call("stats")
    client.call("stats")
    assert (
        captured
        == [
            [
                {
                    "name": "mcp_edit",
                    "behaves_like": "Edit",
                    "span_edit": {"path": "file", "content": "replacement", "delete": None},
                }
            ]
        ]
        * 2
    )
    with pytest.raises(EvidenceIncomplete, match="changed during one evidence preparation"):
        client.bind_tool_registry({"mcp_edit": ("Edit", fields)})


def test_lease_renews_only_near_its_reported_expiry(monkeypatch):
    monkeypatch.setattr("captain_hook.snapshots.client.time.time", lambda: 100.0)
    calls = []

    def exchange(wrapper):
        req = wrapper["request"]
        calls.append(req)
        return response(req, {"kind": "renewed", "expires_unix_ms": 110_000})

    client = SnapshotClient(exchange)
    details = description() | {"lease_expires_unix_ms": 100_500}
    lease = Lease(client, details)
    assert lease.require() == details["handle"]
    assert lease.require() == details["handle"]
    assert len(calls) == 1
    assert calls[0]["operation"] == "renew"
    assert lease.expires_unix_ms == 110_000


def test_a_lease_at_the_foreground_deadline_is_not_renewed(monkeypatch):
    monkeypatch.setattr("captain_hook.snapshots.client.time.time", lambda: 100.0)

    def exchange(wrapper):
        request = wrapper["request"]
        assert request["operation"] == "acquire", "a lease the owner cannot extend was renewed"
        details = description() | {"lease_expires_unix_ms": request["deadline_unix_ms"]}
        return response(request, {"kind": "acquired", "description": details})

    client = SnapshotClient(exchange, foreground_seconds=0.75)
    client.bind_tool_registry({})
    session = client.acquire("/tmp/fixture.jsonl")

    assert session.lease.expires_unix_ms == client.foreground_deadline_unix_ms == 100_750
    assert session.lease.require() == session.lease.handle


def test_a_lease_renews_against_the_client_that_requires_it(monkeypatch):
    monkeypatch.setattr("captain_hook.snapshots.client.time.time", lambda: 129.5)
    calls = []

    def exchange(wrapper):
        calls.append(wrapper["request"]["operation"])
        return response(wrapper["request"], {"kind": "renewed", "expires_unix_ms": 159_500})

    foreground = SnapshotClient(exchange)
    foreground.foreground_deadline_unix_ms = 100_750
    background = SnapshotClient(exchange)
    lease = Lease(foreground, description() | {"lease_expires_unix_ms": 130_000})

    assert lease.require(background) == lease.handle
    assert calls == ["renew"]
    assert lease.expires_unix_ms == 159_500


def test_a_lease_dropped_before_a_widened_window_is_reacquired(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr("captain_hook.snapshots.client.time.time", lambda: clock.now)
    operations = []

    def exchange(wrapper):
        request = wrapper["request"]
        operations.append((request["operation"], request.get("tail_bytes")))
        if request["operation"] == "renew":
            reason = "lease does not belong to this claimant or generation"
            return {"schema": HOST_SCHEMA, "response": failure(request["id"], "stale_handle", reason)}
        lease = "first" if len(operations) == 1 else "second"
        details = description(lease) | {"lease_expires_unix_ms": request["deadline_unix_ms"]}
        return response(request, {"kind": "acquired", "description": details})

    client = SnapshotClient(exchange, foreground_seconds=0.75)
    client.bind_tool_registry({})
    session = client.acquire("/tmp/fixture.jsonl", tail_bytes=4096)
    clock.now = 101.0
    with client.foreground_at_least(15):
        assert session.view()["handle"] == description("second")["handle"]
    assert operations == [("acquire", 4096), ("renew", None), ("acquire", 4096)]
    assert session.lease.expires_unix_ms == 116_000
    assert client._leases == {session.lease}


def test_a_lease_the_owner_dropped_before_a_retain_is_reacquired_once():
    operations = []

    def exchange(wrapper):
        request = wrapper["request"]
        operations.append((request["operation"], request.get("handle", {}).get("lease_id")))
        if request["operation"] == "retain" and request["handle"]["lease_id"] == "first":
            reason = "lease does not belong to this claimant or generation"
            return {"schema": HOST_SCHEMA, "response": failure(request["id"], "stale_handle", reason)}
        if request["operation"] == "acquire":
            lease = "first" if operations.count(("acquire", None)) == 1 else "second"
            return response(request, {"kind": "acquired", "description": description(lease)})
        return response(request, {"kind": "acquired", "description": description("retained")})

    client = SnapshotClient(exchange)
    client.bind_tool_registry({})
    session = client.acquire("/tmp/fixture.jsonl")

    retained = session.retain()

    assert operations == [("acquire", None), ("retain", "first"), ("acquire", None), ("retain", "second")]
    assert session.lease.handle == description("second")["handle"]
    assert retained.lease.handle == description("retained")["handle"]


def test_a_lease_whose_transcript_was_replaced_is_not_reacquired(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr("captain_hook.snapshots.client.time.time", lambda: clock.now)
    operations = []

    def exchange(wrapper):
        request = wrapper["request"]
        operations.append(request["operation"])
        if request["operation"] == "renew":
            return {"schema": HOST_SCHEMA, "response": failure(request["id"], "stale_handle", "expired")}
        if request["operation"] == "release":
            return response(request, {"kind": "released", "released": True})
        source = "source" if operations.count("acquire") == 1 else "replaced"
        details = description() | {"source_id": source, "lease_expires_unix_ms": request["deadline_unix_ms"]}
        return response(request, {"kind": "acquired", "description": details})

    client = SnapshotClient(exchange, foreground_seconds=0.75)
    client.bind_tool_registry({})
    session = client.acquire("/tmp/fixture.jsonl")
    clock.now = 101.0
    with client.foreground_at_least(15), pytest.raises(EvidenceIncomplete) as caught:
        session.view()
    assert caught.value.status == "changed"
    assert operations == ["acquire", "renew", "acquire", "release"]
    assert client._leases == {session.lease}


@pytest.mark.parametrize("operation", ["retain", "renew"])
def test_a_stale_handle_after_the_foreground_deadline_is_a_deadline(monkeypatch, operation):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr("captain_hook.snapshots.client.time.time", lambda: clock.now)

    def exchange(wrapper):
        clock.now = 100.752
        return {"schema": HOST_SCHEMA, "response": failure(wrapper["request"]["id"], "stale_handle", "expired")}

    client = SnapshotClient(exchange, foreground_seconds=0.75)
    client.bind_tool_registry({})

    with pytest.raises(EvidenceIncomplete, match="lease expired at the foreground transcript deadline") as caught:
        client.call(operation, handle=description()["handle"])
    assert caught.value.status == "deadline"


def test_a_stale_handle_before_the_foreground_deadline_stays_stale(monkeypatch):
    monkeypatch.setattr("captain_hook.snapshots.client.time.time", lambda: 100.0)

    def exchange(wrapper):
        return {"schema": HOST_SCHEMA, "response": failure(wrapper["request"]["id"], "stale_handle", "foreign")}

    client = SnapshotClient(exchange, foreground_seconds=0.75)
    client.bind_tool_registry({})

    assert client.call("retain", handle=description()["handle"])["status"] == "stale_handle"


def test_release_after_the_foreground_deadline_accepts_a_stale_handle(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr("captain_hook.snapshots.client.time.time", lambda: clock.now)

    def exchange(wrapper):
        request = wrapper["request"]
        if request["operation"] == "acquire":
            details = description() | {"lease_expires_unix_ms": request["deadline_unix_ms"]}
            return response(request, {"kind": "acquired", "description": details})
        clock.now = 101.0
        return {"schema": HOST_SCHEMA, "response": failure(request["id"], "stale_handle", "expired")}

    client = SnapshotClient(exchange, foreground_seconds=0.75)
    client.bind_tool_registry({})
    session = client.acquire("/tmp/fixture.jsonl")

    session.release()

    assert session.lease.released


@pytest.mark.parametrize(
    ("changes", "rewritten"),
    [
        ({}, False),
        ({"mtime_ns": "4", "ctime_ns": "5", "source_bytes": 150, "committed_bytes": 150}, False),
        ({"source_bytes": 101, "provisional_tail": True}, False),
        ({"source_id": "other"}, True),
        ({"source_bytes": 99, "committed_bytes": 99}, True),
    ],
)
def test_builtin_classifier_accepts_an_appended_transcript_and_rejects_a_rewrite(changes, rewritten):
    from captain_hook.snapshots.client import EvidenceIncomplete

    classifier = {"id": "captain-lane", "version": "1"}
    initial = description("initial")
    derived = description("classified", classifier)
    derived["handle"] = dict(derived["handle"], snapshot_id="derived", generation="derived")
    derived.update(changes)
    requests = []

    def exchange(wrapper):
        request = wrapper["request"]
        requests.append(request)
        if request["operation"] == "acquire":
            assert request["classifier"] == classifier
            return response(request, {"kind": "acquired", "description": derived})
        assert request["operation"] == "release"
        return response(request, {"kind": "released", "released": True})

    client = SnapshotClient(exchange)
    original = RemoteSession(client, Lease(client, initial), Path(initial["canonical_path"]), initial["classifier"])
    try:
        if rewritten:
            with pytest.raises(EvidenceIncomplete, match="transcript was rewritten during classifier selection"):
                original.with_classifier(classifier)
            assert not original.lease.released
            assert requests[-1]["token"] == "classified"
        else:
            classified = original.with_classifier(classifier)
            assert original.lease.released
            assert classified.view()["classifier"] == classifier
            assert classified.view()["handle"] == derived["handle"]
            assert requests[-1]["token"] == "initial"
    finally:
        client.close()
    assert not client._leases


def test_builtin_classifier_keeps_its_existing_matching_lease():
    requests = []

    def exchange(wrapper):
        request = wrapper["request"]
        requests.append(request["operation"])
        assert request["operation"] == "release"
        return response(request, {"kind": "released", "released": True})

    client = SnapshotClient(exchange)
    source = description()
    session = RemoteSession(client, Lease(client, source), Path(source["canonical_path"]), source["classifier"])
    assert session.with_classifier(source["classifier"]) is session
    assert not requests
    session.release()
    assert requests == ["release"]


def test_selected_subagents_keep_child_classifiers_and_reuse_owned_leases(tmp_path):
    from captain_hook.testing.snapshots import FixtureOwner
    from tests.helpers import raw_assistant, raw_text, raw_tool_use
    from tests.test_snapshot_fixture_owner import write_messages

    directory = tmp_path / "conductor-workspaces"
    directory.mkdir()
    source = directory / "session.jsonl"
    write_messages(
        source,
        raw_text("user", "first"),
        raw_assistant(raw_tool_use("Agent", {"subagent_type": "first", "prompt": "go"}, "first")),
        raw_text("user", "second"),
        raw_assistant(raw_tool_use("Agent", {"subagent_type": "second", "prompt": "go"}, "second")),
    )
    children = directory / "session" / "subagents"
    children.mkdir(parents=True)
    write_messages(children / "agent-first.jsonl", raw_text("user", "first child"))
    write_messages(children / "agent-second.jsonl", raw_text("user", "second child"))
    nested = children / "agent-second" / "subagents"
    nested.mkdir(parents=True)
    (nested / "agent-invalid.jsonl").write_text("not json\n")
    attachment = directory / "unrelated.jsonl"
    attachment.write_text("not json\n")
    fixture = FixtureOwner()
    try:
        session = fixture.load(source).with_registered_sources(GraphSources(direct_paths=(attachment,)))
        assert session.classifier == {"id": "captain-conductor", "version": "1"}
        index = session.current_turn.subagents
        assert [item.id for item in index] == ["second"]
        child = index.with_type("second")[0].session
        assert child.classifier == {"id": "native", "version": "1"}
        assert child.user_text == "second child"
        before = fixture.client.call("stats")["data"]["counters"]
        assert before["cold_parses"] == 2
        for _ in range(3):
            assert session.current_turn.subagents is index
        after = fixture.client.call("stats")["data"]["counters"]
        assert after["source_opens"] == before["source_opens"]
        assert len(fixture.client._leases) == 2
        session.release()
        assert child.lease.released
        assert not fixture.client._leases
    finally:
        fixture.close()


def test_post_reply_cleanup_retries_only_deferred_leases():
    requests = []

    def cleanup(wrapper):
        request = wrapper["request"]
        requests.append(request)
        return response(request, {"kind": "released", "released": True})

    client = SnapshotClient(lambda _: pytest.fail("foreground exchange used"), cleanup_exchange=cleanup)
    client.bind_tool_registry({})
    active = Lease(client, description("active"))
    deferred = Lease(client, description("deferred"))
    deferred.cleanup_pending = True

    client.close_pending()

    assert not active.released
    assert deferred.released
    assert [request["token"] for request in requests] == ["deferred"]


def test_graph_query_budget_bounds_each_partial_step(tmp_path, monkeypatch):
    from captain_hook.snapshots.client import DEFAULT_LIMITS, EvidenceIncomplete
    from captain_hook.testing.snapshots import FixtureOwner
    from tests.helpers import raw_text
    from tests.test_snapshot_fixture_owner import write_messages

    monkeypatch.setenv("TMPDIR", str(tmp_path))
    source = tmp_path / "root.jsonl"
    attachment = tmp_path / "attachment.jsonl"
    write_messages(source, raw_text("user", "root"))
    write_messages(attachment, raw_text("user", "x" * 4096))
    fixture = FixtureOwner()
    try:
        session = fixture.load(source).with_registered_sources(GraphSources(direct_paths=(attachment,)))
        monkeypatch.setitem(DEFAULT_LIMITS, "max_source_read_bytes", 256)
        before = fixture.client.call("stats")["data"]["counters"]
        with pytest.raises(EvidenceIncomplete) as first:
            session.has_edit_to("src/**")
        assert first.value.status in {"source_limit", "incomplete"}
        after_first = fixture.client.call("stats")["data"]["counters"]
        with pytest.raises(EvidenceIncomplete) as second:
            session.has_read("README.md")
        assert second.value.status in {"source_limit", "incomplete"}
        after_second = fixture.client.call("stats")["data"]["counters"]
        assert 0 <= after_first["source_bytes_read"] - before["source_bytes_read"] <= 256
        assert 0 <= after_second["source_bytes_read"] - after_first["source_bytes_read"] <= 256
        session.release()
    finally:
        fixture.close()


class StubBridge:
    def __init__(self, data):
        self.data = data

    def __call__(self, wrapper):
        return response(wrapper["request"], self.data)

    def close(self):
        pass


def stats_data():
    from captain_hook.snapshots.validation import validator

    gauges = validator("host-response").schema["$defs"]["Core_Gauges"]["properties"]
    return {"kind": "stats", "counters": empty_usage(), "gauges": dict.fromkeys(gauges, 0)}


def test_a_cli_scope_never_schema_validates_a_bridge_response(monkeypatch):
    from captain_hook.snapshots import client as snapshots
    from captain_hook.snapshots import validation

    validated = []
    real = validation.validate
    monkeypatch.setattr(validation, "validate", lambda name, value: (validated.append(name), real(name, value))[1])
    monkeypatch.setattr(snapshots, "Bridge", lambda event=0: StubBridge(stats_data()))
    with snapshots.client_scope() as client:
        client.bind_tool_registry({})
        assert client.call("stats")["data"]["kind"] == "stats"
        assert validated == []
