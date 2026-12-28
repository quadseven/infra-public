# infra-public

Reusable CI/CD building blocks: GitHub Actions reusable workflows, the
guard scripts behind them, and one small Python library. Everything here
takes its configuration as inputs and secrets, so you can call it from your
own repository with your own runners, registries and credentials.

Read [`AGENTS.md`](AGENTS.md) before contributing: this repository is
public, and that file is the rule for everything written to it.

## What it does

1. Reusable workflows that lint, test, build and ship a project: Python,
   Rust, container images, Kubernetes and GitHub Pages.
2. Guard workflows that refuse leaked private identifiers and stale CI
   config, reopen issues closed with unticked boxes, and report CI settings
   that drift across a fleet of repos.
3. The scripts behind those guards, runnable on any checkout, and working
   example callers to copy.

## Quick start

Pin to a full commit SHA, never a branch or tag:

```yaml
jobs:
  check:
    uses: quadseven/infra-public/.github/workflows/check.python.yml@<commit-sha>
    with:
      working-directory: .
```

Every input, secret and output of every reusable is listed in
[`docs/reusables.md`](docs/reusables.md). That page is generated from the
workflows and CI fails when it is stale, so it is the reference to trust.
The `canary.*.yml` workflows in `.github/workflows/` are working callers
you can copy.

## How it works

```mermaid
flowchart LR
  Caller[Caller workflow] -->|inputs, secrets| Workflow[Reusable workflow]
  Workflow --> Guards[Guard scripts]
  Workflow --> Infra[Caller's registry, cluster or Pages site]
  Guards --> Result[Check result on the caller's PR]
  Gen[reusable_docs.py] --> Ref[docs/reusables.md]
```

A caller workflow in your repository names a reusable workflow by commit SHA
and passes inputs and secrets. The reusable workflow runs the guard scripts
in `.github/scripts/` and, for the build and deploy paths, talks to the
infrastructure you supply. Results come back as checks on the caller's pull
request. `reusable_docs.py` generates the reference page from the workflows.

## Reusable workflows

| Workflow | What it does |
| --- | --- |
| `check.python.yml` | ruff lint and format check, uv install, pytest |
| `check.rust.yml` | `cargo fmt --check`, `cargo clippy -D warnings`, `cargo test` |
| `build.container.yml` | single-arch image build on a native runner (no QEMU), optional ECR push, digest output |
| `build.container-multiarch.yml` | native amd64 and arm64 builds merged into one manifest list |
| `ship.python.yml` | `check.python.yml`, then `build.container-multiarch.yml`, gated on the check |
| `deploy.k8s.yml` | build, push and roll out a container to a Kubernetes cluster, with a rollout gate and smoke probe |
| `deploy.pages.yml` | publish a directory to GitHub Pages; `dry_run: true` uploads the Pages artifact and stops before the publish |
| `_reusable.smoke-test.yml` | curl a list of endpoints with retries and assert status and body |
| `_reusable.upstream-drift-check.yml` | open an issue when a pinned upstream repo moves past its pin |
| `_reusable.fleet-drift.yml` | weekly: take the majority value of each shared CI setting across a list of repos and keep one issue per repo that drifts, never asking a newer pin to downgrade |
| `_reusable.leak-scan.yml` | refuse a PR, issue or tree that carries private identifiers (hostnames, private IPs, local paths, names) |
| `_reusable.ci-config-freshness.yml` | fail a PR whose branch is missing CI config commits (workflows, actions, rulesets, validation contract) that landed on the base after it forked; see [`docs/ci-config-freshness.md`](docs/ci-config-freshness.md) |
| `_reusable.aggregate-gate.yml` | one check a ruleset can require alone: fails when any other leg failed, was cancelled, skipped or never started ([guide](examples/aggregate-gate/README.md)) |
| `_reusable.size-ratchet.yml` | enforce base-commit line ceilings and only lower oversized-file records on default-branch pushes ([guide](examples/size-ratchet/README.md)) |
| `check.issue-close-completeness.yml` | reopen an issue closed while a box in it is unticked, unless the owner closed it by hand or another open ticket holds its boxes |
| `ticket-evidence.yml` | tick a ticket's boxes from the quoted evidence of a PR merged into the default branch (in a stack, put the evidence into the PR that lands there) or an allowed evidence comment; when no box is left, a closing keyword or a comment closes it, while `Refs` and `Part of` only tick; keep one evidence comment per ticket, edited, and write nothing when nothing changed; run recorded `Proof:` commands after a deploy or on a schedule and tick the boxes they prove, and keep one open issue while those runs fail; note a new ticket whose box names no proof |
| `_reusable.template-drift.yml` | check shared documentation against pinned templates on each pull request |
| `sync.public-repo-docs.yml` | open a PR that syncs a repo's `AGENTS.md`/`CLAUDE.md` with `templates/public-repo/`, or with its work rules alone (`variant: private`) |

## Run and test locally

Root guard and workflow checks are listed, in order, in
[`.loom/validation.conf`](.loom/validation.conf) (excluding `python/spark_cave`,
the leak scan, CodeQL, CI config freshness and canaries). To run them all:

```sh
python3 .github/scripts/validation_contract.py --run
```

It needs Python 3.11 or later and Node 24. CI runs the same contract on every
pull request that touches it (`check.loom-validation.yml`).
`python/spark_cave` has its own suite (`check.spark-cave.yml`): from that
directory, run `uvx ruff@0.15.10 check .`, `uvx ruff@0.15.10 format --check .`,
and `uv run --frozen pytest -q`.

## Configuration

Some paths need infrastructure that does not ship with this repository.
None is needed for the lint, test and build-only paths.

- **Registry push.** Container builds and Kubernetes deploys authenticate
  differently. `build.container.yml` supports `registry-type: ecr` (through an
  AWS role you trust for GitHub OIDC via `role_to_assume`) or `none`, and
  `build.container-multiarch.yml` and `ship.python.yml` support `ghcr` (with
  the caller's `packages: write`), `ecr`, or `none`; with `push: false` they
  only build. `deploy.k8s.yml` requires the `registry-host` input and
  `registry-username` / `registry-password` secrets, and has no `push` input.
- **Pages site.** `deploy.pages.yml` publishes to a repository with GitHub
  Pages enabled (source: GitHub Actions) and a `github-pages` environment,
  with the caller's `pages: write` and `id-token: write`. With
  `dry_run: true` it only builds and uploads the Pages artifact.
- **Cluster access.** `deploy.k8s.yml` reaches the cluster either by joining
  a Tailscale tailnet with your auth key and using your kubeconfig, or from
  a runner that already runs inside the cluster (`cluster-access:
  in-cluster`).
- **Leak-scan deny list.** `_reusable.leak-scan.yml` checks generic shapes
  with no setup. Its optional second layer reads extra terms (names,
  product words) from an SSM parameter through an AWS role you supply.
- **Runners.** Most reusables accept a runner input (`runner`, `runs_on`, or
  per-arch runner inputs), except `_reusable.size-ratchet.yml`, which pins
  `ubuntu-latest`. The defaults are GitHub-hosted runners; point them at your
  own pool if you have one. A public repository keeps the hosted default: its
  Actions minutes are free, and a self-hosted pool is shared capacity. Take a
  self-hosted label only for a job that needs a private network, a cluster, a
  real device, a secret that must not leave your machines, or a signing
  identity held on one of them.

## Scripts and packages

- `.github/scripts/check_private_leaks.py` - the leak scanner the leak-scan
  workflow runs. `--staged`, `--diff BASE...HEAD`, `--text-file` or
  `--tree`.
- `.github/scripts/workflow_hygiene.py` - lints workflows and shell scripts
  (SHA pins, curl timeouts, `set -e`, job timeouts, template injection and
  more). See [`docs/workflow-hygiene.md`](docs/workflow-hygiene.md).
- `.github/scripts/validation_contract.py` - checks that
  `.loom/validation.conf` lists only commands a pull-request workflow
  really runs, and with `--run` runs them.
- `.github/scripts/reusable_docs.py` - generates `docs/reusables.md`.
- `.github/scripts/ci_config_freshness.py` - the check behind
  `_reusable.ci-config-freshness.yml`: lists base-branch commits to CI
  config after the merge-base. `--base`, `--head`, `--paths`.
- `python/spark_cave/` - a stdlib-only Python library for a queue-based
  job handoff between a cloud service and an on-prem worker. See its
  [README](python/spark_cave/README.md).

## Status

Open work is tracked in the [repository goal](https://github.com/quadseven/infra-public/issues/114).

## Contributing

Changes land through a pull request; direct pushes to `main` are refused.
A pull request must pass the leak scan, the CI config freshness check,
CodeQL, the workflow checks in the validation contract and review by
`grug-tribe[bot]`. Before opening one, run the contract and the leak scanner:

```sh
python3 .github/scripts/validation_contract.py --run
python3 .github/scripts/check_private_leaks.py --staged
```

Read [AGENTS.md](AGENTS.md) first: this repository is public.

See also: [How to file a ticket for the free-lane queue](docs/crush-free-queue.md)
