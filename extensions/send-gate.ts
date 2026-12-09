/**
 * OpenReview Send Gate (Pi Extension)
 *
 * Mirrors the Claude Code PreToolUse hook (`hooks/hooks.json`) natively in Pi.
 * Intercepts every OpenReview send tool call — both direct calls and calls made
 * from codemode scripts — and delegates verification to `hooks/send_gate.py` so
 * there is a single source of truth for ledger, approval, and targeting checks.
 */

import { spawn } from "node:child_process";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI, SessionEntry } from "@earendil-works/pi-coding-agent";

const SEND_TOOL_RE =
	/^mcp__.*openreview.*__(send_bulk_message|post_forum_message|batch_post_forum_messages|send_reminders)$/;

const GATE_SCRIPT = resolve(dirname(fileURLToPath(import.meta.url)), "..", "hooks", "send_gate.py");

function extractUserTexts(entries: readonly SessionEntry[]): string[] {
	const texts: string[] = [];
	for (const entry of entries) {
		if (entry.type !== "message") continue;
		const msg = entry.message;
		if (!msg || msg.role !== "user") continue;
		const content = msg.content;
		if (typeof content === "string") {
			if (content) texts.push(content);
		} else if (Array.isArray(content)) {
			for (const part of content) {
				if (part && typeof part === "object" && part.type === "text" && typeof part.text === "string" && part.text) {
					texts.push(part.text);
				}
			}
		}
	}
	return texts;
}

function runSendGate(payload: string, signal?: AbortSignal): Promise<{ code: number | null; stderr: string }> {
	return new Promise((resolvePromise, reject) => {
		const child = spawn("python3", ["-I", GATE_SCRIPT], {
			stdio: ["pipe", "ignore", "pipe"],
			signal,
		});
		let stderr = "";
		child.stderr.setEncoding("utf8");
		child.stderr.on("data", (chunk: string) => {
			stderr += chunk;
		});
		child.on("error", reject);
		child.on("close", (code) => {
			resolvePromise({ code, stderr });
		});
		child.stdin.end(payload);
	});
}

export default function openreviewSendGate(pi: ExtensionAPI) {
	pi.on("tool_call", async (event, ctx) => {
		if (!SEND_TOOL_RE.test(event.toolName)) return undefined;

		const input = (event.input ?? {}) as Record<string, unknown>;
		const dryRun = input.dry_run;
		if (dryRun === undefined || dryRun === true || String(dryRun).toLowerCase() === "true") {
			return undefined;
		}

		const payload = JSON.stringify({
			tool_name: event.toolName,
			tool_input: input,
			cwd: ctx.cwd,
			transcript_path: ctx.sessionManager.getSessionFile() ?? null,
			user_texts: extractUserTexts(ctx.sessionManager.getBranch()),
		});

		try {
			const { code, stderr } = await runSendGate(payload, ctx.signal);
			if (code === 0) return undefined;
			const reason = stderr.trim() || `openreview send gate blocked ${event.toolName} (exit ${code ?? "signal"})`;
			return { block: true, reason };
		} catch (err) {
			const message = err instanceof Error ? err.message : String(err);
			return { block: true, reason: `openreview send gate failed to run: ${message}` };
		}
	});
}
