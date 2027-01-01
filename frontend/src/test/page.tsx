// Renders components against a stubbed backend, with time under the test's
// control. Test files that use it start with `// @vitest-environment jsdom`.

import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { vi } from "vitest";

/** What the backend does with a request: answer, or not be reachable. */
export type Answer = { status: number; body: unknown } | "unreachable" | "pending";

export const ok = (body: unknown): Answer => ({ status: 200, body });
export const failure = (status: number, detail: string): Answer => ({
  status,
  body: { detail },
});

export function setUpPage() {
  vi.useFakeTimers();
  // Testing Library knows only Jest's fake timers, and waits for good on any
  // others. It looks for this global, and for the mark React reads.
  vi.stubGlobal("jest", { advanceTimersByTime: vi.advanceTimersByTime });
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
}

export function tearDownPage() {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
}

/** Let `ms` pass, with everything that is due in that time. */
export async function pass(ms: number) {
  await act(() => vi.advanceTimersByTimeAsync(ms));
}

/**
 * Replace fetch(). `routes` maps "METHOD /path" below /api, without the query,
 * to an answer or to a function that gives the next one.
 */
export function stubBackend(routes: Record<string, Answer | (() => Answer)>) {
  const requests: string[] = [];
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    const route = `${init?.method ?? "GET"} ${url.replace(/^\/api/, "").replace(/\?.*$/, "")}`;
    requests.push(route);
    const entry = routes[route];
    if (entry === undefined) throw new Error(`no answer for ${route}`);
    const answer = typeof entry === "function" ? entry() : entry;
    if (answer === "unreachable") throw new TypeError("Failed to fetch");
    if (answer === "pending") return new Promise<Response>(() => {});
    return new Response(JSON.stringify(answer.body), { status: answer.status });
  });
  return { count: (route: string) => requests.filter((r) => r === route).length };
}

/** Render `ui` with the app's providers, as if the browser were at `address`. */
export function renderPage(ui: ReactNode, address = "/") {
  // Retries, as the app's own client does: what polls must not add to them.
  const client = new QueryClient({
    defaultOptions: { queries: { retry: 2, staleTime: 30_000 } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[address]}>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
  return userEvent.setup({ advanceTimers: (ms) => vi.advanceTimersByTimeAsync(ms) });
}
