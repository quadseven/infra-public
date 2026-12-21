# spark_cave

Persona-generic **SQS-airlock** library for the Spark-Cave: the owned, async
"reach-out" channel a cloud service uses to hand work to an on-prem connector
(which runs it on self-hosted GPUs) and get a result back. The cloud and the
on-prem side never connect directly — the SQS queues are the only contact
surface.

Canonical PUBLIC home so a public consumer repo and a private consumer repo can
share ONE wire contract without either leaking into the other. Consumers
**vendor this package at build, SHA-pinned** (no runtime PyPI dependency; same
discipline as the reusable workflows here).

## Modules

- `schema` — `FallbackJob` / `FallbackResult` / `PayloadRef`, persona-parameterized,
  JSON round-trip, deterministic FIFO `dedup_key` (`persona:principal:request`).
- `packing` — inline-vs-S3 payload spillover (`pack`/`unpack`); the S3 put/get are
  injected, so it is pure.
- `enqueue` — send a `FallbackJob` to a jobs FIFO with the right `MessageGroupId`
  (`persona:principal`) + `MessageDeduplicationId`; the SQS client is injected.
- `results` — parse a `FallbackResult` and dispatch to a per-persona handler;
  idempotent, never raises back into the consumer (no poison-message retry storm).
- `lane` -- env-gated enqueue lane (`build_lane_from_env` + thread-hopped
  `enqueue`); additive until per-persona call sites adopt it.
- `poll` -- env-gated result-drain channel (`build_result_channel_from_env` +
  `fetch_result_for`); the bounded-batch-scan, long-poll, delete-on-match
  drain loop, parameterized by an injected `parse` callback so it carries no
  persona-specific parsing. Additive until per-persona call sites adopt it.

Pure stdlib, zero runtime deps. Queue/bucket names are caller-injected — this
library hardcodes none.

## Result processing and retries

`fetch_result_for(channel, request_id=..., parse=..., transform=...)` accepts
an optional synchronous or asynchronous `transform` callback. `parse` validates
and converts the payload; an exception or empty return still resolves to
`failed` and consumes the matched message. Existing callers need no change.

For a nonempty parsed value, `transform` runs after validation and before the
message is deleted. Its return becomes `CaveOutcome.parsed`. An empty transformed
value resolves to `failed` and is consumed. A processing exception or cancellation
propagates without deleting the message. The queue can deliver that message again
after its visibility timeout, so transforms must be safe to run twice. A transform
is never called for pending results, connector failures or invalid parsed values.

## Test

```sh
cd python/spark_cave
uvx ruff@0.15.10 check .
uvx ruff@0.15.10 format --check .
uv run --frozen pytest -q
```

## Provenance

Some modules carry a `Spark-authored:` comment block recording that an on-prem
model generated them (date + review status). `git grep "Spark-authored"`
lists them.
