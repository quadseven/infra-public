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
//     Proof: `gh run view 123 -R o/r --exit-status`
//
// A ticked quote with an `Evidence:` line ticks the ticket box whose text it
// matches exactly (whitespace collapsed, case folded). An unticked quote with
// a `Proof:` line is a pending proof: a read-only command to run after
// deploy. Nothing else ticks anything.
//
// This module owns only text in, decisions out. The workflow step keeps all
// GitHub I/O. The close decision reuses the close-completeness parser, so
// this closer and the guard cannot disagree about what an open box is.

const net = require("net");
const { classify, EXEMPT_RE } = require("../close-completeness/parse.js");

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

/**
 * Whitespace collapsed, case folded, markdown emphasis and code marks dropped,
 * and trailing sentence punctuation dropped: a quote that only adds a final
 * period or loses the backticks still names the same box. Words must match.
 */
function norm(text) {
  return String(text || "")
    .replace(/[`*_]/g, "")
    .replace(/\s+/g, " ")
    .trim()
    .replace(/[.;:,]+$/, "")
    .trim()
    .toLowerCase();
}

/** The body without HTML comments and inline code spans. */
function stripNoise(body) {
  return String(body || "").replace(/<!--[\s\S]*?-->/g, "").replace(/`[^`\n]*`/g, "");
}

/**
 * The tickets a pull request body links, with the strongest link kind each:
 * "closes" (a closing keyword), "refs" or "part-of". `Refs` and `Part of` are
 * partial deliveries that only tick; a closing keyword may close the ticket
 * once every box is ticked.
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

function getOrCreateGroup(groups, ticket) {
  const key = `${ticket.repo.toLowerCase()}#${ticket.number}`;
  if (!groups.has(key)) groups.set(key, { repo: ticket.repo, number: ticket.number, items: [] });
  return groups.get(key);
}

function tryTicketLine(state, line) {
  const ticket = TICKET_LINE_RE.exec(line);
  if (!ticket || BOX_RE.test(line)) return false;
  state.current = { repo: ticket[1] || state.repo, number: Number(ticket[2]) };
  state.item = null;
  return true;
}

function tryBoxLine(state, line) {
  const box = BOX_RE.exec(line);
  if (!box) return false;
  state.item = null;
  if (!state.current) return true;
  state.item = { text: box[2].trim(), ticked: box[1] !== " ", evidence: "", proof: "" };
  getOrCreateGroup(state.groups, state.current).items.push(state.item);
  return true;
}

function appendFieldOrContinuation(item, line) {
  if (!item) return;
  const field = /^(evidence|proof)\s*:\s*(.*)$/i.exec(line);
  if (field) {
    const key = field[1].toLowerCase();
    item[key] = (item[key] ? item[key] + " " : "") + field[2].trim();
    return;
  }
  if (line && (item.evidence || item.proof)) {
    // A wrapped evidence or proof line continues the last field.
    const key = item.proof && !item.evidence ? "proof" : "evidence";
    item[key] += " " + line;
  }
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
  const state = {
    groups: new Map(),
    inSection: false,
    inCode: false,
    current: fallback ? { repo, number: Number(fallback) } : null,
    item: null,
    repo,
  };
  for (const raw of String(body || "").replace(/\r/g, "").split("\n")) {
    const line = raw.trim();
    if (/^```/.test(line)) {
      state.inCode = !state.inCode;
      continue;
    }
    if (state.inCode) continue;
    const heading = /^(#{1,2})\s+(.*)$/.exec(line);
    if (heading) {
      state.inSection = norm(heading[2].replace(/[#*_:]/g, "")) === SECTION;
      state.item = null;
      continue;
    }
    if (!state.inSection) continue;
    if (tryTicketLine(state, line)) continue;
    if (tryBoxLine(state, line)) continue;
    appendFieldOrContinuation(state.item, line);
  }
  return [...state.groups.values()];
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
 * @param {{allowProofs?: boolean}} [opts] allowProofs: record `Proof:` lines as
 *   pending. Only a source whose author is trusted may set it; a proof from any
 *   other source is refused, never recorded.
 * @returns {{body: string, ticked: Array, already: Array, pending: Array, refused: Array}}
 *   ticked: boxes this evidence ticked; already: quoted boxes that were ticked
 *   before; pending: unticked boxes with a Proof command; refused: quotes that
 *   tick nothing, with the reason.
 */
function applyEvidence(body, items, { allowProofs = false } = {}) {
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
      if (!allowProofs) {
        out.refused.push({ text: it.text, why: "a Proof line is recorded only from a trusted author" });
        continue;
      }
      const command = proofCommand(it.proof);
      const shape = command ? commandShape(command) : { ok: true };
      if (!shape.ok) {
        out.refused.push({ text: it.text, why: `the Proof command is not a read-only shape: ${shape.why}` });
        continue;
      }
      out.pending.push({ text: box.first, proof: it.proof });
      continue;
    }
    out.refused.push({ text: it.text, why: box.checked ? "already ticked" : "unticked with no Proof line" });
  }
  return { body: lines.join("\n"), ...out };
}

/**
 * Whether evidence applies to a ticket in this state: an open one, or one
 * closed as completed whose closing keyword is this evidence's own link.
 * GitHub closes that ticket at the merge, before the workflow runs, so
 * skipping it would leave its quoted boxes unticked.
 *
 * @param {{kind: string, state?: string, stateReason?: string}} t
 */
function mayApply({ kind, state = "open", stateReason }) {
  return state === "open" || (kind === "closes" && stateReason === "completed");
}

// The kinds that tick and never close, with the reason a comment gives.
const TICK_ONLY = { "part-of": "a Part of link only ticks", refs: "a Refs link only ticks" };

/**
 * Whether the ticket closes as completed now. Kind is a link kind from
 * parseLinks, or "proven" for an evidence comment or a proof run.
 *
 * @param {{kind: string, body: string, labels?: string[], openSubIssues?: number, state?: string, stateReason?: string}} t
 * @returns {{close: boolean, why: string}}
 */
function closeDecision({ kind, body, labels = [], openSubIssues = 0, state = "open", stateReason }) {
  if (!mayApply({ kind, state, stateReason })) return { close: false, why: "the ticket is not open" };
  if (TICK_ONLY[kind]) return { close: false, why: TICK_ONLY[kind] };
  const names = labels.map((l) => String(l).toLowerCase());
  const hold = names.find((n) => HOLD_LABELS.includes(n) || n.startsWith("needs:"));
  if (hold) return { close: false, why: `the ${hold} label holds it` };
  if (openSubIssues > 0) return { close: false, why: `${openSubIssues} sub-issue(s) are still open` };
  const { state: boxes, unchecked } = classify(body);
  if (boxes === "no-criteria") return { close: false, why: "the ticket has no boxes to verify" };
  if (boxes === "open-items") return { close: false, why: `${unchecked.length} box(es) are still open` };
  return { close: true, why: "every box is ticked with evidence" };
}

/**
 * Text safe to place in a comment the workflow writes: `<!--` and `-->` are
 * defanged, so no quoted box, evidence, source or output can open or close an
 * HTML comment and pose as a machine record.
 */
function inert(text) {
  return String(text == null ? "" : text).replace(/<!--/g, "<\u200b!--").replace(/--(!?)>/g, "-\u200b-$1>");
}

function clip(text) {
  const t = inert(text).replace(/\s+/g, " ").trim();
  return t.length > EVIDENCE_WIDTH ? t.slice(0, EVIDENCE_WIDTH - 3) + "..." : t;
}

/**
 * What one run says on a ticket; livingComment puts it into the ticket's one
 * evidence comment.
 *
 * @param {{source: string, result: ReturnType<typeof applyEvidence>, decision: {close: boolean, why: string}, kind?: string, state?: string}} a
 *   source: one line naming where the evidence came from, with links; state:
 *   the ticket's state when the evidence was applied.
 * @returns {string}
 */
function evidenceComment({ source, result, decision, kind = "refs", state = "open" }) {
  // The pending record, when there is one, sits on the line right after the
  // marker, before any interpolated text: readPending reads it only there.
  const block = pendingBlock(result.pending, kind);
  const parts = [block ? `${MARKER}\n${block}` : MARKER, `Ticket evidence from ${inert(source)}.`];
  if (result.ticked.length) {
    parts.push("Ticked:\n\n" + result.ticked.map((t) => `- [x] ${inert(t.text)}\n  Evidence: ${clip(t.evidence)}`).join("\n"));
  }
  if (result.pending.length) {
    parts.push("Waiting on a proof run:\n\n" + result.pending.map((p) => `- [ ] ${inert(p.text)}\n  Proof: ${clip(p.proof)}`).join("\n"));
  }
  if (result.refused.length) {
    parts.push("Not ticked:\n\n" + result.refused.map((r) => `- ${clip(r.text)}: ${inert(r.why)}`).join("\n"));
  }
  const kept = state === "open" ? "Left open" : "Not closed by this evidence";
  parts.push(decision.close ? "Closed as completed: every box is ticked with evidence." : `${kept}: ${inert(decision.why)}.`);
  return parts.join("\n\n");
}

// --- trusted authors -------------------------------------------------------

/**
 * Whether a comment or pull request author may drive this workflow: a
 * repository owner, member or collaborator, or a fleet App the caller names.
 * An App entry matches only a Bot account whose login is exactly the entry
 * with its `[bot]` suffix: a person who registers the bare App name is not it.
 *
 * @param {{login?: string, type?: string}} user
 * @param {string} association author_association from the payload
 * @param {string} allowedCsv the caller's allowed-authors input
 */
function isTrustedAuthor(user, association, allowedCsv) {
  if (["OWNER", "MEMBER", "COLLABORATOR"].includes(String(association || ""))) return true;
  if (!user || user.type !== "Bot") return false;
  const login = String(user.login || "").toLowerCase();
  return String(allowedCsv || "").split(",").map((s) => s.trim().toLowerCase()).filter(Boolean)
    .map((s) => (s.endsWith("[bot]") ? s : `${s}[bot]`))
    .includes(login);
}

// --- pending proofs --------------------------------------------------------
//
// An unticked quote with a `Proof:` command is a live box to run after a
// deploy. The workflow records it in its own evidence comment, in a block
// only the workflow identity writes, and the proof runner reads commands back
// only from there: never from the ticket body, which anyone who can edit the
// ticket could change.

// Anchored: the marker, then the record on the very next line, nothing first.
const PENDING_RE = /^<!-- ticket-evidence v1 -->\n<!-- ticket-evidence:pending ([A-Za-z0-9+/=]+) -->\n/;
const FAILED_MARKER = "<!-- ticket-evidence:proof-failed";
const OUTPUT_WIDTH = 1500;
// The label on a ticket with a recorded proof still to run.
const PROOF_LABEL = "awaiting-proof";
// The identity the workflow token writes as; only its records are read back.
const WORKFLOW_LOGIN = "github-actions[bot]";

/** The machine block for an evidence comment that leaves proofs pending. */
function pendingBlock(pending, kind) {
  const list = (pending || []).map((p) => ({ text: p.text, proof: p.proof }));
  if (!list.length) return "";
  const data = Buffer.from(JSON.stringify({ kind, proofs: list }), "utf8").toString("base64");
  return `<!-- ticket-evidence:pending ${data} -->`;
}

/**
 * The pending proofs of a ticket, read only from comments the workflow
 * identity wrote with the evidence marker first. A later record for the same
 * box replaces an earlier one. Kind is "part-of" when any record came from a
 * `Part of` link, so a proof run never closes a slice's parent; otherwise it
 * is "proven", so a proof run closes the ticket with its last box, whatever
 * link recorded the proof.
 *
 * @param {Array<{user?: {login?: string}, body?: string}>} comments oldest first
 * @param {string} login the workflow identity, e.g. github-actions[bot]
 * @returns {{kind: string, proofs: Array<{text: string, proof: string}>}}
 */
function readPending(comments, login) {
  const byBox = new Map();
  let kind = "proven";
  for (const c of comments || []) {
    if (!c || !c.user || c.user.login !== login || c.user.type !== "Bot") continue;
    const m = PENDING_RE.exec(c.body || "");
    if (!m) continue;
    let data;
    try {
      data = JSON.parse(Buffer.from(m[1], "base64").toString("utf8"));
    } catch {
      continue;
    }
    if (data.kind === "part-of") kind = "part-of";
    for (const p of data.proofs || []) {
      if (p && typeof p.text === "string" && typeof p.proof === "string") byBox.set(norm(p.text), { text: p.text, proof: p.proof });
    }
  }
  return { kind, proofs: [...byBox.values()] };
}

// GitHub refuses a comment above 65536 characters. Older parts go first.
const COMMENT_MAX = 60000;
const PART_BREAK = "\n\n---\n\n";

/**
 * Whether a run has something to tell the ticket: a box ticked, refused or
 * waiting for a proof, or the ticket closed. A run that did none of these
 * leaves no comment, because every new comment is a mail to the watchers.
 */
function hasNews(result, decision) {
  return Boolean(result.ticked.length || result.refused.length || result.pending.length || decision.close);
}

/**
 * Where an evidence comment goes: into the newest one the workflow identity
 * wrote on this ticket, with the new part on top, or into a new comment. An
 * edit sends no mail. The proofs the old comment recorded stay in the one
 * record behind the marker, where readPending looks. Only the newest comment
 * is taken, so a later record still replaces an earlier one.
 *
 * @param {Array<{id?: number, user?: {login?: string, type?: string}, body?: string}>} comments oldest first
 * @param {string} login the workflow identity
 * @param {string} text an evidenceComment
 * @returns {{id: number|null, body: string}} id null: post a new comment
 */
function livingComment(comments, login, text) {
  const own = (comments || []).filter((c) => c && c.user && c.user.login === login && c.user.type === "Bot"
    && String(c.body || "").startsWith(`${MARKER}\n`));
  const last = own[own.length - 1];
  if (!last) return { id: null, body: text };
  const me = (body) => ({ user: { login, type: "Bot" }, body });
  const parts = (body) => body.replace(PENDING_RE, "").replace(MARKER, "").trim();
  const { kind, proofs } = readPending([me(last.body), me(text)], login);
  const block = pendingBlock(proofs, kind);
  const head = `${block ? `${MARKER}\n${block}` : MARKER}\n\n`;
  const kept = [parts(text)];
  let size = head.length + kept[0].length;
  for (const part of parts(last.body).split(PART_BREAK)) {
    size += PART_BREAK.length + part.length;
    if (size > COMMENT_MAX) break;
    kept.push(part);
  }
  return { id: last.id, body: head + kept.join(PART_BREAK) };
}

/**
 * The runnable command of a `Proof:` field: the text of its first code span.
 * Prose (`Proof: read the realm ledger`) and `Proof: decree <id>` are not
 * runnable here and return "".
 */
function proofCommand(proof) {
  const m = /`([^`\n]+)`/.exec(String(proof || ""));
  return m ? m[1].trim() : "";
}

/** The pending proofs still worth running: runnable, and their box still unticked. */
function dueProofs(body, proofs) {
  const open = new Set();
  for (const line of String(body || "").split("\n")) {
    const box = /^\s*[-*]\s+\[ \]\s+(.*)$/.exec(line);
    if (box) open.add(norm(box[1]));
  }
  return (proofs || [])
    .map((p) => ({ ...p, command: proofCommand(p.proof) }))
    .filter((p) => p.command && open.has(norm(p.text)) && commandShape(p.command).ok);
}

// --- read-only command shapes ----------------------------------------------
//
// A proof runs without a shell: the command is split into words, and only a
// short list of read-only programs and forms is accepted. Shell syntax
// (pipes, redirects, substitution, chaining, globs) is refused outright.

const SHELL_CHARS = /[;&|<>$`(){}\\!*?[\]~\n\r#]/;
const GH_FORMS = [
  ["api"], ["issue", "view"], ["issue", "list"], ["pr", "view"], ["pr", "list"], ["pr", "checks"],
  ["run", "list"], ["run", "view"], ["release", "view"], ["release", "list"],
];
// Reads that exit 0 whatever they find. The exit status is the verdict of a
// proof, so one of these proves nothing unless its jq filter can fail.
const GH_ALWAYS_WELL = new Set(["issue view", "issue list", "pr view", "pr list", "run list", "release list"]);
// gh api flags that send a body or change the method away from GET.
const GH_API_WRITE = new Set(["-f", "-F", "--field", "--raw-field", "--input"]);
// jq primitives that read subprocess environment variables or input streams.
// $ENV and $__loc__ need no entry: commandShape refuses every "$" first.
const GH_JQ_DENY = /\benv\b|\binputs?\b|\binput_filename\b/;
const CURL_SHORT = new Set(["f", "s", "S", "I"]);
const CURL_LONG = new Set(["--fail", "--silent", "--show-error", "--head", "--compressed"]);
const CURL_TIMED = new Set(["-m", "--max-time", "--connect-timeout"]);
const INTERNAL_HOST_SUFFIXES = [
  ".localhost",
  ".local",
  ".internal",
  ".svc",
  ".svc.cluster.local",
  ".ts.net",
  ".home.arpa",
  ".lan",
  ".localdomain",
  ".intranet",
  ".corp",
  ".private",
];
const DNS_PROGRAMS = new Set(["dig", "nslookup", "host"]);

/** Split a command into words: plain words and '...' or "..." quoted runs. */
function splitWords(command) {
  const words = [];
  const re = /\s*(?:'([^']*)'|"([^"]*)"|([^\s'"]+))/gy;
  let word = null;
  let m;
  let last = 0;
  const text = String(command || "").trim();
  while (last < text.length && (m = re.exec(text))) {
    const gap = /^\s/.test(m[0]);
    if (gap && word !== null) { words.push(word); word = null; }
    word = (word || "") + (m[1] ?? m[2] ?? m[3]);
    last = re.lastIndex;
  }
  if (last < text.length) return null;
  if (word !== null) words.push(word);
  return words;
}

function checkGhApiMethod(arg, flag, nextArg) {
  if (flag === "-X" || flag === "--method") {
    const value = arg.includes("=") ? arg.split("=")[1] : nextArg;
    if (String(value).toUpperCase() !== "GET") {
      return { ok: false, why: "gh api with a method other than GET" };
    }
  } else if (/^-X./.test(arg) && arg.slice(2).toUpperCase() !== "GET") {
    return { ok: false, why: "gh api with a method other than GET" };
  }
  return null;
}

function validateGhApiArgs(args) {
  if (args[1] === "graphql") return { ok: false, why: "gh api graphql" };
  for (let i = 0; i < args.length; i++) {
    const a = args[i];
    const flag = a.split("=")[0];
    if (GH_API_WRITE.has(flag) || /^-[fF]./.test(a)) {
      return { ok: false, why: "gh api with a request body" };
    }
    const methodErr = checkGhApiMethod(a, flag, args[i + 1]);
    if (methodErr) return methodErr;
  }
  return null;
}

function extractGhJqFilters(args) {
  const filters = [];
  for (let i = 0; i < args.length; i++) {
    const a = args[i];
    if (a === "--jq" || a === "-q") {
      if (i + 1 >= args.length || !args[i + 1].trim()) {
        return { ok: false, why: `gh ${a} needs a jq filter expression` };
      }
      filters.push(args[++i]);
    } else if (a.startsWith("--jq=")) {
      const expr = a.slice(5);
      if (!expr.trim()) return { ok: false, why: "gh --jq needs a jq filter expression" };
      filters.push(expr);
    } else if (a.startsWith("-q=")) {
      const expr = a.slice(3);
      if (!expr.trim()) return { ok: false, why: "gh -q needs a jq filter expression" };
      filters.push(expr);
    } else if (a.startsWith("-q")) {
      const expr = a.slice(2);
      if (!expr.trim()) return { ok: false, why: "gh -q needs a jq filter expression" };
      filters.push(expr);
    } else if (/^-[^-]/.test(a) && a.indexOf("q", 2) !== -1) {
      // gh reads grouped short flags as a cluster, so -iq EXPR is --include --jq EXPR
      // and -cqEXPR is --comments --jq EXPR. Refuse any cluster that carries q
      // after its first letter rather than parse it, so no filter goes unchecked.
      return { ok: false, why: "gh -q may not be grouped with other short flags" };
    }
  }
  return { ok: true, filters };
}

function validateGhJqArgs(args) {
  const extracted = extractGhJqFilters(args);
  if (!extracted.ok) return extracted;
  for (const expr of extracted.filters) {
    if (GH_JQ_DENY.test(expr)) {
      return { ok: false, why: "gh jq filter may not read environment or input streams" };
    }
  }
  return null;
}

/** True when a jq filter calls `error`, outside its string literals: gh then exits 1. */
function filterCanFail(filters) {
  return filters.some((f) => /(?<![.\w])error\b/.test(f.replace(/"(?:[^"\\]|\\.)*"/g, "")));
}

/** A proof must be able to fail; null when it can. */
function validateGhVerdict(form, args) {
  const name = form.join(" ");
  if (filterCanFail(extractGhJqFilters(args).filters)) return null;
  if (GH_ALWAYS_WELL.has(name)) {
    return { ok: false, why: `gh ${name} ends well whatever it finds; give it a --jq filter that calls error when the box is not true` };
  }
  if (name === "run view" && !args.includes("--exit-status")) {
    return { ok: false, why: "gh run view needs --exit-status, or a --jq filter that calls error" };
  }
  return null;
}

function validateGhCommand(argv, args) {
  const form = GH_FORMS.find((f) => f.every((w, i) => args[i] === w));
  if (!form) return { ok: false, why: "gh only as api, or issue, pr, run or release view and list" };
  if (form[0] === "api") {
    const err = validateGhApiArgs(args);
    if (err) return err;
  }
  const jqErr = validateGhJqArgs(args);
  if (jqErr) return jqErr;
  const verdictErr = validateGhVerdict(form, args);
  if (verdictErr) return verdictErr;
  return { ok: true, argv };
}

function isIpLiteral(host) {
  if (host.startsWith("[") || host.endsWith("]") || host.includes(":")) return true;
  if (net.isIP(host) !== 0) return true;
  return /^(?:(?:0x[0-9a-f]+|\d+)\.)*(?:0x[0-9a-f]+|\d+)$/i.test(host);
}

function isInternalHost(host) {
  if (!host.includes(".")) return true;
  return host === "localhost" || INTERNAL_HOST_SUFFIXES.some((s) => host.endsWith(s));
}

function validateCurlUrl(raw) {
  let parsed;
  try {
    parsed = new URL(raw);
  } catch {
    return { ok: false, why: "curl URL is invalid" };
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    return { ok: false, why: "curl URL must use http or https" };
  }
  const authority = raw.slice(raw.indexOf("://") + 3).split(/[/?#]/)[0];
  if (parsed.username || parsed.password || authority.includes("@")) {
    return { ok: false, why: "curl URL may not contain credentials" };
  }
  const host = parsed.hostname.toLowerCase().replace(/\.+$/, "");
  if (!host) return { ok: false, why: "curl URL has no host" };
  if (isIpLiteral(host)) return { ok: false, why: "curl URL may not use an IP literal" };
  if (isInternalHost(host)) return { ok: false, why: "curl URL may not target an internal host" };
  return null;
}

function validateCurlCommand(argv, args) {
  let url = 0;
  for (let i = 0; i < args.length; i++) {
    const a = args[i];
    if (CURL_TIMED.has(a)) {
      if (!/^\d+(\.\d+)?$/.test(args[i + 1] || "")) return { ok: false, why: `curl ${a} needs a number` };
      i++;
    } else if (CURL_LONG.has(a)) {
      continue;
    } else if (/^-[A-Za-z]+$/.test(a)) {
      if (![...a.slice(1)].every((ch) => CURL_SHORT.has(ch))) return { ok: false, why: `curl flag ${a} is not read-only` };
    } else if (/^https?:\/\/[^\s]+$/.test(a)) {
      const urlErr = validateCurlUrl(a);
      if (urlErr) return urlErr;
      url++;
    } else {
      return { ok: false, why: `curl argument ${a} is not allowed` };
    }
  }
  if (url !== 1) return { ok: false, why: "curl takes exactly one http(s) URL" };
  return { ok: true, argv };
}

function validateDnsCommand(prog, argv, args) {
  if (args.some((a) => a.startsWith("-f") || a === "-k")) {
    return { ok: false, why: `${prog} may not read files` };
  }
  return { ok: true, argv };
}

/**
 * Whether a proof command has a read-only shape, and its argv when it does.
 *
 * @param {string} command
 * @returns {{ok: boolean, argv?: string[], why?: string}}
 */
function commandShape(command) {
  const text = String(command || "");
  if (SHELL_CHARS.test(text.replace(/'[^']*'|"[^"]*"/g, ""))) return { ok: false, why: "shell syntax is not run" };
  if (/[`$\n\r]/.test(text)) return { ok: false, why: "shell syntax is not run" };
  const argv = splitWords(text);
  if (!argv || !argv.length) return { ok: false, why: "unbalanced quotes" };
  const [prog, ...args] = argv;
  if (prog === "gh") return validateGhCommand(argv, args);
  if (prog === "curl") return validateCurlCommand(argv, args);
  if (DNS_PROGRAMS.has(prog)) return validateDnsCommand(prog, argv, args);
  return { ok: false, why: `${prog} is not a read-only proof program (gh, curl, dig, nslookup, host)` };
}

function tail(text) {
  const t = String(text || "").trim();
  return t.length > OUTPUT_WIDTH ? "..." + t.slice(-(OUTPUT_WIDTH - 3)) : t;
}

/** Evidence text for a proof that passed: the command and the end of its output. */
function proofEvidence(command, output) {
  const last = tail(inert(output)).split("\n").filter((l) => l.trim()).slice(-3).join(" / ");
  return `\`${inert(command)}\` exited 0 after deploy: ${last || "(no output)"}`;
}

/**
 * The one comment for proofs that failed, with a hash of their outputs so a
 * repeat failure with the same output is not posted again.
 */
function failureComment(failed, source) {
  const parts = failed.map((f) =>
    `- [ ] ${inert(f.text)}\n  Proof: \`${inert(f.command)}\` exited ${Number(f.exit)}:\n\n\`\`\`\n${tail(inert(f.output)).replace(/```/g, "` ` `")}\n\`\`\``);
  const key = require("crypto").createHash("sha256")
    .update(failed.map((f) => `${f.text}\n${f.exit}\n${f.output}`).join("\n"))
    .digest("hex").slice(0, 16);
  return `${FAILED_MARKER} ${key} -->\nProof run after ${inert(source)} failed; the box stays open:\n\n${parts.join("\n\n")}`;
}

/** True when the newest proof-failure comment carries the same hash. */
function sameFailure(comments, login, text) {
  const keyOf = (body) => (/^<!-- ticket-evidence:proof-failed ([0-9a-f]{16}) -->\n/.exec(body || "") || [])[1];
  const key = keyOf(text);
  const prior = (comments || []).filter((c) => c && c.user && c.user.login === login && c.user.type === "Bot"
    && keyOf(c.body));
  const last = prior[prior.length - 1];
  return Boolean(key && last && keyOf(last.body) === key);
}

module.exports = {
  MARKER,
  inert,
  commandShape,
  isTrustedAuthor,
  PROOF_LABEL,
  WORKFLOW_LOGIN,
  pendingBlock,
  readPending,
  proofCommand,
  dueProofs,
  proofEvidence,
  failureComment,
  sameFailure,
  HOLD_LABELS,
  norm,
  parseLinks,
  parseEvidence,
  applyEvidence,
  ticketBoxes,
  mayApply,
  closeDecision,
  evidenceComment,
  hasNews,
  livingComment,
};
