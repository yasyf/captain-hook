import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { appendFileSync, existsSync } from "node:fs";
import { createConnection, type Socket } from "node:net";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import {
	MAX_CONTROL_FRAME_BYTES,
	NdjsonDecoder,
	applyToolAfterResponse,
	applyToolBeforeResponse,
	buildHelloRequest,
	buildV1EventRequest,
	defaultTimeoutMs,
	encodeNdjsonFrame,
	validateHelloOk,
	verifyMandatoryGuard,
	type V1BaseEventResponse,
	type V1CompactBeforeOk,
	type V1ErrorResponse,
	type V1PromptSubmitOk,
	type V1SessionStartOk,
	type V1ToolAfterOk,
	type V1ToolBeforeOk,
	type V1TurnStopOk,
} from "./protocol-v1.ts";

interface PendingCall {
	resolve: (frame: Record<string, unknown>) => void;
	reject: (err: Error) => void;
	timer: ReturnType<typeof setTimeout>;
}

interface WorkerConnection {
	write: (frame: Buffer) => void;
	close: () => Promise<void>;
	ready: Promise<void>;
}

function resolveWorkerPython(): string {
	const explicit = process.env.CAPT_HOOK_PI_PYTHON;
	if (explicit) {
		return explicit;
	}
	const here = dirname(fileURLToPath(import.meta.url));
	const repoVenv = resolve(here, "..", "..", ".venv", "bin", "python");
	if (existsSync(repoVenv)) {
		return repoVenv;
	}
	return "python3";
}

function collectEnv(ctx: ExtensionContext): Record<string, string> {
	const out: Record<string, string> = {};
	for (const [key, value] of Object.entries(process.env)) {
		if (value !== undefined) {
			out[key] = value;
		}
	}
	const sessionId = ctx.sessionManager.getSessionId();
	const sessionFile = ctx.sessionManager.getSessionFile();
	out.CAPT_HOOK_PROVIDER = "pi";
	out.PI_CODING_AGENT = "true";
	out.AI_AGENT = "pi";
	out.PI_PROJECT_DIR = ctx.cwd;
	if (sessionId) {
		out.PI_SESSION_ID = sessionId;
	}
	if (sessionFile) {
		out.PI_SESSION_FILE = sessionFile;
	}
	return out;
}

function recordMetric(
	event: string,
	toolName: string | undefined,
	reply: V1BaseEventResponse | null,
	roundTripMs: number,
): void {
	const metricsFile = process.env.CAPT_HOOK_PI_METRICS_FILE;
	if (!metricsFile) {
		return;
	}
	const action =
		reply && "action" in reply && typeof reply.action === "string" ? reply.action : "allow";
	appendFileSync(
		metricsFile,
		`${JSON.stringify({
			event,
			toolName,
			workerMs: reply?.elapsed_ms ?? 0,
			roundTripMs,
			verdict: action,
			guard: reply?.guard ?? "",
		})}\n`,
	);
}

function isErrorFrame(frame: Record<string, unknown>): frame is V1ErrorResponse & Record<string, unknown> {
	return frame.type === "error";
}

export default function captHookExtension(pi: ExtensionAPI): void {
	let conn: WorkerConnection | null = null;
	let nextSeq = 1;
	const pending = new Map<string, PendingCall>();
	const pendingToolContext = new Map<string, string>();
	let stopHookActive = false;

	function failAllPending(err: Error): void {
		for (const entry of pending.values()) {
			clearTimeout(entry.timer);
			entry.reject(err);
		}
		pending.clear();
	}

	function attachFrameHandler(
		onData: (cb: (chunk: Buffer) => void) => void,
		onClose: (cb: (reason: string) => void) => void,
		activeConn: () => WorkerConnection | null,
	): void {
		const decoder = new NdjsonDecoder();
		onData((chunk: Buffer) => {
			let frames: Record<string, unknown>[];
			try {
				frames = decoder.push(chunk);
			} catch (err) {
				failAllPending(err instanceof Error ? err : new Error(String(err)));
				return;
			}
			for (const frame of frames) {
				const id = typeof frame.id === "string" ? frame.id : null;
				if (id && pending.has(id)) {
					const entry = pending.get(id)!;
					pending.delete(id);
					clearTimeout(entry.timer);
					entry.resolve(frame);
				}
			}
		});
		onClose((reason: string) => {
			if (conn === activeConn()) {
				conn = null;
			}
			failAllPending(new Error(`capt-hook v1 worker disconnected (${reason})`));
		});
	}

	function sendRaw(
		connection: WorkerConnection,
		id: string,
		frame: Buffer,
		timeoutMs: number,
	): Promise<Record<string, unknown>> {
		return new Promise((resolveReply, rejectReply) => {
			const timer = setTimeout(() => {
				pending.delete(id);
				rejectReply(new Error(`capt-hook v1 request ${id} timed out after ${timeoutMs}ms`));
			}, timeoutMs);
			pending.set(id, { resolve: resolveReply, reject: rejectReply, timer });
			try {
				connection.write(frame);
			} catch (err) {
				pending.delete(id);
				clearTimeout(timer);
				rejectReply(err instanceof Error ? err : new Error(String(err)));
			}
		});
	}

	function openConnection(): WorkerConnection {
		if (conn) {
			return conn;
		}
		const socketPath = process.env.CAPT_HOOK_V1_SOCKET;
		let created: WorkerConnection;

		if (socketPath) {
			const sock: Socket = createConnection(socketPath);
			let readyResolve: () => void = () => {};
			let readyReject: (err: Error) => void = () => {};
			const ready = new Promise<void>((res, rej) => {
				readyResolve = res;
				readyReject = rej;
			});
			created = {
				write: (frame: Buffer) => {
					sock.write(frame);
				},
				close: () =>
					new Promise<void>((res) => {
						if (sock.destroyed) {
							res();
							return;
						}
						sock.once("close", () => res());
						sock.end();
					}),
				ready,
			};
			attachFrameHandler(
				(cb) => sock.on("data", cb),
				(cb) => {
					sock.on("error", (err) => cb(err.message));
					sock.on("close", () => cb("socket closed"));
				},
				() => created,
			);
			sock.once("connect", () => {
				const helloId = `hello-${nextSeq++}`;
				const helloBuf = encodeNdjsonFrame(
					buildHelloRequest(helloId) as unknown as Record<string, unknown>,
					MAX_CONTROL_FRAME_BYTES,
				);
				sendRaw(created, helloId, helloBuf, defaultTimeoutMs("hello"))
					.then((reply) => {
						validateHelloOk(reply);
						readyResolve();
					})
					.catch((err) => readyReject(err instanceof Error ? err : new Error(String(err))));
			});
			sock.once("error", (err) => readyReject(err));
		} else {
			const child: ChildProcessWithoutNullStreams = spawn(
				resolveWorkerPython(),
				["-m", "captain_hook.worker.v1"],
				{ stdio: ["pipe", "pipe", "pipe"] },
			);
			child.stderr.on("data", (chunk: Buffer) => {
				process.stderr.write(chunk);
			});
			let readyResolve: () => void = () => {};
			let readyReject: (err: Error) => void = () => {};
			const ready = new Promise<void>((res, rej) => {
				readyResolve = res;
				readyReject = rej;
			});
			created = {
				write: (frame: Buffer) => {
					child.stdin.write(frame);
				},
				close: () =>
					new Promise<void>((res) => {
						if (child.exitCode !== null) {
							res();
							return;
						}
						const timer = setTimeout(() => {
							child.kill("SIGTERM");
							res();
						}, 2_000);
						child.once("exit", () => {
							clearTimeout(timer);
							res();
						});
						child.stdin.end();
					}),
				ready,
			};
			attachFrameHandler(
				(cb) => child.stdout.on("data", cb),
				(cb) => {
					child.on("error", (err) => cb(err.message));
					child.on("exit", (code, signal) => cb(`code=${code}, signal=${signal}`));
				},
				() => created,
			);
			const helloId = `hello-${nextSeq++}`;
			const helloBuf = encodeNdjsonFrame(
				buildHelloRequest(helloId) as unknown as Record<string, unknown>,
				MAX_CONTROL_FRAME_BYTES,
			);
			sendRaw(created, helloId, helloBuf, defaultTimeoutMs("hello"))
				.then((reply) => {
					validateHelloOk(reply);
					readyResolve();
				})
				.catch((err) => readyReject(err instanceof Error ? err : new Error(String(err))));
		}

		conn = created;
		return created;
	}

	async function closeConnection(): Promise<void> {
		const active = conn;
		conn = null;
		if (!active) {
			return;
		}
		await active.close();
	}

	async function dispatchV1<T extends V1BaseEventResponse>(
		eventName: string,
		payload: Record<string, unknown>,
		ctx: ExtensionContext,
		mandatory: boolean,
	): Promise<T> {
		const started = performance.now();
		const connection = openConnection();
		await connection.ready;
		const id = `pi-${nextSeq++}`;
		const sessionId = ctx.sessionManager.getSessionId() || `ephemeral-${id}`;
		const sessionFile = ctx.sessionManager.getSessionFile();
		const timeoutMs = defaultTimeoutMs(eventName);
		const request = buildV1EventRequest(eventName, payload, {
			id,
			cwd: ctx.cwd,
			root: ctx.cwd,
			sessionId,
			sessionFile,
			clientPid: process.pid,
			clientPpid: process.ppid,
			deadlineUnixMs: Date.now() + timeoutMs,
			env: collectEnv(ctx),
			mandatory,
		});
		const frame = encodeNdjsonFrame(request);
		const rawReply = await sendRaw(connection, id, frame, timeoutMs);
		const roundTripMs = Math.round((performance.now() - started) * 1000) / 1000;
		const toolName = typeof payload.toolName === "string" ? payload.toolName : undefined;
		if (isErrorFrame(rawReply)) {
			recordMetric(eventName, toolName, null, roundTripMs);
			throw new Error(`capt-hook v1 error (${rawReply.code}): ${rawReply.message}`);
		}
		const reply = rawReply as unknown as T;
		recordMetric(eventName, toolName, reply, roundTripMs);
		if (reply.system_message && ctx.hasUI) {
			ctx.ui.notify(reply.system_message, "info");
		}
		return reply;
	}

	pi.on("session_start", async (event, ctx) => {
		stopHookActive = false;
		pendingToolContext.clear();
		try {
			const reply = await dispatchV1<V1SessionStartOk>(
				"session_start",
				{ reason: event.reason },
				ctx,
				false,
			);
			if (reply.env) {
				for (const [key, value] of Object.entries(reply.env)) {
					process.env[key] = value;
				}
			}
			if (reply.additional_context) {
				pi.sendMessage(
					{
						customType: "capt-hook-session-start",
						content: reply.additional_context,
						display: false,
					},
					{ deliverAs: "nextTurn" },
				);
			}
		} catch (err) {
			if (ctx.hasUI) {
				ctx.ui.notify(`capt-hook session_start failed open: ${String(err)}`, "warning");
			}
		}
	});

	pi.on("input", async (event, ctx) => {
		if (event.source === "extension") {
			return { action: "continue" };
		}
		stopHookActive = false;
		let reply: V1PromptSubmitOk;
		try {
			reply = await dispatchV1<V1PromptSubmitOk>(
				"input",
				{ text: event.text, source: event.source },
				ctx,
				false,
			);
		} catch (err) {
			if (ctx.hasUI) {
				ctx.ui.notify(`capt-hook input failed open: ${String(err)}`, "warning");
			}
			return { action: "continue" };
		}
		if (reply.action === "block") {
			if (ctx.hasUI && reply.reason) {
				ctx.ui.notify(reply.reason, "warning");
			}
			return { action: "handled" };
		}
		if (reply.additional_context) {
			if (ctx.isIdle()) {
				pi.sendMessage(
					{
						customType: "capt-hook-context",
						content: reply.additional_context,
						display: false,
					},
					{ deliverAs: "nextTurn" },
				);
			} else {
				pi.sendMessage(
					{
						customType: "capt-hook-context",
						content: reply.additional_context,
						display: false,
					},
					{ triggerTurn: false },
				);
			}
		}
		if (reply.action === "transform" && typeof reply.transformed_prompt === "string") {
			return { action: "transform", text: reply.transformed_prompt };
		}
		return { action: "continue" };
	});

	pi.on("tool_call", async (event, ctx) => {
		const originalInput =
			event.input && typeof event.input === "object" && !Array.isArray(event.input)
				? { ...(event.input as Record<string, unknown>) }
				: null;
		let reply: V1ToolBeforeOk;
		try {
			reply = await dispatchV1<V1ToolBeforeOk>(
				"tool_call",
				{ toolName: event.toolName, toolCallId: event.toolCallId, input: event.input },
				ctx,
				true,
			);
		} catch (err) {
			return {
				block: true,
				reason: `Mandatory capt-hook worker failed: ${err instanceof Error ? err.message : String(err)}`,
			};
		}
		const guardFailure = verifyMandatoryGuard(true, reply);
		if (guardFailure) {
			return { block: true, reason: guardFailure };
		}
		const outcome = applyToolBeforeResponse(reply, event.toolName, originalInput);
		if (outcome.block) {
			return {
				block: true,
				reason: outcome.reason ?? "Blocked by capt-hook",
				...(outcome.terminate ? { terminate: true } : {}),
			};
		}
		if (outcome.ask) {
			const prompt = outcome.reason ?? "Allow this tool call?";
			if (!ctx.hasUI) {
				return { block: true, reason: `${prompt} (headless session cannot confirm)` };
			}
			const confirmed = await ctx.ui.confirm("capt-hook confirmation", prompt);
			if (!confirmed) {
				return { block: true, reason: prompt };
			}
			return undefined;
		}
		if (outcome.mutated_input) {
			const target = event.input as Record<string, unknown>;
			for (const key of Object.keys(target)) {
				if (!(key in outcome.mutated_input)) {
					delete target[key];
				}
			}
			Object.assign(target, outcome.mutated_input);
		}
		if (outcome.stashed_context) {
			pendingToolContext.set(event.toolCallId, outcome.stashed_context);
		}
		return undefined;
	});

	pi.on("tool_result", async (event, ctx) => {
		const preCtx = pendingToolContext.get(event.toolCallId);
		pendingToolContext.delete(event.toolCallId);
		const eventName = event.isError ? "tool_result_error" : "tool_result";
		let reply: V1ToolAfterOk;
		try {
			reply = await dispatchV1<V1ToolAfterOk>(
				eventName,
				{
					toolName: event.toolName,
					toolCallId: event.toolCallId,
					input: event.input,
					content: event.content,
					details: event.details,
					structuredContent: event.structuredContent,
					isError: event.isError,
				},
				ctx,
				false,
			);
		} catch (err) {
			if (ctx.hasUI) {
				ctx.ui.notify(`capt-hook tool_result failed open: ${String(err)}`, "warning");
			}
			if (!preCtx) {
				return undefined;
			}
			return {
				content: [...event.content, { type: "text" as const, text: preCtx }],
				details: event.details,
				structuredContent: event.structuredContent,
				isError: event.isError,
			};
		}
		return applyToolAfterResponse(
			reply,
			{
				content: event.content,
				structuredContent: event.structuredContent,
				details: event.details,
				isError: event.isError,
			},
			preCtx,
		);
	});

	pi.on("agent_before_settle", async (event, ctx) => {
		if (event.outcome !== "completed") {
			return undefined;
		}
		let reply: V1TurnStopOk;
		try {
			reply = await dispatchV1<V1TurnStopOk>(
				"agent_before_settle",
				{ outcome: event.outcome, stopHookActive },
				ctx,
				false,
			);
		} catch (err) {
			if (ctx.hasUI) {
				ctx.ui.notify(`capt-hook agent_before_settle failed open: ${String(err)}`, "warning");
			}
			return undefined;
		}
		if (reply.action === "continue" && reply.reason) {
			stopHookActive = true;
			return {
				entries: [
					...event.entries,
					{
						type: "custom_message" as const,
						customType: "capt-hook-stop",
						content: reply.reason,
						display: true,
					},
				],
				continue: true,
			};
		}
		return undefined;
	});

	pi.on("session_before_compact", async (event, ctx) => {
		let reply: V1CompactBeforeOk;
		try {
			reply = await dispatchV1<V1CompactBeforeOk>(
				"session_before_compact",
				{
					reason: event.reason,
					customInstructions: event.customInstructions,
					willRetry: event.willRetry,
				},
				ctx,
				false,
			);
		} catch (err) {
			if (ctx.hasUI) {
				ctx.ui.notify(`capt-hook session_before_compact failed open: ${String(err)}`, "warning");
			}
			return undefined;
		}
		if (reply.action === "cancel") {
			if (ctx.hasUI && reply.reason) {
				ctx.ui.notify(reply.reason, "warning");
			}
			return { cancel: true };
		}
		if (reply.action === "replace" && reply.compaction) {
			return { compaction: reply.compaction };
		}
		if (reply.additional_context) {
			pi.sendMessage(
				{
					customType: "capt-hook-compact",
					content: reply.additional_context,
					display: false,
				},
				{ deliverAs: "nextTurn" },
			);
		}
		return undefined;
	});

	pi.on("session_shutdown", async (event, ctx) => {
		pendingToolContext.clear();
		if (conn) {
			try {
				await dispatchV1("session_shutdown", { reason: event.reason }, ctx, false);
			} catch {
			}
			await closeConnection();
		}
	});
}
