// @vitest-environment jsdom
import { screen } from "@testing-library/react";
import { Link, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { Channel, Package, PackageVersion } from "@/lib/types";
import { ok, pass, renderPage, setUpPage, stubBackend, tearDownPage } from "@/test/page";
import PackageDetail from "./PackageDetail";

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

/** `count` versions, the newest first: every tenth for win-64, the others for noarch. */
function makePackage(name: string, count: number): Package {
  const versions = Array.from({ length: count }, (_, i): PackageVersion => {
    const version = `1.${count - 1 - i}`;
    const subdir = i % 10 === 9 ? "win-64" : "noarch";
    return {
      version,
      build: "0",
      build_number: 0,
      subdir,
      filename: `${name}-${version}-0.conda`,
      size: 1,
      sha256: null,
      version_order: i,
    };
  });
  return {
    name,
    description: null,
    summary: null,
    doc_url: null,
    home: null,
    dev_url: null,
    versions,
  };
}

async function openPackage(...packages: Package[]) {
  const backend = stubBackend({
    "GET /channels/ch": ok(channel),
    ...Object.fromEntries(packages.map((p) => [`GET /channels/ch/packages/${p.name}`, ok(p)])),
    "DELETE /channels/ch/packages/win-64/big-1.91-0.conda": () => {
      packages[0]!.versions = packages[0]!.versions.filter((v) => v.subdir !== "win-64");
      return ok(null);
    },
  });
  const user = renderPage(
    <>
      <Link to="/channels/ch/packages/other">to the other package</Link>
      <Routes>
        <Route path="/channels/:channel/packages/:name" element={<PackageDetail />} />
      </Routes>
    </>,
    `/channels/ch/packages/${packages[0]!.name}`,
  );
  await pass(10);
  return { backend, user };
}

const toggles = () =>
  [...document.querySelectorAll<HTMLElement>("tbody button[aria-expanded]")];
const drawn = () => toggles().map((button) => button.textContent!.replace("▸", ""));
// By role would be slow: it works out the style of every element, for every row.
const button = (text: string) =>
  [...document.querySelectorAll("button")].find((b) => b.textContent === text);
const moreButtons = () =>
  [...document.querySelectorAll("button")].filter((b) => /^Show \d|^Show all/.test(b.textContent!));
const platforms = () => screen.queryByLabelText<HTMLSelectElement>("Platform");
const status = () => document.querySelector("[role=status]")?.textContent;

beforeEach(setUpPage);
afterEach(tearDownPage);

it("draws 100 of 2,000 rows, and the others on request", async () => {
  const { user } = await openPackage(makePackage("big", 2000));
  expect(drawn()).toHaveLength(100);
  expect(drawn()[0]).toBe("1.1999");
  expect(screen.getByText("(2000)").parentElement!.textContent).toBe("Versions(2000)");
  expect(status()).toBe("Showing 100 of 2000");

  button("Show 100 more")!.focus();
  await user.keyboard("{Enter}");
  expect(drawn()).toHaveLength(200);
  // The keyboard goes on at the first new row.
  expect(document.activeElement).toBe(toggles()[100]);

  await user.click(button("Show all 2000")!);
  expect(new Set(drawn()).size).toBe(2000);
  expect(document.activeElement).toBe(toggles()[200]);
  expect(status()).toBe("Showing 2000 of 2000");
  expect(moreButtons()).toEqual([]);
});

it("sorts all rows, not only those drawn", async () => {
  const { user } = await openPackage(makePackage("big", 2000));
  await user.click(screen.getByTitle("Sort by version"));
  expect(drawn()).toHaveLength(100);
  expect(drawn().slice(0, 2)).toEqual(["1.0", "1.1"]);
});

it("filters all rows by platform", async () => {
  const { user } = await openPackage(makePackage("big", 2000));
  expect([...platforms()!.options].map((o) => o.textContent)).toEqual([
    "All (2000)",
    "noarch (1800)",
    "win-64 (200)",
  ]);

  await user.selectOptions(platforms()!, "win-64");
  expect(status()).toBe("Showing 100 of 200 for win-64, 2000 in total");
  expect(drawn().slice(0, 2)).toEqual(["1.1990", "1.1980"]);
  await user.click(button("Show 100 more")!);
  expect(drawn()).toHaveLength(200);
  expect(drawn().at(-1)).toBe("1.0");

  await user.selectOptions(platforms()!, "");
  expect(drawn()).toHaveLength(100);
});

it("shows a small package without controls", async () => {
  await openPackage(makePackage("small", 100));
  expect(drawn()).toHaveLength(100);
  expect(platforms()).toBeNull();
  expect(status()).toBeUndefined();
  expect(moreButtons()).toEqual([]);
});

it("starts anew on the page of another package", async () => {
  const { user } = await openPackage(makePackage("big", 300), makePackage("other", 300));
  await user.selectOptions(platforms()!, "win-64");
  await user.click(screen.getByText("to the other package"));
  await pass(10);
  expect(document.querySelector("h1")!.textContent).toBe("other");
  expect(platforms()!.value).toBe("");
  expect(drawn()).toHaveLength(100);
});

it("shows all platforms again when the chosen one has no file left", async () => {
  vi.stubGlobal("confirm", () => true);
  const big = makePackage("big", 101);
  // One file for win-64 only.
  big.versions.forEach((v, i) => (v.subdir = i === 9 ? "win-64" : "noarch"));
  const { user } = await openPackage(big);
  await user.selectOptions(platforms()!, "win-64");
  expect(drawn()).toEqual(["1.91"]);
  await user.click(button("Delete")!);
  await pass(10);
  expect(drawn()).toHaveLength(100);
  expect(platforms()).toBeNull();
});
