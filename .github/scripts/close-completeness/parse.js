"use strict";

// Pure checklist parser for the issue-close-completeness guard
// (check.issue-close-completeness.yml). Extracted verbatim from the inline
// github-script step (infra-public#52/#53) so it has a testable seam - the
// guard mutates issue state (reopen + comment) in production and has
// already needed three rounds of post-merge parser bug fixes (2026-07-12,
// 2026-07-13 Qodo review, #47) with no test surface catching any of them.
//
// This module owns ONLY the markdown state machine: body string in,
// unchecked-item list out. No GitHub API access here - the workflow step
// keeps all Octokit/`core` I/O.
//
// An unticked box counts under every heading: a ticket is never closed while
// one of its boxes is unticked. EXEMPT_RE only decides which sections hold
// criteria, for the "no criteria" state and for the ticket evidence workflow.

const EXEMPT_RE = /out of scope|blocked by|reverse-if-wrong|candidate|further notes|notes$/;
const FENCE_RE = /^(?:>\s*)*(`{3,}(?=[^`]*$)|~{3,})(.*)$/;
const ATX_HEADER_RE = /^#{1,6}\s+/;
const BOLD_HEADER_RE = /^(\*\*|__)[^*\n]*(\*\*)/;
const LIST_ITEM_RE = /^(?:>\s*)*(?:(?:[-*+]|\d+[.)])\s+)+\[([\sxX])\](?:\s+(.*)|$)/;
const NO_TEXT = "(a box with no text)";
const MAX_ITEM_LENGTH = 150;

/**
 * For each line, whether it belongs to a fenced block. A block ends with its
 * own mark, at least as long, and nothing after it. One that never ends hides
 * nothing below its first line: GitHub may have ended it with the quote or the
 * list item it stands in.
 */
function fencedLines(lines) {
  const fenced = lines.map(() => false);
  let fence = "";
  let start = 0;
  lines.forEach((line, i) => {
    const mark = FENCE_RE.exec(line);
    if (!fence) {
      if (!mark) return;
      fence = mark[1];
      start = i;
      fenced[i] = true;
    } else if (mark && mark[1].startsWith(fence) && !mark[2].trim()) {
      fenced.fill(true, start, i + 1);
      fence = "";
    }
  });
  return fenced;
}

/**
 * An ATX (#) header is unambiguous and always a real header, even while
 * tracking a multi-line bullet continuation -- unlike a bold (**text** or
 * __text__) line, which could be either a real header OR a trimmed
 * continuation line, so that alternative is gated to not-tracking only.
 */
function isSectionHeader(line, trackingBullet) {
  if (ATX_HEADER_RE.test(line)) return true;
  return !trackingBullet && BOLD_HEADER_RE.test(line);
}

function isExemptHeader(line) {
  return EXEMPT_RE.test(line.toLowerCase().replace(/[#*_]/g, ""));
}

function resetBullet(state) {
  state.currentBulletChecked = null;
  state.currentBulletText = "";
}

function flushPendingBullet(state) {
  if (state.currentBulletChecked === false && state.currentBulletText.trim()) {
    state.uncheckedItems.push(state.currentBulletText.trim());
  }
  resetBullet(state);
}

function handleCheckboxLine(state, match) {
  if (!state.exemptSection) state.total += 1;
  // Flush any still-open unchecked bullet before starting to track this one (#58).
  flushPendingBullet(state);

  const isChecked = /x|X/.test(match[1]);
  if (isChecked) {
    resetBullet(state);
    return;
  }

  state.currentBulletChecked = false;
  state.currentBulletText = (match[2] || NO_TEXT).slice(0, MAX_ITEM_LENGTH);
}

function handleContinuationLine(state, line) {
  if (state.currentBulletChecked !== false) return;

  if (line.length > 0 && !/^[-*]/.test(line)) {
    const remaining = Math.max(0, MAX_ITEM_LENGTH - state.currentBulletText.length - 1);
    if (remaining > 0) {
      state.currentBulletText += " " + line.slice(0, remaining);
    }
    return;
  }

  // A new non-checkbox bullet or an empty line ends continuation and flags the open bullet.
  flushPendingBullet(state);
}

/**
 * Parse the checklist in an issue body: the unchecked (`- [ ]`) acceptance/
 * test items under every heading, and how many criteria there are IN TOTAL
 * (checked or not). Fenced code blocks count for neither. A box in an exempt
 * section (Out of scope / Blocked by / Reverse-if-wrong / Candidate / Further
 * notes) is no criterion, so it is not in the total. Each unchecked item is
 * capped at 150 characters and multi-line (continuation-wrapped) bullets are
 * tracked across lines.
 *
 * `total` exists because "nothing unchecked" means two different things: every
 * criterion was met, or there were no criteria to meet. The guard used to
 * treat both as a pass.
 *
 * @param {string} body
 * @returns {{unchecked: string[], total: number}}
 */
function parseChecklist(body) {
  const lines = (body || "").split("\n").map((raw) => raw.trim());
  const fenced = fencedLines(lines);
  const state = {
    exemptSection: false,
    currentBulletChecked: null,
    currentBulletText: "",
    uncheckedItems: [],
    total: 0,
  };

  for (const [i, line] of lines.entries()) {
    if (fenced[i]) continue;

    if (isSectionHeader(line, state.currentBulletChecked !== null)) {
      flushPendingBullet(state);
      state.exemptSection = isExemptHeader(line);
      continue;
    }

    const listItemMatch = LIST_ITEM_RE.exec(line);
    if (listItemMatch) {
      handleCheckboxLine(state, listItemMatch);
    } else {
      handleContinuationLine(state, line);
    }
  }

  flushPendingBullet(state);
  return { unchecked: state.uncheckedItems, total: state.total };
}

/**
 * The unchecked items only. Kept as the stable seam the fixture suite pins.
 *
 * @param {string} body
 * @returns {string[]}
 */
function findUncheckedItems(body) {
  return parseChecklist(body).unchecked;
}

/**
 * Three states, not two:
 *   "open-items"  at least one unchecked box, anywhere  -> not done
 *   "all-checked" some criteria, all checked            -> done
 *   "no-criteria" no checkbox criteria at all           -> unknowable
 * The third is not a pass: a guard that examined nothing cannot say the work
 * was verified.
 *
 * @param {string} body
 * @returns {{state: "open-items"|"all-checked"|"no-criteria", unchecked: string[], total: number}}
 */
function classify(body) {
  const { unchecked, total } = parseChecklist(body);
  if (unchecked.length > 0) return { state: "open-items", unchecked, total };
  if (total === 0) return { state: "no-criteria", unchecked, total };
  return { state: "all-checked", unchecked, total };
}

const NO_CRITERIA_MARKER = "<!-- close-completeness:no-criteria -->";

/**
 * The note posted when an issue is closed as completed with no checkbox
 * criteria. It does NOT reopen: an issue without checkboxes is legitimate to
 * have, and reopening every prose issue would punish trivial ones. The point
 * is that the close no longer looks verified when nothing was examined.
 *
 * @returns {string}
 */
function noCriteriaNote() {
  return (
    `${NO_CRITERIA_MARKER}\n` +
    "\ud83d\udd0e **Closed as completed with no acceptance criteria to verify.** " +
    "The close-completeness guard checks `- [ ]` items outside the exempt sections; " +
    "this issue has none, so the guard examined nothing and the close stands by " +
    "default, not because the work was checked.\n\n" +
    "If \"done\" rests on criteria written as prose, restate them as checkboxes. " +
    "Otherwise add one line saying how you confirmed it. Close as *not planned* or " +
    "add a `force-close` label to skip this note."
  );
}

// The identity the workflow's default token posts as. Only its own notes
// count, and only when the marker opens the body, so a comment that quotes a
// marker is never matched or overwritten.
const GUARD_LOGIN = "github-actions[bot]";

/**
 * True when the guard itself wrote this comment and it opens with the marker.
 *
 * @param {{user?: {login?: string}, body?: string} | null | undefined} c
 * @param {string} marker
 * @returns {boolean}
 */
function isGuardNote(c, marker) {
  return Boolean(
    c && c.user && c.user.login === GUARD_LOGIN && (c.body || "").startsWith(marker),
  );
}

/**
 * True when the note was already posted, so reopening and re-closing an issue
 * does not stack copies.
 *
 * @param {Array<{user?: {login?: string}, body?: string}>} comments
 * @returns {boolean}
 */
function hasNoCriteriaNote(comments) {
  return (comments || []).some((c) => isGuardNote(c, NO_CRITERIA_MARKER));
}

const REOPEN_MARKER = "<!-- close-completeness:reopened -->";

/**
 * The note posted when the guard reopens a ticket that was closed with
 * unchecked items. It carries a marker so a later reopen of the same issue
 * edits this one comment instead of posting another (two completed closes
 * of one issue over a manual-only box produced two reopen comments).
 *
 * The text says what to do with a box no agent can prove: the ticket stays
 * open for the maintainer to decide.
 *
 * @param {string[]} items the unchecked items
 * @param {number} [count] how many times the guard has reopened this issue
 * @param {string} [why] why it does not count as folded into another ticket
 * @returns {string}
 */
function reopenNote(items, count = 1, why = "") {
  const list = (items || []).map((i) => `- [ ] ${i}`).join("\n");
  const times = count > 1 ? ` (reopen ${count})` : "";
  return (
    `${REOPEN_MARKER}\n` +
    `\ud83d\udea7 **Reopened by the close-completeness guard**${times} \u2014 closed but still has ${(items || []).length} unchecked item(s):\n\n${list}\n\n` +
    "A ticket is never closed while one of its boxes is unticked, whatever the reason, label or heading. " +
    "Tick a box only with its proof beside it; do not take it out, strike it or reword it. " +
    "A ticket that looks dead, or a box nobody can prove from here, stays open with one comment that says why, for the maintainer to decide. " +
    "The one exception is a ticket closed as not planned with the comment \"Folded into URL\", when that open ticket holds each open box word for word, with this ticket's number behind it. " +
    (why ? `Here ${why}. ` : "") +
    "A later reopen edits this comment rather than adding another."
  );
}

/**
 * The guard's earlier reopen note on this issue, if any, so a repeat reopen
 * updates it in place.
 *
 * @param {Array<{id?: number, body?: string}>} comments
 * @returns {{id?: number, body?: string} | undefined}
 */
function findReopenNote(comments) {
  return (comments || []).find((c) => isGuardNote(c, REOPEN_MARKER));
}

/**
 * The reopen count recorded in an earlier note: 1 for a note with no count,
 * 0 when there is no note.
 *
 * @param {{body?: string} | undefined} note
 * @returns {number}
 */
function reopenCount(note) {
  if (!note) return 0;
  const m = /\(reopen (\d+)\)/.exec(note.body || "");
  return m ? Number(m[1]) : 1;
}

module.exports = {
  EXEMPT_RE,
  GUARD_LOGIN,
  isGuardNote,
  findUncheckedItems,
  parseChecklist,
  classify,
  noCriteriaNote,
  hasNoCriteriaNote,
  NO_CRITERIA_MARKER,
  reopenNote,
  findReopenNote,
  reopenCount,
  REOPEN_MARKER,
};
