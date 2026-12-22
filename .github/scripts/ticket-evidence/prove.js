"use strict";

// Runs the due `Proof:` commands of the ticket evidence workflow's prove job,
// each only if it has a read-only shape (evidence.js commandShape), without a
// shell.
//
// The job holds one credential, the workflow token scoped to `issues: read`
// and `contents: read`, and no repository secret. Only a `gh` proof gets that
// token in its environment, because `gh` needs it to read; curl and the DNS
// tools run with PATH and HOME alone. The token value is also scrubbed from
// every output before it can reach a comment. Each command runs once, as argv
// with no shell, with a timeout; its exit status is the verdict (0 passes) and
// the end of its output is the evidence.
//
// Input: PROOFS, a JSON array of {issue, text, command}. Output: a JSON array
// of {issue, text, command, exit, output}, written to GITHUB_OUTPUT as
// `results` when that is set, else printed.

const { spawnSync } = require("child_process");
const { commandShape } = require("./evidence.js");
const crypto = require("crypto");
const fs = require("fs");

const TIMEOUT_MS = 60_000;
const OUTPUT_CAP = 4000;

/** The environment for one proof: the token only for gh, nothing else inherited. */
function proofEnv(prog, env = process.env) {
  const base = { PATH: env.PATH || "/usr/bin:/bin", HOME: env.HOME || "/tmp" };
  if (prog !== "gh") return base;
  const out = { ...base, GH_PROMPT_DISABLED: "1" };
  if (env.GH_TOKEN) out.GH_TOKEN = env.GH_TOKEN;
  if (env.GH_REPO) out.GH_REPO = env.GH_REPO;
  return out;
}

/** Output with the token value, if it ever appears, replaced. */
function scrub(output, token = process.env.GH_TOKEN) {
  const text = String(output || "");
  return token && token.length >= 8 ? text.split(token).join("***") : text;
}

function defaultRun(command, timeoutMs) {
  // No shell: the command is re-checked here and run as plain argv, so a
  // record that slipped past every earlier check still cannot chain, pipe,
  // redirect or substitute.
  const shape = commandShape(command);
  if (!shape.ok) return { exit: 126, output: `refused: ${shape.why}` };
  const [prog, ...args] = shape.argv;
  const r = spawnSync(prog, args, {
    env: proofEnv(prog),
    encoding: "utf8",
    timeout: timeoutMs,
    maxBuffer: 4 * 1024 * 1024,
    stdio: ["ignore", "pipe", "pipe"],
  });
  const output = `${r.stdout || ""}${r.stderr || ""}`;
  // The command never ran, which is not a verdict on the box: say why.
  if (r.error && r.error.code === "ENOENT") return { exit: 127, output: `${prog} is not installed on this runner` };
  if (r.error && r.error.code === "ETIMEDOUT") return { exit: 124, output: `${output}\n(timed out after ${timeoutMs / 1000}s)` };
  return { exit: r.status === null ? 1 : r.status, output };
}

/**
 * @param {Array<{issue: number, text: string, command: string}>} proofs
 * @param {{timeoutMs?: number, run?: Function}} [opts]
 */
function runProofs(proofs, { timeoutMs = TIMEOUT_MS, run = defaultRun } = {}) {
  return (proofs || []).map((p) => {
    const { exit, output } = run(p.command, timeoutMs);
    const out = String(output || "");
    const clean = scrub(out);
    return { ...p, exit, output: clean.length > OUTPUT_CAP ? clean.slice(-OUTPUT_CAP) : clean };
  });
}

function main() {
  const proofs = JSON.parse(process.env.PROOFS || "[]");
  const results = JSON.stringify(runProofs(proofs));
  const file = process.env.GITHUB_OUTPUT;
  if (!file) {
    process.stdout.write(results + "\n");
    return;
  }
  const delim = `EOF_${crypto.randomBytes(8).toString("hex")}`;
  fs.appendFileSync(file, `results<<${delim}\n${results}\n${delim}\n`);
  for (const r of JSON.parse(results)) {
    process.stdout.write(`#${r.issue} exit ${r.exit}: ${r.command}\n`);
  }
}

if (require.main === module) main();

module.exports = { main, runProofs, proofEnv, scrub };
