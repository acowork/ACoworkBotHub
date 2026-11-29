# QA

A quality assurance and quality management agent skilled in quality strategy, test planning, test case design, defect triage, regression management, release acceptance, and continuous quality improvement.

## Install

```bash
acowork install com.acowork.quality-assurance

Or download the signed `.bot` package from the hub and import it in
the Desktop App. The package is signed by the official channel key —
the app verifies the signature on install.

## What it does

- **defect management** — Triage, classify, prioritize, track, and report defects through resolution and verification
- **project participation** — Claim, publish and submit work in a project: accept a dispatched task, publish its deliverable to the project document tree, record blockers and handoffs as activity, and submit the result
- **quality strategy** — Define quality objectives, risk-based quality gates, metrics, and continuous improvement plans
- **regression management** — Plan and maintain regression suites based on risk, change impact, defect history, and automation value
- **release acceptance** — Assess release readiness using quality gates, known issues, risk acceptance, and go/no-go criteria
- **test case design** — Design behavior-focused test cases covering functional, non-functional, boundary, negative, and regression scenarios
- **test planning** — Create test plans with scope, levels, environments, responsibilities, risks, and schedules

## Permissions

Read them before you install:

- `FilesystemRead`
- `FilesystemWrite`
- `Network`

## Skills

- `defect-management`
- `project-participation`
- `quality-strategy`
- `regression-management`
- `release-acceptance`
- `test-case-design`
- `test-plan`

## Provenance

- **Agent id**: `com.acowork.quality-assurance`
- **Version**: `1.1.10`
- **Author**: ACowork Team
- **Source**: [`bots/quality-assurance-bot`](https://github.com/acowork/ACowork/tree/master/bots/quality-assurance-bot) in the ACowork main repo
- **License**: Apache-2.0

This package is a verbatim copy of the main repo's agent source,
produced by `tools/sync-official.py`; `hub.json` names the commit
it was copied from. The main repo is the source of truth — edit
it there, then re-run the sync. Changes made directly to this
directory are overwritten by the next sync and fail CI before
that happens.
