# LiteLLM X Server Config

Single-stack Docker Swarm manifests and LiteLLM management scripts for the `llmproxy` stack (`llmproxy-data` PostgreSQL + `llmproxy` LiteLLM, CLIProxyAPI, and Usage Keeper).

This repository stops at **offline build/validation and LiteLLM API operations**. Server provisioning, shared base stacks (`traefik`, `portainer`, `vault`, `monitoring`, `backup`), and stack deployment (via SSH or Portainer) live in [`lean-server-base`](https://github.com/tamntlib/lean-server-base).

## Repository layout

```text
.
├── llmproxy-data.yaml             # Stack: PostgreSQL 18 + internal `llmproxy` overlay
├── llmproxy.yaml                  # Stack: LiteLLM + CLIProxyAPI + Usage Keeper
├── llmproxy.local.example.yaml    # Public example for machine-local override (`llmproxy.local.yaml`)
├── deploy.conf                    # Default deploy driver/stack read by lean-server-base
├── configs.env                    # Content-addressed Docker config mapping (12-hex SHA-256)
├── .env.example                   # Stack environment template
├── configs/
│   ├── litellm/
│   │   ├── litellm.yaml           # Runtime LiteLLM proxy YAML mounted at /app/config.yaml
│   │   ├── tamntlib_hooks.py      # Runtime callback module mounted at /app/tamntlib_hooks.py
│   │   ├── config.json            # Declarative models, variants, aliases, fallbacks, access groups
│   │   ├── config.schema.json
│   │   ├── key-limits.json        # Per-key limit overrides
│   │   └── key-limits.schema.json
│   └── cli-proxy-api/
│       └── config.example.yaml    # Template for configs/cli-proxy-api/config.local.yaml
├── scripts/
│   ├── build.sh                   # Offline Compose render + validation into build/
│   ├── config_generate.py         # Generate resolved build/config.gen.json
│   ├── config_sync.py             # Sync resolved config to LiteLLM management API
│   ├── key_create.py              # Create LiteLLM user + API key
│   ├── key_limits.py              # Bulk-apply key rate/budget limits
│   └── refresh_model_config.py    # Refresh model catalog metadata
├── docs/
│   └── litellm-upgrade-checklist.md
└── tests/                         # Stdlib unittest suite (no third-party dependencies)
```

## Quick start (with `lean-server-base`)

Clone this stack repository into `lean-server-base/custom/`:

```bash
cd /path/to/lean-server-base
git clone https://github.com/tamntlib/LiteLLM-X-Server-Config.git custom/LiteLLM-X-Server-Config
cd custom/LiteLLM-X-Server-Config

cp .env.example .env
cp configs/cli-proxy-api/config.example.yaml configs/cli-proxy-api/config.local.yaml
chmod 600 .env configs/cli-proxy-api/config.local.yaml
```

Optional machine-local Compose overrides (for example, resource limits or extra secrets/configs):

```bash
cp llmproxy.local.example.yaml llmproxy.local.yaml
chmod 600 llmproxy.local.yaml
```

### 1. Offline build & validation (this repo)

```bash
# Render llmproxy-data.gen.yaml + llmproxy.gen.yaml into build/ (mode 0600)
./scripts/build.sh

# Render public manifests only (ignoring llmproxy.local.yaml)
./scripts/build.sh --no-local

# Generate resolved LiteLLM JSON config into build/config.gen.json (mode 0600)
python3 scripts/config_generate.py
```

`build.sh` and `config_generate.py` are offline/local steps and never modify the server.

### 2. Deploy stacks (via `lean-server-base`)

Run `lean-server-base/scripts/deploy-stack.sh` from `lean-server-base`:

```bash
cd /path/to/lean-server-base

# Option A — With Portainer (default in deploy.conf):
./scripts/deploy-stack.sh custom/LiteLLM-X-Server-Config llmproxy-data --allow-remove-services --dry-run
./scripts/deploy-stack.sh custom/LiteLLM-X-Server-Config llmproxy --allow-remove-services --dry-run
./scripts/deploy-stack.sh custom/LiteLLM-X-Server-Config llmproxy-data --allow-remove-services
./scripts/deploy-stack.sh custom/LiteLLM-X-Server-Config llmproxy --allow-remove-services

# Option B — Without Portainer (SSH-only):
# Set DEPLOY_DRIVER=ssh and DEPLOY_SSH_HOST=<ssh-alias> once in lean-server-base/.env
# (or pass --driver ssh --host <ssh-alias>, or --local when running on the Swarm manager):
./scripts/deploy-stack.sh custom/LiteLLM-X-Server-Config llmproxy-data --dry-run
./scripts/deploy-stack.sh custom/LiteLLM-X-Server-Config llmproxy-data
./scripts/deploy-stack.sh custom/LiteLLM-X-Server-Config llmproxy --dry-run
./scripts/deploy-stack.sh custom/LiteLLM-X-Server-Config llmproxy

# Update a floating-tag service (e.g. cli-proxy-api) without Portainer UI:
DOCKER_HOST=ssh://<ssh-alias> docker service update --image eceasy/cli-proxy-api llmproxy_cli-proxy-api
```

`deploy-stack.sh` automatically:
- Loads environment in precedence order: `deploy.conf` < `lean-server-base/.env` < `custom/LiteLLM-X-Server-Config/.env` < `--env-file` < CLI flags.
- Merges `llmproxy.local.yaml` into `llmproxy.yaml` via `docker stack config --skip-interpolation` (for both `ssh` and `portainer` drivers).
- Computes 12-hex SHA-256 content-addressed Docker config names from `configs.env` (`llmproxy_litellm-config-yaml-<hash>`, `llmproxy_litellm-hooks-py-<hash>`, `llmproxy_cli-proxy-api-config-yaml-<hash>`), reusing existing configs when unchanged.

## Stack topology

```mermaid
flowchart LR
    public[("public (external overlay)")]
    internal[("llmproxy (internal overlay, owned by llmproxy-data)")]
    monitoring[("monitoring (external overlay)")]

    public --> litellm["LiteLLM :4000"]
    public --> cpa["CLIProxyAPI :8317"]
    public --> usage["Usage Keeper :8080"]

    litellm --> internal
    cpa --> internal
    usage -->|"http://cli-proxy-api:8317"| cpa
    internal --> db["PostgreSQL 18 :5432 (llmproxy-data)"]

    litellm -.-> monitoring
    cpa -.-> monitoring
    db -.-> monitoring
```

Prerequisites on the Docker Swarm host (provided by `lean-server-base`):
- External `public` overlay network (Docker CLI-created) and Traefik ingress.
- External `monitoring` overlay network (owned by the `monitoring` stack).
- `llmproxy-data` deployed before `llmproxy` (creates the internal `llmproxy` overlay network and PostgreSQL database).

## LiteLLM management scripts

All operational scripts use the Python 3.11+ standard library only (no `uv` or virtual environment required):

```bash
# Generate resolved config (reads configs/litellm/config.json + optional config.local.json)
python3 scripts/config_generate.py

# Validate config resolution without LiteLLM API writes
python3 scripts/config_sync.py --dry-run

# Synchronize selected sections or full configuration
python3 scripts/config_sync.py --only aliases,fallbacks
python3 scripts/config_sync.py --force --prune

# Create a user and API key (defaults: General access group, 100 RPM, $700 / 7d)
python3 scripts/key_create.py user@example.com

# Preview or apply key limits (reads configs/litellm/key-limits.json + optional key-limits.local.json)
python3 scripts/key_limits.py --dry-run
python3 scripts/key_limits.py
```

`config_sync.py --dry-run` validates configuration resolution only; it does not read live LiteLLM inventory or preview a prune plan. Sync failures are fail-closed and return non-zero.

See [LiteLLM upgrade checklist](docs/litellm-upgrade-checklist.md) for upstream LiteLLM release verification, hook invariants, and rollback procedures.

## Local and secret files

All local/secret files follow `*.local.*` or `.env` and are ignored by Git (keep mode `0600`):

- `.env`
- `llmproxy.local.yaml`
- `configs/litellm/config.local.json`
- `configs/litellm/key-limits.local.json`
- `configs/cli-proxy-api/config.local.yaml`
- `build/` (generated manifests and `build/config.gen.json`, written mode `0600`)

## Verification

Run the offline unit test suite (pure Python stdlib, no network access required):

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
```

No live deploy or live LiteLLM API sync is executed by the test suite.
