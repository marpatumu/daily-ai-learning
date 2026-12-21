#!/usr/bin/env node
/**
 * Render print-ready HTML5 file to PDF using Playwright + local Chrome / cloud Chromium.
 * Usage: node src/rendering/render_pdf.mjs <input.html> <output.pdf> [runtime_dir]
 */
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);

function loadPlaywright() {
  const candidates = [
    process.env.PLAYWRIGHT_MODULE_PATH,
    "playwright",
    "D:/Codex/npm-global/node_modules/playwright",
    "/usr/local/lib/node_modules/playwright",
    "/usr/lib/node_modules/playwright",
  ].filter(Boolean);
  for (const mod of candidates) {
    try {
      return require(mod);
    } catch {
      // try next
    }
  }
  throw new Error("Could not resolve playwright module.");
}

function findChromeExecutable() {
  if (process.env.CHROME_EXECUTABLE_PATH && fs.existsSync(process.env.CHROME_EXECUTABLE_PATH)) {
    return process.env.CHROME_EXECUTABLE_PATH;
  }
  if (process.platform === "win32") {
    const winCandidates = [
      "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
      "C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe",
      process.env.LOCALAPPDATA
        ? path.join(process.env.LOCALAPPDATA, "Google", "Chrome", "Application", "chrome.exe")
        : null,
    ].filter(Boolean);
    for (const exe of winCandidates) {
      if (fs.existsSync(exe)) {
        return exe;
      }
    }
  }
  return undefined; // Let Playwright use its managed Chromium (e.g. GitHub Actions Ubuntu)
}

async function main() {
  const [, , htmlArg, pdfArg, runtimeArg] = process.argv;
  if (!htmlArg || !pdfArg) {
    console.error("Usage: node render_pdf.mjs <input.html> <output.pdf> [runtime_dir]");
    process.exit(1);
  }
  const htmlPath = path.resolve(htmlArg);
  const pdfPath = path.resolve(pdfArg);
  fs.mkdirSync(path.dirname(pdfPath), { recursive: true });

  const { chromium } = loadPlaywright();
  const executablePath = findChromeExecutable();
  const launchOpts = {
    headless: true,
    args: [
      "--no-sandbox",
      "--disable-gpu",
      "--disable-dev-shm-usage",
      "--font-render-hinting=none",
    ],
  };
  if (executablePath) {
    launchOpts.executablePath = executablePath;
  }
  if (runtimeArg) {
    const tmpDir = path.resolve(runtimeArg, "temp");
    fs.mkdirSync(tmpDir, { recursive: true });
    launchOpts.env = { ...process.env, TEMP: tmpDir, TMP: tmpDir, TMPDIR: tmpDir };
  }

  const browser = await chromium.launch(launchOpts);
  try {
    const page = await browser.newPage({ viewport: { width: 1240, height: 1754 } });
    await page.goto(pathToFileURL(htmlPath).href, { waitUntil: "networkidle", timeout: 60000 });
    await page.emulateMedia({ media: "print" });

    const assetInfo = await page.evaluate(async () => {
      if (document.fonts && document.fonts.ready) {
        await document.fonts.ready;
      }
      const imgs = Array.from(document.querySelectorAll("img"));
      await Promise.all(
        imgs.map((img) =>
          img.complete
            ? Promise.resolve()
            : new Promise((res) => {
                img.addEventListener("load", res, { once: true });
                img.addEventListener("error", res, { once: true });
              })
        )
      );
      const brokenImages = imgs
        .filter((img) => !img.complete || img.naturalWidth === 0)
        .map((img) => img.getAttribute("src") || "");
      const cjkFamilies = [
        "Noto Sans SC",
        "Noto Serif SC",
        "Noto Sans CJK SC",
        "Noto Serif CJK SC",
        "Microsoft YaHei",
      ];
      const availableFonts = cjkFamilies.filter((fam) => {
        try {
          return document.fonts.check(`12pt "${fam}"`, "中文测试");
        } catch {
          return false;
        }
      });
      return {
        imageCount: imgs.length,
        brokenImages,
        availableFonts,
      };
    });

    await page.pdf({
      path: pdfPath,
      format: "A4",
      printBackground: true,
      preferCSSPageSize: true,
      outline: true,
      tagged: true,
    });
    const stat = fs.statSync(pdfPath);
    console.log(
      JSON.stringify({
        ok: true,
        pdf: pdfPath,
        bytes: stat.size,
        executable: executablePath || "playwright-chromium",
        platform: process.platform,
        images: assetInfo.imageCount,
        broken_images: assetInfo.brokenImages,
        cjk_fonts: assetInfo.availableFonts,
      })
    );
  } finally {
    await browser.close();
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
