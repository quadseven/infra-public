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
const { runProofs, proofEnv, scrub } = require("./prove.js");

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
  assert.equal(kind, "refs");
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
    "gh run list --workflow deploy.yml --limit 1",
    "gh issue view 3 -R o/r --json state",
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
    "curl --silent --show-error --fail --location --head --compressed --connect-timeout 5 -m 10 https://example.com/ok",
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

test("gh jq filter validation allows field access and refuses env/input primitives and missing values", () => {
  for (const cmd of [
    "gh api repos/o/r/contents/x --jq .path",
    "gh api repos/o/r --jq '.items[].name'",
    "gh api repos/o/r --jq=.environment",
    "gh api repos/o/r -q .state",
    "gh api repos/o/r -q=.name",
    "gh api repos/o/r -q.path",
    "gh issue view 1 --json title --jq .title",
    "gh pr list --json number -q '.[].number'",
    "gh run list --json status --jq '.[0].status'",
    "gh release view v1 --json tagName -q .tagName",
  ]) {
    assert.ok(E.commandShape(cmd).ok, cmd);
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
    ["gh release list --json tagName --jq 'getpath([\"a\"])'", "gh jq filter may not read environment or input streams"],
    ["gh api repos/o/r --jq input_filename", "gh jq filter may not read environment or input streams"],
    ["gh api repos/o/r --jq", "gh --jq needs a jq filter expression"],
    ["gh api repos/o/r -q", "gh -q needs a jq filter expression"],
    ["gh api repos/o/r --jq=", "gh --jq needs a jq filter expression"],
    ["gh api repos/o/r -q=", "gh -q needs a jq filter expression"],
    ["gh api repos/o/r --jq .path --jq", "gh --jq needs a jq filter expression"],
    ["gh issue view 1 --json title -q", "gh -q needs a jq filter expression"],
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
});
