# Responsive and device audit

Screenshots: full-page captures per role and width in this folder (`{role}-{screen}-{width}.png`, plus `login-{width}.png`).

Generated with `scripts/responsive-audit.mjs` (Playwright) against `http://sunrise.localhost:8741`.

## Slow 3G (CDP: 400ms RTT, 500kbps)

| Screen | Load time | Page weight |
| --- | --- | --- |
| Teacher register (`/attendance/37/`) | ~1.2 s | ~86 KB |
| Parent home (`/`) | ~1.1 s | ~81 KB |

## Keyboard and focus

| Screen | Result |
| --- | --- |
| Login | Tab moves through fields and Sign in; `:focus-visible` outline (`2px solid #0a233f`) is visible |
| Teacher register | Tab reaches skip link, user menu, actions, mark radios, Save draft; focus outline visible |

## Findings table

| Screen | Width | Problem | Fixed? |
| --- | --- | --- | --- |
| login (all) | 360–1440 | Skip link tap height 43px (&lt; 44px) | Yes — `min-height: 44px` |
| admin-users / students / parents / teachers / sections / attendance | 360, 390 | Visually hidden `thead` still measured past viewport | Yes — off-screen clip for stacked tables |
| admin-users / parents / teachers / attendance | 768 | Table columns clipped in narrow content beside sidebar | Yes — stacked card tables through 1023px |
| admin-teachers / attendance | 1024 | Table slightly wider than wrap (horizontal scroll only) | Yes — cards through 1023px; 1024+ table fits or scrolls in wrap |
| coordinator-attendance | 360, 390, 768 | Same table overflow / clip as admin | Yes |
| management-home / attendance | 360, 390, 768 | Same table overflow / clip as admin | Yes |
| teacher-register | 360, 390 | Mark choice / toolbar buttons ~8px gaps (tight) | Yes — gap raised to 0.75rem |
| admin / teacher list cards | 360, 390 | Long email values could crowd cell edges | Yes — `overflow-wrap: anywhere` on table cells |
| All authenticated (mobile) | 360, 390 | Bottom nav drawn mid full-page PNG | No — Playwright `position: fixed` full-page artifact; live layout uses content padding |
| Topbar school name | 768 | “Sunrise Public…” ellipsis | No — intentional truncation to protect topbar layout |
| login / register | 390 | Focus not visible | N/A — already visible; no change |
| teacher-register / parent-home | 390 | Slow 3G too heavy | N/A — ~1.2s / ~86KB and ~1.1s / ~81KB under slow 3G |
| All main screens | all | Horizontal page scroll | None found |
| All main screens | all | Form inputs &lt; 16px (iOS zoom) | None found |
| All main screens | all | Key text contrast &lt; 4.5:1 | None found |
| All main screens | all | Interactive targets &lt; 44px (excl. skip link above) | None found after fix |

## Could not fix

1. Topbar school name ellipsis at ~768px — deliberate `text-overflow` so the user menu stays usable.
2. Fixed bottom nav repeating mid full-page screenshots — capture artifact, not a runtime overlap once content padding is applied.
