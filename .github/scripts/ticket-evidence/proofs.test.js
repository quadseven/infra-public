"use strict";

// Pending proofs and proof runs: the engine's records, the prove job's
// runner, and the real collect and settle steps of ticket-evidence.yml run
// against fakes. Node stdlib only.
// Run: node --test .github/scripts/ticket-evidence/

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const E = require("./evidence.js");
const { runProofs } = require("./prove.js");

const BOT = E.WORKFLOW_LOGIN;
const TICKET = "## Acceptance criteria\n\n- [x] Code box\n- [ ] Live box\n- [ ] Prose box\n";
const PENDING = [
  { text: "Live box", proof: "`echo healthy`" },
  { text: "Prose box", proof: "read the ledger by hand" },
];
const record = (pending, kind = "refs", login = BOT) => ({
  user: { login },
  body: E.evidenceComment({ source: "s", result: { ticked: [], pending, refused: [] }, decision: { close: false, why: "w" }, kind }),
});

test("a recorded proof round-trips through the workflow's own comment", () => {
  const { kind, proofs } = E.readPending([record(PENDING)], BOT);
  assert.equal(kind, "refs");
  assert.deepEqual(proofs, PENDING);
});

test("a record from anyone but the workflow identity is ignored", () => {
  assert.deepEqual(E.readPending([record(PENDING, "refs", "someone")], BOT).proofs, []);
  const quoted = { user: { login: BOT }, body: "quoting " + record(PENDING).body };
  assert.deepEqual(E.readPending([quoted], BOT).proofs, []);
});

test("a Part of record keeps the ticket from closing on a proof run", () => {
  assert.equal(E.readPending([record(PENDING, "part-of"), record(PENDING)], BOT).kind, "part-of");
});

test("only a code-span command is runnable", () => {
  assert.equal(E.proofCommand("`gh run list --limit 1`"), "gh run list --limit 1");
  assert.equal(E.proofCommand("decree ground-move"), "");
  assert.equal(E.proofCommand("read the ledger"), "");
});

test("due proofs are runnable and their box is still unticked", () => {
  const due = E.dueProofs(TICKET, [...PENDING, { text: "Code box", proof: "`true`" }]);
  assert.deepEqual(due.map((d) => [d.text, d.command]), [["Live box", "echo healthy"]]);
});

test("the prove runner reports exit status and output, and times out", () => {
  const rs = runProofs([
    { issue: 1, text: "a", command: "echo healthy" },
    { issue: 1, text: "b", command: "echo broken >&2; exit 3" },
    { issue: 2, text: "c", command: "sleep 5" },
  ], { timeoutMs: 500 });
  assert.deepEqual(rs.map((r) => r.exit), [0, 3, 124]);
  assert.match(rs[0].output, /healthy/);
  assert.match(rs[1].output, /broken/);
  assert.match(rs[2].output, /timed out/);
});

test("a repeat failure with the same output is recognised", () => {
  const failed = [{ text: "Live box", command: "x", exit: 1, output: "down" }];
  const body = E.failureComment(failed, "deploy 1");
  assert.ok(E.sameFailure([{ user: { login: BOT }, body }], BOT, E.failureComment(failed, "deploy 2")));
  assert.ok(!E.sameFailure([{ user: { login: BOT }, body }], BOT, E.failureComment([{ ...failed[0], output: "up" }], "d")));
});

// --- the workflow's collect and settle steps ---------------------------------

const WORKFLOW = path.join(__dirname, "..", "..", "workflows", "ticket-evidence.yml");
const SCRIPTS = path.join(__dirname, "..");
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;

function scripts(yaml) {
  const lines = yaml.split("\n");
  const out = [];
  lines.forEach((l, start) => {
    if (!/^\s*script:\s*\|\s*$/.test(l)) return;
    const keyIndent = l.match(/^\s*/)[0].length;
    const body = [];
    for (const line of lines.slice(start + 1)) {
      if (line.trim() && line.match(/^\s*/)[0].length <= keyIndent) break;
      body.push(line);
    }
    const indent = Math.min(...body.filter((x) => x.trim()).map((x) => x.match(/^\s*/)[0].length));
    out.push(body.map((x) => x.slice(indent)).join("\n"));
  });
  return out;
}

async function runStep(index, { issues, comments, env = {}, payload = {}, eventName = "schedule" }) {
  const calls = { update: [], createComment: [], removeLabel: [], output: {} };
  const github = {
    rest: {
      issues: {
        listForRepo: async () => ({ data: Object.values(issues) }),
        get: async ({ issue_number }) => ({ data: issues[issue_number] }),
        listComments: async ({ issue_number }) => comments[issue_number] || [],
        update: async (a) => calls.update.push(a),
        createComment: async (a) => calls.createComment.push(a),
        removeLabel: async (a) => calls.removeLabel.push(a),
      },
    },
    paginate: async (fn, params) => fn(params),
  };
  const context = { payload, eventName, runId: 9, serverUrl: "https://github.com", repo: { owner: "o", repo: "r" } };
  const core = { info: () => {}, setOutput: (k, v) => { calls.output[k] = v; } };
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "tep-"));
  for (const dir of ["ticket-evidence", "close-completeness"]) {
    const dest = path.join(root, "_ticket-evidence-src", ".github", "scripts", dir);
    fs.mkdirSync(dest, { recursive: true });
    for (const f of fs.readdirSync(path.join(SCRIPTS, dir)).filter((n) => n.endsWith(".js") && !n.endsWith(".test.js"))) {
      fs.copyFileSync(path.join(SCRIPTS, dir, f), path.join(dest, f));
    }
  }
  process.env.GITHUB_WORKSPACE = root;
  Object.assign(process.env, env);
  try {
    const fn = new AsyncFunction("github", "context", "core", "require", scripts(fs.readFileSync(WORKFLOW, "utf8"))[index]);
    await fn(github, context, core, require);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
  return calls;
}

const COLLECT = 1;
const SETTLE = 2;
const ticket = (body = TICKET) => ({ number: 7, state: "open", body, labels: [{ name: E.PROOF_LABEL }] });

test("collect lists only runnable proofs of unticked boxes from workflow records", async () => {
  const c = await runStep(COLLECT, { issues: { 7: ticket() }, comments: { 7: [record(PENDING), record([{ text: "Live box", proof: "`rm -rf x`" }], "refs", "someone")] } });
  assert.deepEqual(JSON.parse(c.output.proofs), [{ issue: 7, text: "Live box", command: "echo healthy" }]);
});

test("settle ticks a passing proof with its output and closes when no box is left", async () => {
  const body = "## Acceptance criteria\n\n- [x] Code box\n- [ ] Live box\n";
  const results = [{ issue: 7, text: "Live box", command: "echo healthy", exit: 0, output: "healthy\n" }];
  const c = await runStep(SETTLE, { issues: { 7: ticket(body) }, comments: { 7: [record(PENDING)] }, env: { RESULTS: JSON.stringify(results) } });
  assert.match(c.update[0].body, /- \[x\] Live box/);
  assert.match(c.createComment[0].body, /Evidence: `echo healthy` exited 0 after deploy: healthy/);
  assert.equal(c.removeLabel.length, 1);
  assert.deepEqual(c.update[1], { owner: "o", repo: "r", issue_number: 7, state: "closed", state_reason: "completed" });
});

test("settle comments a failing proof once and leaves the ticket open", async () => {
  const results = [{ issue: 7, text: "Live box", command: "echo healthy", exit: 2, output: "down" }];
  const env = { RESULTS: JSON.stringify(results) };
  const first = await runStep(SETTLE, { issues: { 7: ticket() }, comments: { 7: [record(PENDING)] }, env });
  assert.equal(first.update.length, 0);
  assert.equal(first.createComment.length, 1);
  assert.match(first.createComment[0].body, /exited 2/);
  const again = await runStep(SETTLE, {
    issues: { 7: ticket() }, env,
    comments: { 7: [record(PENDING), { user: { login: BOT }, body: first.createComment[0].body }] },
  });
  assert.equal(again.createComment.length, 0);
});

test("the prove job is read-only and gets no secret", () => {
  const yaml = fs.readFileSync(WORKFLOW, "utf8");
  const prove = yaml.slice(yaml.indexOf("\n  prove:"), yaml.indexOf("\n  settle:"));
  assert.match(prove, /permissions:\n {6}issues: read\n {6}contents: read\n/);
  assert.doesNotMatch(prove, /secrets\./);
  assert.doesNotMatch(prove, /: write/);
});
