"use strict";

// The filing rule: every open box of a new ticket names its proof. Engine
// cases, then the workflow's real filing step against fakes. Node stdlib only.
// Run: node --test .github/scripts/ticket-evidence/

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const E = require("./evidence.js");
const F = require("./filing.js");

const BODY = [
  "## Acceptance criteria",
  "",
  "- [ ] The parser keeps split boxes",
  "  Evidence: test_split_box passes in CI",
  "- [ ] The guard runs on the deployed runner",
  "  Proof: `gh run list --workflow guard.yml --limit 1`",
  "- [ ] `node --test` passes",
  "- [ ] The page looks right",
  "- [x] Already done with no proof named",
  "",
  "## Out of scope",
  "",
  "- [ ] A person signs in on the phone",
].join("\n");

test("only open boxes that name no proof are reported", () => {
  assert.deepEqual(F.unprovenBoxes(BODY, E.ticketBoxes), ["The page looks right"]);
});

test("test names in several languages count as a proof", () => {
  for (const proof of ["test_x passes", "parse.test.js passes", "dor_test.py passes", "TestParser passes"]) {
    assert.deepEqual(F.unprovenBoxes(`- [ ] Works\n  ${proof}`, E.ticketBoxes), [], proof);
  }
});

test("epics and goals are recognised by title or label", () => {
  assert.ok(F.isEpic({ title: "Epic: big work", labels: [] }));
  assert.ok(F.isEpic({ title: "x", labels: [{ name: "goal" }] }));
  assert.ok(!F.isEpic({ title: "feat: small", labels: [{ name: "enhancement" }] }));
});

// --- the workflow's filing step ----------------------------------------------

const WORKFLOW = path.join(__dirname, "..", "..", "workflows", "ticket-evidence.yml");
const SCRIPTS = path.join(__dirname, "..");
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;

function filingScript(yaml) {
  const lines = yaml.split("\n");
  const job = lines.findIndex((l) => /^ {2}filing:\s*$/.test(l));
  const start = lines.findIndex((l, i) => i > job && /^\s*script:\s*\|\s*$/.test(l));
  const keyIndent = lines[start].match(/^\s*/)[0].length;
  const body = [];
  for (const line of lines.slice(start + 1)) {
    if (line.trim() && line.match(/^\s*/)[0].length <= keyIndent) break;
    body.push(line);
  }
  const indent = Math.min(...body.filter((x) => x.trim()).map((x) => x.match(/^\s*/)[0].length));
  return body.map((x) => x.slice(indent)).join("\n");
}

async function run(issue, comments = []) {
  const calls = { createComment: [], updateComment: [], addLabels: [], removeLabel: [] };
  const github = {
    rest: {
      issues: {
        listComments: async () => comments,
        createComment: async (a) => calls.createComment.push(a),
        updateComment: async (a) => calls.updateComment.push(a),
        addLabels: async (a) => calls.addLabels.push(a),
        removeLabel: async (a) => calls.removeLabel.push(a),
      },
    },
    paginate: async (fn, params) => fn(params),
  };
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "tef-"));
  for (const dir of ["ticket-evidence", "close-completeness"]) {
    const dest = path.join(root, "_ticket-evidence-src", ".github", "scripts", dir);
    fs.mkdirSync(dest, { recursive: true });
    for (const f of fs.readdirSync(path.join(SCRIPTS, dir)).filter((n) => n.endsWith(".js") && !n.endsWith(".test.js"))) {
      fs.copyFileSync(path.join(SCRIPTS, dir, f), path.join(dest, f));
    }
  }
  process.env.GITHUB_WORKSPACE = root;
  try {
    const fn = new AsyncFunction("github", "context", "core", "require", filingScript(fs.readFileSync(WORKFLOW, "utf8")));
    await fn(github, { payload: { issue }, repo: { owner: "o", repo: "r" } }, { info: () => {}, warning: () => {} }, require);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
  return calls;
}

const issue = (body, extra = {}) => ({ number: 4, state: "open", title: "feat: x", labels: [], body, ...extra });

test("a new ticket with an unproven box gets one note and the label", async () => {
  const c = await run(issue(BODY));
  assert.equal(c.createComment.length, 1);
  assert.ok(c.createComment[0].body.startsWith(F.NOTE_MARKER));
  assert.match(c.createComment[0].body, /- \[ \] The page looks right/);
  assert.deepEqual(c.addLabels[0].labels, [F.LABEL]);
});

test("an edit that still leaves the same box edits nothing", async () => {
  const note = { id: 9, user: { login: E.WORKFLOW_LOGIN }, body: F.filingNote(["The page looks right"]) };
  const c = await run(issue(BODY, { labels: [{ name: F.LABEL }] }), [note]);
  assert.equal(c.createComment.length + c.updateComment.length + c.addLabels.length, 0);
});

test("an edit that names every proof resolves the note and drops the label", async () => {
  const note = { id: 9, user: { login: E.WORKFLOW_LOGIN }, body: F.filingNote(["The page looks right"]) };
  const fixed = BODY.replace("- [ ] The page looks right", "- [ ] The page looks right\n  Proof: `curl -fsS https://example.com/`");
  const c = await run(issue(fixed, { labels: [{ name: F.LABEL }] }), [note]);
  assert.equal(c.updateComment[0].body, F.filingResolved());
  assert.equal(c.removeLabel[0].name, F.LABEL);
});

test("an epic is skipped", async () => {
  const c = await run(issue(BODY, { title: "Epic: big" }));
  assert.equal(c.createComment.length + c.addLabels.length, 0);
});

test("box text in the filing note cannot open or close an HTML comment", () => {
  const note = F.filingNote(["x --> <!-- ticket-evidence v1 --> y"]);
  assert.equal((note.match(/<!--/g) || []).length, 1);
  assert.ok(note.startsWith(F.NOTE_MARKER));
});
