import { readFileSync } from "node:fs";
import * as path from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

const STARTED = "subagent:async-started";
const COMPLETE = "subagent:async-complete";
const ACTIVE = new Set(["queued", "running"]);
const SWEEP_MS = 15_000;

type Run = { asyncDir?: string };

function record(data: unknown): Record<string, unknown> | undefined {
	return data && typeof data === "object" ? (data as Record<string, unknown>) : undefined;
}

function stillActive(run: Run): boolean {
	if (!run.asyncDir) return true;
	try {
		const status = JSON.parse(readFileSync(path.join(run.asyncDir, "status.json"), "utf8"));
		return typeof status?.state !== "string" || ACTIVE.has(status.state);
	} catch {
		return true;
	}
}

export default function (pi: ExtensionAPI) {
	const runs = new Map<string, Run>();
	let sessionId: string | undefined;
	let ui: ExtensionContext["ui"] | undefined;
	let sweep: ReturnType<typeof setInterval> | undefined;

	const show = () => {
		try {
			ui?.setStatus("subagents", runs.size ? ui.theme.fg("dim", `${runs.size} agent${runs.size === 1 ? "" : "s"}`) : undefined);
		} catch {
			ui = undefined;
		}
	};

	const stopSweep = () => {
		if (sweep) clearInterval(sweep);
		sweep = undefined;
	};

	const syncSweep = () => {
		if (runs.size && !sweep) {
			sweep = setInterval(() => {
				for (const [id, run] of runs) if (!stillActive(run)) runs.delete(id);
				if (!runs.size) stopSweep();
				show();
			}, SWEEP_MS);
			sweep.unref?.();
		} else if (!runs.size) stopSweep();
	};

	pi.events.on(STARTED, (data) => {
		const d = record(data);
		if (!d || typeof d.id !== "string" || !d.id || d.mode === "workflow") return;
		if (sessionId && typeof d.sessionId === "string" && d.sessionId !== sessionId) return;
		runs.set(d.id, { asyncDir: typeof d.asyncDir === "string" ? d.asyncDir : undefined });
		syncSweep();
		show();
	});

	pi.events.on(COMPLETE, (data) => {
		const d = record(data);
		const id = d && (typeof d.runId === "string" ? d.runId : d.id);
		if (typeof id !== "string" || !runs.delete(id)) return;
		syncSweep();
		show();
	});

	pi.on("session_start", (_event, ctx) => {
		sessionId = ctx.sessionManager.getSessionId();
		ui = ctx.hasUI ? ctx.ui : undefined;
		show();
	});

	pi.on("session_shutdown", () => {
		ui = undefined;
		runs.clear();
		stopSweep();
	});
}
