# WebMCP (AI agent tool surface)

This document describes the flag-gated WebMCP progressive enhancement in the
Angular storefront: what WebMCP is, how the flag is plumbed, how to test it
locally, what production requires, the browser support matrix, the security
rules, and the findings register (owner rule: findings are never buried).

## 1. What WebMCP is

[WebMCP](https://webmachinelearning.github.io/webmcp/) is a **draft (not yet on
the W3C standards track)** Web Platform Incubator Community Group API: "The
WebMCP API enables web applications to provide JavaScript-based tools to AI
agents." A page registers tools on `document.modelContext`:

```js
await document.modelContext.registerTool({
  name: 'get-cart-summary',
  description: 'Read the current cart totals (counts and totals only).',
  annotations: { readOnlyHint: true }, // only for tools that change nothing
  execute: async () => { /* ... */ },
}, { signal: registration.signal });
```

Key facts from the draft spec and the
[repo](https://github.com/webmachinelearning/webmcp):

- `document.modelContext` is `[SecureContext]`: it only exists on HTTPS or
  `localhost`.
- `registerTool()` returns a Promise; the same `name` cannot be registered
  twice. Tool names are 1-128 chars of ASCII alphanumerics, `_`, `-`, `.`.
- There is **no explicit unregister method**: a tool is unregistered by
  aborting the `AbortSignal` passed in the registration options. Our service
  stores that signal and aborts it in `ngOnDestroy()`.
- The API surface also includes `getTools()` (agent-side discovery) and
  `executeTool()` (agent-side execution). The browser mediates the call and
  invokes the tool's `execute` callback.
- `inputSchema`/`outputSchema` are JSON Schema objects. Callbacks must do
  their own input validation; schemas help agents, they do not protect you.
- `annotations.readOnlyHint` is defined by the spec as "the tool does not
  modify any state and only reads data". It matters: an agent may run
  read-only tools without asking the user.

TypeScript definitions ship in the `webmcp-types` npm package (devDependency
here, locked at `0.2.1`); the `@w3c/webmcp-polyfill` npm package (dependency,
locked at `0.2.1`, published from
[w3c-oss/webmcp-polyfill](https://github.com/w3c-oss/webmcp-polyfill)) provides
`document.modelContext` where it is not native.
**Important limit:** the polyfill alone does not let real browser agents
connect to the page. Discovery/execution by an actual agent still needs native
browser support (or an Origin Trial token in production Chrome/Edge).

## 2. How the flag works

The surface is gated by the runtime flag `WEB_MCP_ENABLED`, **off by default in
every environment** (development and production). It is threaded through the
exact same plumbing as the other boolean flags (`SENTRY_ENABLED`,
`CLARITY_ENABLED`, ...):

| Layer | File | Change |
| --- | --- | --- |
| Runtime config (Docker/nginx) | `frontend/nginx/99-runtime-config.sh` | `WEB_MCP_ENABLED` env var, `truthy()`-normalized, emitted as `"webMcpEnabled"` |
| Build-time config generator | `frontend/scripts/generate-config.mjs` | parses `WEB_MCP_ENABLED` from env/`.env`, emits `webMcpEnabled` into `src/assets/app-config.js` |
| TypeScript type + defaults | `frontend/src/app/core/app-config.ts` | `webMcpEnabled: boolean` on `AppConfig`, default `false` |
| Example env | `frontend/.env.example` | `WEB_MCP_ENABLED=` (empty = off) |

Accepted truthy values are `1`, `true`, `yes`, `on` (case-insensitive), matching
the existing flags. The service that consumes it is
`frontend/src/app/core/webmcp.service.ts`:

- `WebMcpService.start()` is called from `AppComponent`'s constructor (same
  wiring as `ClarityService`/`RouteRobotsService`). It does nothing unless the
  platform is a browser (`isPlatformBrowser`) **and** the flag is on.
- Only then does it dynamically `import('@w3c/webmcp-polyfill')` — a lazy
  chunk, so **server builds never evaluate the polyfill** and browser bundles
  only fetch it when the flag is on.
- It calls `installWebMCP()` (a no-op when the browser implements WebMCP
  natively or the context is not secure), then registers four tools on
  `document.modelContext` with a shared `AbortSignal`.
- Any failure (import error, missing `document.modelContext`, registration
  rejection) is swallowed: the storefront must never break because of an
  optional agent enhancement.

### The registered tools (none mutates store data)

| Tool | Input | Returns |
| --- | --- | --- |
| `search-products` | `{ query: string }` (1-200 chars) | Navigates to `/shop?q=<query>` (the storefront's existing search route) and returns `{ status, path, query }` |
| `get-cart-summary` | none (strict empty schema) | `{ itemCount, lineCount, subtotal, total, currency }` — counts and rounded totals only, never item names or account data |
| `get-storefront-context` | none (strict empty schema) | `{ locale, supportedLocales, currency: 'RON', currencyNote }` |
| `navigate-to-page` | `{ page: home\|shop\|about\|contact\|blog\|cart, categorySlug? }` | Navigates to the allowlisted public route; `categorySlug` is only accepted for `shop` and must be a URL-safe slug |

Every `execute` validates its input defensively (type checks, trimming, length
caps, enum/slug pattern checks) and rejects with a `TypeError` on invalid
input.

Only `get-cart-summary` and `get-storefront-context` carry
`annotations: { readOnlyHint: true }`. `search-products` and `navigate-to-page`
navigate the page, so they deliberately carry no hint: an agent may run
read-only tools without asking, and moving the user off the current page (a
half-filled checkout, for example) is not a side-effect-free call. Annotations
are hints, not enforcement; the enforcement is that the handlers only read
state or navigate to an allowlisted public route.

## 3. Testing locally

1. Use **Chrome 149 or newer** (the Origin Trial build; anything older has no
   WebMCP at all). Measured on 2026-12-09: Chrome 158.0.8127.109 (stable) has
   no `document.modelContext` until step 2 or the switch in step 6 is applied.
2. Open `chrome://flags/#enable-webmcp-testing`, set it to **Enabled**, and
   relaunch. (Alternatively, join the Origin Trial for your local origin.)
3. Set `WEB_MCP_ENABLED=1` in `frontend/.env`, then `npm start` (the
   `prestart` hook regenerates `src/assets/app-config.js`). Confirm
   `webMcpEnabled: true` in `src/assets/app-config.js`.
4. Open the app on `http://localhost:4200` (localhost is a secure context, so
   `document.modelContext` exists).
5. Open **Chrome DevTools, Application panel, WebMCP pane** (top level of the
   sidebar). **Available Tools** lists the tools registered on the active tab
   and shows how the browser parsed each JSON Schema; **Invoked Tools** logs
   executions. Reference:
   [Debug WebMCP tools](https://developer.chrome.com/docs/devtools/application/webmcp).
6. For agent-driven testing, start the `chrome-devtools` MCP server with two
   switches: `--categoryExperimentalWebmcp` (exposes `list_webmcp_tools` and
   `execute_webmcp_tool`) **and** `--chromeArg=--enable-features=WebMCP`. The
   second is required: the server launches its own browser profile, in which
   nobody has flipped the `chrome://flags` entry, so a page without an Origin
   Trial token has no `document.modelContext` there. Both tools address a page
   by the numeric `pageId` returned by `list_pages`, and `execute_webmcp_tool`
   takes `input` as a JSON string.

   Measured on 2026-12-09 with Chrome 158.0.8127.109 and `chrome-devtools-mcp`
   1.16.0: without the switch `'modelContext' in document` is false on a
   `localhost` page; with it, a registered tool is listed with its schema and
   executes. `--enable-features=WebMCPTesting` and `--enable-webmcp-testing` do
   nothing. The working switch is not in Chrome's documentation, which only
   gives the `chrome://flags` route.

Unit tests (`frontend/src/app/core/webmcp.service.spec.ts`) cover: flag off ->
nothing registered; server platform -> nothing registered; browser + flag on ->
polyfill loaded and four tools registered with the expected schemas and
per-tool annotations; destroy -> unregistered (signal aborted). The dynamic
polyfill import is exercised for real once and mocked (via the
`loadPolyfillModule` seam) everywhere else, and `document.modelContext` is
always a test double provided through Angular's `DOCUMENT`.

### Integration check against both implementations

Unit tests assert against a mocked context, so the service file was also run
unchanged (transpiled, with stand-ins for its three Angular imports) in Chrome
158.0.8127.109. Measured on 2026-12-09, outside the test suite; CI does not
repeat it.

- **Feature off, flag on (polyfill path).** The published polyfill supplied
  `document.modelContext`, the four tools registered with the expected
  annotations, in-page `executeTool()` returned the expected outputs, invalid
  input was rejected without navigating, and aborting the signal removed every
  tool.
- **Feature on, flag on (native path, through the agent).** A `chrome-devtools`
  server started with both switches from step 6 listed the four tools with
  their schemas and annotations, executed each one with the expected output,
  and listed none after the signal was aborted.
- **Flag off.** Nothing registered and the polyfill was never fetched, with the
  feature on or off.

The browser did not validate input against `inputSchema` on the agent path: an
unknown `page` reached the handler and was rejected by its own check. That is
why every handler validates its input. Two limits of this check: it covers the
service's tool definitions, not the Angular bundle, which only CI builds; and
native in-page `executeTool()` must be measured in real time, because under
headless `--virtual-time-budget` it stalled for seconds per call.

## 4. What production needs (owner action)

Production agents only work when the deployment origin is enrolled in the
Chrome Origin Trial: request a token for `momentstudio.ro` (and `www.`) and
serve it as `Origin-Trial: <token>` on document responses. This is an owner
action; see the announcement,
[ai-webmcp-origin-trial](https://developer.chrome.com/blog/ai-webmcp-origin-trial),
and Microsoft's equivalent Edge Origin Trial (Edge 150+) for Edge users.
Without a token, `WEB_MCP_ENABLED=1` in production still registers tools into a
polyfilled `document.modelContext` (useful for in-page/testing integrations),
but native browser agents cannot discover them.

## 5. Browser support matrix

Source: the project's
[implementation status](https://github.com/webmachinelearning/webmcp/blob/main/implementation-status.md)
(checked 2026-12-09). WebMCP is an experimental draft API; treat all rows as
subject to change.

| Browser / platform | Status | Detail |
| --- | --- | --- |
| Chrome | Origin Trial | Live from Chrome 149; local testing via `chrome://flags/#enable-webmcp-testing` |
| Edge | Origin Trial | Live from Edge 150 (Microsoft Origin Trials portal) |
| Brave | Shipped (Leo) | From Brave 1.102.2 (expected January 5, 2027 per the status page) |
| ChatGPT Desktop | Supported | No minimum version published |
| Meta Ray-Ban Display | "Coming soon" | Off by default, enabled per device |
| Firefox | Not implemented | Mozilla standards position filed (issue 1412) |
| Safari | Not implemented | WebKit standards position filed (issue 670) |

## 6. Security guidance

- **Permissions Policy:** WebMCP is gated by the `tools` Permissions-Policy
  feature, default `self` (per the
  [Chrome guide](https://developer.chrome.com/docs/ai/webmcp)). Registration
  works in top-level and same-origin frames; cross-origin iframes need
  `allow="tools"`. To disable the surface entirely for embedders, send
  `Permissions-Policy: tools=()`.
- **No store mutations, and honest annotations.** This change registers
  nothing that mutates a cart, account, order, or payment, and returns no
  sensitive data; the two navigation tools are not labelled read-only (section
  2). Chrome Extensions and any connected agent can query **and execute**
  registered tools via content scripts — assume anything registered is
  callable by third-party code running with the page.
- **Mandatory confirmation step before any future sensitive tool.** Any tool
  that would touch checkout, orders, account data, or payments must (a) be
  blocked behind a follow-up review, and (b) require explicit in-page user
  confirmation (the Chrome guide's recommended confirmation dialog pattern)
  before it executes. Never rely on the agent to confirm on the user's behalf.
- **Input validation is ours.** JSON Schema input validation is not performed
  on our behalf by agents; every handler validates its inputs defensively
  (see the table above).
- **Flag first.** The surface exists at all only when `WEB_MCP_ENABLED` is
  truthy; the kill switch is turning the flag off (no rebuild needed at
  runtime; a restart/regenerated config is enough).

## 7. Findings register

Owner rule: findings are never buried. Each entry: what was found, evidence,
risk in plain words, what resolves it.

1. **WebMCP is an experimental draft API; production agents need an Origin
   Trial token.** Evidence: draft spec
   (https://webmachinelearning.github.io/webmcp/) is a W3C Web Platform
   Incubator Community Group draft, "not on the W3C standards track";
   implementation status page (URL above); Chrome announcement
   (https://developer.chrome.com/blog/ai-webmcp-origin-trial). Risk: enabling
   the flag in production does nothing for real agents until the owner enrolls
   `momentstudio.ro`, and the API may change or be dropped. Resolves: owner
   requests the Origin Trial token (see section 4) and we re-check the spec at
   each release.
2. **Browser extensions and agents can query and execute registered tools
   (content scripts included).** Evidence:
   https://developer.chrome.com/docs/ai/webmcp ("Chrome Extensions can query
   and execute WebMCP tools via content scripts"). Risk: any registered tool is
   callable by third-party code with page access, so a write tool would let an
   extension or agent mutate carts/orders. Resolves: this change is read-only
   by design (see section 6) and `readOnlyHint` annotations are set; keep the
   read-only rule enforced in review.
3. **No explicit unregister method exists in the spec — unregistration is via
   the registration `AbortSignal`.** Evidence: draft spec registration options
   and abort steps; `webmcp-types@0.2.1` `index.d.ts`
   (`ModelContextRegisterToolOptions.signal`: "An AbortSignal that can be used
   to unregister the tool"). This contradicts task briefs that describe "an
   unregister method". Risk: an implementation that assumes an
   `unregisterTool()` method would fail at runtime. Resolves: our service
   aborts one shared `AbortController` in `ngOnDestroy()`; the tests assert the
   aborted state.
4. **`npm install --package-lock-only` on Windows rewrites the lockfile's
   platform metadata (strips `libc` fields) and fails outright with EBADPLATFORM
   on `@codecov/bundle-analyzer` (os: darwin,linux).** Evidence: observed while
   preparing this change — `npx npm@11.7.0 install --package-lock-only` on
   win32 errored with `EBADPLATFORM` and, under `--force`, removed 40+ `libc`
   constraints from `frontend/package-lock.json`. Risk: generating the lockfile
   on Windows would change resolution for Linux CI. Resolves: the two new
   packages were hand-added to `package.json` + `package-lock.json` (exact
   registry `resolved` URLs and `dist.integrity` values), no other lockfile
   line touched; both entries were then compared field by field with the
   registry manifests, and `npm ci --dry-run` with npm 11.7.0 (the version CI
   runs) exits 0. CI's real `npm ci` remains the validator. Related note for
   developers: on Windows a plain frontend `npm ci` fails the same way at that
   devDependency (`@codecov/bundle-analyzer` is a root devDependency with
   `os: darwin,linux`). `npm ci --force` gets past the platform check (the
   dry run resolved 1448 packages on this branch, 1446 on `main`), but a real
   forced install on Windows was not run; WSL is the safer route.
5. **`@w3c/webmcp-polyfill@0.2.1` `exports` map has no `types` condition.**
   Evidence: `node_modules/@w3c/webmcp-polyfill/package.json`
   (`exports: { ".": "./dist/index.js", "./auto": "./dist/auto.js" }`, top-level
   `types: ./dist/index.d.ts`). TypeScript still finds types because a
   declaration file sits next to each export target (`dist/index.d.ts`). Risk:
   if the polyfill ever drops the sibling `.d.ts`, our dynamic import becomes
   untyped and `strict` fails the build. Resolves: our `loadPolyfillModule()`
   seam is typed with our own `WebMcpPolyfillModule` interface; if the package
   loses its types, add a one-line ambient `declare module` in `src`.
6. **`.env.example` documents no `DEFAULT_LOCALE` / `SUPPORTED_LOCALES`
   entries, although `generate-config.mjs` and the nginx runtime script parse
   and default them (`en`, `en,ro`).** Evidence: `frontend/.env.example`
   (ends at the FX-rates comment, no locale vars) vs
   `frontend/scripts/generate-config.mjs` (`DEFAULT_LOCALE`/`SUPPORTED_LOCALES`
   cases) and `frontend/nginx/99-runtime-config.sh` (lines 51-52). Risk: an
   operator cannot discover the locale knobs from the example file. Resolves:
   pre-existing drift; add the two keys to `.env.example` in a follow-up docs
   pass (safe, comment-only change).
7. **The storefront tool `get-storefront-context` hardcodes `currency: 'RON'`.**
   Evidence: `frontend/src/app/core/webmcp.service.ts` (`executeLocaleInfo`)
   plus `frontend/.env.example` ("FX rates ... EN display-only approximations
   (checkout/pricing remains in RON)") and `frontend/src/app/core/fx-rates.service.ts`
   (`base: 'RON'`). Risk: if the store ever adds non-RON checkout, the tool
   would report a stale currency. Resolves: acceptable today (checkout is RON
   end-to-end); revisit when multi-currency checkout lands.
8. **The happy-path unit test performs the real polyfill dynamic import inside
   Karma.** Evidence: `webmcp.service.spec.ts` ("registers the four agent tools
   in a browser after loading the polyfill", loader intentionally unmocked —
   the same precedent as `sentry.spec.ts` with `@sentry/browser`). Risk: the
   test depends on the karma bundler serving the lazy chunk, and the real
   `installWebMCP()` installs a polyfill context on the shared Karma document
   (harmless to other specs; nothing else reads `document.modelContext`).
   Resolves: accepted repo precedent; the `waitFor()` polling helper keeps the
   test robust to chunk-load latency.
9. **Dependency hygiene note.** `@w3c/webmcp-polyfill@0.2.1` is a direct
   production dependency of the frontend (it ships to browsers when the flag is
   on) and `webmcp-types@0.2.1` is a devDependency (types/documentation only,
   also pulled transitively by the polyfill, which is why it appears without a
   `dev` marker in the lockfile). Evidence: `frontend/package.json` +
   `frontend/package-lock.json`. Risk: none identified; both are Apache-2.0/MIT
   licensed, ESM-only, and the polyfill loads only behind the flag.
   Resolves: covered by the weekly Dependabot grouped updates.
10. **The navigation tools were first annotated `readOnlyHint: true`.** Found
    in review, before the first commit. Evidence: `webmcp-types@0.2.1`
    `index.d.ts` defines the hint as "the tool does not modify any state and
    only reads data"; `search-products` and `navigate-to-page` call
    `Router.navigate`. Risk: an agent that runs read-only tools without asking
    would have moved the user off the current page under a false label.
    Resolves: the hint is set only on `get-cart-summary` and
    `get-storefront-context`, and `webmcp.service.spec.ts` asserts the
    annotation of every tool by name.
11. **The switch that enables WebMCP for an agent browser is not documented.**
    Evidence: Chrome's guide (https://developer.chrome.com/docs/ai/webmcp)
    gives only `chrome://flags/#enable-webmcp-testing`; measured on 2026-12-09,
    `--enable-features=WebMCP` works and the names derived from the flag do
    nothing (section 3, step 6). Risk: a DevTools MCP server started with
    `--categoryExperimentalWebmcp` alone lists no tools on a page that has no
    Origin Trial token. Resolves: step 6 lists both switches; re-measure when
    WebMCP ships in stable Chrome.
