"""CLIProxyAPI v8 config loading, validation, redacted diffing, and Management API client."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scripts._lib import CommandError
from scripts._lib.http import DEFAULT_HTTP_TIMEOUT, HTTP_USER_AGENT, format_http_error
from scripts._lib.json_merge import deep_merge
from scripts._lib.yaml_codec import YamlError, dumps_yaml, loads_yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = REPO_ROOT / "configs" / "cli-proxy-api"
DEFAULT_CONFIG_FILE = CONFIG_DIR / "config.yaml"
DEFAULT_OUTPUT_FILE = Path("build/cli-proxy-api.gen.yaml")

_BCRYPT_RE = re.compile(r"^\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53}$")
_PLACEHOLDER_UUID = "00000000-0000-0000-0000-000000000000"
_READ_ONLY_PATHS: tuple[tuple[str, ...], ...] = (
    ("credentials", "concurrency", "lifecycle-config-revision"),
    ("credentials", "concurrency", "observation-barrier-revision"),
    ("plugins", "auth-revision"),
)
_EXACT_SENSITIVE_PATHS = frozenset(
    {
        "server.server-id",
        "access.api-keys",
        "management.secret-key",
    }
)
_SENSITIVE_KEY_EXACT = frozenset(
    {
        "secret",
        "secret-key",
        "secret_key",
        "password",
        "api-key",
        "api_key",
        "api-keys",
        "api_keys",
        "private-key",
        "private_key",
        "credential",
        "token",
        "github-token",
        "access-token",
        "refresh-token",
        "server-id",
    }
)
_SENSITIVE_KEY_SUFFIXES = (
    "-secret",
    "_secret",
    "-secret-key",
    "_secret_key",
    "-password",
    "_password",
    "-api-key",
    "_api_key",
    "-api-keys",
    "_api_keys",
    "-private-key",
    "_private_key",
    "-token",
    "_token",
)


class CpaConfigError(CommandError):
    """Raised when CLIProxyAPI configuration or API state fails validation."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward management credentials to a redirect target.


@dataclass(frozen=True)
class DiffEntry:
    kind: str  # "added" | "removed" | "changed"
    path: str
    live: Any = None
    desired: Any = None
    sensitive: bool = False


def is_bcrypt_hash(value: object) -> bool:
    return isinstance(value, str) and bool(_BCRYPT_RE.fullmatch(value))


def is_sensitive_path(path: str) -> bool:
    normalized = path.strip()
    if not normalized:
        return False
    for exact in _EXACT_SENSITIVE_PATHS:
        if (
            normalized == exact
            or normalized.startswith(exact + ".")
            or normalized.startswith(exact + "[")
        ):
            return True
    segments = [re.sub(r"\[\d+\]$", "", part).lower() for part in normalized.split(".")]
    for seg in segments:
        if seg in _SENSITIVE_KEY_EXACT or any(seg.endswith(sfx) for sfx in _SENSITIVE_KEY_SUFFIXES):
            return True
    return False


def local_override_path(base_path: Path) -> Path:
    if ".local." in base_path.name:
        return base_path
    return base_path.with_name(f"{base_path.stem}.local{base_path.suffix}")


def load_yaml_mapping(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise CpaConfigError(f"Refusing symlinked YAML file: {path}")
    if not path.is_file():
        raise CpaConfigError(f"YAML config file not found: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CpaConfigError(f"Unable to read YAML file {path}: {exc}") from exc
    try:
        parsed = loads_yaml(text)
    except YamlError as exc:
        raise CpaConfigError(f"Invalid YAML in {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise CpaConfigError(f"YAML root must be a mapping in {path}")
    return parsed


def load_cpa_config(
    base_path: Path = DEFAULT_CONFIG_FILE,
    *,
    include_local: bool = True,
) -> tuple[dict[str, Any], bool]:
    base = load_yaml_mapping(base_path)
    if not include_local:
        return base, False
    override_path = local_override_path(base_path)
    if override_path == base_path or not override_path.exists():
        return base, False
    override = load_yaml_mapping(override_path)
    return deep_merge(base, override), True


def _nested_get(mapping: Mapping[str, Any], parts: tuple[str, ...]) -> tuple[bool, Any]:
    cur: Any = mapping
    for part in parts:
        if not isinstance(cur, Mapping) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _is_placeholder(value: str) -> bool:
    low = value.strip().lower()
    return (
        not low
        or low == _PLACEHOLDER_UUID
        or low.startswith("replace-with-")
        or low.startswith("<redacted")
    )


def validate_cpa_config(config: Any, *, require_complete: bool = False) -> None:
    if not isinstance(config, dict):
        raise CpaConfigError("CLIProxyAPI config must be a YAML mapping")

    version = config.get("config-version")
    if isinstance(version, bool) or version != 8:
        raise CpaConfigError(f"CLIProxyAPI config-version must be integer 8 (got {version!r})")

    for ro_path in _READ_ONLY_PATHS:
        present, _ = _nested_get(config, ro_path)
        if present:
            raise CpaConfigError(
                f"Config contains CPA read-only Home revision field: {'.'.join(ro_path)}"
            )

    server = config.get("server")
    if server is not None:
        if not isinstance(server, dict):
            raise CpaConfigError("server section must be a mapping")
        port = server.get("port")
        if port is not None and (isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535)):
            raise CpaConfigError(f"server.port must be an integer in 1..65535 (got {port!r})")
        server_id = server.get("server-id")
        if server_id is not None and (not isinstance(server_id, str) or not server_id.strip()):
            raise CpaConfigError("server.server-id must be a non-empty string when present")

    oauth = config.get("oauth")
    if oauth is not None:
        if not isinstance(oauth, dict):
            raise CpaConfigError("oauth section must be a mapping")
        providers = oauth.get("providers")
        if providers is not None:
            if not isinstance(providers, dict):
                raise CpaConfigError("oauth.providers must be a mapping")
            antigravity = providers.get("antigravity")
            if isinstance(antigravity, dict) and "sensitive-patterns-replace" in antigravity:
                rules = antigravity["sensitive-patterns-replace"]
                if not isinstance(rules, list):
                    raise CpaConfigError("oauth.providers.antigravity.sensitive-patterns-replace must be a list")
                for idx, rule in enumerate(rules):
                    if not isinstance(rule, dict):
                        raise CpaConfigError(f"sensitive-patterns-replace[{idx}] must be a mapping")
                    pattern = rule.get("pattern")
                    replacement = rule.get("replacement")
                    if not isinstance(pattern, str) or not pattern:
                        raise CpaConfigError(f"sensitive-patterns-replace[{idx}].pattern must be a non-empty string")
                    if not isinstance(replacement, str):
                        raise CpaConfigError(f"sensitive-patterns-replace[{idx}].replacement must be a string")
        model_alias = oauth.get("model-alias")
        if model_alias is not None:
            if not isinstance(model_alias, dict):
                raise CpaConfigError("oauth.model-alias must be a mapping")
            for provider_name, entries in model_alias.items():
                if not isinstance(entries, list):
                    raise CpaConfigError(f"oauth.model-alias.{provider_name} must be a list")
                for idx, entry in enumerate(entries):
                    if not isinstance(entry, dict):
                        raise CpaConfigError(f"oauth.model-alias.{provider_name}[{idx}] must be a mapping")
                    if not isinstance(entry.get("name"), str) or not entry["name"].strip():
                        raise CpaConfigError(f"oauth.model-alias.{provider_name}[{idx}].name must be a non-empty string")
                    if not isinstance(entry.get("alias"), str) or not entry["alias"].strip():
                        raise CpaConfigError(f"oauth.model-alias.{provider_name}[{idx}].alias must be a non-empty string")

    plugins = config.get("plugins")
    if plugins is not None:
        if not isinstance(plugins, dict):
            raise CpaConfigError("plugins section must be a mapping")
        configs_map = plugins.get("configs")
        if configs_map is not None and not isinstance(configs_map, dict):
            raise CpaConfigError("plugins.configs must be a mapping")

    requests_cfg = config.get("requests")
    if requests_cfg is not None:
        if not isinstance(requests_cfg, dict):
            raise CpaConfigError("requests section must be a mapping")
        payload = requests_cfg.get("payload")
        if payload is not None:
            if not isinstance(payload, dict):
                raise CpaConfigError("requests.payload must be a mapping")
            override = payload.get("override")
            if override is not None and not isinstance(override, list):
                raise CpaConfigError("requests.payload.override must be a list")

    if require_complete:
        access = config.get("access")
        api_keys = access.get("api-keys") if isinstance(access, dict) else None
        if not isinstance(api_keys, list) or not api_keys or not all(
            isinstance(k, str) and not _is_placeholder(k) for k in api_keys
        ):
            raise CpaConfigError(
                "Complete CPA config requires non-empty access.api-keys (check configs/cli-proxy-api/config.local.yaml)"
            )
        management = config.get("management")
        secret_key = management.get("secret-key") if isinstance(management, dict) else None
        if not isinstance(secret_key, str) or _is_placeholder(secret_key):
            raise CpaConfigError(
                "Complete CPA config requires non-empty management.secret-key (check configs/cli-proxy-api/config.local.yaml)"
            )
        server_id = server.get("server-id") if isinstance(server, dict) else None
        if not isinstance(server_id, str) or _is_placeholder(server_id):
            raise CpaConfigError(
                "Complete CPA config requires non-empty server.server-id (check configs/cli-proxy-api/config.local.yaml)"
            )


def _exact_value_equal(a: Any, b: Any) -> bool:
    if type(a) is bool or type(b) is bool:
        return type(a) is type(b) and a == b
    if isinstance(a, dict) and isinstance(b, dict):
        if a.keys() != b.keys():
            return False
        return all(_exact_value_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return False
        return all(_exact_value_equal(x, y) for x, y in zip(a, b))
    return a == b


def diff_cpa_configs(live: Any, desired: Any, *, prefix: str = "") -> list[DiffEntry]:
    """Compute a deterministic semantic diff between live and desired CPA configs."""
    diffs: list[DiffEntry] = []

    if prefix and is_sensitive_path(prefix):
        if not _exact_value_equal(live, desired):
            diffs.append(DiffEntry(kind="changed", path=prefix, live=live, desired=desired, sensitive=True))
        return diffs

    if isinstance(live, dict) and isinstance(desired, dict):
        keys = list(dict.fromkeys([*live.keys(), *desired.keys()]))
        for key in keys:
            child_path = f"{prefix}.{key}" if prefix else str(key)
            sensitive = is_sensitive_path(child_path)
            if key not in live:
                diffs.append(DiffEntry(kind="added", path=child_path, desired=desired[key], sensitive=sensitive))
            elif key not in desired:
                diffs.append(DiffEntry(kind="removed", path=child_path, live=live[key], sensitive=sensitive))
            else:
                diffs.extend(diff_cpa_configs(live[key], desired[key], prefix=child_path))
        return diffs

    if isinstance(live, list) and isinstance(desired, list):
        max_len = max(len(live), len(desired))
        for idx in range(max_len):
            item_path = f"{prefix}[{idx}]"
            sensitive = is_sensitive_path(item_path)
            if idx >= len(live):
                diffs.append(DiffEntry(kind="added", path=item_path, desired=desired[idx], sensitive=sensitive))
            elif idx >= len(desired):
                diffs.append(DiffEntry(kind="removed", path=item_path, live=live[idx], sensitive=sensitive))
            else:
                diffs.extend(diff_cpa_configs(live[idx], desired[idx], prefix=item_path))
        return diffs

    if not _exact_value_equal(live, desired):
        diffs.append(
            DiffEntry(
                kind="changed",
                path=prefix or "<root>",
                live=live,
                desired=desired,
                sensitive=is_sensitive_path(prefix),
            )
        )
    return diffs


def _preview_value(value: Any, *, limit: int = 90) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


def format_diff_entry(entry: DiffEntry) -> str:
    if entry.sensitive:
        if entry.kind == "added":
            extra = f" (count={len(entry.desired)})" if isinstance(entry.desired, list) else ""
            return f"+ {entry.path}: <REDACTED>{extra}"
        if entry.kind == "removed":
            extra = f" (count={len(entry.live)})" if isinstance(entry.live, list) else ""
            return f"- {entry.path}: <REDACTED>{extra}"
        extra = ""
        if isinstance(entry.live, list) and isinstance(entry.desired, list):
            extra = f" (count={len(entry.live)} -> {len(entry.desired)})"
        return f"~ {entry.path}: <REDACTED>{extra}"

    if entry.kind == "added":
        return f"+ {entry.path}: {_preview_value(entry.desired)}"
    if entry.kind == "removed":
        return f"- {entry.path}: {_preview_value(entry.live)}"
    return f"~ {entry.path}: {_preview_value(entry.live)} -> {_preview_value(entry.desired)}"


def resolve_cpa_connection(
    *,
    base_url: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    source = os.environ if env is None else env
    raw_url = (base_url or source.get("CLI_PROXY_API_BASE_URL") or "").strip()
    if not raw_url:
        host = (source.get("CLI_PROXY_API_HOST") or "").strip()
        if host:
            raw_url = host if host.startswith(("http://", "https://")) else f"https://{host}"
    if not raw_url:
        raise CpaConfigError(
            "CLIProxyAPI endpoint is required (set CLI_PROXY_API_BASE_URL or CLI_PROXY_API_HOST in .env)"
        )
    parsed = urllib.parse.urlparse(raw_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise CpaConfigError(f"Invalid CLIProxyAPI base URL: {raw_url!r}")
    normalized_url = raw_url.rstrip("/")

    key = (source.get("CLI_PROXY_API_MANAGEMENT_KEY") or "").strip()
    if not key:
        raise CpaConfigError(
            "CLI_PROXY_API_MANAGEMENT_KEY is required in environment or .env"
        )
    return normalized_url, key


def _default_opener():
    return urllib.request.build_opener(_NoRedirect()).open


def _auth_headers(management_key: str, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    headers = {
        "User-Agent": HTTP_USER_AGENT,
        "Authorization": f"Bearer {management_key}",
    }
    if extra:
        headers.update(extra)
    return headers


def fetch_live_config(
    base_url: str,
    management_key: str,
    *,
    timeout: float = DEFAULT_HTTP_TIMEOUT,
    open_url=None,
) -> tuple[dict[str, Any], str, str]:
    opener = open_url or _default_opener()
    url = f"{base_url.rstrip('/')}/v8/management/config.yaml"
    req = urllib.request.Request(
        url,
        headers=_auth_headers(management_key, {"Accept": "application/yaml"}),
        method="GET",
    )
    try:
        with opener(req, timeout=timeout) as resp:
            raw_bytes = resp.read()
            etag = (resp.headers.get("ETag") or "").strip()
    except urllib.error.HTTPError as exc:
        raise CpaConfigError(f"Failed to read live CPA config: {format_http_error(exc)}") from exc
    except Exception as exc:
        raise CpaConfigError(f"Failed to read live CPA config: {exc}") from exc

    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CpaConfigError("Live CPA config response is not valid UTF-8") from exc
    try:
        parsed = loads_yaml(raw_text)
    except YamlError as exc:
        raise CpaConfigError(f"Live CPA config YAML could not be parsed: {exc}") from exc
    if not isinstance(parsed, dict) or parsed.get("config-version") != 8 or isinstance(parsed.get("config-version"), bool):
        raise CpaConfigError("Live CPA config response is not a valid v8 YAML mapping")
    return parsed, etag, raw_text


def put_live_config(
    base_url: str,
    management_key: str,
    yaml_text: str,
    *,
    if_match: str,
    timeout: float = DEFAULT_HTTP_TIMEOUT,
    open_url=None,
) -> str:
    if not if_match or not if_match.strip():
        raise CpaConfigError("Refusing PUT without strong ETag / If-Match precondition")
    opener = open_url or _default_opener()
    url = f"{base_url.rstrip('/')}/v8/management/config.yaml"
    req = urllib.request.Request(
        url,
        data=yaml_text.encode("utf-8"),
        headers=_auth_headers(
            management_key,
            {
                "Content-Type": "application/yaml; charset=utf-8",
                "If-Match": if_match.strip(),
            },
        ),
        method="PUT",
    )
    try:
        with opener(req, timeout=timeout) as resp:
            _ = resp.read()
            return (resp.headers.get("ETag") or "").strip()
    except urllib.error.HTTPError as exc:
        if exc.code == 412:
            raise CpaConfigError(
                "Live CPA config changed concurrently (HTTP 412 Precondition Failed); rerun sync"
            ) from exc
        raise CpaConfigError(f"Failed to update live CPA config: {format_http_error(exc)}") from exc
    except Exception as exc:
        raise CpaConfigError(f"Failed to update live CPA config: {exc}") from exc


def fetch_live_plugins(
    base_url: str,
    management_key: str,
    *,
    timeout: float = DEFAULT_HTTP_TIMEOUT,
    open_url=None,
) -> list[dict[str, Any]]:
    opener = open_url or _default_opener()
    url = f"{base_url.rstrip('/')}/v8/management/plugins"
    req = urllib.request.Request(
        url,
        headers=_auth_headers(management_key, {"Accept": "application/json"}),
        method="GET",
    )
    try:
        with opener(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise CpaConfigError(f"Failed to read live CPA plugins: {format_http_error(exc)}") from exc
    except Exception as exc:
        raise CpaConfigError(f"Failed to read live CPA plugins: {exc}") from exc

    if isinstance(payload, dict) and isinstance(payload.get("plugins"), list):
        items = payload["plugins"]
    elif isinstance(payload, list):
        items = payload
    else:
        raise CpaConfigError("Unexpected /v8/management/plugins response envelope")
    if not all(isinstance(item, dict) for item in items):
        raise CpaConfigError("Malformed plugin entry in /v8/management/plugins response")
    return items


def check_declared_plugins(
    desired: Mapping[str, Any],
    live_plugins: list[dict[str, Any]],
) -> list[str]:
    plugins_cfg = desired.get("plugins")
    if not isinstance(plugins_cfg, Mapping) or plugins_cfg.get("enabled") is not True:
        return []
    configs_map = plugins_cfg.get("configs")
    if not isinstance(configs_map, Mapping):
        return []

    by_id: dict[str, dict[str, Any]] = {}
    for entry in live_plugins:
        plugin_id = entry.get("id")
        if isinstance(plugin_id, str) and plugin_id:
            by_id[plugin_id] = entry

    issues: list[str] = []
    for plugin_id, cfg in configs_map.items():
        if not isinstance(cfg, Mapping) or cfg.get("enabled") is not True:
            continue
        live = by_id.get(plugin_id)
        if live is None:
            issues.append(f"Plugin '{plugin_id}' is enabled in config but not installed on CPA")
            continue
        registered = live.get("registered")
        effective_enabled = live.get("effective_enabled", live.get("enabled"))
        if registered is False or effective_enabled is not True:
            issues.append(
                f"Plugin '{plugin_id}' is installed but inactive "
                f"(registered={registered!r}, effective_enabled={effective_enabled!r})"
            )
    return issues


def render_cpa_yaml(config: Mapping[str, Any]) -> str:
    return dumps_yaml(dict(config))
