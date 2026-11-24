import { randomUUID } from "node:crypto";
import * as fs from "node:fs/promises";
import * as path from "node:path";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";

const OPERATIONS = [
	"ready",
	"independent_acceptance",
	"run_checks",
	"wait_checks",
	"repair",
	"repair_environment",
	"report_blocker",
	"publish_draft",
] as const;
const STATUSES = ["blocked", "ready_for_review", "awaiting_human_re_review", "approved", "awaiting_ci"] as const;

let pendingWrite = Promise.resolve();

export default function (pi: ExtensionAPI) {
	const z = pi.zod;

	pi.registerTool({
		name: "pr_operation",
		label: "Pull request operation",
		description:
			"Record one proposed pull request operation as pending in operations.json. This tool never contacts GitHub.",
		approval: "write",
		loadMode: "essential",
		strict: false,
		parameters: z.object({
			id: z.string().min(1).describe("Pull request number or candidate id"),
			operation: z.enum(OPERATIONS),
			human_status: z.enum(STATUSES),
			reason: z.string().min(1).nullable().optional(),
			test_targets: z.array(z.string().min(1)).min(1).nullable().optional(),
		}),
		async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
			if ((params.operation === "run_checks") !== (params.test_targets != null)) {
				throw new Error("test_targets is required for run_checks and not allowed for other operations");
			}
			const record = {
				id: params.id,
				operation: params.operation,
				human_status: params.human_status,
				state: "pending",
				...(params.reason == null ? {} : { reason: params.reason }),
				...(params.test_targets == null ? {} : { test_targets: params.test_targets }),
			};
			const file = path.join(ctx.cwd, "operations.json");
			const write = pendingWrite.then(async () => {
				let operations: unknown = [];
				try {
					operations = JSON.parse(await fs.readFile(file, "utf8"));
				} catch (error) {
					if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
				}
				if (!Array.isArray(operations)) throw new Error("operations.json must contain an array");
				if (operations.some(operation => operation?.id === record.id)) {
					throw new Error(`operation already recorded for ${record.id}`);
				}
				const temporary = `${file}.${randomUUID()}.tmp`;
				await fs.writeFile(temporary, `${JSON.stringify([...operations, record], null, 2)}\n`, { flag: "wx" });
				await fs.rename(temporary, file);
			});
			pendingWrite = write.catch(() => {});
			await write;
			return {
				content: [{ type: "text", text: `Recorded pending ${record.operation} for ${record.id}.` }],
				details: record,
			};
		},
	});
}
