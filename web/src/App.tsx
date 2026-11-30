import { useEffect } from "react";

import { AdminPage } from "./pages/AdminPage";
import { PublicStatusPage } from "./pages/PublicStatusPage";
import { WarRoomPage } from "./pages/WarRoomPage";
import { routeHref, useRoute, type RouteName } from "./lib/router";

const TITLES: Record<RouteName, string> = {
  public: "Incident Engine — Status",
  "war-room": "War room — Incident Engine",
  admin: "Admin — Incident Engine",
};

const NAV: { route: RouteName; label: string }[] = [
  { route: "public", label: "Status" },
  { route: "war-room", label: "War room" },
  { route: "admin", label: "Admin" },
];

export default function App() {
  const { route } = useRoute();

  useEffect(() => {
    document.title = TITLES[route];
  }, [route]);

  return (
    <>
      <header className="app-header">
        <div className="app-header__inner">
          <a className="brand" href={routeHref("public")}>
            <span className="brand__mark" aria-hidden="true" />
            Incident Engine
          </a>
          <nav className="app-nav" aria-label="Primary">
            {NAV.map((item) => (
              <a
                key={item.route}
                className="app-nav__link"
                href={routeHref(item.route)}
                aria-current={route === item.route ? "page" : undefined}
              >
                {item.label}
              </a>
            ))}
          </nav>
        </div>
      </header>

      <main className="app-main">
        {route === "public" ? <PublicStatusPage /> : null}
        {route === "war-room" ? <WarRoomPage /> : null}
        {route === "admin" ? <AdminPage /> : null}
      </main>

      <footer className="app-footer">
        <div className="app-footer__inner">
          <span>Self-hosted status and incident command.</span>
          <span>
            <a href="/docs">API docs</a> · <a href="/api/v1/public/status">status JSON</a>
          </span>
        </div>
      </footer>
    </>
  );
}