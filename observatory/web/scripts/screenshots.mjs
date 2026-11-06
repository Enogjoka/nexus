// Screenshot the running observatory at 1440px and 390px for design review.
//
//   OBSERVATORY_URL=http://127.0.0.1:8787 OBSERVATORY_TOKEN=... \
//     node scripts/screenshots.mjs <label>
//
// Writes to ~/nexus_evidence/ui/ (outside the repo, never committed). The
// token is placed in the page's localStorage the way the app stores it and is
// never printed. Uses Playwright's Chromium (a devDependency of this project).
import { mkdirSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

import { chromium } from "playwright";

const url = process.env.OBSERVATORY_URL ?? "http://127.0.0.1:8787";
const token = process.env.OBSERVATORY_TOKEN;
const label = process.argv[2] ?? "shot";
if (!token) {
  console.error("OBSERVATORY_TOKEN is not set");
  process.exit(2);
}
const out = join(homedir(), "nexus_evidence", "ui");
mkdirSync(out, { recursive: true });

const SCREENS = [
  { path: "/", name: "command" },
  { path: "/agents", name: "agents" },
  { path: "/activity", name: "activity" },
  { path: "/trades", name: "trades" },
];
const VIEWPORTS = [
  { width: 1440, height: 900, scale: 1 },
  { width: 390, height: 844, scale: 2 },
];

// Page-sourced text can carry a credential: Chromium logs a failed WebSocket as
// "WebSocket connection to '...?ticket=...' failed". Redact before keeping it.
const redact = (text) => String(text).split(token).join("[token]").replace(/(token|ticket)=[^&'"\s]*/g, "$1=[redacted]");

const browser = await chromium.launch();
const written = [];
const problems = [];
try {
  for (const vp of VIEWPORTS) {
    const context = await browser.newContext({
      viewport: { width: vp.width, height: vp.height },
      deviceScaleFactor: vp.scale,
      colorScheme: "dark",
    });
    await context.addInitScript((t) => window.localStorage.setItem("nexus.observatory.token", t), token);
    const page = await context.newPage();
    page.on("pageerror", (err) => problems.push(`${vp.width}px page error: ${redact(err.message)}`));
    page.on("console", (msg) => {
      if (msg.type() === "error") problems.push(`${vp.width}px console error: ${redact(msg.text()).slice(0, 200)}`);
    });
    for (const screen of SCREENS) {
      await page.goto(`${url}${screen.path}`, { waitUntil: "domcontentloaded" });
      await page.waitForLoadState("networkidle").catch(() => {});
      await page.waitForTimeout(3500); // polls, the event catch-up, fonts, the chart
      const file = join(out, `${label}-${screen.name}-${vp.width}.png`);
      // A full-page capture paints the fixed tab bar mid-page over content, so
      // it is hidden for the long shot and captured once on its own below.
      const hideBar = vp.width < 768 ? await page.addStyleTag({ content: 'nav[aria-label="Screens"].bottom-0 { display: none !important; }' }) : null;
      await page.screenshot({ path: file, fullPage: true });
      written.push(file);
      await hideBar?.evaluate((el) => el.remove());
      if (vp.width < 768 && screen.name === "command") {
        const viewportFile = join(out, `${label}-command-${vp.width}-viewport.png`);
        await page.screenshot({ path: viewportFile });
        written.push(viewportFile);
      }
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      if (overflow > 1) problems.push(`${screen.name} at ${vp.width}px scrolls sideways by ${overflow}px`);
    }
    if (vp.width === 1440) {
      // The agent sheet, opened from the first card.
      await page.goto(`${url}/agents`, { waitUntil: "domcontentloaded" });
      await page.waitForTimeout(3500);
      const firstCard = page.locator("button[aria-pressed]").first();
      if (await firstCard.count()) {
        await firstCard.click();
        await page.waitForTimeout(1500);
        const file = join(out, `${label}-agents-sheet-${vp.width}.png`);
        await page.screenshot({ path: file });
        written.push(file);
      }
    }
    await context.close();
  }
} finally {
  await browser.close();
}
for (const file of written) console.log(file);
for (const problem of problems) console.log(`PROBLEM ${problem}`);
