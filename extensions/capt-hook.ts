import { readdirSync } from "node:fs";
import { createConnection, type Socket } from "node:net";
import { userInfo } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

const PROTO_V = 3;
const HDR_LEN = 32;
const TIMEOUT_MS = 2_000;
const DRAIN = new Error("daemon draining");
const SCOPED_ENV_RE =
  /^((XDG_(CACHE|STATE)_HOME|CEREBRAS_API_KEY|AI_AGENT)$|(CAPT_HOOK|CAPTAIN_HOOK|HOOKS|PI)_)/;

type WireResp = {
  rejected?: boolean;
  ack?: boolean;
  code?: string;
  reason?: string;
  err?: string;
  session?: string;
  payload?: { Body?: string };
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
  if (
    body.length < HDR_LEN ||
    body.toString("ascii", 0, 4) !== "DKS1" ||
    body.readUInt16BE(4) !== PROTO_V
  ) {
    throw new Error("invalid daemonkit frame");
  }
  const start = HDR_LEN + body.readUInt16BE(28) + body.readUInt16BE(30);
  if (start > body.length) throw new Error("truncated daemonkit frame");
  return { kind: body[6], id: body.readBigUInt64BE(8), payload: body.subarray(start) };
}

export default function captHookExtension(pi: ExtensionAPI): void {
  let sock: Socket | null = null;
  let connectP: Promise<Socket> | null = null;
  let nextId = 0n;
  const pending = new Map<bigint, [(r: WireResp) => void, (e: Error) => void]>();
  const pendingMessages: string[] = [];
  const toolNotes = new Map<string, string>();

  const reset = (err?: Error): void => {
    const prev = sock;
    sock = connectP = null;
    if (prev) {
      if (!err) prev.end(encodePacket(8, Buffer.alloc(0)));
      else prev.destroy();
    }
    for (const [, reject] of pending.values()) reject(err ?? new Error("daemon closed"));
    pending.clear();
  };

  const ensureConnected = (deadlineMs: number): Promise<Socket> => {
    if (sock) return Promise.resolve(sock);
    if (connectP) return connectP;
    const sockPath = findSocketPath();
    if (!sockPath) return Promise.reject(new Error("capt-hookd socket not found"));
    const p = new Promise<Socket>((resolve, reject) => {
      const s = createConnection(sockPath);
      let session: Buffer | null = null;
      let buf = Buffer.alloc(0);
      const fail = (err: Error) => {
        clearTimeout(hsTimer);
        if (sock === s) {
          reset(err);
        } else {
          if (connectP === p) connectP = null;
          s.destroy();
          reject(err);
        }
      };
      const hsTimer = setTimeout(
        () => fail(new Error(`handshake timeout after ${TIMEOUT_MS}ms`)),
        Math.max(1, deadlineMs - Date.now()),
      ).unref();
      s.once("connect", () =>
        s.write(encodePacket(1, { protocol: PROTO_V, schema: "captain-hook.host.v1" })),
      );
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
              if (frame.kind !== 2) throw new Error("expected hello ack");
              const ack = JSON.parse(frame.payload.toString()) as WireResp;
              if (ack.rejected || !ack.session) throw new Error(ack.reason || "handshake rejected");
              session = Buffer.from(ack.session, "base64");
              sock = s;
              connectP = null;
              clearTimeout(hsTimer);
              if (!pending.size) s.unref();
              resolve(s);
            } else if (frame.kind === 8) {
              return fail(new Error("daemon goaway"));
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
      s.on("error", fail);
      s.on("close", () => fail(new Error("daemon socket closed")));
    });
    return (connectP = p);
  };

  const sendOnce = async (reqBuf: Buffer, deadlineMs: number): Promise<WireResp> => {
    const s = await ensureConnected(deadlineMs);
    const left = deadlineMs - Date.now();
    if (left <= 0) throw new Error(`capt-hookd timeout after ${TIMEOUT_MS}ms`);
    const id = ++nextId;
    let timer: NodeJS.Timeout | undefined;
    try {
      const resp = await new Promise<WireResp>((resolve, reject) => {
        timer = setTimeout(() => {
          const err = new Error(`capt-hookd timeout after ${TIMEOUT_MS}ms`);
          if (sock === s) reset(err);
          else reject(err);
        }, left).unref();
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
      clearTimeout(timer);
      pending.delete(id);
      if (!pending.size && sock === s) s.unref();
    }
  };

  const notify = (ctx: ExtensionContext, msg: string, level: "info" | "warning") => {
    if (ctx.hasUI) ctx.ui.notify(msg, level);
  };

  const dispatch = async (
    event: string,
    raw: unknown,
    ctx: ExtensionContext,
  ): Promise<V1Reply | null> => {
    const file = ctx.sessionManager.getSessionFile();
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
        }),
        client_pid: process.pid,
        client_ppid: process.ppid,
        deadline_unix_ms: deadlineMs,
      }),
    );
    try {
      let resp: WireResp;
      try {
        resp = await sendOnce(reqBuf, deadlineMs);
      } catch (err) {
        if (err !== DRAIN) throw err;
        resp = await sendOnce(reqBuf, deadlineMs);
      }
      const errMsg = (resp.rejected && (resp.reason || resp.code || "rejected")) || resp.err;
      if (errMsg) throw new Error(errMsg);
      const body = resp.payload?.Body
        ? (JSON.parse(Buffer.from(resp.payload.Body, "base64").toString()) as { stdout?: string })
        : null;
      const reply = body?.stdout?.trim() ? (JSON.parse(body.stdout) as V1Reply) : null;
      if (reply?.system_message) notify(ctx, reply.system_message, "info");
      return reply;
    } catch (err) {
      const msg = `capt-hook unavailable: ${err instanceof Error ? err.message : String(err)}`;
      process.stderr.write(`${msg}\n`);
      notify(ctx, msg, "warning");
      return null;
    }
  };

  pi.on("session_start", async (event, ctx) => {
    toolNotes.clear();
    pendingMessages.length = 0;
    const reply = await dispatch("session_start", event, ctx);
    if (reply?.env) Object.assign(process.env, reply.env);
    if (reply?.additional_context) pendingMessages.push(reply.additional_context);
  });

  pi.on("input", async (event, ctx) => {
    const reply = await dispatch("input", event, ctx);
    if (!reply) return;
    if (reply.action === "block") {
      notify(ctx, reply.reason || "Blocked by capt-hook", "warning");
      return { action: "handled" as const };
    }
    if (reply.additional_context) pendingMessages.push(reply.additional_context);
    if (reply.action === "transform" && typeof reply.transformed_prompt === "string") {
      return {
        action: "transform" as const,
        text: reply.transformed_prompt,
        ...(event.images ? { images: event.images } : {}),
      };
    }
  });

  pi.on("before_agent_start", async () => {
    if (!pendingMessages.length) return;
    const content = pendingMessages.splice(0).join("\n\n");
    return { message: { customType: "capt-hook", content, display: false } };
  });

  pi.on("tool_call", async (event, ctx) => {
    const reply = await dispatch("tool_call", event, ctx);
    if (!reply) return;
    if (reply.action === "block") {
      return { block: true, reason: reply.reason || "Blocked by capt-hook" };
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
    const reply = await dispatch("tool_result", event, ctx);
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
    const reply = await dispatch("session_before_compact", { ...rest, preparation }, ctx);
    if (reply?.additional_context) pendingMessages.push(reply.additional_context);
    if (reply?.action === "cancel") {
      if (reply.reason) notify(ctx, reply.reason, "warning");
      return { cancel: true };
    }
  });

  pi.on("session_shutdown", async (event, ctx) => {
    await dispatch("session_shutdown", event, ctx);
    reset();
  });
}
