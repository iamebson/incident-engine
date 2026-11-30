/**
 * A hash router in thirty lines, on purpose.
 *
 * The app has three pages and no nested layout, so a routing library would add a
 * dependency, a bundle, and a redirect rule on whichever host serves `dist/`.
 * Hash routes need none of that: static hosting and FastAPI's static mount both
 * serve `index.html` for any path, so `#/war-room` always lands.
 */

import { useCallback, useEffect, useState } from "react";

export type RouteName = "public" | "war-room" | "admin";

const BY_HASH: Record<string, RouteName> = {
  "": "public",
  "#": "public",
  "#/": "public",
  "#/war-room": "war-room",
  "#/admin": "admin",
};

/** Unknown hashes fall back to the public page rather than a blank screen. */
export function parseRoute(hash: string): RouteName {
  const withoutQuery = hash.split("?")[0] ?? "";
  return BY_HASH[withoutQuery] ?? "public";
}

export function routeHref(name: RouteName): string {
  return name === "public" ? "#/" : `#/${name}`;
}

export interface Router {
  route: RouteName;
  navigate: (next: RouteName) => void;
}

export function useRoute(): Router {
  const [route, setRoute] = useState<RouteName>(() =>
    typeof window === "undefined" ? "public" : parseRoute(window.location.hash),
  );

  useEffect(() => {
    const onChange = () => setRoute(parseRoute(window.location.hash));
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);

  const navigate = useCallback((next: RouteName) => {
    window.location.hash = routeHref(next);
  }, []);

  return { route, navigate };
}