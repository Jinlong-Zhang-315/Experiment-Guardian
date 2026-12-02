import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { ExecutionPage } from "./ExecutionPage";

afterEach(() => vi.restoreAllMocks());

it("shows attempts and the append-only execution timeline", async () => {
  const run = {
    execution_run_id: "run-1", project_id: "p1", run_manifest_id: "manifest-1",
    manifest_hash: "a".repeat(64), created_by: "user-1", status: "RUNNING",
    expected_snapshot_hash: "b".repeat(64), current_generation: 1,
    created_at: "2026-08-05T00:00:00Z", updated_at: "2026-08-05T00:01:00Z",
    attempts: [{
      attempt_id: "attempt-1", execution_run_id: "run-1", attempt_number: 1,
      generation: 1, status: "RUNNING", effective_status: "RUNNING",
      heartbeat_stale: false, start_conformance_status: "CONSISTENT",
      retry_planned: false,
      start_conformance_report: {
        stage: "EXECUTION_START", status: "CONSISTENT",
        expected_snapshot_hash: "b".repeat(64), observed_snapshot_hash: "c".repeat(64),
        checks: [], allowed_to_start: true,
      },
      last_heartbeat_at: "2026-08-05T00:01:00Z", started_at: "2026-08-05T00:00:30Z",
      created_at: "2026-08-05T00:00:00Z",
    }],
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (String(input).endsWith("/execution-runs")) return Response.json({ items: [run] });
    return Response.json({
      ...run,
      expected_snapshot: { manifest_id: "manifest-1" },
      events: [{
        event_id: "event-1", execution_run_id: "run-1", attempt_id: "attempt-1",
        sequence: 1, generation: 1, event_type: "attempt.started", payload: {},
        event_hash: "d".repeat(64), created_at: "2026-08-05T00:00:30Z",
      }],
    });
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/projects/p1/executions"]}><Routes><Route path="/projects/:projectId/executions" element={<ExecutionPage />} /></Routes></MemoryRouter></QueryClientProvider>);
  expect(await screen.findByRole("heading", { name: "运行与尝试" })).toBeInTheDocument();
  expect(await screen.findByText("Attempt 1")).toBeInTheDocument();
  expect(await screen.findByText("#1 attempt.started")).toBeInTheDocument();
});
