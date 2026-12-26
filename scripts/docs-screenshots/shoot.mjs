// Takes the console pictures in docs/ from a gateway on made-up data (seed_and_serve.py).
//
//   pnpm build
//   node scripts/docs-screenshots/shoot.mjs [name...]
//   uv run --with pillow python scripts/docs-screenshots/finish.py
//
// Needs Playwright with a Chromium: installed globally, or PLAYWRIGHT=<path of its index.js>. It is
// not a dependency of this repository.
import { spawn } from "node:child_process";
import { mkdirSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, resolve } from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";

const { chromium } = createRequire(import.meta.url)(process.env.PLAYWRIGHT ?? "playwright");
const here = dirname(fileURLToPath(import.meta.url));
const OUT = process.env.SHOTS_OUT ?? "/var/tmp/pystino-shots";
const only = process.argv.slice(2);
mkdirSync(OUT, { recursive: true });

// name -> [page under /console, a text that is there once its data has loaded, dark?]
const SHOTS = {
  screenshot: ["/", "Everyone, each month"],
  "screenshot-dark": ["/", "Everyone, each month", true],
  "usage-reports": ["/admin/reports", "Usage over time"],
  "requests-log": ["/admin/requests", "ada@example.org"],
  quotas: ["/admin/quotas", "Engineering monthly budget"],
  models: ["/admin/models", "Mistral Large"],
  providers: ["/admin/providers", "own-gpu"],
  routing: ["/admin/routing", "Our own server first"],
  privacy: ["/admin/privacy", "Hosted models"],
};

const server = spawn("uv", ["run", "python", resolve(here, "seed_and_serve.py")], {
  cwd: resolve(here, "../.."),
  stdio: ["ignore", "pipe", "inherit"],
  detached: true,
});
const stop = () => {
  try {
    process.kill(-server.pid);
  } catch {
    // It has ended already.
  }
};
process.on("exit", stop);

try {
  const ready = await new Promise((ok, fail) => {
    server.once("exit", (code) => fail(new Error(`the gateway ended (${code})`)));
    createInterface({ input: server.stdout }).on("line", (line) => {
      if (line.startsWith('{"url"')) ok(JSON.parse(line));
    });
  });
  for (let i = 0; ; i++) {
    if (await fetch(`${ready.url}/healthz`).then((r) => r.ok, () => false)) break;
    if (i > 100) throw new Error("the gateway does not answer");
    await new Promise((r) => setTimeout(r, 200));
  }

  const browser = await chromium.launch();
  for (const [name, [path, text, dark]] of Object.entries(SHOTS)) {
    if (only.length && !only.includes(name)) continue;
    const context = await browser.newContext({
      viewport: { width: 1280, height: 800 },
      deviceScaleFactor: 1.25,
      colorScheme: dark ? "dark" : "light",
      locale: "en-GB",
      timezoneId: "Europe/Rome",
    });
    await context.addCookies([{ ...ready.cookie, url: ready.url }]);
    const page = await context.newPage();
    await page.goto(`${ready.url}/console${path}`);
    await page.getByText(text).filter({ visible: true }).first().waitFor({ timeout: 20_000 });
    await page.waitForTimeout(800);
    await page.screenshot({ path: `${OUT}/${name}.png` });
    await context.close();
    console.log(name);
  }
  await browser.close();
} finally {
  stop();
}
