import { describe, expect, it } from "vitest";

import { parseRoute, routeHref } from "./router";

describe("parseRoute", () => {
  it("maps known hashes to pages", () => {
    expect(parseRoute("#/")).toBe("public");
    expect(parseRoute("#/war-room")).toBe("war-room");
    expect(parseRoute("#/admin")).toBe("admin");
    expect(parseRoute("")).toBe("public");
  });

  it("falls back to the status page rather than a blank screen", () => {
    expect(parseRoute("#/nonsense")).toBe("public");
    expect(parseRoute("#/admin/deeper")).toBe("public");
  });

  it("ignores a query string on the hash", () => {
    expect(parseRoute("#/war-room?incident=abc")).toBe("war-room");
  });
});

describe("routeHref", () => {
  it("round-trips through parseRoute", () => {
    for (const route of ["public", "war-room", "admin"] as const) {
      expect(parseRoute(routeHref(route))).toBe(route);
    }
  });
});