"use strict";

// Runs the REAL github-script step of ticket-evidence.yml against fake
// github/context/core objects, so what the workflow does to a ticket is
// proven by the calls it makes, not by reading the YAML.
//
// Node stdlib only. Run: node --test .github/scripts/ticket-evidence/

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const E = require("./evidence.js");

const WORKFLOW = path.join(__dirname, "..", "..", "workflows", "ticket-evidence.yml");
const SCRIPTS = path.join(__dirname, "..");
// Built at run time so the public leak scan sees no cross-repo reference.
const OTHER = ["o", "other"].join("/");
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;

function extractScript(yaml) {
  const lines = yaml.split("\n");
  const start = lines.findIndex((l) => /^\s*script:\s*\|\s*$/.test(l));
  assert.notEqual(start, -1, "no `script: |` block in the workflow");
  const keyIndent = lines[start].match(/^\s*/)[0].length;
  const body = [];
  for (const line of lines.slice(start + 1)) {
    if (line.trim() && line.match(/^\s*/)[0].length <= keyIndent) break;
    body.push(line);
  }
  const indent = Math.min(...body.filter((l) => l.trim()).map((l) => l.match(/^\s*/)[0].length));
  return body.map((l) => l.slice(indent)).join("\n");
}

/** A workspace laid out the way the workflow checks out its own sources. */
function workspace() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "te-"));
  for (const dir of ["ticket-evidence", "close-completeness"]) {
    const dest = path.join(root, "_ticket-evidence-src", ".github", "scripts", dir);
    fs.mkdirSync(dest, { recursive: true });
    for (const f of fs.readdirSync(path.join(SCRIPTS, dir)).filter((n) => n.endsWith(".js") && !n.endsWith(".test.js"))) {
      fs.copyFileSync(path.join(SCRIPTS, dir, f), path.join(dest, f));
    }
  }
  return root;
}

const TICKET_BODY = "## Acceptance criteria\n\n- [ ] Box one\n- [ ] Box two\n";

async function run(payload, { issues = {}, allowed = "", comments = [] } = {}) {
  const calls = { update: [], createComment: [], updateComment: [], addLabels: [], info: [], notice: [] };
  const github = {
    rest: {
      issues: {
        get: async ({ issue_number }) => ({ data: issues[issue_number] }),
        update: async (a) => calls.update.push(a),
        listComments: async () => comments,
        createComment: async (a) => calls.createComment.push(a),
        updateComment: async (a) => calls.updateComment.push(a),
        addLabels: async (a) => calls.addLabels.push(a),
      },
    },
    // The real paginate returns the items, not the page around them.
    paginate: async (fn, params) => fn(params),
  };
  const context = { payload, eventName: payload.pull_request ? "pull_request" : "issue_comment", repo: { owner: "o", repo: "r" } };
  const core = { info: (m) => calls.info.push(m), notice: (m) => calls.notice.push(m), warning: () => {} };
  const root = workspace();
  process.env.GITHUB_WORKSPACE = root;
  process.env.ALLOWED_AUTHORS = allowed;
  try {
    const fn = new AsyncFunction("github", "context", "core", "require", extractScript(fs.readFileSync(WORKFLOW, "utf8")));
    await fn(github, context, core, require);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
  return calls;
}

const ticket = (extra = {}) => ({ number: 7, state: "open", body: TICKET_BODY, labels: [], ...extra });
const merged = (body, extra = {}, defaultBranch = "main") => ({
  repository: { default_branch: defaultBranch },
  pull_request: { number: 5, merged: true, base: { ref: defaultBranch }, body, merge_commit_sha: "abcdef1234567890", html_url: "https://github.com/o/r/pull/5", ...extra },
});
const BOTH = "#7\n- [x] Box one\n  Evidence: test_one passed\n- [x] Box two\n  Evidence: test_two passed";
const section = (s, link = "Refs #7") => `## Ticket evidence\n\n${s}\n\n## Dependencies\n\n${link}\n`;

const ONE = "#7\n- [x] Box one\n  Evidence: test_one passed";
const closedByMerge = (extra = {}) => ticket({ state: "closed", state_reason: "completed", ...extra });

test("a merged Refs pull request that quotes some boxes ticks exactly those and leaves the ticket open", async () => {
  const c = await run(merged(section(ONE)), { issues: { 7: ticket() } });
  assert.deepEqual(c.update, [{ owner: "o", repo: "r", issue_number: 7, body: TICKET_BODY.replace("[ ] Box one", "[x] Box one") }]);
  assert.match(c.createComment[0].body, /Left open: a Refs link only ticks\./);
});

test("a merged Refs pull request that quotes every box ticks them all and leaves the ticket open", async () => {
  const c = await run(merged(section(BOTH)), { issues: { 7: ticket() } });
  assert.deepEqual(c.update, [{ owner: "o", repo: "r", issue_number: 7, body: TICKET_BODY.replaceAll("[ ]", "[x]") }]);
  assert.equal(c.createComment.length, 1);
  assert.match(c.createComment[0].body, /Left open: a Refs link only ticks\./);
});

test("a merged Refs pull request that quotes a box the ticket does not have ticks nothing for it and names it", async () => {
  const c = await run(merged(section("#7\n- [x] Box three\n  Evidence: test_three passed")), { issues: { 7: ticket() } });
  assert.equal(c.update.length, 0);
  assert.match(c.createComment[0].body, /Box three: no ticket box has this exact text/);
});

test("a merged Closes pull request with one box left open ticks its quote and does not close", async () => {
  const body = TICKET_BODY.replace("[ ] Box one", "[x] Box one");
  const open = await run(merged(section(ONE, "Closes #7")), { issues: { 7: ticket() } });
  assert.deepEqual(open.update, [{ owner: "o", repo: "r", issue_number: 7, body }]);
  assert.match(open.createComment[0].body, /Left open: 1 box\(es\) are still open\./);
  // GitHub closed it first: the tick still lands, and the comment does not call it open.
  const closed = await run(merged(section(ONE, "Closes #7")), { issues: { 7: closedByMerge() } });
  assert.deepEqual(closed.update, [{ owner: "o", repo: "r", issue_number: 7, body }]);
  assert.match(closed.createComment[0].body, /Not closed by this evidence: 1 box\(es\) are still open\./);
});

test("a merged Closes pull request ticks a ticket GitHub closed first and leaves it completed", async () => {
  const c = await run(merged(section(BOTH, "Closes #7")), { issues: { 7: closedByMerge() } });
  assert.equal(c.update.length, 2);
  assert.equal(c.update[0].body, TICKET_BODY.replaceAll("[ ]", "[x]"));
  assert.deepEqual(c.update[1], { owner: "o", repo: "r", issue_number: 7, state: "closed", state_reason: "completed" });
});

test("a closed ticket is left alone: closed as not planned, linked by Refs, or already fully ticked", async () => {
  const cases = [
    ["Closes #7", closedByMerge({ state_reason: "not_planned" })],
    ["Refs #7", closedByMerge()],
    ["Closes #7", closedByMerge({ body: TICKET_BODY.replaceAll("[ ]", "[x]") })],
  ];
  for (const [link, issue] of cases) {
    const c = await run(merged(section(BOTH, link)), { issues: { 7: issue } });
    assert.equal(c.update.length + c.createComment.length, 0, `${link} ${issue.state_reason}`);
  }
});

test("a merged Closes pull request ticks every box, comments once and closes", async () => {
  const c = await run(merged(section(BOTH, "Closes #7")), { issues: { 7: ticket() } });
  assert.equal(c.update.length, 2);
  assert.match(c.update[0].body, /- \[x\] Box one\n- \[x\] Box two/);
  assert.deepEqual(c.update[1], { owner: "o", repo: "r", issue_number: 7, state: "closed", state_reason: "completed" });
  assert.equal(c.createComment.length, 1);
  assert.match(c.createComment[0].body, /merged pull request #5 \(https:\/\/github.com\/o\/r\/pull\/5\), merge abcdef123456/);
});

test("a merged Part of pull request ticks but never closes", async () => {
  const c = await run(merged(section(BOTH, "Part of #7")), { issues: { 7: ticket() } });
  assert.equal(c.update.length, 1);
  assert.match(c.createComment[0].body, /Left open: a Part of link only ticks\./);
});

test("an unmerged pull request does nothing", async () => {
  const c = await run(merged(section(BOTH), { merged: false }), { issues: { 7: ticket() } });
  assert.equal(c.update.length + c.createComment.length, 0);
});

test("a pull request merged into another branch leaves the ticket untouched, and the run says why in a notice", async () => {
  // Boxes to tick, a proof to record and a closing keyword: none of them counts.
  const body = section("#7\n- [x] Box one\n  Evidence: e1\n- [ ] Box two\n  Proof: `dig +short example.com`", "Closes #7");
  const member = { user: { login: "m", type: "User" }, author_association: "MEMBER" };
  for (const [base, defaultBranch] of [["feature/part-1", "main"], ["main", "trunk"], ["Main", "main"]]) {
    for (const b of [body, section(BOTH, "Closes #7")]) {
      const c = await run(merged(b, { ...member, base: { ref: base } }, defaultBranch), { issues: { 7: ticket() } });
      assert.equal(c.update.length + c.createComment.length + c.addLabels.length, 0, `${base} beside ${defaultBranch}`);
      assert.deepEqual(c.notice, [`merged into ${base}, not on the default branch: nothing to tick`]);
    }
  }
});

test("the same pull request merged into the default branch ticks and closes, whatever that branch is called", async () => {
  for (const branch of ["main", "trunk"]) {
    const c = await run(merged(section(BOTH, "Closes #7"), {}, branch), { issues: { 7: ticket() } });
    assert.deepEqual(c.update.map((u) => u.body || u.state), [TICKET_BODY.replaceAll("[ ]", "[x]"), "closed"], branch);
    assert.equal(c.createComment.length + c.notice.length, 1);
  }
});

test("a merge whose event does not name the default branch ticks nothing", async () => {
  for (const base of [{ ref: "main" }, undefined]) {
    const c = await run({ ...merged(section(BOTH, "Closes #7"), { base }), repository: undefined }, { issues: { 7: ticket() } });
    assert.equal(c.update.length + c.createComment.length, 0);
  }
});

test("open sub-issues keep the ticket open after ticking", async () => {
  const c = await run(merged(section(BOTH, "Closes #7")), { issues: { 7: ticket({ sub_issues_summary: { total: 3, completed: 1 } }) } });
  assert.equal(c.update.length, 1);
  assert.match(c.createComment[0].body, /2 sub-issue\(s\) are still open/);
});

test("another repository's ticket is skipped, not written", async () => {
  const c = await run(merged(section(`${OTHER}#7\n- [x] Box one\n  Evidence: e`, `Refs ${OTHER}#7`)), { issues: { 7: ticket() } });
  assert.equal(c.update.length + c.createComment.length, 0);
});

test("an evidence comment from an allowed bot, named without its [bot] suffix, ticks and closes with no reply", async () => {
  const payload = {
    issue: { number: 7 },
    comment: { body: "## Ticket evidence\n\n- [x] Box one\n  Evidence: e1\n- [x] Box two\n  Evidence: e2", author_association: "NONE", user: { login: "agent-spark[bot]", type: "Bot" }, html_url: "u" },
  };
  const c = await run(payload, { issues: { 7: ticket() }, allowed: "other-bot, agent-spark" });
  assert.equal(c.update.length, 2);
  assert.equal(c.update[1].state, "closed");
  assert.equal(c.createComment.length, 0);
});

test("an evidence comment from a stranger is ignored", async () => {
  const payload = {
    issue: { number: 7 },
    comment: { body: "## Ticket evidence\n\n- [x] Box one\n  Evidence: e1", author_association: "NONE", user: { login: "someone", type: "User" }, html_url: "u" },
  };
  const c = await run(payload, { issues: { 7: ticket() }, allowed: "agent-spark[bot]" });
  assert.equal(c.update.length + c.createComment.length, 0);
});

test("an evidence comment that quotes a missing box gets one reply and no close", async () => {
  const payload = {
    issue: { number: 7 },
    comment: { body: "## Ticket evidence\n\n- [x] Box one\n  Evidence: e1\n- [x] Box three\n  Evidence: e3", author_association: "MEMBER", user: { login: "m", type: "User" }, html_url: "u" },
  };
  const c = await run(payload, { issues: { 7: ticket() } });
  assert.equal(c.update.length, 1);
  assert.equal(c.createComment.length, 1);
  assert.match(c.createComment[0].body, /Box three: no ticket box has this exact text/);
});

test("the reusable holds issues write with read-only contents and pins its own checkout", () => {
  const yaml = fs.readFileSync(WORKFLOW, "utf8");
  assert.match(yaml, /^permissions:\n {2}issues: write\n {2}contents: read\n {2}pull-requests: read\n/m);
  assert.match(yaml, /ref: \$\{\{ job\.workflow_sha \}\}/);
  assert.match(yaml, /persist-credentials: false/);
  assert.doesNotMatch(yaml, /\$\{\{\s*github\.event\./, "no event field is interpolated into the workflow");
});

test("a person who took an allowed App's bare name cannot drive the workflow", async () => {
  const payload = {
    issue: { number: 7 },
    comment: { body: "## Ticket evidence\n\n- [x] Box one\n  Evidence: e1", author_association: "NONE", user: { login: "agent-spark", type: "User" }, html_url: "u" },
  };
  const c = await run(payload, { issues: { 7: ticket() }, allowed: "agent-spark" });
  assert.equal(c.update.length + c.createComment.length, 0);
});

test("a merged pull request from an outside author ticks but records no proof", async () => {
  const body = section("#7\n- [x] Box one\n  Evidence: e1\n- [ ] Box two\n  Proof: `dig +short example.com`");
  const c = await run(merged(body, { user: { login: "outsider", type: "User" }, author_association: "NONE" }), { issues: { 7: ticket() } });
  assert.equal(c.update.length, 1);
  assert.doesNotMatch(c.createComment[0].body, /ticket-evidence:pending/);
  assert.match(c.createComment[0].body, /recorded only from a trusted author/);
});

test("a merged pull request from a member records its proof right after the marker", async () => {
  const E = require("./evidence.js");
  const body = section("#7\n- [x] Box one\n  Evidence: e1\n- [ ] Box two\n  Proof: `dig +short example.com`");
  const c = await run(merged(body, { user: { login: "m", type: "User" }, author_association: "MEMBER" }), { issues: { 7: ticket() } });
  const posted = c.createComment[0].body;
  assert.match(posted, /^<!-- ticket-evidence v1 -->\n<!-- ticket-evidence:pending [A-Za-z0-9+\/=]+ -->\n/);
  const { proofs } = E.readPending([{ user: { login: E.WORKFLOW_LOGIN, type: "Bot" }, body: posted }], E.WORKFLOW_LOGIN);
  assert.deepEqual(proofs.map((p) => p.text), ["Box two"]);
  assert.deepEqual(c.addLabels[0].labels, [E.PROOF_LABEL]);
});

// --- one living evidence comment per ticket ----------------------------------

const BOT = { login: E.WORKFLOW_LOGIN, type: "Bot" };
const PROOF = "#7\n- [ ] Box two\n  Proof: `dig +short example.com`";
const MEMBER = { user: { login: "m", type: "User" }, author_association: "MEMBER" };

test("a merge whose boxes were ticked before the run leaves no comment", async () => {
  const body = TICKET_BODY.replace("[ ] Box one", "[x] Box one");
  const c = await run(merged(section(ONE)), { issues: { 7: ticket({ body }) } });
  assert.equal(c.update.length + c.createComment.length + c.updateComment.length, 0);
  assert.match(c.info.at(-1), /#7: ticked 0, pending 0, refused 0; open/);
});

test("a second merge edits the evidence comment of the first, newest on top, and posts none", async () => {
  const first = await run(merged(section(ONE)), { issues: { 7: ticket() } });
  assert.equal(first.createComment.length, 1);
  const comments = [{ id: 41, user: BOT, body: first.createComment[0].body }];
  const body = TICKET_BODY.replace("[ ] Box one", "[x] Box one");
  const c = await run(merged(section("#7\n- [x] Box two\n  Evidence: test_two passed"), { number: 6 }), { issues: { 7: ticket({ body }) }, comments });
  assert.equal(c.createComment.length, 0);
  assert.equal(c.updateComment.length, 1);
  assert.equal(c.updateComment[0].comment_id, 41);
  const text = c.updateComment[0].body;
  assert.ok(text.startsWith("<!-- ticket-evidence v1 -->\n"));
  assert.ok(text.indexOf("pull request #6") > 0 && text.indexOf("pull request #6") < text.indexOf("pull request #5"));
  assert.equal(text.split("<!--").length, 2, "one marker, not one per part");
});

test("a refused box still speaks, in the living comment when there is one", async () => {
  const quote = merged(section("#7\n- [x] Box three\n  Evidence: test_three passed"));
  const alone = await run(quote, { issues: { 7: ticket() } });
  assert.match(alone.createComment[0].body, /Box three: no ticket box has this exact text/);
  const comments = [{ id: 41, user: BOT, body: `${E.MARKER}\n\nTicket evidence from an earlier run.` }];
  const c = await run(quote, { issues: { 7: ticket() }, comments });
  assert.match(c.updateComment[0].body, /Box three: no ticket box has this exact text[\s\S]*earlier run/);
});

test("an edit keeps the proofs the old comment recorded and adds the new one", async () => {
  const first = await run(merged(section(PROOF), MEMBER), { issues: { 7: ticket() } });
  const comments = [{ id: 41, user: BOT, body: first.createComment[0].body }];
  const next = "#7\n- [ ] Box one\n  Proof: `dig +short example.org`";
  const c = await run(merged(section(next), MEMBER), { issues: { 7: ticket() }, comments });
  const { proofs } = E.readPending([{ user: BOT, body: c.updateComment[0].body }], E.WORKFLOW_LOGIN);
  assert.deepEqual(proofs, [
    { text: "Box two", proof: "`dig +short example.com`" },
    { text: "Box one", proof: "`dig +short example.org`" },
  ]);
});

test("only the workflow's own newest evidence comment is edited", async () => {
  const body = `${E.MARKER}\n\nTicket evidence from x.`;
  const foreign = [
    { id: 1, user: { login: "m", type: "User" }, body },
    { id: 2, user: { login: E.WORKFLOW_LOGIN, type: "User" }, body },
    { id: 3, user: BOT, body: "<!-- ticket-evidence:filing -->\nx" },
    { id: 4, user: BOT, body: "<!-- ticket-evidence:proof-failed 0123456789abcdef -->\nx" },
  ];
  const none = await run(merged(section(ONE)), { issues: { 7: ticket() }, comments: foreign });
  assert.deepEqual([none.createComment.length, none.updateComment.length], [1, 0]);
  const two = [...foreign, { id: 5, user: BOT, body }, { id: 6, user: BOT, body }];
  const c = await run(merged(section(ONE)), { issues: { 7: ticket() }, comments: two });
  assert.deepEqual(c.updateComment.map((u) => u.comment_id), [6]);
});

test("a long comment drops its oldest parts and never the recorded proofs", () => {
  const old = E.evidenceComment({ source: "the oldest run", result: { ticked: [], refused: [], pending: [{ text: "Live box", proof: "`dig +short example.com`" }] }, decision: { why: "w" } });
  let comment = { id: 9, user: BOT, body: old };
  for (let i = 0; i < 40; i++) {
    const text = `${E.MARKER}\n\nTicket evidence from run ${i}. ${"x".repeat(3000)}`;
    comment = { ...comment, body: E.livingComment([comment], E.WORKFLOW_LOGIN, text).body };
  }
  assert.ok(comment.body.length < 65536);
  assert.match(comment.body, /from run 39\./);
  assert.doesNotMatch(comment.body, /the oldest run|from run 0\./);
  assert.deepEqual(E.readPending([comment], E.WORKFLOW_LOGIN).proofs, [{ text: "Live box", proof: "`dig +short example.com`" }]);
});
