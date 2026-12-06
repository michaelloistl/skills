import * as fs from "node:fs";
import * as path from "node:path";
import { type ExtensionAPI, getAgentDir } from "@earendil-works/pi-coding-agent";

const PREFIX = "anthropic-ratelimit-unified-";
const WINDOWS = { five_hour: "5h", seven_day: "7d" } as const;

function writeAtomic(file: string, data: unknown) {
	fs.mkdirSync(path.dirname(file), { recursive: true });
	const tmp = `${file}.${process.pid}.tmp`;
	fs.writeFileSync(tmp, JSON.stringify(data));
	fs.renameSync(tmp, file);
}

export function rateLimits(headers: Record<string, string>) {
	const h = Object.fromEntries(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), v]));
	const out: Record<string, { used_percentage: number; resets_at: number }> = {};
	for (const [name, abbr] of Object.entries(WINDOWS)) {
		const used = Number.parseFloat(h[`${PREFIX}${abbr}-utilization`] ?? "");
		const resets = Number.parseInt(h[`${PREFIX}${abbr}-reset`] ?? "", 10);
		if (Number.isFinite(used)) out[name] = { used_percentage: used * 100, resets_at: Number.isFinite(resets) ? resets : 0 };
	}
	return Object.keys(out).length ? out : null;
}

export default function (pi: ExtensionAPI) {
	const dir = getAgentDir();
	const pidFile = path.join(dir, "pids", `${process.pid}.json`);

	pi.on("session_start", (_event, ctx) => {
		const sessionFile = ctx.sessionManager.getSessionFile();
		if (!sessionFile) return;
		try {
			writeAtomic(pidFile, { sessionId: ctx.sessionManager.getSessionId(), sessionFile, cwd: ctx.cwd, pid: process.pid });
		} catch {}
	});

	pi.on("session_shutdown", () => {
		try {
			fs.rmSync(pidFile, { force: true });
		} catch {}
	});

	pi.on("after_provider_response", (event) => {
		const limits = event.status < 400 ? rateLimits(event.headers ?? {}) : null;
		if (!limits) return;
		try {
			writeAtomic(path.join(dir, "rate-limits.json"), { rate_limits: limits, at: Date.now() / 1000 });
		} catch {}
	});
}
