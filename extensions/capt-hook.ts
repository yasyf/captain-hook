import { readdirSync } from "node:fs";
import { createConnection, type Socket } from "node:net";
import { userInfo } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

const PROTO_V = 3;
const HOST_SCHEMA = "captain-hook.host.v2";
const HDR_LEN = 32;
const TIMEOUT_MS = 2_000;
const DRAIN = new Error("daemon draining");
const EDIT_TOOLS = new Set(["edit", "write", "multiedit", "notebookedit"]);
const SCOPED_ENV_RE =
  /^((XDG_(CACHE|STATE)_HOME|CEREBRAS_API_KEY|AI_AGENT)$|(CAPT_HOOK|CAPTAIN_HOOK|HOOKS|PI)_)/;
const permissionMode = () => process.env.PI_CC_PERMISSION_MODE?.trim() || undefined;

class DaemonError extends Error {
  mismatch: boolean;
  constructor(message: string, mismatch = false) {
    super(message);
    this.mismatch = mismatch;
  }
}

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
type EventReply = {
  status?: string;
  stdout?: string;
  stderr?: string;
  exit?: number;
};
type V1Reply = {
  action?: string;
  reason?: string;
  updated_input?: Record<string, unknown>;
  transformed_prompt?: string;
  additional_context?: string;
  system_message?: string;
  env?: Record<string, string>;
};
type DispatchResult = { reply: V1Reply | null; error?: string };

function parseJson<T>(text: string): T {
  try {
    return JSON.parse(text) as T;
  } catch (err) {
    throw new DaemonError(
      `invalid daemon JSON: ${err instanceof Error ? err.message : String(err)}`,
    );
  }
}

function checkAckVersion(ack: WireResp, requirePresent: boolean): DaemonError | null {
  const protoBad = ack.protocol !== undefined ? ack.protocol !== PROTO_V : requirePresent;
  const schemaBad = ack.schema !== undefined ? ack.schema !== HOST_SCHEMA : requirePresent;
  if (!protoBad && !schemaBad) return null;
  const got = `${ack.schema ?? "unknown"} (protocol ${ack.protocol ?? "unknown"})`;
  const want = `${HOST_SCHEMA} (protocol ${PROTO_V})`;
  return new DaemonError(
    `capt-hook protocol mismatch: daemon speaks ${got}, extension requires ${want}`,
    true,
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
  for (const [k, v] of Object.entries(env)) {
    if (v !== undefined && SCOPED_ENV_RE.test(k)) out[k] = v;
  }
  out.CAPT_HOOK_PROVIDER = "pi";
  return out;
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
  if (body.length < HDR_LEN || body.toString("ascii", 0, 4) !== "DKS1") {
    throw new DaemonError("invalid daemonkit frame");
  }
  const proto = body.readUInt16BE(4);
  if (proto !== PROTO_V) {
    throw new DaemonError(
      `capt-hook protocol mismatch: daemon speaks protocol ${proto}, extension requires protocol ${PROTO_V}`,
      true,
    );
  }
  const start = HDR_LEN + body.readUInt16BE(28) + body.readUInt16BE(30);
  if (start > body.length) throw new DaemonError("truncated daemonkit frame");
  return { kind: body[6], id: body.readBigUInt64BE(8), payload: body.subarray(start) };
}

export default function captHookExtension(pi: ExtensionAPI): void {
  let sock: Socket | null = null;
  let connectP: Promise<Socket> | null = null;
  let mismatchErr: DaemonError | null = null;
  let warnedMismatch: string | null = null;
  let nextId = 0n;
  const pending = new Map<bigint, [(r: WireResp) => void, (e: Error) => void]>();
  const pendingMessages: string[] = [];
  const toolNotes = new Map<string, string>();

  const reset = (err?: Error): void => {
    const prev = sock;
    const wasReady = !connectP;
    sock = connectP = mismatchErr = null;
    if (prev) {
      if (!err && wasReady) prev.end(encodePacket(8, Buffer.alloc(0)));
      else prev.destroy(err);
    }
    for (const [, reject] of pending.values()) reject(err ?? new Error("daemon closed"));
    pending.clear();
  };

  const ensureConnected = (): Promise<Socket> => {
    if (mismatchErr && sock) return Promise.reject(mismatchErr);
    if (connectP) return connectP;
    if (sock) return Promise.resolve(sock);
    const sockPath = findSocketPath();
    if (!sockPath) return Promise.reject(new Error("capt-hookd socket not found"));
    return (connectP = new Promise<Socket>((resolve, reject) => {
      const s = createConnection(sockPath);
      sock = s;
      let session: Buffer | null = null;
      let buf = Buffer.alloc(0);
      const fail = (err: Error) => {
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
              if (frame.kind !== 2) throw new DaemonError("expected hello ack");
              const ack = parseJson<WireResp>(frame.payload.toString());
              const mismatch = checkAckVersion(ack, false);
              if (mismatch) {
                if (ack.rejected || !ack.session) return fail(mismatch);
                session = Buffer.from(ack.session, "base64");
                if (sock === s) {
                  connectP = null;
                  mismatchErr = mismatch;
                  s.unref();
                }
                return reject(mismatch);
              }
              if (ack.rejected || !ack.session) {
                return fail(new DaemonError(ack.reason || ack.code || "handshake rejected"));
              }
              const missing = checkAckVersion(ack, true);
              if (missing) return fail(missing);
              session = Buffer.from(ack.session, "base64");
              if (sock === s) {
                connectP = null;
                mismatchErr = null;
                warnedMismatch = null;
              }
              if (!pending.size) s.unref();
              resolve(s);
            } else if (frame.kind === 8) {
              return fail(new Error("daemon goaway"));
            } else if (frame.kind === 4) {
              const resp = parseJson<WireResp>(frame.payload.toString());
              if (resp.ack && sock === s) s.write(encodePacket(10, session, frame.id));
              pending.get(frame.id)?.[0](resp);
            }
          }
        } catch (err) {
          fail(err instanceof Error ? err : new Error(String(err)));
        }
      });
      s.on("error", fail);
      s.on("close", () => fail(new Error("daemon socket closed")));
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
  ): Promise<DispatchResult> => {
    const file = ctx.sessionManager.getSessionFile();
    const mode = permissionMode();
    const deadlineMs = Date.now() + TIMEOUT_MS;
    const reqBuf = Buffer.from(
      JSON.stringify({
        schema: 1,
        event,
        root: process.env.PI_PROJECT_DIR || ctx.cwd,
        cwd: ctx.cwd,
        env: scopedEnv(),
        payload_raw: JSON.stringify({
          ...(raw as Record<string, unknown>),
          session_id: ctx.sessionManager.getSessionId(),
          cwd: ctx.cwd,
          ...(file ? { transcript_path: file } : {}),
          ...(mode ? { permission_mode: mode } : {}),
        }),
        client_pid: process.pid,
        client_ppid: process.ppid,
        deadline_unix_ms: deadlineMs,
      }),
    );
    const timer = setTimeout(
      () => reset(new Error(`capt-hookd timeout after ${TIMEOUT_MS}ms`)),
      TIMEOUT_MS,
    ).unref();
    try {
      const resp = await sendOnce(reqBuf, deadlineMs).catch((err) => {
        if (err !== DRAIN) throw err;
        return sendOnce(reqBuf, deadlineMs);
      });
      const errMsg = (resp.rejected && (resp.reason || resp.code || "rejected")) || resp.err;
      if (errMsg) throw new DaemonError(errMsg);
      const prodErr = resp.payload?.error;
      if (prodErr) {
        const detail =
          prodErr.code && prodErr.message
            ? `${prodErr.code}: ${prodErr.message}`
            : prodErr.message || prodErr.code || "daemon error";
        throw new DaemonError(detail);
      }
      if (!resp.payload?.Body) throw new DaemonError("empty daemon response");
      const body = parseJson<EventReply>(Buffer.from(resp.payload.Body, "base64").toString());
      if ((body.status && body.status !== "ok") || (body.exit !== undefined && body.exit !== 0)) {
        const detail =
          body.stderr?.trim() ||
          (body.exit ? `daemon exited with code ${body.exit}` : `daemon error (${body.status})`);
        throw new DaemonError(detail);
      }
      const reply = body.stdout?.trim() ? parseJson<V1Reply>(body.stdout) : null;
      if (reply?.system_message) ctx.ui.notify(reply.system_message, "info");
      return { reply };
    } catch (err) {
      if (err instanceof DaemonError) {
        const msg = err.mismatch ? err.message : `capt-hook error: ${err.message}`;
        if (!err.mismatch || warnedMismatch !== err.message) {
          if (err.mismatch) warnedMismatch = err.message;
          process.stderr.write(`${msg}\n`);
          ctx.ui.notify(msg, "warning");
        }
        return { reply: null, error: msg };
      }
      const msg = `capt-hook unavailable: ${err instanceof Error ? err.message : String(err)}`;
      process.stderr.write(`${msg}\n`);
      ctx.ui.notify(msg, "warning");
      return { reply: null };
    } finally {
      clearTimeout(timer);
    }
  };

  pi.on("session_start", async (event, ctx) => {
    toolNotes.clear();
    pendingMessages.length = 0;
    const { reply } = await dispatch("session_start", event, ctx);
    if (reply?.env) Object.assign(process.env, reply.env);
    if (reply?.additional_context) pendingMessages.push(reply.additional_context);
  });

  pi.on("input", async (event, ctx) => {
    const { reply } = await dispatch("input", event, ctx);
    if (!reply) return;
    if (reply.action === "block") {
      ctx.ui.notify(reply.reason || "Blocked by capt-hook", "warning");
      return { action: "handled" as const };
    }
    if (reply.additional_context) pendingMessages.push(reply.additional_context);
    if (reply.action === "transform" && typeof reply.transformed_prompt === "string") {
      return { action: "transform" as const, text: reply.transformed_prompt };
    }
  });

  pi.on("before_agent_start", async () => {
    if (!pendingMessages.length) return;
    const content = pendingMessages.splice(0).join("\n\n");
    return { message: { customType: "capt-hook", content, display: false } };
  });

  pi.on("tool_call", async (event, ctx) => {
    const { reply, error } = await dispatch("tool_call", event, ctx);
    if (error) return { block: true, reason: error };
    if (!reply) return;
    const reason = reply.reason || "Blocked by capt-hook";
    if (reply.action === "block") return { block: true, reason };
    if (reply.action === "ask") {
      const mode = permissionMode();
      const bypass =
        mode === "bypassPermissions" ||
        (mode === "acceptEdits" && EDIT_TOOLS.has(event.toolName.toLowerCase()));
      if (
        mode === "dontAsk" ||
        (!bypass && ctx.hasUI && ctx.mode !== "rpc" && !(await ctx.ui.confirm("capt-hook", reason)))
      ) {
        return { block: true, reason };
      }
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
    return {
      content: [...event.content, { type: "text" as const, text: notes.join("\n\n") }],
      ...(event.structuredContent !== undefined
        ? { structuredContent: event.structuredContent }
        : {}),
      ...(blocked ? { isError: true } : {}),
    };
  });

  pi.on("session_before_compact", async (event, ctx) => {
    const { signal: _, branchEntries: __, preparation: p, ...rest } = event;
    const preparation = p && { tokensBefore: p.tokensBefore, firstKeptEntryId: p.firstKeptEntryId };
    const { reply } = await dispatch("session_before_compact", { ...rest, preparation }, ctx);
    if (reply?.additional_context) pendingMessages.push(reply.additional_context);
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
