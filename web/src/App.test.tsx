import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";

function RouterHistoryProbe() {
  const location = useLocation();
  const navigate = useNavigate();
  return <div>
    <output data-testid="route-path">{location.pathname}</output>
    <button aria-label="测试后退" onClick={() => navigate(-1)} />
    <button aria-label="测试前进" onClick={() => navigate(1)} />
  </div>;
}

function renderApp(path = "/") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <App />
        <RouterHistoryProbe />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("Experiment Guardian Web shell", () => {
  it("redirects unauthenticated users to Cognito Managed Login", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({ error: { code: "AUTHENTICATION_FAILED", message: "未登录" } }),
          { status: 401, headers: { "Content-Type": "application/json" } },
        ),
      ),
    );
    renderApp("/projects/example/settings");
    expect(await screen.findByRole("heading", { name: "实验治理工作台" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "使用团队身份登录" })).toHaveAttribute(
      "href",
      expect.stringContaining("/api/v1/auth/login"),
    );
  });

  it("renders the four operational navigation entries for a signed-in user", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          return Response.json({
            user_id: "u1", team_id: "t1", session_id: "s1", name: "Owner",
            email: "owner@example.com", role: "OWNER", csrf_token: "csrf",
            recent_authentication: true, absolute_expires_at: "2026-07-23T00:00:00Z",
          });
        }
        if (url.endsWith("/projects")) {
          return Response.json({ items: [{ project_id: "p1", name: "NTU60", description: "Demo", active: true }] });
        }
        return Response.json({
          project: { project_id: "p1", name: "NTU60", description: "Demo", active: true },
          current: {
            context: { context_id: "c1", version: 1, effective_at: "2026-07-22T00:00:00Z", confirmed_by: "u1" },
            active_intent: { intent_id: "i1", version: 1, mode: "FORMAL" },
            constraints: [],
            context_payload: { goal: "复现实验", dataset: "NTU60", protocol: "40/20", mainline_model: "shift-gcn", baseline: {}, active_config: {} },
            intent_payload: { name: "baseline", objective: "复现", hypothesis: "一致", intent_receipt: "confirmed" },
            human_readable: {
              status: "READY", format: "MARKDOWN", generator: "DETERMINISTIC_TEMPLATE",
              generator_version: "policy-narrative-v1", content: "# NTU60 正式策略\n\n## 项目目标\n复现实验",
              context_id: "c1", context_version: 1, intent_id: "i1", intent_version: 1,
              source_hash: "a".repeat(64), current_source_hash: "a".repeat(64),
              generated_by: "u1", generated_at: "2026-07-22T00:00:00Z",
              authoritative: false, governance_notice: "结构化数据为准",
            },
          },
          context_history: [],
        });
      }),
    );
    renderApp("/projects/p1/settings");
    expect(await screen.findByRole("heading", { name: "NTU60" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "项目正式说明" })).toBeInTheDocument();
    expect(screen.getByText("复现实验")).toBeInTheDocument();
    for (const name of ["项目设置", "计划审批", "实验审核", "实验查询", "实际执行"]) {
      expect(screen.getByRole("link", { name })).toBeInTheDocument();
    }
  });

  it("keeps the selected project across every project navigation entry", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/auth/me")) {
        return Response.json({
          user_id: "u1", team_id: "t1", session_id: "s1", name: "Owner",
          email: "owner@example.com", role: "OWNER", csrf_token: "csrf",
          recent_authentication: true, absolute_expires_at: "2026-07-23T00:00:00Z",
          agent_enabled: true,
        });
      }
      if (url.endsWith("/projects")) {
        return Response.json({ items: [
          { project_id: "p1", name: "Project Alpha", description: "First", active: true },
          { project_id: "p2", name: "Project Beta", description: "Second", active: true },
        ] });
      }
      const settingsMatch = url.match(/\/projects\/(p1|p2)\/settings$/);
      if (settingsMatch) {
        const id = settingsMatch[1];
        return Response.json({
          project: { project_id: id, name: id === "p1" ? "Project Alpha" : "Project Beta", description: "", active: true },
          current: {
            context: { context_id: `context-${id}`, version: 1 },
            active_intent: { intent_id: `intent-${id}`, version: 1, mode: "FORMAL" },
            constraints: [],
            context_payload: { goal: `${id} goal`, dataset: "NTU60", protocol: "40/20", mainline_model: "TDSM", baseline: {}, active_config: {} },
            intent_payload: { name: `${id} intent`, objective: "validate", hypothesis: "stable", intent_receipt: "confirmed" },
          },
          context_history: [],
        });
      }
      if (/\/projects\/(p1|p2)\/(plan-checks|submissions|experiments|execution-runs)$/.test(url)
        || /\/projects\/(p1|p2)\/agent\/threads\?archived=false$/.test(url)) {
        return Response.json({ items: [], total: 0, limit: 50, offset: 0 });
      }
      return new Response("not found", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    renderApp("/projects/p1/plans");
    const picker = await screen.findByRole("combobox", { name: "项目" });
    expect(picker).toHaveValue("p1");

    fireEvent.change(picker, { target: { value: "p2" } });
    await waitFor(() => expect(picker).toHaveValue("p2"));
    expect(screen.getByTestId("route-path")).toHaveTextContent("/projects/p2/plans");
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining("/projects/p2/plan-checks"),
      expect.anything(),
    ));

    fireEvent.click(screen.getByRole("button", { name: "测试后退" }));
    await waitFor(() => expect(picker).toHaveValue("p1"));
    expect(screen.getByTestId("route-path")).toHaveTextContent("/projects/p1/plans");
    fireEvent.click(screen.getByRole("button", { name: "测试前进" }));
    await waitFor(() => expect(picker).toHaveValue("p2"));
    expect(screen.getByTestId("route-path")).toHaveTextContent("/projects/p2/plans");

    const destinations = [
      ["项目设置", "/projects/p2/settings"],
      ["计划审批", "/projects/p2/plan-checks"],
      ["实验审核", "/projects/p2/submissions"],
      ["实验查询", "/projects/p2/experiments"],
      ["实际执行", "/projects/p2/execution-runs"],
      ["治理 Agent", "/projects/p2/agent/threads?archived=false"],
    ] as const;
    for (const [label, endpoint] of destinations) {
      const link = screen.getByRole("link", { name: label });
      expect(link).toHaveAttribute("href", expect.stringContaining("/projects/p2/"));
      fireEvent.click(link);
      await waitFor(() => expect(fetchMock.mock.calls.some(([request]) => String(request).endsWith(endpoint))).toBe(true));
      expect(picker).toHaveValue("p2");
      expect(screen.getByTestId("route-path")).toHaveTextContent("/projects/p2/");
      if (label === "项目设置") {
        expect(await screen.findByRole("heading", { name: "Project Beta" })).toBeInTheDocument();
      }
    }

    cleanup();
    renderApp("/projects/p2/settings");
    expect(await screen.findByRole("combobox", { name: "项目" })).toHaveValue("p2");
    expect(await screen.findByRole("heading", { name: "Project Beta" })).toBeInTheDocument();
    expect(screen.getByTestId("route-path")).toHaveTextContent("/projects/p2/settings");
  });

  it("does not silently fall back when a routed project is unavailable", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/auth/me")) {
        return Response.json({
          user_id: "u1", team_id: "t1", session_id: "s1", name: "Owner",
          email: "owner@example.com", role: "OWNER", csrf_token: "csrf",
          recent_authentication: true, absolute_expires_at: "2026-07-23T00:00:00Z",
          agent_enabled: true,
        });
      }
      if (url.endsWith("/projects")) {
        return Response.json({ items: [{ project_id: "p1", name: "Project Alpha", description: "", active: true }] });
      }
      return new Response("not found", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    renderApp("/projects/not-authorized/settings");
    expect(await screen.findByRole("heading", { name: "项目不可用" })).toBeInTheDocument();
    expect(screen.getByText("该项目不存在，或当前账号没有访问权限。")).toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([request]) => String(request).includes("/projects/not-authorized/settings"))).toBe(false);
  });
});
