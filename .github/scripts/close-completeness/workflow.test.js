"use strict";

// Runs the REAL inline github-script step of check.issue-close-completeness.yml
// against fake github/context/core objects, so a branch that reopens, notes or
// allows a close is proven by what it does to the issue, not by reading the
// YAML (the no-criteria branch did not exist, and the guard
// reported success over an issue it had examined nothing in).
//
// Node stdlib only. Run: node --test .github/scripts/close-completeness/

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const WORKFLOW = path.join(__dirname, "..", "..", "workflows", "check.issue-close-completeness.yml");
const MODULES = ["parse.js", "folded.js"];
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;

const OWNER = { login: "o", type: "User" };
const reopened = []; // kept for a run that ends with an error

/** The text of the `script: |` block, dedented. Throws if it is not found. */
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
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "ccg-"));
  const dir = path.join(root, "_close-completeness-guard-src", ".github", "scripts", "close-completeness");
  fs.mkdirSync(dir, { recursive: true });
  for (const name of MODULES) fs.copyFileSync(path.join(__dirname, name), path.join(dir, name));
  return root;
}

async function run(issue, { existingComments = [], sender, owner = OWNER, closer = null, tickets = {} } = {}) {
  const calls = { update: [], createComment: [], updateComment: [], addLabels: [], info: [], warning: [] };
  const github = {
    rest: {
      issues: {
        update: async (a) => {
          reopened.push({ state: a.state, issue_number: a.issue_number });
          calls.update.push(a);
        },
        createComment: async (a) => calls.createComment.push(a),
        updateComment: async (a) => calls.updateComment.push(a),
        addLabels: async (a) => calls.addLabels.push(a),
        listComments: async () => {
          if (existingComments instanceof Error) throw existingComments;
          return existingComments;
        },
        get: async ({ owner: o, repo: r, issue_number: n }) => ({ data: tickets[`${o}/${r}#${n}`] }),
      },
    },
    paginate: async (fn, params) => fn(params),
    graphql: async (query, variables) => {
      assert.deepEqual(variables, { owner: "o", repo: "r", number: 7 });
      if (closer instanceof Error) throw closer;
      return { repository: { issue: { timelineItems: { nodes: closer === "unread" ? [] : [{ closer }] } } } };
    },
  };
  const context = { payload: { issue, sender, repository: { owner } }, repo: { owner: "o", repo: "r" } };
  const core = { info: (m) => calls.info.push(m), warning: (m) => calls.warning.push(m) };
  const root = workspace();
  process.env.GITHUB_WORKSPACE = root;
  try {
    const fn = new AsyncFunction("github", "context", "core", "require", extractScript(fs.readFileSync(WORKFLOW, "utf8")));
    await fn(github, context, core, require);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
  return calls;
}

const issue = (body, extra = {}) => ({ number: 7, state_reason: "completed", labels: [], body, ...extra });

test("extraction finds the step script", () => {
  const script = extractScript(fs.readFileSync(WORKFLOW, "utf8"));
  assert.match(script, /classify\(/);
});

// A ticket is never closed while one of its boxes is unticked: no reason, label
// or heading makes an exception.
test("an open box reopens the ticket, whatever the reason of the close", async () => {
  for (const state_reason of ["completed", "not_planned", "duplicate", "reopened", null, undefined]) {
    const c = await run(issue("- [x] a\n- [ ] still open", { state_reason }));
    assert.deepEqual(c.update.map((u) => u.state), ["open"], String(state_reason));
    assert.match(c.createComment[0].body, /still open/);
  }
});

test("an open box reopens the ticket, whatever its labels", async () => {
  for (const name of ["force-close", "wontfix", "Force-Close"]) {
    const c = await run(issue("- [ ] open", { labels: [{ name }] }));
    assert.deepEqual(c.update.map((u) => u.state), ["open"], name);
  }
});

// The owner alone decides which ticket is dead, so a close by the owner's own hand stands.
test("a close by the repository owner's own hand stands, open box or not", async () => {
  for (const state_reason of ["completed", "not_planned", "duplicate"]) {
    const c = await run(issue("- [ ] open", { state_reason }), { sender: OWNER });
    assert.equal(c.update.length + c.createComment.length + c.addLabels.length, 0, state_reason);
    assert.match(c.info[0], /owner/);
  }
});

test("every other close with an open box reopens", async () => {
  const cases = {
    "a merge by the owner": { sender: OWNER, closer: { __typename: "PullRequest" } },
    "a commit by the owner": { sender: OWNER, closer: { __typename: "Commit" } },
    "an app": { sender: { login: "agent[bot]", type: "Bot" } },
    "an app that has the owner's name": { sender: { login: "o", type: "Bot" } },
    "another person": { sender: { login: "someone", type: "User" } },
    "no sender": {},
    "an organization owns the repository": { sender: { login: "o", type: "User" }, owner: { login: "o", type: "Organization" } },
    "the close cannot be read": { sender: OWNER, closer: new Error("HTTP 502") },
    "the close is not in the answer": { sender: OWNER, closer: "unread" },
  };
  for (const [name, opts] of Object.entries(cases)) {
    const c = await run(issue("- [ ] open", { state_reason: "not_planned" }), opts);
    assert.deepEqual(c.update.map((u) => u.state), ["open"], name);
    assert.equal(c.createComment.length, 1, name);
  }
});

test("with no open box, another reason or a label closes in silence", async () => {
  for (const body of ["Prose only.", "- [x] a", null]) {
    for (const extra of [{ state_reason: "not_planned" }, { state_reason: "duplicate" }, { labels: [{ name: "wontfix" }] }]) {
      const c = await run(issue(body, extra));
      assert.equal(c.update.length + c.createComment.length + c.addLabels.length, 0, JSON.stringify([body, extra]));
    }
  }
});

test("every item checked: the close stands, nothing posted", async () => {
  const c = await run(issue("## Acceptance criteria\n\n- [x] a\n- [x] b\n"));
  assert.equal(c.update.length + c.createComment.length, 0);
});

test("open items reopen the issue and list them", async () => {
  const c = await run(issue("## Acceptance criteria\n\n- [x] a\n- [ ] still open\n"));
  assert.equal(c.update.length, 1);
  assert.equal(c.update[0].state, "open");
  assert.equal(c.createComment.length, 1);
  assert.match(c.createComment[0].body, /Reopened by the close-completeness guard/);
  assert.match(c.createComment[0].body, /still open/);
});

// No criteria: the close is marked with a label, not a comment. Every comment
// emails the owner, and on 2026-12-03 this note was 50 of 578 infra comments in
// a day while saying only "nothing was verified". A label is searchable
// (label:closed-unverified) and sends no email.
test("no criteria: NOT reopened, labelled closed-unverified, no comment, a warning", async () => {
  const c = await run(issue("## What\n\nProse only, no checkboxes.\n"));
  assert.equal(c.update.length, 0, "must not reopen");
  assert.equal(c.createComment.length, 0, "must not email");
  assert.equal(c.addLabels.length, 1);
  assert.deepEqual(c.addLabels[0].labels, ["closed-unverified"]);
  assert.equal(c.addLabels[0].issue_number, 7);
  assert.equal(c.warning.length, 1);
});

test("no criteria on an empty body is labelled too", async () => {
  const c = await run(issue(null));
  assert.equal(c.addLabels.length, 1);
  assert.equal(c.createComment.length, 0);
});

test("no criteria: an issue already labelled closed-unverified is left alone", async () => {
  const c = await run(issue("Prose.", { labels: [{ name: "closed-unverified" }] }));
  assert.equal(c.addLabels.length + c.createComment.length + c.update.length, 0);
});

test("checkboxes only under Out of scope still count as no criteria", async () => {
  const c = await run(issue("Prose.\n\n## Out of scope\n\n- [x] later\n"));
  assert.equal(c.addLabels.length, 1);
  assert.equal(c.createComment.length, 0);
  assert.equal(c.update.length, 0);
});

test("a missing state_reason (older payloads) is treated as completed", async () => {
  const c = await run(issue("Prose.", { state_reason: null }));
  assert.equal(c.addLabels.length, 1);
});

// Regression: one issue was closed twice over a manual-only box and the guard
// posted a fresh reopen comment each time.
const BOT = { login: "github-actions[bot]" };
const MANUAL = [
  "## Acceptance criteria",
  "",
  "- [x] The rewrite is live on both profiles.",
  "- [x] `profiles.yaml` carries it, and the test guards future Rex servers.",
  "- [ ] The Rex app adds rex-crush.",
  "",
].join("\n");

test("a second reopen edits the first note instead of posting another", async () => {
  const first = await run(issue(MANUAL));
  assert.equal(first.createComment.length, 1);
  assert.match(first.createComment[0].body, /^<!-- close-completeness:reopened -->/);
  assert.doesNotMatch(first.createComment[0].body, /force-close|goes under/);

  const second = await run(issue(MANUAL), {
    existingComments: [{ id: 41, body: "unrelated" }, { id: 42, user: BOT, body: first.createComment[0].body }],
  });
  assert.equal(second.update.length, 1, "still reopens");
  assert.equal(second.createComment.length, 0, "no second comment");
  assert.equal(second.updateComment.length, 1);
  assert.equal(second.updateComment[0].comment_id, 42);
  assert.match(second.updateComment[0].body, /\(reopen 2\)/);
  assert.match(second.updateComment[0].body, /The Rex app adds rex-crush/);

  const third = await run(issue(MANUAL), { existingComments: [{ id: 42, user: BOT, body: second.updateComment[0].body }] });
  assert.equal(third.createComment.length, 0);
  assert.match(third.updateComment[0].body, /\(reopen 3\)/);
});

test("a comment quoting the reopen note is never edited", async () => {
  const first = await run(issue(MANUAL));
  const quoted = { id: 43, user: { login: "someone" }, body: first.createComment[0].body };
  const c = await run(issue(MANUAL), { existingComments: [quoted] });
  assert.equal(c.updateComment.length, 0);
  assert.equal(c.createComment.length, 1);
});

test("the manual-only box moved under Out of scope still reopens", async () => {
  const body = MANUAL.replace("- [ ] The Rex app adds rex-crush.\n", "") +
    "\n## Out of scope\n\n- [ ] The Rex app adds rex-crush (a manual app action no agent can take).\n";
  const c = await run(issue(body));
  assert.equal(c.update.length, 1);
  assert.match(c.createComment[0].body, /The Rex app adds rex-crush/);
});

test("an ordinary unchecked item still reopens, even with an older no-criteria note", async () => {
  const c = await run(issue("## Acceptance criteria\n\n- [ ] ordinary\n"), {
    existingComments: [{ id: 5, user: BOT, body: "<!-- close-completeness:no-criteria -->\nold" }],
  });
  assert.equal(c.update.length, 1);
  assert.equal(c.update[0].state, "open");
  assert.equal(c.createComment.length, 1);
  assert.equal(c.updateComment.length, 0);
});

// The one exception: every open box stands in the one other open ticket this one was folded into.
const AGENT = { login: "agent[bot]", type: "Bot" };
const FOLDED = { id: 50, user: AGENT, body: "Folded into https://github.com/o/r/issues/8" };
const HOLDS = { "o/r#8": { state: "open", body: "- [ ] still open (#7)" } };
const fold = (opts = {}, extra = {}) => run(issue("- [x] a\n- [ ] still open", { state_reason: "not_planned", ...extra }),
  { sender: AGENT, existingComments: [FOLDED], tickets: HOLDS, ...opts });

test("a ticket folded into another open one stays closed, and nothing is posted", async () => {
  const c = await fold();
  assert.equal(c.update.length + c.createComment.length + c.updateComment.length + c.addLabels.length, 0);
  assert.match(c.info[0], /folded/);
});

test("a fold that does not hold reopens and says why", async () => {
  const later = { id: 51, user: AGENT, body: "Closing." };
  const cases = {
    "a box is missing there": [{ tickets: { "o/r#8": { state: "open", body: "- [ ] still open" } } }, {}, /does not hold/],
    "the other is closed": [{ tickets: { "o/r#8": { ...HOLDS["o/r#8"], state: "closed" } } }, {}, /no open ticket/],
    "the other cannot be read": [{ tickets: {} }, {}, /no open ticket/],
    "closed as completed": [{}, { state_reason: "completed" }, /as not planned/],
    "somebody else wrote the comment": [{ existingComments: [{ ...FOLDED, user: { login: "someone" } }] }, {}, /does not name/],
    "the closer's last comment says something else": [{ existingComments: [FOLDED, later] }, {}, /does not name/],
    "nobody is named as the closer": [{ sender: undefined }, {}, /does not name/],
  };
  for (const [name, [opts, extra, reason]] of Object.entries(cases)) {
    const c = await fold(opts, extra);
    assert.deepEqual(c.update.map((u) => u.state), ["open"], name);
    assert.match(c.createComment[0].body, reason, name);
  }
});

test("a ticket whose comments cannot be read is reopened first", async () => {
  reopened.length = 0;
  await assert.rejects(fold({ existingComments: new Error("HTTP 502") }), /HTTP 502/);
  assert.deepEqual(reopened, [{ state: "open", issue_number: 7 }]);
});
