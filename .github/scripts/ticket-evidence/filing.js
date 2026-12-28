"use strict";

// The filing rule of the ticket evidence workflow: every open box of a new
// ticket names how it will be proven, so the ticket is provable from the day
// it is filed instead of waiting on a check nobody defined.
//
// A box names its proof when the box or the lines under it carry one of:
//   - an `Evidence:` or `Proof:` line;
//   - a test name (`test_x`, `x.test.js`, `x_test.py`, `TestX`);
//   - a command in a code span.
// A step only a person can take belongs under `## Out of scope` with its
// reason, as a plain line: an open box there keeps the ticket open.
//
// Pure: body in, unproven box texts out. The workflow posts the one note.

const PROVEN_RE = /\b(?:evidence|proof)\s*:|\btest_\w+|\b\w+\.test\.[cm]?[jt]s\b|\b\w+_test\.(?:py|go)\b|\bTest[A-Z]\w+|`[^`\n]+`/i;
const NOTE_MARKER = "<!-- ticket-evidence:filing -->";
const LABEL = "needs-proof";

/**
 * The unticked boxes that name no proof, in the sections the close guard
 * counts. Epics are the caller's to skip: their boxes list children.
 *
 * @param {string} body
 * @param {(lines: string[]) => Array<{checked: boolean, first: string, full: string}>} ticketBoxes
 * @returns {string[]}
 */
function unprovenBoxes(body, ticketBoxes) {
  return ticketBoxes(String(body || "").split("\n"))
    .filter((b) => !b.checked && !PROVEN_RE.test(b.full))
    .map((b) => b.first.trim());
}

/** True when an issue is an epic or a goal, whose boxes are child lists. */
function isEpic(issue) {
  const title = String((issue && issue.title) || "").trim().toLowerCase();
  const labels = ((issue && issue.labels) || []).map((l) => String(l.name || l).toLowerCase());
  return /^(epic|goal)\b/.test(title) || labels.includes("epic") || labels.includes("goal");
}

/** The one note on a ticket whose boxes name no proof. */
function filingNote(boxes) {
  const { inert } = require("./evidence.js");
  const list = boxes.map((b) => `- [ ] ${inert(b)}`).join("\n");
  return (
    `${NOTE_MARKER}\nThese boxes do not say how they will be proven:\n\n${list}\n\n` +
    "Under each, add an `Evidence:` line naming the test that proves it, or a `Proof:` line with the " +
    "read-only command (in backticks) that shows it after deploy and fails while it is not true. A step only a person can take goes " +
    "under `## Out of scope` with its reason, as a plain line and not as a box. This note updates itself when the body is edited."
  );
}

/** The note once every box names its proof. */
function filingResolved() {
  return `${NOTE_MARKER}\nEvery open box now names its proof.`;
}

module.exports = { PROVEN_RE, NOTE_MARKER, LABEL, unprovenBoxes, isEpic, filingNote, filingResolved };
