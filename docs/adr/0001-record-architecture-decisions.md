# ADR 0001 — Record architecture decisions

- **Status:** accepted
- **Date:** 2026-11-30
- **Deciders:** project author

## Context

This project exists partly as a portfolio artifact. A reviewer looking at the code
can see *what* was built but not *why*, and several of the choices here are
non-obvious and would look wrong without context — for example, storing only an
HMAC of an API key, or accepting that a `check_results` table has no foreign key
to `monitors`.

Recording decisions in an append-only log makes the reasoning reviewable, prevents
relitigating settled questions, and demonstrates engineering judgement rather than
just code volume.

## Decision

Every architecturally significant decision gets a numbered record in `docs/adr/`,
in the lightweight format popularised by Michael Nygard: **Context**, **Decision**,
**Consequences**, and — where useful — **Alternatives considered**.

A record is *significant* if reversing it later would be expensive: schema shape,
transport choice, consistency model, deployment topology, or a third-party
dependency that is hard to remove.

Records are immutable once accepted. A changed decision gets a new record that
supersedes the old one, with both retained. The history is the point.

## Consequences

- Reviewers can evaluate reasoning, not just outcomes.
- Some duplication between ADRs, `README.md`, and `PLAN.md`. Accepted: the ADRs are
  the durable record, the others are orientation.
- Small ongoing cost of writing a record per significant change.

## Alternatives considered

- **No ADRs, rely on commit messages.** Rejected: commit messages explain a
  change, not a durable design position, and they are not discoverable.
- **A single long `DESIGN.md`.** Rejected: it accretes contradictions and gets
  rewritten, destroying the record of *what changed and when*.
- **A wiki.** Rejected: drifts out of sync with the code and is not versioned with it.