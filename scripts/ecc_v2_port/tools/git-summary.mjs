// Adapted from ECC 2.2.3 (Affaan Mustafa / ECC contributors, MIT).
/**
 * ECC Custom Tool: Git Summary
 *
 * Returns branch/status/log/diff details for the active repository.
 */
import { execFileSync } from "child_process";
// Conservative subset of git's allowed ref-name characters. Rejects shell
// metacharacters and option-like leading `-` so a model-supplied baseBranch
// cannot inject into the shell command line built below.
const SAFE_GIT_REF = /^[A-Za-z0-9._/-]+$/;
function isSafeRef(ref) {
    if (typeof ref !== "string" || ref.length === 0 || ref.length > 200)
        return false;
    if (!SAFE_GIT_REF.test(ref))
        return false;
    if (ref.startsWith("-") || ref.startsWith(".") || ref.startsWith("/"))
        return false;
    if (ref.includes("..") || ref.includes("//"))
        return false;
    return true;
}
function isSafeDepth(value) {
    return typeof value === "number" && Number.isInteger(value) && value > 0 && value <= 1000;
}
const gitSummaryTool = ({
    description: "Generate git summary with branch, status, recent commits, and optional diff stats.",
    input: {
        "type": "object",
        "properties": {
            "depth": {
                "description": "Number of recent commits to include (default: 5)",
                "type": "number"
            },
            "includeDiff": {
                "description": "Include diff stats against base branch (default: true)",
                "type": "boolean"
            },
            "baseBranch": {
                "description": "Base branch for diff comparison (default: main)",
                "type": "string"
            }
        },
        "required": [],
        "additionalProperties": false
    },
    async execute(args, context) {
        const cwd = context.worktree || context.directory;
        const depth = isSafeDepth(args.depth) ? args.depth : 5;
        const includeDiff = args.includeDiff ?? true;
        const baseBranch = args.baseBranch ?? "main";
        const result = {
            branch: runArgs(["branch", "--show-current"], cwd) || "unknown",
            status: runArgs(["status", "--short"], cwd) || "clean",
            log: runArgs(["log", "--oneline", `-${depth}`], cwd) || "no commits found",
        };
        if (includeDiff) {
            result.stagedDiff = runArgs(["diff", "--cached", "--no-ext-diff", "--no-textconv", "--stat"], cwd) || "";
            result.branchDiff = isSafeRef(baseBranch)
                ? runArgs(["diff", `${baseBranch}...HEAD`, "--no-ext-diff", "--no-textconv", "--stat"], cwd) ||
                    `unable to diff against ${baseBranch}`
                : `unable to diff against ${baseBranch} (invalid ref)`;
        }
        return JSON.stringify(result);
    },
});
export default gitSummaryTool;
function runArgs(args, cwd) {
    try {
        return execFileSync("git", ["--no-pager", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", ...args], { cwd, timeout: 3000, maxBuffer: 1024 * 1024, encoding: "utf-8", stdio: ["ignore", "pipe", "pipe"] }).trim();
    }
    catch {
        return "";
    }
}
