// @vitest-environment jsdom
import { screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ImportJob, ImportJobResultEntry } from "@/lib/api";
import type { Channel } from "@/lib/types";
import {
  failure,
  ok,
  pass,
  renderPage,
  setUpPage,
  stubBackend,
  tearDownPage,
  type Answer,
} from "@/test/page";
import { ImportFromUpstreamCard } from "./ImportFromUpstreamCard";

const STATUS = "GET /channels/ch/import/jobs/7";

const channel: Channel = {
  id: 1,
  name: "ch",
  description: null,
  private: false,
  storage_prefix: "ch",
  mirror_url: null,
  mirror_cache_seconds: 0,
  mirror_retention_days: null,
  my_role: "owner",
};

const file = {
  name: "pkg-a",
  version: "1.0.0",
  build: "h0",
  build_number: 0,
  subdir: "linux-64",
  filename: "pkg-a-1.0.0-h0.conda",
  size: 1000,
  sha256: null,
  md5: null,
  depends: [],
  constrains: [],
  in_target_channel: false,
};

function job(values: Partial<ImportJob> = {}): ImportJob {
  return {
    id: 7,
    channel: "ch",
    upstream_url: "https://up.example",
    status: "running",
    total_count: 5,
    completed_count: 0,
    failed_count: 0,
    written_bytes: 0,
    current_filename: null,
    error: null,
    results: [],
    created_at: "2030-01-01T00:00:00Z",
    finished_at: null,
    ...values,
  };
}

const failed = (n: number, error?: string): ImportJobResultEntry => ({
  subdir: "linux-64",
  filename: `pkg-${n}-1.0.0-h0.conda`,
  status: "error",
  error,
});

/** Import a file through the card, up to the first answer about the job. */
async function startImport(status: Answer | (() => Answer)) {
  const backend = stubBackend({
    "GET /upstream/search": ok({
      matched: 1,
      truncated: false,
      packages: [{ name: "pkg-a", in_channels: [] }],
    }),
    "GET /upstream/versions": ok({ versions: [file], truncated: false }),
    "POST /channels/ch/import/preview": ok({
      upstream_url: "https://up.example",
      direct_requested: [file],
      transitive_new: [],
      transitive_satisfied_locally: [],
      total_new_bytes: 1000,
    }),
    "POST /channels/ch/import": ok({ job_id: 7 }),
    [STATUS]: status,
  });
  const user = renderPage(<ImportFromUpstreamCard channel={channel} />);
  await user.type(screen.getByPlaceholderText(/Search package name/), "pkg");
  await pass(400);
  await pass(10);
  await user.click(screen.getByRole("button", { name: "pkg-a" }));
  await pass(10);
  await user.click(screen.getByRole("checkbox"));
  await user.click(screen.getByRole("button", { name: "Import 1…" }));
  await pass(10);
  await user.click(screen.getByRole("button", { name: "Import 1" }));
  await pass(10);
  return backend;
}

/** The title of the progress window, and the window. */
function progress() {
  const title = screen.getByRole("heading", { name: /^Import(?!.*from upstream)/ });
  const element = title.parentElement!.parentElement!;
  return {
    title,
    dialog: within(element),
    bar: element.querySelector<HTMLElement>("[style*=width]")!,
  };
}

beforeEach(setUpPage);
afterEach(tearDownPage);

describe("an import whose status can't be read", () => {
  it("shows a 404 and stops asking", async () => {
    const backend = await startImport(failure(404, "import job not found"));
    expect(backend.count(STATUS)).toBe(1);
    expect(screen.getByRole("alert").textContent).toContain("404 import job not found");
    expect(progress().title.textContent).toBe("Import status unknown");
    await pass(120_000);
    expect(backend.count(STATUS)).toBe(1);
    expect(screen.getByRole("alert")).toBeTruthy();
  });

  it("asks once more when the window is looked at again, and goes on if answered", async () => {
    const next = vi
      .fn<() => Answer>()
      .mockReturnValue(ok(job({ completed_count: 2 })))
      .mockReturnValueOnce(failure(401, "not signed in"))
      .mockReturnValueOnce(failure(401, "not signed in"));
    const backend = await startImport(next);
    await pass(60_000);
    const lookAgain = async () => {
      window.dispatchEvent(new Event("visibilitychange"));
      await pass(10);
    };
    await lookAgain();
    await pass(60_000);
    expect(backend.count(STATUS)).toBe(2);
    expect(screen.getByRole("alert").textContent).toContain("401 not signed in");
    await lookAgain();
    expect(screen.queryByRole("alert")).toBeNull();
    await pass(1000);
    expect(backend.count(STATUS)).toBe(4);
  });

  it("keeps the last known progress on a 403 during the import", async () => {
    const next = vi
      .fn<() => Answer>()
      .mockReturnValue(failure(403, "no access"))
      .mockReturnValueOnce(ok(job({ completed_count: 2 })));
    const backend = await startImport(next);
    await pass(1000);
    expect(screen.getByRole("alert").textContent).toContain("403 no access");
    expect(progress().title.textContent).toBe("Import status unknown");
    expect(progress().bar.style.width).toBe("40%");
    await pass(60_000);
    expect(backend.count(STATUS)).toBe(2);
  });

  it.each<[string, Answer, string]>([
    ["a 500", failure(500, "broken"), "500 broken"],
    ["no network", "unreachable", "Failed to fetch"],
  ])("asks every 10 seconds after %s", async (_, answer, reason) => {
    const backend = await startImport(answer);
    expect(screen.getByRole("alert").textContent).toContain(reason);
    expect(progress().title.textContent).toBe("Importing…");
    await pass(9000);
    expect(backend.count(STATUS)).toBe(1);
    await pass(1500);
    expect(backend.count(STATUS)).toBe(2);
    await pass(30_000);
    expect(backend.count(STATUS)).toBe(5);
  });

  it("goes on asking while the browser says it is offline", async () => {
    const online = vi.spyOn(navigator, "onLine", "get").mockReturnValue(true);
    try {
      const next = vi.fn<() => Answer>().mockReturnValueOnce(ok(job({ completed_count: 2 })));
      next.mockReturnValue("unreachable");
      const backend = await startImport(next);
      online.mockReturnValue(false);
      window.dispatchEvent(new Event("offline"));
      await pass(1000);
      expect(screen.getByRole("alert").textContent).toContain("Failed to fetch");
      await pass(10_000);
      expect(backend.count(STATUS)).toBe(3);
    } finally {
      online.mockReturnValue(true);
      window.dispatchEvent(new Event("online"));
      online.mockRestore();
    }
  });

  it("clears the error and asks every second again after an answer", async () => {
    const next = vi
      .fn<() => Answer>()
      .mockReturnValue(ok(job({ completed_count: 3 })))
      .mockReturnValueOnce(ok(job({ completed_count: 2 })))
      .mockReturnValueOnce(failure(500, "broken"));
    const backend = await startImport(next);
    await pass(1000);
    expect(screen.getByRole("alert")).toBeTruthy();
    expect(progress().bar.style.width).toBe("40%");
    await pass(10_000);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(progress().bar.style.width).toBe("60%");
    const before = backend.count(STATUS);
    await pass(3000);
    expect(backend.count(STATUS)).toBe(before + 3);
  });

  it("keeps the error while the next request has no answer yet", async () => {
    const next = vi
      .fn<() => Answer>()
      .mockReturnValue("pending")
      .mockReturnValueOnce(failure(500, "broken"));
    const backend = await startImport(next);
    await pass(15_000);
    expect(backend.count(STATUS)).toBe(2);
    expect(screen.getByRole("alert").textContent).toContain("500 broken");
  });
});

describe("the result of an import", () => {
  it.each<[string, Partial<ImportJob>, string, string]>([
    ["running", { completed_count: 1, failed_count: 1 }, "Importing…", "brand"],
    ["all stored", { status: "completed", completed_count: 5 }, "Import complete", "brand"],
    ["no files", { status: "completed", total_count: 0 }, "Import complete", "brand"],
    [
      "some failed",
      { status: "completed", completed_count: 3, failed_count: 2, results: [failed(1), failed(2)] },
      "Import finished: 2 of 5 files failed",
      "amber",
    ],
    [
      "one of one failed",
      { status: "completed", total_count: 1, failed_count: 1, results: [failed(1)] },
      "Import failed",
      "red",
    ],
    ["all failed", { status: "completed", failed_count: 5 }, "Import failed", "red"],
    [
      "the job failed after storing all",
      { status: "failed", completed_count: 5, error: "reindex failed" },
      "Import failed",
      "red",
    ],
  ])("%s", async (_, values, title, colour) => {
    const backend = await startImport(ok(job(values)));
    expect(progress().title.textContent).toBe(title);
    expect(progress().bar.className).toContain(colour);
    if (values.status) {
      await pass(20_000);
      expect(backend.count(STATUS)).toBe(1);
    }
  });

  it.each([
    [500, "broken"],
    [404, "import job not found"],
  ])("stays when it is read again and the answer is a %i", async (status, detail) => {
    const next = vi
      .fn<() => Answer>()
      .mockReturnValue(failure(status, detail))
      .mockReturnValueOnce(ok(job({ status: "completed", completed_count: 5 })));
    const backend = await startImport(next);
    // Looked at again once the answer is stale, the window asks again.
    await pass(31_000);
    window.dispatchEvent(new Event("visibilitychange"));
    await pass(10);
    expect(backend.count(STATUS)).toBe(2);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(progress().title.textContent).toBe("Import complete");
    await pass(60_000);
    expect(backend.count(STATUS)).toBe(2);
  });

  it("gives a plain sentence for a failure without a reason", async () => {
    await startImport(ok(job({ status: "failed", error: "" })));
    expect(progress().dialog.getByText("The server gave no reason.")).toBeTruthy();
  });

  it("lists each failed file with its reason, also one that failed after it was stored", async () => {
    await startImport(
      ok(
        job({
          status: "completed",
          completed_count: 2,
          failed_count: 3,
          results: [
            failed(1, "refused"),
            failed(2, ""),
            { ...failed(3, "TimeoutError"), status: "stored" },
            { ...failed(4), status: "stored" },
          ],
        }),
      ),
    );
    const rows = progress().dialog.getAllByRole("listitem");
    expect(rows.map((row) => row.textContent)).toEqual([
      "linux-64/pkg-1-1.0.0-h0.condarefused",
      "linux-64/pkg-2-1.0.0-h0.condano reason given",
      "linux-64/pkg-3-1.0.0-h0.condaTimeoutError",
    ]);
  });
});
