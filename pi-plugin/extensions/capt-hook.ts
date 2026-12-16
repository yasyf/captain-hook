import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { appendFileSync, existsSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

interface PiEnvelope {
	block?: boolean;
	cancel?: boolean;
	continue?: boolean;
	reason?: string;
	updatedInput?: Record<string, unknown>;
	additionalContext?: string;
	systemMessage?: string;
}

interface WorkerReply {
	id: number;
	status: "ok" | "error";
	envelope: PiEnvelope | null;
	stderr: string;
	exit: number;
	elapsed_ms: number;
}

interface PendingCall {
	resolve: (reply: WorkerReply) => void;
	reject: (err: Error) => void;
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
	workerMs: number,
	roundTripMs: number,
	envelope: PiEnvelope | null,
): void {
	const metricsFile = process.env.CAPT_HOOK_PI_METRICS_FILE;
	if (!metricsFile) {
		return;
	}
	const verdict = envelope?.block
		? "block"
		: envelope?.cancel
			? "cancel"
			: envelope?.updatedInput
				? "rewrite"
				: envelope?.continue
					? "continue"
					: envelope?.additionalContext
						? "context"
						: "allow";
	appendFileSync(
		metricsFile,
		`${JSON.stringify({ event, toolName, workerMs, roundTripMs, verdict })}\n`,
	);
}

export default function captHookExtension(pi: ExtensionAPI): void {
	let worker: ChildProcessWithoutNullStreams | null = null;
	let nextId = 1;
	const pending = new Map<number, PendingCall>();
	const pendingToolContext = new Map<string, string>();
	let stopHookActive = false;

	function ensureWorker(): ChildProcessWithoutNullStreams {
		if (worker && worker.exitCode === null && !worker.killed) {
			return worker;
		}
		const child = spawn(resolveWorkerPython(), ["-m", "captain_hook.harness.pi_worker"], {
			stdio: ["pipe", "pipe", "pipe"],
		});
		const rl = createInterface({ input: child.stdout });
		rl.on("line", (line) => {
			if (!line.trim()) {
				return;
			}
			const reply = JSON.parse(line) as WorkerReply;
			const entry = pending.get(reply.id);
			if (entry) {
				pending.delete(reply.id);
				entry.resolve(reply);
			}
		});
		child.on("exit", (code, signal) => {
			rl.close();
			if (worker === child) {
				worker = null;
			}
			const err = new Error(`capt-hook pi_worker exited (code=${code}, signal=${signal})`);
			for (const entry of pending.values()) {
				entry.reject(err);
			}
			pending.clear();
		});
		worker = child;
		return child;
	}

	async function closeWorker(): Promise<void> {
		const child = worker;
		worker = null;
		if (!child || child.exitCode !== null) {
			return;
		}
		await new Promise<void>((resolveClose) => {
			const timer = setTimeout(() => {
				child.kill("SIGTERM");
				resolveClose();
			}, 2000);
			child.once("exit", () => {
				clearTimeout(timer);
				resolveClose();
			});
			child.stdin.end();
		});
	}

	async function dispatch(
		event: string,
		payload: Record<string, unknown>,
		ctx: ExtensionContext,
	): Promise<PiEnvelope | null> {
		const started = performance.now();
		const child = ensureWorker();
		const id = nextId++;
		const sessionId = ctx.sessionManager.getSessionId();
		const sessionFile = ctx.sessionManager.getSessionFile();
		const wirePayload: Record<string, unknown> = {
			...payload,
			sessionId,
			cwd: ctx.cwd,
			...(sessionFile ? { sessionFile } : {}),
		};
		const req = {
			id,
			event,
			root: ctx.cwd,
			cwd: ctx.cwd,
			env: collectEnv(ctx),
			payload: wirePayload,
			client_pid: process.pid,
			client_ppid: process.ppid,
			deadline_unix_ms: 0,
		};
		const reply = await new Promise<WorkerReply>((resolveReply, rejectReply) => {
			pending.set(id, { resolve: resolveReply, reject: rejectReply });
			child.stdin.write(`${JSON.stringify(req)}\n`);
		});
		const roundTripMs = Math.round((performance.now() - started) * 1000) / 1000;
		const toolName = typeof payload.toolName === "string" ? payload.toolName : undefined;
		recordMetric(event, toolName, reply.elapsed_ms, roundTripMs, reply.envelope);
		if (reply.status !== "ok") {
			throw new Error(reply.stderr || `capt-hook worker failed for ${event}`);
		}
		if (reply.envelope?.systemMessage && ctx.hasUI) {
			ctx.ui.notify(reply.envelope.systemMessage, "info");
		}
		return reply.envelope;
	}

	pi.on("session_start", async (event, ctx) => {
		stopHookActive = false;
		pendingToolContext.clear();
		const envelope = await dispatch("session_start", { reason: event.reason }, ctx);
		if (envelope?.additionalContext) {
			pi.sendMessage(
				{ customType: "capt-hook-session-start", content: envelope.additionalContext, display: false },
				{ deliverAs: "nextTurn" },
			);
		}
	});

	pi.on("input", async (event, ctx) => {
		if (event.source === "extension") {
			return { action: "continue" };
		}
		stopHookActive = false;
		const envelope = await dispatch("input", { text: event.text, source: event.source }, ctx);
		if (envelope?.block) {
			if (ctx.hasUI && envelope.reason) {
				ctx.ui.notify(envelope.reason, "warning");
			}
			return { action: "handled" };
		}
		if (envelope?.additionalContext) {
			if (ctx.isIdle()) {
				pi.sendMessage(
					{ customType: "capt-hook-context", content: envelope.additionalContext, display: false },
					{ deliverAs: "nextTurn" },
				);
			} else {
				pi.sendMessage(
					{ customType: "capt-hook-context", content: envelope.additionalContext, display: false },
					{ triggerTurn: false },
				);
			}
		}
		return { action: "continue" };
	});

	pi.on("tool_call", async (event, ctx) => {
		const envelope = await dispatch(
			"tool_call",
			{ toolName: event.toolName, toolCallId: event.toolCallId, input: event.input },
			ctx,
		);
		if (envelope?.block) {
			return { block: true, reason: envelope.reason ?? "Blocked by capt-hook" };
		}
		if (envelope?.updatedInput && typeof envelope.updatedInput === "object") {
			const target = event.input as Record<string, unknown>;
			for (const key of Object.keys(target)) {
				if (!(key in envelope.updatedInput)) {
					delete target[key];
				}
			}
			Object.assign(target, envelope.updatedInput);
		}
		if (envelope?.additionalContext) {
			pendingToolContext.set(event.toolCallId, envelope.additionalContext);
		}
		return undefined;
	});

	pi.on("tool_result", async (event, ctx) => {
		const preCtx = pendingToolContext.get(event.toolCallId);
		pendingToolContext.delete(event.toolCallId);
		const eventName = event.isError ? "tool_result_error" : "tool_result";
		const envelope = await dispatch(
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
		);
		const notes = [preCtx, envelope?.additionalContext].filter(
			(value): value is string => typeof value === "string" && value.length > 0,
		);
		if (notes.length === 0) {
			return undefined;
		}
		return {
			content: [...event.content, { type: "text" as const, text: notes.join("\n\n") }],
			details: event.details,
			structuredContent: event.structuredContent,
			isError: event.isError,
		};
	});

	pi.on("agent_before_settle", async (event, ctx) => {
		if (event.outcome !== "completed") {
			return undefined;
		}
		const envelope = await dispatch(
			"agent_before_settle",
			{ outcome: event.outcome, stopHookActive },
			ctx,
		);
		if (envelope?.continue && envelope.reason) {
			stopHookActive = true;
			return {
				entries: [
					...event.entries,
					{
						type: "custom_message" as const,
						customType: "capt-hook-stop",
						content: envelope.reason,
						display: true,
					},
				],
				continue: true,
			};
		}
		return undefined;
	});

	pi.on("session_before_compact", async (event, ctx) => {
		const envelope = await dispatch(
			"session_before_compact",
			{
				reason: event.reason,
				customInstructions: event.customInstructions,
				willRetry: event.willRetry,
			},
			ctx,
		);
		if (envelope?.cancel) {
			if (ctx.hasUI && envelope.reason) {
				ctx.ui.notify(envelope.reason, "warning");
			}
			return { cancel: true };
		}
		if (envelope?.additionalContext) {
			pi.sendMessage(
				{ customType: "capt-hook-compact", content: envelope.additionalContext, display: false },
				{ deliverAs: "nextTurn" },
			);
		}
		return undefined;
	});

	pi.on("session_shutdown", async (event, ctx) => {
		pendingToolContext.clear();
		if (worker) {
			await dispatch("session_shutdown", { reason: event.reason }, ctx);
			await closeWorker();
		}
	});
}
