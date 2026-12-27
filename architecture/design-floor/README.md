---
title: "Design floor — reference tokens and the automated floor check"
status: active
tags: [design-system, design-tokens, accessibility, design-floor, how-to]
created: 2026-10-29
updated: 2026-12-28
description: "How an app adopts the ADR-0007 design floor: vendor tokens.css unchanged, override values in app-theme.css, add a design-floor.json, run check.mjs; how the maintainer releases a new token version, scans for drift and reports adoption."
related: [FLOOR.md, CHANGELOG.md, https://github.com/bookchaowalit/architecture-docs/blob/main/docs/architecture/decisions/ADR-0007-central-design-floor-and-tokens.md]
---

# Design floor

Reference files for [ADR-0007](https://github.com/bookchaowalit/architecture-docs/blob/main/docs/architecture/decisions/ADR-0007-central-design-floor-and-tokens.md): a shared quality floor ([FLOOR.md](FLOOR.md)) and a shared token vocabulary that every app copies in. Each app keeps its own visual world in its `DESIGN.md`.

| File | What it is |
|---|---|
| `tokens.css` | Token names with safe defaults, dark set, focus ring, Thai fallback face |
| `tailwind/v4.css` | Tailwind v4 `@theme inline` mapping and `dark:` bound to `data-theme` |
| `tailwind/v3.config.snippet.js` | The same mapping for Tailwind v3 |
| `aliases/shadcn.css` | shadcn/ui variables mapped to the base names |
| `aliases/shells.css` | Base names read from the App, Reader or Dashboard shell, so the shared pieces work inside them |
| `components/ui.css` | The shared pieces: buttons, fields, tables, status, dialogs, empty and loading states |
| `shells/` | Page frames: `workspace` (apps people sign in to), `app` (lists), `reader` (articles), `dashboard` (figures), with the React parts of the last three |
| `patterns/document.css` | Paper: A4 documents and till receipts, on screen and printed |
| `catalog/` | The catalog of all of it, its rules per business domain (`domains.json`) and its approved pictures (`baseline/`) |
| `presets/book-brand.css` | Brand values for bookchaowalit.com and BooknBook Consulting only |
| `presets/saas.css` | Shared theme for the SaaS apps we sell (neutrals, status colours, radius, control size); each app keeps its accent and brand colours |
| `FLOOR.md` | The rules, their WCAG references and check methods |
| `check.mjs` | Runs the automated and keyboard-script rules against an app |
| `visual.mjs` | Photographs an app's routes and says where they changed |
| `releases.json`, `CHANGELOG.md` | Released versions and their hashes |
| `fixtures/`, `test/` | Pages that pass or fail exactly one rule, and the tests that prove it |

## Start a new app

New web apps start from the template repo [bookchaowalit/web-starter](https://github.com/bookchaowalit/web-starter) (`gh repo create bookchaowalit/<name> --template bookchaowalit/web-starter --public --clone`). It already carries every step below: vendored `tokens.css` and `tailwind/v4.css`, Thai line-heights in place of Tailwind's defaults, self-hosted Noto Thai, `design-floor.json`, the CI job, and the scrubbed Sentry setup. The steps below are for an existing app.

## Adopt in an app

1. Copy `tokens.css` (plus `tailwind/v4.css`, `aliases/shadcn.css` or the brand preset if you need them) into the app, for example `src/styles/design-floor/`. **Do not edit the copies**: the first line carries a hash, and the drift scan reports edited copies.
2. Create `app-theme.css` with your values, imported after the vendored files:

   ```css
   @import "tailwindcss";
   @import "./design-floor/tokens.css";
   @import "./design-floor/tailwind/v4.css";
   @import "./app-theme.css";
   ```

   **Tailwind v4:** import the vendored files into the base layer (`@import "./design-floor/tokens.css" layer(base);`). Unlayered CSS beats every Tailwind layer, so without `layer(base)` the default focus ring and `:lang(th)` reset would override utilities such as `focus-visible:outline-none` or `tracking-wide`.

   **shadcn/ui apps:** use `aliases/shadcn.css` and do **not** import `tailwind/v4.css`. shadcn's own `@theme inline` already defines `--color-accent`, `--color-border` and others with shadcn meanings (`bg-accent` is a hover surface), and `tailwind/v4.css` would replace them. Remove the shadcn core variables from your own unlayered `:root`/`.dark`, or they override the aliases.

3. Load Noto Sans Thai (or Noto Serif Thai): `next/font/google` in Next.js, or self-hosted `@font-face` files. Do not load it from a third-party font CDN at runtime.
4. Add a **Tokens** section to `DESIGN.md` with your values and whether the app has dark mode.
5. Add `design-floor.json` at the repo root:

   ```json
   {
     "floor": "1.0.0",
     "public": true,
     "target": { "static": "out" },
     "routes": ["/", "/projects"],
     "widths": [320, 375, 390, 768, 1440],
     "waivers": []
   }
   ```

   `target` is one of:
   - `{ "static": "out" }`: a static export, served by the checker itself;
   - `{ "serve": ["npm", "run", "start", "--", "-p", "4173"], "url": "http://localhost:4173", "timeoutSeconds": 120 }`: a command that starts a server, as an argv array run without a shell. It runs with the same trust as the repo's own `npm` scripts, so run the check only on code you would build anyway, and never with deploy secrets in the job environment;
   - `{ "url": "https://preview.example.com" }`: a deployed preview.

   A route is a path, or `{ "path": "/no-such-page/", "status": 404 }` for a page that must answer with that status. Check the not-found page this way, through a URL that does not exist, not by its own path: static hosts answer a miss with `404.html` and status 404, and the checker's static server does the same, so local and deployed runs agree. Any other route fails on a status of 400 or more.

   A waiver is `{ "rule": "reflow", "reason": "wide data table", "expires": "2027-04-30", "routes": ["/data"] }`. It must also be listed in `DESIGN.md`. Expired waivers fail. On public apps, `contrast`, `skip-link`, `focus-visible`, `focus-not-obscured` and `keyboard-trap` cannot be waived.
6. Run the check:

   ```bash
   node <path-to>/platform-ops-cli/architecture/design-floor/check.mjs --config design-floor.json --json design-floor-report.json --shots design-floor-shots
   ```

   Exit 0 means no unwaived failures. The report says which rows are still manual. A pass is not a WCAG conformance claim.
7. In CI (public repos), call the reusable job instead of copying the checker:

   ```yaml
     design-floor:
       uses: bookchaowalit/platform-ci-workflows/.github/workflows/design-floor.yml@<sha> # v1.5.0
       with:
         build-command: npm run build
   ```

   Add `build-env` with public flags when production renders something CI would not (for example the analytics consent banner). After each deploy, also run the check once with `target.url` set to the live site. Private repos keep the local report until the Railway runner image carries Chromium's libraries (D-9).

## Use the shared pieces

Look first: `npm run catalog` builds `catalog/dist/`; open `index.html`. Each page shows one piece in every state, says when to use it and gives its HTML. The switcher shows it in another domain's colours or in the dark.

1. Vendor `tokens.css` 1.1.0 or later, then the files you need, whole and unedited. Import them after your theme preset:

   ```css
   @import "tailwindcss";
   @import "./design-floor/tokens.css" layer(base);
   @import "./design-floor/presets/saas.css" layer(base);
   @import "./design-floor/tailwind/v4.css";
   @import "./design-floor/components/ui.css" layer(components);
   @import "./design-floor/shells/workspace.css" layer(components);
   @import "./app-theme.css";
   ```

2. Delete the app's own rules for the same class names. What must differ stays in the app, after the import, and wins.
3. Choose the shell by what people come to do (`catalog` → โครงแอป), not by looks. A public home page keeps its own design: shared pieces are for the working screens.
4. Prove that nothing else moved (next section).

A piece joins `components/ui.css` when three apps have written it for themselves (ADR-0007, reversal trigger 1). It takes its colours from tokens only, gets a page in the catalog with its states, and a test fails if a class has no example.

## See what a change does to the pictures

```bash
node visual.mjs --config <app>/design-floor.json --against https://<the live app> --out /tmp/diff   # my branch against production
node visual.mjs --config <app>/design-floor.json --baseline visual-baseline --update                # keep pictures in the repository
node visual.mjs --config <app>/design-floor.json --baseline visual-baseline --out /tmp/diff
```

Exit 0: the same picture. Exit 1: something changed; `--out` holds the new, the old and a marked picture for each. The clock, language, motion and caret are fixed, so a page gives the same picture twice. Hide what is different on every visit with `--mask "<selector>"`. The routes are those of `design-floor.json`.

The catalog has its own approved pictures. `npm run catalog:check` runs the floor and compares them, as CI does; when a change is meant, look at `catalog/diff/`, then `npm run catalog:accept` and commit the new pictures with it.

## Run the tests here

```bash
cd design-floor
npm ci
npx playwright install --with-deps --only-shell chromium   # CI or a machine with sudo
npm test
```

Under WSL without the system libraries, extract `libnss3`, `libnspr4` and `libasound2t64` with `apt-get download` + `dpkg-deb -x` into a local folder, then run `npm test` with `LD_LIBRARY_PATH` set to that folder's `usr/lib/x86_64-linux-gnu` and its `nss/` subfolder.

## Release a new version (maintainer)

1. Edit the reference file and bump the version in its header line (semver: added token or default = minor, rename or removal = major with an alias kept for one major).
2. `python3 scripts/design_floor_drift.py --stamp` rewrites the header hashes and records them in `releases.json`. It refuses to restamp an already released version with new content.
3. Add a `CHANGELOG.md` entry, run `npm test` here and `task check` at the repo root.
4. When `check.mjs`, `package.json` or `package-lock.json` changed, copy them unchanged to `platform-ci-workflows/design-floor/` and follow its `SOURCE.md` (vendor commit, then `FLOOR_REF` + minor release). CI keeps running the old checker until then.

## Find drift across apps

```bash
python3 scripts/design_floor_drift.py --scan ~/bookchaowalit-empire/repositories/github
```

Each vendored file is reported as `current`, `behind (latest x.y.z)`, `edited` (content no longer matches its header) or `unknown` (a version or hash not in `releases.json`). The command exits 1 if any copy is edited or unknown.

## Change a shared theme in every app that uses it

1. Edit `presets/saas.css`, bump its version, run `--stamp`, add a `CHANGELOG.md` entry and merge.
2. See which apps would change, then open one pull request per app:

   ```bash
   python3 scripts/design_floor_sync.py --root ~/code/bookchaowalit-empire/repositories/github
   python3 scripts/design_floor_sync.py --root ~/code/bookchaowalit-empire/repositories/github --open-prs
   ```

The same sync carries the shared pieces, shells, patterns and shell aliases. An app joins by vendoring the file; there is no list to maintain. The sync reads each clone's `origin/HEAD` (never its working tree), reports an app with a copy that was edited in place and leaves it alone, and opens at most one pull request per app and version, so closing one is a "no" to that version. The app's own CI and UI review decide the merge. The timer in `infra/templates/design-floor-sync/` runs it every day.

To join: copy `presets/saas.css` to `app/design-floor/presets/`, import both `tokens.css` and the preset with `layer(base)`, the preset second (an unlayered `tokens.css` would win over the theme), use `--control-height`, `--control-padding` and `--color-control-border` in the app's own button and input styles, and delete from `app-theme.css` every value the app should take from the theme. What stays in `app-theme.css` wins.

## See who adopted the floor

```bash
python3 scripts/design_floor_drift.py --adoption ~/work ~/bookchaowalit-empire/repositories   # or: task design-floor:adoption ROOT=...
```

Reports one row per git repository with a `design-floor.json` or vendored floor files: where its config is, the status of each vendored file, and which `platform-ci-workflows` release of the design-floor job its CI calls (`none` = local report only). Test fixtures and clones of `architecture-docs` itself are left out. It reads the working tree, so pull the clones first. The Big Loop scorecard (`bookchaowalit-empire/infra/scripts/platform/app_goal_scorecard.py`) shows the same adoption per web UI repository from `origin/HEAD`, as an informational `design_floor` column that never changes a level.
