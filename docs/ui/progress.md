# UI Redesign Progress

## Phase 0 — COMPLETE
All 6 bugs fixed, 7 regression tests written, 3278 tests pass.

## Phase 1 — Foundation — COMPLETE
- [x] CSS tokens (accent, radius, semantic colors)
- [x] Tailwind config: brand colors, zinc ramp, font family
- [x] Font: Plus Jakarta Sans → Anek Bangla
- [x] Merge btn-primary + btn-brand
- [x] Remove blobs, glass backdrop-filter, gradient tiles
- [x] SweetAlert2 + CV viewer styling
- [x] Semantic tokens (--bg, --surface, --sunken, --line, --ink, --good, --warn, --bad)
- [x] tabular-nums on body
- [x] Shadow removal (panels/cards/buttons)
- [x] Footer hidden for authenticated users
- [x] Copy changes (sentence case, sign-in text)

## Phase 2 — Job page — COMPLETE
- [x] Compact header, flattened stat cards
- [x] Sentence-case table headers, compact rows
- [x] Removed avatars, email/phone icons, medal colors
- [x] Unseen indicator, simplified score display
- [x] btn-secondary adoption, page-card adoption

## Phase 3 — Candidate page — COMPLETE
- [x] Compact header (removed avatar, inline layout)
- [x] Pipeline stages row (11 stages with done/current)
- [x] Consolidated Next Steps card (interviews + offers)
- [x] Action menu dropdown
- [x] Phase 1-2 patterns on all partials

## Phase 4 — Dashboard/analytics — COMPLETE
- [x] Dashboard: removed pulsing badge, simplified header
- [x] Recent jobs/candidates/activity cards → page-card
- [x] Analytics: removed icon tile, sentence case headings
- [x] Stat cards: accent colors, sentence case, tabular-nums
- [x] Bar charts: indigo → accent color
- [x] Source effectiveness: removed decorative icons

## Phase 5 — Everything else — COMPLETE
- [x] Job list: removed icon tile, page-card on cards, accent colors
- [x] Job form: simplified breadcrumb, sentence case labels, removed icon tile
- [x] Careers pages: sentence case, accent colors, page-card, removed pulsing badge
- [x] Assessment portal CSS: indigo → accent hex (#0d5661, #82ccd6)
- [x] brand-blue → accent across all templates (bulk)
- [x] shadow-soft removed from all templates (bulk)
- [x] dark:shadow-soft-dark removed from all templates (bulk)
- [x] rounded-2xl → rounded-xl across all templates (bulk)
- [x] font-bold → font-semibold across all templates (non-email)
- [x] font-black → font-bold across all templates (non-email)
- [x] #4F46E5 indigo hex → #0d5661 accent hex across all templates (including emails)
- [x] Error pages (403, 404, 500): simplified, removed gradients
- [x] User management pages: removed icon tiles, sentence case
- [x] RBAC pages: sentence case, simplified
- [x] Resume forms: single/bulk/edit — icon tile removal, sentence case, btn-secondary
- [x] Email templates: list/form — icon tile removal, sentence case, table header cleanup
- [x] Interview templates: detail, rank_report, evaluate, self_schedule, already_submitted, cancelled, expired — sentence case, indigo → accent, btn-brand → btn-primary, uppercase removal
- [x] Offer letter templates: create, detail, template_form, template_list — sentence case, page-card, btn-brand → btn-primary
- [x] btn-brand → btn-primary globally across all templates
- [x] Activity feed, Needs review, Talent pool, Workflow rules: all updated
- [x] Candidate portal pages: font-semibold, sentence case
- [x] External form pages (EIF, HR BGV, reference checks): font-semibold
- [x] SEI assessment partials: font-semibold on headings and labels
- [x] Brand logo: accent color, font-semibold
- [x] Exclamation marks removed from success pages
- [x] CSS rebuilt and all 3278 tests pass

## Approvals list (skipped, needs user decision)
- Job list grid → table: requires structural rewrite of job_list.html
- Score distribution horizontal line (Phase 2): needs new backend query view
- Uppercase labels in form wizard templates (employee_form, reference_checks, candidate_mapping): part of a consistent small-label design system in those templates
- CSS framework/package changes: none added per override rules

## Decisions made
- Used accent hex #0d5661 (light) and #82ccd6 (dark) for assessment portal --brand
- Kept hover shadows on interactive candidate portal cards (UX feedback)
- Kept uppercase on initials, file type displays, command palette section headers (functional)
- Used rounded-xl (not rounded) as bulk replacement for rounded-2xl across all templates
- Sentence case applied to all user-visible headings, buttons, labels
