"use strict";

// Pure engine for the ticket evidence workflow (ticket-evidence.yml).
//
// A pull request body, or an evidence comment on a ticket, carries a
// `## Ticket evidence` section. Under a ticket line (`#N` or `owner/repo#N`)
// it quotes each box of that ticket and gives the proof under it:
//
//   ## Ticket evidence
//
//   #123
//   - [x] The parser keeps a box split over two lines
//     Evidence: test_multiline_box passed (`node --test` -> `ok 4`)
//   - [ ] The guard runs on the deployed runner
//     Proof: `gh run list -R o/r --workflow guard.yml --limit 1`
//
// A ticked quote with an `Evidence:` line ticks the ticket box whose text it
// matches exactly (whitespace collapsed, case folded). An unticked quote with
// a `Proof:` line is a pending proof: a read-only command to run after
// deploy. Nothing else ticks anything.
//
// This module owns only text in, decisions out. The workflow step keeps all
// GitHub I/O. The close decision reuses the close-completeness parser, so
// this closer and the guard cannot disagree about what an open box is.

const { classify } = require("../close-completeness/parse.js");

const SECTION = "ticket evidence";
const MARKER = "<!-- ticket-evidence v1 -->";
// Labels that keep a ticket open whatever its boxes say: a person or a
// decision is still owed.
const HOLD_LABELS = ["needs-operator", "hold", "wontfix"];
const EVIDENCE_WIDTH = 600;

const REF = String.raw`(?:([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+))?#(\d+)`;
const LINK_RE = new RegExp(
  String.raw`\b(part\s+of|refs?|close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+(` +
    REF + String.raw`(?:\s*(?:,|and)\s*` + REF + String.raw`)*)`,
  "gi",
);
const REF_RE = new RegExp(REF, "g");
const TICKET_LINE_RE = new RegExp(String.raw`^(?:#{3,6}\s+)?(?:ticket\s+)?` + REF + String.raw`\b[^\[]*$`, "i");
const BOX_RE = /^[-*]\s+\[([ xX])\]\s+(.*)$/;
const EXEMPT_RE = /out of scope|blocked by|reverse-if-wrong|candidate|further notes|notes$/;

/** Whitespace collapsed and case folded: the only equality a quote gets. */
function norm(text) {
  return String(text || "").replace(/\s+/g, " ").trim().toLowerCase();
}

/** The body without HTML comments and inline code spans. */
function stripNoise(body) {
  return String(body || "").replace(/<!--[\s\S]*?-->/g, "").replace(/`[^`\n]*`/g, "");
}

/**
 * The tickets a pull request body links, with the strongest link kind each:
 * "closes" (a closing keyword), "refs" or "part-of". Only `Part of` is a
 * partial delivery; the others may close the ticket once every box is ticked.
 *
 * @param {string} body
 * @param {string} repo the pull request's own owner/name
 * @returns {Array<{repo: string, number: number, kind: string}>}
 */
function parseLinks(body, repo) {
  const rank = { "part-of": 1, refs: 2, closes: 3 };
  const found = new Map();
  for (const m of stripNoise(body).matchAll(LINK_RE)) {
    const word = m[1].toLowerCase().replace(/\s+/g, " ");
    const kind = word === "part of" ? "part-of" : word.startsWith("ref") ? "refs" : "closes";
    for (const r of m[2].matchAll(REF_RE)) {
      const key = `${(r[1] || repo).toLowerCase()}#${r[2]}`;
      const prev = found.get(key);
      if (!prev || rank[kind] > rank[prev.kind]) {
        found.set(key, { repo: r[1] || repo, number: Number(r[2]), kind });
      }
    }
  }
  return [...found.values()];
}

/**
 * The `## Ticket evidence` section's groups. A group with no ticket line
 * before it belongs to `fallback` (the ticket an evidence comment sits on).
 *
 * @param {string} body
 * @param {string} repo the default owner/name for a bare `#N`
 * @param {number} [fallback] the ticket number for quotes before any ticket line
 * @returns {Array<{repo: string, number: number, items: Array<{text: string, ticked: boolean, evidence: string, proof: string}>}>}
 */
function parseEvidence(body, repo, fallback) {
  const groups = new Map();
  let inSection = false;
  let inCode = false;
  let current = fallback ? { repo, number: Number(fallback) } : null;
  let item = null;
  const group = (t) => {
    const key = `${t.repo.toLowerCase()}#${t.number}`;
    if (!groups.has(key)) groups.set(key, { repo: t.repo, number: t.number, items: [] });
    return groups.get(key);
  };
  for (const raw of String(body || "").replace(/\r/g, "").split("\n")) {
    const line = raw.trim();
    if (/^```/.test(line)) {
      inCode = !inCode;
      continue;
    }
    if (inCode) continue;
    const heading = /^(#{1,2})\s+(.*)$/.exec(line);
    if (heading) {
      inSection = norm(heading[2].replace(/[#*_:]/g, "")) === SECTION;
      item = null;
      continue;
    }
    if (!inSection) continue;
    const ticket = TICKET_LINE_RE.exec(line);
    if (ticket && !BOX_RE.test(line)) {
      current = { repo: ticket[1] || repo, number: Number(ticket[2]) };
      item = null;
      continue;
    }
    const box = BOX_RE.exec(line);
    if (box) {
      item = null;
      if (!current) continue;
      item = { text: box[2].trim(), ticked: box[1] !== " ", evidence: "", proof: "" };
      group(current).items.push(item);
      continue;
    }
    const field = /^(evidence|proof)\s*:\s*(.*)$/i.exec(line);
    if (field && item) {
      const key = field[1].toLowerCase();
      item[key] = (item[key] ? item[key] + " " : "") + field[2].trim();
      continue;
    }
    if (item && line && (item.evidence || item.proof)) {
      // A wrapped evidence or proof line continues the last field.
      const key = item.proof && !item.evidence ? "proof" : "evidence";
      item[key] += " " + line;
    }
  }
  return [...groups.values()];
}

/**
 * The ticket's countable boxes: outside code fences and exempt sections,
 * as the close-completeness parser counts them. Each carries its line index,
 * its first-line text and its text joined over continuation lines.
 */
function ticketBoxes(lines) {
  const boxes = [];
  let inCode = false;
  let skipping = false;
  let last = null;
  lines.forEach((raw, index) => {
    const line = raw.trim();
    if (/^```[^`]*$/.test(line)) {
      inCode = !inCode;
      last = null;
      return;
    }
    if (inCode) return;
    if (/^#{1,6}\s+/.test(line) || (last === null && /^(\*\*|__)[^*\n]*(\*\*)/.test(line))) {
      skipping = EXEMPT_RE.test(line.toLowerCase().replace(/[#*_]/g, ""));
      last = null;
      return;
    }
    const box = BOX_RE.exec(line);
    if (box) {
      last = null;
      if (skipping) return;
      last = { index, checked: box[1] !== " ", first: box[2], full: box[2] };
      boxes.push(last);
      return;
    }
    if (last && line && !/^[-*]/.test(line)) {
      last.full += " " + line;
    } else {
      last = null;
    }
  });
  return boxes;
}

/**
 * Apply quoted evidence to a ticket body.
 *
 * @param {string} body the ticket body
 * @param {Array<{text: string, ticked: boolean, evidence: string, proof: string}>} items
 * @returns {{body: string, ticked: Array, already: Array, pending: Array, refused: Array}}
 *   ticked: boxes this evidence ticked; already: quoted boxes that were ticked
 *   before; pending: unticked boxes with a Proof command; refused: quotes that
 *   tick nothing, with the reason.
 */
function applyEvidence(body, items) {
  const lines = String(body || "").split("\n");
  const boxes = ticketBoxes(lines);
  const out = { ticked: [], already: [], pending: [], refused: [] };
  for (const it of items || []) {
    const want = norm(it.text);
    const box = boxes.find((b) => norm(b.first) === want || norm(b.full) === want);
    if (!box) {
      out.refused.push({ text: it.text, why: "no ticket box has this exact text" });
      continue;
    }
    if (it.ticked) {
      if (!it.evidence.trim()) {
        out.refused.push({ text: it.text, why: "ticked with no Evidence line" });
        continue;
      }
      if (box.checked) {
        out.already.push({ text: box.first, evidence: it.evidence });
        continue;
      }
      lines[box.index] = lines[box.index].replace(/\[ \]/, "[x]");
      box.checked = true;
      out.ticked.push({ text: box.first, evidence: it.evidence });
      continue;
    }
    if (it.proof.trim() && !box.checked) {
      out.pending.push({ text: box.first, proof: it.proof });
      continue;
    }
    out.refused.push({ text: it.text, why: box.checked ? "already ticked" : "unticked with no Proof line" });
  }
  return { body: lines.join("\n"), ...out };
}

/**
 * Whether the ticket closes as completed now.
 *
 * @param {{kind: string, body: string, labels?: string[], openSubIssues?: number, state?: string}} t
 * @returns {{close: boolean, why: string}}
 */
function closeDecision({ kind, body, labels = [], openSubIssues = 0, state = "open" }) {
  if (state !== "open") return { close: false, why: "the ticket is not open" };
  if (kind === "part-of") return { close: false, why: "a Part of link only ticks" };
  const names = labels.map((l) => String(l).toLowerCase());
  const hold = names.find((n) => HOLD_LABELS.includes(n) || n.startsWith("needs:"));
  if (hold) return { close: false, why: `the ${hold} label holds it` };
  if (openSubIssues > 0) return { close: false, why: `${openSubIssues} sub-issue(s) are still open` };
  const { state: boxes, unchecked } = classify(body);
  if (boxes === "no-criteria") return { close: false, why: "the ticket has no boxes to verify" };
  if (boxes === "open-items") return { close: false, why: `${unchecked.length} box(es) are still open` };
  return { close: true, why: "every box is ticked with evidence" };
}

function clip(text) {
  const t = String(text || "").replace(/\s+/g, " ").trim();
  return t.length > EVIDENCE_WIDTH ? t.slice(0, EVIDENCE_WIDTH - 3) + "..." : t;
}

/**
 * The one comment the workflow posts on a ticket.
 *
 * @param {{source: string, result: ReturnType<typeof applyEvidence>, decision: {close: boolean, why: string}}} a
 *   source: one line naming where the evidence came from, with links.
 * @returns {string}
 */
function evidenceComment({ source, result, decision }) {
  const parts = [MARKER, `Ticket evidence from ${source}.`];
  if (result.ticked.length) {
    parts.push("Ticked:\n\n" + result.ticked.map((t) => `- [x] ${t.text}\n  Evidence: ${clip(t.evidence)}`).join("\n"));
  }
  if (result.pending.length) {
    parts.push("Waiting on a proof run:\n\n" + result.pending.map((p) => `- [ ] ${p.text}\n  Proof: ${clip(p.proof)}`).join("\n"));
  }
  if (result.refused.length) {
    parts.push("Not ticked:\n\n" + result.refused.map((r) => `- ${clip(r.text)}: ${r.why}`).join("\n"));
  }
  parts.push(decision.close ? "Closed as completed: every box is ticked with evidence." : `Left open: ${decision.why}.`);
  return parts.join("\n\n");
}

module.exports = {
  MARKER,
  HOLD_LABELS,
  norm,
  parseLinks,
  parseEvidence,
  applyEvidence,
  closeDecision,
  evidenceComment,
};
