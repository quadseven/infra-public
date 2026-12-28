"use strict";

// Pending proofs and proof runs: the engine's records, the prove job's
// runner, and the real collect and settle steps of ticket-evidence.yml run
// against fakes. Node stdlib only.
// Run: node --test .github/scripts/ticket-evidence/

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { spawnSync } = require("node:child_process");
const E = require("./evidence.js");
const { runProofs, defaultRun, defaultLookup, isPublicIp, prepareCurlArgs, proofEnv, scrub } = require("./prove.js");

const BOT = E.WORKFLOW_LOGIN;
const TICKET = "## Acceptance criteria\n\n- [x] Code box\n- [ ] Live box\n- [ ] Prose box\n";
const PENDING = [
  { text: "Live box", proof: "`dig +short example.com`" },
  { text: "Prose box", proof: "read the ledger by hand" },
];
const record = (pending, kind = "refs", login = BOT, type = "Bot") => ({
  user: { login, type },
  body: E.evidenceComment({ source: "s", result: { ticked: [], pending, refused: [] }, decision: { close: false, why: "w" }, kind }),
});

test("a recorded proof round-trips through the workflow's own comment", () => {
  const { kind, proofs } = E.readPending([record(PENDING)], BOT);
  assert.equal(kind, "proven", "a record from a Refs link still lets the proof run close");
  assert.deepEqual(proofs, PENDING);
});

test("a record from anyone but the workflow identity is ignored", () => {
  assert.deepEqual(E.readPending([record(PENDING, "refs", "someone")], BOT).proofs, []);
  const quoted = { user: { login: BOT, type: "Bot" }, body: "quoting " + record(PENDING).body };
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
  assert.deepEqual(due.map((d) => [d.text, d.command]), [["Live box", "dig +short example.com"]]);
});

test("the prove runner runs argv with no shell, reports exit status, and times out", () => {
  const seen = [];
  const run = (command) => { seen.push(command); return { exit: 0, output: "ok" }; };
  assert.equal(runProofs([{ issue: 1, text: "a", command: "dig +short example.com" }], { run })[0].exit, 0);
  const rs = runProofs([
    { issue: 1, text: "b", command: "dig +short example.com; touch /tmp/pwned" },
    { issue: 1, text: "c", command: "bash -c id" },
  ]);
  assert.deepEqual(rs.map((r) => r.exit), [126, 126]);
  assert.match(rs[0].output, /refused: shell syntax/);
  assert.match(rs[1].output, /refused: bash is not a read-only proof program/);
});

test("a repeat failure with the same output is recognised", () => {
  const failed = [{ text: "Live box", command: "x", exit: 1, output: "down" }];
  const body = E.failureComment(failed, "deploy 1");
  assert.ok(E.sameFailure([{ user: { login: BOT, type: "Bot" }, body }], BOT, E.failureComment(failed, "deploy 2")));
  assert.ok(!E.sameFailure([{ user: { login: BOT, type: "Bot" }, body }], BOT, E.failureComment([{ ...failed[0], output: "up" }], "d")));
});

// --- the workflow's collect and settle steps ---------------------------------

const WORKFLOW = path.join(__dirname, "..", "..", "workflows", "ticket-evidence.yml");
const SCRIPTS = path.join(__dirname, "..");
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;

/** One job's text, from its key to the next job's. */
function jobText(name) {
  const lines = fs.readFileSync(WORKFLOW, "utf8").split("\n");
  const start = lines.indexOf(`  ${name}:`);
  assert.notEqual(start, -1, `no ${name} job in the workflow`);
  const end = lines.findIndex((l, i) => i > start && /^ {2}[\w-]+:\s*$/.test(l));
  return lines.slice(start, end === -1 ? lines.length : end).join("\n");
}

/** The block scalars under one key (`script` or `run`), dedented. */
function scripts(yaml, key = "script") {
  const lines = yaml.split("\n");
  const opener = new RegExp(`^\\s*${key}:\\s*\\|\\s*$`);
  const out = [];
  lines.forEach((l, start) => {
    if (!opener.test(l)) return;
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

async function runStep(job, { issues = {}, comments = {}, env = {}, payload = {}, eventName = "schedule" }) {
  const calls = { update: [], create: [], createComment: [], updateComment: [], removeLabel: [], output: {} };
  const github = {
    rest: {
      issues: {
        listForRepo: async () => ({ data: Object.values(issues) }),
        get: async ({ issue_number }) => ({ data: issues[issue_number] }),
        listComments: async ({ issue_number }) => comments[issue_number] || [],
        update: async (a) => calls.update.push(a),
        create: async (a) => { calls.create.push(a); return { data: { number: 90, html_url: "https://github.com/o/r/issues/90" } }; },
        createComment: async (a) => calls.createComment.push(a),
        updateComment: async (a) => calls.updateComment.push(a),
        removeLabel: async (a) => calls.removeLabel.push(a),
      },
    },
    // The real paginate returns the items, not the page around them.
    paginate: async (fn, params) => { const r = await fn(params); return Array.isArray(r) ? r : r.data; },
  };
  const context = { payload, eventName, runId: 9, serverUrl: "https://github.com", repo: { owner: "o", repo: "r" } };
  const core = { info: () => {}, warning: () => {}, setOutput: (k, v) => { calls.output[k] = v; } };
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "tep-"));
  for (const dir of ["ticket-evidence", "close-completeness"]) {
    const dest = path.join(root, "_ticket-evidence-src", ".github", "scripts", dir);
    fs.mkdirSync(dest, { recursive: true });
    for (const f of fs.readdirSync(path.join(SCRIPTS, dir)).filter((n) => n.endsWith(".js") && !n.endsWith(".test.js"))) {
      fs.copyFileSync(path.join(SCRIPTS, dir, f), path.join(dest, f));
    }
  }
  process.env.GITHUB_WORKSPACE = root;
  const before = { ...process.env };
  Object.assign(process.env, env);
  try {
    const fn = new AsyncFunction("github", "context", "core", "require", scripts(jobText(job))[0]);
    await fn(github, context, core, require);
  } finally {
    for (const k of Object.keys(env)) {
      if (k in before) process.env[k] = before[k]; else delete process.env[k];
    }
    fs.rmSync(root, { recursive: true, force: true });
  }
  return calls;
}

const COLLECT = "collect";
const SETTLE = "settle";
const ticket = (body = TICKET) => ({ number: 7, state: "open", body, labels: [{ name: E.PROOF_LABEL }] });

test("collect lists only runnable proofs of unticked boxes from workflow records", async () => {
  const c = await runStep(COLLECT, { issues: { 7: ticket() }, comments: { 7: [record(PENDING), record([{ text: "Live box", proof: "`rm -rf x`" }], "refs", "someone")] } });
  assert.deepEqual(JSON.parse(c.output.proofs), [{ issue: 7, text: "Live box", command: "dig +short example.com" }]);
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

test("a proof recorded by a merged Refs pull request closes the ticket once it is proven", async () => {
  // The record is the one the engine writes for a Refs link, read back by settle.
  const kind = E.parseLinks("Refs #7", "o/r")[0].kind;
  assert.equal(E.closeDecision({ kind, body: "- [x] Live box\n" }).close, false, "the merge itself does not close");
  const results = [{ issue: 7, text: "Live box", command: "echo healthy", exit: 0, output: "healthy\n" }];
  const c = await runStep(SETTLE, {
    issues: { 7: ticket("## Acceptance criteria\n\n- [x] Code box\n- [ ] Live box\n") },
    comments: { 7: [record(PENDING, kind)] }, env: { RESULTS: JSON.stringify(results) },
  });
  assert.equal(c.update.length, 2);
  assert.equal(c.update[1].state, "closed");
});

test("settle writes a passing proof into the living comment, and a failing one still posts its own", async () => {
  const body = "## Acceptance criteria\n\n- [ ] Live box\n- [ ] Second box\n";
  const pending = [{ text: "Live box", proof: "`dig +short example.com`" }, { text: "Second box", proof: "`dig +short example.org`" }];
  const results = [
    { issue: 7, text: "Live box", command: "dig +short example.com", exit: 0, output: "192.0.2.1\n" },
    { issue: 7, text: "Second box", command: "dig +short example.org", exit: 9, output: "no answer" },
  ];
  const c = await runStep(SETTLE, { issues: { 7: ticket(body) }, comments: { 7: [{ id: 41, ...record(pending) }] }, env: { RESULTS: JSON.stringify(results) } });
  assert.deepEqual(c.updateComment.map((u) => u.comment_id), [41]);
  assert.match(c.updateComment[0].body, /exited 0 after deploy: 192\.0\.2\.1/);
  assert.deepEqual(E.readPending([{ user: { login: BOT, type: "Bot" }, body: c.updateComment[0].body }], BOT).proofs, pending);
  assert.equal(c.createComment.length, 1);
  assert.match(c.createComment[0].body, /exited 9/);
  assert.equal(c.removeLabel.length, 0, "the second proof is still due");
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
    comments: { 7: [record(PENDING), { user: { login: BOT, type: "Bot" }, body: first.createComment[0].body }] },
  });
  assert.equal(again.createComment.length, 0);
});

test("the prove job holds only read scopes and no repository secret", () => {
  const yaml = fs.readFileSync(WORKFLOW, "utf8");
  const prove = yaml.slice(yaml.indexOf("\n  prove:"), yaml.indexOf("\n  settle:"));
  assert.match(prove, /permissions:\n {6}issues: read\n {6}contents: read\n/);
  assert.doesNotMatch(prove, /secrets\./);
  assert.doesNotMatch(prove, /: write/);
});

// --- the prove job brings its own tools --------------------------------------

test("no shell step of the prove job calls node", () => {
  const job = jobText("prove");
  const runs = [...scripts(job, "run"), ...(job.match(/^\s*(?:- )?run: [^|>].*$/gm) || [])];
  for (const r of runs) assert.doesNotMatch(r, /(^|[\s;&|(])(node|npm|npx)\s/m);
});

test("the prove step runs prove.js inside the pinned script action and sets its results", async () => {
  assert.match(jobText("prove"), /- id: run\n(?: {8}.*\n)*? {8}uses: actions\/github-script@[0-9a-f]{40} # v\d/);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "teo-"));
  const file = path.join(dir, "output");
  const proof = { issue: 7, text: "Live box", command: "bash -c id" };
  try {
    await runStep("prove", { env: { GITHUB_OUTPUT: file, PROOFS: JSON.stringify([proof]) } });
    const [, json] = /^results<<\S+\n(.*)\n/.exec(fs.readFileSync(file, "utf8"));
    assert.deepEqual(JSON.parse(json), [{ ...proof, exit: 126, output: "refused: bash is not a read-only proof program (gh, curl, dig, nslookup, host)" }]);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("a proof whose program is not on the runner says so", () => {
  const before = process.env.PATH;
  process.env.PATH = "/nonexistent";
  try {
    const [r] = runProofs([{ issue: 1, text: "a", command: "gh pr checks 3" }]);
    assert.equal(r.exit, 127);
    assert.match(r.output, /gh is not installed on this runner/);
  } finally {
    process.env.PATH = before;
  }
});

/**
 * Runs the prove job's install step under bash. PATH holds only the tools the
 * step may use and a fake curl that serves a small archive; there is no gh
 * unless the case gives one.
 */
function installGh({ machine = "x86_64", sum, gh = false }) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "teg-"));
  const bin = path.join(root, "bin");
  const exe = (name, body) => fs.writeFileSync(path.join(bin, name), `#!/bin/bash\n${body}\n`, { mode: 0o755 });
  try {
    const step = jobText("prove");
    const install = scripts(step, "run")[0];
    assert.ok(install, "the prove job has no install step");
    const version = /GH_VERSION: "([\d.]+)"/.exec(step)[1];
    fs.mkdirSync(bin);
    for (const t of ["mktemp", "sha256sum", "tar", "gzip"]) {
      fs.symlinkSync(spawnSync("/bin/bash", ["-c", `command -v ${t}`], { encoding: "utf8" }).stdout.trim(), path.join(bin, t));
    }
    exe("uname", `[ "$1" = -s ] && echo Linux || echo ${machine}`);
    if (gh) exe("gh", "echo already here");
    const inner = path.join(root, "src", `gh_${version}_linux_${machine === "x86_64" ? "amd64" : "arm64"}`, "bin");
    fs.mkdirSync(inner, { recursive: true });
    fs.writeFileSync(path.join(inner, "gh"), "#!/bin/bash\necho installed\n", { mode: 0o755 });
    const archive = path.join(root, "gh.tar.gz");
    assert.equal(spawnSync("tar", ["-czf", archive, "-C", path.join(root, "src"), "."]).status, 0);
    const good = spawnSync("sha256sum", [archive], { encoding: "utf8" }).stdout.split(" ")[0];
    const log = path.join(root, "curl.log");
    exe("curl", `echo "$@" >> "${log}"\nwhile [ $# -gt 0 ]; do [ "$1" = -o ] && /bin/cp "${archive}" "$2"; shift; done`);
    const pathFile = path.join(root, "github_path");
    fs.writeFileSync(pathFile, "");
    const r = spawnSync("/bin/bash", ["-e", "-c", install], {
      encoding: "utf8",
      env: { PATH: bin, RUNNER_TEMP: root, GITHUB_PATH: pathFile, GH_VERSION: version,
        SHA256_AMD64: sum || good, SHA256_ARM64: sum || good },
    });
    const added = fs.readFileSync(pathFile, "utf8").trim();
    return {
      status: r.status, out: r.stdout + r.stderr, added,
      fetched: fs.existsSync(log) ? fs.readFileSync(log, "utf8") : "",
      ran: added ? spawnSync(path.join(added, "gh"), { encoding: "utf8" }).stdout : "",
    };
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
}

test("the prove job installs the pinned gh where the runner has none", () => {
  for (const [machine, arch] of [["x86_64", "amd64"], ["aarch64", "arm64"]]) {
    const r = installGh({ machine });
    assert.equal(r.status, 0, r.out);
    assert.match(r.fetched, new RegExp(`linux_${arch}\\.tar\\.gz`));
    assert.equal(r.ran, "installed\n");
  }
});

test("the prove job keeps the runner's own gh and downloads nothing", () => {
  const r = installGh({ gh: true });
  assert.equal(r.status, 0, r.out);
  assert.equal(r.fetched + r.added, "");
});

test("a gh archive with the wrong checksum, or an unpinned machine, stops the prove job", () => {
  const wrong = installGh({ sum: "0".repeat(64) });
  assert.notEqual(wrong.status, 0);
  assert.equal(wrong.added, "");
  const other = installGh({ machine: "riscv64" });
  assert.notEqual(other.status, 0);
  assert.match(other.out, /::error::.*riscv64/);
});

// --- a failed proof run is visible ---------------------------------------------

const DONE = { COLLECT: "success", PROVE: "success", SETTLE: "success" };
const BROKEN = { COLLECT: "success", PROVE: "failure", SETTLE: "skipped" };

test("the first failed proof run opens one issue that links the run and names the job", async () => {
  const c = await runStep("report", { env: BROKEN });
  assert.equal(c.create.length, 1);
  assert.equal(c.update.length, 0);
  assert.match(c.create[0].body, /https:\/\/github\.com\/o\/r\/actions\/runs\/9/);
  assert.match(c.create[0].body, /`prove`: failure/);
  assert.doesNotMatch(c.create[0].body, /`(collect|settle)`:/);
});

test("a later failed run edits that issue, and the next run that finishes closes it", async () => {
  const opened = (await runStep("report", { env: BROKEN })).create[0];
  const issues = { 90: { number: 90, user: { login: BOT, type: "Bot" }, body: opened.body } };
  const again = await runStep("report", { issues, env: { ...BROKEN, PROVE: "cancelled" } });
  assert.equal(again.create.length + again.createComment.length, 0);
  assert.equal(again.update.length, 1);
  assert.equal(again.update[0].issue_number, 90);
  assert.equal(again.update[0].state, undefined);
  assert.match(again.update[0].body, /`prove`: cancelled/);
  const fixed = await runStep("report", { issues, env: DONE });
  assert.equal(fixed.create.length + fixed.createComment.length, 0);
  assert.equal(fixed.update.length, 1);
  assert.equal(fixed.update[0].state, "closed");
  assert.equal(fixed.update[0].state_reason, "completed");
});

test("a finished run with no open report writes nothing, and a copy of the report is not the report", async () => {
  const { body } = (await runStep("report", { env: BROKEN })).create[0];
  const issues = {
    5: { number: 5, user: { login: "someone", type: "User" }, body },
    6: { number: 6, user: { login: BOT, type: "Bot" }, body: `quoting ${body}` },
    8: { number: 8, user: { login: BOT, type: "Bot" }, body, pull_request: {} },
  };
  const c = await runStep("report", { issues, env: DONE });
  assert.equal(c.create.length + c.update.length + c.createComment.length, 0);
});

test("the report job runs after a failed or finished proof run only, and may write issues only", () => {
  const job = jobText("report");
  assert.match(job, /needs: \[collect, prove, settle\]/);
  assert.match(job, /!cancelled\(\)/);
  assert.match(job, /contains\(needs\.\*\.result, 'failure'\)/);
  assert.match(job, /contains\(needs\.\*\.result, 'cancelled'\)/);
  assert.match(job, /needs\.settle\.result == 'success'/);
  assert.match(job, /permissions:\n {6}issues: write\n {4}\S/);
});

test("two proof runs cannot both find no report and open two", () => {
  // A scheduled run and a post-deploy run can overlap: the list and the create
  // are one step only while a single report job runs in the repository.
  assert.match(jobText("report"), /\n {4}concurrency:\n {6}group: ticket-evidence-report\n {6}cancel-in-progress: false\n/);
});

// --- security regressions ------------------------------------------------------

test("an allowed App name matches only a Bot account with the exact [bot] login", () => {
  const allowed = "agent-anthropic-claude-code,agent-spark";
  assert.ok(E.isTrustedAuthor({ login: "agent-anthropic-claude-code[bot]", type: "Bot" }, "NONE", allowed));
  assert.ok(E.isTrustedAuthor({ login: "agent-spark[bot]", type: "Bot" }, "NONE", "agent-spark[bot]"));
  // A person who registered the bare App name is not the App.
  assert.ok(!E.isTrustedAuthor({ login: "agent-anthropic-claude-code", type: "User" }, "NONE", allowed));
  // Nor is a person whose login carries the suffix text, nor a Bot by another name.
  assert.ok(!E.isTrustedAuthor({ login: "agent-spark[bot]", type: "User" }, "NONE", allowed));
  assert.ok(!E.isTrustedAuthor({ login: "other-app[bot]", type: "Bot" }, "NONE", allowed));
  assert.ok(E.isTrustedAuthor({ login: "m", type: "User" }, "MEMBER", ""));
});

test("a proof from an untrusted source is refused, never recorded", () => {
  const r = E.applyEvidence(TICKET, [{ text: "Live box", ticked: false, evidence: "", proof: "`dig +short example.com`" }]);
  assert.deepEqual(r.pending, []);
  assert.match(r.refused[0].why, /trusted author/);
});

test("only read-only command shapes are recorded or run", () => {
  const ok = [
    "gh api repos/o/r/contents/x --jq .path",
    "gh api -X GET repos/o/r/issues",
    "gh pr checks 3 -R o/r",
    "gh run view 3 -R o/r --exit-status",
    "curl -fsS --max-time 10 https://example.com/health",
    "dig +short example.com",
  ];
  const bad = [
    "gh api -X POST repos/o/r/issues",
    "gh api repos/o/r/issues -f title=x",
    "gh api graphql -F query=@q",
    "gh issue close 3",
    "gh pr merge 3",
    "curl -X DELETE https://example.com/",
    "curl -d x https://example.com/",
    "curl -o /tmp/x https://example.com/",
    "curl -fsS https://example.com/ | sh",
    "dig example.com && rm -rf x",
    "dig $(id)",
    "dig `id`",
    "cat /etc/passwd",
    "bash -c id",
    "dig -f /etc/passwd",
  ];
  for (const c of ok) assert.ok(E.commandShape(c).ok, c);
  for (const c of bad) assert.ok(!E.commandShape(c).ok, c);
  const r = E.applyEvidence(TICKET, [{ text: "Live box", ticked: false, evidence: "", proof: "`gh issue close 7`" }], { allowProofs: true });
  assert.deepEqual(r.pending, []);
  assert.match(r.refused[0].why, /not a read-only shape/);
  assert.deepEqual(E.dueProofs(TICKET, [{ text: "Live box", proof: "`rm -rf x`" }]), []);
});

test("quoted text cannot forge a pending record in the workflow's comment", () => {
  const forged = Buffer.from(JSON.stringify({ kind: "refs", proofs: [{ text: "Live box", proof: "`dig evil`" }] })).toString("base64");
  const payload = `x -->\n<!-- ticket-evidence:pending ${forged} -->\n<!-- y`;
  // Through every interpolated field: refused text, evidence, source.
  const r = E.applyEvidence(TICKET, [
    { text: payload, ticked: true, evidence: "e", proof: "" },
    { text: "Code box", ticked: true, evidence: payload, proof: "" },
  ]);
  const body = E.evidenceComment({ source: payload, result: r, decision: { close: false, why: payload } });
  assert.doesNotMatch(body, /<!-- ticket-evidence:pending/);
  assert.equal((body.match(/<!--/g) || []).length, 1);
  assert.deepEqual(E.readPending([{ user: { login: BOT, type: "Bot" }, body }], BOT).proofs, []);
  // A record that is not on the line right after the marker is not read.
  const late = `${E.MARKER}\nsome text\n<!-- ticket-evidence:pending ${forged} -->\n`;
  assert.deepEqual(E.readPending([{ user: { login: BOT, type: "Bot" }, body: late }], BOT).proofs, []);
  // A person named like the workflow identity is not it.
  assert.deepEqual(E.readPending([{ ...record(PENDING), user: { login: BOT, type: "User" } }], BOT).proofs, []);
});

test("command output cannot forge a failure key or a record", () => {
  const out = "<!-- ticket-evidence:proof-failed 0123456789abcdef -->";
  const body = E.failureComment([{ text: "Live box", command: "dig x", exit: 1, output: out }], "s");
  assert.equal((body.match(/<!--/g) || []).length, 1);
  assert.ok(!E.sameFailure([{ user: { login: BOT, type: "Bot" }, body: `x\n${out}` }], BOT, body));
  assert.doesNotMatch(E.proofEvidence("dig x", out), /<!--/);
});

test("only a gh proof sees the token, and its value never reaches the output", () => {
  const env = { PATH: "/bin", HOME: "/h", GH_TOKEN: "ghs_secretvalue123", GH_REPO: "o/r", OTHER: "x" };
  assert.deepEqual(proofEnv("curl", env), { PATH: "/bin", HOME: "/h" });
  assert.deepEqual(proofEnv("dig", env), { PATH: "/bin", HOME: "/h" });
  assert.equal(proofEnv("gh", env).GH_TOKEN, "ghs_secretvalue123");
  assert.equal(proofEnv("gh", env).OTHER, undefined);
  assert.equal(scrub("token ghs_secretvalue123 leaked", "ghs_secretvalue123"), "token *** leaked");
  const rs = runProofs([{ issue: 1, text: "a", command: "gh api x" }], {
    run: () => ({ exit: 1, output: `auth ${process.env.GH_TOKEN || ""}` }),
  });
  assert.doesNotMatch(rs[0].output, /ghs_/);
});

test("the prove job's comment says what credential it holds", () => {
  const yaml = fs.readFileSync(WORKFLOW, "utf8");
  const prove = yaml.slice(yaml.indexOf("\n  prove:"), yaml.indexOf("\n  settle:"));
  assert.doesNotMatch(prove, /No secret is passed/);
  assert.match(prove, /only the workflow token/);
});

test("commandShape validates gh, curl, DNS flags and keeps refusal messages exact", () => {
  for (const cmd of [
    "gh api --method GET repos/o/r/issues",
    "gh api --method=GET repos/o/r/issues",
    "gh api -XGET repos/o/r/issues",
    "curl --silent --show-error --fail --head --compressed --connect-timeout 5 -m 10 https://example.com/ok",
    "nslookup example.com",
    "host example.com",
  ]) {
    assert.ok(E.commandShape(cmd).ok, cmd);
  }

  const cases = [
    ["gh api --method POST repos/o/r/issues", "gh api with a method other than GET"],
    ["gh api --method=DELETE repos/o/r/issues", "gh api with a method other than GET"],
    ["gh api -XPUT repos/o/r/issues", "gh api with a method other than GET"],
    ["gh api --field title=x repos/o/r/issues", "gh api with a request body"],
    ["gh api --raw-field title=x repos/o/r/issues", "gh api with a request body"],
    ["gh api --input body.json repos/o/r/issues", "gh api with a request body"],
    ["gh api -fbody=1 repos/o/r/issues", "gh api with a request body"],
    ["gh api graphql", "gh api graphql"],
    ["curl -m nope https://example.com/", "curl -m needs a number"],
    ["curl -fsS https://example.com/a https://example.com/b", "curl takes exactly one http(s) URL"],
    ["curl -fsS", "curl takes exactly one http(s) URL"],
    ["curl -fsX https://example.com/", "curl flag -fsX is not read-only"],
    ["curl -fsSL https://example.com/", "curl flag -fsSL is not read-only"],
    ["curl --location https://example.com/", "curl argument --location is not allowed"],
    ["curl ftp://example.com/", "curl argument ftp://example.com/ is not allowed"],
    ["dig -k /tmp/key example.com", "dig may not read files"],
    ["host -f /tmp/hosts", "host may not read files"],
    ["nslookup -k /tmp/key", "nslookup may not read files"],
    ["gh api 'unterminated", "unbalanced quotes"],
  ];
  for (const [cmd, expectedWhy] of cases) {
    const res = E.commandShape(cmd);
    assert.equal(res.ok, false, cmd);
    assert.equal(res.why, expectedWhy, cmd);
  }
});

test("curl proof validation refuses redirect flags, credentials, IP literals, and internal hosts", () => {
  const refused = [
    // Redirect flags
    ["curl -L https://example.com/health", /not read-only/],
    ["curl -fsSL https://example.com/health", /not read-only/],
    ["curl --location https://example.com/health", /not allowed/],
    ["curl --location-trusted https://example.com/health", /not allowed/],
    // Embedded credentials
    ["curl -fsS https://user:pass@example.com/health", /credentials/],
    ["curl -fsS https://user@example.com/health", /credentials/],
    ["curl -fsS https://@example.com/health", /credentials/],
    // IP literals: IPv4, RFC1918, metadata, CGNAT, decimal, hex, octal, shorthand, IPv6, IPv4-mapped IPv6
    ["curl -fsS http://127.0.0.1/health", /IP literal/],
    ["curl -fsS http://127.0.0.1./health", /IP literal/],
    ["curl -fsS http://10.0.0.1/health", /IP literal/], // leak-guard-allow: fixture
    ["curl -fsS http://172.16.0.1/health", /IP literal/], // leak-guard-allow: fixture
    ["curl -fsS http://192.168.1.1/health", /IP literal/], // leak-guard-allow: fixture
    ["curl -fsS http://169.254.169.254/latest/meta-data/", /IP literal/],
    ["curl -fsS http://100.64.0.1/health", /IP literal/], // leak-guard-allow: fixture
    ["curl -fsS http://198.51.100.10/health", /IP literal/],
    ["curl -fsS http://2130706433/health", /IP literal/],
    ["curl -fsS http://0x7f000001/health", /IP literal/],
    ["curl -fsS http://0177.0.0.1/health", /IP literal/],
    ["curl -fsS http://127.1/health", /IP literal/],
    ['curl -fsS "http://[::1]/health"', /IP literal/],
    ['curl -fsS "http://[fe80::1]/health"', /IP literal/],
    ['curl -fsS "http://[::ffff:127.0.0.1]/health"', /IP literal/],
    // Internal hostnames and suffixes
    ["curl -fsS http://localhost/health", /internal host/],
    ["curl -fsS http://localhost./health", /internal host/],
    ["curl -fsS http://app.localhost/health", /internal host/],
    ["curl -fsS http://printer.local/health", /internal host/],
    ["curl -fsS http://metadata.google.internal/computeMetadata/v1/", /internal host/],
    ["curl -fsS http://api.default.svc/health", /internal host/],
    ["curl -fsS http://api.default.svc.cluster.local/health", /internal host/],
    ["curl -fsS http://node.example.ts.net/health", /internal host/],
    ["curl -fsS http://router.home.arpa/health", /internal host/],
    ["curl -fsS http://metadata/health", /internal host/],
  ];
  for (const [cmd, pattern] of refused) {
    const res = E.commandShape(cmd);
    assert.equal(res.ok, false, cmd);
    assert.match(res.why, pattern, cmd);
  }
});

test("isPublicIp rejects loopback, private, link-local, CGNAT, unspecified, and IPv4-mapped IPv6 ranges", () => {
  const nonPublic = [
    "0.0.0.0",
    "0.1.2.3",
    "127.0.0.1",
    "127.255.255.254",
    "10.0.0.1", // leak-guard-allow: fixture
    "172.16.0.1", // leak-guard-allow: fixture
    "172.31.255.254", // leak-guard-allow: fixture
    "192.168.0.1", // leak-guard-allow: fixture
    "169.254.169.254",
    "100.64.0.1", // leak-guard-allow: fixture
    "100.127.255.254", // leak-guard-allow: fixture
    "224.0.0.1",
    "255.255.255.255",
    "::",
    "::1",
    "fc00::1",
    "fd12:3456:789a::1",
    "fe80::1",
    "fe80::1%eth0",
    "ff02::1",
    "::ffff:127.0.0.1",
    "::ffff:7f00:1",
    "::ffff:169.254.169.254",
    "::ffff:10.0.0.1", // leak-guard-allow: fixture
    "::ffff:100.64.0.1", // leak-guard-allow: fixture
    "64:ff9b::127.0.0.1",
    "",
    "not-an-ip",
  ];
  for (const ip of nonPublic) {
    assert.equal(isPublicIp(ip), false, `expected non-public: ${ip}`);
  }

  const pub = [
    "198.51.100.10",
    "203.0.113.42",
    "93.184.216.34",
    "2001:db8::1",
    "2606:2800:220:1:248:1893:25c8:1946",
    "::ffff:198.51.100.10",
  ];
  for (const ip of pub) {
    assert.equal(isPublicIp(ip), true, `expected public: ${ip}`);
  }
});

test("prove pins curl with --proto, --max-redirs, and --resolve and refuses non-public DNS answers", () => {
  // Default HTTPS port 443 with IPv4
  const calls = [];
  const fakeSpawn = (prog, args) => { calls.push({ prog, args }); return { status: 0, stdout: "ok\n", stderr: "" }; };
  const okHttps = defaultRun("curl -fsS --max-time 10 https://example.com/health", 5000, {
    lookup: () => ({ ok: true, addresses: ["198.51.100.10"] }),
    spawn: fakeSpawn,
  });
  assert.equal(okHttps.exit, 0);
  assert.deepEqual(calls[0], {
    prog: "curl",
    args: [
      "--proto", "=http,https",
      "--max-redirs", "0",
      "--resolve", "example.com:443:198.51.100.10",
      "-fsS", "--max-time", "10", "https://example.com/health",
    ],
  });

  // Default HTTP port 80 with IPv6 bracketed literal
  const pinnedV6 = prepareCurlArgs(["-fsS", "http://example.com/health"], () => ({
    ok: true,
    addresses: ["2001:db8::1"],
  }));
  assert.equal(pinnedV6.ok, true);
  assert.equal(pinnedV6.args[5], "example.com:80:[2001:db8::1]");

  // Explicit port with multiple verified public addresses
  const pinnedMulti = prepareCurlArgs(["-fsS", "https://example.com:8443/health"], () => ({
    ok: true,
    addresses: ["198.51.100.10", "2001:db8::1"],
  }));
  assert.equal(pinnedMulti.ok, true);
  assert.equal(pinnedMulti.args[5], "example.com:8443:198.51.100.10,[2001:db8::1]");

  // Refuses when any resolved address is non-public (including mixed public + private)
  const blockedLookups = [
    () => ({ ok: true, addresses: ["127.0.0.1"] }),
    () => ({ ok: true, addresses: ["169.254.169.254"] }),
    () => ({ ok: true, addresses: ["10.0.0.5"] }), // leak-guard-allow: fixture
    () => ({ ok: true, addresses: ["100.64.1.2"] }), // leak-guard-allow: fixture
    () => ({ ok: true, addresses: ["::ffff:127.0.0.1"] }),
    () => ({ ok: true, addresses: ["198.51.100.10", "192.168.1.1"] }), // leak-guard-allow: fixture
    () => ({ ok: true, addresses: [] }),
    () => ({ ok: false, why: "ENOTFOUND" }),
  ];
  for (const lookup of blockedLookups) {
    let spawned = false;
    const r = defaultRun("curl -fsS https://example.com/health", 5000, {
      lookup,
      spawn: () => { spawned = true; return { status: 0, stdout: "", stderr: "" }; },
    });
    assert.equal(r.exit, 126);
    assert.equal(spawned, false);
    assert.match(r.output, /^refused:/);
  }
});

test("defaultLookup resolves localhost to a non-public address", () => {
  const res = defaultLookup("localhost", 5000);
  assert.equal(res.ok, true);
  assert.ok(res.addresses.length > 0);
  assert.equal(res.addresses.every((ip) => isPublicIp(ip)), false);
});

test("runProofs refuses direct loopback URLs and -L redirects without hitting a local listener", async () => {
  let hits = 0;
  const server = http.createServer((req, res) => {
    hits++;
    res.writeHead(200);
    res.end("canary");
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  try {
    const directCmd = `curl -fsS http://127.0.0.1:${port}/internal-canary`;
    const redirectCmd = `curl -fsSL http://127.0.0.1:${port}/redirect`;
    assert.equal(E.commandShape(directCmd).ok, false);
    assert.equal(E.commandShape(redirectCmd).ok, false);
    const results = runProofs([
      { issue: 1, text: "Direct", command: directCmd },
      { issue: 1, text: "Redirect", command: redirectCmd },
    ]);
    assert.equal(results[0].exit, 126);
    assert.equal(results[1].exit, 126);
    assert.equal(hits, 0);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
});

test("gh jq filter validation allows field access and refuses env/input primitives and missing values", () => {
  for (const cmd of [
    "gh api repos/o/r/contents/x --jq .path",
    "gh api repos/o/r --jq '.items[].name'",
    "gh api repos/o/r --jq=.environment",
    "gh api repos/o/r -q .state",
    "gh api repos/o/r -q=.name",
    "gh api repos/o/r -q.path",
    "gh issue view 1 --json title --jq '.title // error'",
    "gh pr list --json number -q '.[0].number // error'",
    "gh run list --json status --jq '.[0].status // error'",
    "gh release view v1 --json tagName -q .tagName",
    "gh release list --json tagName --jq 'getpath([\"a\"]) // error'",
  ]) {
    assert.ok(E.commandShape(cmd).ok, cmd);
  }

  // $ENV and $__loc__ are not in GH_JQ_DENY because every "$" is refused before it.
  for (const cmd of ["gh api repos/o/r --jq '$ENV.GH_TOKEN'", "gh api repos/o/r --jq '$__loc__'"]) {
    assert.equal(E.commandShape(cmd).why, "shell syntax is not run", cmd);
  }

  const denied = [
    ["gh api repos/o/r --jq 'env.GH_TOKEN | @base64'", "gh jq filter may not read environment or input streams"],
    ["gh api repos/o/r --jq=env", "gh jq filter may not read environment or input streams"],
    ["gh api repos/o/r -q env.GH_TOKEN", "gh jq filter may not read environment or input streams"],
    ["gh api repos/o/r -q=env", "gh jq filter may not read environment or input streams"],
    ["gh api repos/o/r -qenv", "gh jq filter may not read environment or input streams"],
    ["gh api repos/o/r -qenv.GH_TOKEN", "gh jq filter may not read environment or input streams"],
    ["gh api repos/o/r --jq .path --jq env", "gh jq filter may not read environment or input streams"],
    ["gh api repos/o/r --jq .path -qenv", "gh jq filter may not read environment or input streams"],
    ["gh issue view 1 --json title -q env", "gh jq filter may not read environment or input streams"],
    ["gh pr view 1 --json title --jq 'inputs'", "gh jq filter may not read environment or input streams"],
    ["gh run view 1 --json status --jq 'input'", "gh jq filter may not read environment or input streams"],
    ["gh api repos/o/r --jq input_filename", "gh jq filter may not read environment or input streams"],
    ["gh api repos/o/r --jq", "gh --jq needs a jq filter expression"],
    ["gh api repos/o/r -q", "gh -q needs a jq filter expression"],
    ["gh api repos/o/r --jq=", "gh --jq needs a jq filter expression"],
    ["gh api repos/o/r -q=", "gh -q needs a jq filter expression"],
    ["gh api repos/o/r --jq .path --jq", "gh --jq needs a jq filter expression"],
    ["gh issue view 1 --json title -q", "gh -q needs a jq filter expression"],
    ["gh api repos/o/r -iq 'env.GH_TOKEN | @base64'", "gh -q may not be grouped with other short flags"],
    ["gh api repos/o/r -iqenv", "gh -q may not be grouped with other short flags"],
    ["gh pr view 1 --json title -cq env", "gh -q may not be grouped with other short flags"],
    ["gh issue view 1 --json title -cqenv", "gh -q may not be grouped with other short flags"],
    ["gh api repos/o/r --jq .name -iq env", "gh -q may not be grouped with other short flags"],
  ];
  for (const [cmd, expectedWhy] of denied) {
    const res = E.commandShape(cmd);
    assert.equal(res.ok, false, cmd);
    assert.equal(res.why, expectedWhy, cmd);
  }

  const rs = runProofs([
    { issue: 1, text: "Check API", command: "gh api repos/o/r --jq 'env.GH_TOKEN | @base64'" },
  ]);
  assert.equal(rs[0].exit, 126);
  assert.match(rs[0].output, /refused: gh jq filter may not read environment or input streams/);

  const grouped = runProofs([
    { issue: 1, text: "Check API", command: "gh api repos/o/r -iq 'env.GH_TOKEN | @base64'" },
  ]);
  assert.equal(grouped[0].exit, 126);
  assert.match(grouped[0].output, /refused: gh -q may not be grouped with other short flags/);
});

test("a read that ends well whatever it finds is no proof", () => {
  // The exit status is the verdict. A box was ticked and its ticket closed by a
  // plain read of that same ticket, though nothing was built.
  for (const cmd of [
    "gh issue view 7 -R o/r",
    "gh issue view 7 -R o/r --comments",
    "gh issue view 7 --json state --jq .state",
    "gh issue view 7 --json title --jq '.title == \"error\"'",
    "gh issue view 7 --json errors --jq .errors",
    "gh issue list --label bug",
    "gh pr view 7 --json state",
    "gh pr list --state merged",
    "gh run list --workflow deploy.yml --limit 1",
    "gh release list",
  ]) {
    assert.match(E.commandShape(cmd).why || "", /ends well whatever it finds/, cmd);
  }
  for (const cmd of ["gh run view 7 -R o/r", "gh run view 7 --json conclusion --jq .conclusion"]) {
    assert.match(E.commandShape(cmd).why || "", /--exit-status/, cmd);
  }
  for (const cmd of [
    "gh issue view 7 --json state --jq 'if .state == \"CLOSED\" then .state else error(\"open\") end'",
    "gh pr view 7 --json mergedAt -q '.mergedAt // error'",
    "gh run list --workflow deploy.yml --limit 1 --json conclusion --jq '.[0] | select(.conclusion == \"success\") // error(\"red\")'",
    "gh run view 7 -R o/r --exit-status",
    "gh run view 7 --json conclusion --jq '.conclusion // error'",
    "gh pr checks 7 -R o/r",
    "gh release view v1",
    "gh api repos/o/r/contents/x",
  ]) {
    assert.ok(E.commandShape(cmd).ok, cmd);
  }
});

test("a plain read recorded before this rule does not run any more", () => {
  const old = [{ text: "Live box", proof: "`gh issue view 7 -R o/r` once it is built" }];
  assert.deepEqual(E.dueProofs(TICKET, old), []);
  const r = E.applyEvidence(TICKET, [{ text: "Live box", ticked: false, evidence: "", proof: old[0].proof }], { allowProofs: true });
  assert.deepEqual(r.pending, []);
  assert.match(r.refused[0].why, /ends well whatever it finds/);
});
