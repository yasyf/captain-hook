import assert from "node:assert/strict";
import { linkSync, mkdirSync, mkdtempSync, rmSync } from "node:fs";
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
    ...(overrides.mode !== undefined ? { mode: overrides.mode } : {}),
    sessionManager: {
      getSessionId: () => overrides.sessionId ?? "pi-sess-1",
      getSessionFile: () => overrides.sessionFile ?? "/sessions/pi-sess-1.jsonl",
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

  it("fails open and warns on stderr and UI at session_start and each failed reconnect", async () => {
    await withEnv({ CAPT_HOOKD_SOCKET: "" }, async () => {
      const { handlers, notifications, ctx } = makeHarness();
      const { lines } = await captureStderr(async () => {
        await handlers.get("session_start")({ type: "session_start", reason: "startup" }, ctx);
        const first = await handlers.get("tool_call")(
          { type: "tool_call", toolCallId: "t1", toolName: "bash", input: { command: "ls" } },
          ctx,
        );
        const second = await handlers.get("tool_call")(
          { type: "tool_call", toolCallId: "t2", toolName: "bash", input: { command: "pwd" } },
          ctx,
        );
        assert.equal(first, undefined);
        assert.equal(second, undefined);
      });
      assert.equal(lines.length, 3);
      for (const line of lines) assert.match(line, /^capt-hook unavailable: .+\n$/);
      assert.equal(notifications.length, 3);
      for (const [msg, level] of notifications) {
        assert.equal(level, "warning");
        assert.match(msg, /^capt-hook unavailable:/);
      }
    });
  });

  it("bounds hung handshake and hung event replies to 2s, warns, and reconnects cleanly", async () => {
    const hungHandshake = await startMockDaemon(() => {}, { hangHandshake: true });
    try {
      await withEnv({ CAPT_HOOKD_SOCKET: hungHandshake.sockPath }, async () => {
        const { handlers, notifications, ctx } = makeHarness();
        const started = Date.now();
        const { lines } = await captureStderr(() =>
          handlers.get("session_start")({ type: "session_start", reason: "startup" }, ctx),
        );
        const elapsed = Date.now() - started;
        assert.ok(elapsed >= 1_800 && elapsed < 4_000, `handshake bound missed: ${elapsed}ms`);
        assert.equal(lines.length, 1);
        assert.match(lines[0], /capt-hook unavailable: capt-hookd timeout after 2000ms/);
        assert.equal(notifications.length, 1);
        assert.equal(notifications[0][1], "warning");
      });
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
        assert.match(lines[0], /capt-hook unavailable: capt-hookd timeout after 2000ms/);
        assert.equal(notifications.length, 1);
        assert.equal(notifications[0][1], "warning");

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
      await withEnv({ CAPT_HOOKD_SOCKET: daemon.sockPath }, async () => {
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

  it("allows headless ask decisions when PI_CC_PERMISSION_MODE is unset", async () => {
    const daemon = await startMockDaemon(({ req, reply }) => {
      if (req.event === "tool_call") {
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
      } else {
        reply(encodeEventReply({ v: 1, type: "tool.after.ok", id: "pi", action: "allow" }));
      }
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
            assert.equal(res, undefined);
            assert.deepEqual(confirms, []);
            const post = await handlers.get("tool_result")(
              {
                type: "tool_result",
                toolCallId: "ask-hl",
                toolName: "bash",
                input: { command: "ls" },
                content: [{ type: "text", text: "ok" }],
                isError: false,
              },
              ctx,
            );
            assert.deepEqual(post, {
              content: [
                { type: "text", text: "ok" },
                { type: "text", text: "ask-note" },
              ],
            });
          }
          assert.equal("permission_mode" in daemon.state.requests[0].parsed, false);
        },
      );
    } finally {
      await daemon.close();
    }
  });

  it("confirms ask decisions through ctx.ui.confirm when UI is present and mode is unset", async () => {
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
    try {
      await withEnv(
        { CAPT_HOOKD_SOCKET: daemon.sockPath, PI_CC_PERMISSION_MODE: "bypassPermissions" },
        async () => {
          const { handlers, confirms, ctx } = makeHarness({
            hasUI: true,
            mode: "tui",
            confirm: () => false,
          });
          const askRes = await handlers.get("tool_call")(
            { type: "tool_call", toolCallId: "m1", toolName: "bash", input: { command: "ls" } },
            ctx,
          );
          assert.equal(askRes, undefined);
          assert.deepEqual(confirms, []);
          assert.equal(daemon.state.requests[0].parsed.permission_mode, "bypassPermissions");
          assert.equal(daemon.state.requests[0].req.env.PI_CC_PERMISSION_MODE, "bypassPermissions");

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
        },
      );

      await withEnv(
        { CAPT_HOOKD_SOCKET: daemon.sockPath, PI_CC_PERMISSION_MODE: "dontAsk" },
        async () => {
          for (const opts of [
            { hasUI: false },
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
          const ui = makeHarness({ hasUI: true, mode: "tui", confirm: () => false });
          for (const toolName of ["edit", "write", "MultiEdit", "NotebookEdit"]) {
            const res = await ui.handlers.get("tool_call")(
              {
                type: "tool_call",
                toolCallId: `ae-${toolName}`,
                toolName,
                input: { path: "a.py" },
              },
              ui.ctx,
            );
            assert.equal(res, undefined);
          }
          assert.deepEqual(ui.confirms, []);

          const bashUi = await ui.handlers.get("tool_call")(
            {
              type: "tool_call",
              toolCallId: "ae-bash",
              toolName: "bash",
              input: { command: "ls" },
            },
            ui.ctx,
          );
          assert.deepEqual(bashUi, { block: true, reason: "confirm action" });
          assert.deepEqual(ui.confirms, [["capt-hook", "confirm action"]]);

          const headless = makeHarness({ hasUI: false });
          const bashHl = await headless.handlers.get("tool_call")(
            {
              type: "tool_call",
              toolCallId: "ae-bash-hl",
              toolName: "bash",
              input: { command: "ls" },
            },
            headless.ctx,
          );
          assert.equal(bashHl, undefined);
          assert.deepEqual(headless.confirms, []);
        },
      );

      await withEnv(
        { CAPT_HOOKD_SOCKET: daemon.sockPath, PI_CC_PERMISSION_MODE: "plan" },
        async () => {
          const { handlers, ctx } = makeHarness({ hasUI: false });
          const res = await handlers.get("tool_call")(
            { type: "tool_call", toolCallId: "m-plan", toolName: "bash", input: { command: "ls" } },
            ctx,
          );
          assert.equal(res, undefined);
          assert.equal(daemon.state.requests.at(-1).parsed.permission_mode, "plan");
        },
      );
    } finally {
      await daemon.close();
    }
  });

  it("fails open with stderr and UI warnings on connection refused and missing socket path", async () => {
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
          assert.match(lines[0], /^capt-hook unavailable: /);
          assert.match(lines[0], codeRe);
          assert.equal(notifications.length, 1);
          assert.equal(notifications[0][1], "warning");
          assert.match(notifications[0][0], /^capt-hook unavailable: /);
        });
      }
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("blocks tool_call with daemon error text and warns on non-zero exit, error status, wire error, rejection, and product error", async () => {
    const daemon = await startMockDaemon(({ parsed, reply }) => {
      switch (parsed.toolCallId) {
        case "nz":
          reply(
            encodeEventReply(null, {}, { exit: 1, stderr: "Invalid event type: 'tool_call'.\n" }),
          );
          break;
        case "err-status":
          reply(encodeEventReply(null, {}, { status: "error", exit: 0, stderr: "" }));
          break;
        case "wire-err":
          reply(Buffer.from(JSON.stringify({ err: "worker crashed on dispatch" }), "utf8"));
          break;
        case "wire-rej":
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
        default:
          reply(encodeEventReply({ v: 1, type: "tool.before.ok", id: "pi", action: "allow" }));
      }
    });
    const rejectedHandshake = await startMockDaemon(() => {}, {
      ack: {
        protocol: 3,
        schema: "captain-hook.host.v2",
        rejected: true,
        code: "session_capacity",
        reason: "session slots full",
      },
    });
    try {
      await withEnv({ CAPT_HOOKD_SOCKET: daemon.sockPath }, async () => {
        const { handlers, notifications, ctx } = makeHarness();
        const cases = [
          ["nz", "Invalid event type: 'tool_call'."],
          ["err-status", "daemon error (error)"],
          ["wire-err", "worker crashed on dispatch"],
          ["wire-rej", "wire: client schema is not accepted by this server"],
          ["prod-err", "peer_mismatch: client pid does not match socket peer"],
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

      await withEnv({ CAPT_HOOKD_SOCKET: rejectedHandshake.sockPath }, async () => {
        const { handlers, notifications, ctx } = makeHarness();
        const { result, lines } = await captureStderr(() =>
          handlers.get("tool_call")(
            { type: "tool_call", toolCallId: "hs-rej", toolName: "bash", input: { command: "ls" } },
            ctx,
          ),
        );
        assert.equal(result?.block, true);
        assert.ok(result.reason.includes("session slots full"));
        assert.equal(lines.length, 1);
        assert.ok(lines[0].includes("session slots full"));
        assert.equal(notifications.length, 1);
        assert.equal(notifications[0][1], "warning");
      });
    } finally {
      await daemon.close();
      await rejectedHandshake.close();
    }
  });

  it("warns once naming both versions on schema mismatch and blocks every guarded tool_call", async () => {
    const daemon = await startMockDaemon(() => {}, {
      ackProtocol: 3,
      ackSchema: "captain-hook.host.v1",
    });
    try {
      await withEnv({ CAPT_HOOKD_SOCKET: daemon.sockPath }, async () => {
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
            { type: "tool_call", toolCallId: "mm-2", toolName: "bash", input: { command: "pwd" } },
            ctx,
          );
          await handlers.get("session_shutdown")({ type: "session_shutdown", reason: "quit" }, ctx);
          return { inp, first, second };
        });

        assert.equal(result.inp, undefined);
        for (const blocked of [result.first, result.second]) {
          assert.equal(blocked?.block, true);
          assert.ok(blocked.reason.includes("captain-hook.host.v1"));
          assert.ok(blocked.reason.includes("captain-hook.host.v2"));
          assert.ok(blocked.reason.includes("protocol 3"));
        }
        assert.equal(lines.length, 1);
        assert.ok(lines[0].includes("captain-hook.host.v1"));
        assert.ok(lines[0].includes("captain-hook.host.v2"));
        assert.equal(notifications.length, 1);
        assert.equal(notifications[0][1], "warning");
        assert.equal(notifications[0][0], result.first.reason);
        assert.equal(daemon.state.connections, 1);
        assert.equal(daemon.state.requests.length, 0);
      });
    } finally {
      await daemon.close();
    }
  });

  it("warns once naming both versions on wire protocol mismatch and blocks every guarded tool_call", async () => {
    const daemon = await startMockDaemon(() => {}, {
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
      await withEnv({ CAPT_HOOKD_SOCKET: daemon.sockPath }, async () => {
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

        for (const blocked of [result.first, result.second]) {
          assert.equal(blocked?.block, true);
          assert.ok(blocked.reason.includes("protocol 4"));
          assert.ok(blocked.reason.includes("protocol 3"));
        }
        assert.equal(lines.length, 1);
        assert.ok(lines[0].includes("protocol 4"));
        assert.ok(lines[0].includes("protocol 3"));
        assert.equal(notifications.length, 1);
        assert.equal(notifications[0][1], "warning");
      });
    } finally {
      await daemon.close();
    }
  });
});
