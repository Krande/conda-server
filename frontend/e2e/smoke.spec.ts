import { expect, test, type Page } from "@playwright/test";

// These smoke tests touch anon-accessible paths, plus a few states the real
// server can't be put into here, for which the API's answers are stubbed.
// Login requires a live identity provider; testing that belongs elsewhere
// (mock OIDC or a dedicated integration suite). What we're protecting against here is
// the kind of regression that breaks page loads outright — broken
// bundles, missing routes, mis-wired queries.

test.describe("public surface", () => {
  test("home renders heading, search, and primary nav", async ({ page }) => {
    await page.goto("/");
    await expect(
      page.getByRole("heading", { name: "conda-server", level: 1 }),
    ).toBeVisible();
    await expect(
      page.getByPlaceholder("Search packages or channels…"),
    ).toBeVisible();
    await expect(page.getByRole("link", { name: /Channels/i }).first()).toBeVisible();
  });

  test("search input short-circuits under min length", async ({ page }) => {
    await page.goto("/");
    const search = page.getByPlaceholder("Search packages or channels…");
    await search.fill("x");
    // Page should NOT render the "No matches" panel or a results card —
    // the home landing content is still visible.
    await expect(page.getByText("Quick install")).toBeVisible();
  });

  test("channels page loads (empty-state or list)", async ({ page }) => {
    await page.goto("/channels");
    await expect(
      page.getByRole("heading", { name: /^Channels$/, level: 1 }),
    ).toBeVisible();
    // Either "No channels yet" empty state, or the filter input is
    // rendered. Both are healthy ways to present the page.
    const emptyState = page.getByText(/No channels (yet|match)/i);
    const filter = page.getByPlaceholder(/Filter channels/i);
    await expect(emptyState.or(filter).first()).toBeVisible();
  });

  test("unknown route lands on NotFound", async ({ page }) => {
    await page.goto("/this-path-does-not-exist-43f2");
    await expect(page.getByText(/404|not found/i).first()).toBeVisible();
  });

  test("tokens page demands sign-in for anon", async ({ page }) => {
    await page.goto("/tokens");
    // Header has its own Sign in link for anon; scope to the page's
    // main content area so we only match the EmptyState's CTA.
    await expect(
      page.getByRole("main").getByRole("button", { name: /Sign in/i }),
    ).toBeVisible();
  });

  test("admin page demands sign-in for anon", async ({ page }) => {
    await page.goto("/admin");
    await expect(
      page.getByRole("main").getByRole("button", { name: /Sign in/i }),
    ).toBeVisible();
  });
});

test.describe("sign-in", () => {
  test("/login goes to the server's sign-in endpoint", async ({ page }) => {
    await page.route("**/api/auth/login*", (route) =>
      route.fulfill({ contentType: "text/html", body: "sign-in endpoint" }),
    );
    await page.goto("/channels");

    const signIn = page.waitForRequest("**/api/auth/login*");
    await page.goto("/login?redirect=%2Ftokens%3Fa%3D1", { waitUntil: "commit" });
    expect(new URL((await signIn).url()).searchParams.get("redirect")).toBe(
      "/tokens?a=1",
    );
    await expect(page.getByText("sign-in endpoint")).toBeVisible();

    // The back button skips /login, which would only lead here again.
    await page.goBack();
    await expect(page).toHaveURL(/\/channels$/);
  });

  for (const target of ["//host.invalid/x", "https://host.invalid/x", "/login"]) {
    test(`/login refuses ${target} as return address`, async ({ page }) => {
      await page.route("**/api/auth/login*", (route) =>
        route.fulfill({ contentType: "text/html", body: "sign-in endpoint" }),
      );
      const signIn = page.waitForRequest("**/api/auth/login*");
      await page.goto(`/login?redirect=${encodeURIComponent(target)}`, {
        waitUntil: "commit",
      });
      expect(new URL((await signIn).url()).searchParams.get("redirect")).toBe("/");
    });
  }

  test("admin pages send no admin request for anon", async ({ page }) => {
    const adminRequests: string[] = [];
    page.on("request", (request) => {
      if (request.url().includes("/api/admin/")) adminRequests.push(request.url());
    });
    await page.goto("/admin/audit");
    await expect(page.getByText("Sign in required")).toBeVisible();
    expect(adminRequests).toEqual([]);
  });

  test("a failing /auth/me shows an error, not the sign-in text", async ({ page }) => {
    let failing = true;
    await page.route("**/api/auth/me", (route) =>
      failing
        ? route.fulfill({ status: 500, json: { detail: "database unavailable" } })
        : route.fulfill({ status: 401, json: { detail: "not authenticated" } }),
    );
    await page.goto("/profile");
    // Shown once the query's own retries are used up, after about 3 s.
    await expect(page.getByText("500 database unavailable")).toBeVisible({
      timeout: 15_000,
    });
    await expect(page.getByText("Sign in required")).toHaveCount(0);

    failing = false;
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(page.getByText("Sign in required")).toBeVisible();
  });
});

test.describe("package upload", () => {
  // A channel the visitor may write to, answering every upload with `answer`.
  async function uploadTwoFiles(page: Page, answer: object) {
    await page.route("**/api/channels/demo", (route) =>
      route.fulfill({
        json: {
          id: 1,
          name: "demo",
          description: null,
          private: false,
          storage_prefix: "demo",
          mirror_url: null,
          mirror_cache_seconds: 0,
          my_role: "writer",
        },
      }),
    );
    await page.route("**/api/channels/demo/package-summaries", (route) =>
      route.fulfill({ json: [] }),
    );
    await page.route("**/api/channels/demo/packages", (route) =>
      route.fulfill({ status: 202, json: answer }),
    );
    await page.goto("/channels/demo");
    await page.locator('input[type="file"][accept=".conda,.tar.bz2"]').setInputFiles(
      ["a-1.0-0.conda", "b-1.0-0.conda"].map((name) => ({
        name,
        mimeType: "application/octet-stream",
        buffer: Buffer.from("x"),
      })),
    );
    await page.getByRole("button", { name: "Upload (2)" }).click();
  }

  test("an answer without results shows a message", async ({ page }) => {
    await uploadTwoFiles(page, { channel: "demo", results: [] });
    await expect(page.getByText(/didn't say what became of the files/)).toBeVisible();
  });

  test("a stored and a failed file are both shown", async ({ page }) => {
    await uploadTwoFiles(page, {
      channel: "demo",
      results: [
        {
          filename: "a-1.0-0.conda",
          status: "stored",
          subdir: "noarch",
          name: "a",
          version: "1.0",
        },
        { filename: "b-1.0-0.conda", status: "error", error: "not a conda archive" },
      ],
    });
    await expect(page.getByText("stored", { exact: true })).toBeVisible();
    await expect(page.getByText("not a conda archive")).toBeVisible();
  });
});
