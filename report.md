# report — infra-public#250: shared-template drift check (Plan)

## Claim

Ticket: quadseven/infra-public#250. Claim: claim:lead-backlog.

## Status

Plan-first draft opened before applying any source edits. The earlier staged
template_drift edits did not follow Plan-first and are being recovered into this
fresh worktree at base e3ed9aa. The acceptance criteria below are the required
definition of done; the thirteen template_drift tests did not cover the
markdown outline cases (two-H1 failure, fenced shell-comment pass, missing
outline heading warning, long CLAUDE.md failure), so those are added here.

## Acceptance criteria (not yet complete)

- [ ] Reusable workflow _reusable.template-drift.yml with named inputs
- [ ] template_drift.py compares templates as data, fails on drift
- [ ] Thin self-caller self-template-drift.yml
- [ ] Fixture tests cover every named input
- [ ] Markdown outline validation: two-H1 failure, fenced shell-comment pass,
      missing outline heading warning, long CLAUDE.md failure
- [ ] Registered in .loom/validation.conf and check.workflow-hygiene.yml;
      README and docs/reusables.md updated

## Out of scope

- Docs-sync caller PR (separate live acceptance box)
- Cross-repo PRs, pushes to other repos, ticket writes, tick boxes, evidence
  markers

## Size: M

Refs #250
