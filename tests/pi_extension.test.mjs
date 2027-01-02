import assert from "node:assert/strict";
import { createHook } from "node:async_hooks";
import { linkSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, it } from "node:test";
import captHookExtension, {
  decodeFrame,
  encodePacket,
  findSocketPath,
  scopedEnv,
} from "../extensions/capt-hook.ts";

function makeHarness(overrides = {}) {
  const handlers = new Map();
  const notifications = [];
  const confirms = [];
  const pi = { on: (name, fn) => handlers.set(name, fn) };
  captHookExtension(pi);
  const ctx = {
    cwd: overrides.cwd ?? "/workspace/demo",
    hasUI: overrides.hasUI ?? false,
    mode: overrides.mode ?? "tui",
    sessionManager: {
      getSessionId: () => overrides.sessionId ?? "pi-sess-1",
      getSessionFile: () => overrides.sessionFile ?? "/sessions/pi-sess-1.jsonl",
      getEntries: () => overrides.entries ?? [],
    },
    ui: {
      notify: (msg, level) => notifications.push([msg, level]),
      confirm: async (title, msg) => {
        confirms.push([title, msg]);
        return overrides.confirm ? await overrides.confirm(title, msg) : true;
      },
    },
  };
  return { handlers, notifications, confirms, ctx };
}

function encodeEventReply(v1Reply, extra = {}, bodyExtra = {}) {
  const body = Buffer.from(
    JSON.stringify({
      schema: 1,
      status: "ok",
      stdout: v1Reply ? JSON.stringify(v1Reply) : "",
      stderr: "",
      exit: 0,
      elapsed_ms: 0.4,
      ...bodyExtra,
    }),
    "utf8",
  ).toString("base64");
  return Buffer.from(JSON.stringify({ ...extra, payload: { Body: body } }), "utf8");
}

async function captureStderr(fn) {
  const lines = [];
  const orig = process.stderr.write.bind(process.stderr);
  process.stderr.write = (chunk, encoding, cb) => {
    lines.push(typeof chunk === "string" ? chunk : chunk.toString("utf8"));
    if (typeof encoding === "function") encoding();
    else if (typeof cb === "function") cb();
    return true;
  };
  try {
    const result = await fn();
    return { result, lines };
  } finally {
    process.stderr.write = orig;
  }
}

async function startMockDaemon(onRequest, opts = {}) {
  const dir = mkdtempSync(join(tmpdir(), "chpi-"));
  const sockPath = join(dir, "d.sock");
  const session = Buffer.from("0123456789abcdef");
  const state = { connections: 0, hellos: [], requests: [], acks: [], goaways: 0 };
  let ackWaiter = null;
  let goawayWaiter = null;
  const sockets = new Set();

  const server = createServer((sock) => {
    sockets.add(sock);
    sock.on("close", () => sockets.delete(sock));
    state.connections += 1;
    const connNum = state.connections;
    let buf = Buffer.alloc(0);

    sock.on("data", (chunk) => {
      buf = buf.length ? Buffer.concat([buf, chunk]) : chunk;
      while (buf.length >= 4) {
        const len = buf.readUInt32BE(0);
        if (buf.length < 4 + len) break;
        const frame = decodeFrame(buf.subarray(4, 4 + len));
        buf = buf.subarray(4 + len);
        if (frame.kind === 1) {
          state.hellos.push(JSON.parse(frame.payload.toString("utf8")));
          if (opts.hangHandshake) return;
          if (opts.drainPreambleCount && connNum <= opts.drainPreambleCount) {
            sock.end(Buffer.from("DR", "ascii"));
            return;
          }
          const ack = opts.ack ?? {
            protocol: opts.ackProtocol ?? 3,
            schema: opts.ackSchema ?? "captain-hook.host.v2",
            session: session.toString("base64"),
            phase: "ready",
          };
          const pkt = encodePacket(2, ack);
          if (opts.frameProto !== undefined) pkt.writeUInt16BE(opts.frameProto, 8);
          sock.write(pkt);
          if (ack.rejected) sock.end();
        } else if (frame.kind === 3) {
          const req = JSON.parse(frame.payload.toString("utf8"));
          const parsed = JSON.parse(req.payload_raw);
          state.requests.push({ id: frame.id, req, parsed, connNum });
          const replyNow = (respBuf) => {
            if (opts.lifecycleBeforeResponse) {
              sock.write(encodePacket(11, { phase: "ready" }));
            }
            sock.write(encodePacket(4, respBuf, frame.id));
          };
          onRequest({ id: frame.id, req, parsed, connNum, reply: replyNow });
        } else if (frame.kind === 10) {
          state.acks.push({ id: frame.id, session: Buffer.from(frame.payload) });
          if (ackWaiter) {
            const w = ackWaiter;
            ackWaiter = null;
            w();
          }
        } else if (frame.kind === 8) {
          state.goaways += 1;
          if (goawayWaiter) {
            const w = goawayWaiter;
            goawayWaiter = null;
            w();
          }
          sock.end();
        }
      }
    });
  });

  await new Promise((resolve) => server.listen(sockPath, resolve));
  return {
    sockPath,
    session,
    state,
    openSockets: () => sockets.size,
    waitForAck: () =>
      state.acks.length
        ? Promise.resolve()
        : new Promise((r) => {
            ackWaiter = r;
          }),
    waitForGoAway: () =>
      state.goaways
        ? Promise.resolve()
        : new Promise((r) => {
            goawayWaiter = r;
          }),
    close: async () => {
      for (const s of sockets) s.destroy();
      await new Promise((resolve) => server.close(resolve));
      rmSync(dir, { recursive: true, force: true });
    },
  };
}

async function withEnv(updates, fn) {
  const saved = {};
  for (const k of Object.keys(updates)) saved[k] = process.env[k];
  for (const [k, v] of Object.entries(updates)) {
    if (v === undefined) delete process.env[k];
    else process.env[k] = v;
  }
  try {
    return await fn();
  } finally {
    for (const [k, v] of Object.entries(saved)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
  }
}

describe("pi capt-hook extension", () => {
  it("resolves socket from CAPT_HOOKD_SOCKET or DAEMONKIT_HOME", async () => {
    await withEnv({ CAPT_HOOKD_SOCKET: "" }, () => {
      assert.equal(findSocketPath(), null);
    });
    await withEnv({ CAPT_HOOKD_SOCKET: "/custom/daemon.sock" }, () => {
      assert.equal(findSocketPath(), "/custom/daemon.sock");
    });
    const fakeHome = mkdtempSync(join(tmpdir(), "chdk-"));
    try {
      const stateDir = join(fakeHome, ".daemonkit", "a", "com.example.captain-hook.host.v1");
      mkdirSync(stateDir, { recursive: true });
      await withEnv({ CAPT_HOOKD_SOCKET: undefined, DAEMONKIT_HOME: fakeHome }, () => {
        assert.equal(findSocketPath(), join(stateDir, "daemon.sock"));
      });
    } finally {
      rmSync(fakeHome, { recursive: true, force: true });
    }
  });

  it("filters scoped environment and forces CAPT_HOOK_PROVIDER=pi", () => {
    const out = scopedEnv({
      PI_PROJECT_DIR: "/proj",
      CAPT_HOOK_PROVIDER: "claude",
      XDG_CACHE_HOME: "/cache",
      XDG_CACHE_HOME_EXTRA: "/drop-prefix",
      AWS_SECRET_ACCESS_KEY: "secret",
      UNRELATED_VAR: "drop",
    });
    assert.deepEqual(out, {
      PI_PROJECT_DIR: "/proj",
      CAPT_HOOK_PROVIDER: "pi",
      XDG_CACHE_HOME: "/cache",
    });
  });

  it("carries the execution mode on input, tool and session lifecycle requests", async () => {
    const daemon = await startMockDaemon(({ reply }) =>
      reply(encodeEventReply({ v: 1, type: "session.start.ok", id: "pi" })),
    );
    try {
      await withEnv(
        { CAPT_HOOKD_SOCKET: daemon.sockPath, PI_CODING_AGENT_MODE: "json" },
        async () => {
          for (const mode of ["tui", "rpc", "json", "print"]) {
            const { handlers, ctx } = makeHarness({ mode });
            for (const event of ["session_start", "input", "tool_result", "session_shutdown"]) {
              await handlers.get(event)({ type: event }, ctx);
            }
          }
          assert.deepEqual(
            daemon.state.requests.map(({ req }) => [req.event, req.env.PI_CODING_AGENT_MODE]),
            ["tui", "rpc", "json", "print"].flatMap((mode) =>
              ["session_start", "input", "tool_result", "session_shutdown"].map((event) => [
                event,
                mode,
              ]),
            ),
          );
        },
      );
    } finally {
      await daemon.close();
    }
  });

  it("runs tool_call unchecked and tells the agent on an unreachable daemon without throwing on lifecycle events", async () => {
    await withEnv({ CAPT_HOOKD_SOCKET: "", PI_SESSION_ID: undefined }, async () => {
      const { handlers, notifications, ctx } = makeHarness();
      const { result, lines } = await captureStderr(async () => {
        await handlers.get("session_start")({ type: "session_start", reason: "startup" }, ctx);
        const first = await handlers.get("tool_call")(
          { type: "tool_call", toolCallId: "t1", toolName: "bash", input: { command: "ls" } },
          ctx,
        );
        const second = await handlers.get("tool_call")(
          { type: "tool_call", toolCallId: "t2", toolName: "bash", input: { command: "pwd" } },
          ctx,
        );
        const after = await handlers.get("tool_result")(
          { type: "tool_result", toolCallId: "t1", content: [{ type: "text", text: "a.txt" }] },
          ctx,
        );
        await handlers.get("session_shutdown")({ type: "session_shutdown", reason: "quit" }, ctx);
        return { first, second, after };
      });
      assert.equal(result.first, undefined);
      assert.equal(result.second, undefined);
      assert.deepEqual(result.after, {
        content: [
          { type: "text", text: "a.txt" },
          { type: "text", text: "guard unavailable: capt-hookd socket not found; ran unchecked" },
        ],
      });
      assert.equal(lines.length, 5);
      for (const line of lines) {
        assert.match(line, /^guard unavailable: capt-hookd socket not found\n$/);
      }
      assert.equal(notifications.length, 5);
      for (const [msg, level] of notifications) {
        assert.equal(level, "warning");
        assert.match(msg, /^guard unavailable: /);
      }
    });

    const dir = mkdtempSync(join(tmpdir(), "chref-"));
    const live = join(dir, "live.sock");
    const stale = join(dir, "stale.sock");
    const missing = join(dir, "missing.sock");
    const srv = createServer();
    try {
      await new Promise((resolve) => srv.listen(live, resolve));
      linkSync(live, stale);
      await new Promise((resolve) => srv.close(resolve));

      for (const [sockPath, codeRe] of [
        [stale, /ECONNREFUSED/],
        [missing, /ENOENT/],
      ]) {
        await withEnv({ CAPT_HOOKD_SOCKET: sockPath }, async () => {
          const { handlers, notifications, ctx } = makeHarness();
          const { result, lines } = await captureStderr(() =>
            handlers.get("tool_call")(
              { type: "tool_call", toolCallId: "tr-1", toolName: "bash", input: { command: "ls" } },
              ctx,
            ),
          );
          assert.equal(result, undefined);
          assert.equal(lines.length, 1);
          assert.match(lines[0], /^guard unavailable: /);
          assert.match(lines[0], codeRe);
          assert.equal(notifications.length, 1);
          assert.equal(notifications[0][1], "warning");
          assert.equal(`${notifications[0][0]}\n`, lines[0]);
        });
      }
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("runs tool_call unchecked after a 2s timeout, warns without throwing on session_start, and reconnects cleanly", async () => {
    const hungHandshake = await startMockDaemon(() => {}, { hangHandshake: true });
    try {
      await withEnv(
        { CAPT_HOOKD_SOCKET: hungHandshake.sockPath, PI_SESSION_ID: undefined },
        async () => {
          const { handlers, notifications, ctx } = makeHarness();
          const started = Date.now();
          const { lines } = await captureStderr(() =>
            handlers.get("session_start")({ type: "session_start", reason: "startup" }, ctx),
          );
          const elapsed = Date.now() - started;
          assert.ok(elapsed >= 1_800 && elapsed < 4_000, `handshake bound missed: ${elapsed}ms`);
          assert.equal(lines.length, 1);
          assert.match(lines[0], /^guard unavailable: capt-hookd timeout after 2000ms\n$/);
          assert.equal(notifications.length, 1);
          assert.equal(notifications[0][1], "warning");
          assert.equal(notifications[0][0], "guard unavailable: capt-hookd timeout after 2000ms");
        },
      );
    } finally {
      await hungHandshake.close();
    }

    let hungOnce = false;
    const hungEvent = await startMockDaemon(({ req, reply }) => {
      if (req.event === "tool_call" && !hungOnce) {
        hungOnce = true;
        return;
      }
      reply(
        encodeEventReply({
          v: 1,
          type: "tool.before.ok",
          id: "pi",
          action: "block",
          reason: "recovered",
        }),
      );
    });
    try {
      await withEnv({ CAPT_HOOKD_SOCKET: hungEvent.sockPath }, async () => {
        const { handlers, notifications, ctx } = makeHarness();
        const started = Date.now();
        const { result, lines } = await captureStderr(() =>
          handlers.get("tool_call")(
            { type: "tool_call", toolCallId: "h1", toolName: "bash", input: { command: "ls" } },
            ctx,
          ),
        );
        const elapsed = Date.now() - started;
        assert.equal(result, undefined);
        assert.ok(elapsed >= 1_800 && elapsed < 4_000, `event timeout bound missed: ${elapsed}ms`);
        assert.equal(lines.length, 1);
        assert.match(lines[0], /^guard unavailable: capt-hookd timeout after 2000ms\n$/);
        assert.equal(notifications.length, 1);
        assert.equal(notifications[0][1], "warning");
        assert.equal(notifications[0][0], "guard unavailable: capt-hookd timeout after 2000ms");

        const next = await handlers.get("tool_call")(
          { type: "tool_call", toolCallId: "h2", toolName: "bash", input: { command: "ls" } },
          ctx,
        );
        assert.deepEqual(next, { block: true, reason: "recovered" });
        assert.equal(hungEvent.state.connections, 2);
      });
    } finally {
      await hungEvent.close();
    }
  });

  it("completes handshake, sends FrameAck with session token, ignores lifecycle frames, and applies session_start reply", async () => {
    const daemon = await startMockDaemon(
      ({ reply }) => {
        reply(
          encodeEventReply(
            {
              v: 1,
              type: "session.start.ok",
              id: "pi",
              env: { PI_EXT_TEST_ENV: "loaded" },
              additional_context: "session banner",
              system_message: "hooks active",
            },
            { ack: true },
          ),
        );
      },
      { lifecycleBeforeResponse: true },
    );
    const prevTestEnv = process.env.PI_EXT_TEST_ENV;
    try {
      await withEnv({ CAPT_HOOKD_SOCKET: daemon.sockPath, PI_SESSION_ID: undefined }, async () => {
        const { handlers, notifications, ctx } = makeHarness();
        await handlers.get("session_start")({ type: "session_start", reason: "startup" }, ctx);
        await daemon.waitForAck();
        assert.deepEqual(daemon.state.hellos, [{ protocol: 3, schema: "captain-hook.host.v2" }]);
        assert.equal(daemon.state.requests.length, 1);
        const { req, parsed } = daemon.state.requests[0];
        assert.equal(req.schema, 1);
        assert.equal(req.event, "session_start");
        assert.equal(req.client_pid, process.pid);
        assert.equal(req.client_ppid, process.ppid);
        assert.equal(req.env.CAPT_HOOK_PROVIDER, "pi");
        assert.equal(req.env.PI_SESSION_ID, "pi-sess-1");
        assert.equal(process.env.PI_SESSION_ID, "pi-sess-1");
        assert.equal(parsed.session_id, "pi-sess-1");
        assert.equal(parsed.transcript_path, "/sessions/pi-sess-1.jsonl");
        assert.equal(process.env.PI_EXT_TEST_ENV, "loaded");
        assert.deepEqual(notifications, [["hooks active", "info"]]);
        assert.equal(daemon.state.acks.length, 1);
        assert.equal(daemon.state.acks[0].id, 1n);
        assert.ok(daemon.state.acks[0].session.equals(daemon.session));
        const injected = await handlers.get("before_agent_start")();
        assert.deepEqual(injected, {
          message: { customType: "capt-hook", content: "session banner", display: false },
        });
        assert.equal(await handlers.get("before_agent_start")(), undefined);
      });
    } finally {
      if (prevTestEnv === undefined) delete process.env.PI_EXT_TEST_ENV;
      else process.env.PI_EXT_TEST_ENV = prevTestEnv;
      await daemon.close();
    }
  });

  it("exports PI_SESSION_ID on session_start and updates it on subsequent sessions", async () => {
    const daemon = await startMockDaemon(({ reply }) => {
      reply(encodeEventReply({ v: 1, type: "session.start.ok", id: "pi" }));
    });
    try {
      await withEnv({ CAPT_HOOKD_SOCKET: daemon.sockPath, PI_SESSION_ID: undefined }, async () => {
        const { handlers, ctx } = makeHarness({ sessionId: "pi-sess-a" });
        await handlers.get("session_start")({ type: "session_start", reason: "startup" }, ctx);
        assert.equal(process.env.PI_SESSION_ID, "pi-sess-a");
        assert.equal(daemon.state.requests[0].req.env.PI_SESSION_ID, "pi-sess-a");

        ctx.sessionManager.getSessionId = () => "pi-sess-b";
        await handlers.get("session_start")({ type: "session_start", reason: "new" }, ctx);
        assert.equal(process.env.PI_SESSION_ID, "pi-sess-b");
        assert.equal(daemon.state.requests[1].req.env.PI_SESSION_ID, "pi-sess-b");
      });
    } finally {
      await daemon.close();
    }

    await withEnv({ CAPT_HOOKD_SOCKET: "", PI_SESSION_ID: undefined }, async () => {
      const { handlers, ctx } = makeHarness({ sessionId: "pi-sess-offline" });
      await captureStderr(() =>
        handlers.get("session_start")({ type: "session_start", reason: "startup" }, ctx),
      );
      assert.equal(process.env.PI_SESSION_ID, "pi-sess-offline");
    });
  });

  it("handles input block, transform, and queued context", async () => {
    const daemon = await startMockDaemon(({ parsed, reply }) => {
      if (parsed.text === "forbidden") {
        reply(
          encodeEventReply({
            v: 1,
            type: "prompt.submit.ok",
            id: "pi",
            action: "block",
            reason: "no secrets",
          }),
        );
      } else {
        reply(
          encodeEventReply({
            v: 1,
            type: "prompt.submit.ok",
            id: "pi",
            action: "transform",
            transformed_prompt: "clean prompt",
            additional_context: "prompt note",
          }),
        );
      }
    });
    try {
      await withEnv({ CAPT_HOOKD_SOCKET: daemon.sockPath }, async () => {
        const { handlers, notifications, ctx } = makeHarness();
        const blocked = await handlers.get("input")(
          { type: "input", text: "forbidden", source: "interactive" },
          ctx,
        );
        assert.deepEqual(blocked, { action: "handled" });
        assert.deepEqual(notifications, [["no secrets", "warning"]]);

        const images = [{ type: "image", data: "abc", mimeType: "image/png" }];
        const transformed = await handlers.get("input")(
          { type: "input", text: "raw", images, source: "interactive" },
          ctx,
        );
        assert.deepEqual(transformed, { action: "transform", text: "clean prompt" });
        const msg = await handlers.get("before_agent_start")();
        assert.deepEqual(msg, {
          message: { customType: "capt-hook", content: "prompt note", display: false },
        });
      });
    } finally {
      await daemon.close();
    }
  });

  it("applies tool_call block, in-place rewrite, and combines pre/post notes on tool_result preserving structuredContent", async () => {
    const daemon = await startMockDaemon(({ req, parsed, reply }) => {
      if (req.event === "tool_call" && parsed.input.command === "rm -rf /") {
        reply(
          encodeEventReply({
            v: 1,
            type: "tool.before.ok",
            id: "pi",
            action: "block",
            reason: "denied",
          }),
        );
      } else if (req.event === "tool_call") {
        reply(
          encodeEventReply({
            v: 1,
            type: "tool.before.ok",
            id: "pi",
            action: "rewrite",
            updated_input: { path: "safe.py" },
            additional_context: "pre-note",
          }),
        );
      } else {
        reply(
          encodeEventReply({
            v: 1,
            type: "tool.after.ok",
            id: "pi",
            action: "block",
            reason: "post-block",
            additional_context: "post-note",
          }),
        );
      }
    });
    try {
      await withEnv({ CAPT_HOOKD_SOCKET: daemon.sockPath }, async () => {
        const { handlers, ctx } = makeHarness();
        const blocked = await handlers.get("tool_call")(
          {
            type: "tool_call",
            toolCallId: "c-blk",
            toolName: "bash",
            input: { command: "rm -rf /" },
          },
          ctx,
        );
        assert.deepEqual(blocked, { block: true, reason: "denied" });

        const inputObj = { path: "old.py", obsolete: true };
        const rwRes = await handlers.get("tool_call")(
          { type: "tool_call", toolCallId: "c-rw", toolName: "read", input: inputObj },
          ctx,
        );
        assert.equal(rwRes, undefined);
        assert.deepEqual(inputObj, { path: "safe.py" });

        const postRes = await handlers.get("tool_result")(
          {
            type: "tool_result",
            toolCallId: "c-rw",
            toolName: "read",
            input: inputObj,
            content: [{ type: "text", text: "original" }],
            structuredContent: { lines: 3 },
            isError: false,
          },
          ctx,
        );
        assert.deepEqual(postRes, {
          content: [
            { type: "text", text: "original" },
            { type: "text", text: "pre-note\n\npost-block\n\npost-note" },
          ],
          structuredContent: { lines: 3 },
          isError: true,
        });
      });
    } finally {
      await daemon.close();
    }
  });

  it("strips non-serializable fields from session_before_compact and honors cancel", async () => {
    const daemon = await startMockDaemon(({ reply }) => {
      reply(
        encodeEventReply({
          v: 1,
          type: "compact.before.ok",
          id: "pi",
          action: "cancel",
          reason: "wait for tests",
          additional_context: "compact advice",
        }),
      );
    });
    try {
      await withEnv({ CAPT_HOOKD_SOCKET: daemon.sockPath }, async () => {
        const { handlers, notifications, ctx } = makeHarness();
        const res = await handlers.get("session_before_compact")(
          {
            type: "session_before_compact",
            reason: "threshold",
            customInstructions: "keep errors",
            willRetry: false,
            signal: new AbortController().signal,
            branchEntries: [{ id: "big-entry" }],
            preparation: {
              tokensBefore: 64000,
              firstKeptEntryId: "e-9",
              messagesToSummarize: [{ role: "user" }],
            },
          },
          ctx,
        );
        assert.deepEqual(res, { cancel: true });
        assert.deepEqual(notifications, [["wait for tests", "warning"]]);
        const sent = daemon.state.requests[0].parsed;
        assert.equal("signal" in sent, false);
        assert.equal("branchEntries" in sent, false);
        assert.deepEqual(sent.preparation, { tokensBefore: 64000, firstKeptEntryId: "e-9" });
        const msg = await handlers.get("before_agent_start")();
        assert.deepEqual(msg, {
          message: { customType: "capt-hook", content: "compact advice", display: false },
        });
      });
    } finally {
      await daemon.close();
    }
  });

  it("reconnects once after DR drain preamble and after runtime_draining rejection", async () => {
    const drainDaemon = await startMockDaemon(
      ({ reply }) =>
        reply(
          encodeEventReply({
            v: 1,
            type: "tool.before.ok",
            id: "pi",
            action: "block",
            reason: "after-dr",
          }),
        ),
      { drainPreambleCount: 1 },
    );
    try {
      await withEnv({ CAPT_HOOKD_SOCKET: drainDaemon.sockPath }, async () => {
        const { handlers, ctx } = makeHarness();
        const res = await handlers.get("tool_call")(
          { type: "tool_call", toolCallId: "d1", toolName: "bash", input: { command: "x" } },
          ctx,
        );
        assert.deepEqual(res, { block: true, reason: "after-dr" });
        assert.equal(drainDaemon.state.connections, 2);
      });
    } finally {
      await drainDaemon.close();
    }

    const rejectDaemon = await startMockDaemon(({ connNum, reply }) => {
      if (connNum === 1) {
        reply(
          Buffer.from(
            JSON.stringify({ rejected: true, code: "runtime_draining", reason: "draining" }),
            "utf8",
          ),
        );
      } else {
        reply(
          encodeEventReply({
            v: 1,
            type: "tool.before.ok",
            id: "pi",
            action: "block",
            reason: "after-reject",
          }),
        );
      }
    });
    try {
      await withEnv({ CAPT_HOOKD_SOCKET: rejectDaemon.sockPath }, async () => {
        const { handlers, ctx } = makeHarness();
        const res = await handlers.get("tool_call")(
          { type: "tool_call", toolCallId: "d2", toolName: "bash", input: { command: "y" } },
          ctx,
        );
        assert.deepEqual(res, { block: true, reason: "after-reject" });
        assert.equal(rejectDaemon.state.connections, 2);
      });
    } finally {
      await rejectDaemon.close();
    }
  });

  it("multiplexes out-of-order concurrent tool calls over one socket and sends GoAway on shutdown", async () => {
    let firstReply = null;
    let fastDone = false;
    const daemon = await startMockDaemon(({ req, parsed, reply }) => {
      if (req.event === "session_shutdown") {
        reply(encodeEventReply({ v: 1, type: "session.end.ok", id: "pi" }));
        return;
      }
      if (parsed.toolCallId === "slow") {
        firstReply = () =>
          reply(
            encodeEventReply({
              v: 1,
              type: "tool.before.ok",
              id: "pi",
              action: "block",
              reason: "slow-res",
            }),
          );
        if (fastDone) firstReply();
      } else {
        reply(
          encodeEventReply({
            v: 1,
            type: "tool.before.ok",
            id: "pi",
            action: "block",
            reason: "fast-res",
          }),
        );
        fastDone = true;
        if (firstReply) firstReply();
      }
    });
    try {
      await withEnv({ CAPT_HOOKD_SOCKET: daemon.sockPath }, async () => {
        const { handlers, ctx } = makeHarness();
        const pSlow = handlers.get("tool_call")(
          { type: "tool_call", toolCallId: "slow", toolName: "bash", input: { command: "a" } },
          ctx,
        );
        const pFast = handlers.get("tool_call")(
          { type: "tool_call", toolCallId: "fast", toolName: "bash", input: { command: "b" } },
          ctx,
        );
        const [rSlow, rFast] = await Promise.all([pSlow, pFast]);
        assert.deepEqual(rSlow, { block: true, reason: "slow-res" });
        assert.deepEqual(rFast, { block: true, reason: "fast-res" });
        assert.equal(daemon.state.connections, 1);

        await handlers.get("session_shutdown")({ type: "session_shutdown", reason: "quit" }, ctx);
        await daemon.waitForGoAway();
        assert.equal(daemon.state.goaways, 1);
      });
    } finally {
      await daemon.close();
    }
  });

  it("denies headless ask decisions when PI_CC_PERMISSION_MODE is unset", async () => {
    const daemon = await startMockDaemon(({ reply }) => {
      reply(
        encodeEventReply({
          v: 1,
          type: "tool.before.ok",
          id: "pi",
          action: "ask",
          reason: "confirm bash",
          additional_context: "ask-note",
        }),
      );
    });
    try {
      await withEnv(
        { CAPT_HOOKD_SOCKET: daemon.sockPath, PI_CC_PERMISSION_MODE: undefined },
        async () => {
          for (const opts of [{ hasUI: false }, { hasUI: true, mode: "rpc" }]) {
            const { handlers, confirms, ctx } = makeHarness(opts);
            const res = await handlers.get("tool_call")(
              {
                type: "tool_call",
                toolCallId: "ask-hl",
                toolName: "bash",
                input: { command: "ls" },
              },
              ctx,
            );
            assert.deepEqual(res, { block: true, reason: "confirm bash" });
            assert.deepEqual(confirms, []);
          }
          assert.equal("permission_mode" in daemon.state.requests[0].parsed, false);
        },
      );
    } finally {
      await daemon.close();
    }
  });

  it("confirms ask decisions through ctx.ui.confirm when UI is present in tui mode", async () => {
    const daemon = await startMockDaemon(({ req, reply }) => {
      if (req.event === "tool_call") {
        reply(
          encodeEventReply({
            v: 1,
            type: "tool.before.ok",
            id: "pi",
            action: "ask",
            reason: "allow command?",
            additional_context: "confirmed-note",
          }),
        );
      } else {
        reply(encodeEventReply({ v: 1, type: "tool.after.ok", id: "pi", action: "allow" }));
      }
    });
    try {
      await withEnv(
        { CAPT_HOOKD_SOCKET: daemon.sockPath, PI_CC_PERMISSION_MODE: undefined },
        async () => {
          const declined = makeHarness({ hasUI: true, mode: "tui", confirm: () => false });
          const blocked = await declined.handlers.get("tool_call")(
            { type: "tool_call", toolCallId: "ask-no", toolName: "bash", input: { command: "ls" } },
            declined.ctx,
          );
          assert.deepEqual(blocked, { block: true, reason: "allow command?" });
          assert.deepEqual(declined.confirms, [["capt-hook", "allow command?"]]);

          const approved = makeHarness({ hasUI: true, confirm: () => true });
          const allowed = await approved.handlers.get("tool_call")(
            {
              type: "tool_call",
              toolCallId: "ask-yes",
              toolName: "bash",
              input: { command: "ls" },
            },
            approved.ctx,
          );
          assert.equal(allowed, undefined);
          assert.deepEqual(approved.confirms, [["capt-hook", "allow command?"]]);
          const post = await approved.handlers.get("tool_result")(
            {
              type: "tool_result",
              toolCallId: "ask-yes",
              toolName: "bash",
              input: { command: "ls" },
              content: [{ type: "text", text: "ok" }],
              isError: false,
            },
            approved.ctx,
          );
          assert.deepEqual(post, {
            content: [
              { type: "text", text: "ok" },
              { type: "text", text: "confirmed-note" },
            ],
          });
        },
      );
    } finally {
      await daemon.close();
    }
  });

  it("forwards PI_CC_PERMISSION_MODE and applies Claude permission modes to hook decisions", async () => {
    const daemon = await startMockDaemon(({ parsed, reply }) => {
      if (parsed.input?.command === "hard-block") {
        reply(
          encodeEventReply({
            v: 1,
            type: "tool.before.ok",
            id: "pi",
            action: "block",
            reason: "denied",
          }),
        );
      } else {
        reply(
          encodeEventReply({
            v: 1,
            type: "tool.before.ok",
            id: "pi",
            action: "ask",
            reason: "confirm action",
          }),
        );
      }
    });
    const headlessModes = [{ hasUI: false }, { hasUI: true, mode: "rpc" }];
    try {
      await withEnv(
        { CAPT_HOOKD_SOCKET: daemon.sockPath, PI_CC_PERMISSION_MODE: "bypassPermissions" },
        async () => {
          for (const opts of [
            ...headlessModes,
            { hasUI: true, mode: "tui", confirm: () => false },
          ]) {
            const { handlers, confirms, ctx } = makeHarness(opts);
            const askRes = await handlers.get("tool_call")(
              { type: "tool_call", toolCallId: "m1", toolName: "bash", input: { command: "ls" } },
              ctx,
            );
            assert.equal(askRes, undefined);
            assert.deepEqual(confirms, []);
            assert.equal(daemon.state.requests.at(-1).parsed.permission_mode, "bypassPermissions");
            assert.equal(
              daemon.state.requests.at(-1).req.env.PI_CC_PERMISSION_MODE,
              "bypassPermissions",
            );

            const blockRes = await handlers.get("tool_call")(
              {
                type: "tool_call",
                toolCallId: "m2",
                toolName: "bash",
                input: { command: "hard-block" },
              },
              ctx,
            );
            assert.deepEqual(blockRes, { block: true, reason: "denied" });
          }
        },
      );

      await withEnv(
        { CAPT_HOOKD_SOCKET: daemon.sockPath, PI_CC_PERMISSION_MODE: "dontAsk" },
        async () => {
          for (const opts of [
            ...headlessModes,
            { hasUI: true, mode: "tui", confirm: () => true },
          ]) {
            const { handlers, confirms, ctx } = makeHarness(opts);
            const res = await handlers.get("tool_call")(
              { type: "tool_call", toolCallId: "m3", toolName: "bash", input: { command: "ls" } },
              ctx,
            );
            assert.deepEqual(res, { block: true, reason: "confirm action" });
            assert.deepEqual(confirms, []);
          }
        },
      );

      await withEnv(
        { CAPT_HOOKD_SOCKET: daemon.sockPath, PI_CC_PERMISSION_MODE: "acceptEdits" },
        async () => {
          for (const opts of headlessModes) {
            const headless = makeHarness(opts);
            for (const toolName of ["edit", "write", "MultiEdit", "NotebookEdit"]) {
              const res = await headless.handlers.get("tool_call")(
                {
                  type: "tool_call",
                  toolCallId: `ae-hl-${toolName}`,
                  toolName,
                  input: { path: "a.py" },
                },
                headless.ctx,
              );
              assert.equal(res, undefined);
            }
            const bashHl = await headless.handlers.get("tool_call")(
              {
                type: "tool_call",
                toolCallId: "ae-bash-hl",
                toolName: "bash",
                input: { command: "ls" },
              },
              headless.ctx,
            );
            assert.deepEqual(bashHl, { block: true, reason: "confirm action" });
            assert.deepEqual(headless.confirms, []);
          }

          const uiDeclined = makeHarness({ hasUI: true, mode: "tui", confirm: () => false });
          for (const toolName of ["edit", "write", "MultiEdit", "NotebookEdit"]) {
            const res = await uiDeclined.handlers.get("tool_call")(
              {
                type: "tool_call",
                toolCallId: `ae-${toolName}`,
                toolName,
                input: { path: "a.py" },
              },
              uiDeclined.ctx,
            );
            assert.equal(res, undefined);
          }
          assert.deepEqual(uiDeclined.confirms, []);

          const bashDeclined = await uiDeclined.handlers.get("tool_call")(
            {
              type: "tool_call",
              toolCallId: "ae-bash-no",
              toolName: "bash",
              input: { command: "ls" },
            },
            uiDeclined.ctx,
          );
          assert.deepEqual(bashDeclined, { block: true, reason: "confirm action" });
          assert.deepEqual(uiDeclined.confirms, [["capt-hook", "confirm action"]]);

          const uiApproved = makeHarness({ hasUI: true, mode: "tui", confirm: () => true });
          const bashApproved = await uiApproved.handlers.get("tool_call")(
            {
              type: "tool_call",
              toolCallId: "ae-bash-yes",
              toolName: "bash",
              input: { command: "ls" },
            },
            uiApproved.ctx,
          );
          assert.equal(bashApproved, undefined);
          assert.deepEqual(uiApproved.confirms, [["capt-hook", "confirm action"]]);
        },
      );

      for (const mode of ["default", "plan"]) {
        await withEnv(
          { CAPT_HOOKD_SOCKET: daemon.sockPath, PI_CC_PERMISSION_MODE: mode },
          async () => {
            for (const opts of headlessModes) {
              const { handlers, confirms, ctx } = makeHarness(opts);
              const res = await handlers.get("tool_call")(
                {
                  type: "tool_call",
                  toolCallId: `m-${mode}-hl`,
                  toolName: "bash",
                  input: { command: "ls" },
                },
                ctx,
              );
              assert.deepEqual(res, { block: true, reason: "confirm action" });
              assert.deepEqual(confirms, []);
              assert.equal(daemon.state.requests.at(-1).parsed.permission_mode, mode);
            }

            const declined = makeHarness({ hasUI: true, mode: "tui", confirm: () => false });
            const blocked = await declined.handlers.get("tool_call")(
              {
                type: "tool_call",
                toolCallId: `m-${mode}-no`,
                toolName: "bash",
                input: { command: "ls" },
              },
              declined.ctx,
            );
            assert.deepEqual(blocked, { block: true, reason: "confirm action" });
            assert.deepEqual(declined.confirms, [["capt-hook", "confirm action"]]);

            const approved = makeHarness({ hasUI: true, mode: "tui", confirm: () => true });
            const allowed = await approved.handlers.get("tool_call")(
              {
                type: "tool_call",
                toolCallId: `m-${mode}-yes`,
                toolName: "bash",
                input: { command: "ls" },
              },
              approved.ctx,
            );
            assert.equal(allowed, undefined);
            assert.deepEqual(approved.confirms, [["capt-hook", "confirm action"]]);
          },
        );
      }
    } finally {
      await daemon.close();
    }
  });

  it("blocks tool_call and warns on handshake and response rejection without throwing on lifecycle events", async () => {
    const rejectedHandshake = await startMockDaemon(() => {}, {
      ack: {
        protocol: 3,
        schema: "captain-hook.host.v2",
        rejected: true,
        code: "session_capacity",
        reason: "session slots full",
      },
    });
    const rejectedResp = await startMockDaemon(({ parsed, reply }) => {
      if (parsed.toolCallId === "rej-1") {
        reply(
          Buffer.from(
            JSON.stringify({
              rejected: true,
              code: "build_mismatch",
              reason: "wire: client schema is not accepted by this server",
            }),
            "utf8",
          ),
        );
      } else {
        reply(encodeEventReply({ v: 1, type: "tool.before.ok", id: "pi", action: "allow" }));
      }
    });
    try {
      await withEnv(
        { CAPT_HOOKD_SOCKET: rejectedHandshake.sockPath, PI_SESSION_ID: undefined },
        async () => {
          const { handlers, notifications, ctx } = makeHarness();
          const { result, lines } = await captureStderr(async () => {
            await handlers.get("session_start")({ type: "session_start", reason: "startup" }, ctx);
            return await handlers.get("tool_call")(
              {
                type: "tool_call",
                toolCallId: "hs-rej",
                toolName: "bash",
                input: { command: "ls" },
              },
              ctx,
            );
          });
          assert.equal(result?.block, true);
          assert.ok(result.reason.includes("session slots full"));
          assert.equal(lines.length, 2);
          for (const line of lines) assert.ok(line.includes("session slots full"));
          assert.equal(notifications.length, 2);
          for (const [msg, level] of notifications) {
            assert.equal(level, "warning");
            assert.ok(msg.includes("session slots full"));
          }
        },
      );

      await withEnv({ CAPT_HOOKD_SOCKET: rejectedResp.sockPath }, async () => {
        const { handlers, notifications, ctx } = makeHarness();
        const { result, lines } = await captureStderr(() =>
          handlers.get("tool_call")(
            { type: "tool_call", toolCallId: "rej-1", toolName: "bash", input: { command: "ls" } },
            ctx,
          ),
        );
        assert.equal(result?.block, true);
        assert.ok(result.reason.includes("wire: client schema is not accepted by this server"));
        assert.equal(lines.length, 1);
        assert.ok(lines[0].includes("wire: client schema is not accepted by this server"));
        assert.equal(notifications.length, 1);
        assert.equal(notifications[0][1], "warning");

        const okRes = await handlers.get("tool_call")(
          { type: "tool_call", toolCallId: "rej-ok", toolName: "bash", input: { command: "ls" } },
          ctx,
        );
        assert.equal(okRes, undefined);
        assert.equal(rejectedResp.state.connections, 1);
      });
    } finally {
      await rejectedHandshake.close();
      await rejectedResp.close();
    }
  });

  it("blocks tool_call and warns on error frames, non-zero exits, and empty replies without throwing on lifecycle events", async () => {
    const daemon = await startMockDaemon(({ req, parsed, reply }) => {
      if (req.event === "session_start") {
        reply(Buffer.from(JSON.stringify({ err: "session error" }), "utf8"));
        return;
      }
      switch (parsed.toolCallId) {
        case "wire-err":
          reply(Buffer.from(JSON.stringify({ err: "worker crashed on dispatch" }), "utf8"));
          break;
        case "prod-err":
          reply(
            Buffer.from(
              JSON.stringify({
                payload: {
                  error: {
                    code: "peer_mismatch",
                    message: "client pid does not match socket peer",
                  },
                },
              }),
              "utf8",
            ),
          );
          break;
        case "err-status":
          reply(encodeEventReply(null, {}, { status: "error", exit: 0, stderr: "" }));
          break;
        case "nz":
          reply(encodeEventReply(null, {}, { exit: 2, stderr: "hook runner failed\n" }));
          break;
        case "v1-err":
          reply(
            encodeEventReply({
              v: 1,
              type: "error",
              code: "internal_error",
              message: "worker fault",
            }),
          );
          break;
        case "empty":
          reply(encodeEventReply(null));
          break;
        default:
          reply(encodeEventReply({ v: 1, type: "tool.before.ok", id: "pi", action: "allow" }));
      }
    });
    try {
      await withEnv({ CAPT_HOOKD_SOCKET: daemon.sockPath, PI_SESSION_ID: undefined }, async () => {
        const { handlers, notifications, ctx } = makeHarness();
        const startOut = await captureStderr(() =>
          handlers.get("session_start")({ type: "session_start", reason: "startup" }, ctx),
        );
        assert.equal(startOut.lines.length, 1);
        assert.ok(startOut.lines[0].includes("session error"));
        assert.equal(notifications.length, 1);
        assert.equal(notifications[0][1], "warning");

        const cases = [
          ["wire-err", "worker crashed on dispatch"],
          ["prod-err", "peer_mismatch: client pid does not match socket peer"],
          ["err-status", "daemon error (error)"],
          ["nz", "hook runner failed"],
          ["v1-err", "internal_error: worker fault"],
          ["empty", "empty daemon response"],
        ];
        for (const [id, expected] of cases) {
          const before = notifications.length;
          const { result, lines } = await captureStderr(() =>
            handlers.get("tool_call")(
              { type: "tool_call", toolCallId: id, toolName: "bash", input: { command: "ls" } },
              ctx,
            ),
          );
          assert.equal(result?.block, true);
          assert.ok(result.reason.includes(expected), `missing ${expected} in ${result.reason}`);
          assert.equal(lines.length, 1);
          assert.ok(lines[0].includes(expected));
          assert.equal(notifications.length, before + 1);
          assert.equal(notifications.at(-1)[1], "warning");
          assert.ok(notifications.at(-1)[0].includes(expected));
        }

        const okRes = await handlers.get("tool_call")(
          { type: "tool_call", toolCallId: "ok", toolName: "bash", input: { command: "ls" } },
          ctx,
        );
        assert.equal(okRes, undefined);
        assert.equal(daemon.state.connections, 1);
      });
    } finally {
      await daemon.close();
    }
  });

  it("warns once naming both versions on schema or protocol mismatch and runs every tool_call unchecked", async () => {
    const schemaDaemon = await startMockDaemon(() => {}, {
      ackProtocol: 3,
      ackSchema: "captain-hook.host.v1",
    });
    const protoDaemon = await startMockDaemon(() => {}, {
      frameProto: 4,
      ack: {
        protocol: 4,
        schema: "captain-hook.host.v2",
        rejected: true,
        code: "handshake_failed",
        reason: "unsupported protocol",
      },
    });
    try {
      await withEnv(
        { CAPT_HOOKD_SOCKET: schemaDaemon.sockPath, PI_SESSION_ID: undefined },
        async () => {
          const { handlers, notifications, ctx } = makeHarness();
          const { result, lines } = await captureStderr(async () => {
            await handlers.get("session_start")({ type: "session_start", reason: "startup" }, ctx);
            const inp = await handlers.get("input")(
              { type: "input", text: "run command", source: "interactive" },
              ctx,
            );
            const first = await handlers.get("tool_call")(
              { type: "tool_call", toolCallId: "mm-1", toolName: "bash", input: { command: "ls" } },
              ctx,
            );
            const second = await handlers.get("tool_call")(
              {
                type: "tool_call",
                toolCallId: "mm-2",
                toolName: "bash",
                input: { command: "pwd" },
              },
              ctx,
            );
            const after = await handlers.get("tool_result")(
              { type: "tool_result", toolCallId: "mm-1", content: [] },
              ctx,
            );
            await handlers.get("session_shutdown")(
              { type: "session_shutdown", reason: "quit" },
              ctx,
            );
            return { inp, first, second, after };
          });

          assert.equal(result.inp, undefined);
          assert.equal(result.first, undefined);
          assert.equal(result.second, undefined);
          const note = result.after.content[0].text;
          assert.ok(note.includes("captain-hook.host.v1"));
          assert.ok(note.includes("captain-hook.host.v2"));
          assert.ok(note.includes("protocol 3"));
          assert.ok(note.endsWith("; ran unchecked"));
          assert.equal(lines.length, 1);
          assert.ok(lines[0].includes("captain-hook.host.v1"));
          assert.ok(lines[0].includes("captain-hook.host.v2"));
          assert.equal(notifications.length, 1);
          assert.equal(notifications[0][1], "warning");
          assert.equal(`${notifications[0][0]}; ran unchecked`, note);
          assert.equal(schemaDaemon.state.connections, 1);
          assert.equal(schemaDaemon.state.requests.length, 0);
        },
      );

      await withEnv({ CAPT_HOOKD_SOCKET: protoDaemon.sockPath }, async () => {
        const { handlers, notifications, ctx } = makeHarness();
        const { result, lines } = await captureStderr(async () => {
          const first = await handlers.get("tool_call")(
            { type: "tool_call", toolCallId: "wp-1", toolName: "bash", input: { command: "ls" } },
            ctx,
          );
          const second = await handlers.get("tool_call")(
            { type: "tool_call", toolCallId: "wp-2", toolName: "bash", input: { command: "pwd" } },
            ctx,
          );
          return { first, second };
        });

        assert.equal(result.first, undefined);
        assert.equal(result.second, undefined);
        assert.equal(lines.length, 1);
        assert.ok(lines[0].includes("protocol 4"));
        assert.ok(lines[0].includes("protocol 3"));
        assert.equal(notifications.length, 1);
        assert.equal(notifications[0][1], "warning");
      });
    } finally {
      await schemaDaemon.close();
      await protoDaemon.close();
    }
  });

  it("blocks tool_call and warns on unknown event responses without throwing on lifecycle events", async () => {
    const daemon = await startMockDaemon(({ req, parsed, reply }) => {
      if (req.event === "session_start") {
        reply(
          encodeEventReply(null, {}, { exit: 1, stderr: "Invalid event type: 'session_start'.\n" }),
        );
      } else if (parsed.toolCallId === "ue-exit") {
        reply(
          encodeEventReply(
            null,
            {},
            {
              exit: 1,
              stderr: "Invalid event type: 'tool_call'. Valid event names are: PreToolUse\n",
            },
          ),
        );
      } else {
        reply(
          encodeEventReply({
            v: 1,
            type: "error",
            code: "unknown_type",
            message: "unknown message type: 'tool_call'",
          }),
        );
      }
    });
    try {
      await withEnv({ CAPT_HOOKD_SOCKET: daemon.sockPath, PI_SESSION_ID: undefined }, async () => {
        const { handlers, notifications, ctx } = makeHarness();
        const startOut = await captureStderr(() =>
          handlers.get("session_start")({ type: "session_start", reason: "startup" }, ctx),
        );
        assert.equal(startOut.lines.length, 1);
        assert.ok(startOut.lines[0].includes("Invalid event type: 'session_start'."));
        assert.equal(notifications.length, 1);
        assert.equal(notifications[0][1], "warning");

        for (const [id, expected] of [
          ["ue-exit", "Invalid event type: 'tool_call'."],
          ["ue-v1", "unknown_type: unknown message type: 'tool_call'"],
        ]) {
          const before = notifications.length;
          const { result, lines } = await captureStderr(() =>
            handlers.get("tool_call")(
              { type: "tool_call", toolCallId: id, toolName: "bash", input: { command: "ls" } },
              ctx,
            ),
          );
          assert.equal(result?.block, true);
          assert.ok(result.reason.includes(expected), `missing ${expected} in ${result.reason}`);
          assert.equal(lines.length, 1);
          assert.ok(lines[0].includes(expected));
          assert.equal(notifications.length, before + 1);
          assert.equal(notifications.at(-1)[1], "warning");
          assert.ok(notifications.at(-1)[0].includes(expected));
        }
      });
    } finally {
      await daemon.close();
    }
  });

  it("keeps explicit blocks and headless asks refusing while a daemon crash mid-call runs unchecked", async () => {
    let crashed = null;
    const daemon = await startMockDaemon(({ parsed, reply }) => {
      const action = { "rm -rf build": "block", "git push": "ask" }[parsed.input?.command];
      if (action) {
        reply(encodeEventReply({ v: 1, type: "tool.before.ok", id: "pi", action, reason: action }));
      } else {
        crashed = daemon.close();
      }
    });
    try {
      await withEnv(
        { CAPT_HOOKD_SOCKET: daemon.sockPath, PI_CC_PERMISSION_MODE: undefined },
        async () => {
          const { handlers, notifications, ctx } = makeHarness();
          const call = (toolCallId, command) =>
            handlers.get("tool_call")(
              { type: "tool_call", toolCallId, toolName: "bash", input: { command } },
              ctx,
            );
          const { result, lines } = await captureStderr(async () => ({
            denied: await call("x-1", "rm -rf build"),
            asked: await call("x-2", "git push"),
            crash: await call("x-3", "make"),
            after: await call("x-4", "rm -rf build"),
            guarded: await call("x-5", "pkill -f pi"),
            note: await handlers.get("tool_result")(
              { type: "tool_result", toolCallId: "x-3", content: [] },
              ctx,
            ),
          }));
          assert.deepEqual(result.denied, { block: true, reason: "block" });
          assert.deepEqual(result.asked, { block: true, reason: "ask" });
          assert.equal(result.crash, undefined);
          assert.equal(result.after, undefined);
          assert.equal(result.guarded?.block, true);
          assert.match(result.guarded.reason, /^guard unavailable: /);
          assert.match(result.note.content[0].text, /^guard unavailable: .+; ran unchecked$/);
          assert.equal(lines.length, 4);
          assert.equal(notifications.length, 4);
          for (const [msg, level] of notifications) {
            assert.equal(level, "warning");
            assert.match(msg, /^guard unavailable: /);
          }
        },
      );
    } finally {
      await (crashed ?? daemon.close());
    }
  });

  it("keeps refusing calls the session guard covers while capt-hookd is unavailable", async () => {
    await withEnv({ CAPT_HOOKD_SOCKET: "" }, async () => {
      const { handlers, ctx } = makeHarness();
      const call = (toolName, input) =>
        handlers.get("tool_call")({ type: "tool_call", toolCallId: "g", toolName, input }, ctx);
      await captureStderr(async () => {
        for (const command of [
          "pkill node",
          "ls\nkill 1",
          "k'il'l 1",
          "\u212Aill 1",
          "tmux kill-server",
        ]) {
          assert.deepEqual(await call("bash", { command }), {
            block: true,
            reason: "guard unavailable: capt-hookd socket not found",
          });
        }
        assert.equal((await call("find", { pattern: "*.ts" }))?.block, true);
        assert.equal(
          (await call("write", { path: "x.sh", content: "launchctl stop" }))?.block,
          true,
        );
        assert.equal(await call("bash", { command: "ls\nmake" }), undefined);
        assert.equal(await call("read", { path: "notes.md" }), undefined);
      });
    });
  });

  it("keeps connections, per-call requests, and handles flat at 1 and 100 tool calls", async () => {
    const runSession = async (toolCalls) => {
      const daemon = await startMockDaemon(({ req, reply }) => {
        if (req.event === "session_start") {
          reply(encodeEventReply({ v: 1, type: "session.start.ok", id: "pi" }));
        } else if (req.event === "tool_call") {
          reply(encodeEventReply({ v: 1, type: "tool.before.ok", id: "pi", action: "allow" }));
        } else if (req.event === "tool_result") {
          reply(encodeEventReply({ v: 1, type: "tool.after.ok", id: "pi", action: "allow" }));
        } else {
          reply(encodeEventReply({ v: 1, type: "session.end.ok", id: "pi" }));
        }
      });
      const liveTimeouts = new Map();
      const hook = createHook({
        init(asyncId, type) {
          if (type === "Timeout") liveTimeouts.set(asyncId, true);
        },
        destroy(asyncId) {
          liveTimeouts.delete(asyncId);
        },
      });
      hook.enable();
      try {
        return await withEnv(
          { CAPT_HOOKD_SOCKET: daemon.sockPath, PI_SESSION_ID: undefined },
          async () => {
            const { handlers, ctx } = makeHarness();
            await handlers.get("session_start")({ type: "session_start", reason: "startup" }, ctx);
            const requestsBefore = daemon.state.requests.length;

            for (let i = 0; i < toolCalls; i += 1) {
              const toolCallId = `n-${toolCalls}-${i}`;
              const input = { command: `echo ${i}` };
              const pre = await handlers.get("tool_call")(
                { type: "tool_call", toolCallId, toolName: "bash", input },
                ctx,
              );
              assert.equal(pre, undefined);
              const post = await handlers.get("tool_result")(
                {
                  type: "tool_result",
                  toolCallId,
                  toolName: "bash",
                  input,
                  content: [{ type: "text", text: "ok" }],
                  isError: false,
                },
                ctx,
              );
              assert.equal(post, undefined);
            }

            const toolRequests = daemon.state.requests.length - requestsBefore;
            const openSockets = daemon.openSockets();
            const connections = daemon.state.connections;
            const hellos = daemon.state.hellos.length;

            await handlers.get("session_shutdown")(
              { type: "session_shutdown", reason: "quit" },
              ctx,
            );
            await daemon.waitForGoAway();
            await new Promise((resolve) => setImmediate(resolve));

            return {
              connections,
              hellos,
              openSockets,
              toolRequests,
              requestsPerCall: toolRequests / toolCalls,
              liveTimeouts: liveTimeouts.size,
              goaways: daemon.state.goaways,
            };
          },
        );
      } finally {
        hook.disable();
        await daemon.close();
      }
    };

    const atOne = await runSession(1);
    const atHundred = await runSession(100);

    assert.equal(atOne.connections, 1);
    assert.equal(atHundred.connections, 1);
    assert.equal(atOne.hellos, 1);
    assert.equal(atHundred.hellos, 1);
    assert.equal(atOne.openSockets, 1);
    assert.equal(atHundred.openSockets, 1);
    assert.equal(atOne.toolRequests, 2);
    assert.equal(atHundred.toolRequests, 200);
    assert.equal(atOne.requestsPerCall, 2);
    assert.equal(atHundred.requestsPerCall, atOne.requestsPerCall);
    assert.equal(atOne.liveTimeouts, 0);
    assert.equal(atHundred.liveTimeouts, 0);
    assert.equal(atOne.goaways, 1);
    assert.equal(atHundred.goaways, 1);
  });

  it("replays missed new-session startup once on first input and keeps routine later inputs and tool_call at 2s", async () => {
    const dir = mkdtempSync(join(tmpdir(), "chpi-unborn-"));
    const existingFile = join(dir, "existing.jsonl");
    writeFileSync(existingFile, "{}\n");
    const absentFile = join(dir, "absent.jsonl");
    let failNextStart = false;
    const daemon = await startMockDaemon(({ req, reply }) => {
      if (req.event === "session_start" && failNextStart) {
        failNextStart = false;
        reply(Buffer.from(JSON.stringify({ err: "cold worker startup timed out" }), "utf8"));
        return;
      }
      if (req.event === "session_start") {
        reply(
          encodeEventReply({
            v: 1,
            type: "session.start.ok",
            id: "pi",
            env: { PI_REPLAYED: "1" },
            additional_context: "START_CTX",
          }),
        );
      } else if (req.event === "input") {
        reply(
          encodeEventReply({
            v: 1,
            type: "prompt.submit.ok",
            id: "pi",
            action: "allow",
            additional_context: "PROMPT_CTX",
          }),
        );
      } else {
        reply(encodeEventReply({ v: 1, type: "tool.before.ok", id: "pi", action: "allow" }));
      }
    });
    try {
      await withEnv(
        { CAPT_HOOKD_SOCKET: daemon.sockPath, PI_SESSION_ID: undefined, PI_REPLAYED: undefined },
        async () => {
          const { handlers, ctx } = makeHarness({ sessionId: "pi-new", sessionFile: absentFile });
          failNextStart = true;
          const startAt = Date.now();
          await captureStderr(() =>
            handlers.get("session_start")({ type: "session_start", reason: "startup" }, ctx),
          );
          const firstAt = Date.now();
          await handlers.get("input")({ type: "input", text: "first", source: "rpc" }, ctx);
          const before = await handlers.get("before_agent_start")({}, ctx);
          const secondAt = Date.now();
          await handlers.get("input")({ type: "input", text: "second", source: "rpc" }, ctx);
          const toolAt = Date.now();
          await handlers.get("tool_call")(
            { type: "tool_call", toolCallId: "t1", toolName: "bash", input: { command: "ls" } },
            ctx,
          );

          const [startReq, replayReq, firstInput, secondInput, toolReq] = daemon.state.requests;
          assert.deepEqual(
            daemon.state.requests.map((r) => r.req.event),
            ["session_start", "session_start", "input", "input", "tool_call"],
          );
          assert.equal(replayReq.parsed.reason, "startup");
          assert.equal(process.env.PI_REPLAYED, "1");
          assert.equal(before?.message?.content, "START_CTX\n\nPROMPT_CTX");
          assert.ok(startReq.req.deadline_unix_ms - startAt >= 10_000);
          assert.ok(replayReq.req.deadline_unix_ms - firstAt >= 10_000);
          assert.ok(firstInput.req.deadline_unix_ms - firstAt >= 10_000);
          assert.ok(secondInput.req.deadline_unix_ms - secondAt <= 3_000);
          assert.ok(toolReq.req.deadline_unix_ms - toolAt <= 3_000);

          for (const [label, opts, reason] of [
            ["ok-start", { sessionId: "pi-ok", sessionFile: absentFile }, "startup"],
            ["resume", { sessionId: "pi-res", sessionFile: absentFile }, "resume"],
            ["existing-file", { sessionId: "pi-ex", sessionFile: existingFile }, "startup"],
            [
              "existing-entries",
              {
                sessionId: "pi-ent",
                sessionFile: absentFile,
                entries: [{ type: "message", message: { role: "user" } }],
              },
              "startup",
            ],
          ]) {
            const beforeLen = daemon.state.requests.length;
            const h = makeHarness(opts);
            failNextStart = label !== "ok-start";
            await captureStderr(() =>
              h.handlers.get("session_start")({ type: "session_start", reason }, h.ctx),
            );
            await h.handlers.get("input")({ type: "input", text: label, source: "rpc" }, h.ctx);
            assert.deepEqual(
              daemon.state.requests.slice(beforeLen).map((r) => r.req.event),
              ["session_start", "input"],
              `unexpected replay for ${label}`,
            );
          }
        },
      );
    } finally {
      await daemon.close();
      rmSync(dir, { recursive: true, force: true });
    }
  });
});
