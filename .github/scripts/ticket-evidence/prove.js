"use strict";

// Runs the due `Proof:` commands of the ticket evidence workflow's prove job.
//
// The job that runs this holds a read-only token and no secrets: a proof is a
// read-only probe, and nothing it runs can write through this job. Each
// command runs once under bash with a timeout; its exit status is the verdict
// (0 passes) and the end of its output is the evidence.
//
// Input: PROOFS, a JSON array of {issue, text, command}. Output: a JSON array
// of {issue, text, command, exit, output}, written to GITHUB_OUTPUT as
// `results` when that is set, else printed.

const { spawnSync } = require("child_process");
const crypto = require("crypto");
const fs = require("fs");

const TIMEOUT_MS = 60_000;
const OUTPUT_CAP = 4000;

function defaultRun(command, timeoutMs) {
  const r = spawnSync("bash", ["-c", command], {
    encoding: "utf8",
    timeout: timeoutMs,
    maxBuffer: 4 * 1024 * 1024,
    stdio: ["ignore", "pipe", "pipe"],
  });
  const output = `${r.stdout || ""}${r.stderr || ""}`;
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
    return { ...p, exit, output: out.length > OUTPUT_CAP ? out.slice(-OUTPUT_CAP) : out };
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

module.exports = { runProofs };
