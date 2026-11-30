# ADR 0011 — Vite + React for the frontend, served by the API itself

- **Status:** accepted
- **Date:** 2026-11-30
- **Decides:** frontend framework, routing, real-time client strategy, and how the bundle is hosted

## Context

M6 is the first part of this system a human being actually looks at. Three
constraints shaped every choice:

1. **The zero-cost deployment is one always-on service** (ADR 0004). A second host
   for a static bundle means a second deploy, a second place for CORS to be wrong,
   and possibly a second bill.
2. **The API already does the hard work.** Status, history, and incidents are
   computed server-side; the frontend reads them. There is no page here that needs
   to be rendered before the API can answer.
3. **The real-time contract already exists** — SSE with `Last-Event-ID` replay for
   the public page, WebSocket for the war room (ADR 0009). The frontend's job is to
   honour it, not to invent a second one.

## Decision

**Vite + React + TypeScript, no meta-framework.** The status page is a read-only
view of an API that already computes its answers. Server-side rendering would buy
nothing an API response does not already have, and would add a Node server to a
deployment whose whole premise is "one free-tier process".

**The built bundle is served by FastAPI at `/`.** `web/dist` is mounted when it
exists and skipped when it does not, so the API runs on its own — a worker image, a
curl-only environment, or the test suite. Development uses Vite's proxy, so the
browser sees one origin in both modes and CORS is a dev-only concern.

**Hash routing, hand-rolled.** Three pages, no nested layout, no data loaders.
`#/`, `#/war-room`, `#/admin` need no server rewrite rule, which is one less thing
to get wrong on whichever host serves the bundle. The router is thirty lines and
has its own tests. It also means the server does **not** need a catch-all rewrite:
only `/` and real files are served, and every other path is an honest 404 — a
blanket `index.html` fallback would answer every typo and every probe with a 200,
which is exactly the kind of lie a status page must not tell.

**`EventSource` and `WebSocket` directly, with no client library.** The browser's
`EventSource` *is* the resume protocol: it reconnects by itself and replays
`Last-Event-ID` automatically. A wrapper library would replace a solved problem
with a dependency. The war room needs a little more — backoff, ping, and stopping
on a rejected key — and that is a ninety-line hook, not a framework.

**Refetch on an event instead of patching state from the event payload.** Events
are a signal that something changed, not the new state. A page that patches from
payloads can drift when two events race; a page that re-queries the API shows what
the API says. Refreshes are debounced, so a burst costs one request.

**The API key lives in `sessionStorage`.** A war room credential should die with
the tab. This is not perfect — any XSS on the origin can read either store — and
the honest fix is a short-lived ticket, which ADR 0009 already lists as the
weakest point in the system.

**Two new public endpoints, because the page needed them.** `/public/status`
returned a single 90-day percentage per monitor and active incidents without their
updates. A status page needs per-day bars and public incident history, so
`/public/monitors/{id}/uptime` and `/public/incidents` were added — public-only,
`is_public` filtered, and covered by tests that check internal notes cannot leak.

## Consequences

**Good**

- One process serves both API and page: no CORS in production, one thing to deploy,
  and the free-tier target stays reachable.
- The bundle is small (81 kB gzipped JS, 3.7 kB gzipped CSS) because the app brings
  no UI framework, no state library, and no router.
- The real-time behaviour is tested where it is most likely to break: fake
  `EventSource`/`WebSocket` transports drive the reconnect, backoff, resync, and
  rejected-key paths without a browser.
- A day with no samples renders as hatched "no data", not as green — the page does
  not claim uptime it cannot evidence.
- The frontend is a separate CI job: typecheck, tests, and a production build, so a
  build that only works locally cannot merge.

**Bad**

- **No server-side rendering, so no SEO beyond what a crawler executes.** For a
  status page reached from a link, this is acceptable; for a marketing site it
  would not be.
- **Hand-written types can drift from `schemas.py`.** There is no code generation.
  Mitigation is a test that fetches the live OpenAPI document and fails if a path
  the client calls has disappeared — necessary, not sufficient.
- **No resume protocol in the war room.** A reconnect refetches rather than
  replaying, because the WebSocket carries no `Last-Event-ID` (ADR 0009). The
  public page does not have this problem.
- **The admin console has no confirmation dialog for destructive actions beyond a
  two-step inline button.** No undo, no soft-delete UI (the API soft-deletes).
- **`sessionStorage` is not a security boundary.** It survives page reloads and is
  readable by any script on the origin. Recorded rather than papered over.

## Alternatives considered

- **Next.js.** Server rendering, file routing, and image optimisation — none of
  which a status page gains from, at the cost of a Node server in the deployment.
- **Plain server-rendered HTML with htmx.** Genuinely tempting and considerably
  less code. Rejected because the war room wants live updates and interactive
  state, and the SSE/WebSocket plumbing would end up hand-written either way.
- **React Router.** Correct for a larger app; here it is a dependency and a bundle
  for three routes and no nested layout.
- **A separate static host (Cloudflare Pages/Vercel) for the bundle.** Better CDN
  distribution, but a second deployment target and a CORS surface for one free-tier
  service that can serve it directly.
- **A client-side cache (React Query/SWR).** No cache invalidation problem exists
  yet: the page re-queries on an event and renders what it gets. Adding one now
  would be complexity bought on speculation.
- **Generating the TypeScript client from OpenAPI.** The right end state, and the
  drift test is a stopgap. Deferred until the API surface stops changing every
  milestone.