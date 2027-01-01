# EDGAR Pulse (dashboard)

Next.js 15 frontend for the dashboard HTTP API (`src/financial_analyst/api`).

| Route | What it shows |
|---|---|
| `/` | Watchlist: cards or table, filter, sector pills, sort, add / remove (admin) |
| `/company/[ticker]` | Annual / quarterly KPIs, charts, normalized line items, SEC filings, **AI Analyst Memo** (summary, strengths, risks, red flags with evidence + SEC links, outlook, confidence, model / effort / tokens / cost; history selector; admin *Analyze now* with live progress) |
| `/status` | Scheduler, queue / DLQ depth, alarms, month-to-date cost, AI agent runs, CodeDeploy deployments |
| `/about` | Interactive architecture diagram and stack |

## Run locally

```bash
cd web
cp .env.example .env.local   # fill in your API URL and Cognito client id
npm install
npm run dev
```

All configuration is public (`NEXT_PUBLIC_*`, inlined into the bundle):

| Variable | Source |
|---|---|
| `NEXT_PUBLIC_API_URL` | `terraform output -raw api_endpoint` |
| `NEXT_PUBLIC_COGNITO_REGION` | user pool region |
| `NEXT_PUBLIC_COGNITO_CLIENT_ID` | `terraform output -raw cognito_client_id` |
| `NEXT_PUBLIC_REPO_URL` | optional, GitHub link |

Add the dashboard origin (e.g. `http://localhost:3000`, the Vercel URL) to the API's
`cors_allowed_origins`.

## Auth

Admin sign-in is a small fetch-only Cognito client (`lib/auth.ts`): `USER_PASSWORD_AUTH`,
the `NEW_PASSWORD_REQUIRED` challenge for the first login with an admin-created temporary
password, optional TOTP, refresh, token revocation and `GlobalSignOut`. The session is
persisted in `localStorage` (one sign-in per browser, a 10-year refresh token; older
`sessionStorage` sessions are migrated once) and the ID token is sent as
`Authorization: Bearer <idToken>` on the JWT routes (`POST /companies`,
`DELETE /companies/{ticker}`, `POST /companies/{ticker}/analyze`, `/admin/ai/*`).
The 60-minute ID / access tokens are renewed silently (before expiry, on tab
focus / visibility / back online, and after a 401, which is retried once) with a
single-flight refresh. Only a definitive Cognito rejection clears the session; network
errors, throttling and 5xx keep it. Tabs stay in sync through the `storage` event.
*Sign out* revokes this browser's refresh token; *Sign out everywhere* (`/admin`) revokes
all of them. The session stays on the browser until sign-out. Users signed in before this
change sign in once more to get the long-lived refresh token.

## Checks

```bash
npm run lint
npm run typecheck   # next typegen && tsc --noEmit
npm run build
npm test            # Node's built-in test runner: auth / API client (tests/*.test.ts)
```

CI runs the same four in the `web` job.

## Vercel ignored build step

`vercel.json` runs `scripts/vercel-ignore-build.sh` before every Vercel build. It exits 0
(skip) only when `git diff` proves nothing under `web/` changed since the last deployment
(`VERCEL_GIT_PREVIOUS_SHA`) or, failing that, since `HEAD^`. In a shallow clone or on the
first commit it always builds. `tests/test_vercel_ignore.py` covers the script.
