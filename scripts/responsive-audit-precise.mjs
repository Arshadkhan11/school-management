#!/usr/bin/env node
/**
 * Precise layout checks — filters false positives from fixed nav / sr-only / closed details.
 */
import { chromium } from "playwright";
import fs from "fs";
import path from "path";

const BASE = "http://sunrise.localhost:8741";
const CREDS = JSON.parse(fs.readFileSync("/tmp/demo-creds.json", "utf8"));
const SECTION = "37";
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

async function login(page, username) {
  await page.goto(`${BASE}/login/`, { waitUntil: "networkidle" });
  await page.fill("#id_username", username);
  await page.fill("#id_password", CREDS[username]);
  await Promise.all([
    page.waitForURL((u) => !u.pathname.includes("/login"), { timeout: 15000 }),
    page.click('button[type="submit"]'),
  ]);
}

async function check(page) {
  return page.evaluate(() => {
    const problems = [];
    const clientW = document.documentElement.clientWidth;
    const scrollW = Math.max(
      document.documentElement.scrollWidth,
      document.body.scrollWidth
    );
    if (scrollW > clientW + 2) {
      problems.push({
        kind: "horizontal_scroll",
        detail: `${scrollW} > ${clientW}`,
      });
    }

    function isVisible(el) {
      if (!(el instanceof Element)) return false;
      const style = getComputedStyle(el);
      if (
        style.display === "none" ||
        style.visibility === "hidden" ||
        style.opacity === "0" ||
        style.pointerEvents === "none"
      )
        return false;
      // Inside closed details (except summary)
      let n = el;
      while (n) {
        if (n instanceof HTMLDetailsElement && !n.open && el !== n.querySelector("summary") && !n.querySelector("summary")?.contains(el)) {
          return false;
        }
        if (n.classList?.contains("sr-only")) return false;
        n = n.parentElement;
      }
      const r = el.getBoundingClientRect();
      if (r.width < 1 || r.height < 1) return false;
      // clipped off-screen absolute thead etc
      if (r.bottom < 0 || r.top > innerHeight + 2000) return false;
      return true;
    }

    function lum(c) {
      const m = String(c).match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?/);
      if (!m) return null;
      if (m[4] !== undefined && Number(m[4]) === 0) return null;
      const [r, g, b] = m.slice(1, 4).map((n) => {
        const v = Number(n) / 255;
        return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
      });
      return 0.2126 * r + 0.7152 * g + 0.0722 * b;
    }
    function contrast(fg, bg) {
      if (fg == null || bg == null) return 99;
      const L = Math.max(fg, bg);
      const D = Math.min(fg, bg);
      return (L + 0.05) / (D + 0.05);
    }
    function bgOf(el) {
      let n = el;
      while (n) {
        const bg = getComputedStyle(n).backgroundColor;
        const L = lum(bg);
        if (L != null && !String(bg).includes("0, 0, 0, 0") && bg !== "transparent")
          return bg;
        n = n.parentElement;
      }
      return "rgb(255,255,255)";
    }

    // Overflowing visible content (ignore fixed bottom-nav / sidebar)
    document.querySelectorAll("main *, .content *, .auth-card *").forEach((el) => {
      if (!isVisible(el)) return;
      if (el.closest(".bottom-nav, .sidebar, .sr-only")) return;
      const r = el.getBoundingClientRect();
      if (r.right > clientW + 4) {
        const tag = el.tagName.toLowerCase();
        const cls = (el.className || "").toString().slice(0, 40);
        problems.push({
          kind: "overflow_elements",
          detail: `${tag}.${cls} right=${Math.round(r.right)} vw=${clientW}`,
        });
      }
    });

    // Dedup overflow
    const seen = new Set();
    for (let i = problems.length - 1; i >= 0; i--) {
      if (problems[i].kind !== "overflow_elements") continue;
      if (seen.has(problems[i].detail)) problems.splice(i, 1);
      else seen.add(problems[i].detail);
    }
    // Cap overflow noise
    let overflowCount = 0;
    for (let i = problems.length - 1; i >= 0; i--) {
      if (problems[i].kind === "overflow_elements") {
        overflowCount++;
        if (overflowCount > 5) problems.splice(i, 1);
      }
    }

    const interactives = [
      ...document.querySelectorAll(
        'a, button, input:not([type="hidden"]), select, textarea, summary, [role="button"]'
      ),
    ].filter(isVisible);

    const small = [];
    for (const el of interactives) {
      if (el.classList.contains("skip-link") && el.offsetParent === null) {
        // off-screen until focused — still check size when focused separately
      }
      const r = el.getBoundingClientRect();
      // Ignore native radio/checkbox visual (parent label is the target)
      if (el.matches('input[type="radio"], input[type="checkbox"]')) continue;
      // Ignore elements fully under closed panels
      if (r.width < 44 || r.height < 44) {
        small.push(
          `${el.tagName.toLowerCase()}.${(el.className || "").toString().slice(0, 35)} ${Math.round(r.width)}x${Math.round(r.height)} "${(el.textContent || "").trim().slice(0, 24)}"`
        );
      }
    }
    if (small.length) {
      problems.push({
        kind: "small_tap_target",
        detail: [...new Set(small)].slice(0, 12).join("; "),
      });
    }

    // Button crowding: .btn siblings with gap < 8
    document.querySelectorAll(".btn, .mark-choices label, .child-tab").forEach((el) => {
      if (!isVisible(el)) return;
      const parent = el.parentElement;
      if (!parent) return;
      const siblings = [...parent.children].filter(
        (c) => c.matches(".btn, label, .child-tab") && isVisible(c)
      );
      for (let i = 0; i < siblings.length - 1; i++) {
        const a = siblings[i].getBoundingClientRect();
        const b = siblings[i + 1].getBoundingClientRect();
        const sameRow = Math.abs(a.top - b.top) < 12;
        const sameCol = Math.abs(a.left - b.left) < 12;
        let gap;
        if (sameRow) gap = b.left - a.right;
        else if (sameCol) gap = b.top - a.bottom;
        else continue;
        if (gap >= 0 && gap < 8) {
          problems.push({
            kind: "buttons_too_close",
            detail: `gap ${Math.round(gap)}px between "${siblings[i].textContent.trim().slice(0, 20)}" and "${siblings[i + 1].textContent.trim().slice(0, 20)}"`,
          });
        }
      }
    });

    // Tables: at mobile (<768) should be card layout; at >=768 wrap should scroll if wide
    document.querySelectorAll("table.data-table").forEach((table) => {
      const wrap = table.closest(".data-table-wrap");
      const tr = table.getBoundingClientRect();
      if (clientW < 768) {
        // card layout — table display:block, shouldn't cause page scroll
        if (tr.width > clientW + 8) {
          problems.push({
            kind: "table_breaks_mobile",
            detail: `table ${Math.round(tr.width)}px at mobile ${clientW}`,
          });
        }
      } else if (wrap) {
        const wr = wrap.getBoundingClientRect();
        if (table.scrollWidth > wrap.clientWidth + 2) {
          const canScroll = wrap.scrollWidth > wrap.clientWidth;
          const style = getComputedStyle(wrap);
          const overflowOk =
            style.overflowX === "auto" ||
            style.overflowX === "scroll" ||
            style.overflow === "auto" ||
            style.overflow === "scroll";
          if (!canScroll || !overflowOk) {
            problems.push({
              kind: "table_breaks_mobile",
              detail: `wide table without horizontal scroll (table ${table.scrollWidth} wrap ${wrap.clientWidth})`,
            });
          } else {
            problems.push({
              kind: "table_scrolls",
              detail: `table ${table.scrollWidth}px in wrap ${wrap.clientWidth}px (scroll ok)`,
              severity: "info",
            });
          }
          // Columns clipped without user knowing — still a UX issue at tablet
          if (wr.right > clientW - 8 && table.scrollWidth > wrap.clientWidth) {
            problems.push({
              kind: "table_clipped_tablet",
              detail: `attendance/list table needs horizontal scroll at ${clientW}px`,
            });
          }
        }
      }
    });

    // Form zoom
    document.querySelectorAll("input, select, textarea").forEach((el) => {
      if (!isVisible(el)) return;
      const fs = parseFloat(getComputedStyle(el).fontSize);
      if (fs < 16) {
        problems.push({
          kind: "form_zoom_risk",
          detail: `${el.id || el.name} ${fs}px`,
        });
      }
    });

    // Contrast on primary text
    const low = [];
    document
      .querySelectorAll(
        "h1, h2, .greeting, .lede, .btn-primary, .btn-secondary, .field-label, .empty-title, .chip, .today, .stat-subtitle, .summary-card dt, .auth-card .lede"
      )
      .forEach((el) => {
        if (!isVisible(el)) return;
        const style = getComputedStyle(el);
        const ratio = contrast(lum(style.color), lum(bgOf(el)));
        if (ratio < 4.5) {
          low.push(
            `${el.tagName}.${(el.className || "").toString().slice(0, 28)} ${style.color} on ${bgOf(el)} = ${ratio.toFixed(2)}`
          );
        }
      });
    if (low.length) {
      problems.push({
        kind: "low_contrast",
        detail: [...new Set(low)].slice(0, 8).join("; "),
      });
    }

    // Text cut off
    document.querySelectorAll("h1, .page-title, .greeting, .cell-strong, .brand-mark").forEach((el) => {
      if (!isVisible(el)) return;
      if (el.scrollWidth > el.clientWidth + 3) {
        problems.push({
          kind: "text_cut_off",
          detail: `${el.tagName}.${(el.className || "").toString().slice(0, 30)}`,
        });
      }
    });

    // Content under bottom nav (mobile): last interactive in content
    const bottomNav = document.querySelector(".bottom-nav");
    if (bottomNav && getComputedStyle(bottomNav).display !== "none") {
      const navTop = bottomNav.getBoundingClientRect().top;
      const content = document.querySelector(".content");
      if (content) {
        const padBottom = parseFloat(getComputedStyle(content).paddingBottom) || 0;
        // Check if document scroll height leaves content under nav without enough padding
        const last = [...content.querySelectorAll("a, button, .btn, label")].filter(isVisible).pop();
        if (last) {
          // scroll last into view conceptually — check layout padding
          const contentBottom = content.getBoundingClientRect().bottom;
          // Use scrollHeight approach
          const scrollBottom =
            content.offsetTop + content.offsetHeight;
          const layoutBottom = document.documentElement.scrollHeight;
          // padding should be >= nav height roughly
          const navH = bottomNav.getBoundingClientRect().height;
          if (padBottom + 1 < navH) {
            problems.push({
              kind: "content_under_bottom_nav",
              detail: `content padding-bottom ${padBottom}px < nav ${Math.round(navH)}px`,
            });
          }
        }
      }
    }

    return problems;
  });
}

async function focusCheck(browser) {
  const notes = [];
  const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
  const page = await context.newPage();
  await page.goto(`${BASE}/login/`, { waitUntil: "networkidle" });

  const sequence = [];
  for (let i = 0; i < 6; i++) {
    await page.keyboard.press("Tab");
    const info = await page.evaluate(() => {
      const el = document.activeElement;
      const s = getComputedStyle(el);
      const outlineVisible =
        s.outlineStyle !== "none" && parseFloat(s.outlineWidth) > 0;
      const ring = s.boxShadow !== "none";
      return {
        tag: el.tagName,
        id: el.id,
        className: (el.className || "").toString().slice(0, 40),
        text: (el.textContent || "").trim().slice(0, 30),
        outlineVisible,
        ring,
        outline: `${s.outlineStyle} ${s.outlineWidth} ${s.outlineColor}`,
      };
    });
    sequence.push(info);
  }
  notes.push({ screen: "login", tabs: sequence });
  const anyInvisible = sequence.filter(
    (s) =>
      ["INPUT", "BUTTON", "A", "SELECT", "TEXTAREA", "SUMMARY"].includes(s.tag) &&
      !s.outlineVisible &&
      !s.ring
  );
  if (anyInvisible.length) {
    notes.push({ problem: "login_focus_missing", items: anyInvisible });
  }

  await login(page, "T184220");
  await page.goto(`${BASE}/attendance/${SECTION}/`, { waitUntil: "networkidle" });
  const reg = [];
  for (let i = 0; i < 10; i++) {
    await page.keyboard.press("Tab");
    const info = await page.evaluate(() => {
      const el = document.activeElement;
      const s = getComputedStyle(el);
      return {
        tag: el.tagName,
        id: el.id,
        className: (el.className || "").toString().slice(0, 40),
        text: (el.textContent || "").trim().slice(0, 40),
        outlineVisible: s.outlineStyle !== "none" && parseFloat(s.outlineWidth) > 0,
        ring: s.boxShadow !== "none",
      };
    });
    reg.push(info);
  }
  notes.push({ screen: "register", tabs: reg });
  const bad = reg.filter(
    (s) =>
      ["INPUT", "BUTTON", "A", "SELECT", "TEXTAREA", "SUMMARY", "LABEL"].includes(s.tag) &&
      !s.outlineVisible &&
      !s.ring
  );
  if (bad.length) notes.push({ problem: "register_focus_missing", items: bad });

  await context.close();
  return notes;
}

async function main() {
  const browser = await chromium.launch({ headless: true });
  const findings = [];

  // login
  {
    const ctx = await browser.newContext();
    const page = await ctx.newPage();
    for (const w of WIDTHS) {
      await page.setViewportSize({ width: w, height: 844 });
      await page.goto(`${BASE}/login/`, { waitUntil: "networkidle" });
      for (const p of await check(page)) {
        findings.push({ screen: "login", width: w, ...p });
      }
    }
    await ctx.close();
  }

  for (const [role, cfg] of Object.entries(ROLES)) {
    for (const w of WIDTHS) {
      const ctx = await browser.newContext({
        viewport: { width: w, height: w < 768 ? 800 : 900 },
      });
      const page = await ctx.newPage();
      await login(page, cfg.user);
      for (const [name, url] of cfg.screens) {
        await page.goto(`${BASE}${url}`, { waitUntil: "networkidle", timeout: 60000 });
        for (const p of await check(page)) {
          findings.push({ screen: `${role}-${name}`, width: w, ...p });
        }
      }
      await ctx.close();
    }
  }

  const focus = await focusCheck(browser);
  await browser.close();

  const out = { findings, focus };
  fs.writeFileSync(
    path.resolve("docs/screenshots/audit-precise.json"),
    JSON.stringify(out, null, 2)
  );

  const byKind = {};
  for (const f of findings) byKind[f.kind] = (byKind[f.kind] || 0) + 1;
  console.log("by kind", byKind);
  console.log("total", findings.length);
  // show unique screen|width|kind
  const rows = [];
  const seen = new Set();
  for (const f of findings) {
    const k = `${f.screen}|${f.width}|${f.kind}`;
    if (seen.has(k)) continue;
    seen.add(k);
    rows.push({ screen: f.screen, width: f.width, kind: f.kind, detail: (f.detail || "").slice(0, 100) });
  }
  console.log(JSON.stringify(rows, null, 2));
  console.log("FOCUS", JSON.stringify(focus, null, 2));
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
