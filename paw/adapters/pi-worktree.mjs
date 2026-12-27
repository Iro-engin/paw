import { lstatSync, realpathSync } from "node:fs";
import { basename, dirname, relative, resolve, sep } from "node:path";

function canonical(path) {
  try {
    lstatSync(path);
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    return resolve(canonical(dirname(path)), basename(path));
  }
  return realpathSync(path);
}

export default function (pi) {
  const protectedFiles = new Set(JSON.parse(process.env.PAW_OWNER_FILES));
  const testPaths = JSON.parse(process.env.PAW_TEST_PATHS ?? "[]").map((p) => new RegExp(p));
  pi.on("tool_call", (event, ctx) => {
    if (!["read", "grep", "find", "ls", "edit", "write"].includes(event.toolName)) {
      return { block: true, reason: "PAW exposes worktree file tools only." };
    }
    try {
      const root = realpathSync(ctx.cwd);
      const path = canonical(resolve(root, event.input.path ?? "."));
      const within = relative(root, path);
      const parts = within.toLowerCase().split(sep);
      if (within === ".." || within.startsWith(`..${sep}`) || parts.some(
        (name) => name === ".git" || name === "secrets" || name === "credentials" || name === ".env" || name.startsWith(".env."),
      )) {
        return { block: true, reason: "That path is outside the assigned worktree or contains credentials." };
      }
      if (["edit", "write"].includes(event.toolName) && protectedFiles.has(basename(path).toLowerCase())) {
        return { block: true, reason: "Propose changes to owner instructions in the task result." };
      }
      if (["edit", "write"].includes(event.toolName) && testPaths.length && !testPaths.some((p) => p.test(within))) {
        return { block: true, reason: "The RED stage may write only the configured test paths." };
      }
      event.input.path = path;
    } catch {
      return { block: true, reason: "PAW could not resolve that worktree path." };
    }
  });
}
