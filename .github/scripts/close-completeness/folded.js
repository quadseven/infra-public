"use strict";

// The close guard's one exception: a ticket closed as not planned stands closed
// with open boxes when its closing comment says "Folded into URL" and that one
// other open ticket of the same owner holds each of them word for word, open or
// ticked, with this ticket's number behind it: (#N), or (OWNER/NAME#N) from
// another repository. The closing hook of our agents holds the same rule before
// the close; this file holds it for every close that did not pass the hook.
//
// No GitHub access here: the workflow step hands in `read`. Whatever cannot be
// read or compared is not folded, so the ticket is reopened.

const BOX_RE = /^[\s>]*(?:(?:[-*+]|\d+[.)])\s+)+\[([\sxX])\](?=\s|$)(.*)/;
const FENCE_RE = /^[\s>]*(`{3,}(?=[^`]*$)|~{3,})(.*)/;
const BLOCK_RE = /^(?:(?:[-*+]|\d+[.)])\s|#{1,6}\s|`{3}|~{3})/;
const QUOTE_RE = /^\s*(?:>\s?)+/;
const FOLDED_RE = /\bfolded into\s+(\S+)/gi;
const NAMED_RE = /github\.com\/([\w.-]+\/[\w.-]+)\/(?:issues|pull)\/(\d+)|(?<![\w./-])((?:[\w.-]+\/)?[\w.-]+)?#(\d+)\b/g;
const NAMED_BOXES = 10;

const words = (text) => text.split(/\s+/).filter(Boolean).join(" ");

/** How far a line is indented, with a tab running to the next column of four. */
function indentOf(line) {
  let column = 0;
  for (const ch of line) {
    if (ch === "\t") column += 4 - (column % 4);
    else if (/\s/.test(ch)) column += 1;
    else break;
  }
  return column;
}

/**
 * The boxes of a text: `found` outside of examples, `inside` those in an example
 * that never ends. Each is { ticked, lines }, and `lines` holds the box and what
 * stands under it, with single blanks.
 */
function boxesOf(body) {
  const at = { found: [], inside: [], fence: "", under: null, depth: 0, blank: false };
  for (const line of (body || "").split(/\r\n|\r|\n/)) {
    const mark = FENCE_RE.exec(line);
    const box = mark ? null : BOX_RE.exec(line);
    if (box) takeBox(at, box, line);
    if (!box || at.fence) takeText(at, line.replace(QUOTE_RE, ""));
    if (mark) takeFence(at, mark);
  }
  return { found: at.found, inside: at.inside };
}

function takeBox(at, box, line) {
  const entry = { ticked: /x/i.test(box[1]), lines: [words(box[2])] };
  if (at.fence) {
    at.inside.push(entry);
    return;
  }
  at.found.push(entry);
  at.under = entry.lines;
  at.depth = indentOf(line.replace(QUOTE_RE, ""));
  at.blank = false;
}

/** A line of prose: it belongs to the box above it when it is indented deeper, or runs on without a blank line. */
function takeText(at, bare) {
  const text = words(bare);
  if (!text) {
    at.blank = true;
  } else if (at.under && (indentOf(bare) > at.depth || !(at.blank || BLOCK_RE.test(text)))) {
    at.under.push(text);
    at.blank = false;
  } else {
    at.under = null;
  }
}

function takeFence(at, mark) {
  if (!at.fence) {
    at.fence = mark[1];
  } else if (mark[1].startsWith(at.fence) && !mark[2].trim()) {
    at.fence = "";
    at.inside = [];
  }
}

function openBoxes(body) {
  const { found, inside } = boxesOf(body);
  return [...found, ...inside].filter((box) => !box.ticked).map((box) => box.lines);
}

/** The boxes that `body` does not hold. One box there stands for one box here. */
function missing(boxes, body, pointers) {
  const left = boxesOf(body).found.map((box) => box.lines);
  return boxes.filter((box) => {
    const forms = pointers.flatMap((pointer) => [0, box.length - 1].map((at) =>
      box.map((line, k) => (k === at ? line + pointer : line))));
    const same = left.findIndex((lines) => forms.some((form) => form.every((line, k) => line === lines[k])));
    if (same < 0) return true;
    left.splice(same, 1);
    return false;
  });
}

/** The tickets that `text` names, written in a comment of `home`. */
function namesIn(text, owner, home) {
  const names = new Set();
  for (const [, urlRepo, urlNumber, repo, number] of text.matchAll(NAMED_RE)) {
    const name = urlRepo || repo || home;
    names.add(`${name.includes("/") ? name : `${owner}/${name}`}#${urlNumber || number}`.toLowerCase());
  }
  return [...names];
}

/** The one other ticket of this owner that the comment says this one is folded into, or null. */
function foldedInto(comment, owner, home, number) {
  const intos = [...(comment || "").matchAll(FOLDED_RE)].map((match) => match[1]);
  const named = intos.flatMap((into) => namesIn(into, owner, home));
  if (intos.length !== 1 || named.length !== 1) return null;
  const [other] = named;
  const ours = other.split("/")[0] === owner.toLowerCase();
  return ours && other !== `${home}#${number}`.toLowerCase() ? other : null;
}

/** The text of an open ticket, or null when it is not one or cannot be read. */
async function openTicketText(name, read) {
  const [place, number] = name.split("#");
  try {
    const ticket = await read(...place.split("/"), Number(number));
    const open = ticket.state === "open" && !ticket.pull_request && typeof ticket.body === "string";
    return open ? ticket.body : null;
  } catch {
    return null; // Not readable from here, so not folded: the caller reopens.
  }
}

function nameBoxes(boxes) {
  const list = boxes.slice(0, NAMED_BOXES).map(([line]) => `"${(line || "(a box with no text)").slice(0, 150)}"`);
  return list.join("; ") + (boxes.length > NAMED_BOXES ? `; and ${boxes.length - NAMED_BOXES} more` : "");
}

/**
 * Why this ticket is not folded into another one, or null when it is.
 *
 * @param {object} ask
 * @param {string} ask.owner
 * @param {string} ask.repo
 * @param {number} ask.number the closed ticket
 * @param {string|null} ask.body its text
 * @param {number} ask.counted how many open boxes the guard counted in that text
 * @param {string|null} ask.comment the closer's last comment on it
 * @param {string|null} ask.reason its state_reason
 * @param {(owner: string, repo: string, number: number) => Promise<object>} ask.read reads a ticket
 * @returns {Promise<string|null>}
 */
async function notFolded({ owner, repo, number, body, counted, comment, reason, read }) {
  const home = `${owner}/${repo}`;
  const other = foldedInto(comment, owner, home, number);
  if (!other) return "its closing comment does not name one other ticket of this owner as `Folded into URL`";
  if (reason !== "not_planned") return "a folded ticket is closed as not planned";
  const boxes = openBoxes(body);
  if (!boxes.length || boxes.length < counted) {
    return `${counted} open box(es) were counted and ${boxes.length} can be compared`;
  }
  const there = await openTicketText(other, read);
  if (there === null) return `${other} is no open ticket that can be read`;
  const pointers = [` (${home}#${number})`];
  if (other.split("#")[0] === home.toLowerCase()) pointers.push(` (#${number})`);
  const lost = missing(boxes, there, pointers);
  return lost.length
    ? `${other} does not hold, word for word and with${pointers.at(-1)} behind it: ${nameBoxes(lost)}`
    : null;
}

module.exports = { boxesOf, openBoxes, missing, notFolded };
