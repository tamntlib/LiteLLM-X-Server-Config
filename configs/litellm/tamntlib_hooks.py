import contextvars
import fnmatch
import json
import os
import re
from collections.abc import Mapping
from typing import Final, NamedTuple, cast

import litellm
from fastapi import HTTPException
from litellm import verbose_logger
from litellm.caching.caching import DualCache
from litellm.exceptions import (
    APIConnectionError,
    APIError,
    BadRequestError,
    InternalServerError,
    RateLimitError,
    ServiceUnavailableError,
)
from litellm.integrations.custom_logger import CustomLogger
from litellm.llms.custom_httpx.http_handler import get_default_headers
from litellm.proxy._types import UserAPIKeyAuth
from litellm.types.utils import CallTypes, CallTypesLiteral
from pydantic import TypeAdapter, ValidationError

ANTHROPIC_ONLY_MODELS_ENV_VAR: Final = "ANTHROPIC_ONLY_MODELS"
OPENAI_ONLY_MODELS_ENV_VAR: Final = "OPENAI_ONLY_MODELS"
MODEL_CLIENT_RESTRICTIONS_ENV_VAR: Final = "MODEL_CLIENT_RESTRICTIONS"
FORWARD_CLIENT_USER_AGENT_ENV_VAR: Final = "LITELLM_FORWARD_CLIENT_USER_AGENT"
NO_RETRY_ERRORS_ENV_VAR: Final = "LITELLM_NO_RETRY_ERRORS"
_MAX_ALIAS_HOPS: Final = 5

ANTHROPIC_MESSAGES_CALL_TYPE: Final = "anthropic_messages"
OPENAI_TIER_CALL_TYPES: Final = frozenset(
    {
        "completion",
        "acompletion",
        "responses",
        "aresponses",
        "_aresponses_websocket",
        "compact_responses",
        "acompact_responses",
    }
)
OPENAI_CALL_TYPES: Final = OPENAI_TIER_CALL_TYPES | frozenset(
    {
        "image_generation",
        "aimage_generation",
        "image_edit",
        "aimage_edit",
    }
)
USER_AGENT_FORWARD_CALL_TYPES: Final = frozenset(
    {
        "acompletion",
        "aresponses",
        "responses",
        "acompact_responses",
        "compact_responses",
        "anthropic_messages",
    }
)


class _PolicyError(NamedTuple):
    status_code: int
    detail: str


class _ClientMinimum(NamedTuple):
    name: str
    minimum_text: str
    minimum: tuple[int, int, int]


class _ModelRule(NamedTuple):
    pattern: str
    clients: tuple[_ClientMinimum, ...]


_INVALID_POLICY: Final = _PolicyError(
    500,
    "Invalid MODEL_CLIENT_RESTRICTIONS; expected model-pattern:client/major.minor.patch,...",
)
_MAPPING: Final = TypeAdapter(Mapping[str, object])


def _normalize_call_type(call_type: object) -> str:
    value: Final = getattr(call_type, "value", call_type)
    return value if isinstance(value, str) else str(value)


def _field(value: object, name: str) -> object:
    try:
        return _MAPPING.validate_python(value).get(name)
    except ValidationError:
        return None


def _get_llm_router() -> object | None:
    try:
        from litellm.proxy.proxy_server import llm_router
    except Exception:
        return None
    return llm_router


def _get_router_registry() -> object | None:
    router: Final = _get_llm_router()
    registry_fn: Final = getattr(router, "registry", None)
    if not callable(registry_fn):
        return None
    try:
        return registry_fn()
    except Exception:
        return None


def _extract_alias_target(entry: object) -> str | None:
    if isinstance(entry, str) and entry:
        return entry
    if isinstance(entry, Mapping):
        model: Final = cast(Mapping[str, object], entry).get("model")
        if isinstance(model, str) and model:
            return model
    return None


def _is_wildcard_pattern(pattern: str) -> bool:
    return "*" in pattern or "?" in pattern


def _wildcard_specificity_key(item: tuple[int, str, str]) -> tuple[int, int, int]:
    index, pattern, _target = item
    literal_count: Final = sum(1 for ch in pattern if ch not in "*?")
    wildcard_count: Final = sum(1 for ch in pattern if ch in "*?")
    return (literal_count, -wildcard_count, -index)


def _router_has_exact_group(registry: object, model: str) -> bool:
    names_fn: Final = getattr(registry, "names", None)
    if not callable(names_fn):
        return False
    try:
        groups: Final = names_fn(kind="group_set")
        return isinstance(groups, (set, frozenset)) and model in groups
    except Exception:
        return False


def _router_aliases(registry: object) -> Mapping[str, object]:
    aliases_fn: Final = getattr(registry, "aliases", None)
    if not callable(aliases_fn):
        return {}
    try:
        raw: Final = aliases_fn()
        return cast(Mapping[str, object], raw) if isinstance(raw, Mapping) else {}
    except Exception:
        return {}


def _resolve_single_alias_hop(model: str, registry: object | None) -> str | None:
    if model in litellm.model_alias_map:
        mapped: Final = litellm.model_alias_map[model]
        if isinstance(mapped, str) and mapped:
            return mapped

    if registry is None:
        return None

    if _router_has_exact_group(registry, model):
        return None

    resolve_fn: Final = getattr(registry, "resolve", None)
    if callable(resolve_fn):
        try:
            exact: Final = resolve_fn(model, kind="alias")
            if isinstance(exact, str) and exact:
                return exact
        except Exception:
            pass

    aliases: Final = _router_aliases(registry)
    if not aliases:
        return None

    exact_target: Final = _extract_alias_target(aliases.get(model))
    if exact_target is not None:
        return exact_target

    wildcard_entries: Final = tuple(
        (index, pattern, target)
        for index, (pattern, entry) in enumerate(aliases.items())
        if isinstance(pattern, str)
        and _is_wildcard_pattern(pattern)
        and (target := _extract_alias_target(entry)) is not None
    )
    for _index, pattern, target in sorted(wildcard_entries, key=_wildcard_specificity_key, reverse=True):
        if fnmatch.fnmatchcase(model, pattern):
            return target

    return None


def _resolve_deployment_group(model: object) -> str | None:
    if not isinstance(model, str) or not model:
        return None
    registry: Final = _get_router_registry()
    resolve_fn: Final = getattr(registry, "resolve", None)
    if not callable(resolve_fn):
        return None
    try:
        resolved: Final = resolve_fn(model, kind="from_id")
    except Exception:
        return None
    return resolved if isinstance(resolved, str) and resolved else None


def _resolve_model(model: object) -> str | None:
    if not isinstance(model, str) or not model:
        return None

    registry: Final = _get_router_registry()
    current = model  # rebind-ok: bounded alias hop traversal
    visited: Final[set[str]] = {current}
    for _ in range(_MAX_ALIAS_HOPS):
        next_target = _resolve_single_alias_hop(current, registry)
        if next_target is None or next_target in visited:
            break
        visited.add(next_target)
        current = next_target
    return current


def _batch_models(model: object, call_type: str, data: Mapping[str, object]) -> tuple[str, ...]:
    if (
        call_type != "acompletion"
        or not isinstance(model, str)
        or "," not in model
        or "api_key" in data
        or "api_base" in data
        or _get_llm_router() is None
    ):
        return ()
    return tuple(part.strip() for part in model.split(",") if part.strip())


def _get_requested_model(data: Mapping[str, object]) -> object:
    requested_model: Final = _field(data.get("proxy_server_request"), "client_requested_model")
    if isinstance(requested_model, str) and requested_model:
        return requested_model
    body: Final = _field(data.get("proxy_server_request"), "body")
    model: Final = _field(body, "model")
    return model if isinstance(model, str) and model else data.get("model")


def _get_user_agent(data: Mapping[str, object]) -> str:
    headers: Final = _field(data.get("proxy_server_request"), "headers")
    if isinstance(headers, Mapping):
        for key, value in headers.items():
            if isinstance(key, str) and key.lower() == "user-agent" and isinstance(value, str) and value.strip():
                return value.strip()
        return ""
    candidates: Final = (
        _field(data.get("metadata"), "user_agent"),
        _field(data.get("litellm_metadata"), "user_agent"),
    )
    return next((value.strip() for value in candidates if isinstance(value, str) and value.strip()), "")


def _parse_version(value: str) -> tuple[int, int, int] | None:
    if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value) is None:
        return None
    major, minor, patch = value.split(".")
    try:
        return int(major), int(minor), int(patch)
    except ValueError:
        return None


def _parse_client(value: str) -> _ClientMinimum | _PolicyError:
    name, separator, version = value.strip().rpartition("/")
    minimum: Final = _parse_version(version)
    if not separator or re.fullmatch(r"[^\s/,;:]+(?: [^\s/,;:]+)*", name) is None or minimum is None:
        return _INVALID_POLICY
    return _ClientMinimum(name, version, minimum)


def _parse_rule(value: str) -> _ModelRule | _PolicyError:
    pattern, separator, client_text = value.rpartition(":")
    if not separator or not pattern.strip():
        return _INVALID_POLICY
    clients: Final = tuple(_parse_client(client) for client in client_text.split(","))
    error: Final = next((client for client in clients if isinstance(client, _PolicyError)), None)
    if error is not None:
        return error
    return _ModelRule(pattern.strip(), tuple(client for client in clients if isinstance(client, _ClientMinimum)))


def _check_version(client: _ClientMinimum, version_token: str) -> _PolicyError | None:
    version: Final = version_token.split("-")[0].split("+")[0]
    current: Final = _parse_version(version)
    if current is None:
        return _PolicyError(400, f"Invalid {client.name} version")
    if current < client.minimum:
        return _PolicyError(
            400,
            f"{client.name} version must be >= {client.minimum_text}. "
            f"Please update {client.name} to the latest version.",
        )
    return None


def _check_client(rule: _ModelRule, user_agent: str) -> _PolicyError | None:
    if not user_agent:
        return _PolicyError(403, "Missing User-Agent header")
    candidates: Final = tuple(
        (client, re.search(rf"(?:^|\s){re.escape(client.name)}/(\S*)", user_agent, re.IGNORECASE))
        for client in rule.clients
    )
    return next(
        (_check_version(client, match.group(1)) for client, match in candidates if match is not None),
        _PolicyError(403, "Only configured clients are allowed for this model"),
    )


def _check_policy(data: Mapping[str, object], policy: str, call_type: str) -> _PolicyError | None:
    if not policy:
        return None
    requested: Final = _get_requested_model(data)
    batch: Final = _batch_models(data.get("model"), call_type, data)
    models: Final = tuple(dict.fromkeys(name for name in (requested, *batch) if isinstance(name, str) and name))
    if not models:
        return None
    rules: Final = tuple(_parse_rule(value.strip()) for value in policy.split(";") if value.strip())
    error: Final = next((rule for rule in rules if isinstance(rule, _PolicyError)), None)
    if error is not None:
        return error
    user_agent: Final = _get_user_agent(data)
    for model in models:
        rule = next(
            (entry for entry in rules if isinstance(entry, _ModelRule) and fnmatch.fnmatchcase(model, entry.pattern)),
            None,
        )
        if rule is not None and (refusal := _check_client(rule, user_agent)) is not None:
            return refusal
    return None


class ModelClientRestrictionHook(CustomLogger):
    async def async_pre_call_hook(
        self,
        user_api_key_dict: UserAPIKeyAuth,
        cache: DualCache,
        data: dict[str, object],
        call_type: CallTypesLiteral | str,
    ) -> dict[str, object]:
        policy: Final = os.getenv(MODEL_CLIENT_RESTRICTIONS_ENV_VAR, "")
        error: Final = _check_policy(data, policy, _normalize_call_type(call_type))
        if error is not None:
            raise HTTPException(status_code=error.status_code, detail=error.detail)
        return data


class EndpointModelRoutingHook(CustomLogger):
    @staticmethod
    def _get_configured_models(environment_variable: str) -> tuple[str, ...]:
        configured_models: Final = os.getenv(environment_variable, "")
        return tuple(model.strip() for model in configured_models.split(",") if model.strip())

    @staticmethod
    def _matches_model(model: object, patterns: tuple[str, ...]) -> bool:
        return isinstance(model, str) and any(fnmatch.fnmatchcase(model, pattern) for pattern in patterns)

    @staticmethod
    def _get_display_model(data: Mapping[str, object], resolved_model: object) -> object:
        body: Final = _field(data.get("proxy_server_request"), "body")
        requested_model: Final = _field(body, "model")
        if isinstance(requested_model, str) and requested_model:
            return requested_model
        return resolved_model

    async def async_pre_call_hook(
        self,
        user_api_key_dict: UserAPIKeyAuth,
        cache: DualCache,
        data: dict[str, object],
        call_type: CallTypesLiteral | str,
    ) -> dict[str, object]:
        anthropic_only_models: Final = self._get_configured_models(ANTHROPIC_ONLY_MODELS_ENV_VAR)
        openai_only_models: Final = self._get_configured_models(OPENAI_ONLY_MODELS_ENV_VAR)
        if not anthropic_only_models and not openai_only_models:
            return data

        normalized_call_type: Final = _normalize_call_type(call_type)
        model: Final = data.get("model")
        prevision_model: Final = self._get_display_model(data, model)
        requested_model: Final = _get_requested_model(data)
        batch: Final = _batch_models(model, normalized_call_type, data)
        base_candidates: Final = (requested_model, prevision_model, model, *batch)
        resolved_candidates: Final = tuple(
            resolved
            for name in base_candidates
            for resolved in (_resolve_model(name), _resolve_deployment_group(name))
        )
        models: Final = (*base_candidates, *resolved_candidates)
        display_model: Final = requested_model

        if (
            any(self._matches_model(candidate, anthropic_only_models) for candidate in models)
            and normalized_call_type != ANTHROPIC_MESSAGES_CALL_TYPE
        ):
            raise HTTPException(
                status_code=400,
                detail=f"Model '{display_model}' is only available through /v1/messages",
            )

        if (
            any(self._matches_model(candidate, openai_only_models) for candidate in models)
            and normalized_call_type not in OPENAI_CALL_TYPES
        ):
            raise HTTPException(
                status_code=400,
                detail=f"Model '{display_model}' is only available through OpenAI endpoints",
            )

        return data


class AliasRouterHook(CustomLogger):
    async def async_pre_call_hook(
        self,
        user_api_key_dict: UserAPIKeyAuth,
        cache: DualCache,
        data: dict[str, object],
        call_type: CallTypesLiteral | str,
    ) -> Exception | str | dict[str, object] | None:
        try:
            request_model: Final = data.get("model")
            if not isinstance(request_model, str) or not request_model:
                return None
            if _batch_models(request_model, _normalize_call_type(call_type), data):
                return None
            resolved: Final = _resolve_model(request_model)
            if resolved is not None and resolved != request_model:
                return {**data, "model": resolved}
            return None
        except Exception:
            verbose_logger.exception("AliasRouterHook: failed to resolve model alias")
            return None


def _with_user_agent(headers: object, user_agent: str) -> dict[str, object]:
    source: Final[Mapping[str, object]] = cast(Mapping[str, object], headers) if isinstance(headers, Mapping) else {}
    return {
        **{key: value for key, value in source.items() if key.lower() != "user-agent"},
        "User-Agent": user_agent,
    }


def _with_scoped_user_agent(scoped: object, user_agent: str) -> object:
    if isinstance(scoped, Mapping):
        entry: Final = cast(Mapping[str, object], scoped)
        return {**entry, "extra_headers": _with_user_agent(entry.get("extra_headers"), user_agent)}
    if isinstance(scoped, (list, tuple)):
        return tuple(
            _with_scoped_user_agent(entry, user_agent) for entry in cast(list[object] | tuple[object, ...], scoped)
        )
    return scoped


class ClientUserAgentHook(CustomLogger):
    async def async_pre_call_deployment_hook(
        self, kwargs: dict[str, object], call_type: CallTypes | str | None
    ) -> dict[str, object] | None:
        if os.environ.get(FORWARD_CLIENT_USER_AGENT_ENV_VAR, "").lower() != "true":
            return None
        normalized_call_type: Final = _normalize_call_type(call_type) if call_type is not None else ""
        if normalized_call_type not in USER_AGENT_FORWARD_CALL_TYPES:
            return None
        request: Final = kwargs.get("proxy_server_request")
        if not isinstance(request, Mapping):
            return None
        ingress: Final = cast(Mapping[str, object], request).get("headers")
        client_agent: Final = (
            next(
                (
                    value
                    for key, value in cast(Mapping[str, object], ingress).items()
                    if isinstance(key, str) and key.lower() == "user-agent"
                ),
                None,
            )
            if isinstance(ingress, Mapping)
            else None
        )
        default_agent: Final = cast(str, get_default_headers()["User-Agent"])
        safe_client: Final = (
            client_agent.strip()
            if isinstance(client_agent, str) and "\r" not in client_agent and "\n" not in client_agent
            else ""
        )
        user_agent: Final = (
            safe_client
            if safe_client == default_agent or safe_client.endswith(f" {default_agent}")
            else f"{safe_client} {default_agent}"
            if safe_client
            else default_agent
        )
        headers: Final = (
            litellm.headers
            if normalized_call_type == "acompletion" and not kwargs.get("headers") and not kwargs.get("extra_headers")
            else kwargs.get("headers")
        )
        return {
            **kwargs,
            "headers": _with_user_agent(headers, user_agent),
            "extra_headers": _with_user_agent(kwargs.get("extra_headers"), user_agent),
            **(
                {"provider_specific_header": _with_scoped_user_agent(kwargs["provider_specific_header"], user_agent)}
                if "provider_specific_header" in kwargs
                else {}
            ),
        }


def _snapshot_value(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _snapshot_value(item) for key, item in cast(Mapping[str, object], value).items()}
    if isinstance(value, list):
        return [_snapshot_value(item) for item in cast(list[object], value)]
    if isinstance(value, tuple):
        return tuple(_snapshot_value(item) for item in cast(tuple[object, ...], value))
    return value


class FastModeHook(CustomLogger):
    def __init__(self) -> None:
        super().__init__()
        self._synced_pairs: tuple[tuple[str, str], ...] = ()
        self._synced_sources: Mapping[str, dict[str, object] | None] = {}
        self._registered_keys: frozenset[str] = frozenset()

    @staticmethod
    def _resolve_source_row(base_model: str) -> Mapping[str, object] | None:
        source_name: Final = (
            base_model.removeprefix("anthropic/") if base_model.startswith("anthropic/") else base_model
        )
        source_row: Final = litellm.model_cost.get(source_name)
        if isinstance(source_row, Mapping):
            return cast(Mapping[str, object], source_row)
        fallback_row: Final = litellm.model_cost.get(base_model)
        return cast(Mapping[str, object], fallback_row) if isinstance(fallback_row, Mapping) else None

    @classmethod
    def _snapshot_sources(cls, pairs: tuple[tuple[str, str], ...]) -> dict[str, dict[str, object] | None]:
        base_models: Final = tuple(dict.fromkeys(base_model for _model, base_model in pairs))
        return {
            base_model: (
                cast(dict[str, object], _snapshot_value(source_row))
                if (source_row := cls._resolve_source_row(base_model)) is not None
                else None
            )
            for base_model in base_models
        }

    def _registered_entries_intact(self) -> bool:
        for key in self._registered_keys:
            row = litellm.model_cost.get(key)
            if not isinstance(row, Mapping) or row.get("supports_speed") is not True:
                return False
        return True

    @staticmethod
    def _all_deployments(registry: object) -> tuple[Mapping[str, object], ...]:
        all_fn: Final = getattr(registry, "all", None)
        if not callable(all_fn):
            return ()
        try:
            deployments: Final = all_fn()
        except Exception:
            return ()
        if not isinstance(deployments, (list, tuple)):
            return ()
        return tuple(cast(Mapping[str, object], entry) for entry in deployments if isinstance(entry, Mapping))

    @classmethod
    def _iter_anthropic_deployments(cls, registry: object) -> tuple[tuple[str, str], ...]:
        pairs: list[tuple[str, str]] = []
        for entry in cls._all_deployments(registry):
            litellm_params: Final = entry.get("litellm_params")
            model_info: Final = entry.get("model_info")
            if not isinstance(litellm_params, Mapping) or not isinstance(model_info, Mapping):
                continue
            model: Final = litellm_params.get("model")
            base_model: Final = model_info.get("base_model")
            if (
                isinstance(model, str)
                and model.startswith("anthropic/")
                and isinstance(base_model, str)
                and base_model
            ):
                pairs.append((model, base_model))
        return tuple(sorted(set(pairs)))

    @classmethod
    def _resolve_locked_param(cls, registry: object, model: object, param_name: str) -> str | None:
        if not isinstance(model, str) or not model:
            return None
        deployments: Final = cls._all_deployments(registry)
        if not deployments:
            return None

        for entry in deployments:
            model_info = entry.get("model_info")
            if isinstance(model_info, Mapping) and model_info.get("id") == model:
                litellm_params = entry.get("litellm_params")
                if not isinstance(litellm_params, Mapping):
                    return None
                value = litellm_params.get(param_name)
                return value.strip() if isinstance(value, str) and value.strip() else None

        target_model: Final = _resolve_model(model) or model
        matched_values: list[str | None] = []
        for entry in deployments:
            if entry.get("model_name") != target_model:
                continue
            litellm_params = entry.get("litellm_params")
            raw_value = litellm_params.get(param_name) if isinstance(litellm_params, Mapping) else None
            matched_values.append(raw_value.strip() if isinstance(raw_value, str) and raw_value.strip() else None)

        if not matched_values or any(value is None for value in matched_values):
            return None
        unique_values: Final = frozenset(value for value in matched_values if value is not None)
        return next(iter(unique_values)) if len(unique_values) == 1 else None

    @staticmethod
    def _apply_locked_param(data: dict[str, object], param_name: str, locked_value: str) -> dict[str, object]:
        extra_body: Final = data.get("extra_body")
        has_extra_override: Final = isinstance(extra_body, Mapping) and param_name in extra_body
        if data.get(param_name) == locked_value and not has_extra_override:
            return data
        updated: dict[str, object] = {**data, param_name: locked_value}
        if has_extra_override and isinstance(extra_body, Mapping):
            updated["extra_body"] = {
                key: value for key, value in cast(Mapping[str, object], extra_body).items() if key != param_name
            }
        return updated

    def sync_from_router(self) -> int:
        registry: Final = _get_router_registry()
        if registry is None:
            return 0
        pairs: Final = self._iter_anthropic_deployments(registry)
        if not pairs:
            return 0

        current_sources: Final = self._snapshot_sources(pairs)
        if (
            pairs == self._synced_pairs
            and current_sources == self._synced_sources
            and self._registered_entries_intact()
        ):
            return 0

        registrations: dict[str, dict[str, object]] = {}
        for model, base_model in pairs:
            bare_model = model.removeprefix("anthropic/")
            if not bare_model:
                continue
            source_row = current_sources.get(base_model)
            if source_row is None:
                continue
            if base_model.startswith("anthropic/"):
                existing_pse = source_row.get("provider_specific_entry")
                pse: dict[str, object] = (
                    {**dict(cast(Mapping[str, object], existing_pse)), "fast": 2}
                    if isinstance(existing_pse, Mapping)
                    else {"fast": 2}
                )
                cloned: dict[str, object] = {
                    **source_row,
                    "litellm_provider": "anthropic",
                    "supports_speed": True,
                    "supports_fast_mode": True,
                    "provider_specific_entry": pse,
                }
                registrations[base_model] = cloned
                registrations[bare_model] = cloned
                registrations[model] = cloned
            elif source_row.get("supports_speed") is True:
                copied: dict[str, object] = dict(source_row)
                registrations[bare_model] = copied
                registrations[model] = copied

        if not registrations:
            self._synced_pairs = pairs
            self._synced_sources = current_sources
            self._registered_keys = frozenset()
            return 0

        litellm.register_model(registrations, persist_across_reloads=True)
        self._synced_pairs = pairs
        self._synced_sources = self._snapshot_sources(pairs)
        self._registered_keys = frozenset(key for key in registrations if key in litellm.model_cost)
        return len(registrations)

    async def async_pre_call_hook(
        self,
        user_api_key_dict: UserAPIKeyAuth,
        cache: DualCache,
        data: dict[str, object],
        call_type: CallTypesLiteral | str,
    ) -> dict[str, object]:
        normalized_call_type: Final = _normalize_call_type(call_type)
        if normalized_call_type == ANTHROPIC_MESSAGES_CALL_TYPE:
            try:
                self.sync_from_router()
            except Exception:
                verbose_logger.exception("FastModeHook: failed to register anthropic fast pricing")

        locked_param: Final = (
            "speed"
            if normalized_call_type == ANTHROPIC_MESSAGES_CALL_TYPE
            else "service_tier"
            if normalized_call_type in OPENAI_TIER_CALL_TYPES
            else None
        )
        if locked_param is None:
            return data

        try:
            registry: Final = _get_router_registry()
            if registry is None:
                return data
            locked_value: Final = self._resolve_locked_param(registry, data.get("model"), locked_param)
            if locked_value is None:
                return data
            return self._apply_locked_param(data, locked_param, locked_value)
        except Exception:
            verbose_logger.exception("FastModeHook: failed to enforce locked fast-mode parameter")
            return data


class _NoRetryRule(NamedTuple):
    status: int | None
    match: tuple[str, ...]
    match_regex: tuple[re.Pattern[str], ...]


DEFAULT_NO_RETRY_RULES: Final[tuple[_NoRetryRule, ...]] = (
    _NoRetryRule(
        status=400,
        match=("cyber_policy", "possible cybersecurity risk"),
        match_regex=(),
    ),
)

_NO_RETRY_ABORT_BOX: Final[contextvars.ContextVar[list[Exception] | None]] = (
    contextvars.ContextVar("_tamntlib_no_retry_abort_box", default=None)
)

_EXCEPTION_TYPE_STATUS_MAP: Final[Mapping[str, int]] = {
    "BadRequestError": 400,
    "ContentPolicyViolationError": 400,
    "ContextWindowExceededError": 400,
    "AuthenticationError": 401,
    "PermissionDeniedError": 403,
    "NotFoundError": 404,
    "Timeout": 408,
    "UnprocessableEntityError": 422,
    "RateLimitError": 429,
    "InternalServerError": 500,
    "APIConnectionError": 500,
    "BadGatewayError": 502,
    "ServiceUnavailableError": 503,
}

_ERROR_CODE_STATUS_RE: Final = re.compile(r"\bError code:\s*(\d{3})\b")


def _parse_no_retry_rules(raw: str | None) -> tuple[_NoRetryRule, ...]:
    if raw is None or not raw.strip():
        return DEFAULT_NO_RETRY_RULES
    try:
        parsed: object = json.loads(raw)
    except json.JSONDecodeError as exc:
        verbose_logger.error(
            "NoRetryErrorHook: invalid JSON in %s (%s); falling back to built-in default rules",
            NO_RETRY_ERRORS_ENV_VAR,
            exc,
        )
        return DEFAULT_NO_RETRY_RULES
    if not isinstance(parsed, list):
        verbose_logger.error(
            "NoRetryErrorHook: %s must be a JSON array; falling back to built-in default rules",
            NO_RETRY_ERRORS_ENV_VAR,
        )
        return DEFAULT_NO_RETRY_RULES

    rules: list[_NoRetryRule] = []
    for index, entry in enumerate(cast(list[object], parsed)):
        if not isinstance(entry, Mapping):
            verbose_logger.error("NoRetryErrorHook: skipping non-object rule at index %d", index)
            continue
        item = cast(Mapping[str, object], entry)

        raw_status = item.get("status")
        status: int | None = None
        if raw_status is not None:
            if type(raw_status) is not int or not (100 <= raw_status <= 599):
                verbose_logger.error(
                    "NoRetryErrorHook: skipping rule %d with invalid status %r", index, raw_status
                )
                continue
            status = raw_status

        raw_match = item.get("match")
        match_terms: list[str] = []
        if raw_match is not None:
            if not isinstance(raw_match, list) or not all(isinstance(v, str) for v in raw_match):
                verbose_logger.error("NoRetryErrorHook: skipping rule %d with invalid 'match' list", index)
                continue
            match_terms = [v.lower() for v in cast(list[str], raw_match) if v]

        raw_regex = item.get("match_regex")
        compiled_regex: list[re.Pattern[str]] = []
        if raw_regex is not None:
            if not isinstance(raw_regex, list) or not all(isinstance(v, str) for v in raw_regex):
                verbose_logger.error("NoRetryErrorHook: skipping rule %d with invalid 'match_regex' list", index)
                continue
            regex_ok = True
            for pattern_text in cast(list[str], raw_regex):
                if not pattern_text:
                    continue
                try:
                    compiled_regex.append(re.compile(pattern_text))
                except re.error as exc:
                    verbose_logger.error(
                        "NoRetryErrorHook: skipping rule %d with invalid regex %r: %s",
                        index,
                        pattern_text,
                        exc,
                    )
                    regex_ok = False
                    break
            if not regex_ok:
                continue

        if not match_terms and not compiled_regex:
            verbose_logger.error(
                "NoRetryErrorHook: skipping rule %d with no non-empty 'match' or 'match_regex' patterns",
                index,
            )
            continue

        rules.append(_NoRetryRule(status=status, match=tuple(match_terms), match_regex=tuple(compiled_regex)))

    return tuple(rules)


def _unwrap_upstream_exception(exc: Exception) -> Exception:
    current = exc
    seen: set[int] = {id(current)}
    for _ in range(5):
        if type(current).__name__ != "MidStreamFallbackError":
            break
        inner = getattr(current, "original_exception", None)
        if not isinstance(inner, Exception) or id(inner) in seen:
            break
        seen.add(id(inner))
        current = inner
    return current


def _valid_http_status(value: object) -> int | None:
    if type(value) is int:
        return value if 100 <= value <= 599 else None
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isascii() and stripped.isdigit():
            parsed = int(stripped)
            return parsed if 100 <= parsed <= 599 else None
    return None


def _extract_exception_status(exc: Exception) -> int | None:
    status = _valid_http_status(getattr(exc, "status_code", None))
    if status is not None:
        return status
    response = getattr(exc, "response", None)
    return _valid_http_status(getattr(response, "status_code", None))


def _extract_exception_texts(exc: Exception, wrapper: Exception | None = None) -> tuple[str, ...]:
    candidates: list[str] = []

    def _add(value: object) -> None:
        if isinstance(value, str) and value:
            candidates.append(value)

    try:
        _add(str(exc))
    except Exception:
        pass
    try:
        _add(getattr(exc, "message", None))
    except Exception:
        pass
    try:
        body = getattr(exc, "body", None)
        if isinstance(body, str):
            _add(body)
        elif isinstance(body, (Mapping, list)):
            _add(json.dumps(body, ensure_ascii=False, default=str))
    except Exception:
        pass
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            _add(getattr(response, "text", None))
        except Exception:
            # Unread streaming httpx.Response raises httpx.ResponseNotRead on .text access.
            pass
    if wrapper is not None and wrapper is not exc:
        try:
            _add(str(wrapper))
        except Exception:
            pass
    return tuple(dict.fromkeys(candidates))


def _suppress_retry_budget(exc: Exception) -> Exception:
    try:
        setattr(exc, "num_retries", 0)
    except Exception:
        pass
    return exc


def _rule_matches(rule: _NoRetryRule, status: int | None, texts: tuple[str, ...]) -> bool:
    if rule.status is not None and status != rule.status:
        return False
    for text in texts:
        lowered = text.lower()
        if any(needle in lowered for needle in rule.match):
            return True
        if any(pattern.search(text) is not None for pattern in rule.match_regex):
            return True
    return False


def _matches_previous_model_entry(
    entry: object, rules: tuple[_NoRetryRule, ...]
) -> tuple[bool, int, str, str, str]:
    if not isinstance(entry, Mapping):
        return False, 0, "", "", ""
    record = cast(Mapping[str, object], entry)
    exc_str = str(record.get("exception_string") or "")
    exc_type = str(record.get("exception_type") or "")
    failed_model = str(record.get("model") or "")
    texts = tuple(t for t in (exc_str, exc_type) if t)
    if not texts:
        return False, 0, "", "", ""

    status = _valid_http_status(record.get("status_code")) or _valid_http_status(
        record.get("exception_status_code")
    )
    if status is None and exc_str:
        status_match = _ERROR_CODE_STATUS_RE.search(exc_str)
        if status_match is not None:
            status = _valid_http_status(int(status_match.group(1)))
    if status is None and exc_type in _EXCEPTION_TYPE_STATUS_MAP:
        status = _EXCEPTION_TYPE_STATUS_MAP[exc_type]

    for rule in rules:
        if _rule_matches(rule, status, texts):
            effective_status = status if status is not None else 500
            return True, effective_status, exc_str or exc_type, exc_type, failed_model
    return False, 0, "", "", ""


def _build_fallback_exception(status: int, message: str, model: str, exc_type: str = "") -> Exception:
    if exc_type == "APIConnectionError":
        return _suppress_retry_budget(APIConnectionError(message=message, llm_provider="", model=model))
    if status == 400:
        return _suppress_retry_budget(BadRequestError(message=message, model=model, llm_provider=""))
    if status == 429:
        return _suppress_retry_budget(RateLimitError(message=message, llm_provider="", model=model))
    if status == 500:
        return _suppress_retry_budget(InternalServerError(message=message, llm_provider="", model=model))
    if status == 503:
        return _suppress_retry_budget(ServiceUnavailableError(message=message, llm_provider="", model=model))
    return _suppress_retry_budget(APIError(status_code=status, message=message, llm_provider="", model=model))


def _extract_request_metadata(kwargs: Mapping[str, object]) -> Mapping[str, object]:
    litellm_meta = kwargs.get("litellm_metadata")
    if isinstance(litellm_meta, Mapping):
        return cast(Mapping[str, object], litellm_meta)
    meta = kwargs.get("metadata")
    if isinstance(meta, Mapping):
        return cast(Mapping[str, object], meta)
    return {}


class NoRetryErrorHook(CustomLogger):
    def __init__(self) -> None:
        super().__init__()
        self._cache: tuple[str | None, tuple[_NoRetryRule, ...]] | None = None

    def _get_rules(self) -> tuple[_NoRetryRule, ...]:
        raw = os.environ.get(NO_RETRY_ERRORS_ENV_VAR)
        cached = self._cache
        if cached is not None and cached[0] == raw:
            return cached[1]
        parsed = _parse_no_retry_rules(raw)
        self._cache = (raw, parsed)
        return parsed

    def _record_if_matched(self, raw_exc: object) -> None:
        if not isinstance(raw_exc, Exception):
            return
        rules = self._get_rules()
        if not rules:
            return
        exc = _unwrap_upstream_exception(raw_exc)
        status = _extract_exception_status(exc)
        if status is None and raw_exc is not exc:
            status = _extract_exception_status(raw_exc)
        texts = _extract_exception_texts(exc, wrapper=raw_exc if raw_exc is not exc else None)
        if any(_rule_matches(rule, status, texts) for rule in rules):
            box = _NO_RETRY_ABORT_BOX.get()
            if box is not None and not box:
                box.append(_suppress_retry_budget(exc))

    async def async_pre_call_hook(
        self,
        user_api_key_dict: UserAPIKeyAuth,
        cache: DualCache,
        data: dict[str, object],
        call_type: CallTypesLiteral | str,
    ) -> dict[str, object]:
        _NO_RETRY_ABORT_BOX.set([])
        return data

    async def async_post_call_failure_deployment_hook(
        self,
        request_data: Mapping[str, object],
        exception: Exception,
        call_type: CallTypes | None,
        fallback_depth: int | None = None,
    ) -> None:
        self._record_if_matched(exception)

    async def async_log_failure_event(
        self,
        kwargs: dict[str, object],
        response_obj: object,
        start_time: object,
        end_time: object,
    ) -> None:
        if isinstance(kwargs, Mapping):
            self._record_if_matched(kwargs.get("exception"))

    async def async_pre_call_deployment_hook(
        self, kwargs: dict[str, object], call_type: CallTypes | str | None
    ) -> dict[str, object] | None:
        meta = _extract_request_metadata(kwargs)
        previous_models = meta.get("previous_models")
        attempted_retries = meta.get("attempted_retries")
        attempted_fallbacks = meta.get("attempted_fallbacks")
        fallback_depth = kwargs.get("fallback_depth")
        is_first_attempt = (
            not previous_models
            and not fallback_depth
            and attempted_retries in (None, 0)
            and attempted_fallbacks in (None, 0)
        )
        if is_first_attempt:
            _NO_RETRY_ABORT_BOX.set([])
            return None

        rules = self._get_rules()
        if not rules:
            return None

        box = _NO_RETRY_ABORT_BOX.get()
        if box:
            raise box[0]

        if isinstance(previous_models, (list, tuple)) and previous_models:
            for entry in reversed(previous_models):
                matched, status, message, exc_type, failed_model = _matches_previous_model_entry(entry, rules)
                if matched:
                    raise _build_fallback_exception(
                        status,
                        message,
                        failed_model or str(kwargs.get("model") or ""),
                        exc_type=exc_type,
                    )

        return None


client_restriction: Final = ModelClientRestrictionHook()
endpoint_routing: Final = EndpointModelRoutingHook()
alias_router: Final = AliasRouterHook()
fast_mode: Final = FastModeHook()
client_user_agent: Final = ClientUserAgentHook()
no_retry_errors: Final = NoRetryErrorHook()
