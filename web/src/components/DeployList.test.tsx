import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { Deploy } from "../api/types";
import { DeployList, shortSha } from "./DeployList";

function deploy(overrides: Partial<Deploy> = {}): Deploy {
  return {
    id: "d1",
    repo: "acme/web",
    service: "web",
    environment: "production",
    sha: "abc1234def5678",
    ref: "main",
    status: "failed",
    actor: "octocat",
    workflow: "deploy.yml",
    run_id: "1",
    run_url: "https://github.com/acme/web/actions/runs/1",
    monitor_id: null,
    incident_id: "i1",
    started_at: new Date(Date.now() - 120_000).toISOString(),
    finished_at: new Date(Date.now() - 60_000).toISOString(),
    duration_seconds: 60,
    created_at: new Date().toISOString(),
    ...overrides,
  };
}

describe("shortSha", () => {
  it("keeps seven characters, like git does", () => {
    expect(shortSha("abc1234def5678")).toBe("abc1234");
  });
});

describe("DeployList", () => {
  it("renders nothing when there is nothing to show", () => {
    const { container } = render(<DeployList deploys={[]} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("shows the deploy that caused the incident, with a linked run", () => {
    render(<DeployList deploys={[deploy()]} />);

    expect(screen.getByText("Deploys")).toBeInTheDocument();
    expect(screen.getByText("failed")).toBeInTheDocument();
    expect(screen.getByText("abc1234")).toBeInTheDocument();
    expect(screen.getByText("production")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "run" })).toHaveAttribute(
      "href",
      "https://github.com/acme/web/actions/runs/1",
    );
  });

  it("lists several deploys so a rollback is visible next to the failure", () => {
    render(
      <DeployList
        deploys={[
          deploy({ id: "d1", status: "failed", sha: "aaaaaaa1111" }),
          deploy({ id: "d2", status: "succeeded", sha: "bbbbbbb2222" }),
        ]}
      />,
    );

    expect(screen.getByText("aaaaaaa")).toBeInTheDocument();
    expect(screen.getByText("bbbbbbb")).toBeInTheDocument();
    expect(screen.getByText("succeeded")).toBeInTheDocument();
  });

  it("does not invent a run link when the workflow gave none", () => {
    render(<DeployList deploys={[deploy({ run_url: null })]} />);
    expect(screen.queryByRole("link", { name: "run" })).not.toBeInTheDocument();
  });
});