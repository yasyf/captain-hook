import { existsSync, readdirSync } from "node:fs";
import { createConnection, type Socket } from "node:net";
import { userInfo } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import GUARD from "../internal/wireproto/guard.json" with { type: "json" };

const PROTO_V = 3;
const HOST_SCHEMA = "captain-hook.host.v2";
const MISMATCH_PREFIX = "capt-hook protocol mismatch";
const HDR_LEN = 32;
const TIMEOUT_MS = 2_000;
const LAUNCH_TIMEOUT_MS = 15_000;
class GuardUnavailable extends Error {}
const DRAIN = new GuardUnavailable("daemon draining");
const EDIT_TOOLS = new Set(["edit", "write", "multiedit", "notebookedit"]);
const TOOL_ACTIONS = new Set(["allow", "block", "ask", "rewrite"]);
const QUOTING_RE = new RegExp(GUARD.quoting, "g");
const HISTORY_RE = /^(message|compaction|branch_summary)$/;
const SCOPED_ENV_RE =
  /^((XDG_(CACHE|STATE)_HOME|CEREBRAS_API_KEY|AI_AGENT)$|(CAPT_HOOK|CAPTAIN_HOOK|HOOKS|PI)_)/;
const permissionMode = () => process.env.PI_CC_PERMISSION_MODE?.trim() || undefined;
const chErr = (msg: string) => new Error(`capt-hook error: ${msg}`);
const timeoutErr = (ms: number) => new GuardUnavailable(`capt-hookd timeout after ${ms}ms`);
const formatErr = (e: { code?: string; message?: string }) =>
  [e.code, e.message].filter(Boolean).join(": ") || "daemon error";
const unbornFile = (ctx: ExtensionContext, f = ctx.sessionManager.getSessionFile()) => {
  const seen = (ctx.sessionManager.getEntries?.() ?? []).some((e) => HISTORY_RE.test(e.type));
  return f && !existsSync(f) && !seen ? f : undefined;
};

type WireResp = {
  protocol?: number;
  schema?: string;
  rejected?: boolean;
  ack?: boolean;
  code?: string;
  reason?: string;
  err?: string;
  session?: string;
  payload?: { Body?: string; error?: { code?: string; message?: string } };
};
type EventReply = { status?: string; stdout?: string; stderr?: string; exit?: number };
type V1Reply = {
  type?: string;
  code?: string;
  message?: string;
  action?: string;
  reason?: string;
  updated_input?: Record<string, unknown>;
  transformed_prompt?: string;
  additional_context?: string;
  system_message?: string;
  env?: Record<string, string>;
};

function checkAckVersion(ack: WireResp, requirePresent: boolean): Error | null {
  const protoBad = ack.protocol !== undefined ? ack.protocol !== PROTO_V : requirePresent;
  const schemaBad = ack.schema !== undefined ? ack.schema !== HOST_SCHEMA : requirePresent;
  if (!protoBad && !schemaBad) return null;
  const got = `${ack.schema ?? "unknown"} (protocol ${ack.protocol ?? "unknown"})`;
  return new GuardUnavailable(
    `${MISMATCH_PREFIX}: daemon speaks ${got}, extension requires ${HOST_SCHEMA} (protocol ${PROTO_V})`,
  );
}

export function findSocketPath(): string | null {
  if (process.env.CAPT_HOOKD_SOCKET !== undefined) return process.env.CAPT_HOOKD_SOCKET || null;
  const dir = join(process.env.DAEMONKIT_HOME || userInfo().homedir, ".daemonkit", "a");
  try {
    const match = readdirSync(dir).find((name) => name.endsWith(".captain-hook.host.v1"));
    return match ? join(dir, match, "daemon.sock") : null;
  } catch {
    return null;
  }
}

export function scopedEnv(env: NodeJS.ProcessEnv = process.env): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(env))
    if (v !== undefined && SCOPED_ENV_RE.test(k)) out[k] = v;
  return { ...out, CAPT_HOOK_PROVIDER: "pi" };
}

export function encodePacket(
  kind: number,
  payload: Buffer | object,
  id = 0n,
  deadlineMs = 0n,
  op = "",
): Buffer {
  const body = Buffer.isBuffer(payload) ? payload : Buffer.from(JSON.stringify(payload));
  const opBuf = Buffer.from(op);
  const hdr = Buffer.alloc(4 + HDR_LEN);
  hdr.writeUInt32BE(HDR_LEN + opBuf.length + body.length, 0);
  hdr.write("DKS1", 4, "ascii");
  hdr.writeUInt16BE(PROTO_V, 8);
  hdr[10] = kind;
  hdr[11] = 1;
  hdr.writeBigUInt64BE(id, 12);
  hdr.writeBigUInt64BE(deadlineMs, 24);
  hdr.writeUInt16BE(opBuf.length, 32);
  return Buffer.concat([hdr, opBuf, body]);
}

export function decodeFrame(body: Buffer): { kind: number; id: bigint; payload: Buffer } {
  if (body.length < HDR_LEN || body.toString("ascii", 0, 4) !== "DKS1")
    throw chErr("invalid daemonkit frame");
  const proto = body.readUInt16BE(4);
  if (proto !== PROTO_V)
    throw new GuardUnavailable(
      `${MISMATCH_PREFIX}: daemon speaks protocol ${proto}, extension requires protocol ${PROTO_V}`,
    );
  const start = HDR_LEN + body.readUInt16BE(28) + body.readUInt16BE(30);
  if (start > body.length) throw chErr("truncated daemonkit frame");
  return { kind: body[6], id: body.readBigUInt64BE(8), payload: body.subarray(start) };
}

export default function captHookExtension(pi: ExtensionAPI): void {
  let sock: Socket | null = null;
  let connectP: Promise<Socket> | null = null;
  let mismatchErr: Error | null = null;
  let warnedMismatch: string | null = null;
  let nextId = 0n;
  let launch: { missed?: [string, string, unknown] } | null = null;
  const pending = new Map<bigint, [(r: WireResp) => void, (e: Error) => void]>();
  const pendingMessages: string[] = [];
  const toolNotes = new Map<string, string>();

  const reset = (err?: Error): void => {
    const prev = sock;
    const wasReady = !connectP;
    sock = connectP = mismatchErr = null;
    if (!err && wasReady) prev?.end(encodePacket(8, Buffer.alloc(0)));
    else prev?.destroy(err);
    for (const [, reject] of pending.values()) reject(err ?? new Error("daemon closed"));
    pending.clear();
  };

  const ensureConnected = (): Promise<Socket> => {
    if (mismatchErr && sock) return Promise.reject(mismatchErr);
    if (connectP) return connectP;
    if (sock) return Promise.resolve(sock);
    const sockPath = findSocketPath();
    if (!sockPath) return Promise.reject(new GuardUnavailable("capt-hookd socket not found"));
    return (connectP = new Promise<Socket>((resolve, reject) => {
      const s = createConnection(sockPath);
      sock = s;
      let session: Buffer | null = null;
      let buf = Buffer.alloc(0);
      const hs = setTimeout(() => fail(timeoutErr(TIMEOUT_MS)), TIMEOUT_MS).unref();
      const fail = (err: Error) => {
        clearTimeout(hs);
        if (sock === s) reset(err);
        reject(err);
      };
      s.once("connect", () => s.write(encodePacket(1, { protocol: PROTO_V, schema: HOST_SCHEMA })));
      s.on("data", (chunk: Buffer) => {
        buf = buf.length ? Buffer.concat([buf, chunk]) : chunk;
        try {
          if (!session && buf.subarray(0, 2).toString("ascii") === "DR") return fail(DRAIN);
          while (buf.length >= 4) {
            const len = buf.readUInt32BE(0);
            if (buf.length < 4 + len) break;
            const frame = decodeFrame(buf.subarray(4, 4 + len));
            buf = buf.subarray(4 + len);
            if (!session) {
              if (frame.kind !== 2) throw chErr("expected hello ack");
              const ack = JSON.parse(frame.payload.toString()) as WireResp;
              const mismatch = checkAckVersion(ack, false);
              if (ack.rejected || !ack.session)
                return fail(mismatch ?? chErr(ack.reason || ack.code || "handshake rejected"));
              const missing = mismatch ? null : checkAckVersion(ack, true);
              if (missing) return fail(missing);
              session = Buffer.from(ack.session, "base64");
              clearTimeout(hs);
              if (sock === s) {
                connectP = null;
                mismatchErr = mismatch;
                if (!mismatch) warnedMismatch = null;
              }
              if (mismatch || !pending.size) s.unref();
              if (mismatch) return reject(mismatch);
              resolve(s);
            } else if (frame.kind === 8) {
              return fail(new GuardUnavailable("daemon goaway"));
            } else if (frame.kind === 4) {
              const resp = JSON.parse(frame.payload.toString()) as WireResp;
              if (resp.ack && sock === s) s.write(encodePacket(10, session, frame.id));
              pending.get(frame.id)?.[0](resp);
            }
          }
        } catch (err) {
          fail(err instanceof Error ? err : new Error(String(err)));
        }
      });
      s.on("error", (err) => fail(new GuardUnavailable(err.message)));
      s.on("close", () => fail(new GuardUnavailable("daemon socket closed")));
    }));
  };

  const sendOnce = async (reqBuf: Buffer, deadlineMs: number): Promise<WireResp> => {
    const s = await ensureConnected();
    const id = ++nextId;
    try {
      const resp = await new Promise<WireResp>((resolve, reject) => {
        pending.set(id, [resolve, reject]);
        s.ref();
        s.write(encodePacket(3, reqBuf, id, BigInt(deadlineMs), "captain.event.v1"));
      });
      if (resp.rejected && resp.code === "runtime_draining") {
        if (sock === s) reset(DRAIN);
        throw DRAIN;
      }
      return resp;
    } finally {
      pending.delete(id);
      if (!pending.size && sock === s) s.unref();
    }
  };

  const dispatch = async (
    event: string,
    raw: unknown,
    ctx: ExtensionContext,
    timeoutMs = event === "session_start" ? LAUNCH_TIMEOUT_MS : TIMEOUT_MS,
  ) => {
    if (event !== "session_start") launch = null;
    const deadlineMs = Date.now() + timeoutMs;
    const reqBuf = Buffer.from(
      JSON.stringify({
        schema: 1,
        event,
        root: process.env.PI_PROJECT_DIR || ctx.cwd,
        cwd: ctx.cwd,
        env: { ...scopedEnv(), PI_CODING_AGENT_MODE: ctx.mode },
        payload_raw: JSON.stringify({
          ...(raw as Record<string, unknown>),
          session_id: ctx.sessionManager.getSessionId(),
          cwd: ctx.cwd,
          transcript_path: ctx.sessionManager.getSessionFile() || undefined,
          permission_mode: permissionMode(),
        }),
        client_pid: process.pid,
        client_ppid: process.ppid,
        deadline_unix_ms: deadlineMs,
      }),
    );
    const timer = setTimeout(() => reset(timeoutErr(timeoutMs)), timeoutMs).unref();
    try {
      const resp = await sendOnce(reqBuf, deadlineMs).catch((err) =>
        err === DRAIN ? sendOnce(reqBuf, deadlineMs) : Promise.reject(err),
      );
      const err = (resp.rejected && (resp.reason || resp.code || "rejected")) || resp.err;
      if (err || resp.payload?.error) throw chErr(err || formatErr(resp.payload?.error ?? {}));
      if (!resp.payload?.Body) throw chErr("empty daemon response");
      const body = JSON.parse(Buffer.from(resp.payload.Body, "base64").toString()) as EventReply;
      if ((body.status && body.status !== "ok") || body.exit)
        throw chErr(
          body.stderr?.trim() ||
            (body.exit ? `daemon exited with code ${body.exit}` : `daemon error (${body.status})`),
        );
      if (!body.stdout?.trim()) throw chErr("empty daemon response");
      const reply = JSON.parse(body.stdout) as V1Reply;
      if (!reply || typeof reply !== "object") throw chErr("invalid daemon reply");
      if (reply.type === "error") throw chErr(formatErr(reply));
      if (event === "tool_call" && !TOOL_ACTIONS.has(reply.action ?? ""))
        throw chErr(`unexpected reply action ${String(reply.action)}`);
      if (reply.system_message) ctx.ui.notify(reply.system_message, "info");
      if (event === "session_start" && reply.env) Object.assign(process.env, reply.env);
      if (reply.additional_context && event.startsWith("session_"))
        pendingMessages.push(reply.additional_context);
      return { reply };
    } catch (err) {
      const detail = err instanceof Error ? err.message : String(err);
      const mismatch = detail.startsWith(MISMATCH_PREFIX);
      const msg = detail.startsWith("capt-hook ")
        ? detail
        : `${err instanceof GuardUnavailable ? "guard unavailable" : "capt-hook error"}: ${detail}`;
      if (!mismatch || warnedMismatch !== msg) {
        if (mismatch) warnedMismatch = msg;
        process.stderr.write(`${msg}\n`);
        ctx.ui.notify(msg, "warning");
      }
      return { error: msg, outage: err instanceof GuardUnavailable };
    } finally {
      clearTimeout(timer);
    }
  };

  pi.on("session_start", async (event, ctx) => {
    toolNotes.clear();
    pendingMessages.length = 0;
    launch = {};
    const sid = ctx.sessionManager.getSessionId();
    process.env.PI_SESSION_ID = sid;
    const file = event.reason === "startup" ? unbornFile(ctx) : undefined;
    const { error } = await dispatch("session_start", event, ctx);
    if (error && file && launch) launch.missed = [sid, file, event];
  });

  pi.on("input", async (event, ctx) => {
    const cur = launch;
    launch = null;
    const m = cur?.missed;
    if (m && m[0] === ctx.sessionManager.getSessionId() && m[1] === unbornFile(ctx)) {
      if ((await dispatch("session_start", m[2], ctx)).outage) return;
    }
    const { reply } = await dispatch("input", event, ctx, cur ? LAUNCH_TIMEOUT_MS : TIMEOUT_MS);
    if (!reply) return;
    if (reply.action === "block") {
      ctx.ui.notify(reply.reason || "Blocked by capt-hook", "warning");
      return { action: "handled" as const };
    }
    if (reply.additional_context) pendingMessages.push(reply.additional_context);
    if (reply.action === "transform" && typeof reply.transformed_prompt === "string")
      return { action: "transform" as const, text: reply.transformed_prompt };
  });

  pi.on("before_agent_start", async () => {
    if (!pendingMessages.length) return;
    const content = pendingMessages.splice(0).join("\n\n");
    return { message: { customType: "capt-hook", content, display: false } };
  });

  pi.on("tool_call", async (event, ctx) => {
    const { reply, error, outage } = await dispatch("tool_call", event, ctx);
    const call = JSON.stringify([event.toolName, event.input]).replace(/\\[nrt]/g, " ");
    const text = Object.entries(GUARD.folds).reduce((s, [k, v]) => s.replaceAll(k, v), call);
    const guarded = new RegExp(GUARD.guarded, "i").test(text.replace(QUOTING_RE, ""));
    if (outage && !guarded) return void toolNotes.set(event.toolCallId, `${error}; ran unchecked`);
    if (error) return { block: true, reason: error };
    const reason = reply.reason || "Blocked by capt-hook";
    if (reply.action === "block") return { block: true, reason };
    if (reply.action === "ask") {
      const mode = permissionMode();
      const bypass =
        mode === "bypassPermissions" ||
        (mode === "acceptEdits" && EDIT_TOOLS.has(event.toolName.toLowerCase()));
      const canAsk = mode !== "dontAsk" && ctx.hasUI && ctx.mode !== "rpc";
      if (!bypass && (!canAsk || !(await ctx.ui.confirm("capt-hook", reason))))
        return { block: true, reason };
    }
    if (reply.action === "rewrite" && reply.updated_input) {
      const inp = event.input as Record<string, unknown>;
      for (const k of Object.keys(inp)) delete inp[k];
      Object.assign(inp, reply.updated_input);
    }
    if (reply.additional_context) toolNotes.set(event.toolCallId, reply.additional_context);
  });

  pi.on("tool_result", async (event, ctx) => {
    const pre = toolNotes.get(event.toolCallId);
    toolNotes.delete(event.toolCallId);
    const { reply } = await dispatch("tool_result", event, ctx);
    const blocked = reply?.action === "block";
    const notes = [
      pre,
      blocked ? reply.reason || "Blocked by capt-hook" : "",
      reply?.additional_context,
    ].filter(Boolean);
    if (!notes.length) return;
    const { structuredContent } = event;
    return {
      content: [...event.content, { type: "text" as const, text: notes.join("\n\n") }],
      ...(structuredContent !== undefined ? { structuredContent } : {}),
      ...(blocked ? { isError: true } : {}),
    };
  });

  pi.on("session_before_compact", async (event, ctx) => {
    const { signal: _, branchEntries: __, preparation: p, ...rest } = event;
    const preparation = p && { tokensBefore: p.tokensBefore, firstKeptEntryId: p.firstKeptEntryId };
    const { reply } = await dispatch("session_before_compact", { ...rest, preparation }, ctx);
    if (reply?.action === "cancel") {
      if (reply.reason) ctx.ui.notify(reply.reason, "warning");
      return { cancel: true };
    }
  });

  pi.on("session_shutdown", async (event, ctx) => {
    await dispatch("session_shutdown", event, ctx);
    reset();
  });
}
