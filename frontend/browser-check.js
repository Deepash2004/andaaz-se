async (page) => {
  await page.unrouteAll();
  const button = (name) => page.getByRole("button", { name });
  const check = (ok, label) => {
    if (!ok) throw Error(label);
  };
  const text = (value) =>
    page.getByText(value, { exact: true }).first().waitFor({ timeout: 6000 });
  for (const width of [1366, 375]) {
    await page.setViewportSize({ width, height: 850 });
    await page.goto("http://127.0.0.1:5173");
    await text("Step 1 of 5");
    await page
      .locator("video")
      .evaluate(
        (v) =>
          v.readyState >= 1 ||
          new Promise((resolve) => (v.onloadedmetadata = () => resolve(true))),
      );
    await page.evaluate(() => document.fonts.ready);
    await page.screenshot({
      path: "output/playwright/" + width + ".png",
      fullPage: true,
    });
    check(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
      "overflow",
    );
    for (const [name, ms] of [
      ["Hear the cook", 100],
      ["See the action", 600],
      ["Before the action", 500],
    ]) {
      const v = page.locator("video");
      await v.evaluate(
        (el) =>
          (el.onseeking = () => (el.dataset.seek = String(el.currentTime))),
      );
      if (name === "Hear the cook") await button(name).press("Enter");
      else await button(name).click();
      await page.waitForFunction(
        (t) =>
          Math.abs(
            Number(document.querySelector("video").dataset.seek) * 1000 - t,
          ) < 100,
        ms,
        { timeout: 2500 },
      );
    }
    await button("Guided cooking").click();
    await button("Next step").press("Enter");
    await text("Step 2 of 5");
    await button("Next step").click();
    check(await button("Hear the cook").isDisabled(), "missing speech");
    await button("Exit guided mode").click();
    await button("5 Add sugar").click();
    await text("No pre-action cue available");
    await page.getByText("Source transcript excerpts").click();
    await text("0:04.2 · I added sugar");
    await button("Upload video").click();
    await page
      .getByLabel("Cooking video")
      .setInputFiles("output/playwright/sample.mp4");
    await page.getByRole("checkbox").check();
    await button("Create recipe").click();
    await page.getByText(/Cloud processing is off/).waitFor({ timeout: 10000 });
  }
  // Simulate a successful upload without contacting AWS. Use the worker's
  // generated MP4 to exercise the real media and cue routes.
  const demo = await (
    await page.request.post("http://127.0.0.1:5173/api/fixtures")
  ).json();
  const url = "http://127.0.0.1:5173" + demo.status_url;
  for (let retry = 0; retry < 50; retry++) {
    const status = await (await page.request.get(url)).json();
    if (status.status === "ready") break;
    await page.waitForTimeout(200);
  }
  const result = await (await page.request.get(url + "/recipe")).json();
  result.mode = "upload";
  result.recipe.steps.push({ ...result.recipe.steps[0] });
  await page.route("**/api/jobs", (route) =>
    route.fulfill({ status: 202, json: { status_url: "/api/jobs/mock" } }),
  );
  let count = 0;
  await page.route("**/api/jobs/mock", (route) =>
    route.fulfill({
      json: { status: ["queued", "processing", "ready"][count++] },
    }),
  );
  await page.route("**/api/jobs/mock/recipe", (route) =>
    route.fulfill({ json: result }),
  );
  await button("Upload video").click();
  await page
    .getByLabel("Cooking video")
    .setInputFiles("output/playwright/sample.mp4");
  await page.getByRole("checkbox").check();
  await button("Create recipe").click();
  await text("Queued for processing…");
  await text("Processing video…");
  await text("Uploaded video");
  await page
    .getByRole("img", { name: "Before the action" })
    .evaluate((img) => img.decode());
  await button("Hear the cook").click();
  check(
    await page.locator("video").evaluate((v) => !v.paused),
    "uploaded playback",
  );
  await button("Guided cooking").click();
  for (let step = 1; step < 6; step++) {
    await button("Next step").click();
  }
  await text("Step 6 of 6");
  await button("Synthetic demo").click();
  await text("Step 1 of 5");
  await button("Guided cooking").waitFor();
  check(await button("Previous step").isDisabled(), "reset selected step");
  await page.unrouteAll();
  await page.goto("http://127.0.0.1:5173");
  return "Desktop, mobile and simulated upload passed";
}
