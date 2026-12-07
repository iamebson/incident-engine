# ADR 0013 — Two stream channels, because one channel was a privacy leak

- **Status:** accepted
- **Date:** 2026-12-07
- **Decides:** which events anonymous subscribers can see, and where that decision is made

## Context

This was found while building M7, not designed into M4 — which is the point of
recording it.

The system has `is_public` on incidents, on timeline updates, and on monitors. The
public HTTP endpoints respect it: `/public/status` filters, and
`/public/incidents` filters both incidents and their updates. But the real-time
path did not. `_consume_event_log` wrote **every** outbox event to the single
`status` channel, and `/public/stream` replays that channel to any anonymous
caller. A private incident's title, its impact, and internal-only timeline notes
were therefore published to anyone who opened the stream.

No test caught it, because every test asserted that public things *appear*. None
asserted that private things *do not*. That asymmetry is the actual defect.

## Decision

**Two channels, and the visibility decision is made once, at write time.**

| Channel | Written | Read by |
| --- | --- | --- |
| `status` | only events whose payload says `is_public: true` | anonymous SSE (`/public/stream`) |
| `internal` | every event | authenticated war room (`/ws`) |

Both are rows in `stream_events`, distinguished by the `channel` column that
already existed. The public stream subscribes to and replays `status`; the war room
subscribes to `internal`, which also carries every public event. The relay
publishes each payload to the channel it names.

**The default is deny.** An event with no `is_public` key is treated as internal.
Forgetting the flag costs a missing public update, which is visible and fixable;
the other default costs a leak, which is neither.

**`seq` stays a single global sequence, filtered per channel.** A public event
consumes two sequence numbers, so a public subscriber resumes from the sequence of
its own `status` row rather than from the global maximum. `Last-Event-ID` resumes
correctly either way, because the replay query is already scoped by channel.

## Consequences

**Good**

- Private incidents and internal notes cannot reach anonymous subscribers, and the
  guarantee is structural: there is one place that decides, and it decides by
  defaulting to the internal channel.
- The war room gets a superset of the public feed with no extra machinery.
- The tests now assert the negative — that a private incident produces **no**
  `status` row — which is the assertion that was missing.

**Bad**

- **Public events are stored twice** (one row per channel). Storage doubles for
  public traffic; acceptable at this volume, and the alternative — per-subscriber
  filtering of a single row — would push the visibility check into the live
  fan-out path and the replay query, i.e. two places to get wrong instead of one.
- **The channel column is now load-bearing.** Anything that reads
  `stream_events` without filtering by channel sees both copies, which is a
  reasonably easy mistake for future code to make.
- **A mislabelled write is still possible.** If a future emit call sets
  `is_public: true` on an internal event, it leaks. There is no schema-level
  guarantee tying the payload flag to the incident's own `is_public`.
- **The two channels can drift** in ordering: a public event appears later on
  `internal` than a subsequent private one would, so a war-room client that mixed
  channels would see interleaving it cannot reconstruct. The war room reads one
  channel, so it does not arise today.

## Alternatives considered

- **Filter at read time with an `is_public` column on `stream_events`.** Fixes the
  replay query, and leaves the live path: the backplane broadcasts to every
  subscriber of a channel, so a subscriber would have to filter frames itself —
  and one buggy or third-party subscriber is a leak. Deciding at write time means
  a private payload is never in a channel an anonymous client can subscribe to.
- **Separate tables per visibility.** More schema, same outcome, and it breaks the
  single-sequence `Last-Event-ID` contract for no gain.
- **Drop the public stream and poll `/public/status`.** Removes the class of bug
  and removes the feature the project is built around.
- **Emit only public events and let the war room poll.** Simple, and makes the war
  room a second-class view of exactly the data that matters during an incident.
- **Trust the payload flag without the channel split.** That is what the code
  already did, in effect — it just never consulted the flag.