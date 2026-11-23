#!/usr/bin/env node
/**
 * Responsive audit: screenshots + layout checks for each school role.
 * Credentials from /tmp/demo-creds.json (not committed).
 */
import { chromium, devices } from "playwright";
import fs from "fs";
import path from "path";

const BASE = "http://sunrise.localhost:8741";
const OUT = path.resolve("docs/screenshots");
const CREDS = JSON.parse(fs.readFileSync("/tmp/demo-creds.json", "utf8"));
const SECTION = process.env.SECTION_ID || "37";
const WIDTHS = [360, 390, 768, 1024, 1440];

const ROLES = {
  admin: {
    user: "A184220",
    screens: [
      ["home", "/"],
      ["users", "/users/"],
      ["students", "/students/"],
      ["parents", "/parents/"],
      ["teachers", "/teachers/"],
      ["sections", "/sections/"],
      ["attendance", "/attendance/"],
      ["results", "/results/"],
      ["timetable", "/timetable/"],
      ["substitutions", "/substitutions/"],
      ["reports", "/reports/"],
      ["settings", "/settings/"],
      ["student_form", "/students/new/"],
    ],
  },
  teacher: {
    user: "T184220",
    screens: [
      ["home", "/"],
      ["my_classes", "/my-classes/"],
      ["attendance", "/attendance/"],
      ["register", `/attendance/${SECTION}/`],
      ["timetable", "/timetable/"],
      ["substitutions", "/substitutions/"],
      ["settings", "/settings/"],
    ],
  },
  coordinator: {
    user: "C552001",
    screens: [
      ["home", "/"],
      ["attendance", "/attendance/"],
      ["corrections", "/attendance/corrections/"],
      ["settings", "/settings/"],
    ],
  },
  management: {
    user: "M441908",
    screens: [
      ["home", "/"],
      ["attendance", "/attendance/"],
      ["settings", "/settings/"],
    ],
  },
  parent: {
    user: "P184220",
    screens: [
      ["home", "/"],
      ["attendance", "/attendance/"],
      ["results", "/results/"],
      ["timetable", "/timetable/"],
      ["settings", "/settings/"],
    ],
  },
};

fs.mkdirSync(OUT, { recursive: true });

async function login(page, username) {
  const password = CREDS[username];
  if (!password) throw new Error(`No password for ${username}`);
  await page.goto(`${BASE}/login/`, { waitUntil: "networkidle" });
  await page.fill("#id_username", username);
  await page.fill("#id_password", password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);
  if (page.url().includes("/login")) {
    throw new Error(`Login failed for ${username}`);
  }
}

async function auditPage(page, width) {
  return page.evaluate((minTap) => {
    const problems = [];
    const doc = document.documentElement;
    const body = document.body;
    const scrollW = Math.max(doc.scrollWidth, body.scrollWidth);
    const clientW = doc.clientWidth;
    if (scrollW > clientW + 1) {
      problems.push({
        kind: "horizontal_scroll",
        detail: `scrollWidth ${scrollW} > clientWidth ${clientW}`,
      });
    }

    const overflowers = [];
    document.querySelectorAll("body *").forEach((el) => {
      if (!(el instanceof HTMLElement)) return;
      const style = getComputedStyle(el);
      if (style.display === "none" || style.visibility === "hidden") return;
      const r = el.getBoundingClientRect();
      if (r.width < 1 || r.height < 1) return;
      if (r.right > clientW + 2 || r.left < -2) {
        const tag = el.tagName.toLowerCase();
        const cls = (el.className || "").toString().slice(0, 60);
        overflowers.push(`${tag}.${cls} right=${Math.round(r.right)}`);
      }
    });
    if (overflowers.length) {
      problems.push({
        kind: "overflow_elements",
        detail: [...new Set(overflowers)].slice(0, 8).join("; "),
      });
    }

    // Overlap: interactive elements stacked
    const interactives = [
      ...document.querySelectorAll(
        'a, button, input, select, textarea, [role="button"], .btn, .bottom-link'
      ),
    ].filter((el) => {
      const r = el.getBoundingClientRect();
      const style = getComputedStyle(el);
      return (
        r.width > 0 &&
        r.height > 0 &&
        style.visibility !== "hidden" &&
        style.display !== "none"
      );
    });

    const smallTaps = [];
    const closePairs = [];
    for (let i = 0; i < interactives.length; i++) {
      const a = interactives[i];
      const ra = a.getBoundingClientRect();
      if (ra.width < minTap || ra.height < minTap) {
        // Ignore pure text links in running copy that are inline
        const tag = a.tagName.toLowerCase();
        if (!(tag === "a" && a.classList.contains("text-link") && ra.height >= 18)) {
          smallTaps.push(
            `${tag}.${(a.className || "").toString().slice(0, 40)} ${Math.round(ra.width)}x${Math.round(ra.height)}`
          );
        }
      }
      for (let j = i + 1; j < interactives.length; j++) {
        const b = interactives[j];
        const rb = b.getBoundingClientRect();
        const dx = Math.max(0, Math.max(ra.left, rb.left) - Math.min(ra.right, rb.right));
        const dy = Math.max(0, Math.max(ra.top, rb.top) - Math.min(ra.bottom, rb.bottom));
        // overlapping or gap < 8px while both are buttons
        const gap = Math.hypot(dx || 0, dy || 0);
        const overlapping =
          !(ra.right <= rb.left || rb.right <= ra.left || ra.bottom <= rb.top || rb.bottom <= ra.top);
        if (overlapping && a !== b) {
          const area =
            Math.max(0, Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left)) *
            Math.max(0, Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top));
          if (area > 40) {
            problems.push({
              kind: "overlap",
              detail: `${a.tagName} overlaps ${b.tagName} (${Math.round(area)}px²)`,
            });
          }
        } else if (
          gap > 0 &&
          gap < 8 &&
          (a.classList.contains("btn") || b.classList.contains("btn"))
        ) {
          closePairs.push(`${Math.round(gap)}px between buttons`);
        }
      }
    }
    if (smallTaps.length) {
      problems.push({
        kind: "small_tap_target",
        detail: [...new Set(smallTaps)].slice(0, 10).join("; "),
      });
    }
    if (closePairs.length) {
      problems.push({
        kind: "buttons_too_close",
        detail: [...new Set(closePairs)].slice(0, 5).join("; "),
      });
    }

    const tables = document.querySelectorAll("table.data-table, .data-table");
    tables.forEach((table) => {
      const wrap = table.closest(".data-table-wrap");
      const tr = table.getBoundingClientRect();
      if (tr.width > clientW + 2) {
        const wrapScroll = wrap && wrap.scrollWidth > wrap.clientWidth + 1;
        problems.push({
          kind: "table_breaks_mobile",
          detail: wrapScroll
            ? "table wider than viewport but wrap scrolls"
            : `table width ${Math.round(tr.width)} without usable scroll wrap`,
          severity: wrapScroll ? "info" : "fail",
        });
      }
    });

    // Form inputs with font-size < 16px (iOS zoom)
    document.querySelectorAll("input, select, textarea").forEach((el) => {
      const fs = parseFloat(getComputedStyle(el).fontSize);
      if (fs && fs < 16) {
        problems.push({
          kind: "form_zoom_risk",
          detail: `${el.tagName}#${el.id || el.name} font-size ${fs}px`,
        });
      }
    });

    // Low contrast: check key text colors vs backgrounds (simple luminance)
    function lum(c) {
      const m = c.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/);
      if (!m) return null;
      const [r, g, b] = m.slice(1).map((n) => {
        const v = Number(n) / 255;
        return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
      });
      return 0.2126 * r + 0.7152 * g + 0.0722 * b;
    }
    function contrast(a, b) {
      if (a == null || b == null) return 99;
      const lighter = Math.max(a, b);
      const darker = Math.min(a, b);
      return (lighter + 0.05) / (darker + 0.05);
    }
    const lowContrast = [];
    document
      .querySelectorAll("h1, h2, p.lede, .btn, .chip, .field-label, .empty-title, .page-title")
      .forEach((el) => {
        const style = getComputedStyle(el);
        let bg = style.backgroundColor;
        let node = el;
        while (node && (bg === "rgba(0, 0, 0, 0)" || bg === "transparent")) {
          node = node.parentElement;
          if (!node) break;
          bg = getComputedStyle(node).backgroundColor;
        }
        const ratio = contrast(lum(style.color), lum(bg));
        if (ratio < 4.5) {
          lowContrast.push(
            `${el.tagName}.${(el.className || "").toString().slice(0, 30)} ratio=${ratio.toFixed(2)}`
          );
        }
      });
    if (lowContrast.length) {
      problems.push({
        kind: "low_contrast",
        detail: [...new Set(lowContrast)].slice(0, 8).join("; "),
      });
    }

    // Text cut off via ellipsis overflow on titles
    document.querySelectorAll("h1, .page-title, .greeting, .cell-strong").forEach((el) => {
      if (el.scrollWidth > el.clientWidth + 2) {
        problems.push({
          kind: "text_cut_off",
          detail: `${el.tagName} text overflows box`,
        });
      }
    });

    return problems;
  }, 44);
}

async function focusAudit(page) {
  const notes = [];
  await page.goto(`${BASE}/login/`, { waitUntil: "networkidle" });
  await page.keyboard.press("Tab");
  let focused = await page.evaluate(() => {
    const el = document.activeElement;
    const style = getComputedStyle(el);
    return {
      tag: el?.tagName,
      id: el?.id,
      outline: style.outlineStyle + " " + style.outlineWidth + " " + style.outlineColor,
      boxShadow: style.boxShadow,
    };
  });
  notes.push({ step: "login first tab", focused });
  const hasVisibleFocus =
    (focused.outline && !focused.outline.includes("none") && !focused.outline.startsWith("none ")) ||
    (focused.boxShadow && focused.boxShadow !== "none");
  if (!hasVisibleFocus) {
    notes.push({ problem: "login_focus_not_visible", focused });
  }
  return notes;
}

async function networkAudit(browser) {
  const results = [];
  for (const [name, url, user] of [
    ["teacher_register", `/attendance/${SECTION}/`, "T184220"],
    ["parent_home", `/`, "P184220"],
  ]) {
    const context = await browser.newContext({
      viewport: { width: 390, height: 844 },
      // Slow 3G approximation (Playwright CDP)
    });
    const page = await context.newPage();
    const client = await context.newCDPSession(page);
    await client.send("Network.emulateNetworkConditions", {
      offline: false,
      downloadThroughput: (500 * 1024) / 8,
      uploadThroughput: (500 * 1024) / 8,
      latency: 400,
    });
    await login(page, user);
    const started = Date.now();
    let bytes = 0;
    page.on("response", async (res) => {
      try {
        const buf = await res.body();
        bytes += buf.length;
      } catch {
        /* ignore */
      }
    });
    await page.goto(`${BASE}${url}`, { waitUntil: "networkidle", timeout: 120000 });
    const ms = Date.now() - started;
    results.push({
      screen: name,
      url,
      load_ms: ms,
      weight_kb: Math.round(bytes / 1024),
    });
    await context.close();
  }
  return results;
}

async function main() {
  const browser = await chromium.launch({ headless: true });
  const report = { findings: [], network: [], focus: [], screenshots: [] };

  // Login screen screenshots (no auth)
  {
    const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
    const page = await context.newPage();
    for (const w of WIDTHS) {
      await page.setViewportSize({ width: w, height: 844 });
      await page.goto(`${BASE}/login/`, { waitUntil: "networkidle" });
      const file = `login-${w}.png`;
      await page.screenshot({ path: path.join(OUT, file), fullPage: true });
      report.screenshots.push(file);
      const problems = await auditPage(page, w);
      for (const p of problems) {
        report.findings.push({ screen: "login", width: w, ...p });
      }
    }
    report.focus = await focusAudit(page);
    // Register focus (after teacher login)
    await context.close();
  }

  for (const [role, cfg] of Object.entries(ROLES)) {
    for (const w of WIDTHS) {
      const context = await browser.newContext({
        viewport: { width: w, height: w < 768 ? 800 : 900 },
      });
      const page = await context.newPage();
      await login(page, cfg.user);
      for (const [name, url] of cfg.screens) {
        const screenId = `${role}-${name}`;
        try {
          await page.goto(`${BASE}${url}`, { waitUntil: "networkidle", timeout: 60000 });
        } catch (err) {
          report.findings.push({
            screen: screenId,
            width: w,
            kind: "navigation_error",
            detail: String(err).slice(0, 200),
          });
          continue;
        }
        // Keyboard focus check on teacher register at 390
        if (role === "teacher" && name === "register" && w === 390) {
          await page.keyboard.press("Tab");
          await page.keyboard.press("Tab");
          const focused = await page.evaluate(() => {
            const el = document.activeElement;
            const style = getComputedStyle(el);
            return {
              tag: el?.tagName,
              id: el?.id,
              className: (el?.className || "").toString().slice(0, 60),
              outline: style.outlineStyle + " " + style.outlineWidth,
              boxShadow: style.boxShadow,
            };
          });
          report.focus.push({ step: "register tab", focused });
          const visible =
            (focused.outline && !focused.outline.startsWith("none")) ||
            (focused.boxShadow && focused.boxShadow !== "none");
          if (!visible) {
            report.findings.push({
              screen: screenId,
              width: w,
              kind: "focus_not_visible",
              detail: JSON.stringify(focused),
            });
          }
        }
        const file = `${screenId}-${w}.png`;
        await page.screenshot({ path: path.join(OUT, file), fullPage: true });
        report.screenshots.push(file);
        const problems = await auditPage(page, w);
        for (const p of problems) {
          report.findings.push({ screen: screenId, width: w, ...p });
        }
      }
      await context.close();
    }
  }

  report.network = await networkAudit(browser);
  await browser.close();

  const outPath = path.join(OUT, "audit-report.json");
  fs.writeFileSync(outPath, JSON.stringify(report, null, 2));
  console.log(`Wrote ${report.screenshots.length} screenshots and ${outPath}`);
  console.log(`Findings: ${report.findings.length}`);
  console.log(JSON.stringify(report.network, null, 2));
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
