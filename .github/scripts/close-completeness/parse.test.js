"use strict";

// Fixture suite for parse.js (infra-public#54). Each fixture reproduces a
// bug class the guard has already regressed on in production (see
// check.issue-close-completeness.yml's header: 2026-07-12, 2026-07-13 Qodo
// review, #47) - this suite exists so the next parser change can be proven
// against these BEFORE merge, not discovered against a live issue after.
//
// Node stdlib only (node:test + node:assert) - no npm runtime dependency.
// Run: node --test .github/scripts/close-completeness/

const test = require("node:test");
const assert = require("node:assert/strict");
const { findUncheckedItems } = require("./parse.js");
const { parseChecklist, classify } = require("./parse.js");

test("checked item is not returned", () => {
  const body = "## Acceptance criteria\n\n- [x] done thing\n";
  assert.deepEqual(findUncheckedItems(body), []);
});

test("unchecked item is returned", () => {
  const body = "## Acceptance criteria\n\n- [ ] not done thing\n";
  assert.deepEqual(findUncheckedItems(body), ["not done thing"]);
});

// FIXED (#58): a new checkbox bullet immediately following an OPEN
// unchecked bullet - no blank line, no header between them - now flushes
// the open bullet to the unchecked list before tracking the new one. This
// is the common real-world Acceptance Criteria shape; the old clobber
// behavior silently dropped every item in a consecutive run except the
// last (a severe false-negative in the LIVE guard).
test("#58 fixed: consecutive unchecked bullets are ALL returned, mixed with checked ones", () => {
  const body = ["- [x] first (done)", "- [ ] second (open)", "- [X] third (done, capital X)", "- [ ] fourth (open)"].join(
    "\n",
  );
  assert.deepEqual(findUncheckedItems(body), ["second (open)", "fourth (open)"]);
});

// The regression fixture #58's acceptance criteria call for explicitly:
// 3+ consecutive unchecked items, the overwhelmingly common shape, ALL
// returned in order.
test("#58 regression: an unbroken run of three unchecked items returns all three", () => {
  const body = "- [ ] item one\n- [ ] item two\n- [ ] item three\n";
  assert.deepEqual(findUncheckedItems(body), ["item one", "item two", "item three"]);
});

test("bug class (a): line-wrapped continuation bullet is tracked and flushed on blank line", () => {
  const body = [
    "- [ ] a long acceptance criterion that wraps",
    "  onto a second line of plain continuation text",
    "",
    "next paragraph",
  ].join("\n");
  const result = findUncheckedItems(body);
  assert.equal(result.length, 1);
  assert.match(result[0], /wraps onto a second line/);
});

// FIXED (#58, same root cause as above): a continuation in progress is
// flushed - with its accumulated continuation text - when a real new
// checkbox bullet follows with no blank line.
test("#58 fixed: an in-progress continuation is flushed intact by an immediately-following real bullet", () => {
  const body = ["- [ ] first item wraps", "  continues here", "- [ ] second item"].join("\n");
  const result = findUncheckedItems(body);
  assert.deepEqual(result, ["first item wraps continues here", "second item"]);
});

test("a bullet-LIKE line that is NOT a valid checkbox correctly flushes the open bullet first (the one path that does work)", () => {
  // Contrast case: THIS is the branch the code's own comment describes
  // ("New bullet starts while tracking previous unchecked one -- flag the
  // old one") - it only actually fires for a line that starts with -/* but
  // does NOT match the stricter checkbox regex (no valid `[ ]`/`[x]`).
  const body = ["- [ ] open item", "- not a checkbox, plain bullet"].join("\n");
  assert.deepEqual(findUncheckedItems(body), ["open item"]);
});

test("bug class (a): continuation is flushed at end of body with no trailing blank line", () => {
  const body = ["## Acceptance criteria", "", "- [ ] wraps to", "  the last line of the body"].join("\n");
  const result = findUncheckedItems(body);
  assert.equal(result.length, 1);
  assert.match(result[0], /wraps to the last line of the body/);
});

test("bug class (b): a checkbox-looking line inside a fenced code block does not count", () => {
  const body = ["## Test plan", "", "```", "- [ ] this is example shell output, not a real checkbox", "```", ""].join(
    "\n",
  );
  assert.deepEqual(findUncheckedItems(body), []);
});

test("bug class (b): fence with an info string still toggles code-block state", () => {
  const body = ["```diff", "- [ ] not a real item, inside a diff fence", "```", "- [ ] this one IS real"].join("\n");
  assert.deepEqual(findUncheckedItems(body), ["this one IS real"]);
});

test("bug class (c): a real ATX header right after an unchecked bullet with no blank line does not swallow the bullet or get eaten as continuation", () => {
  const body = ["- [ ] the last unchecked item", "## Out of scope", "", "- [ ] this one is under a heading that excuses nothing"].join("\n");
  const result = findUncheckedItems(body);
  assert.deepEqual(result, ["the last unchecked item", "this one is under a heading that excuses nothing"]);
});

// KNOWN BUG, tracked in #58: isBoldHeader IS correctly gated to
// currentBulletChecked === null (so a **bold** line while tracking an open
// bullet is never misclassified as a section HEADER - that part of the
// code's comment is accurate). But a **bold** line ALSO starts with a
// literal `*`, so it falls into the SAME clobber-on-bullet-like-line path
// as #58's other cases, rather than genuine continuation text: the open
// bullet gets flushed (correctly) but the bold line's own content is
// discarded. #58's acceptance criteria accept exactly this outcome
// ("correctly flushes the prior bullet"): the bold line is emphasis
// prose, not a checklist item, so dropping ITS text while flagging the
// open bullet is the documented, deliberate behavior - no longer a bug.
test("#58 accepted behavior: a **bold** line after an open bullet flushes the bullet; the bold text itself is prose, not an item", () => {
  const body = ["- [ ] an item whose next line looks bold", "**not actually a header, just emphasis**"].join("\n");
  const result = findUncheckedItems(body);
  // The bold line's text ("not actually a header...") never appears in the
  // output at all - it is silently dropped, not appended as continuation.
  assert.deepEqual(result, ["an item whose next line looks bold"]);
});

test("bug class (c): a **bold** line with nothing open is not mistaken for an item or crash the parser", () => {
  const body = ["**Just a bold lead-in, no open bullet**", "", "- [ ] a real item after"].join("\n");
  assert.deepEqual(findUncheckedItems(body), ["a real item after"]);
});

for (const heading of ["Out of scope", "Blocked by", "Reverse-if-wrong", "Candidate", "Further notes"]) {
  test(`an unchecked item under "${heading}" counts: no heading excuses an open box`, () => {
    const body = ["## Acceptance criteria", "", "- [ ] a real open item", "", `## ${heading}`, "", "- [ ] one more"].join(
      "\n",
    );
    assert.deepEqual(findUncheckedItems(body), ["a real open item", "one more"]);
  });
}

test("bug class (d): items before and after a section change both count", () => {
  const body = [
    "## Out of scope",
    "",
    "- [ ] one under Out of scope",
    "",
    "## Test plan",
    "",
    "- [ ] this one counts",
  ].join("\n");
  assert.deepEqual(findUncheckedItems(body), ["one under Out of scope", "this one counts"]);
});

test("bug class (d): a wrapped item under Out of scope does not leak into the next section", () => {
  const body = [
    "## Out of scope",
    "",
    "- [ ] an item that wraps",
    "  and goes on",
    "- [ ] a second item",
    "",
    "## Acceptance criteria",
    "",
    "- [ ] real item",
  ].join("\n");
  assert.deepEqual(findUncheckedItems(body), ["an item that wraps and goes on", "a second item", "real item"]);
});

test("item text is capped at 150 characters", () => {
  const long = "x".repeat(300);
  const body = `- [ ] ${long}`;
  const result = findUncheckedItems(body);
  assert.equal(result.length, 1);
  assert.equal(result[0].length, 150);
});

test("empty body returns an empty list", () => {
  assert.deepEqual(findUncheckedItems(""), []);
});

test("null/undefined body does not throw and returns an empty list", () => {
  assert.deepEqual(findUncheckedItems(null), []);
  assert.deepEqual(findUncheckedItems(undefined), []);
});

test("a body with no checkboxes at all returns an empty list", () => {
  const body = "Just prose, no acceptance criteria section at all.";
  assert.deepEqual(findUncheckedItems(body), []);
});

test("asterisk bullets are recognized the same as hyphen bullets", () => {
  const body = "* [ ] an asterisk-style unchecked item";
  assert.deepEqual(findUncheckedItems(body), ["an asterisk-style unchecked item"]);
});

// "Nothing unchecked" is two different facts. Every criterion met
// and no criteria at all both used to read as a pass, so an issue written in
// prose opted out of the guard while the guard reported success.

test("total counts checked and unchecked items", () => {
  const body = "## Acceptance criteria\n\n- [x] a\n- [X] b\n- [ ] c\n";
  assert.deepEqual(parseChecklist(body), { unchecked: ["c"], total: 3 });
});

test("consecutive unchecked bullets each count once", () => {
  const body = "## Acceptance criteria\n- [ ] one\n- [ ] two\n- [ ] three\n";
  assert.equal(parseChecklist(body).total, 3);
});

test("a wrapped multi-line bullet counts once", () => {
  const body = "## Acceptance criteria\n\n- [ ] first line\n  continued here\n";
  assert.equal(parseChecklist(body).total, 1);
});

test("a prose-only body has no criteria", () => {
  const body = "## What\n\nThe thing is broken. Fix it so that it works.\n";
  assert.deepEqual(parseChecklist(body), { unchecked: [], total: 0 });
  assert.equal(classify(body).state, "no-criteria");
});

test("empty, null and undefined bodies have no criteria", () => {
  for (const body of ["", null, undefined]) {
    assert.equal(classify(body).state, "no-criteria");
  }
});

test("checkboxes inside a fenced code block are not criteria", () => {
  const body = "Example template:\n\n```\n- [ ] not a real criterion\n- [x] nor this\n```\n";
  assert.equal(parseChecklist(body).total, 0);
  assert.equal(classify(body).state, "no-criteria");
});

test("checkboxes under Out of scope do not make a criteria-free issue look complete", () => {
  const body = "## What\n\nProse only.\n\n## Out of scope\n\n- [x] later thing\n- [x] other thing\n";
  assert.equal(parseChecklist(body).total, 0);
  assert.equal(classify(body).state, "no-criteria");
});

test("an unchecked Out of scope item keeps an otherwise complete issue open", () => {
  const body = "## Acceptance criteria\n\n- [x] done\n\n## Out of scope\n\n- [ ] later\n";
  assert.deepEqual(classify(body), { state: "open-items", unchecked: ["later"], total: 1 });
});

test("classify: some unchecked is open-items", () => {
  const body = "## Acceptance criteria\n\n- [x] a\n- [ ] b\n";
  assert.deepEqual(classify(body), { state: "open-items", unchecked: ["b"], total: 2 });
});

test("classify: all checked is all-checked", () => {
  const body = "## Acceptance criteria\n\n- [x] a\n- [x] b\n";
  assert.deepEqual(classify(body), { state: "all-checked", unchecked: [], total: 2 });
});

test("findUncheckedItems is unchanged for a criteria-free body", () => {
  assert.deepEqual(findUncheckedItems("Just prose."), []);
});

const { noCriteriaNote, hasNoCriteriaNote, NO_CRITERIA_MARKER } = require("./parse.js");

test("the no-criteria note carries its marker and says nothing was verified", () => {
  const note = noCriteriaNote();
  assert.ok(note.includes(NO_CRITERIA_MARKER));
  assert.match(note, /no acceptance criteria to verify/);
  assert.match(note, /force-close/);
});

test("hasNoCriteriaNote finds the marker and ignores everything else", () => {
  assert.equal(hasNoCriteriaNote([{ user: { login: "github-actions[bot]" }, body: noCriteriaNote() }]), true);
  assert.equal(hasNoCriteriaNote([{ body: "hello" }, { body: null }, {}]), false);
  assert.equal(hasNoCriteriaNote([]), false);
  assert.equal(hasNoCriteriaNote(undefined), false);
});

test("only the guard's own notes match, and only with the marker first", () => {
  const quoted = { user: { login: "someone" }, body: noCriteriaNote() };
  const inline = { user: { login: "github-actions[bot]" }, body: "see " + noCriteriaNote() };
  const unsigned = { body: noCriteriaNote() };
  assert.equal(hasNoCriteriaNote([quoted, inline, unsigned]), false);
  assert.equal(hasNoCriteriaNote([quoted, { user: { login: "github-actions[bot]" }, body: noCriteriaNote() }]), true);
});

const { reopenNote, findReopenNote, reopenCount, REOPEN_MARKER } = require("./parse.js");

test("the reopen note carries its marker, lists the items and names no way round", () => {
  const note = reopenNote(["a", "b"]);
  assert.ok(note.startsWith(REOPEN_MARKER));
  assert.match(note, /- \[ \] a\n- \[ \] b/);
  assert.match(note, /2 unchecked item\(s\)/);
  assert.match(note, /whatever the reason/);
  assert.doesNotMatch(note, /force-close|goes under/);
  assert.doesNotMatch(note, /\(reopen/);
  assert.match(reopenNote(["a"], 3), /\(reopen 3\)/);
});

test("findReopenNote and reopenCount read the earlier note", () => {
  assert.equal(findReopenNote([{ body: "hi" }, {}, null]), undefined);
  assert.equal(findReopenNote(undefined), undefined);
  const note = { id: 9, user: { login: "github-actions[bot]" }, body: reopenNote(["a"]) };
  assert.equal(findReopenNote([{ body: "hi" }, note]), note);
  assert.equal(reopenCount(undefined), 0);
  assert.equal(reopenCount(note), 1);
  assert.equal(reopenCount({ body: reopenNote(["a"], 4) }), 4);
});

test("findReopenNote skips a quoted or inline marker", () => {
  const quoted = { id: 1, user: { login: "someone" }, body: reopenNote(["a"]) };
  const inline = { id: 2, user: { login: "github-actions[bot]" }, body: "see " + reopenNote(["a"]) };
  assert.equal(findReopenNote([quoted, inline]), undefined);
});

const { EXEMPT_RE } = require("./parse.js");

test("EXEMPT_RE is exported and matches all exempt section names", () => {
  assert.ok(EXEMPT_RE instanceof RegExp);
  for (const name of ["out of scope", "blocked by", "reverse-if-wrong", "candidate", "further notes", "notes"]) {
    assert.ok(EXEMPT_RE.test(name), name);
  }
  assert.equal(EXEMPT_RE.test("acceptance criteria"), false);
});

test("a bold Out of scope header excuses no open box", () => {
  const body = ["## Acceptance criteria", "", "- [x] done", "", "**Out of scope**", "", "- [ ] later"].join("\n");
  assert.deepEqual(parseChecklist(body), { unchecked: ["later"], total: 1 });
});

test("bold line immediately after an open bullet flushes it without entering an exempt section", () => {
  const body = ["- [ ] open item", "**Out of scope**", "- [ ] still counted"].join("\n");
  assert.deepEqual(findUncheckedItems(body), ["open item", "still counted"]);
});

test("continuation text is capped at 150 characters across multiple lines", () => {
  const first = "a".repeat(140);
  const body = [`- [ ] ${first}`, "b".repeat(50), "c".repeat(50)].join("\n");
  const [item] = findUncheckedItems(body);
  assert.equal(item.length, 150);
  assert.equal(item, `${first} ${"b".repeat(9)}`);
});

test("consecutive mixed hyphen and asterisk bullets all count and flush in order", () => {
  const body = ["- [ ] first", "* [ ] second", "- [x] third", "* [X] fourth", "- [ ] fifth"].join("\n");
  assert.deepEqual(parseChecklist(body), { unchecked: ["first", "second", "fifth"], total: 5 });
});

// The same rows as the guard that refuses the close before it is sent.
for (const line of ["* [ ] open", "+ [ ] open", "1. [ ] open", "2) [ ] open", "  - [ ] open", "> - [ ] open", "- [\t] open", "- 1. [ ] open", "- [ ] open\r"]) {
  test(`a box in any form counts: ${JSON.stringify(line)}`, () => {
    assert.deepEqual(findUncheckedItems(`- [x] done\n${line}\n- [x] done`), ["open"]);
  });
}

test("an unchecked box with no text counts", () => {
  assert.deepEqual(findUncheckedItems("- [ ]\n- [x] done"), ["(a box with no text)"]);
});

test("an example in any code fence is no box, and a box after it counts", () => {
  for (const [open, inner, close] of [["```", "x", "```"], ["~~~md", "```", "~~~"], ["````", "```", "````"]]) {
    const body = [open, inner, "- [ ] an example", close, "- [ ] real"].join("\n");
    assert.deepEqual(findUncheckedItems(body), ["real"], open);
  }
});

test("a fence that never ends hides no box", () => {
  const body = ["> ```", "> an example", "", "- [ ] open", "- [x] done", "- [ ] also open"].join("\n");
  assert.deepEqual(findUncheckedItems(body), ["open", "also open"]);
});

test("a link with an empty label is no box", () => {
  assert.equal(parseChecklist("- [ ](https://example.com) a link").total, 0);
});
