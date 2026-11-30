# ADR 0009 — SSE for the public page, WebSocket for the war room, and a backplane from day one

- **Status:** accepted
- **Date:** 2026-11-30
- **Decides:** real-time transport, resume semantics, and multi-replica fan-out

## Context

Three separate decisions got made together in M4, and they are easy to confuse:

1. **Which transport?** Statuspage-style products stream one-way to anonymous
   visitors; PagerDuty-style products need engineers to collaborate in real time.
2. **How does a client resume?** Mobile networks drop connections constantly. A
   status page that misses the "resolved" event is worse than useless.
3. **How does fan-out survive a second replica?** An in-process hub works
   perfectly until you scale, at which point it fails silently.

## Decision

**SSE for the public status page; WebSocket for the war room.** Both, chosen per
use case rather than picking one for the whole product.

| | SSE (`GET /api/v1/public/stream`) | WebSocket (`WS /api/v1/ws`) |
| --- | --- | --- |
| Direction | Server → client | Bidirectional |
| Auth | None (public) | API key |
| Resume | Native `Last-Event-ID` | None implemented |
| Infrastructure | Plain HTTP, no sticky sessions | Needs a backplane |

**`Last-Event-ID` replay, with a gap-free handoff.** Every event carries the
monotonic `seq` from `stream_events`. On reconnect the client sends the last `seq`
it processed and the server replays everything after it.

The subtle part: the stream **subscribes to the backplane before querying the
replay log**. Querying first and subscribing second leaves a window in which an
event is in neither the replay nor the live feed, and is silently lost — the worst
class of bug, because it only manifests under load. The cost of subscribing first
is a few duplicate deliveries, which are discarded by `seq`.

**A backplane abstraction from the start, defaulting to in-process.** `memory` is
correct for exactly one replica. `redis` is required for more than one, because an
in-process hub cannot reach a subscriber connected to a different process. The
interface exists in M4 so that scaling out is a configuration change rather than a
refactor. Redis was verified against a real Redis server, not just by inspection.

**Bounded per-subscriber queues with a resync.** A subscriber that cannot keep up
is dropped (`RESYNC`) rather than allowed to grow the server's memory without
limit. This is only safe *because* of replay: the client reconnects, sends its
`Last-Event-ID`, and receives what it missed. The bounded buffer and the durable
log are two halves of one mechanism.

## Consequences

**Good**

- The public page gets the simplest possible transport: no auth, no heartbeat
  protocol, no sticky sessions, and native reconnect in every browser.
- Replay means a phone that slept through an incident still sees the full
  timeline on wake-up, in order, exactly once.
- The slow-consumer policy cannot OOM the server, and cannot lose events.
- Multi-replica deployment is `REALTIME_BACKPLANE=redis`, with no code change.
- Verified in three places: the generator (pytest), real HTTP framing (smoke test
  against uvicorn), and Redis pub/sub (against a live Redis).

**Bad**

- **The WebSocket sends its API key as a query parameter**, because the browser
  WebSocket API cannot set headers. Keys in URLs end up in proxy logs. The right
  fix is a short-lived single-use ticket issued over HTTP and consumed on connect;
  not built, and this is the weakest security point in the system as it stands.
- **The WebSocket has no resume protocol.** A dropped war-room connection loses
  whatever was published while it was down, until a client reloads. SSE is the
  better tool here and the war room should arguably adopt it too.
- **Two transports means two code paths to keep in step.** Accepted because the
  alternative is one transport that is a poor fit for one of the two audiences.
- **Redis pub/sub is fire-and-forget.** A message published while no replica is
  subscribed is gone. Acceptable only because `stream_events` is the durable log
  and replay covers recovery. If replay were ever removed, this would become data
  loss.
- **`Last-Event-ID` replay is capped** at `SSE_REPLAY_LIMIT` (500). A client that
  has been gone long enough to exceed that gets the most recent events and a gap
  it is not told about; it should be told to resync instead. Deferred, and worth
  fixing before this is used for anything that matters.

## Alternatives considered

- **WebSocket for everything.** Rejected: anonymous public subscribers would need
  auth-adjacent plumbing, a resume protocol written by hand, and sticky sessions.
  SSE gives all of that for free from a plain HTTP endpoint.
- **SSE for everything, no WebSocket.** Tempting, and defensible on simplicity
  grounds. Rejected because the war room genuinely wants bidirectional messages
  (acknowledgements, presence) and pretending otherwise would mean long-polling
  back up the channel.
- **Long-polling.** Rejected: higher latency, more requests, and worse proxy
  behaviour than SSE for the same one-way semantics.
- **In-process hub only, "scale later".** Rejected: it fails *silently* on the
  second replica, and the failure looks like a client bug rather than an
  architecture bug.
- **Redis Streams instead of pub/sub.** Better durability, more complexity, and it
  would duplicate the role `stream_events` already plays. Not worth it while
  Postgres owns the durable log.
- **Unbounded per-subscriber queues.** Rejected: one stalled client would be
  enough to exhaust memory. Backpressure beats availability here.