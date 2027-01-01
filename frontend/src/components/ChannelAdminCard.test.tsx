// @vitest-environment jsdom
import { screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { MaintenanceJob } from "@/lib/api";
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
import { ChannelAdminCard } from "./ChannelAdminCard";

const START = "POST /channels/ch/backfill-about";
const STATUS = "GET /channels/ch/backfill-about/jobs/7";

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

function job(values: Partial<MaintenanceJob> = {}): MaintenanceJob {
  return {
    id: 7,
    kind: "about_backfill",
    channel: "ch",
    status: "running",
    total_count: 5,
    completed_count: 0,
    failed_count: 0,
    with_metadata_count: 0,
    current_target: null,
    error: null,
    created_at: "2030-01-01T00:00:00Z",
    finished_at: null,
    ...values,
  };
}

const button = () => screen.getByRole<HTMLButtonElement>("button", { name: "Backfill" });

async function startBackfill(status: Answer | (() => Answer)) {
  const backend = stubBackend({ [START]: ok({ status: "accepted", job_id: 7 }), [STATUS]: status });
  const user = renderPage(<ChannelAdminCard channel={channel} />);
  await user.click(button());
  await pass(10);
  return { backend, user };
}

/** The box that says how the backfill goes. */
const result = () => screen.getByText(/inspected/).parentElement!;

beforeEach(setUpPage);
afterEach(tearDownPage);

describe("a backfill whose status can't be read", () => {
  it("shows a 404, stops asking and can be started again", async () => {
    const next = vi
      .fn<() => Answer>()
      .mockReturnValue(failure(404, "backfill job not found"))
      .mockReturnValueOnce(ok(job({ completed_count: 2 })));
    const { backend, user } = await startBackfill(next);
    expect(button().disabled).toBe(true);
    await pass(2000);
    expect(screen.getByRole("alert").textContent).toContain("404 backfill job not found");
    expect(result().textContent).toContain("Last known: 2 / 5 inspected");
    await pass(120_000);
    expect(backend.count(STATUS)).toBe(2);
    await user.click(button());
    expect(backend.count(START)).toBe(2);
  });

  it("slows down on a 500, and clears the error when an answer comes", async () => {
    const next = vi
      .fn<() => Answer>()
      .mockReturnValue(ok(job({ completed_count: 3 })))
      .mockReturnValueOnce(ok(job({ completed_count: 2 })))
      .mockReturnValueOnce(failure(500, "broken"));
    const { backend } = await startBackfill(next);
    await pass(2000);
    expect(screen.getByRole("alert").textContent).toContain("500 broken");
    expect(result().textContent).toContain("Reading archives: 2 / 5 inspected");
    expect(button().disabled).toBe(true);
    await pass(9000);
    expect(backend.count(STATUS)).toBe(2);
    await pass(1500);
    expect(backend.count(STATUS)).toBe(3);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(result().textContent).toContain("Reading archives: 3 / 5 inspected");
  });
});

describe("the result of a backfill", () => {
  it.each<[string, Partial<MaintenanceJob>, string, string]>([
    ["running", { completed_count: 2, failed_count: 1 }, "Reading archives: 2 / 5", "brand"],
    ["completed", { status: "completed", completed_count: 5 }, "Finished: 5 / 5", "brand"],
    [
      "failed with a reason",
      { status: "failed", error: "TimeoutError" },
      "Failed: 0 / 5 inspected, 0 with metadata.TimeoutError",
      "red",
    ],
    [
      "failed without a reason",
      { status: "failed", error: "" },
      "Failed: 0 / 5 inspected, 0 with metadata.The server gave no reason.",
      "red",
    ],
    [
      "some unreadable",
      { status: "completed", completed_count: 3, failed_count: 2 },
      "Finished with unreadable archives: 3 / 5 inspected, 0 with metadata, 2 unreadable.",
      "amber",
    ],
    [
      "all unreadable",
      { status: "completed", failed_count: 5 },
      "Failed: 0 / 5 inspected, 0 with metadata, 5 unreadable.No archive could be read.",
      "red",
    ],
    [
      "stopped at its limit",
      { status: "completed", completed_count: 5, error: "run again" },
      "Finished: 5 / 5 inspected, 0 with metadata.run again",
      "brand",
    ],
  ])("%s", async (_, values, text, colour) => {
    await startBackfill(ok(job(values)));
    expect(result().textContent).toContain(text);
    expect(result().className).toContain(colour);
  });
});
