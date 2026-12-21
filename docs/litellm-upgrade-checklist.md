# LiteLLM Upgrade and Runtime Verification Checklist

Reference specification and operator runbook for validating new upstream LiteLLM releases (`ghcr.io/berriai/litellm:main-stable` or a pinned tag) against this repository's zero-fork deployment architecture.

Baseline verified by this document (Phase 1 offline and Phases 2–4 live verified): upstream `ghcr.io/berriai/litellm:main-stable` (`v1.114.2`, `sha256:bbd6a42197374609fba9da8ca2e4a48d96cae2c60662d94ecd4627fe3481bec3`, Python `3.13.18`), standalone callback module `configs/litellm/tamntlib_hooks.py`, CLIProxyAPI v8 (`v8.1.32`), and the `service-tier-sync` plugin (`v0.2.0`).

Authoring or reading this checklist does not grant execution, sync, or deployment authority. Keep live mutations separate and explicitly authorized.

## 1. Finalized Zero-Fork Architecture

LiteLLM runs the official upstream image directly with no fork, custom image build, or ingress sidecar. All custom proxy behavior lives in `configs/litellm/tamntlib_hooks.py`, mounted into the container at `/app/tamntlib_hooks.py` via the content-addressed Docker config `llmproxy_litellm-hooks-py-<12-hex-sha256>`.

### Callback order (`configs/litellm/bootstrap.yaml`)

Keep the callback order below intact. Moving a hook changes policy enforcement and fallback behavior.

| Order | Callback | Purpose and critical invariant |
|---|---|---|
| 1 | `s3_v2` | Cold-storage logging. |
| 2 | `tamntlib_hooks.client_restriction` | Enforces `MODEL_CLIENT_RESTRICTIONS` on the original client-requested model (`proxy_server_request.client_requested_model` / request body `model`, before alias rewrite) and the HTTP `User-Agent` header. Never trusts `metadata.user_agent`. Direct `a-*` and `o-*` models are not client-UA restricted; access to them is gated by Access Groups. |
| 3 | `tamntlib_hooks.endpoint_routing` | Enforces `ANTHROPIC_ONLY_MODELS` (`a-*,claude-*` -> `/v1/messages` only) and `OPENAI_ONLY_MODELS` (`o-*,gpt-*` -> OpenAI chat, responses, responses websocket, responses compaction, and image endpoints only). Checks requested names, alias targets, deployment IDs, and comma-separated batch models. |
| 4 | `tamntlib_hooks.alias_router` | Resolves `router_settings.model_group_alias` (including hidden `*` wildcard aliases) to the target model group before Router dispatch so LiteLLM `fallbacks` still fire. Precedence is exact match, then most-specific wildcard (most literal characters, fewest wildcards, declaration order), then broad wildcard. |
| 5 | `tamntlib_hooks.fast_mode` | Registers Anthropic fast-mode pricing and `supports_speed` in `litellm.model_cost`, and locks configured `litellm_params.speed` / `litellm_params.service_tier` against client overrides. |
| 6 | `tamntlib_hooks.client_user_agent` | Opt-in (`LITELLM_FORWARD_CLIENT_USER_AGENT=true`) request-local `User-Agent` forwarding with CRLF stripping; never mutates global `litellm.headers`. |
| 7 | `tamntlib_hooks.no_retry_errors` | Short-circuits LiteLLM retries, `order` failovers, and `fallbacks` when an upstream error matches `LITELLM_NO_RETRY_ERRORS` (default: HTTP 400 `cyber_policy` / `possible cybersecurity risk`; `"[]"` disables; malformed JSON logs at `ERROR` and falls back to default). `match` is case-insensitive substring; `match_regex` is case-sensitive regex; omit `status` when matching non-`cyber_policy` OpenAI Responses SSE error frames (mapped to `500` by LiteLLM). Works alongside native `router_settings.content_policy_fallbacks: [{"*": []}]`. |

Retired legacy components that must remain absent:

- No `vision_router` hook and no `LITELLM_VISION_MODEL_ROUTER_MODELS` environment variable.
- No cross-protocol aliases (`openai/claude-*` or `anthropic/gpt-*`).
- No `tool-schema-repair` plugin on CLIProxyAPI.

### Router cooldown configuration (`configs/litellm/bootstrap.yaml`)

- `router_settings.disable_cooldowns: true` must stay in `configs/litellm/bootstrap.yaml`, not only in the database (`POST /config/update`).
- In LiteLLM `v1.113.x`–`v1.114.x` (verified through `v1.114.2`), `proxy_config.load_config()` builds `litellm.Router.from_config(...)` before `prisma_client` connects, and `disable_cooldowns` is outside `RUNTIME_UPDATABLE_ROUTER_SETTINGS`. A DB-only `disable_cooldowns: true` therefore shows up in `GET /router/settings` (`source: "db"`) but is silently ignored on startup and reloads, letting upstream `Retry-After` headers put deployments into multi-day cooldowns even when `cooldown_time: 0`.
- Declaring `router_settings.disable_cooldowns: true` in `bootstrap.yaml` assigns `source: "config"` to `disable_cooldowns` alone, preserves DB ownership for all other `router_settings` (`model_group_alias`, `fallbacks`, `cooldown_time`), and remains compatible with `scripts/litellm/config_sync.py` (`SettingsStore.rejected_writes` permits same-value writes).

### Model variants, vision routing, fallbacks, and access groups

Defined in `configs/litellm/config.json`:

- **Provider-level `model_variants` only:** Interface-level `model_variants` is rejected fail-closed by `config_generate.py` and `config.schema.json`.
  - `base`: `""` (`order: 1`, `supports_vision: false`) and `"-vision"` (`model_names: "$base"`, `order: 2`, `supports_vision: true`).
  - `tier` (`$extends: "base"`): adds `"-fast"` (`alias_suffix: "-fast"`, `order: 1`, `supports_vision: false`) and `"-vision-fast"` (`model_names: "$base-fast"`, `order: 2`, `supports_vision: true`). Keep the `-vision-fast` suffix ordering (not `-fast-vision`).
  - `anthropic-tier` (`$extends: "tier"`): sets `litellm_params.speed: "fast"` on `-fast` and `-vision-fast`.
  - `openai-tier` (`$extends: "tier"`): sets `litellm_params.service_tier: "priority"` on `-fast` and `-vision-fast`.
- **Native vision routing:** Text and vision deployments share the same `model_name` (for example `a-1` or `a-1-fast`). LiteLLM picks `order: 1` for text-only requests and `order: 2` when image content (including Anthropic `tool_result` image blocks) is present.
- **Fallbacks:** `a-fallback` and `o-fallback` use `variants: "base"` (no `-fast` fallback deployments). Both normal and `-fast` groups (`a-1..a-3`, `a-1-fast..a-3-fast` -> `a-fallback`; `o-1..o-3`, `o-1-fast..o-3-fast` -> `o-fallback`) fall back to standard fallback groups with `general_settings.enforce_fallback_model_access: false`. `router_settings.content_policy_fallbacks: [{"*": []}]` natively disables retries, `order` failovers, and cross-group fallbacks for `ContentPolicyViolationError` (such as OpenAI `cyber_policy`).
- **Access Group `General`:** Exposes `claude-*`, `$aliases:claude-*` (all visible exact and `-fast` aliases), `gpt-*`, `$aliases:gpt-*`, `gpt-image-2.6-flare`, `gpt-image-2.6-sunburst`, and `codex-auto-review`. Full-access keys retain direct `a-*` and `o-*` access.

## 2. Fast-Mode Pricing, Reloads, and Client Edge Cases

Core behaviors below were verified live against the `v1.114.2` baseline in Phases 2–4 (Phase 4 cases 1–14, including `POST /v1/responses/compact` policy gates and OpenAI alias routing up to upstream `404`). Remaining edge cases — `compact_responses` tier-locking and billing while the current upstream returns `404`, `scheduled_pricing` cloning and due-date activation, secondary-field reload diffs, late-arriving `base_model` auto-registration transitions, upstream `usage.speed: "standard"` 1x downgrades, and `/v1/chat/completions`, `_aresponses_websocket`, `ultrafast`/`flex`, and mixed-group edge cases — are covered by the Phase 1 offline runtime test suite (`tests/test_tamntlib_hooks.py`) inside the `v1.114.2` image. Re-verify both Phase 1 and Phases 2–4 whenever upgrading LiteLLM or CLIProxyAPI.

### `LITELLM_DROP_PARAMS=True` and Anthropic `/v1/messages` pricing (`a-0..a-3`, `a-*-fast`)

- `llmproxy.yaml` keeps `LITELLM_DROP_PARAMS=True`. Under this setting, LiteLLM's Anthropic request transformer checks `AnthropicModelInfo._get_exact_model_capability(bare_model, "supports_speed")` against the exact bare key in `litellm.model_cost` (for example `a-3`, `a-3-fast`, `a-3-vision-fast`). Without `supports_speed: true` on those keys, LiteLLM silently strips `speed: "fast"`.
- Because `a-*` deployments route through Codex/GPT pricing via `model_info.base_model: "anthropic/gpt-*"`, `FastModeHook.sync_from_router()` clones each source `gpt-*` pricing row into `anthropic/gpt-*`, `<bare-model>`, and `anthropic/<bare-model>` with `litellm_provider: "anthropic"`, `supports_speed: true`, `supports_fast_mode: true`, and `provider_specific_entry: {"fast": 2}`.
- Expected billing on `/v1/messages` (both streaming and non-streaming):
  - `a-3` without `speed` -> 1x.
  - `a-3` with client `speed: "fast"` -> forwards `speed: "fast"` and `anthropic-beta: fast-mode-2026-02-01`, bills **2x** even when CPA omits `usage.speed`.
  - `a-3-fast` with no `speed` or with client `speed: "fast"` -> bills **2x** (idempotent, never 4x).
  - `a-3-fast` with client `speed: "standard"` (top-level or inside `extra_body`) -> `FastModeHook` overrides back to `"fast"` and strips `extra_body.speed`, billing **2x** so clients cannot trigger 2x upstream quota burn while paying 1x.
  - Upstream downgrade returning `usage.speed: "standard"` -> LiteLLM bills 1x.

### OpenAI `/v1/chat/completions` and `/v1/responses` pricing (`o-0..o-3`, `o-*-fast`)

- LiteLLM bills OpenAI fast mode strictly from `service_tier: "priority"` (2x), not Anthropic `speed: "fast"`.
- **Required CPA plugin (`service-tier-sync` `v0.2.0`):** Upstream Codex responses frequently omit `service_tier` or return `"default"` / `null` even when priority was requested, causing LiteLLM to bill 1x. CPA must load `service-tier-sync` (`enabled: true`, `priority_models: ["*-fast"]`) from the `tamntlib/cpa-plugins` store `registry.json` so non-stream and SSE responses returning `"default"`, `null`, or missing `service_tier` are rewritten to `"priority"` when priority/fast was requested or the model matches `*-fast`.
- CPA `requests.payload.override` forces `service_tier: priority` (`codex`) and `speed: fast` (`claude`) for `a-*-fast` and `o-*-fast`.
- `FastModeHook` locks `service_tier: "priority"` on `o-*-fast` (and strips `extra_body.service_tier`) across `/v1/chat/completions`, `/v1/responses`, `/v1/responses/compact`, and `_aresponses_websocket`. This blocks both under-billing (`flex`, `default`, `standard`, `auto`) and accidental 3x over-billing (`ultrafast`).
- Normal `o-*` groups preserve client-sent `service_tier` (`flex` -> 0.5x, `priority` -> 2x). Mixed groups (where only some deployments declare a tier) also preserve client-sent values.

### Price data reload (`POST /reload/model_cost_map`, `scheduled_pricing`, and startup refresh)

- `FastModeHook` registers entries with `litellm.register_model(..., persist_across_reloads=True)`. During a catalog reload (`refetch_model_cost_map` -> `adopt_model_cost_map` -> `reapply_runtime_model_cost_registrations`), LiteLLM replays those entries onto the new `litellm.model_cost` table so `anthropic/gpt-*` and `a-*` are never dropped.
- Right after reload, replayed entries temporarily keep their pre-reload snapshot until the next `/v1/messages` request. On that request, `FastModeHook.sync_from_router()` compares the full `source_row` snapshot (covering all pricing, capability, and `scheduled_pricing` fields, including `cache_read_input_token_cost` and tiered fields), checks that every landed key still has `supports_speed is True`, and re-registers updated prices before the request is billed.
- Starting in `v1.114.x`, LiteLLM supports `scheduled_pricing` entries on cost-map rows (for example, `gpt-6.2-sol` carries `scheduled_pricing` in the remote cost map rather than `v1.114.2`'s bundled backup), and `FastModeHook` preserves `scheduled_pricing` verbatim on cloned `anthropic/*` / `a-*` rows.
- In `v1.114.2`, `gpt-6.3-astra` (`a-0` / `o-0`) is absent from the image's bundled `model_prices_and_context_window_backup.json` and is loaded by LiteLLM's startup background remote cost-map fetch (`BerriAI/litellm:main`). Do not enable `LITELLM_LOCAL_MODEL_COST_MAP=True`; once the remote map installs, `FastModeHook.sync_from_router()` automatically detects `gpt-6.3-astra` on the next `/v1/messages` request and registers `a-0` / `a-0-fast` fast-mode pricing.

### Spend tracking and `use_spend_logs_ledger` (`v1.113.5+` / `v1.114.x`)

- Since `v1.113.5` / `v1.114.0` (#58604), leaving `general_settings.use_spend_logs_ledger` unset routes ordinary Python-served requests through the in-memory spend queues flushed every `proxy_batch_write_at` (`60` seconds) rather than `LiteLLM_SpendLogDelivery`, while #55313 ensures `spend_logs_metadata_fields.exclude: [model_map_information]` continues recording spend cleanly. Keep Phase 4 case 14 (`LiteLLM_SpendLogs` verification after 60s) mandatory on every upgrade.

### Claude Code CLI `/fast` note (`Fast mode has been disabled by your organization`)

- When Claude Code runs against LiteLLM via `ANTHROPIC_BASE_URL` and `ANTHROPIC_AUTH_TOKEN` (without an Anthropic OAuth session or `sk-ant-...` API key), Claude Code's org check to `https://api.anthropic.com/api/claude_code_penguin_mode` has no first-party credential and falls back to `reason: "preference"`, displaying `Fast mode has been disabled by your organization`.
- This is client-side CLI behavior, not a LiteLLM proxy error.
- Client options:
  1. Set `CLAUDE_CODE_SKIP_FAST_MODE_ORG_CHECK=1` (in shell or `~/.claude/settings.json` `env`) to unlock `/fast` on `claude-opus-5-5` and `claude-fable-5-2`.
  2. Select an explicit `-fast` alias (for example `claude-opus-5-5-fast`) without toggling `/fast`.

## 3. Upstream LiteLLM Upgrade Verification Checklist

Run phases 1 through 4 in order whenever upgrading `ghcr.io/berriai/litellm:main-stable` or pinning a new LiteLLM tag.

### Phase 1: Offline compatibility checks in Docker (read-only)

Before touching production, verify that the candidate LiteLLM image preserves every upstream contract this repository depends on:

1. `initialize_callbacks_on_proxy` resolves `/app/tamntlib_hooks.py` callbacks in declared order.
2. `ProxyBaseLLMRequestProcessing.common_processing_pre_call_logic` populates `proxy_server_request.client_requested_model` and HTTP headers before `async_pre_call_hook`, and executes hooks before router selection and fallback lookup.
3. `litellm.proxy.proxy_server.llm_router.registry()` exposes `.all()`, `.names(kind="group_set")`, `.aliases()`, and `.resolve(..., kind="alias"|"from_id")`.
4. `litellm.register_model(..., persist_across_reloads=True)` and `install_model_cost_map` / `adopt_model_cost_map` replay kept registrations across price reloads.
5. `AnthropicModelInfo._get_exact_model_capability` honors `supports_speed: true` on bare `a-*` keys under `LITELLM_DROP_PARAMS=True`, and `provider_specific_entry: {"fast": 2}` bills 2x on `/v1/messages` (stream and non-stream) while honoring `usage.speed: "standard"` downgrades.
6. Native vision routing picks `order: 1` (`supports_vision: false`) for text and `order: 2` (`supports_vision: true`) for image inputs.
7. Every `base_model` in `configs/litellm/config.json` exists in the candidate image's bundled price catalog or startup remote price map (in `v1.114.2`, `gpt-6.2-sol`, `gpt-6.1-terra`, `gpt-6-luna`, `gpt-image-2.6-flare`, and `gpt-image-2.6-sunburst` are bundled; `gpt-6.3-astra` loads via LiteLLM's startup remote cost-map fetch and `POST /reload/model_cost_map`).
8. Management endpoints used by `scripts/litellm/config_sync.py` (`/v2/model/info`, `/model/new`, `/model/delete`, `/v1/access_group`, `/config/field/update`, `/config/field/info`, `/credentials`, `/router/settings`, `/config/update`, `/public/model_hub`, `/model_group/make_public`, `/v2/guardrails/list`, `/guardrails`) remain compatible.
9. `ProxyConfig.load_config` with `prisma_client=None` boots `llm_router` with `disable_cooldowns=True` from `configs/litellm/bootstrap.yaml`, retains it after DB `router_settings` are applied, and allows same-value `router_settings` updates from `scripts/litellm/config_sync.py`.
10. `litellm --config /tmp/config.yaml --validate_config` succeeds against `configs/litellm/bootstrap.yaml` + sibling `configs/litellm/tamntlib_hooks.py`.

Run the runtime test suite inside the candidate image (rootless Docker maps container `--user 0:0` to the host caller UID so mode-`0600` files under `:ro` remain readable; on a rootful daemon use `--user "$(id -u):$(id -g)"` instead):

```bash
CANDIDATE_IMAGE="ghcr.io/berriai/litellm:main-stable"
CONTAINER_NAME="litellm-upgrade-check-$$"
docker pull "$CANDIDATE_IMAGE" && docker image inspect --format '{{index .RepoDigests 0}}' "$CANDIDATE_IMAGE"
docker run --name "$CONTAINER_NAME" --user 0:0 --cpus=2 --memory=2g \
  -v "$PWD:/workspace:ro" -w /workspace \
  -e PYTHONPATH=/workspace -e PYTHONDONTWRITEBYTECODE=1 \
  --entrypoint python3 "$CANDIDATE_IMAGE" \
  -m unittest discover -s tests -p 'test_*.py'
RC=$?
docker inspect --format '{{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}}' "$CONTAINER_NAME"
docker rm "$CONTAINER_NAME" >/dev/null
if [ "$RC" -ne 0 ]; then printf 'STOP: LiteLLM upgrade runtime test suite failed (rc=%s).\n' "$RC" >&2; fi
```

Also validate stack rendering and generated config on the repository checkout:

```bash
./scripts/build.sh
python3 scripts/litellm/config_generate.py
python3 scripts/cli-proxy-api/config_generate.py
```

### Phase 2: Pre-upgrade backup and baseline snapshot

Before authorizing a live upgrade:

1. Record the currently running `llmproxy_litellm` image digest, task container ID, and mounted `llmproxy_litellm-config-yaml-*` / `llmproxy_litellm-hooks-py-*` names for rollback.
2. Verify the latest full Bakabel Restic snapshot on S3 (pass `--no-lock` for read-only checks on append-only S3 buckets).
3. Take a fresh pre-migration PostgreSQL backup (`pg_dump -Fc`, saved mode `0600` outside the database volume). When `LiteLLM_SpendLogs` is multi-gigabyte, dump schema plus control-plane tables by excluding only spend/audit/error row data (`--exclude-table-data='"LiteLLM_SpendLogs"' --exclude-table-data='"LiteLLM_AuditLog"' --exclude-table-data='"LiteLLM_ErrorLogs"'`) after confirming the full Restic snapshot is current.
4. Confirm CLIProxyAPI `service-tier-sync` status via `GET /v8/management/plugins` (`registered: true`, `effective_enabled: true`, `version: "0.2.0"`). If updating CPA in the same window, save a mode-`0600` backup of active `/CLIProxyAPI/config/config.yaml` first.

### Phase 3: Deploy and mandatory readback

1. Deploy only stack `llmproxy` via `lean-server-base/scripts/deploy-stack.sh custom/LiteLLM-X-Server-Config llmproxy --allow-remove-services`. The `portainer` driver (`ptctools`) omits `--ownership` so existing Portainer `ResourceControl` settings (such as `AdministratorsOnly: true`) are preserved without requiring team membership.
2. Read back remote state in Portainer (submission alone is not completion):
   - Service `llmproxy_litellm`: `UpdateStatus.State == completed`, container `running` and `healthy`, expected image digest, and expected content-addressed `llmproxy_litellm-config-yaml-*` and `llmproxy_litellm-hooks-py-*` mounts.
   - Verify `sha256sum /app/tamntlib_hooks.py` inside the running `llmproxy_litellm` container matches `configs/litellm/tamntlib_hooks.py`.
   - Verify non-secret runtime environment (`LITELLM_DROP_PARAMS=True`, `LITELLM_FORWARD_CLIENT_USER_AGENT=true`, `ANTHROPIC_ONLY_MODELS`, `OPENAI_ONLY_MODELS`, `LITELLM_NO_RETRY_ERRORS`) without printing secret values.
3. Verify HTTP endpoints:
   - `GET $LITELLM_URL/health/liveliness` -> `200`
   - `GET $LITELLM_URL/health/readiness` -> `200` with `"db":"connected"`
   - `GET $LITELLM_URL/router/settings` -> `disable_cooldowns: true` with `source: "config"` (and DB-owned `model_group_alias`, `fallbacks`, `content_policy_fallbacks: [{"*": []}]`, `cooldown_time` intact)
4. Sync configuration if desired state changed:
   - Run `python3 scripts/litellm/config_sync.py --dry-run` first.
   - Run `python3 scripts/litellm/config_sync.py` (with `--only` / `--force` / `--prune` only as planned), then run a non-force `python3 scripts/litellm/config_sync.py` and verify idempotency (`Created 0, Replaced 0, Deleted 0, Failed 0`).
   - If CLIProxyAPI config changed, preview with `python3 scripts/cli-proxy-api/config_sync.py --dry-run --check-plugins`, then apply with `python3 scripts/cli-proxy-api/config_sync.py --check-plugins`.

### Phase 4: Live smoke-test matrix and `LiteLLM_SpendLogs` verification

Load `$LITELLM_URL` and `$LITELLM_MASTER_KEY` from the mode-`0600` `.env` file into the current shell (never place secrets in command history or logs) and verify every row below.

| # | Scenario | Endpoint and headers | Expected route and HTTP status | Expected billing |
|---|---|---|---|---|
| 1 | Inventory sanity | `GET /model/info` | Unique `model_info.id` matches generated deployment count (distinct from `/model/info` alias projections) | N/A |
| 2 | Anthropic standard | `POST /v1/messages`, `claude-haiku-5-5`, `User-Agent: claude-cli/2.1.331` | `200`, `anthropic/a-3` | `1x` baseline |
| 3 | Anthropic normal + client fast | `POST /v1/messages`, `claude-haiku-5-5`, `speed: "fast"`, `claude-cli` UA | `200`, `anthropic/a-3` | `2x` baseline |
| 4 | Anthropic `-fast` stream | `POST /v1/messages`, `claude-haiku-5-5-fast`, `stream: true`, `claude-cli` UA | `200`, `anthropic/a-3-fast` | `2x` baseline |
| 5 | Anthropic `-fast` lock | `POST /v1/messages`, `claude-haiku-5-5-fast`, `speed: "standard"` (and `extra_body.speed: "standard"`), `claude-cli` UA | `200`, `anthropic/a-3-fast` | `2x` baseline (override blocked) |
| 6 | Wildcard specificity | `POST /v1/messages`, `claude-haiku-9-9-fast`, `claude-cli` UA | `200`, `anthropic/a-3-fast` | `2x` baseline |
| 7 | Anthropic vision standard | `POST /v1/messages`, `claude-haiku-5-5` with image block, `claude-cli` UA | `200`, `anthropic/a-3-vision` | `1x` vision baseline |
| 8 | Anthropic vision `-fast` | `POST /v1/messages`, `claude-haiku-5-5-fast` with image block, `claude-cli` UA | `200`, `anthropic/a-3-vision-fast` | `2x` vision baseline |
| 9 | OpenAI standard | `POST /v1/responses`, `gpt-6-luna`, `User-Agent: codex-tui/0.164.0` | `200`, `openai/o-3`, `service_tier=default` | `1x` baseline |
| 10 | OpenAI `-fast` stream | `POST /v1/responses`, `gpt-6-luna-fast`, `stream: true`, `codex-tui` UA | `200`, `openai/o-3-fast`, `service_tier=priority` (via CPA `service-tier-sync`) | `2x` baseline |
| 11 | OpenAI `-fast` lock | `POST /v1/responses`, `gpt-6-luna-fast`, `service_tier: "flex"`, `codex-tui` UA | `200`, `openai/o-3-fast`, `service_tier=priority` | `2x` baseline (override blocked) |
| 12 | Policy gates | `curl/8.0` -> `claude-haiku-5-5` (`/v1/messages`); `claude-haiku-5-5` -> `/v1/chat/completions`; `gpt-6-luna` -> `/v1/messages`; `curl/8.0` -> `a-3` (`/v1/messages`, full-access key); `/v1/responses/compact`: `curl/8.0` -> `gpt-6-luna`, `claude-cli` -> `claude-haiku-5-5`, `codex-tui` -> `gpt-6-luna` | `403`, `400`, `400`, `200`; `/v1/responses/compact`: `403`, `400`, routed to `openai/o-3` (upstream `404` until upstream supports compaction, or `200` when supported) | `0`, `0`, `0`, `1x`; `/v1/responses/compact`: `0`, `0`, `0` (on `404`) or `1x` (on `200`) |
| 13 | Price data reload | `POST /reload/model_cost_map` (admin key), then repeat case 5 | `200` reload + `200` inference | `2x` baseline (`anthropic/gpt-*` and `a-*` survive reload) |
| 14 | Spend log persistence | Query `"LiteLLM_SpendLogs"` in PostgreSQL after `proxy_batch_write_at` (60s) | Rows present for stream and non-stream calls | Persisted `model`, `model_group`, and `spend` match exact `1x` / `2x` |

### Rollback criteria and steps

Roll back immediately if any of the following fail after upgrade: database readiness, policy gates (`403`/`400`), `supports_speed` forwarding under `LITELLM_DROP_PARAMS=True`, `2x` fast-mode billing in `LiteLLM_SpendLogs`, or native vision routing.

1. Pin `llmproxy.yaml` (or `llmproxy.local.yaml`) back to the recorded pre-upgrade LiteLLM image digest and previous `LITELLM_CONFIG_NAME` / `LITELLM_HOOKS_CONFIG_NAME` config names.
2. If the new LiteLLM release ran an incompatible Prisma schema migration, stop `llmproxy_litellm` before restoring the pre-upgrade PostgreSQL backup.
3. Redeploy stack `llmproxy` and re-verify container health, mounted config hashes, and smoke tests 2, 5, 9, 11, and 12.
