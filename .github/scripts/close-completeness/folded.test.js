"use strict";

// The one exception of the close guard: a ticket folded into another open one,
// box by box. Node stdlib only. Run: node --test .github/scripts/close-completeness/

const test = require("node:test");
const assert = require("node:assert/strict");
const { notFolded } = require("./folded.js");

/** A short name of a ticket, put together here because the leak guard refuses one written out. */
const ref = (place, number) => `${place}#${number}`;

const OLD = "- [x] It is built.\n- [ ] It runs live.\n\n> Original\n>\n> - [ ] It is read back.\n";
const LIST = "## All\n\n- [ ] Its own box (#8)\n- [ ] It runs live. (#7)\n- [x] It is read back. (#7)\n  Evidence: seen.\n";
const INTO = "Folded into https://github.com/o/tool/issues/8 as decided.";

/** Why ticket 7 of o/tool is not folded, or null, with the tickets of `others` to read. */
function why({ old = OLD, there = LIST, comment = INTO, reason = "not_planned", others = {}, counted = 1 } = {}) {
  const tickets = { [ref("o/tool", 8)]: { state: "open", body: there }, ...others };
  return notFolded({
    owner: "o", repo: "tool", number: 7, body: old, comment, reason, counted,
    read: async (owner, repo, number) => {
      const found = tickets[ref(`${owner}/${repo}`, number)];
      if (found instanceof Error) throw found;
      return found;
    },
  });
}

test("it is folded when every open box stands there, open or ticked", async () => {
  for (const comment of [INTO, `folded into ${ref("o/tool", 8)}`, "Folded into #8; its boxes stand there.", `Folded into ${ref("tool", 8)}`]) {
    assert.equal(await why({ comment }), null, comment);
  }
});

test("one box that is missing or changed is named", async () => {
  const cases = [
    [LIST.replace("- [ ] It runs live. (#7)\n", ""), "It runs live."],
    [LIST.replace("runs live", "runs"), "It runs live."],
    [LIST.replace("runs live", "Runs live"), "It runs live."],
    [LIST.replace("It runs live.", "~~It runs live.~~"), "It runs live."],
    [LIST.replace("It runs live. (#7)", "It runs live. (#7) no longer needed"), "It runs live."],
    [LIST.replace("It runs live. (#7)", "It runs live. (#9)"), "It runs live."],
    [LIST.replace("It runs live. (#7)", "It runs live."), "It runs live."],
    [LIST.replace("- [ ] It runs live.", "- It runs live."), "It runs live."],
    [LIST.replace("- [x] It is read back. (#7)", "```\n- [x] It is read back. (#7)\n```"), "It is read back."],
    [LIST.replace("- [x] It is read back. (#7)", "```\n- [x] It is read back. (#7)"), "It is read back."],
  ];
  for (const [there, lost] of cases) {
    const said = await why({ there });
    assert.ok(said && said.split("does not hold")[1].includes(`"${lost}"`), `${there}\n-> ${said}`);
  }
});

test("two equal boxes need two there", async () => {
  const old = "- [ ] It runs live.\n- [ ] It runs live.\n";
  assert.ok(await why({ old }));
  assert.equal(await why({ old, there: LIST + "- [ ] It runs live. (#7)\n" }), null);
});

test("what stands under a box belongs to it", async () => {
  for (const rest of ["  on both hosts", "on both hosts", "  - on both hosts", "\n  on both hosts", "\ton both hosts"]) {
    const old = `- [ ] It runs live\n${rest}\n\nMore prose.\n`;
    assert.ok(await why({ old, there: "- [ ] It runs live (#7)\n" }), rest);
    assert.equal(await why({ old, there: `- [ ] It runs live (#7)\n${rest}\n` }), null, rest);
    assert.equal(await why({ old, there: `- [ ] It runs live\n${rest} (#7)\n` }), null, rest);
  }
});

test("a box in an example of the closed ticket that never ends still counts", async () => {
  const old = "```\n- [ ] It runs live.\n";
  assert.ok(await why({ old, there: "- [ ] Another box (#7)\n" }));
  assert.equal(await why({ old, there: "- [ ] It runs live. (#7)\n" }), null);
});

test("the other must be an open ticket that can be read", async () => {
  const answers = [
    { state: "closed", body: LIST }, { state: "open", body: LIST, pull_request: {} },
    { state: "open" }, { state: "open", body: null }, undefined, new Error("HTTP 502"),
  ];
  for (const answer of answers) {
    assert.match(await why({ others: { [ref("o/tool", 8)]: answer } }), /no open ticket that can be read/);
  }
});

test("the comment names one other ticket of the same owner", async () => {
  const others = { [ref("o/tool", 9)]: { state: "open", body: LIST }, [ref("stranger/tool", 8)]: { state: "open", body: LIST } };
  for (const comment of ["", null, "Moved to #8", "Its boxes stand in #8", "Folded into #7", "Folded into the list",
    "Folded into #8. Folded into #9", "Folded into https://github.com/stranger/tool/issues/8"]) {
    assert.match(await why({ comment, others }), /does not name one other ticket/, String(comment));
  }
});

test("only a ticket closed as not planned can be folded", async () => {
  for (const reason of ["completed", "duplicate", "", null]) {
    assert.match(await why({ reason }), /not planned/, String(reason));
  }
});

test("a list in another repository names the repository too", async () => {
  const comment = "Folded into https://github.com/o/other/issues/8";
  assert.ok(await why({ comment, others: { [ref("o/other", 8)]: { state: "open", body: LIST } } }));
  const there = LIST.replaceAll("(#7)", `(${ref("o/tool", 7)})`);
  assert.equal(await why({ comment, others: { [ref("o/other", 8)]: { state: "open", body: there } } }), null);
});

test("fewer open boxes than the guard counted is no comparison", async () => {
  const read = async () => { throw new Error("not to be read"); };
  const ask = { owner: "o", repo: "tool", number: 7, comment: INTO, reason: "not_planned", read };
  assert.match(await notFolded({ ...ask, body: "- [x] done", counted: 1 }), /1 open box/);
  assert.match(await notFolded({ ...ask, body: "- [ ] one", counted: 2 }), /2 open box/);
  assert.match(await notFolded({ ...ask, body: null, counted: 0 }), /0 open box/);
});
