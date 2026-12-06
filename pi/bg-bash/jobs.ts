import { spawn } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";

export type Job = {
	id: string;
	command: string;
	description: string;
	cwd: string;
	output: string;
	pid: number;
	startedAt: number;
	endedAt?: number;
	code?: number | null;
	signal?: string | null;
};

export type Start = {
	id: string;
	command: string;
	description?: string;
	cwd: string;
	dir: string;
	env?: NodeJS.ProcessEnv;
	shell?: string;
	onExit: (job: Job) => void;
};

export function startJob(opts: Start): Job {
	fs.mkdirSync(opts.dir, { recursive: true });
	const output = path.join(opts.dir, `${opts.id}.log`);
	const fd = fs.openSync(output, "a");
	let child;
	try {
		child = spawn(opts.shell ?? "/bin/bash", ["-c", opts.command], {
			cwd: opts.cwd,
			env: opts.env ?? process.env,
			detached: true,
			stdio: ["ignore", fd, fd],
		});
	} finally {
		fs.closeSync(fd);
	}
	const job: Job = {
		id: opts.id,
		command: opts.command,
		description: opts.description || opts.command,
		cwd: opts.cwd,
		output,
		pid: child.pid ?? -1,
		startedAt: Date.now(),
	};
	let done = false;
	const finish = (code: number | null, signal: string | null) => {
		if (done) return;
		done = true;
		job.endedAt = Date.now();
		job.code = code;
		job.signal = signal;
		opts.onExit(job);
	};
	child.on("error", (err) => {
		fs.appendFileSync(output, `\n${err.message}\n`);
		finish(127, null);
	});
	child.on("exit", (code, signal) => finish(code, signal));
	child.unref();
	return job;
}

export function stopJob(job: Job, signal: NodeJS.Signals = "SIGTERM"): boolean {
	if (job.endedAt !== undefined || job.pid <= 0) return false;
	try {
		process.kill(-job.pid, signal);
		return true;
	} catch {
		return false;
	}
}

export function tail(file: string, lines = 20, maxBytes = 4000): string {
	let data: string;
	try {
		const fd = fs.openSync(file, "r");
		try {
			const size = fs.fstatSync(fd).size;
			const start = Math.max(0, size - maxBytes * 4);
			const buf = Buffer.alloc(size - start);
			fs.readSync(fd, buf, 0, buf.length, start);
			data = buf.toString("utf8");
		} finally {
			fs.closeSync(fd);
		}
	} catch {
		return "";
	}
	const kept = data.replace(/\s+$/, "").split("\n").slice(-lines).join("\n");
	return kept.length > maxBytes ? kept.slice(-maxBytes) : kept;
}

export function duration(ms: number): string {
	const s = Math.round(ms / 1000);
	if (s < 60) return `${s}s`;
	const m = Math.floor(s / 60);
	return m < 60 ? `${m}m${s % 60 ? ` ${s % 60}s` : ""}` : `${Math.floor(m / 60)}h ${m % 60}m`;
}

export function exitMessage(job: Job): string {
	const how = job.signal ? `was killed by ${job.signal}` : `exited with code ${job.code}`;
	const took = duration((job.endedAt ?? Date.now()) - job.startedAt);
	const last = tail(job.output);
	return [
		`Background command ${job.id} ${how} after ${took}: ${job.description}`,
		`Its full output is in ${job.output}.`,
		last ? `Last lines:\n${last}` : "It printed nothing.",
	].join("\n");
}

export function startedMessage(job: Job): string {
	return [
		`Started background command ${job.id} (pid ${job.pid}): ${job.description}`,
		`Its output goes to ${job.output}.`,
		"Its exit arrives as a message that starts a turn. Don't poll or sleep for it: end your turn unless other work remains.",
	].join("\n");
}
