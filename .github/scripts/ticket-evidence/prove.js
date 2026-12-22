"use strict";

// Runs the due `Proof:` commands of the ticket evidence workflow's prove job,
// each only if it has a read-only shape (evidence.js commandShape), without a
// shell.
//
// The job holds one credential, the workflow token scoped to `issues: read`
// and `contents: read`, and no repository secret. Only a `gh` proof gets that
// token in its environment, because `gh` needs it to read; curl and the DNS
// tools run with PATH and HOME alone. The token value is also scrubbed from
// every output before it can reach a comment. Each command runs once, as argv
// with no shell, with a timeout; its exit status is the verdict (0 passes) and
// the end of its output is the evidence.
//
// Input: PROOFS, a JSON array of {issue, text, command}. Output: a JSON array
// of {issue, text, command, exit, output}, written to GITHUB_OUTPUT as
// `results` when that is set, else printed.

const { spawnSync } = require("child_process");
const { commandShape } = require("./evidence.js");
const crypto = require("crypto");
const fs = require("fs");

const TIMEOUT_MS = 60_000;
const OUTPUT_CAP = 4000;

/** The environment for one proof: the token only for gh, nothing else inherited. */
function proofEnv(prog, env = process.env) {
  const base = { PATH: env.PATH || "/usr/bin:/bin", HOME: env.HOME || "/tmp" };
  if (prog !== "gh") return base;
  const out = { ...base, GH_PROMPT_DISABLED: "1" };
  if (env.GH_TOKEN) out.GH_TOKEN = env.GH_TOKEN;
  if (env.GH_REPO) out.GH_REPO = env.GH_REPO;
  return out;
}

/** Output with the token value, if it ever appears, replaced. */
function scrub(output, token = process.env.GH_TOKEN) {
  const text = String(output || "");
  return token && token.length >= 8 ? text.split(token).join("***") : text;
}

const DNS_LOOKUP_SCRIPT =
  "const dns=require('dns');" +
  "dns.lookup(process.argv[1],{all:true},(err,addrs)=>{" +
  "if(err){process.stderr.write(err.message||String(err));process.exit(1);}" +
  "process.stdout.write(JSON.stringify(addrs||[]));});";

function parseIpv4(ip) {
  const parts = String(ip || "").split(".");
  if (parts.length !== 4) return null;
  const nums = [];
  for (const p of parts) {
    if (!/^\d{1,3}$/.test(p)) return null;
    const n = Number(p);
    if (n < 0 || n > 255) return null;
    nums.push(n);
  }
  return nums;
}

function isNonPublicIpv4([a, b, c]) {
  if (a === 0 || a === 10 || a === 127) return true;
  if (a === 100 && b >= 64 && b <= 127) return true;
  if (a === 169 && b === 254) return true;
  if (a === 172 && b >= 16 && b <= 31) return true;
  if (a === 192 && b === 168) return true;
  if (a === 192 && b === 0 && c === 0) return true;
  if (a === 198 && (b === 18 || b === 19)) return true;
  return a >= 224;
}

function parseIpv6Half(part) {
  if (!part) return [];
  const tokens = part.split(":");
  const groups = [];
  for (let i = 0; i < tokens.length; i++) {
    const tok = tokens[i];
    if (i === tokens.length - 1 && tok.includes(".")) {
      const v4 = parseIpv4(tok);
      if (!v4) return null;
      groups.push((v4[0] << 8) | v4[1], (v4[2] << 8) | v4[3]);
    } else if (/^[0-9a-f]{1,4}$/i.test(tok)) {
      groups.push(parseInt(tok, 16));
    } else {
      return null;
    }
  }
  return groups;
}

function parseIpv6(ip) {
  const clean = String(ip || "").replace(/^\[|\]$/g, "");
  if (!clean || clean.includes("%")) return null;
  const halves = clean.split("::");
  if (halves.length > 2) return null;
  const left = parseIpv6Half(halves[0]);
  if (!left) return null;
  if (halves.length === 1) return left.length === 8 ? left : null;
  const right = parseIpv6Half(halves[1]);
  if (!right) return null;
  const fill = 8 - left.length - right.length;
  if (fill < 1) return null;
  return [...left, ...new Array(fill).fill(0), ...right];
}

function isNonPublicIpv6(g) {
  const prefixZero5 = g[0] === 0 && g[1] === 0 && g[2] === 0 && g[3] === 0 && g[4] === 0;
  // ::/96 (unspecified ::, loopback ::1, deprecated IPv4-compatible)
  if (prefixZero5 && g[5] === 0) return true;
  // ::ffff:0:0/96 (IPv4-mapped IPv6)
  if (prefixZero5 && g[5] === 0xffff) {
    return isNonPublicIpv4([(g[6] >> 8) & 0xff, g[6] & 0xff, (g[7] >> 8) & 0xff, g[7] & 0xff]);
  }
  // 64:ff9b::/96 (NAT64 well-known prefix)
  if (g[0] === 0x0064 && g[1] === 0xff9b && g[2] === 0 && g[3] === 0 && g[4] === 0 && g[5] === 0) {
    return isNonPublicIpv4([(g[6] >> 8) & 0xff, g[6] & 0xff, (g[7] >> 8) & 0xff, g[7] & 0xff]);
  }
  // fc00::/7 (ULA), fe80::/10 (link-local), fec0::/10 (site-local), ff00::/8 (multicast)
  if ((g[0] & 0xfe00) === 0xfc00) return true;
  if ((g[0] & 0xffc0) === 0xfe80) return true;
  if ((g[0] & 0xffc0) === 0xfec0) return true;
  return (g[0] & 0xff00) === 0xff00;
}

/** True only when ip parses as a globally routable IPv4 or IPv6 address. */
function isPublicIp(ip) {
  const raw = String(ip || "").trim();
  if (!raw) return false;
  const v4 = parseIpv4(raw);
  if (v4) return !isNonPublicIpv4(v4);
  const v6 = parseIpv6(raw);
  if (v6) return !isNonPublicIpv6(v6);
  return false;
}

/** Synchronously resolve all addresses for a hostname via dns.lookup in a clean subprocess. */
function defaultLookup(host, timeoutMs = TIMEOUT_MS) {
  const r = spawnSync(process.execPath, ["-e", DNS_LOOKUP_SCRIPT, host], {
    env: proofEnv("dns"),
    encoding: "utf8",
    timeout: Math.min(timeoutMs, 10_000),
    maxBuffer: 256 * 1024,
    stdio: ["ignore", "pipe", "pipe"],
  });
  if (r.error || r.status !== 0) {
    return { ok: false, why: (r.stderr || (r.error && r.error.message) || "DNS lookup failed").trim() };
  }
  let addrs;
  try {
    addrs = JSON.parse(r.stdout || "[]");
  } catch {
    return { ok: false, why: "DNS lookup returned invalid output" };
  }
  if (!Array.isArray(addrs) || !addrs.length) {
    return { ok: false, why: "DNS lookup returned no addresses" };
  }
  return { ok: true, addresses: addrs.map((a) => String(a && a.address ? a.address : "")) };
}

function formatResolveIp(ip) {
  const clean = String(ip).replace(/^\[|\]$/g, "");
  return clean.includes(":") ? `[${clean}]` : clean;
}

/** Verify all resolved IPs are public and pin curl with --proto, --max-redirs, and --resolve. */
function prepareCurlArgs(args, lookup = defaultLookup, timeoutMs = TIMEOUT_MS) {
  const urlArg = args.find((a) => /^https?:\/\//.test(a));
  if (!urlArg) return { ok: false, why: "curl URL missing" };
  let parsed;
  try {
    parsed = new URL(urlArg);
  } catch {
    return { ok: false, why: "curl URL is invalid" };
  }
  const host = parsed.hostname;
  const lookupHost = host.replace(/\.+$/, "");
  const resolved = lookup(lookupHost, timeoutMs);
  if (!resolved || !resolved.ok || !Array.isArray(resolved.addresses) || !resolved.addresses.length) {
    return { ok: false, why: `DNS resolution failed for ${lookupHost}` };
  }
  if (!resolved.addresses.every((ip) => isPublicIp(ip))) {
    return { ok: false, why: `curl target ${lookupHost} resolves to a non-public address` };
  }
  const port = parsed.port || (parsed.protocol === "https:" ? "443" : "80");
  const pinned = resolved.addresses.map(formatResolveIp).join(",");
  return {
    ok: true,
    args: ["--proto", "=http,https", "--max-redirs", "0", "--resolve", `${host}:${port}:${pinned}`, ...args],
  };
}

function defaultRun(command, timeoutMs, { lookup = defaultLookup, spawn = spawnSync } = {}) {
  // No shell: the command is re-checked here and run as plain argv, so a
  // record that slipped past every earlier check still cannot chain, pipe,
  // redirect or substitute.
  const shape = commandShape(command);
  if (!shape.ok) return { exit: 126, output: `refused: ${shape.why}` };
  const [prog, ...rawArgs] = shape.argv;
  let args = rawArgs;
  if (prog === "curl") {
    const pinned = prepareCurlArgs(rawArgs, lookup, timeoutMs);
    if (!pinned.ok) return { exit: 126, output: `refused: ${pinned.why}` };
    args = pinned.args;
  }
  const r = spawn(prog, args, {
    env: proofEnv(prog),
    encoding: "utf8",
    timeout: timeoutMs,
    maxBuffer: 4 * 1024 * 1024,
    stdio: ["ignore", "pipe", "pipe"],
  });
  const output = `${r.stdout || ""}${r.stderr || ""}`;
  // The command never ran, which is not a verdict on the box: say why.
  if (r.error && r.error.code === "ENOENT") return { exit: 127, output: `${prog} is not installed on this runner` };
  if (r.error && r.error.code === "ETIMEDOUT") return { exit: 124, output: `${output}\n(timed out after ${timeoutMs / 1000}s)` };
  return { exit: r.status === null ? 1 : r.status, output };
}

/**
 * @param {Array<{issue: number, text: string, command: string}>} proofs
 * @param {{timeoutMs?: number, run?: Function}} [opts]
 */
function runProofs(proofs, { timeoutMs = TIMEOUT_MS, run = defaultRun } = {}) {
  return (proofs || []).map((p) => {
    const { exit, output } = run(p.command, timeoutMs);
    const out = String(output || "");
    const clean = scrub(out);
    return { ...p, exit, output: clean.length > OUTPUT_CAP ? clean.slice(-OUTPUT_CAP) : clean };
  });
}

function main() {
  const proofs = JSON.parse(process.env.PROOFS || "[]");
  const results = JSON.stringify(runProofs(proofs));
  const file = process.env.GITHUB_OUTPUT;
  if (!file) {
    process.stdout.write(results + "\n");
    return;
  }
  const delim = `EOF_${crypto.randomBytes(8).toString("hex")}`;
  fs.appendFileSync(file, `results<<${delim}\n${results}\n${delim}\n`);
  for (const r of JSON.parse(results)) {
    process.stdout.write(`#${r.issue} exit ${r.exit}: ${r.command}\n`);
  }
}

if (require.main === module) main();

module.exports = { main, runProofs, defaultRun, defaultLookup, isPublicIp, prepareCurlArgs, proofEnv, scrub };
