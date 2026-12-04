# AGENTS.md

Self-hosted algorithmic crypto trading platform (DepthSight) — FastAPI + async
Python trading bot, React/Vite frontend, Docker Compose on Elestio.

## Setup commands

- Install deps: `pip install -r requirements.txt` · `cd frontend && npm install`
- Test:         `python -m pytest tests/`
- Frontend:     `cd frontend && npm run lint` · `npm run build`
- Migrations:   `alembic upgrade head`

There is no Python linter configured. `pytest.ini` sets `pythonpath = .` and
`asyncio_mode = auto` (use bare `async def` tests, no `@pytest.mark.asyncio`).

## Project layout

- `api/` — FastAPI routers, schemas, Pydantic models, auth, onboarding
- `bot_module/` — trading core: `controller.py` (orchestration), `risk_manager.py`, `paper_executor.py`, `exchanges/` (ccxt adapters + factory), `data_consumer.py`, `strategy.py`
- `market_data_service.py` — standalone OKX market-data WebSocket service
- `bot_runner.py` — process entrypoint; spawns a `TradingController` per user
- `alembic/` — DB migrations · `tests/` — pytest · `frontend/` — Vite/React/TS
- `infra/`, `ops/`, `scripts/` — deployment and ops tooling · `pwa/` — installable web app
- `slack_agent/` — separate app, NOT imported by the trading path

## Architecture invariants

- **Redis 2 containers with ACL users** (`depthsight_redis`, `depthsight_redis_market`),
  both `default OFF`. Auth needs `--user <name> -a $PW`; a bare `-a` gives `WRONGPASS`.
  Auth with the *connecting client's* password, not `redis-server`'s env.
- **`_testnet` suffix on an exchange id is the single source of truth** for sandbox
  mode, shared by frontend, `exchanges/factory.py` and the executors. Do not add a
  parallel `is_testnet` flag.
- **`create_exchange_executor` is shared by 4+ call sites.** A guard added for the
  trading path must be checked against the public market-data path, which builds
  executors with *empty* credentials.
- **When a predicate is duplicated across functions, all copies must handle the
  same special cases.** `_update_monitored_symbols()` treats a hardcoded
  `config_data["symbol"]` as always-required (it drives the subscription); the
  SignalCheck matcher must agree, or strategies subscribe and never match.
- **`dict.get(k, {})` does not protect against a null value** — it returns `None`
  when the key exists with a null value. Use `get(k) or {}`.
- **Guards on real-money paths must fail in the same direction as the thing they
  guard.** If unrecognised input means "live executor" downstream, it must mean
  "live and tightly capped" upstream. Prefer `if mode == "paper": <loose>` over
  `if mode == "live": <tight>`.
- **A filter chain needs a logged `else`.** An `if/elif` with no `else` silently
  discards instances. Aggregate "nothing matched" logs must name per-item reasons.
- **A live task is not a working task.** A coroutine blocked in `await socket.read()`
  is alive and not `done()`, and delivering nothing. Never gate recovery on task
  *liveness* — gate it on **ownership**: `entry.get("task") is asyncio.current_task()`.
  A liveness check evaluated from inside the task itself is never false, so the
  recovery path silently becomes dead code. See `AGENTS.md` history for the commit
  where a self-heal shipped, passed its tests, and could never execute.
- **Two things failing at the same instant are one cause, not two coincidences.**
  Check the timestamps before blaming an upstream dependency. A ccxt client comes
  from `executor._exchange_pro`, so **one socket serves every stream on that
  executor** — any code that closes it to force a reconnect kills all of them
  silently. Recycled shared resources need a generation counter so every holder
  notices and re-subscribes.
- **Anything that always reports OK is worse than nothing** — it converts "I don't
  know" into "it's fine", and sends the user hunting for a cause that does not
  exist. Health endpoints must be able to go red, must say *why*, and must
  distinguish `unknown`/`idle` from healthy. See `api/routes/diagnostics.py`.
- **Strategies auto-rehydrate on bot restart.** Do not tell users to manually
  restart strategies after a deploy — verify the automatic path first.

## Trading safety rules

- **Testnet first, always. Never create a mainnet OKX key without explicit approval.**
- API keys are **Trade-only. Never Withdraw.**
- Never log or commit credentials; never paste them into chat.
- Paper trading must model the failure modes that lose money: liquidation, funding,
  commission, slippage. A demo that cannot fail the way reality fails is misleading.
- A guard that silently disables a risk control (blacklist, stop-loss, emergency
  stop) is itself a critical bug — fail closed and log loudly.

## Deploying to Elestio

The maintainer has no SSH; they paste into the Elestio web terminal.

```bash
set -e
cd /opt/app/depthsight
git config --global url."https://github.com/".insteadOf "git@github.com:"
git remote set-url origin https://github.com/DiverseInc/DepthSight.git
git pull origin main
git log -1 --oneline          # MUST show the expected commit, else the pull no-opped
PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)   # validates the commit; REFUSES a dirty checkout; writes NOTHING
export PUBLISH_COMMIT                                                  # a SEPARATE line: `export X=$(cmd)` returns 0 whatever cmd returned, so under `set -e` a refused stamp would NOT stop the sequence
docker compose build --no-cache mcp-memory api websocket bot market_data celery_worker frontend pwa ops
docker compose up -d --no-deps mcp-memory api websocket bot market_data celery_worker frontend pwa ops
docker compose up -d --no-deps --force-recreate api   # the stamp lives in the api's environment
docker compose restart caddy                           # caddy.config is bind-mounted; caddy reads it only at startup
docker compose exec -T api printenv DEPLOYED_COMMIT || echo "STAMP NOT READABLE -- CHECK IT"
```

- **The sequence FAILS FAST (`set -e`), and that is not a style choice.** The
  stamp is TAKEN BEFORE the build, so if the build fails and the sequence
  carries on anyway, `--force-recreate api` re-creates the api from the OLD
  image with the NEW stamp already in its environment: the running service
  would then publish a commit whose code it is not running, and the offer at
  `/source` would name an archive that is not the running build. With
  `set -e` the FIRST failed step stops the sequence and nothing after it
  runs. MEASURED 2026-11-11 on this box: `set -e` DOES exit an INTERACTIVE
  shell (which is what the Elestio web terminal is), so the guard holds
  whether the block is pasted whole or one line at a time.
- **The last line reads the stamp back out of the RUNNING container.** It is
  the value the service publishes as the `commit` field of
  `GET /api/v1/status`, and it is what the offer points a reader at. Print it
  and compare it with `git rev-parse HEAD`: they must be the same commit.
- **`deploy.sh` is NOT the Elestio deploy path, but it IS a deploy path of
  THIS repository.** It is the one-click installer, inherited from upstream
  and CHANGED by this fork: it clones
  `https://github.com/DiverseInc/DepthSight.git` (`deploy.sh:98`) into
  `/opt/depthsight` and refuses to go on if the checkout is not this fork
  (`deploy.sh:114-118`, `deploy.sh:136-140`), so a fresh install gets THIS
  repository's code and not upstream's. MEASURED 2026-12-04: the bullet
  that used to say it clones `DepthSight-Pro/DepthSight` was FALSE, and a
  false bullet about which repository a path deploys is a false bullet about
  which paths have to export the stamp.
  So the paths that deploy this repository are: the Elestio CI/CD pipeline
  (the post-deploy hook), the MANUAL sequence above, `update.sh` (which the
  installer's cron runs), `deploy.sh`'s own first install, and the two
  DOCUMENTED host commands that deploy this repository by hand (README.md's
  "Manual / Local Docker" block and ops/README.md's ops sidecar deploy).
  Three of them EXPORT the stamp and three publish NO commit:
  - EXPORTS it, so the api publishes the commit: the Elestio CI/CD pipeline
    (the post-deploy hook, `ops/scripts/publish_deployed_commit.sh`), the
    MANUAL sequence above, and `update.sh`. README.md's "Manual Update via
    CLI" block (`sudo bash /opt/depthsight/update.sh`, README.md:237-238)
    runs `update.sh`, so it is that SAME path and not a seventh one;
  - publishes NO commit: `deploy.sh`'s own first install (the compose call
    at `deploy.sh:270`), README.md's "Manual / Local Docker" block (`cp
    .env.example .env` then `docker compose up -d --build`,
    README.md:243-246), and ops/README.md's ops sidecar deploy (`docker
    compose build ops` then `docker compose up -d ops`,
    ops/README.md:19-23). None of the three exports `PUBLISH_COMMIT`, so
    compose resolves `DEPLOYED_COMMIT=${PUBLISH_COMMIT:-}` to the empty
    string and the api publishes NO commit -- no commit rather than a wrong
    commit. `deploy.sh`'s first install is NOT excluded because the checkout
    does not exist yet: it clones the repository at `deploy.sh:123` and runs
    compose at `deploy.sh:270`, so the checkout DOES exist -- a fresh clone
    of `main` whose only addition is the gitignored `.env` -- and the stamp
    script would have accepted it. That path simply never asks for the
    stamp.
  A host deployed from this repository runs THIS repository's `update.sh`,
  whose stamp refuses unless the DECLARED origin is this repository's
  public one (`ops/scripts/record_deployed_commit.sh:156-212`).

- **`bash ops/scripts/record_deployed_commit.sh --print` is not optional.** It
  validates the commit and REFUSES a dirty checkout, and it WRITES NOTHING:
  the validated commit is exported into the shell as `PUBLISH_COMMIT`, and
  Compose hands it to the `api` service through its `environment:` list
  (`docker-compose.yml`: `DEPLOYED_COMMIT=${PUBLISH_COMMIT:-}`). The running
  service publishes it as the `commit` field of `GET /api/v1/status`, and the
  AGPL-3.0 section 13 offer at `/source` points a reader at the archive of
  exactly that commit. **Run it AFTER the pull and BEFORE the build**: the
  value travels with the container, so a failed build leaves the old
  container reporting the old commit, which is the truth.
- **The api's published commit comes from the SHELL and from nowhere else,
  and that is load bearing.** MEASURED 2026-12-04 with `docker compose
  config`: Compose resolves an interpolated `${VAR}` from the shell
  environment FIRST and from the project `.env` file SECOND, and
  `environment:` beats `env_file:` for the same key. So:
  - a stamp left in `.env` would be picked up by a later deploy that does
    not set the variable -- the api would then publish a commit it is NOT
    running, which is the one promise the offer must not break;
  - the variable that is interpolated is `PUBLISH_COMMIT`, a name NO deploy
    path writes into `.env`, so the stale-file answer cannot even be
    produced. MEASURED: with `DEPLOYED_COMMIT=old` sitting in `.env`, the
    api's resolved environment is `DEPLOYED_COMMIT: ""` when the entry
    reads `${PUBLISH_COMMIT:-}`, and the stale `old` when it reads
    `${DEPLOYED_COMMIT:-}`;
  - and no deploy path leaves a stamp in `.env` any more: the manual path
    exports the commit, the automatic path (the pipeline hook) never
    touches `.env`, and `update.sh` asks the stamp script for the commit
    (`--print`, which writes nothing) and exports it as well.
- **The `api` service is ALWAYS recreated, even when nothing in it changed.**
  A container's environment is fixed when the container is CREATED, so a
  container that is left running keeps the environment it was created with.
  On a bot-only deploy the `api` would otherwise keep publishing the PREVIOUS
  commit while the `bot` already runs the new code -- and the archive the
  offer points at would not contain the running bot. `--force-recreate`
  rebuilds nothing; it re-creates the container so it picks up the stamp that
  was just exported into the environment.
- **The deployment has to be ONE COMMIT, so the service list is explicit.**
  The AGPL-3.0 section 13 offer names ONE commit — the `commit` field of
  `GET /api/v1/status` — and promises that its archive is the exact tree of
  the running build. That promise is only true when the WHOLE deployment is
  that one commit, so a placeholder for "the services that changed" is not
  allowed here. Six services build from the ROOT context (`docker-compose.yml`:
  `mcp-memory`, `api`, `websocket`, `bot`, `market_data`, `celery_worker`)
  and the `api` IMPORTS `bot_module` (`api/depthsight_api.py`), so on a
  `bot_module/` change a deploy that rebuilds only `bot` leaves the api,
  the market-data service, the celery worker and the mcp-memory server
  running the OLD code while the api publishes the NEW commit — and the
  archive the offer names does not contain the code those services are
  running. `frontend`, `pwa` and `ops` build from their own contexts and
  are rebuilt from that same commit. Rebuilding everything is slower; a
  deployment on two commits is a broken promise.
- **`caddy` is ALWAYS restarted.** `caddy.config` is bind-mounted
  (`docker-compose.yml:283`), and caddy reads its Caddyfile only at startup,
  so `docker compose up -d` does not activate a changed route. `frontend/` is
  bind-mounted too (`docker-compose.yml:289`), so `welcome.html` goes live the
  moment the pull lands. Without the restart the site advertises the source
  offer while `/source` still falls through to the app shell. It is restarted
  LAST on purpose: the route appears at the same moment the published commit
  becomes correct, never before.
- It also **refuses to continue when the checkout is not the committed tree**
  (a modified or untracked file). The image is built from the Docker build
  context while the published source is the committed tree, so a dirty
  checkout would put code in the running containers that is not in the
  published source. It deletes nothing — it prints the offending paths and
  stops. Park them with `git stash -u` and deploy again.

- Services built from THIS repository: `mcp-memory api websocket bot
  market_data celery_worker frontend pwa ops`; infra is `postgres redis
  redis-market caddy`. **The deploy rebuilds and re-creates every service
  in that first list, and the list is written out on purpose.**
- `update.sh` (the auto-updater the cron runs) accepts BOTH install
  locations: `/opt/app/depthsight` and `/opt/depthsight`, the latter being
  where the one-click `deploy.sh` installer clones the project. If neither
  exists it stops and names both paths it looked at.
- The SSH remote resets between sessions; the `insteadOf` rewrite in step 2 is the
  permanent fix. Run it first, every time.
- `docker compose up -d` will NOT recreate a container for a bind-mounted file's
  changed *contents*; use `docker compose restart <svc>` in that case.
- Health check: `docker compose ps` (all ages should match, no crash loop), then
  the service log. Strategies rehydrate automatically within ~30s.

### The AUTOMATIC deploy (the Elestio CI/CD pipeline)

The pipeline's own build does **not** run the stamp script, so a pipeline
deploy has to publish the commit itself. The pipeline runs this as its
**post-deploy hook**:

```bash
cd /opt/app/depthsight && bash ops/scripts/publish_deployed_commit.sh; exit 0
```

- **The hook must never fail the deploy.** That is what the `; exit 0` is
  for: a stamp that cannot be published is a metadata problem, and the site
  must not go down for it. The refusal stays visible in the build log.
- **The hook never writes `.env`.** MEASURED on this host: Elestio OWNS
  `.env`, and when a lifecycle hook changes that file, Elestio takes its
  "Creating .env file" path and dies on its own `chmod -i` (GNU chmod:
  "unexpected argument '-i' found") — the build failed in 6–7 seconds, three
  times in a row. The commit is handed to the api through the compose
  environment instead (`docker-compose.yml`: `DEPLOYED_COMMIT=${PUBLISH_COMMIT:-}`),
  and the script reads the value back out of the RUNNING container before it
  reports success.
- **The commit is computed, never stored.** The script asks the one stamp
  implementation for the commit (`--print`, which runs every refusal and
  writes nothing), exports it as `PUBLISH_COMMIT`, re-creates ONLY the `api`
  and `ops` containers, and reads the value back out of the running api. If
  the hook does not run at all, the api publishes NO commit — the truth — instead of a
  stale one that would name an archive the service is not running. **That
  holds by construction, not by circumstance** (see the bullet above): the
  variable the compose file interpolates is `PUBLISH_COMMIT`, a name nothing
  writes into `.env`, and `environment:` beats `env_file:` — MEASURED
  2026-12-04, a stale `DEPLOYED_COMMIT=old` sitting in `.env` resolves to
  `DEPLOYED_COMMIT: ""` for the api.
- **The api is re-created a second time on purpose.** The pipeline's own
  deploy re-creates every container, and the value is only known after it.
  Re-creating two containers with the value in their environment is what
  makes the running service able to publish it.

## Testing instructions

- Unit tests: `python -m pytest tests/` (CI runs exactly this on push/PR to
  `main`/`master`/`dev`). The frontend has no test suite.
- **Verify against the real function, not a reimplementation.** Bind it to a stub
  `self` (`Real.method.__get__(stub)`); mind `@staticmethod` — binding passes `self`
  as a spurious arg. A copied implementation tests the copy.
- **Cross-check closed-form math against an independent derivation** (e.g. a
  bisection solve), never against itself.
- Read the real call path before writing a stub — guessed command keys, payload
  field names and container types produce confident false failures.
- Prefer extracting a pure helper out of a large method so the rules are testable.

## PR & commit conventions

- Default branch is `main`. Never force-push it.
- Conventional commits (`fix:`, `feat:`, `docs:`, `refactor:`). In the body,
  state the root cause, the evidence, and the verification performed.
- Never amend or force-push a commit that may already be deployed.

## Security

- Never commit secrets — `.env` is gitignored.
- Do not modify or redirect the `diverseinc.net` / `diverseindustriesinc.com` domains without the owner's explicit approval.
  - Owner decision 2026-11-19: `diverseinc.net` is a permanent redirect to `https://diverseindustriesinc.com` (Vercel project `diverseinc-redirect`, `prj_WJqtTapDlO3ACvx4lXKOUwIJlw1W`). `diverseindustriesinc.com` and `www.diverseindustriesinc.com` serve the corporate site (project `diverseindustriesinc`, `prj_pyfte6anTlCigqW06TBPoWPr06nw`).
  - The two must never serve identical content again. On 2026-10-14 a 71-second window re-pointed `diverseinc.net` off the redirect onto the corporate build and left an orphan duplicate project behind; that is the damage the current split prevents.
  - Any future change to a domain, alias, or project ownership on these properties: write the exact rollback command down first, change one thing, verify it live immediately, and confirm the rollback target is still READY. The alias is what routes - removing it makes the host 404.
