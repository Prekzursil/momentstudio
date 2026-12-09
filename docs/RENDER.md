# Deploying to Render (Blueprint)

This guide covers the Render Blueprint in `render.yaml`. It is a second, independent
deployment target next to the VPS stack in `infra/prod/` (see `docs/PRODUCTION.md`).
Nothing in this guide changes the VPS deployment.

**Status: written and checked offline, not yet deployed.** The Blueprint parses and
passes Render's published JSON Schema, and the scripts were exercised locally, but no
image has been built and nothing has run on Render. Section 12 lists exactly what the
first deploy will prove.

A second review before the first commit re-ran the entrypoint's default path, its flag
guard and the worker supervisor with stand-in processes, and confirmed from the nginx
image's own repository (tag `1.31.7`) that both entrypoint scripts it relies on are
installed. It changed nothing in the Blueprint's design.

## 1. What gets created

One Blueprint sync creates four resources, all in `frankfurt`:

| Resource | Type | Plan | Role |
| --- | --- | --- | --- |
| `momentstudio-frontend` | web service (Docker, `frontend/Dockerfile`) | `free` | The only public URL. Angular build served by nginx, which proxies `/api/`, `/media/`, `/robots.txt` and `/sitemap.xml` to the backend. |
| `momentstudio-backend` | private service (Docker, `backend/Dockerfile`) | `0.5c-512mb` | FastAPI API and the media worker in one container, with one persistent disk. No public URL. |
| `momentstudio-db` | Render Postgres 16 | `free` | The database. |
| `momentstudio-keyvalue` | Render Key Value (Valkey 8) | `free` | Media job queue and shared rate-limit counters. |

Plus one persistent disk on the backend: 10 GB mounted at `/var/lib/momentstudio`.

How a request travels on Render, compared with the VPS:

| | VPS (`infra/prod/`) | Render |
| --- | --- | --- |
| TLS and public entry | Caddy | Render's edge, then the frontend's nginx |
| `/api/*`, `/media/*`, robots, sitemap | Caddy sends them straight to the backend | The frontend's nginx sends them to the backend |
| Everything else | SSR frontend | The same Angular build, served by nginx (no SSR) |
| Media worker | Separate container sharing two host folders | A second process inside the API container |

### Things the planned design had to change

Render's Blueprint format has no variables and no interpolation
(<https://render.com/docs/blueprint-spec#variable-interpolation>), so two ideas from the
original plan became constants and one became a small script step:

- **No Blueprint parameters.** The region, the public URL and the disk size are plain
  values in `render.yaml`, each marked in the comment at the top of the file.
- **One disk, not two.** Render's schema defines `disk` as a single object
  (<https://render.com/schema/render.yaml.json>), and a disk belongs to one service. The
  disk is mounted at `/var/lib/momentstudio`, and `MEDIA_ROOT` and `PRIVATE_MEDIA_ROOT`
  point to `uploads/` and `private_uploads/` inside it. The paths therefore differ from
  the VPS (`/app/uploads`, `/app/private_uploads`); the application supports this through
  its existing settings (`backend/app/core/config.py:138-139`).
- **`DATABASE_URL` is built at container start.** Render's `connectionString` uses the
  `postgresql://` scheme; the application and Alembic need `postgresql+asyncpg://`. The
  Blueprint passes the five connection parts, and `backend/docker-entrypoint.sh` joins
  them. This is a no-op wherever `DATABASE_URL` is already set, as in every Compose stack.
- **The nginx template needs a resolver.** `frontend/nginx/default.conf` became
  `default.conf.template` so the backend address comes from the environment. Once the
  hostname in `proxy_pass` is a variable, nginx resolves it on every request instead of
  once at start-up, and nginx has no default resolver
  (<https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_pass>). Without a
  `resolver` line every `/api/` and `/media/` request would fail with 502. The template
  takes the container's own name servers through a mechanism the official nginx image
  ships for this purpose (see section 5).

## 2. Why the backend is a private service

Every public request to the API reaches it through the frontend's nginx: the Angular app
calls `/api/v1/...` on its own origin, and the payment callbacks are all under that
prefix (`backend/app/api/v1/payments.py:157`, `:200`, `:311`, and the Google callback at
`backend/app/api/v1/auth.py:2591`). No code path needs a public backend URL, so the
backend has none. That removes a way to bypass the frontend's nginx rules, for example the
block on `/media/private/`.

The trade-off:

| | Private service (`pserv`, chosen) | Web service (`web`) |
| --- | --- | --- |
| Public URL | None | `https://momentstudio-backend-xxxx.onrender.com`, reachable by anyone |
| Render health check | TCP connection only (<https://render.com/docs/health-checks>: "Private services only support default TCP checks.") | HTTP `GET` on a path, so `/api/v1/health/ready` could be used |
| Start-up order | No `dependsOn` field exists in Render's Blueprint schema | Same |

With a TCP check, Render restarts the backend when the port stops accepting connections,
but it does not call the readiness endpoint. If you want that probe, change `type: pserv`
to `type: web` and add `healthCheckPath: /api/v1/health/ready` (the field is not valid on
private services), and accept that the backend becomes publicly reachable.

## 3. One-time steps

### 3.1 Before you start

- The Blueprint must be on the branch Render reads. Merge it to `main` first.
- You need a Render workspace with a payment method: the backend and its disk are paid
  resources even though the other three start free.
- Have these values ready. Generate each token with the command the repository already
  documents (`backend/.env.example:20`): `python -c "import secrets; print(secrets.token_hex(32))"`.

### 3.2 Create the Blueprint

1. In the Render Dashboard click **New > Blueprint**, then **Connect** next to
   `Prekzursil/momentstudio`. The direct link is
   <https://dashboard.render.com/blueprint/new?repo=https://github.com/Prekzursil/momentstudio>.
2. Render prompts for every variable marked `sync: false` (table in section 3.3).
3. Check the four resources and their plans in the summary, then confirm.
4. By default every later push that changes `render.yaml` re-syncs the Blueprint
   ("Auto Sync" on the Blueprint's Settings page).

### 3.3 Secrets to paste at creation

| Service | Variable | Required | What it is |
| --- | --- | --- | --- |
| `momentstudio-backend` | `SECRET_KEY` | Yes | Random string of at least 32 characters. Signs login tokens. |
| `momentstudio-backend` | `MAINTENANCE_BYPASS_TOKEN` | Yes | Random string. Lets you bypass maintenance mode with a header. |
| `momentstudio-backend` | `CONTENT_PREVIEW_TOKEN` | Yes | Random string. Signs content preview links. |
| `momentstudio-backend` | `SENTRY_DSN` | Yes | Sentry DSN for the backend. |
| `momentstudio-frontend` | `SENTRY_DSN` | No | Sentry DSN for the frontend. A blank value only disables Sentry in the browser (`frontend/src/app/core/sentry.ts:21`). |

The backend refuses to start in production without the four backend values
(`backend/app/core/startup_checks.py:29-61`), so a blank value fails the deploy with a
clear message rather than starting insecurely.

### 3.4 After the first deploy

1. Open the `momentstudio-frontend` service and copy its public URL.
2. Compare it with `FRONTEND_ORIGIN` in `render.yaml`. If Render assigned a different
   subdomain, correct the value, commit and push. A wrong value breaks links in e-mail,
   the sitemap and passkeys.
3. Open `https://<frontend>/api/v1/health/ready`. It must return a success response.
4. In the backend logs, look for `Running the media worker` and
   `DATABASE_URL is built from the DB_* variables`.
5. Create the owner account. In a shell on the backend (`render ssh` and pick the
   backend, or **Connect > SSH** in the Dashboard), export `DATABASE_URL` first, because
   the composed value exists only inside the container's main process:

   ```bash
   export DATABASE_URL="postgresql+asyncpg://${DB_USER}:${DB_PASSWORD}@${DB_HOST}:${DB_PORT}/${DB_NAME}"
   python -m app.cli bootstrap-owner --email you@example.com --password '...' --username owner --display-name Owner
   ```

   Without the export the command does not reach Postgres: it falls back to a throwaway
   SQLite file (`backend/app/core/config.py:38`) that disappears with the instance, so
   the owner account would not exist in the database.

6. Add e-mail settings by hand in the backend's **Environment** tab, then save and deploy:

   | Variable | Value |
   | --- | --- |
   | `SMTP_ENABLED` | `1` |
   | `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM_EMAIL` | The values the VPS uses today |
   | `SMTP_USE_TLS` | `1` if the server offers STARTTLS |

   These are not in the Blueprint on purpose: `SMTP_PORT` and `SMTP_USE_TLS` are typed as
   a number and a flag (`backend/app/core/config.py:168-173`), and a blank value from the
   creation prompt would crash the application at start. The application only speaks
   STARTTLS (`backend/app/services/email.py:134-138`).

7. Optional features work exactly as on the VPS: add the variables from section 2 of
   `docs/PRODUCTION.md` in the Dashboard (payments, Turnstile, Google sign-in, courier
   APIs). Note that variables with `sync: false` are prompted only when the Blueprint is
   created; later ones are added by hand in the Dashboard.

### 3.5 Upgrade the database before day 30

A free Postgres database expires 30 days after creation and is deleted 14 days later with
all its data (<https://render.com/docs/free>). Change `plan: free` to `plan: 0.1c-256mb`
under `databases:` in `render.yaml` (or in the database's Settings page). The same
document says the free plan has no backups.

## 4. Operating the Blueprint

- **Change a value** (region, public URL, disk size, plan): edit `render.yaml`, commit,
  push. Render re-syncs and redeploys the affected services.
- **Secrets later**: add them in the service's **Environment** tab. The Blueprint leaves
  them alone because it does not define them.
- **Manual control instead of auto-deploy**: by default every push to the branch deploys
  both services, and each backend deploy interrupts the site for a few seconds (section
  7). The VPS flow is a manual promote. To match it, add `autoDeployTrigger: 'off'` to
  both services and deploy by hand.
- **Disk size** can grow but never shrink.

## 5. How the pieces work

### Frontend image and the backend address

The official nginx image renders `/etc/nginx/templates/*.template` into
`/etc/nginx/conf.d` at start-up. `frontend/Dockerfile` sets three values:

| Setting | Why |
| --- | --- |
| `BACKEND_UPSTREAM=backend:8000` | The Compose default (`host:port`, no scheme). Render overrides it with the backend's private address, which carries a generated suffix such as `momentstudio-backend-2j3e:8000`. |
| `NGINX_ENTRYPOINT_LOCAL_RESOLVERS=true` | Makes the image's `15-local-resolvers.envsh` export `NGINX_LOCAL_RESOLVERS`, the name servers from the container's `/etc/resolv.conf` (`127.0.0.11` in Compose, a cluster address on Render). The template uses it in its `resolver` line. |
| `NGINX_ENVSUBST_FILTER=^(BACKEND_UPSTREAM\|NGINX_LOCAL_RESOLVERS)$` | Substitutes only those two variables, so no other environment variable can alter the configuration. |

The last point matters because the image substitutes every *defined* environment variable
by name: `envsubst` is called with the list of variable names present in the container
(`20-envsubst-on-templates.sh`, lines 40 and 53, at tag `1.31.7` of
<https://github.com/nginx/docker-nginx>). nginx's own variables such as `$uri` and `$host`
survive only because no environment variable has those names. The filter makes that
guarantee explicit. Both scripts and the mechanism are documented in the image's source
repository and its test suite, not on the Docker Hub page; the Docker Hub page documents
`NGINX_ENVSUBST_FILTER` itself (<https://hub.docker.com/_/nginx>).

Every location, header, cache rule and limit of the old `default.conf` is unchanged. With
the Compose default the rendered `server` block is character-for-character identical to
the previous file; only a `resolver` line and comments were added.

If a future base image dropped either entrypoint script, the rendered `resolver` line
would be empty and nginx would refuse to start in the running container. The Dockerfile
therefore fails the build when either file is missing.

### Backend image

`backend/docker-entrypoint.sh` gained two opt-in behaviours. With both flags unset it
does exactly what it did before (migrations, then `exec`), so both Compose stacks are
unaffected.

- **`DATABASE_URL` from parts.** If `DATABASE_URL` is unset and `DB_HOST`, `DB_PORT`,
  `DB_USER`, `DB_PASSWORD` and `DB_NAME` are set, it joins them into a
  `postgresql+asyncpg://` URL with each part percent-encoded. An existing `DATABASE_URL`
  always wins.
- **`RUN_MEDIA_WORKER_IN_PROCESS=1`.** Starts `python -m app.workers.media_worker` next to
  the uvicorn server and supervises both:
  - `SIGTERM` or `SIGINT` is forwarded to both and the script waits for both to exit.
  - If either process exits while no stop was requested, the other is stopped and the
    container exits with that status, so Render restarts it. Otherwise a dead media worker
    would go unnoticed, because Render only checks that the API port is open.
  - It applies only when the command is the uvicorn server. Alembic, `app.cli` and shells
    always run alone.

Running the worker next to the API is safe for this code base: the worker's identity is
per process (`backend/app/workers/media_worker.py:99-100`), jobs are claimed atomically
with `BLPOP` (`:225`) after the API pushes them with `RPUSH`
(`backend/app/services/media_dam.py:601`), and the API already processes jobs itself
(`backend/app/api/v1/content.py:1493`). The Compose stack runs the same two processes
against the same database and files; only the container boundary is gone.

## 6. Migrations

Render runs migrations in a **pre-deploy step**: `preDeployCommand` calls the image
entrypoint with `alembic upgrade head` before each deploy, on separate compute. The
service itself sets `RUN_DB_MIGRATIONS=0`, as the VPS backend does
(`infra/prod/docker-compose.yml:66`).

Why pre-deploy rather than at start-up:

- If a migration fails, Render cancels the deploy and the running version keeps serving
  (<https://render.com/docs/deploys>). With start-up migrations a failure leaves the
  service down.
- The pre-deploy instance cannot see the persistent disk, which migrations do not need.

Two things to know:

- The new schema is live before the new code is, for the short interval until the
  backend restarts. Keep migrations additive (add first, remove later).
- The pre-deploy step consumes pipeline minutes. Each workspace plan includes a monthly
  amount of them.

To run a migration by hand: open a shell on the backend with `render ssh`, then run
`/docker-entrypoint.sh alembic upgrade head`.

To switch to start-up migrations instead: delete `preDeployCommand` and set
`RUN_DB_MIGRATIONS` to `1`.

## 7. Storage and backups

Media (product images, DAM assets, avatars, shipping labels) lives on one disk attached to
`momentstudio-backend`. **Backups are your responsibility.** This Blueprint does not
create any.

What Render provides:

- A snapshot of the disk every 24 hours, kept for 7 days, in the same region
  (<https://render.com/docs/disks>). Restoring a snapshot replaces the whole disk and
  discards everything written afterwards.
- Postgres: the free plan has no backups. Paid plans add point-in-time recovery and
  on-demand exports (<https://render.com/docs/databases>).
- Nothing is kept after a resource is deleted.

What that leaves uncovered, and what closes it:

| Risk | Plain words | What to do |
| --- | --- | --- |
| Up to 24 hours of uploads | A disk failure yesterday afternoon loses everything uploaded since the last snapshot. | Copy the disk off Render daily, for example by streaming a `tar` archive out of an SSH session (not tested here) or by syncing to object storage. |
| Total loss on deletion | Deleting the service or workspace deletes the disk and its snapshots. | Keep an off-platform copy. |
| Same region only | Snapshots are stored where the service runs. | Same as above. |
| Database | Free plan: no backup at all. Paid plan: use the Dashboard export or `pg_dump`. | Weekly `pg_dump` to storage you control; to connect from your machine, add your IP to the database's `ipAllowList` temporarily. |
| Restore drill | A backup that has never been restored is a hope, not a backup. | `docs/PRODUCTION.md:245-253` already asks for a monthly restore drill; keep doing it. |

After each successful backup, set `BACKUP_LAST_AT` so the admin health panel shows it.

Consequences of the disk that you will notice:

- The backend cannot run more than one instance.
- Deploys are not zero-downtime: Render stops the old instance before starting the new
  one, so each backend deploy interrupts the site for a few seconds.
- A job being processed by the media worker at that moment is cut off (see finding 3).

## 8. Attaching `momentstudio.ro`

Until this is done the site lives at `https://momentstudio-frontend.onrender.com` (or
whatever subdomain Render assigned). Switching the domain moves production traffic from
the VPS to Render, so treat it as a cutover.

1. **Do not add the domain to `render.yaml` yet.** Add it in the Dashboard first:
   `momentstudio-frontend` > **Settings > Custom Domains > Add Custom Domain**, enter
   `momentstudio.ro`. Render also adds `www.momentstudio.ro` and redirects it to the root
   domain, which matches the redirect in `infra/prod/Caddyfile:7-9`.
2. **DNS, at your provider:** follow the record shown in the Dashboard for the root domain
   (an `ALIAS`/`ANAME` record, or an `A` record), and a `CNAME` for `www` pointing to the
   frontend's `onrender.com` address. Remove any `AAAA` records. If you use CAA records,
   they must allow `letsencrypt.org` and `pki.goog` (<https://render.com/docs/custom-domains>).
3. **Certificate:** click **Verify** once DNS has propagated. Render creates and renews the
   TLS certificate itself. There is nothing to install in the containers.
4. **Point the application at the domain:** change `FRONTEND_ORIGIN` in `render.yaml` to
   `https://momentstudio.ro`, commit, push. Until then, links in e-mail, the sitemap and
   passkeys refer to the `onrender.com` address.
5. **Outside Render:** Turnstile already lists `momentstudio.ro`
   (`docs/PRODUCTION.md:134`); set `GOOGLE_REDIRECT_URI` to
   `https://momentstudio.ro/auth/google/callback`; check the Stripe, PayPal and Netopia
   callback URLs in their consoles. After the DNS change these requests reach Render, not
   the VPS.
6. **Optional:** add `renderSubdomainPolicy: disabled` to the frontend in `render.yaml` so
   the `onrender.com` address stops answering (it requires the custom domain to be
   verified). You can also move the domain into the Blueprint with `domains:`.

**Data is not moved by the DNS change.** The Render database starts empty. To carry over
orders, accounts and media from the VPS: lower the DNS TTL in advance, export with
`pg_dump` on the VPS, restore into Render Postgres, copy `uploads/` and `private_uploads/`
into the disk, run migrations, verify, then switch DNS. Keep the VPS running until Render
has been checked, so that switching DNS back is your rollback.

## 9. Rollback

- **Application code:** `momentstudio-backend` (or the frontend) > **Deploys** > find the
  last good deploy > **Rollback**. This deploys that build again.
- A rollback does **not** undo database migrations and does not touch the disk.
- Rolling back from the Dashboard turns off automatic deploys for that service. Turn them
  back on once the cause is fixed.
- If the build is no longer retained, deploy the previous commit instead.
- To leave Render entirely, point DNS back at the VPS.

## 10. Cost and free-tier limits

Prices are those listed on <https://render.com/pricing> when this guide was written
(2026-12-09). Check the page before relying on them.

| Resource | Free | Paid option |
| --- | --- | --- |
| Workspace (Hobby) | $0 | includes 500 build minutes and 5 GB of outbound traffic per month, then $5 per 1,000 minutes and $0.15 per GB |
| `momentstudio-frontend` | $0 | $7 (`0.5c-512mb`) |
| `momentstudio-backend` | not available | $7 (`0.5c-512mb`), $25 (`1c-2g`) |
| Disk | not available | $0.25 per GB per month, so $2.50 for 10 GB |
| `momentstudio-db` | $0 for 30 days | $6 (`0.1c-256mb`), storage extra |
| `momentstudio-keyvalue` | $0 | $10 (`256mb`) |

- **Evaluation, first 30 days: about $9.50 per month** (backend and disk).
- **Minimum realistic: about $32.50 per month**: paid Postgres (no expiry, backups),
  paid Key Value (the queue survives restarts) and a paid frontend (no cold starts).
- **Recommended for production: about $50.50 per month**, with the backend on `1c-2g` so
  that image processing does not compete with the API for memory.

Free-tier limits that matter here (<https://render.com/docs/free>):

| Limit | Effect on this stack |
| --- | --- |
| Free web services spin down after 15 minutes without traffic and take about a minute to wake | The storefront opens slowly for the first visitor after a quiet period. |
| Free Postgres expires after 30 days, is deleted 14 days later, has 1 GB storage and no backups | Upgrade before day 30 (section 3.5). |
| Free Key Value has 25 MB and no persistence | A restart drops queued media jobs (finding 5). |
| No persistent disks on free services | The backend cannot be free. |
| Free services cannot send mail on ports 25, 465 and 587 | Another reason the backend must stay paid. |
| 750 free instance hours per workspace, shared by all free web services | Only matters if the workspace runs other free services. |
| Free web services cannot receive private-network traffic | Not a problem: the frontend only sends. |

## 11. Follow-ups

- **SSR frontend.** `frontend/Dockerfile.ssr` is not in this Blueprint. On the VPS, Caddy
  sends `/api/*` and `/media/*` straight to the backend and everything else to the SSR
  server, and adds the security headers to those responses (`infra/prod/Caddyfile:15-55`).
  On Render the frontend's nginx would have to take over that routing, and the SSR image
  bakes `http://backend:8000` into `SSR_API_BASE_URL`
  (`frontend/Dockerfile.ssr:20`), so it needs the same template treatment first. Until
  then pages are client-rendered only (finding 22).
- **Security headers in nginx** (finding 1).
- **Automatic re-queue of interrupted media jobs** (finding 3).
- **Off-platform backups** (section 7).

## 12. What the first deploy will prove

None of this could be exercised offline:

1. Both images build on Render (`linux/amd64`), including the Angular build.
2. nginx starts from the rendered template and resolves the backend address: `/api/` and
   `/media/` requests return data, not 502.
3. `BACKEND_UPSTREAM` on the frontend equals the backend's private `host:8000` (check the
   frontend's **Environment** tab).
4. The pre-deploy step runs with the service's variables and creates the schema.
5. The backend sees real visitor IP addresses (finding 6 explains how to check).
6. A file uploaded in Admin lands on the disk and survives a redeploy.
7. Large uploads: Render's edge may impose its own request size limit, which the
   documentation does not state.
8. Whether SSH is offered for the private service in `render ssh`.
9. That the three `free` plans are offered in `frankfurt`. Render's Blueprint spec lists
   the plans but not which regions offer them. If the sync rejects one, change that
   resource's `plan`; change `region` only for all four resources together, because they
   reach each other only within one region.

## 13. Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| Frontend up, every `/api/` request 502, log shows `no resolver defined to resolve` | `NGINX_ENTRYPOINT_LOCAL_RESOLVERS` is not set or the template was not rendered | Check the three `ENV` values in `frontend/Dockerfile`. |
| Same 502, log shows the backend hostname could not be resolved | Backend not running, or `BACKEND_UPSTREAM` wrong | Compare with **Connect > Internal** on the backend. |
| Backend deploy fails in the pre-deploy step with SQLite or migration errors | `DB_*` variables missing, so no `DATABASE_URL` was built | Check the five variables in the backend's **Environment** tab. |
| Backend exits with "Production configuration checks failed" | A required secret is blank or too short | The message names the variable. |
| Backend restarts after large image uploads | Out of memory (finding 13) | Move to `1c-2g`. |
| E-mails not sent | SMTP variables missing or `SMTP_ENABLED` unset | Section 3.4. |
| Everyone shares the same login rate limit | Finding 6 | Apply the fix described there. |

## 14. Findings register

Everything found while building this Blueprint that is a defect, a security or privacy
exposure, a cost or account risk, a contradiction between sources, or an opportunity.
"Unresolved" means it needs a decision or an action from the owner.

### Security and privacy

**1. Security headers and the Content-Security-Policy are missing on HTML responses. Unresolved.**
- Found: On the VPS, Caddy adds `Referrer-Policy`, `X-Content-Type-Options`,
  `X-Frame-Options: DENY`, `Permissions-Policy` and a `Content-Security-Policy` to every
  page. On Render the pages come from the frontend's nginx, which sets only `Cache-Control`.
- Evidence: `infra/prod/Caddyfile:44-55`; `frontend/nginx/default.conf.template:24-101`
  (no security `add_header`); the backend's own headers cover API and media responses
  only (`backend/app/middleware/security.py:144-158`); Render's edge documentation lists
  no security headers (<https://render.com/docs/custom-domains>).
- Risk: The storefront pages are served without clickjacking protection, without a CSP
  and without HSTS. That is weaker than the live VPS site.
- Resolves it: Move the five header values from the Caddyfile into the nginx template.
  nginx applies `add_header` from the `server` block only to locations that define none of
  their own, so repeat them in each location that has a `Cache-Control` line, or put them
  in an `include` file. `.github/workflows/compose-smoke.yml:81-89` already rejects
  duplicate security headers, which guards that change. Not done here because this task
  had to leave the existing headers untouched.

**6. The visitor IP address seen by the backend is unverified. Unresolved until the first deploy.**
- Found: uvicorn takes the first address in `X-Forwarded-For` that is outside its trusted
  networks, reading from the right. The nginx template appends the address of Render's
  edge to that header, and the backend trusts private network ranges only.
- Evidence: uvicorn 0.54.0, `get_trusted_client_address`
  (<https://github.com/encode/uvicorn/blob/0.54.0/uvicorn/middleware/proxy_headers.py>);
  `frontend/nginx/default.conf.template:64`, `:72`; `dockerCommand` in `render.yaml`. The
  address drives login and registration rate limits (`backend/app/api/v1/auth.py:101`,
  `:117`, `:131`), payments (`backend/app/api/v1/payments.py:60`), orders
  (`backend/app/api/v1/orders.py:150`) and the audit log
  (`backend/app/middleware/security.py:136`).
- Risk: If Render's edge address is not a private one, every visitor shares a single
  address. Twenty login attempts a minute across the whole site would then lock everybody
  out, and the audit log records the wrong address.
- Resolves it: Check after the first deploy: make requests from two different networks
  and compare `client_ip` in the backend's audit log. If both show the same address,
  change lines 64 and 72 of the template to
  `proxy_set_header X-Forwarded-For $http_x_forwarded_for;`, which hands uvicorn the
  header as Render's edge set it.

**7. An admin IP allowlist based on `X-Forwarded-For` could be bypassed. Unresolved; avoid the setting.**
- Found: With `ADMIN_IP_HEADER=X-Forwarded-For` the application takes the first entry of
  the header. On the VPS Caddy sets that header. On Render it is whatever the client sent,
  extended by each proxy.
- Evidence: `backend/app/core/dependencies.py:102-110`. Render tells applications to read
  the header (<https://render.com/articles/how-render-handles-ddos-attacks>) but does not
  document whether it replaces or extends a client-supplied value.
- Risk: A client could present an allowed address and pass the allowlist.
- Resolves it: Leave `ADMIN_IP_HEADER` unset on Render. The default uses
  `request.client.host`, which cannot be forged this way.

**12. Captcha, Google sign-in, passkeys and payment callbacks are tied to hostnames. Resolved by the steps in section 8.**
- Evidence: `docs/PRODUCTION.md:134` (Turnstile hostnames);
  `backend/.env.example:208-211` (Google redirect URI); `backend/.env.example:149-150`
  (the passkey origin defaults to `FRONTEND_ORIGIN`).
- Risk: On the temporary `onrender.com` address these features fail, and each failure
  looks like a bug in the application.
- Resolves it: Keep `CAPTCHA_ENABLED` off and use authenticator-app codes for admin
  two-factor until the domain is attached. Do not register passkeys on the temporary
  address.

**19. Running the command-line tools without `DATABASE_URL` writes to a throwaway database. Resolved by step 3.4.5.**
- Evidence: `backend/app/core/config.py:38`; `backend/alembic/env.py:16`.
- Risk: `bootstrap-owner` or `export-data` does not reach Postgres. It falls back to
  `/app/adrianaart.db`, which disappears with the instance, so the owner account would
  not exist in the database.

### Data loss

**2. Media on one disk, with no off-platform backup. Unresolved.**
- Found: Product images, DAM assets and shipping labels exist only on the backend's disk.
  Render snapshots it daily and keeps snapshots for 7 days. Nothing is copied off Render.
- Evidence: `render.yaml` (`disk:`); "Media DAM is intentionally local-only"
  (`docs/PRODUCTION.md:239-253`); snapshot cadence and retention
  (<https://render.com/docs/disks>).
- Risk: A disk failure loses up to a day of uploads. Deleting the service loses
  everything. Restoring a snapshot replaces the whole disk and drops later changes.
- Resolves it: A daily copy off Render, plus the weekly snapshot and monthly restore
  drill that `docs/PRODUCTION.md` already asks for. Longer term, object storage instead
  of local media.

**3. A media job that is interrupted stays "processing". Unresolved; pre-existing.**
- Found: A job is marked `processing` before the work starts. Nothing puts a stale
  `processing` job back in the queue; the code only counts them. The worker has no signal
  handler, so a stop ends it mid-job.
- Evidence: `backend/app/services/media_dam.py:2172-2195` and `:1552-1556`; retries
  select `failed` rows only (`:2514-2526`); `backend/app/workers/media_worker.py:250-251`.
- Risk: Each backend deploy or restart can leave a job stuck until an admin retries it.
  The VPS has the same exposure for the worker container; on Render, API restarts add to
  it.
- Resolves it: Retry the job in Admin. A proper fix is to let the worker finish its
  current job on `SIGTERM`, or to re-queue jobs that have been `processing` for longer
  than `MEDIA_DAM_PROCESSING_STALE_SECONDS`. Avoid deploys while the DAM queue is busy.

**4. Free Postgres expires and has no backups. Resolved by upgrading.**
- Evidence: `render.yaml` (`plan: free`); <https://render.com/docs/free>: expires 30 days
  after creation, deleted 14 days later, 1 GB of storage, no backups.
- Risk: All orders and accounts are deleted about six weeks after creation unless the
  plan is changed.
- Resolves it: Section 3.5.

**5. Free Key Value loses the queue on restart. Resolved by upgrading, or accepted.**
- Evidence: <https://render.com/docs/key-value>: "Data persistence is not available for
  free Key Value instances." The worker reads queued jobs from the database only when
  Redis is not configured (`backend/app/workers/media_worker.py:166-176`).
- Risk: After a Key Value restart, jobs stay `queued` in the database and are never
  picked up.
- Resolves it: `plan: 256mb` for the Key Value, or retry the jobs in Admin.

### Behaviour that differs from the VPS

**8. A variable backend address needs a `resolver` line. Resolved in this change; not yet run on nginx.**
- Evidence: <https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_pass>; the
  `resolver` directive has no default; `frontend/nginx/default.conf.template:13`.
- Risk if missing: Every `/api/` and `/media/` request returns 502 while the static site
  keeps working.
- Resolves it: In place. The Docker Compose smoke check in CI covers it, because its
  browser tests call the API through nginx.

**9. The backend sees `http` as the request scheme. No impact found.**
- Evidence: `frontend/nginx/default.conf.template:65`, `:73` send
  `X-Forwarded-Proto $scheme`, which is `http` because Render terminates TLS
  (<https://render.com/docs/web-services>).
- Risk: None today. Links are built from `FRONTEND_ORIGIN`
  (`backend/app/services/email.py:383`, `backend/app/api/v1/orders.py:4313`) and cookies
  use `SECURE_COOKIES`. Code that later builds URLs from the request would produce
  `http://` links.
- Resolves it: Nothing now. If needed, pass Render's header through as in finding 6.

**10. The nginx limits now apply to production. Unresolved; verify.**
- Found: The nginx configuration was written for local stacks, where Caddy handles
  production traffic. On Render it is the public entry point.
- Evidence: `frontend/nginx/default.conf.template:56-60`: 10 MB for all requests except
  five admin upload routes, which allow 512 MB.
- Risk: An upload route that works on the VPS but is not in that list is rejected with
  HTTP 413 on Render.
- Resolves it: Try each admin upload flow on Render. Add missing routes on line 59.

**11. Responses are not compressed. Unresolved.**
- Evidence: `infra/prod/Caddyfile:13` (`encode zstd gzip`); the template has no `gzip`.
- Risk: Larger pages and bundles, so a slower first load and more outbound traffic, which
  is billed.
- Resolves it: Check whether Render's edge compresses. If it does not, enable `gzip` in
  the template.

**13. The API and the media worker share 512 MB. Unresolved; watch for it.**
- Evidence: `render.yaml` (`plan: 0.5c-512mb`, `RUN_MEDIA_WORKER_IN_PROCESS=1`); uploads
  may be up to 512 MB and images up to 40 megapixels (`backend/app/core/config.py:156-159`).
- Risk: A large image job can exhaust memory. By design (section 5) the container then
  restarts, which interrupts the API for a moment.
- Resolves it: `plan: 1c-2g` if the backend restarts after uploads.

**14. Each backend deploy interrupts the site. Accepted.**
- Evidence: <https://render.com/docs/disks>: a disk disables zero-downtime deploys and the
  instance swap takes a few seconds.
- Resolves it: Deploy at quiet hours, or keep auto-deploy off (section 4).

**16. Deploy behaviour differs from the VPS. Information.**
- Every push to the branch deploys both services by default
  (<https://render.com/docs/deploys>). The VPS uses a manual promote.
- Migrations run before the new code, so the old code briefly runs on the new schema.
  Additive migrations are safe.
- Resolves it: `autoDeployTrigger: 'off'` for manual control.

**20. The `onrender.com` address keeps working after the cutover. Resolved by `renderSubdomainPolicy`.**
- Evidence: <https://render.com/docs/custom-domains>: "Services with a custom domain also
  keep their `onrender.com` subdomain."
- Risk: A second public address for the shop. The sitemap uses `FRONTEND_ORIGIN`, so
  search engines are pointed to the right one, but cookies and passkeys are per host.
- Resolves it: Section 8, step 6.

### Configuration and cost

**15. `FRONTEND_ORIGIN` is an educated guess until the first sync. Resolved by step 3.4.2.**
- Evidence: `render.yaml`. Render derives the subdomain from the service name
  (<https://render.com/docs/web-services>) and may add a suffix.
- Risk: Wrong links in e-mail and in the sitemap, and passkeys bound to the wrong host.

**17. On the VPS, the media worker container runs migrations on its own. Pre-existing; contradicts the documentation.**
- Found: The VPS worker container does not set `RUN_DB_MIGRATIONS`, so the entrypoint's
  default applies and it runs `alembic upgrade head` whenever it starts, while
  `deploy.sh` also runs migrations explicitly.
- Evidence: `infra/prod/docker-compose.yml:96-129` (no `RUN_DB_MIGRATIONS`) against
  `:66` for the backend and `infra/docker-compose.yml:96` for the dev worker;
  `docs/PRODUCTION.md:169-181` says migrations are executed explicitly.
- Risk: On a deploy that adds a migration, two migration runs can overlap and one fails.
  A worker restart also runs migrations.
- Resolves it: Add `RUN_DB_MIGRATIONS: "0"` to the VPS worker. Not changed here because
  it touches the live VPS stack.

**18. Secrets are prompted once, and blank values can crash the application. Information.**
- Evidence: <https://render.com/docs/blueprint-spec> ("Render prompts for these values
  only during the initial Blueprint creation"); `backend/app/core/config.py:168-173`.
- Resolves it: Add later secrets in the Dashboard. For this reason the SMTP block is
  documented in step 3.4.6 instead of being in the Blueprint.

**21. Outbound traffic beyond 5 GB per month is billed. Unresolved; monitor.**
- Evidence: <https://render.com/pricing> (Hobby plan: 5 GB included, then $0.15 per GB);
  <https://render.com/docs/free>: without a payment method, exceeding the allowance
  suspends the free services for the rest of the month.
- Risk: A storefront that serves product images from the backend uses more traffic than
  a mostly static site.
- Resolves it: Watch usage in the first month. Consider a CDN or object storage for
  images.

### Functionality missing on Render

**22. Pages are not server-rendered on Render. Unresolved; decide before the cutover.**
- Found: On the VPS, every request that is not `/api/*`, `/media/*`, robots or sitemap
  goes to the SSR server. The Blueprint has no SSR service, so nginx serves the static
  browser build and pages render in the browser.
- Evidence: `infra/prod/Caddyfile:44-55`; `frontend/src/app/app.config.server.ts` calls
  `provideServerRendering()`; the request table in section 1; `frontend/Dockerfile.ssr:20`
  bakes `http://backend:8000` into `SSR_API_BASE_URL`.
- Risk: Crawlers that do not run JavaScript receive an empty shell, the first paint is
  slower, and whatever HTML the SSR server produces today is missing. For a storefront
  that is a step back in search visibility compared with the live site.
- Resolves it: Before `momentstudio.ro` is pointed at Render, either add the SSR image as
  a second service and route page requests to it from the nginx template (it needs the
  same `BACKEND_UPSTREAM` treatment for `SSR_API_BASE_URL`), or record that client-side
  rendering was chosen on purpose.

No other account or Terms-of-Service risk was found beyond the billing items in findings
4, 13 and 21.
