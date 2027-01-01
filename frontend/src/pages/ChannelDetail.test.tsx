// @vitest-environment jsdom
import { screen } from "@testing-library/react";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { Channel, Package, PackageSummary } from "@/lib/types";
import { ok, pass, renderPage, setUpPage, stubBackend, tearDownPage } from "@/test/page";
import ChannelDetail from "./ChannelDetail";
import PackageDetail from "./PackageDetail";

const SUMMARIES = "GET /channels/ch/package-summaries";
const FULL_LIST = "GET /channels/ch/packages";

const channel: Channel = {
  id: 1,
  name: "ch",
  description: null,
  private: false,
  storage_prefix: "ch",
  mirror_url: null,
  mirror_cache_seconds: 0,
  mirror_retention_days: null,
  my_role: "writer",
};

const summaries: PackageSummary[] = [
  { name: "alpha", latest_version: "1.10", subdirs: ["win-64", "linux-64"], version_count: 7 },
  { name: "beta", latest_version: null, subdirs: [], version_count: 0 },
];

const alpha: Package = {
  name: "alpha",
  description: null,
  summary: null,
  doc_url: null,
  home: null,
  dev_url: null,
  versions: [
    {
      version: "1.10",
      build: "0",
      build_number: 0,
      subdir: "noarch",
      filename: "alpha-1.10-0.conda",
      size: 1,
      sha256: null,
    },
  ],
};

async function openChannel() {
  const backend = stubBackend({
    "GET /channels/ch": ok(channel),
    [SUMMARIES]: ok(summaries),
    "GET /channels/ch/packages/alpha": ok(alpha),
    "DELETE /channels/ch/packages/noarch/alpha-1.10-0.conda": ok(null),
  });
  const user = renderPage(
    <Routes>
      <Route path="/channels/:channel" element={<ChannelDetail />} />
      <Route path="/channels/:channel/packages/:name" element={<PackageDetail />} />
    </Routes>,
    "/channels/ch",
  );
  await pass(10);
  return { backend, user };
}

const rows = () =>
  screen
    .queryAllByRole("link")
    .filter((link) => link.getAttribute("href")?.includes("/packages/"))
    // The cells of the wide layout; the narrow one repeats them in one line.
    .map((link) => [...link.children].filter((_, i) => i !== 1).map((cell) => cell.textContent));

beforeEach(() => {
  setUpPage();
  // jsdom lays nothing out, and the list draws only what fits its height.
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(600);
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(800);
});
afterEach(() => {
  tearDownPage();
  vi.restoreAllMocks();
});

it("shows the summaries, and never asks for the full list", async () => {
  const { backend, user } = await openChannel();
  expect(rows()).toEqual([
    ["alpha", "1.10", "win-64, linux-64", "7"],
    ["beta", "—", "—", "0"],
  ]);
  await user.type(screen.getByPlaceholderText("Filter packages…"), "ALP");
  expect(rows().map(([name]) => name)).toEqual(["alpha"]);
  expect(screen.getByText("1 of 2")).toBeTruthy();
  expect(backend.count(SUMMARIES)).toBe(1);
  expect(backend.count(FULL_LIST)).toBe(0);
});

it("asks again after a file was deleted on the package's page", async () => {
  vi.stubGlobal("confirm", () => true);
  const { backend, user } = await openChannel();
  await user.click(screen.getByRole("link", { name: /alpha/ }));
  await pass(10);
  await user.click(screen.getByRole("button", { name: "Delete" }));
  await pass(10);
  await user.click(screen.getByRole("link", { name: /Back to ch/ }));
  await pass(10);
  expect(backend.count(SUMMARIES)).toBe(2);
});
