import * as os from "node:os";
import * as path from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { duration, exitMessage, type Job, startedMessage, startJob, stopJob } from "./jobs.ts";

type Entry = { job: Job; session: string };
type Registry = {
	next: number;
	jobs: Map<string, Entry>;
	notifiers: Map<string, (text: string, job: Job) => void>;
	pending: Map<string, { text: string; job: Job }[]>;
};

const KEY = Symbol.for("bg-bash.registry");

function registry(): Registry {
	const g = globalThis as unknown as Record<symbol, Registry | undefined>;
	g[KEY] ??= { next: 1, jobs: new Map(), notifiers: new Map(), pending: new Map() };
	return g[KEY]!;
}

function deliver(reg: Registry, session: string, text: string, job: Job) {
	const notify = reg.notifiers.get(session);
	if (notify) {
		try {
			notify(text, job);
			return;
		} catch {}
	}
	const queue = reg.pending.get(session) ?? [];
	queue.push({ text, job });
	reg.pending.set(session, queue);
}

function text(t: string) {
	return { content: [{ type: "text" as const, text: t }], details: {} };
}

export default function (pi: ExtensionAPI) {
	const reg = registry();
	let session = "";
	let ui: ExtensionContext["ui"] | undefined;

	const showRunning = () => {
		const running = [...reg.jobs.values()].filter((e) => e.session === session && e.job.endedAt === undefined).length;
		try {
			ui?.setStatus("bg-bash", running ? ui.theme.fg("dim", `${running} bg`) : undefined);
		} catch {
			ui = undefined;
		}
	};

	const notify = (content: string, job: Job) =>
		pi.sendMessage(
			{ customType: "bg-bash", content, display: true, details: { id: job.id, code: job.code, output: job.output } },
			{ triggerTurn: true, deliverAs: "followUp" },
		);

	pi.on("session_start", (_event, ctx) => {
		session = ctx.sessionManager.getSessionFile() ?? `ephemeral-${process.pid}`;
		reg.notifiers.set(session, notify);
		ui = ctx.hasUI ? ctx.ui : undefined;
		showRunning();
		const queued = reg.pending.get(session) ?? [];
		reg.pending.delete(session);
		for (const q of queued) deliver(reg, session, q.text, q.job);
	});

	pi.on("session_shutdown", (event) => {
		if (reg.notifiers.get(session) === notify) reg.notifiers.delete(session);
		ui = undefined;
		if (event.reason !== "quit") return;
		for (const [id, e] of reg.jobs) {
			if (e.session === session && e.job.endedAt === undefined) stopJob(e.job);
			if (e.session === session) reg.jobs.delete(id);
		}
	});

	pi.registerTool({
		name: "bash_background",
		label: "Background Bash",
		description:
			"Run a bash command in the background, the equivalent of Claude Code's Bash run_in_background. Returns at once with a job id and the file its output goes to; when the command exits, its exit code and last lines arrive as a message that starts a new turn. No timeout: it runs until it exits or is stopped with bash_background_jobs.",
		promptSnippet: "Run a long bash command in the background; its exit wakes you with a message",
		promptGuidelines: [
			"When a skill says to run a command with the Bash tool's run_in_background, run it with bash_background, then end the turn unless other work remains; never poll, sleep or wait for it.",
			"Read a bash_background job's output file with read when you need more than the lines its exit message shows.",
		],
		parameters: Type.Object({
			command: Type.String({ description: "The bash command to run" }),
			description: Type.Optional(Type.String({ description: "A few words saying what it does" })),
		}),
		async execute(_id, params, _signal, _onUpdate, ctx) {
			const id = `bg${reg.next++}`;
			const sid = ctx.sessionManager.getSessionId();
			const file = ctx.sessionManager.getSessionFile();
			const env: NodeJS.ProcessEnv = { ...process.env, PI_SESSION_ID: sid };
			if (file) env.PI_SESSION_FILE = file;
			if (ctx.model) {
				env.PI_PROVIDER = ctx.model.provider;
				env.PI_MODEL = ctx.model.id;
			}
			const owner = session || file || `ephemeral-${process.pid}`;
			const job = startJob({
				id,
				command: params.command,
				description: params.description,
				cwd: ctx.cwd,
				env,
				dir: path.join(os.tmpdir(), "pi-bg-bash", sid),
				onExit: (j) => {
					deliver(reg, owner, exitMessage(j), j);
					showRunning();
				},
			});
			reg.jobs.set(id, { job, session: owner });
			showRunning();
			return text(startedMessage(job));
		},
	});

	pi.registerTool({
		name: "bash_background_jobs",
		label: "Background Jobs",
		description:
			"List this session's bash_background jobs with their state and output file, or stop one by id (its whole process group gets SIGTERM).",
		parameters: Type.Object({
			stop: Type.Optional(Type.String({ description: "The id of a job to stop, such as bg1" })),
		}),
		async execute(_id, params) {
			const mine = [...reg.jobs.values()].filter((e) => e.session === session).map((e) => e.job);
			if (params.stop) {
				const job = mine.find((j) => j.id === params.stop);
				if (!job) return text(`No job ${params.stop} in this session.`);
				return text(stopJob(job) ? `Sent SIGTERM to ${job.id}; its exit arrives as a message.` : `${job.id} has already ended.`);
			}
			if (!mine.length) return text("No background jobs in this session.");
			const now = Date.now();
			return text(
				mine
					.map((j) => {
						const state =
							j.endedAt === undefined
								? `running ${duration(now - j.startedAt)}`
								: j.signal
									? `killed by ${j.signal}`
									: `exited ${j.code}`;
						return `${j.id} ${state} · ${j.description} · ${j.output}`;
					})
					.join("\n"),
			);
		},
	});
}
