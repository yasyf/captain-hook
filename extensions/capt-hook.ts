import { readdirSync } from "node:fs";
import { createConnection } from "node:net";
import type { Socket } from "node:net";
import { userInfo } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

const PROTO_V = 3;
const HDR_LEN = 32;
const SCOPED_KEYS = new Set(["XDG_CACHE_HOME", "XDG_STATE_HOME", "CEREBRAS_API_KEY", "AI_AGENT", "CLAUDECODE"]);
const SCOPED_PREFIXES = ["CAPT_HOOK_", "CAPTAIN_HOOK_", "HOOKS_", "CLAUDE_", "FACTORY_", "ORCA_", "CURSOR_", "PI_"];
const TIMEOUTS: Record<string, number> = {
  session_start: 10_000, input: 15_000, tool_call: 30_000, tool_result: 10_000, session_before_compact: 30_000, session_shutdown: 2_000,
};

type WireResp = {
  rejected?: boolean; ack?: boolean; code?: string; reason?: string; err?: string;
  payload?: { Body?: string; error?: { code?: string; message?: string } };
};
type V1Reply = {
  action?: string; reason?: string; terminate?: boolean; updated_input?: Record<string, unknown>;
  transformed_prompt?: string; additional_context?: string; system_message?: string; env?: Record<string, string>;
};
type Pending = { resolve: (r: WireResp) => void; reject: (e: Error) => void; timer: ReturnType<typeof setTimeout> };

const drainErr = () => Object.assign(new Error("daemon draining"), { code: "DRAIN" });

export function findSocketPath(): string | null {
  if (process.env.CAPT_HOOKD_SOCKET !== undefined) return process.env.CAPT_HOOKD_SOCKET || null;
  const dir = join(process.env.DAEMONKIT_HOME || userInfo().homedir, ".daemonkit", "a");
  try {
    const match = readdirSync(dir).find((name) => name.endsWith(".captain-hook.host.v1"));
    return match ? join(dir, match, "daemon.sock") : null;
  } catch { return null; }
}

export function scopedEnv(env: NodeJS.ProcessEnv = process.env): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(env)) {
    if (v !== undefined && (SCOPED_KEYS.has(k) || SCOPED_PREFIXES.some((p) => k.startsWith(p)))) out[k] = v;
  }
  out.CAPT_HOOK_PROVIDER = "pi";
  return out;
}

export function encodePacket(kind: number, flags: number, id: bigint, deadlineMs: bigint, op: string, payload: Buffer): Buffer {
  const opBuf = Buffer.from(op, "utf8"), bodyLen = HDR_LEN + opBuf.length + payload.length, pkt = Buffer.allocUnsafe(4 + bodyLen);
  pkt.writeUInt32BE(bodyLen, 0); pkt.write("DKS1", 4, "ascii"); pkt.writeUInt16BE(PROTO_V, 8);
  pkt[10] = kind; pkt[11] = flags;
  pkt.writeBigUInt64BE(id, 12); pkt.writeUInt32BE(0, 20); pkt.writeBigUInt64BE(deadlineMs, 24);
  pkt.writeUInt16BE(opBuf.length, 32); pkt.writeUInt16BE(0, 34);
  opBuf.copy(pkt, 36); payload.copy(pkt, 36 + opBuf.length);
  return pkt;
}

export function decodeFrame(body: Buffer): { kind: number; id: bigint; payload: Buffer } {
  if (body.length < HDR_LEN || body.toString("ascii", 0, 4) !== "DKS1" || body.readUInt16BE(4) !== PROTO_V) throw new Error("invalid daemonkit frame");
  const start = HDR_LEN + body.readUInt16BE(28) + body.readUInt16BE(30);
  if (start > body.length) throw new Error("truncated daemonkit frame");
  return { kind: body[6], id: body.readBigUInt64BE(8), payload: body.subarray(start) };
}

export class DaemonClient {
  private sock: Socket | null = null;
  private ready = false;
  private session: Buffer = Buffer.alloc(0);
  private connectP: Promise<void> | null = null;
  private nextId = 0n;
  private pending = new Map<bigint, Pending>();

  private clear(): [Socket | null, boolean] {
    const out: [Socket | null, boolean] = [this.sock, this.ready];
    this.sock = this.connectP = null;
    this.ready = false;
    this.session = Buffer.alloc(0);
    return out;
  }

  private reset(err: Error): void {
    this.clear()[0]?.destroy();
    for (const entry of this.pending.values()) { clearTimeout(entry.timer); entry.reject(err); }
    this.pending.clear();
  }

  private ensureConnected(): Promise<void> {
    if (this.sock && this.ready) return Promise.resolve();
    if (this.connectP) return this.connectP;
    const sockPath = findSocketPath();
    if (!sockPath) return Promise.reject(new Error("capt-hookd socket not found"));
    this.connectP = new Promise<void>((resolve, reject) => {
      const sock = createConnection(sockPath);
      this.sock = sock;
      let buf = Buffer.alloc(0);
      const fail = (err: Error) => { clearTimeout(hsTimer); reject(err); if (this.sock === sock) this.reset(err); };
      const hsTimer = setTimeout(() => fail(new Error("handshake timeout")), 5_000).unref();
      sock.once("connect", () =>
        sock.write(encodePacket(1, 1, 0n, 0n, "", Buffer.from(JSON.stringify({ protocol: PROTO_V, schema: "captain-hook.host.v1" })))),
      );
      sock.on("data", (chunk: Buffer) => {
        buf = buf.length ? Buffer.concat([buf, chunk]) : chunk;
        try {
          if (!this.ready && buf.length >= 2 && buf[0] === 0x44 && buf[1] === 0x52) return fail(drainErr());
          while (buf.length >= 4) {
            const len = buf.readUInt32BE(0);
            if (buf.length < 4 + len) break;
            const frame = decodeFrame(buf.subarray(4, 4 + len));
            buf = buf.subarray(4 + len);
            if (!this.ready) {
              if (frame.kind !== 2) throw new Error("expected hello ack");
              const ack = JSON.parse(frame.payload.toString("utf8")) as { rejected?: boolean; reason?: string; session?: string };
              if (ack.rejected || !ack.session) throw new Error(ack.reason || "handshake rejected");
              this.session = Buffer.from(ack.session, "base64");
              this.ready = true;
              clearTimeout(hsTimer);
              if (this.pending.size === 0) sock.unref();
              resolve();
            } else if (frame.kind === 8) {
              return fail(new Error("daemon goaway"));
            } else if (frame.kind === 4) {
              const resp = JSON.parse(frame.payload.toString("utf8")) as WireResp;
              if (resp.ack && this.sock === sock) sock.write(encodePacket(10, 1, frame.id, 0n, "", this.session));
              const entry = this.pending.get(frame.id);
              if (entry) { clearTimeout(entry.timer); this.pending.delete(frame.id); if (!this.pending.size) sock.unref(); entry.resolve(resp); }
            }
          }
        } catch (err) { fail(err instanceof Error ? err : new Error(String(err))); }
      });
      sock.on("error", fail);
      sock.on("close", () => fail(new Error("daemon socket closed")));
    });
    return this.connectP;
  }

  private async sendOnce(event: string, payload: Record<string, unknown>, cwd: string, timeoutMs: number): Promise<WireResp> {
    await this.ensureConnected();
    const sock = this.sock;
    if (!sock || !this.ready) throw new Error("daemon disconnected");
    const id = ++this.nextId, deadlineMs = Date.now() + timeoutMs;
    const req = {
      schema: 1, event, root: process.env.PI_PROJECT_DIR || cwd, cwd, env: scopedEnv(),
      payload_raw: JSON.stringify(payload), client_pid: process.pid, client_ppid: process.ppid, deadline_unix_ms: deadlineMs,
    };
    return await new Promise<WireResp>((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        if (!this.pending.size && this.sock === sock) sock.unref();
        reject(new Error(`capt-hookd timeout after ${timeoutMs}ms`));
      }, timeoutMs).unref();
      this.pending.set(id, { resolve, reject, timer });
      sock.ref();
      sock.write(encodePacket(3, 1, id, BigInt(deadlineMs), "captain.event.v1", Buffer.from(JSON.stringify(req))));
    });
  }

  async event(event: string, payload: Record<string, unknown>, cwd: string, timeoutMs: number): Promise<V1Reply | null> {
    let resp: WireResp;
    try {
      resp = await this.sendOnce(event, payload, cwd, timeoutMs);
      if (resp.rejected && resp.code === "runtime_draining") { this.reset(drainErr()); resp = await this.sendOnce(event, payload, cwd, timeoutMs); }
    } catch (err) {
      if ((err as { code?: string }).code !== "DRAIN") throw err;
      resp = await this.sendOnce(event, payload, cwd, timeoutMs);
    }
    if (resp.rejected) throw new Error(resp.reason || resp.code || "request rejected");
    if (resp.err) throw new Error(resp.err);
    if (resp.payload?.error) throw new Error(resp.payload.error.message || resp.payload.error.code || "hookd error");
    if (!resp.payload?.Body) return null;
    const reply = JSON.parse(Buffer.from(resp.payload.Body, "base64").toString("utf8")) as { stdout?: string };
    return reply.stdout?.trim() ? (JSON.parse(reply.stdout) as V1Reply) : null;
  }

  close(): void {
    const [s, wasReady] = this.clear();
    if (s) wasReady ? s.end(encodePacket(8, 1, 0n, 0n, "", Buffer.alloc(0))) : s.destroy();
  }
}

export default function captHookExtension(pi: ExtensionAPI): void {
  const client = new DaemonClient(), pendingMessages: string[] = [], toolNotes = new Map<string, string>();
  let warned = false;
  const notify = (ctx: ExtensionContext, msg: string, level: "info" | "warning") => { if (ctx.hasUI) ctx.ui.notify(msg, level); };
  const dispatch = async (name: string, raw: unknown, ctx: ExtensionContext): Promise<V1Reply | null> => {
    const file = ctx.sessionManager.getSessionFile();
    const payload = { ...(raw as Record<string, unknown>), session_id: ctx.sessionManager.getSessionId(), cwd: ctx.cwd, ...(file ? { transcript_path: file } : {}) };
    try {
      const reply = await client.event(name, payload, ctx.cwd, TIMEOUTS[name] ?? 30_000);
      warned = false;
      if (reply?.system_message) notify(ctx, reply.system_message, "info");
      return reply;
    } catch (err) {
      if (!warned && ctx.hasUI) { warned = true; ctx.ui.notify(`capt-hook unavailable: ${err instanceof Error ? err.message : String(err)}`, "warning"); }
      return null;
    }
  };
  pi.on("session_start", async (event, ctx) => {
    toolNotes.clear(); pendingMessages.length = 0;
    const reply = await dispatch("session_start", event, ctx);
    if (reply?.env) Object.assign(process.env, reply.env);
    if (reply?.additional_context) pendingMessages.push(reply.additional_context);
  });
  pi.on("input", async (event, ctx) => {
    const reply = await dispatch("input", event, ctx);
    if (!reply) return;
    if (reply.action === "block") { notify(ctx, reply.reason || "Blocked by capt-hook", "warning"); return { action: "handled" as const }; }
    if (reply.additional_context) pendingMessages.push(reply.additional_context);
    if (reply.action === "transform" && typeof reply.transformed_prompt === "string") {
      return { action: "transform" as const, text: reply.transformed_prompt, ...(event.images ? { images: event.images } : {}) };
    }
  });
  pi.on("before_agent_start", async () =>
    pendingMessages.length ? { message: { customType: "capt-hook", content: pendingMessages.splice(0).join("\n\n"), display: false } } : undefined,
  );
  pi.on("tool_call", async (event, ctx) => {
    const reply = await dispatch("tool_call", event, ctx);
    if (!reply) return;
    if (reply.action === "block") return { block: true, reason: reply.reason || "Blocked by capt-hook", ...(reply.terminate ? { terminate: true } : {}) };
    if (reply.action === "rewrite" && reply.updated_input) {
      const inp = event.input as Record<string, unknown>;
      for (const k of Object.keys(inp)) delete inp[k];
      Object.assign(inp, reply.updated_input);
    }
    if (reply.additional_context) toolNotes.set(event.toolCallId, reply.additional_context);
  });
  pi.on("tool_result", async (event, ctx) => {
    const preNote = toolNotes.get(event.toolCallId); toolNotes.delete(event.toolCallId);
    const reply = await dispatch("tool_result", event, ctx);
    const parts = [preNote, reply?.action === "block" ? reply.reason || "Blocked by capt-hook" : undefined, reply?.additional_context].filter((s): s is string => Boolean(s));
    if (!parts.length && reply?.action !== "block") return;
    return {
      content: [...event.content, ...(parts.length ? [{ type: "text" as const, text: parts.join("\n\n") }] : [])],
      ...(event.structuredContent !== undefined ? { structuredContent: event.structuredContent } : {}),
      ...(reply?.action === "block" ? { isError: true } : {}),
    };
  });
  pi.on("session_before_compact", async (event, ctx) => {
    const reply = await dispatch("session_before_compact", {
      type: event.type, reason: event.reason, customInstructions: event.customInstructions, willRetry: event.willRetry,
      preparation: { tokensBefore: event.preparation?.tokensBefore, firstKeptEntryId: event.preparation?.firstKeptEntryId },
    }, ctx);
    if (reply?.additional_context) pendingMessages.push(reply.additional_context);
    if (reply?.action === "cancel") { if (reply.reason) notify(ctx, reply.reason, "warning"); return { cancel: true }; }
  });
  pi.on("session_shutdown", async (event, ctx) => { await dispatch("session_shutdown", event, ctx); client.close(); });
}
