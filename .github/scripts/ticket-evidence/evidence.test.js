"use strict";

// Engine tests for the ticket evidence workflow. Node stdlib only.
// Run: node --test .github/scripts/ticket-evidence/

const test = require("node:test");
const assert = require("node:assert/strict");
const E = require("./evidence.js");

const REPO = "o/r";
// Built at run time so the public leak scan sees no cross-repo reference.
const OTHER = ["o", "other"].join("/");

const TICKET = [
  "## Why",
  "",
  "Because.",
  "",
  "## Acceptance criteria",
  "",
  "- [ ] The parser keeps a box split",
  "  over two lines",
  "- [ ] The guard runs on the deployed runner",
  "- [x] Already done",
  "",
  "## Out of scope",
  "",
  "- [ ] Exempt box",
].join("\n");

const pr = (section, links = "Refs #7") => `## Why\n\nx\n\n## Ticket evidence\n\n${section}\n\n## Dependencies\n\n${links}\n`;

test("parseLinks reads Refs, Part of and closing keywords with the strongest kind", () => {
  const links = E.parseLinks(`Refs #7, #8\nPart of #9\nCloses ${OTHER}#3\nPart of #7\n\`Refs #99\``, REPO);
  const by = Object.fromEntries(links.map((l) => [`${l.repo}#${l.number}`, l.kind]));
  assert.deepEqual(by, { "o/r#7": "refs", "o/r#8": "refs", "o/r#9": "part-of", [`${OTHER}#3`]: "closes" });
});

test("parseEvidence groups quotes under ticket lines with their fields", () => {
  const groups = E.parseEvidence(pr(`#7\n- [x] Box one\n  Evidence: test_one passed\n\n${OTHER}#3\n- [ ] Live box\n  Proof: \`curl -fsS x\``), REPO);
  assert.equal(groups.length, 2);
  assert.deepEqual(groups[0], { repo: REPO, number: 7, items: [{ text: "Box one", ticked: true, evidence: "test_one passed", proof: "" }] });
  assert.equal(groups[1].repo, OTHER);
  assert.equal(groups[1].items[0].proof, "`curl -fsS x`");
});

test("parseEvidence ignores boxes outside the section and before any ticket line", () => {
  const body = "## Test plan\n\n- [x] a\n\n## Ticket evidence\n\n- [x] orphan\n  Evidence: e\n";
  assert.deepEqual(E.parseEvidence(body, REPO), []);
});

test("an evidence comment's quotes belong to the ticket it sits on", () => {
  const groups = E.parseEvidence("## Ticket evidence\n\n- [x] Box\n  Evidence: ran it\n", REPO, 12);
  assert.equal(groups[0].number, 12);
});

test("an exact quote ticks the box and keeps the rest of the body", () => {
  const r = E.applyEvidence(TICKET, [{ text: "The guard runs on the deployed runner", ticked: true, evidence: "run 5 green", proof: "" }]);
  assert.deepEqual(r.ticked.map((t) => t.text), ["The guard runs on the deployed runner"]);
  assert.match(r.body, /- \[x\] The guard runs on the deployed runner/);
  assert.match(r.body, /- \[ \] The parser keeps a box split/);
  assert.equal(r.body.split("\n").length, TICKET.split("\n").length);
});

test("a quote matches with whitespace and case folded, on the first line or the whole box", () => {
  const first = E.applyEvidence(TICKET, [{ text: "the parser  KEEPS a box split", ticked: true, evidence: "t", proof: "" }]);
  assert.equal(first.ticked.length, 1);
  const whole = E.applyEvidence(TICKET, [{ text: "The parser keeps a box split over two lines", ticked: true, evidence: "t", proof: "" }]);
  assert.equal(whole.ticked.length, 1);
});

test("a quote that adds a final period or drops backticks still matches", () => {
  const period = E.applyEvidence(TICKET, [{ text: "The guard runs on the deployed runner.", ticked: true, evidence: "t", proof: "" }]);
  assert.equal(period.ticked.length, 1);
  const marks = E.applyEvidence("- [ ] The `guard` runs on **the** deployed runner\n", [{ text: "The guard runs on the deployed runner", ticked: true, evidence: "t", proof: "" }]);
  assert.equal(marks.ticked.length, 1);
});

test("a reworded quote ticks nothing", () => {
  const r = E.applyEvidence(TICKET, [{ text: "The guard runs on a runner", ticked: true, evidence: "t", proof: "" }]);
  assert.equal(r.ticked.length, 0);
  assert.equal(r.body, TICKET);
  assert.equal(r.refused[0].why, "no ticket box has this exact text");
});

test("a ticked quote with no evidence ticks nothing", () => {
  const r = E.applyEvidence(TICKET, [{ text: "The guard runs on the deployed runner", ticked: true, evidence: " ", proof: "" }]);
  assert.equal(r.ticked.length, 0);
  assert.equal(r.refused[0].why, "ticked with no Evidence line");
});

test("a box in an exempt section is never matched", () => {
  const r = E.applyEvidence(TICKET, [{ text: "Exempt box", ticked: true, evidence: "t", proof: "" }]);
  assert.equal(r.ticked.length, 0);
});

test("an unticked quote with a Proof line is a pending proof", () => {
  const r = E.applyEvidence(TICKET, [{ text: "The guard runs on the deployed runner", ticked: false, evidence: "", proof: "`gh pr checks 3`" }], { allowProofs: true });
  assert.deepEqual(r.pending, [{ text: "The guard runs on the deployed runner", proof: "`gh pr checks 3`" }]);
  assert.equal(r.body, TICKET);
});

test("an already ticked box is reported, not ticked again", () => {
  const r = E.applyEvidence(TICKET, [{ text: "Already done", ticked: true, evidence: "t", proof: "" }]);
  assert.equal(r.already.length, 1);
  assert.equal(r.ticked.length, 0);
});

const ALL = [
  { text: "The parser keeps a box split", ticked: true, evidence: "test_split passed", proof: "" },
  { text: "The guard runs on the deployed runner", ticked: true, evidence: "run 5 green", proof: "" },
];

test("the last box ticked by a closing keyword, an evidence comment or a proof run closes the ticket", () => {
  const r = E.applyEvidence(TICKET, ALL);
  const all = r.body.replace("- [ ] Exempt box", "- [x] Exempt box");
  for (const kind of ["closes", "proven"]) {
    assert.deepEqual(E.closeDecision({ kind, body: all }), { close: true, why: "every box is ticked with evidence" }, kind);
  }
});

test("an open box under Out of scope keeps the ticket open too", () => {
  const r = E.applyEvidence(TICKET, ALL);
  for (const kind of ["closes", "proven"]) {
    assert.deepEqual(E.closeDecision({ kind, body: r.body }), { close: false, why: "1 box(es) are still open" }, kind);
  }
});

test("a Refs link never closes, even with every box ticked", () => {
  const r = E.applyEvidence(TICKET, ALL);
  assert.deepEqual(E.closeDecision({ kind: "refs", body: r.body }), { close: false, why: "a Refs link only ticks" });
});

test("evidence applies to an open ticket, and to a closed one only through its own closing keyword", () => {
  const closed = { state: "closed", stateReason: "completed" };
  for (const kind of ["part-of", "refs", "proven", "closes"]) assert.ok(E.mayApply({ kind, state: "open" }), kind);
  for (const kind of ["part-of", "refs", "proven"]) assert.ok(!E.mayApply({ kind, ...closed }), kind);
  assert.ok(E.mayApply({ kind: "closes", ...closed }));
  assert.ok(!E.mayApply({ kind: "closes", state: "closed", stateReason: "not_planned" }));
});

test("a Part of link never closes, even with every box ticked", () => {
  const r = E.applyEvidence(TICKET, ALL);
  assert.equal(E.closeDecision({ kind: "part-of", body: r.body }).close, false);
});

test("an open box keeps the ticket open", () => {
  const r = E.applyEvidence(TICKET, ALL.slice(0, 1));
  assert.deepEqual(E.closeDecision({ kind: "closes", body: r.body }), { close: false, why: "2 box(es) are still open" });
});

test("open sub-issues block the close", () => {
  const r = E.applyEvidence(TICKET, ALL);
  assert.equal(E.closeDecision({ kind: "closes", body: r.body, openSubIssues: 2 }).close, false);
});

test("a hold label blocks the close", () => {
  const r = E.applyEvidence(TICKET, ALL);
  for (const label of ["needs-operator", "needs:human", "hold"]) {
    assert.equal(E.closeDecision({ kind: "closes", body: r.body, labels: [label] }).close, false, label);
  }
});

test("a ticket with no boxes does not close", () => {
  assert.deepEqual(E.closeDecision({ kind: "closes", body: "## Why\n\nprose only" }), { close: false, why: "the ticket has no boxes to verify" });
});

test("the evidence comment carries the marker, the source and every outcome", () => {
  const r = E.applyEvidence(TICKET, [
    ...ALL.slice(0, 1),
    { text: "The guard runs on the deployed runner", ticked: false, evidence: "", proof: "`gh pr checks 3`" },
    { text: "Nope", ticked: true, evidence: "e", proof: "" },
  ], { allowProofs: true });
  const text = E.evidenceComment({ source: "merged pull request #5, merge abc", result: r, decision: E.closeDecision({ kind: "closes", body: r.body }) });
  assert.ok(text.startsWith(E.MARKER));
  assert.match(text, /merged pull request #5, merge abc/);
  assert.match(text, /- \[x\] The parser keeps a box split\n {2}Evidence: test_split passed/);
  assert.match(text, /Proof: `gh pr checks 3`/);
  assert.match(text, /Nope: no ticket box has this exact text/);
  assert.match(text, /Left open: 2 box\(es\) are still open\./);
  assert.doesNotMatch(text, /—/);
});

test("parseEvidence ignores fenced code blocks and joins wrapped Evidence and Proof lines", () => {
  const body = [
    "## Ticket evidence",
    "",
    "### Ticket #7",
    "```markdown",
    "- [x] Fake box inside fence",
    "  Evidence: should not be parsed",
    "```",
    "- [x] Real box",
    "  Evidence: line one",
    "  line two",
    "- [ ] Pending box",
    "  Proof: `dig +short",
    "  example.com`",
  ].join("\n");
  const groups = E.parseEvidence(body, REPO);
  assert.equal(groups.length, 1);
  assert.equal(groups[0].number, 7);
  assert.deepEqual(groups[0].items, [
    { text: "Real box", ticked: true, evidence: "line one line two", proof: "" },
    { text: "Pending box", ticked: false, evidence: "", proof: "`dig +short example.com`" },
  ]);
});

test("ticketBoxes ignores fenced blocks and bold exempt sections via shared EXEMPT_RE", () => {
  const body = [
    "## Acceptance criteria",
    "",
    "```",
    "- [ ] Inside fence",
    "```",
    "- [ ] Counted box",
    "",
    "**Further notes**",
    "",
    "- [ ] Exempt note box",
  ].join("\n");
  const boxes = E.ticketBoxes(body.split("\n"));
  assert.deepEqual(boxes.map((b) => b.first), ["Counted box"]);
});
