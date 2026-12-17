export const PROTOCOL_VERSION = 1;
export const MAX_EVENT_REQUEST_BYTES = 32 * 1024 * 1024;
export const MAX_EVENT_RESPONSE_BYTES = 1024 * 1024;
export const MAX_CONTROL_FRAME_BYTES = 64 * 1024;
export const DEFAULT_TIMEOUT_MS = 30_000;

export const EVENT_TIMEOUT_MS: Readonly<Record<string, number>> = {
	hello: 5_000,
	"health.ping": 5_000,
	"tools.list": 5_000,
	"session.start": 10_000,
	"prompt.submit": 10_000,
	"tool.after": 10_000,
	"subagent.start": 10_000,
	"subagent.stop": 10_000,
	"session.end": 2_000,
	notification: 2_000,
	"tool.before": 30_000,
	"turn.stop": 30_000,
	"compact.before": 30_000,
	"permission.request": 300_000,
	"message.deliver": 10_000,
	"tools.call": 120_000,
};

const PI_EVENT_TO_V1_TYPE: Readonly<Record<string, string>> = {
	session_start: "session.start",
	session_shutdown: "session.end",
	input: "prompt.submit",
	before_agent_start: "prompt.submit",
	tool_call: "tool.before",
	tool_result: "tool.after",
	tool_result_error: "tool.after",
	agent_before_settle: "turn.stop",
	agent_end: "turn.stop",
	session_before_compact: "compact.before",
};

export function defaultTimeoutMs(eventOrType: string): number {
	const v1Type = PI_EVENT_TO_V1_TYPE[eventOrType] ?? eventOrType;
	return EVENT_TIMEOUT_MS[v1Type] ?? DEFAULT_TIMEOUT_MS;
}

export type ContentBlock =
	| { type: "text"; text: string }
	| { type: "image"; data: string; mime_type: string };

export interface V1EventContext {
	harness: "pi";
	harness_version?: string;
	session_id: string;
	cwd: string;
	root?: string;
	transcript_path?: string | null;
	timestamp_ms: number;
	client_pid?: number;
	client_ppid?: number;
	deadline_unix_ms?: number;
	env?: Record<string, string>;
	permission_mode?: string;
	agent_id?: string | null;
	agent_type?: string | null;
	mandatory?: boolean;
	native_event?: string;
}

export interface V1HelloRequest {
	v: 1;
	type: "hello";
	id: string;
	min_v: 1;
	max_v: 1;
	client: {
		name: string;
		version: string;
		pid: number;
		harness: "pi";
	};
	capabilities: string[];
}

export interface V1HelloOk {
	v: 1;
	type: "hello.ok";
	id: string;
	selected_v: number;
	server: {
		name: string;
		version: string;
		pid: number;
	};
	capabilities: string[];
}

export interface V1ErrorResponse {
	v: 1;
	type: "error";
	id?: string | null;
	code: string;
	message: string;
	details?: Record<string, unknown>;
}

export interface V1BaseEventResponse {
	v: 1;
	type: string;
	id: string;
	guard?: "" | "completed";
	system_message?: string;
	stderr?: string;
	elapsed_ms?: number;
}

export interface V1ToolBeforeOk extends V1BaseEventResponse {
	type: "tool.before.ok";
	action: "allow" | "block" | "rewrite" | "ask";
	approve?: boolean;
	reason?: string;
	updated_input?: Record<string, unknown>;
	additional_context?: string;
	terminate?: boolean;
}

export interface V1ToolAfterOk extends V1BaseEventResponse {
	type: "tool.after.ok";
	action: "allow" | "block" | "replace";
	reason?: string;
	additional_context?: string;
	replacement_content?: ContentBlock[];
	replacement_structured_content?: unknown;
	replacement_details?: unknown;
	replacement_is_error?: boolean;
}

export interface V1PromptSubmitOk extends V1BaseEventResponse {
	type: "prompt.submit.ok";
	action: "allow" | "block" | "transform";
	reason?: string;
	transformed_prompt?: string;
	additional_context?: string;
}

export interface V1TurnStopOk extends V1BaseEventResponse {
	type: "turn.stop.ok";
	action: "allow" | "continue";
	reason?: string;
}

export interface V1CompactBeforeOk extends V1BaseEventResponse {
	type: "compact.before.ok";
	action: "allow" | "cancel" | "replace";
	reason?: string;
	additional_context?: string;
	compaction?: {
		summary: string;
		first_kept_entry_id?: string;
		tokens_before?: number;
		details?: unknown;
	};
}

export interface V1SessionStartOk extends V1BaseEventResponse {
	type: "session.start.ok";
	additional_context?: string;
	env?: Record<string, string>;
}

export interface V1SessionEndOk extends V1BaseEventResponse {
	type: "session.end.ok";
}

export type V1ResponseFrame =
	| V1HelloOk
	| V1ErrorResponse
	| V1ToolBeforeOk
	| V1ToolAfterOk
	| V1PromptSubmitOk
	| V1TurnStopOk
	| V1CompactBeforeOk
	| V1SessionStartOk
	| V1SessionEndOk;

export interface BuildRequestOptions {
	id: string;
	cwd: string;
	root?: string;
	sessionId: string;
	sessionFile?: string | null;
	timestampMs?: number;
	harnessVersion?: string;
	clientPid?: number;
	clientPpid?: number;
	deadlineUnixMs?: number;
	env?: Record<string, string>;
	mandatory?: boolean;
}

export interface NormalizedToolCall {
	toolName: string;
	toolInput: Record<string, unknown>;
	nativeToolName: string;
	originalToolInput: Record<string, unknown> | null;
}

const PI_TOOL_ALIASES: Record<string, string> = {
	bash: "Bash",
	powershell: "Bash",
	read: "Read",
	write: "Write",
	edit: "Edit",
	grep: "Grep",
	find: "Glob",
	ls: "LS",
};

const SESSION_START_REASON_MAP: Record<string, string> = {
	startup: "startup",
	new: "clear",
	resume: "resume",
	fork: "resume",
	reload: "resume",
};

const INPUT_SOURCE_MAP: Record<string, string> = {
	interactive: "user",
	rpc: "rpc",
	extension: "extension",
};

const PI_EXIT_CODE_SUFFIX = /(?:^|\n)Command exited with code (\d+)\s*$/;

function isRecord(value: unknown): value is Record<string, unknown> {
	return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function encodeNdjsonFrame(
	payload: Record<string, unknown>,
	maxBytes: number = MAX_EVENT_REQUEST_BYTES,
): Buffer {
	const encoded = Buffer.from(`${JSON.stringify(payload)}\n`, "utf8");
	if (encoded.byteLength > maxBytes) {
		throw new Error(`frame exceeds max size (${encoded.byteLength} > ${maxBytes})`);
	}
	return encoded;
}

export class NdjsonDecoder {
	private chunks: Buffer[] = [];
	private bufferedBytes = 0;
	private readonly maxBytes: number;

	constructor(maxBytes: number = MAX_EVENT_RESPONSE_BYTES) {
		this.maxBytes = maxBytes;
	}

	push(chunk: Buffer): Record<string, unknown>[] {
		const frames: Record<string, unknown>[] = [];
		let start = 0;
		while (start < chunk.length) {
			const nl = chunk.indexOf(0x0a, start);
			if (nl === -1) {
				const tail = chunk.subarray(start);
				this.bufferedBytes += tail.length;
				if (this.bufferedBytes > this.maxBytes) {
					this.chunks = [];
					this.bufferedBytes = 0;
					throw new Error(`incoming NDJSON frame exceeds max size (${this.maxBytes} bytes)`);
				}
				this.chunks.push(tail);
				break;
			}
			const slice = chunk.subarray(start, nl);
			const lineLength = this.bufferedBytes + slice.length + 1;
			if (lineLength > this.maxBytes) {
				this.chunks = [];
				this.bufferedBytes = 0;
				throw new Error(`incoming NDJSON frame exceeds max size (${this.maxBytes} bytes)`);
			}
			const rawLine =
				this.chunks.length > 0 ? Buffer.concat([...this.chunks, slice]) : slice;
			this.chunks = [];
			this.bufferedBytes = 0;
			const trimmed =
				rawLine.length > 0 && rawLine[rawLine.length - 1] === 0x0d
					? rawLine.subarray(0, rawLine.length - 1)
					: rawLine;
			if (trimmed.length > 0) {
				const parsed: unknown = JSON.parse(trimmed.toString("utf8"));
				if (!isRecord(parsed)) {
					throw new Error("incoming NDJSON frame must be a JSON object");
				}
				frames.push(parsed);
			}
			start = nl + 1;
		}
		return frames;
	}
}

export function normalizePiMcpTool(rawName: string): string {
	if (!rawName.startsWith("mcp__")) {
		return rawName;
	}
	const rest = rawName.slice("mcp__".length);
	const sep = rest.indexOf("__");
	if (sep <= 0 || sep + 2 >= rest.length) {
		return rawName;
	}
	const server = rest.slice(0, sep);
	const tool = rest.slice(sep + 2);
	if (!server.includes("-") && server.includes("_") && !server.startsWith("plugin_")) {
		return `mcp__${server.replaceAll("_", "-")}__${tool}`;
	}
	return rawName;
}

function normalizeEditSpan(span: unknown): Record<string, unknown> {
	if (!isRecord(span)) {
		return {};
	}
	const out: Record<string, unknown> = { ...span };
	if ("oldText" in out && !("old_string" in out)) {
		out.old_string = out.oldText;
		delete out.oldText;
	}
	if ("newText" in out && !("new_string" in out)) {
		out.new_string = out.newText;
		delete out.newText;
	}
	return out;
}

function reverseEditSpan(span: unknown): Record<string, unknown> {
	if (!isRecord(span)) {
		return {};
	}
	const out: Record<string, unknown> = { ...span };
	if ("old_string" in out && !("oldText" in out)) {
		out.oldText = out.old_string;
		delete out.old_string;
	}
	if ("new_string" in out && !("newText" in out)) {
		out.newText = out.new_string;
		delete out.new_string;
	}
	return out;
}

function parseJsonPayload(value: unknown): unknown {
	if (typeof value !== "string") {
		return value;
	}
	const trimmed = value.trim();
	if (!trimmed || (trimmed[0] !== "{" && trimmed[0] !== "[")) {
		return value;
	}
	try {
		const parsed: unknown = JSON.parse(trimmed);
		return typeof parsed === "object" && parsed !== null ? parsed : value;
	} catch {
		return value;
	}
}

export function normalizePiTool(rawName: string, rawInput: unknown): NormalizedToolCall {
	const canonical = PI_TOOL_ALIASES[rawName] ?? normalizePiMcpTool(rawName);
	const parsed = typeof rawInput === "string" ? parseJsonPayload(rawInput) : rawInput;
	if (!isRecord(parsed)) {
		return { toolName: canonical, toolInput: {}, nativeToolName: rawName, originalToolInput: null };
	}
	const originalToolInput: Record<string, unknown> = { ...parsed };
	const inp: Record<string, unknown> = { ...parsed };
	if (canonical === "Read" || canonical === "Write") {
		if ("path" in inp && !("file_path" in inp)) {
			inp.file_path = inp.path;
			delete inp.path;
		}
		return { toolName: canonical, toolInput: inp, nativeToolName: rawName, originalToolInput };
	}
	if (canonical === "Edit") {
		if ("path" in inp && !("file_path" in inp)) {
			inp.file_path = inp.path;
			delete inp.path;
		}
		const rawEdits = inp.edits;
		if (Array.isArray(rawEdits) && rawEdits.length === 1 && isRecord(rawEdits[0])) {
			const span = normalizeEditSpan(rawEdits[0]);
			delete inp.edits;
			Object.assign(inp, span);
			return { toolName: "Edit", toolInput: inp, nativeToolName: rawName, originalToolInput };
		}
		if (Array.isArray(rawEdits)) {
			inp.edits = rawEdits.map((item) => normalizeEditSpan(item));
			return { toolName: "MultiEdit", toolInput: inp, nativeToolName: rawName, originalToolInput };
		}
		if ("oldText" in inp && !("old_string" in inp)) {
			inp.old_string = inp.oldText;
			delete inp.oldText;
		}
		if ("newText" in inp && !("new_string" in inp)) {
			inp.new_string = inp.newText;
			delete inp.newText;
		}
		return { toolName: "Edit", toolInput: inp, nativeToolName: rawName, originalToolInput };
	}
	if (canonical === "Grep") {
		if ("ignoreCase" in inp && !("-i" in inp)) {
			inp["-i"] = inp.ignoreCase;
			delete inp.ignoreCase;
		}
		if ("context" in inp && !("-C" in inp)) {
			inp["-C"] = inp.context;
			delete inp.context;
		}
		if ("limit" in inp && !("head_limit" in inp)) {
			inp.head_limit = inp.limit;
			delete inp.limit;
		}
		return { toolName: canonical, toolInput: inp, nativeToolName: rawName, originalToolInput };
	}
	return { toolName: canonical, toolInput: inp, nativeToolName: rawName, originalToolInput };
}

export function reverseMapPiToolInput(
	updatedInput: Record<string, unknown>,
	originalToolName: string,
	originalToolInput: Record<string, unknown> | null,
): Record<string, unknown> {
	const mapped: Record<string, unknown> = { ...updatedInput };
	const orig = originalToolInput ?? {};
	const usesPath =
		originalToolName === "read" ||
		originalToolName === "write" ||
		originalToolName === "edit" ||
		("path" in orig && !("file_path" in orig));
	if (usesPath && "file_path" in mapped) {
		mapped.path = mapped.file_path;
		delete mapped.file_path;
	}
	if (originalToolName === "edit") {
		if ("edits" in orig) {
			if (Array.isArray(mapped.edits)) {
				mapped.edits = mapped.edits.map((item) => reverseEditSpan(item));
			} else if ("old_string" in mapped || "new_string" in mapped) {
				mapped.edits = [
					{
						oldText: mapped.old_string ?? "",
						newText: mapped.new_string ?? "",
					},
				];
				delete mapped.old_string;
				delete mapped.new_string;
			}
		} else {
			if ("old_string" in mapped) {
				mapped.oldText = mapped.old_string;
				delete mapped.old_string;
			}
			if ("new_string" in mapped) {
				mapped.newText = mapped.new_string;
				delete mapped.new_string;
			}
		}
	}
	if (originalToolName === "grep") {
		if ("-i" in mapped) {
			mapped.ignoreCase = mapped["-i"];
			delete mapped["-i"];
		}
		if ("-C" in mapped) {
			mapped.context = mapped["-C"];
			delete mapped["-C"];
		}
		if ("head_limit" in mapped) {
			mapped.limit = mapped.head_limit;
			delete mapped.head_limit;
		}
	}
	return mapped;
}

export function extractPiContentText(content: unknown): string {
	if (typeof content === "string") {
		return content;
	}
	if (Array.isArray(content)) {
		const texts: string[] = [];
		for (const block of content) {
			if (isRecord(block) && block.type === "text" && typeof block.text === "string") {
				texts.push(block.text);
			}
		}
		return texts.join("\n");
	}
	return "";
}

export function extractPiExitCode(payload: Record<string, unknown>): number | undefined {
	if (isRecord(payload.structuredContent) && typeof payload.structuredContent.exit_code === "number") {
		return payload.structuredContent.exit_code;
	}
	if (isRecord(payload.details) && typeof payload.details.exitCode === "number") {
		return payload.details.exitCode;
	}
	const match = PI_EXIT_CODE_SUFFIX.exec(extractPiContentText(payload.content));
	return match ? Number.parseInt(match[1], 10) : undefined;
}

export function normalizePiToolResponse(canonicalTool: string, payload: Record<string, unknown>): unknown {
	const text = extractPiContentText(payload.content);
	if (canonicalTool === "Bash") {
		const output =
			isRecord(payload.structuredContent) && typeof payload.structuredContent.output === "string"
				? payload.structuredContent.output
				: text;
		return { stdout: output, stderr: "", interrupted: false };
	}
	if (payload.structuredContent !== undefined) {
		return payload.structuredContent;
	}
	return parseJsonPayload(text);
}

export function normalizePiToolError(canonicalTool: string, payload: Record<string, unknown>): string {
	const text =
		"content" in payload
			? extractPiContentText(payload.content)
			: typeof payload.error === "string"
				? payload.error
				: "";
	if (canonicalTool !== "Bash" || text.startsWith("Exit code ")) {
		return text;
	}
	const exitCode = extractPiExitCode(payload);
	if (exitCode === undefined) {
		return text;
	}
	return text ? `Exit code ${exitCode}\n${text}` : `Exit code ${exitCode}`;
}

export function buildHelloRequest(
	id: string,
	version: string = "0.2.0",
	pid: number = process.pid,
): V1HelloRequest {
	return {
		v: PROTOCOL_VERSION,
		type: "hello",
		id,
		min_v: PROTOCOL_VERSION,
		max_v: PROTOCOL_VERSION,
		client: {
			name: "@yasyf/pi-capt-hook",
			version,
			pid,
			harness: "pi",
		},
		capabilities: ["hooks.events"],
	};
}

export function validateHelloOk(frame: Record<string, unknown>): V1HelloOk {
	if (frame.type === "error") {
		throw new Error(`v1 hello rejected (${String(frame.code)}): ${String(frame.message)}`);
	}
	if (frame.v !== PROTOCOL_VERSION || frame.type !== "hello.ok" || frame.selected_v !== PROTOCOL_VERSION) {
		throw new Error(`unexpected v1 hello response: ${JSON.stringify(frame)}`);
	}
	return frame as unknown as V1HelloOk;
}

export function buildV1EventRequest(
	eventName: string,
	payload: Record<string, unknown>,
	opts: BuildRequestOptions,
): Record<string, unknown> {
	const context: V1EventContext = {
		harness: "pi",
		...(opts.harnessVersion ? { harness_version: opts.harnessVersion } : {}),
		session_id: opts.sessionId,
		cwd: opts.cwd,
		root: opts.root ?? opts.cwd,
		...(opts.sessionFile ? { transcript_path: opts.sessionFile } : {}),
		timestamp_ms: opts.timestampMs ?? Date.now(),
		...(opts.clientPid && opts.clientPid > 0 ? { client_pid: opts.clientPid } : {}),
		...(opts.clientPpid !== undefined && opts.clientPpid >= 0 ? { client_ppid: opts.clientPpid } : {}),
		...(opts.deadlineUnixMs && opts.deadlineUnixMs > 0 ? { deadline_unix_ms: opts.deadlineUnixMs } : {}),
		...(opts.env && Object.keys(opts.env).length > 0 ? { env: opts.env } : {}),
		...(opts.mandatory ? { mandatory: true } : {}),
		native_event: eventName,
	};

	const base: Record<string, unknown> = {
		v: PROTOCOL_VERSION,
		id: opts.id,
		context,
	};

	switch (eventName) {
		case "session_start": {
			const rawReason = typeof payload.reason === "string" ? payload.reason : "startup";
			return {
				...base,
				type: "session.start",
				source: SESSION_START_REASON_MAP[rawReason] ?? rawReason,
				...(typeof payload.previousSessionFile === "string"
					? { previous_session_file: payload.previousSessionFile }
					: {}),
			};
		}
		case "session_shutdown":
			return {
				...base,
				type: "session.end",
				reason: typeof payload.reason === "string" ? payload.reason : "other",
				...(typeof payload.targetSessionFile === "string"
					? { target_session_file: payload.targetSessionFile }
					: {}),
			};
		case "input":
		case "before_agent_start": {
			const rawSource = typeof payload.source === "string" ? payload.source : undefined;
			return {
				...base,
				type: "prompt.submit",
				prompt: typeof payload.text === "string" ? payload.text : "",
				...(rawSource ? { source: INPUT_SOURCE_MAP[rawSource] ?? rawSource } : {}),
				...(payload.images !== undefined ? { images: payload.images } : {}),
			};
		}
		case "tool_call": {
			const rawTool = typeof payload.toolName === "string" ? payload.toolName : "";
			const norm = normalizePiTool(rawTool, payload.input);
			return {
				...base,
				type: "tool.before",
				...(typeof payload.toolCallId === "string" && payload.toolCallId
					? {
							tool_call_id: payload.toolCallId,
							parent_tool_call_id:
								typeof payload.parentToolCallId === "string" ? payload.parentToolCallId : null,
						}
					: {}),
				tool_name: norm.toolName,
				tool_input: norm.toolInput,
				native_tool_name: norm.nativeToolName,
				ask_capable: true,
				rewrite_capable: true,
			};
		}
		case "tool_result":
		case "tool_result_error": {
			const rawTool = typeof payload.toolName === "string" ? payload.toolName : "";
			const norm = normalizePiTool(rawTool, payload.input);
			const isError = eventName === "tool_result_error" || payload.isError === true;
			const exitCode = extractPiExitCode(payload);
			return {
				...base,
				type: "tool.after",
				...(typeof payload.toolCallId === "string" && payload.toolCallId
					? {
							tool_call_id: payload.toolCallId,
							parent_tool_call_id:
								typeof payload.parentToolCallId === "string" ? payload.parentToolCallId : null,
						}
					: {}),
				tool_name: norm.toolName,
				tool_input: norm.toolInput,
				native_tool_name: norm.nativeToolName,
				is_error: isError,
				...(Array.isArray(payload.content) ? { content: payload.content } : {}),
				...(isError
					? {
							error: normalizePiToolError(norm.toolName, payload),
							is_interrupt: Boolean(payload.isInterrupt),
						}
					: {
							tool_response: normalizePiToolResponse(norm.toolName, payload),
						}),
				...(payload.structuredContent !== undefined
					? { structured_content: payload.structuredContent }
					: {}),
				...(payload.details !== undefined ? { details: payload.details } : {}),
				...(exitCode !== undefined ? { exit_code: exitCode } : {}),
				...(typeof payload.durationMs === "number" ? { duration_ms: payload.durationMs } : {}),
			};
		}
		case "agent_before_settle":
		case "agent_end":
			return {
				...base,
				type: "turn.stop",
				stop_hook_active: Boolean(payload.stopHookActive),
				...(typeof payload.outcome === "string" ? { outcome: payload.outcome } : {}),
				...(typeof payload.lastAssistantMessage === "string"
					? { last_assistant_message: payload.lastAssistantMessage }
					: {}),
			};
		case "session_before_compact":
			return {
				...base,
				type: "compact.before",
				trigger: typeof payload.reason === "string" ? payload.reason : "auto",
				...(typeof payload.customInstructions === "string"
					? { custom_instructions: payload.customInstructions }
					: {}),
				...(typeof payload.willRetry === "boolean" ? { will_retry: payload.willRetry } : {}),
				...(typeof payload.tokensBefore === "number" ? { tokens_before: payload.tokensBefore } : {}),
				...(typeof payload.firstKeptEntryId === "string"
					? { first_kept_entry_id: payload.firstKeptEntryId }
					: {}),
			};
		default:
			throw new Error(`unsupported pi hook event for Protocol v1: ${eventName}`);
	}
}

export function verifyMandatoryGuard(mandatory: boolean, reply: V1BaseEventResponse): string | null {
	if (mandatory && reply.guard !== "completed") {
		return `Mandatory capt-hook guard did not complete (guard=${JSON.stringify(reply.guard ?? "")})`;
	}
	return null;
}

export interface ToolBeforeOutcome {
	block?: boolean;
	ask?: boolean;
	reason?: string;
	terminate?: boolean;
	mutated_input?: Record<string, unknown>;
	stashed_context?: string;
}

export function applyToolBeforeResponse(
	reply: V1ToolBeforeOk,
	originalToolName: string,
	originalToolInput: Record<string, unknown> | null,
): ToolBeforeOutcome {
	switch (reply.action) {
		case "block":
			return {
				block: true,
				reason: reply.reason ?? "Blocked by capt-hook",
				...(reply.terminate ? { terminate: true } : {}),
			};
		case "ask":
			return { ask: true, reason: reply.reason ?? "Confirmation required by capt-hook" };
		case "rewrite": {
			const mutated = reverseMapPiToolInput(
				reply.updated_input ?? {},
				originalToolName,
				originalToolInput,
			);
			return {
				mutated_input: mutated,
				...(reply.additional_context ? { stashed_context: reply.additional_context } : {}),
			};
		}
		case "allow":
			return reply.additional_context ? { stashed_context: reply.additional_context } : {};
	}
}

export interface ToolAfterNativeEvent {
	content: unknown[];
	structuredContent?: unknown;
	details?: unknown;
	isError: boolean;
}

export interface ToolAfterOutcome {
	content: unknown[];
	structuredContent?: unknown;
	details?: unknown;
	isError: boolean;
}

export function applyToolAfterResponse(
	reply: V1ToolAfterOk,
	event: ToolAfterNativeEvent,
	stashedContext?: string,
): ToolAfterOutcome | undefined {
	const notes = [
		stashedContext,
		reply.action === "block" ? reply.reason : reply.additional_context,
	].filter((v): v is string => typeof v === "string" && v.length > 0);

	const isBlock = reply.action === "block";

	if (reply.action === "replace" && Array.isArray(reply.replacement_content)) {
		const content: unknown[] = [...reply.replacement_content];
		if (notes.length > 0) {
			content.push({ type: "text", text: notes.join("\n\n") });
		}
		return {
			content,
			...(reply.replacement_structured_content !== undefined
				? { structuredContent: reply.replacement_structured_content }
				: event.structuredContent !== undefined
					? { structuredContent: event.structuredContent }
					: {}),
			...(reply.replacement_details !== undefined
				? { details: reply.replacement_details }
				: event.details !== undefined
					? { details: event.details }
					: {}),
			isError:
				reply.replacement_is_error !== undefined ? reply.replacement_is_error : event.isError,
		};
	}

	if (notes.length === 0 && !isBlock) {
		return undefined;
	}

	return {
		content:
			notes.length > 0
				? [...event.content, { type: "text", text: notes.join("\n\n") }]
				: [...event.content],
		...(event.structuredContent !== undefined ? { structuredContent: event.structuredContent } : {}),
		...(event.details !== undefined ? { details: event.details } : {}),
		isError: isBlock ? true : event.isError,
	};
}
