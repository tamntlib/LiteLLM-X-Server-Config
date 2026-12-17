#!/usr/bin/env python3
"""Refresh Claude/GPT model aliases, base_model mappings, GPT-Image refs, and CPA codex aliases."""

from __future__ import annotations

import argparse
import copy
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts._lib.atomic_write import write_private_text
from scripts._lib.json_merge import deep_merge
from scripts._lib.yaml_codec import YamlError, loads_yaml

DEFAULT_LITELLM_CONFIG = REPO_ROOT / "configs/litellm/config.json"
DEFAULT_CPA_CONFIG = REPO_ROOT / "configs/cli-proxy-api/config.yaml"
DEFAULT_POLICY_FILE = REPO_ROOT / "configs/model-refresh.json"
VALID_TARGETS = ("litellm", "cli-proxy-api")


class UpdateError(ValueError):
    """Safe, actionable error text that never includes response/config values."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward credentials to a redirect target.


def fetch_latest(api_key, lines, *, open_url=None, ignore=None, ignored_out=None):
    """The Anthropic catalogue is newest-first; select by line, never ID parsing."""
    if not api_key or not api_key.strip():
        raise UpdateError("ANTHROPIC_API_KEY is required")
    ignore_set = frozenset(ignore or ())
    open_url = open_url or build_opener(_NoRedirect()).open
    latest = {}
    ignored_seen = {}
    cursor = None
    seen = set()
    for _ in range(100):
        query = {"limit": 1000, "lifecycle[]": "active"}
        if cursor is not None:
            query["after_id"] = cursor
        request = Request(
            "https://api.anthropic.com/v1/models?" + urlencode(query),
            headers={
                "Authorization": "Bearer " + api_key,
                "anthropic-version": "2026-10-21",
                "Accept": "application/json",
            },
        )
        with open_url(request, timeout=30) as response:
            page = json.load(response)
        if not isinstance(page, dict) or not isinstance(page.get("data"), list):
            raise UpdateError("Invalid Models API response")
        for model in page["data"]:
            if not isinstance(model, dict):
                raise UpdateError("Invalid Models API model entry")
            line = model.get("line")
            if not isinstance(line, str) or line not in lines or line in latest:
                continue
            if model.get("lifecycle") != "active":
                continue
            model_id = model.get("id")
            if not isinstance(model_id, str) or not model_id.strip():
                raise UpdateError("Invalid Models API model ID")
            if model_id in ignore_set:
                ignored_seen.setdefault(line, model_id)
                continue
            latest[line] = model_id
        if lines <= latest.keys():
            return latest
        if page.get("has_more") is False:
            break
        cursor = page.get("last_id")
        if page.get("has_more") is not True or not isinstance(cursor, str) or not cursor or cursor in seen:
            raise UpdateError("Invalid or repeated Models API pagination cursor")
        seen.add(cursor)
    if ignored_out is not None:
        for line in lines - latest.keys():
            if line in ignored_seen:
                ignored_out[line] = ignored_seen[line]
    missing = lines - latest.keys() - ignored_seen.keys()
    if missing:
        raise UpdateError(f"No active model found for required lines: {', '.join(sorted(missing))}")
    return latest


GPT_TEXT_LINES = frozenset({"astra", "sol", "terra", "luna"})
GPT_IMAGE_LINES = frozenset({"flare", "sunburst"})
GPT_TEXT_MODEL = re.compile(r"gpt-(?P<version>\d+(?:\.\d+)*)-(?P<line>astra|sol|terra|luna)")
GPT_IMAGE_MODEL = re.compile(r"gpt-image-(?P<version>\d+(?:\.\d+)*)-(?P<line>flare|sunburst)")
GPT_MODEL = GPT_TEXT_MODEL
GPT_TEXT_ALIAS = re.compile(r"(?P<prefix>(?:[^/]+/)*)" + GPT_TEXT_MODEL.pattern)
GPT_IMAGE_ALIAS = re.compile(r"(?P<prefix>(?:[^/]+/)*)" + GPT_IMAGE_MODEL.pattern)
GPT_ALIAS = GPT_TEXT_ALIAS


def _match_openai_model(model_id):
    return GPT_TEXT_MODEL.fullmatch(model_id) or GPT_IMAGE_MODEL.fullmatch(model_id)


def _select_highest_version(candidates, lines, pattern_fn):
    latest = {}
    versions = {}
    for model_id in candidates:
        match = pattern_fn(model_id)
        if match is None or match["line"] not in lines:
            continue
        line = match["line"]
        version = tuple(int(part) for part in match["version"].split("."))
        if line in versions and version == versions[line] and latest[line] != model_id:
            raise UpdateError("Ambiguous OpenAI model versions for a required line")
        if line not in versions or version > versions[line]:
            versions[line] = version
            latest[line] = model_id
    return latest


def fetch_latest_openai(api_key, lines, *, open_url=None, ignore=None, ignored_out=None):
    """Select the highest numeric canonical GPT / GPT-Image version per configured line.

    OpenAI provides no line field or release ordering. Do not use `created`
    as a release date or mix dated snapshots/previews into canonical aliases.
    """
    if not api_key or not api_key.strip():
        raise UpdateError("OPENAI_API_KEY is required")
    ignore_set = frozenset(ignore or ())
    open_url = open_url or build_opener(_NoRedirect()).open
    request = Request(
        "https://api.openai.com/v1/models",
        headers={"Authorization": "Bearer " + api_key, "Accept": "application/json"},
    )
    with open_url(request, timeout=30) as response:
        page = json.load(response)
    if not isinstance(page, dict) or page.get("object") != "list" or not isinstance(page.get("data"), list):
        raise UpdateError("Invalid OpenAI Models API response")
    candidates = []
    ignored_candidates = []
    seen = set()
    today = datetime.now(timezone.utc).date()
    for model in page["data"]:
        if not isinstance(model, dict) or not isinstance(model.get("id"), str):
            raise UpdateError("Invalid OpenAI Models API model entry")
        model_id = model["id"]
        match = _match_openai_model(model_id)
        if match is None or match["line"] not in lines:
            continue
        if model_id in seen:
            raise UpdateError("Duplicate OpenAI model ID")
        seen.add(model_id)
        shutdown = model.get("shutdown_date")
        if shutdown is not None:
            if not isinstance(shutdown, str):
                raise UpdateError("Invalid OpenAI model shutdown date")
            try:
                shutdown_date = date.fromisoformat(shutdown)
            except ValueError as exc:
                raise UpdateError("Invalid OpenAI model shutdown date") from exc
            if shutdown_date <= today:
                continue
        if model_id in ignore_set:
            ignored_candidates.append(model_id)
            continue
        candidates.append(model_id)
    latest = _select_highest_version(candidates, lines, _match_openai_model)
    ignored_best = _select_highest_version(ignored_candidates, lines - latest.keys(), _match_openai_model)
    if ignored_out is not None:
        ignored_out.update(ignored_best)
    missing = lines - latest.keys() - ignored_best.keys()
    if missing:
        raise UpdateError("No available canonical GPT model for required lines: " + ", ".join(sorted(missing)))
    return latest


MODEL_ALIAS = re.compile(
    r"(?P<prefix>(?:[^/]+/)*)claude-(?P<line>fable|opus|sonnet|haiku)-\d+(?:-\d+)*"
)


PUBLIC_CATALOGUES = {
    "anthropic": "https://platform.claude.com/docs/en/models/overview.md",
    "openai": "https://developers.openai.com/api/docs/models.md",
}
_OPENAI_MODEL_LINK = re.compile(r"(?m)^- \[[^\]\n]+\]\(/api/docs/models/([^/()]+)\.md\):")


def _markdown_section(text, heading):
    sections = re.findall(r"(?ms)^## " + re.escape(heading) + r"[ \t]*\r?\n(.*?)(?=^## |\Z)", text)
    if len(sections) != 1:
        raise UpdateError("Public catalogue must contain one " + heading + " section")
    return sections[0]


def fetch_latest_public(provider, lines, *, open_url=None, ignore=None, ignored_out=None):
    """Read official public Markdown docs for required model lines."""
    ignore_set = frozenset(ignore or ())
    open_url = open_url or build_opener(_NoRedirect()).open
    request = Request(
        PUBLIC_CATALOGUES[provider],
        headers={"Accept": "text/markdown", "User-Agent": "model-config-refresher/1.0"},
    )
    with open_url(request, timeout=30) as response:
        content = response.read(1_048_577)
    if len(content) > 1_048_576:
        raise UpdateError("Public catalogue exceeds the size limit")
    text = content.decode("utf-8")
    latest = {}
    ignored_found = {}
    if provider == "openai":
        unknown = lines - (GPT_TEXT_LINES | GPT_IMAGE_LINES)
        if unknown:
            raise UpdateError("Unsupported OpenAI model lines: " + ", ".join(sorted(unknown)))
        text_lines = lines & GPT_TEXT_LINES
        image_lines = lines & GPT_IMAGE_LINES
        if text_lines:
            featured = _markdown_section(text, "Featured models")
            for model_id in _OPENAI_MODEL_LINK.findall(featured):
                match = GPT_TEXT_MODEL.fullmatch(model_id)
                if match is None or match["line"] not in text_lines:
                    continue
                line = match["line"]
                if line in latest and latest[line] != model_id:
                    raise UpdateError("Public catalogue has ambiguous model IDs for a required line")
                latest[line] = model_id
            for line in list(latest):
                if latest[line] in ignore_set:
                    ignored_found[line] = latest.pop(line)
        if image_lines:
            catalog = _markdown_section(text, "Browse our full catalog of models")
            all_links = _OPENAI_MODEL_LINK.findall(catalog)
            kept_links = [m for m in all_links if m not in ignore_set]
            dropped_links = [m for m in all_links if m in ignore_set]
            img_latest = _select_highest_version(kept_links, image_lines, GPT_IMAGE_MODEL.fullmatch)
            latest.update(img_latest)
            img_ignored = _select_highest_version(
                dropped_links, image_lines - img_latest.keys(), GPT_IMAGE_MODEL.fullmatch
            )
            ignored_found.update(img_ignored)
    else:
        section = _markdown_section(text, "Latest models")
        rows = re.findall(r"(?m)^\|[ \t]*Claude API ID[ \t]*\|(.*)\|[ \t]*\r?$", section)
        if len(rows) != 1:
            raise UpdateError("Public catalogue must contain one Claude API ID row")
        for model_id in re.findall(r"`([^`]+)`", rows[0]):
            match = MODEL_ALIAS.fullmatch(model_id)
            if match is None or match["prefix"] or match["line"] not in lines:
                continue
            line = match["line"]
            if line in latest and latest[line] != model_id:
                raise UpdateError("Public catalogue has ambiguous model IDs for a required line")
            latest[line] = model_id
        for line in list(latest):
            if latest[line] in ignore_set:
                ignored_found[line] = latest.pop(line)
    if ignored_out is not None:
        ignored_out.update(ignored_found)
    if lines - latest.keys() - ignored_found.keys():
        raise UpdateError("Public catalogue is missing required model lines")
    return latest


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise UpdateError("Duplicate JSON keys are not supported")
        result[key] = value
    return result


def _members(text, start):
    """Yield object keys and their token/value offsets in validated JSON."""
    decoder = json.JSONDecoder()
    position = start + 1
    while True:
        while text[position].isspace() or text[position] == ',':
            position += 1
        if text[position] == '}':
            return
        key_start = position
        key, key_end = decoder.raw_decode(text, position)
        position = key_end
        while text[position].isspace() or text[position] == ':':
            position += 1
        value_start = position
        _, position = decoder.raw_decode(text, position)
        yield key, key_start, key_end, value_start, position


def _array_items(text, start):
    """Yield array items and their token offsets in validated JSON."""
    decoder = json.JSONDecoder()
    position = start + 1
    index = 0
    while True:
        while text[position].isspace() or text[position] == ",":
            position += 1
        if text[position] == "]":
            return
        item_start = position
        value, item_end = decoder.raw_decode(text, position)
        yield index, value, item_start, item_end
        position = item_end
        index += 1


def _load_config(text):
    config = json.loads(text, object_pairs_hook=_unique_object)
    if not isinstance(config, dict):
        raise UpdateError("Config must be a JSON object")
    aliases = config.get("aliases")
    if aliases is not None:
        if not isinstance(aliases, dict):
            raise UpdateError("Config aliases must be an object")
        for alias_target in aliases.values():
            if isinstance(alias_target, dict) and "model" in alias_target and not isinstance(alias_target["model"], str):
                raise UpdateError("Alias target model must be a string")
    base_models = config.get("model_name_base_model_map", {})
    if not isinstance(base_models, dict) or any(not isinstance(v, str) for v in base_models.values()):
        raise UpdateError("model_name_base_model_map must be an object of strings")
    providers = config.get("providers")
    if providers is not None:
        if not isinstance(providers, dict):
            raise UpdateError("providers must be an object")
        for provider_cfg in providers.values():
            if not isinstance(provider_cfg, dict):
                raise UpdateError("Each provider configuration must be an object")
            interfaces = provider_cfg.get("interfaces", {})
            if not isinstance(interfaces, dict):
                raise UpdateError("Provider interfaces must be an object")
            for interface_cfg in interfaces.values():
                if not isinstance(interface_cfg, dict):
                    raise UpdateError("Each provider interface must be an object")
                models = interface_cfg.get("models", {})
                if not isinstance(models, dict):
                    raise UpdateError("Provider interface models must be an object")
                for model_cfg in models.values():
                    if model_cfg is None:
                        continue
                    if not isinstance(model_cfg, dict):
                        raise UpdateError("Each provider model configuration must be an object")
                    model_aliases = model_cfg.get("aliases")
                    if model_aliases is not None and (
                        not isinstance(model_aliases, list)
                        or any(not isinstance(item, str) for item in model_aliases)
                    ):
                        raise UpdateError("Provider model aliases must be a list of strings")
                    model_info = model_cfg.get("model_info")
                    if model_info is not None:
                        if not isinstance(model_info, dict):
                            raise UpdateError("Provider model_info must be an object")
                        base_model = model_info.get("base_model")
                        if base_model is not None and not isinstance(base_model, str):
                            raise UpdateError("Provider model base_model must be a string")
    if aliases is None and providers is None:
        raise UpdateError("Config must contain an aliases or providers object")
    access_groups = config.get("access_groups")
    if access_groups is not None:
        if isinstance(access_groups, dict):
            groups = access_groups.values()
        elif isinstance(access_groups, list):
            groups = access_groups
        else:
            raise UpdateError("access_groups must be an object or list")
        for group in groups:
            if not isinstance(group, dict):
                raise UpdateError("Each access_group entry must be an object")
            names = group.get("access_model_names")
            if names is not None and (
                not isinstance(names, list) or any(not isinstance(item, str) for item in names)
            ):
                raise UpdateError("access_group access_model_names must be a list of strings")
    return config


def _match_model(name, provider):
    if provider == "openai":
        for pattern in (GPT_TEXT_ALIAS, GPT_IMAGE_ALIAS):
            if (match := pattern.fullmatch(name)) is not None:
                return match, pattern
        return None
    if (match := MODEL_ALIAS.fullmatch(name)) is not None:
        return match, MODEL_ALIAS
    return None


def _alias_target_model(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and isinstance(value.get("model"), str):
        return value["model"]
    return None


def _iter_provider_models(config):
    for provider_name, provider_cfg in (config.get("providers") or {}).items():
        for interface_name, interface_cfg in provider_cfg.get("interfaces", {}).items():
            yield provider_name, interface_name, interface_cfg.get("models", {})


def _iter_provider_model_nodes(text):
    for provider_name, _, _, provider_start, _ in _section_members(text, "providers"):
        for field, _, _, field_start, _ in _members(text, provider_start):
            if field != "interfaces":
                continue
            for interface_name, _, _, interface_start, _ in _members(text, field_start):
                for iface_field, _, _, models_start, _ in _members(text, interface_start):
                    if iface_field != "models":
                        continue
                    for model_key, key_start, key_end, value_start, value_end in _members(text, models_start):
                        yield provider_name, interface_name, model_key, key_start, key_end, value_start, value_end


def _iter_access_group_items(config):
    access_groups = config.get("access_groups")
    if isinstance(access_groups, dict):
        for name, group in access_groups.items():
            yield name, group
    elif isinstance(access_groups, list):
        for index, group in enumerate(access_groups):
            yield group.get("access_group_name", str(index)), group


def _updated_model(match, latest, pattern, *, skipped_lines=()):
    line = match["line"]
    if line not in latest and line in skipped_lines:
        return match.group(0)
    model_id = latest.get(line)
    candidate = pattern.fullmatch(model_id) if isinstance(model_id, str) else None
    if candidate is None or candidate["line"] != line or candidate["prefix"]:
        raise UpdateError(f"Missing or invalid latest model for line: {line}")
    return match["prefix"] + model_id


def required_lines(text, provider="anthropic"):
    config = _load_config(text)
    lines = set()
    top_aliases = config.get("aliases") or {}
    for name in (*top_aliases, *config.get("model_name_base_model_map", {}).values()):
        if (found := _match_model(name, provider)) is not None:
            lines.add(found[0]["line"])
    for _, _, models in _iter_provider_models(config):
        for model_name, model_cfg in models.items():
            if provider == "openai" and (match := GPT_IMAGE_ALIAS.fullmatch(model_name)) is not None:
                lines.add(match["line"])
            if not isinstance(model_cfg, dict):
                continue
            for alias_name in model_cfg.get("aliases") or ():
                if (found := _match_model(alias_name, provider)) is not None:
                    lines.add(found[0]["line"])
            base_model = (model_cfg.get("model_info") or {}).get("base_model")
            if isinstance(base_model, str) and (found := _match_model(base_model, provider)) is not None:
                lines.add(found[0]["line"])
    if provider == "openai":
        for value in top_aliases.values():
            target = _alias_target_model(value)
            if target is not None and (match := GPT_IMAGE_ALIAS.fullmatch(target)) is not None:
                lines.add(match["line"])
        for _, group in _iter_access_group_items(config):
            for entry in group.get("access_model_names") or ():
                if (match := GPT_IMAGE_ALIAS.fullmatch(entry)) is not None:
                    lines.add(match["line"])
    return lines


def _section_value_start(text, section):
    root_start = len(text) - len(text.lstrip())
    for key, _, _, value_start, _ in _members(text, root_start):
        if key == section:
            return value_start
    return None


def _section_members(text, section):
    value_start = _section_value_start(text, section)
    if value_start is not None and text[value_start] == "{":
        yield from _members(text, value_start)


def _replace_tokens(text, replacements):
    for start, end, replacement in sorted(replacements, key=lambda item: item[0], reverse=True):
        text = text[:start] + json.dumps(replacement) + text[end:]
    return text


def update_aliases(text, latest, provider="anthropic", *, skipped_lines=()):
    config = _load_config(text)
    aliases = config.get("aliases") or {}
    renames = {}
    for name in aliases:
        if (found := _match_model(name, provider)) is not None:
            match, pattern = found
            renamed = _updated_model(match, latest, pattern, skipped_lines=skipped_lines)
            if renamed != name:
                renames[name] = renamed
    destinations = [renames.get(name, name) for name in aliases]
    if len(destinations) != len(set(destinations)):
        raise UpdateError("Alias collision after update; resolve duplicate line aliases first")

    model_alias_renames = {}
    model_destinations = []
    change_list = list(renames.items())
    for provider_name, interface_name, models in _iter_provider_models(config):
        for model_key, model_cfg in models.items():
            if not isinstance(model_cfg, dict) or not model_cfg.get("aliases"):
                continue
            local_renames = {}
            for index, alias_name in enumerate(model_cfg["aliases"]):
                renamed = alias_name
                if (found := _match_model(alias_name, provider)) is not None:
                    match, pattern = found
                    renamed = _updated_model(match, latest, pattern, skipped_lines=skipped_lines)
                    if renamed != alias_name:
                        local_renames[index] = renamed
                        change_list.append((alias_name, renamed))
                model_destinations.append(renamed)
            if local_renames:
                model_alias_renames[(provider_name, interface_name, model_key)] = local_renames
    if len(model_destinations) != len(set(model_destinations)):
        raise UpdateError("Alias collision after update; resolve duplicate line aliases first")

    if not renames and not model_alias_renames:
        return text, []
    replacements = [
        (start, end, renames[key])
        for key, start, end, _, _ in _section_members(text, "aliases")
        if key in renames
    ]
    if model_alias_renames:
        for provider_name, interface_name, model_key, _, _, value_start, _ in _iter_provider_model_nodes(text):
            local_renames = model_alias_renames.get((provider_name, interface_name, model_key))
            if not local_renames or text[value_start] != "{":
                continue
            for field, _, _, field_start, _ in _members(text, value_start):
                if field != "aliases" or text[field_start] != "[":
                    continue
                for index, _, item_start, item_end in _array_items(text, field_start):
                    if index in local_renames:
                        replacements.append((item_start, item_end, local_renames[index]))
                break
    return _replace_tokens(text, replacements), change_list


def update_alias_targets(text, latest, provider="openai", *, skipped_lines=()):
    if provider != "openai":
        return text, []
    aliases = _load_config(text).get("aliases") or {}
    changes = {}
    for key, value in aliases.items():
        target = _alias_target_model(value)
        if target is not None and (match := GPT_IMAGE_ALIAS.fullmatch(target)) is not None:
            updated = _updated_model(match, latest, GPT_IMAGE_ALIAS, skipped_lines=skipped_lines)
            if updated != target:
                changes[key] = (target, updated)
    if not changes:
        return text, []
    replacements = []
    for key, _, _, value_start, value_end in _section_members(text, "aliases"):
        if key not in changes:
            continue
        if text[value_start] == "{":
            for field, _, _, field_start, field_end in _members(text, value_start):
                if field == "model":
                    replacements.append((field_start, field_end, changes[key][1]))
                    break
        else:
            replacements.append((value_start, value_end, changes[key][1]))
    return _replace_tokens(text, replacements), [(key, *pair) for key, pair in changes.items()]


def update_provider_models(text, latest, provider="openai", *, skipped_lines=()):
    if provider != "openai":
        return text, []
    config = _load_config(text)
    renames_by_scope = {}
    change_list = []
    for provider_name, interface_name, models in _iter_provider_models(config):
        renames = {}
        for name in models:
            if (match := GPT_IMAGE_ALIAS.fullmatch(name)) is not None:
                renamed = _updated_model(match, latest, GPT_IMAGE_ALIAS, skipped_lines=skipped_lines)
                if renamed != name:
                    renames[name] = renamed
        destinations = [renames.get(name, name) for name in models]
        if len(destinations) != len(set(destinations)):
            raise UpdateError("Provider model collision after update; resolve duplicate line models first")
        if renames:
            renames_by_scope[(provider_name, interface_name)] = renames
            scope = f"{provider_name}/{interface_name}"
            for old, new in renames.items():
                change_list.append((scope, old, new))
    if not renames_by_scope:
        return text, []
    replacements = [
        (key_start, key_end, renames[model_key])
        for provider_name, interface_name, model_key, key_start, key_end, _, _ in _iter_provider_model_nodes(text)
        if (renames := renames_by_scope.get((provider_name, interface_name))) and model_key in renames
    ]
    return _replace_tokens(text, replacements), change_list


def update_base_models(text, latest, provider="anthropic", *, skipped_lines=()):
    section = "model_name_base_model_map"
    config = _load_config(text)
    base_models = config.get(section, {})
    changes = {}
    for name, model_id in base_models.items():
        if (found := _match_model(model_id, provider)) is not None:
            match, pattern = found
            updated = _updated_model(match, latest, pattern, skipped_lines=skipped_lines)
            if updated != model_id:
                changes[name] = (model_id, updated)

    model_base_changes = {}
    for provider_name, interface_name, models in _iter_provider_models(config):
        for model_key, model_cfg in models.items():
            if not isinstance(model_cfg, dict):
                continue
            model_id = (model_cfg.get("model_info") or {}).get("base_model")
            if isinstance(model_id, str) and (found := _match_model(model_id, provider)) is not None:
                match, pattern = found
                updated = _updated_model(match, latest, pattern, skipped_lines=skipped_lines)
                if updated != model_id:
                    model_base_changes[(provider_name, interface_name, model_key)] = (model_id, updated)

    if not changes and not model_base_changes:
        return text, []
    replacements = [
        (start, end, changes[key][1])
        for key, _, _, start, end in _section_members(text, section)
        if key in changes
    ]
    if model_base_changes:
        for provider_name, interface_name, model_key, _, _, value_start, _ in _iter_provider_model_nodes(text):
            change = model_base_changes.get((provider_name, interface_name, model_key))
            if not change or text[value_start] != "{":
                continue
            for field, _, _, field_start, _ in _members(text, value_start):
                if field != "model_info" or text[field_start] != "{":
                    continue
                for mi_field, _, _, bm_start, bm_end in _members(text, field_start):
                    if mi_field == "base_model":
                        replacements.append((bm_start, bm_end, change[1]))
                        break
                break
    change_list = [(key, *pair) for key, pair in changes.items()]
    change_list.extend(
        (f"{provider_name}/{interface_name}/{model_key}", *pair)
        for (provider_name, interface_name, model_key), pair in model_base_changes.items()
    )
    return _replace_tokens(text, replacements), change_list


def update_access_group_models(text, latest, provider="openai", *, skipped_lines=()):
    if provider != "openai":
        return text, []
    config = _load_config(text)
    access_groups = config.get("access_groups")
    if not access_groups:
        return text, []

    renames_by_group = {}
    change_list = []
    for group_key, group in _iter_access_group_items(config):
        entries = group.get("access_model_names") or []
        local_renames = {}
        destinations = []
        for index, entry in enumerate(entries):
            renamed = entry
            if (match := GPT_IMAGE_ALIAS.fullmatch(entry)) is not None:
                renamed = _updated_model(match, latest, GPT_IMAGE_ALIAS, skipped_lines=skipped_lines)
                if renamed != entry:
                    local_renames[index] = renamed
                    change_list.append((group_key, entry, renamed))
            destinations.append(renamed)
        if len(destinations) != len(set(destinations)):
            raise UpdateError("Access group model collision after update; resolve duplicate entries first")
        if local_renames:
            renames_by_group[group_key] = local_renames
    if not renames_by_group:
        return text, []

    replacements = []
    section_start = _section_value_start(text, "access_groups")
    if section_start is None:
        return text, []
    group_nodes = []
    if text[section_start] == "{":
        for group_name, _, _, group_start, _ in _members(text, section_start):
            group_nodes.append((group_name, group_start))
    elif text[section_start] == "[":
        for index, group_val, group_start, _ in _array_items(text, section_start):
            group_name = group_val.get("access_group_name", str(index)) if isinstance(group_val, dict) else str(index)
            group_nodes.append((group_name, group_start))
    for group_name, group_start in group_nodes:
        local_renames = renames_by_group.get(group_name)
        if not local_renames or text[group_start] != "{":
            continue
        for field, _, _, field_start, _ in _members(text, group_start):
            if field != "access_model_names" or text[field_start] != "[":
                continue
            for index, _, item_start, item_end in _array_items(text, field_start):
                if index in local_renames:
                    replacements.append((item_start, item_end, local_renames[index]))
            break
    return _replace_tokens(text, replacements), change_list


def parse_canonical_model_id(model_id):
    """Classify a canonical unprefixed model ID into `(provider, line)`."""
    if not isinstance(model_id, str) or not model_id or "/" in model_id:
        raise UpdateError(f"Invalid canonical model ID in refresh policy: {model_id!r}")
    if (match := MODEL_ALIAS.fullmatch(model_id)) is not None and not match["prefix"]:
        return "anthropic", match["line"]
    if (match := GPT_TEXT_MODEL.fullmatch(model_id)) is not None:
        return "openai", match["line"]
    if (match := GPT_IMAGE_MODEL.fullmatch(model_id)) is not None:
        return "openai", match["line"]
    raise UpdateError(f"Unsupported canonical model ID in refresh policy: {model_id!r}")


def _validate_policy_scope(scope, *, label, allowed_keys):
    if not isinstance(scope, dict):
        raise UpdateError(f"Refresh policy {label} must be a JSON object")
    unknown = sorted(set(scope) - allowed_keys)
    if unknown:
        raise UpdateError(f"Unsupported key(s) in refresh policy {label}: {', '.join(unknown)}")
    fixed_raw = scope.get("fixed", [])
    ignore_raw = scope.get("ignore", [])
    if not isinstance(fixed_raw, list):
        raise UpdateError(f"Refresh policy {label}.fixed must be a list of canonical model IDs")
    if not isinstance(ignore_raw, list):
        raise UpdateError(f"Refresh policy {label}.ignore must be a list of canonical model IDs")
    fixed_by_line = {}
    for entry in fixed_raw:
        key = parse_canonical_model_id(entry)
        if key in fixed_by_line:
            raise UpdateError(
                f"Conflicting fixed model IDs for line '{key[1]}' in refresh policy {label}"
            )
        fixed_by_line[key] = entry
    ignore_seen = set()
    for entry in ignore_raw:
        parse_canonical_model_id(entry)
        if entry in ignore_seen:
            raise UpdateError(f"Duplicate ignored model ID '{entry}' in refresh policy {label}")
        ignore_seen.add(entry)
    return fixed_by_line, ignore_seen


def validate_refresh_policy(policy):
    """Validate shared refresh policy structure and fail closed on conflicts."""
    global_fixed, global_ignore = _validate_policy_scope(
        policy,
        label="root",
        allowed_keys={"$schema", "$delete", "fixed", "ignore", "targets"},
    )
    global_overlap = sorted(set(global_fixed.values()) & global_ignore)
    if global_overlap:
        raise UpdateError(f"Model ID(s) cannot be both fixed and ignored: {', '.join(global_overlap)}")
    targets = policy.get("targets")
    if targets is not None:
        if not isinstance(targets, dict):
            raise UpdateError("Refresh policy 'targets' must be a JSON object")
        unknown_targets = sorted(set(targets) - set(VALID_TARGETS))
        if unknown_targets:
            raise UpdateError(f"Unsupported refresh policy target(s): {', '.join(unknown_targets)}")
        for target_name, target_scope in targets.items():
            target_fixed, target_ignore = _validate_policy_scope(
                target_scope,
                label=f"targets.{target_name}",
                allowed_keys={"fixed", "ignore"},
            )
            eff_fixed = {**global_fixed, **target_fixed}
            eff_ignore = global_ignore | target_ignore
            overlap = sorted(set(eff_fixed.values()) & eff_ignore)
            if overlap:
                raise UpdateError(
                    f"Model ID(s) cannot be both fixed and ignored for target '{target_name}': {', '.join(overlap)}"
                )
    return policy


def load_refresh_policy(path, *, include_local=True):
    """Load `configs/model-refresh.json` (+ optional sibling `.local.json`)."""
    resolved = path.expanduser().absolute()
    if resolved.is_symlink() or not resolved.is_file():
        raise UpdateError("Refresh policy must be a regular file, not a symlink")
    policy = json.loads(resolved.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
    if not isinstance(policy, dict):
        raise UpdateError("Refresh policy must be a JSON object")
    if include_local and ".local." not in resolved.name:
        local_path = resolved.with_name(f"{resolved.stem}.local{resolved.suffix}")
        if local_path.exists() or local_path.is_symlink():
            if local_path.is_symlink() or not local_path.is_file():
                raise UpdateError("Local refresh policy override must be a regular file, not a symlink")
            local_policy = json.loads(
                local_path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object
            )
            if not isinstance(local_policy, dict):
                raise UpdateError("Local refresh policy override must be a JSON object")
            policy = deep_merge(policy, local_policy)
    return validate_refresh_policy(policy)


def resolve_target_policy(policy, target):
    """Return `(fixed_by_provider_line, ignore_set)` for `target`."""
    validate_refresh_policy(policy)
    global_fixed, global_ignore = _validate_policy_scope(
        policy,
        label="root",
        allowed_keys={"$schema", "$delete", "fixed", "ignore", "targets"},
    )
    target_scope = (policy.get("targets") or {}).get(target)
    if target_scope is not None:
        target_fixed, target_ignore = _validate_policy_scope(
            target_scope,
            label=f"targets.{target}",
            allowed_keys={"fixed", "ignore"},
        )
        eff_fixed = {**global_fixed, **target_fixed}
        eff_ignore = frozenset(global_ignore | target_ignore)
    else:
        eff_fixed = dict(global_fixed)
        eff_ignore = frozenset(global_ignore)
    return eff_fixed, eff_ignore


def _load_cpa_config(text):
    try:
        config = loads_yaml(text)
    except YamlError as exc:
        raise UpdateError(f"Invalid CLIProxyAPI YAML config: {exc}") from exc
    if not isinstance(config, dict) or isinstance(config.get("config-version"), bool) or config.get("config-version") != 8:
        raise UpdateError("CLIProxyAPI config must be a v8 YAML mapping")
    oauth = config.get("oauth")
    if oauth is not None:
        if not isinstance(oauth, dict):
            raise UpdateError("CLIProxyAPI oauth section must be a mapping")
        model_alias = oauth.get("model-alias")
        if model_alias is not None:
            if not isinstance(model_alias, dict):
                raise UpdateError("CLIProxyAPI oauth.model-alias must be a mapping")
            for channel, entries in model_alias.items():
                if not isinstance(entries, list):
                    raise UpdateError(f"CLIProxyAPI oauth.model-alias.{channel} must be a list")
                for idx, entry in enumerate(entries):
                    if not isinstance(entry, dict):
                        raise UpdateError(f"CLIProxyAPI oauth.model-alias.{channel}[{idx}] must be a mapping")
                    name = entry.get("name")
                    if name is not None and not isinstance(name, str):
                        raise UpdateError(f"CLIProxyAPI oauth.model-alias.{channel}[{idx}].name must be a string")
    return config


def required_cpa_lines(text, provider="openai"):
    config = _load_cpa_config(text)
    model_alias = (config.get("oauth") or {}).get("model-alias") or {}
    lines = set()
    for entries in model_alias.values():
        for entry in entries:
            name = entry.get("name")
            if isinstance(name, str) and (found := _match_model(name, provider)) is not None:
                lines.add(found[0]["line"])
    return lines


def _parse_yaml_scalar_span(line, value_offset):
    n = len(line)
    i = value_offset
    while i < n and line[i] == " ":
        i += 1
    if i >= n:
        raise UpdateError("Empty YAML scalar value for model-alias name")
    ch = line[i]
    if ch == '"':
        j = i + 1
        escaped = False
        while j < n:
            if escaped:
                escaped = False
            elif line[j] == "\\":
                escaped = True
            elif line[j] == '"':
                return i, j + 1, '"'
            j += 1
        raise UpdateError("Unterminated double-quoted string in CLIProxyAPI YAML")
    if ch == "'":
        j = i + 1
        while j < n:
            if line[j] == "'":
                if j + 1 < n and line[j + 1] == "'":
                    j += 2
                    continue
                return i, j + 1, "'"
            j += 1
        raise UpdateError("Unterminated single-quoted string in CLIProxyAPI YAML")
    j = i
    while j < n:
        if line[j] == "#" and (j == i or line[j - 1].isspace()):
            break
        j += 1
    end = j
    while end > i and line[end - 1].isspace():
        end -= 1
    return i, end, ""


def _cpa_name_token_locations(text):
    """Find `(line_index, start_col, end_col, quote_char)` for `oauth.model-alias.<channel>[i].name`."""
    locations = {}
    lines = text.splitlines(keepends=True)
    in_oauth = False
    oauth_child_indent = None
    model_alias_indent = None
    current_channel = None
    channel_indent = None
    seq_indent = None
    item_index = -1
    item_map_indent = None

    for line_idx, raw_line in enumerate(lines):
        content = raw_line.rstrip("\r\n")
        stripped = content.lstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(content) - len(stripped)

        if indent == 0:
            in_oauth = stripped == "oauth:" or stripped.startswith("oauth: ") or stripped.startswith("oauth:#")
            oauth_child_indent = None
            model_alias_indent = None
            current_channel = None
            channel_indent = None
            seq_indent = None
            item_index = -1
            item_map_indent = None
            continue

        if not in_oauth:
            continue

        if oauth_child_indent is None:
            oauth_child_indent = indent

        if model_alias_indent is None:
            if indent == oauth_child_indent and (
                stripped == "model-alias:"
                or stripped.startswith("model-alias: ")
                or stripped.startswith("model-alias:#")
            ):
                model_alias_indent = indent
            continue

        if indent <= model_alias_indent:
            model_alias_indent = None
            current_channel = None
            channel_indent = None
            seq_indent = None
            item_index = -1
            item_map_indent = None
            continue

        if current_channel is None or indent <= channel_indent:
            if stripped.startswith("-"):
                pass
            else:
                key_part, sep, rest = stripped.partition(":")
                if sep and key_part.strip() and (not rest or rest[0].isspace()):
                    current_channel = key_part.strip().strip('"').strip("'")
                    channel_indent = indent
                    seq_indent = None
                    item_index = -1
                    item_map_indent = None
                    continue

        if current_channel is None:
            continue

        if stripped == "-" or stripped.startswith("- "):
            if seq_indent is None:
                seq_indent = indent
            if indent == seq_indent:
                item_index += 1
                after_dash = stripped[1:]
                spaces = len(after_dash) - len(after_dash.lstrip(" "))
                rest = after_dash[spaces:]
                if rest:
                    item_map_indent = indent + 1 + max(spaces, 1)
                    if rest.startswith("name:") and (len(rest) == 5 or rest[5].isspace()):
                        val_col = item_map_indent + len("name:")
                        start_col, end_col, quote = _parse_yaml_scalar_span(content, val_col)
                        locations[(current_channel, item_index)] = (line_idx, start_col, end_col, quote)
                else:
                    item_map_indent = None
                continue

        if item_index >= 0 and seq_indent is not None and indent > seq_indent:
            if item_map_indent is None:
                item_map_indent = indent
            if indent == item_map_indent and stripped.startswith("name:") and (
                len(stripped) == 5 or stripped[5].isspace()
            ):
                val_col = indent + len("name:")
                start_col, end_col, quote = _parse_yaml_scalar_span(content, val_col)
                locations[(current_channel, item_index)] = (line_idx, start_col, end_col, quote)

    return locations


def update_cpa_model_aliases(text, latest, provider="openai", *, skipped_lines=()):
    """Update `oauth.model-alias.<channel>[*].name` tokens in CLIProxyAPI YAML preserving comments/layout."""
    before = _load_cpa_config(text)
    model_alias = (before.get("oauth") or {}).get("model-alias") or {}
    planned = {}
    change_list = []
    for channel, entries in model_alias.items():
        for idx, entry in enumerate(entries):
            name = entry.get("name")
            if not isinstance(name, str):
                continue
            if (found := _match_model(name, provider)) is not None:
                match, pattern = found
                updated_name = _updated_model(match, latest, pattern, skipped_lines=skipped_lines)
                if updated_name != name:
                    alias_label = entry.get("alias") if isinstance(entry.get("alias"), str) else str(idx)
                    planned[(channel, idx)] = updated_name
                    change_list.append((f"{channel}/{alias_label}", name, updated_name))
    if not planned:
        return text, []

    locations = _cpa_name_token_locations(text)
    missing_locs = [k for k in planned if k not in locations]
    if missing_locs:
        raise UpdateError("Could not locate YAML token span for CLIProxyAPI model-alias entry")

    lines = text.splitlines(keepends=True)
    for key, new_name in planned.items():
        line_idx, start_col, end_col, quote = locations[key]
        if quote == '"':
            replacement = json.dumps(new_name)
        elif quote == "'":
            replacement = f"'{new_name}'"
        else:
            replacement = new_name
        lines[line_idx] = lines[line_idx][:start_col] + replacement + lines[line_idx][end_col:]

    updated_text = "".join(lines)
    expected = copy.deepcopy(before)
    for (channel, idx), new_name in planned.items():
        expected["oauth"]["model-alias"][channel][idx]["name"] = new_name
    if _load_cpa_config(updated_text) != expected:
        raise UpdateError("CLIProxyAPI YAML token update failed semantic verification")
    return updated_text, change_list


def _resolve_provider_for_target(
    provider,
    lines,
    *,
    source,
    fixed_map,
    ignore_set,
    cache,
):
    fixed_lines = {
        line: fixed_map[(provider, line)]
        for line in sorted(lines)
        if (provider, line) in fixed_map
    }
    fetch_lines = lines - fixed_lines.keys()
    resolved = dict(fixed_lines)
    ignored = {}
    if fetch_lines:
        cached = None
        for (c_provider, c_lines, c_ignore), c_val in cache.items():
            if c_provider == provider and c_ignore == ignore_set and fetch_lines <= c_lines:
                cached = c_val
                break
        if cached is None:
            ignored_out = {}
            if source == "public":
                if ignore_set:
                    fetched = fetch_latest_public(
                        provider, fetch_lines, ignore=ignore_set, ignored_out=ignored_out
                    )
                else:
                    fetched = fetch_latest_public(provider, fetch_lines)
            else:
                fetch = fetch_latest_openai if provider == "openai" else fetch_latest
                key_name = "OPENAI_API_KEY" if provider == "openai" else "ANTHROPIC_API_KEY"
                api_key = os.environ.get(key_name, "")
                if ignore_set:
                    fetched = fetch(api_key, fetch_lines, ignore=ignore_set, ignored_out=ignored_out)
                else:
                    fetched = fetch(api_key, fetch_lines)
            # Defensive filter in case a caller-provided mock returned an ignored ID.
            cleaned = {}
            for line, model_id in fetched.items():
                if model_id in ignore_set:
                    ignored_out[line] = model_id
                else:
                    cleaned[line] = model_id
            cached = (cleaned, ignored_out)
            cache[(provider, frozenset(fetch_lines), ignore_set)] = cached
        fetched_clean, fetched_ignored = cached
        resolved.update({k: v for k, v in fetched_clean.items() if k in fetch_lines})
        ignored.update({k: v for k, v in fetched_ignored.items() if k in fetch_lines})
    return resolved, fixed_lines, ignored


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", type=Path, default=None,
        help="LiteLLM config.json path (default: configs/litellm/config.json)",
    )
    parser.add_argument(
        "--cpa-config", type=Path, default=None,
        help="CLIProxyAPI config.yaml path (default: configs/cli-proxy-api/config.yaml)",
    )
    parser.add_argument(
        "--target", choices=("all", "litellm", "cli-proxy-api"), default=None,
        help="Config target(s) to refresh (default: all when no target path flag is passed)",
    )
    parser.add_argument(
        "--policy", type=Path, default=None,
        help="Shared fixed/ignore policy JSON (default: configs/model-refresh.json)",
    )
    parser.add_argument(
        "--no-policy", action="store_true",
        help="Ignore model-refresh.json and refresh all discovered lines without fixed/ignore rules",
    )
    parser.add_argument(
        "--no-local", action="store_true",
        help="Do not merge sibling model-refresh.local.json into the refresh policy",
    )
    parser.add_argument(
        "--provider", choices=("anthropic", "openai", "all"), default="all",
        help="Catalogue to query (default: all)",
    )
    parser.add_argument(
        "--source", choices=("public", "api"), default="public",
        help="Discovery source (default: public official docs, no API key required)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="Apply changes locally; never sync or deploy")
    mode.add_argument("--dry-run", action="store_true", help="Preview only (the default)")
    args = parser.parse_args(argv)

    try:
        if args.target is not None:
            targets = VALID_TARGETS if args.target == "all" else (args.target,)
        elif args.config is not None and args.cpa_config is None:
            targets = ("litellm",)
        elif args.cpa_config is not None and args.config is None:
            targets = ("cli-proxy-api",)
        else:
            targets = VALID_TARGETS

        if args.no_policy:
            policy = {"fixed": [], "ignore": []}
        elif args.policy is not None:
            policy = load_refresh_policy(args.policy, include_local=not args.no_local)
        elif DEFAULT_POLICY_FILE.exists() or DEFAULT_POLICY_FILE.is_symlink():
            policy = load_refresh_policy(DEFAULT_POLICY_FILE, include_local=not args.no_local)
        else:
            policy = {"fixed": [], "ignore": []}

        providers = ("anthropic", "openai") if args.provider == "all" else (args.provider,)
        discovery_cache = {}
        planned_writes = []  # list of (target, path, original_bytes, updated_text, summary_parts)
        any_changes = False
        fixed_notes = []
        ignored_notes = []

        # Validate & read all target files upfront before any network discovery.
        target_files = {}
        for target in targets:
            raw_path = (
                (args.config or DEFAULT_LITELLM_CONFIG)
                if target == "litellm"
                else (args.cpa_config or DEFAULT_CPA_CONFIG)
            )
            path = raw_path.expanduser().absolute()
            if path.is_symlink() or not path.is_file():
                raise UpdateError("Config must be a regular file, not a symlink")
            original = path.read_bytes()
            text = original.decode("utf-8")
            if target == "litellm":
                _load_config(text)
            else:
                _load_cpa_config(text)
            target_files[target] = (path, original, text)

        for target in targets:
            path, original, text = target_files[target]
            fixed_map, ignore_set = resolve_target_policy(policy, target)
            updated = text

            if target == "litellm":
                changes = []
                target_changes = []
                provider_changes = []
                base_changes = []
                access_group_changes = []
                for provider in providers:
                    lines = required_lines(text, provider)
                    if not lines:
                        continue
                    latest, fixed_used, ignored_used = _resolve_provider_for_target(
                        provider,
                        lines,
                        source=args.source,
                        fixed_map=fixed_map,
                        ignore_set=ignore_set,
                        cache=discovery_cache,
                    )
                    for line, model_id in sorted(fixed_used.items()):
                        fixed_notes.append(f"[{target}] fixed {line} -> {model_id}")
                    for line, model_id in sorted(ignored_used.items()):
                        ignored_notes.append(f"[{target}] ignored {line}: skipped {model_id}")
                    skipped = frozenset(ignored_used)
                    updated, c_alias = update_aliases(updated, latest, provider, skipped_lines=skipped)
                    changes.extend(c_alias)
                    updated, c_target = update_alias_targets(updated, latest, provider, skipped_lines=skipped)
                    target_changes.extend(c_target)
                    updated, c_model = update_provider_models(updated, latest, provider, skipped_lines=skipped)
                    provider_changes.extend(c_model)
                    updated, c_base = update_base_models(updated, latest, provider, skipped_lines=skipped)
                    base_changes.extend(c_base)
                    updated, c_ag = update_access_group_models(updated, latest, provider, skipped_lines=skipped)
                    access_group_changes.extend(c_ag)

                if changes or target_changes or provider_changes or base_changes or access_group_changes:
                    any_changes = True
                    for old, new in changes:
                        print(f"{old} -> {new}")
                    for key, old, new in target_changes:
                        print(f"alias_target[{key}]: {old} -> {new}")
                    for scope, old, new in provider_changes:
                        print(f"provider_model[{scope}]: {old} -> {new}")
                    for key, old, new in base_changes:
                        print(f"base_model[{key}]: {old} -> {new}")
                    for group, old, new in access_group_changes:
                        print(f"access_group_model[{group}]: {old} -> {new}")
                    parts = [f"{len(changes)} aliases"]
                    if target_changes:
                        parts.append(f"{len(target_changes)} alias targets")
                    if provider_changes:
                        parts.append(f"{len(provider_changes)} provider models")
                    if base_changes:
                        parts.append(f"{len(base_changes)} base_model mappings")
                    if access_group_changes:
                        parts.append(f"{len(access_group_changes)} access group models")
                    summary = ", ".join(parts[:-1]) + " and " + parts[-1] if len(parts) > 1 else parts[0]
                    planned_writes.append((target, path, original, updated, summary))
            else:
                cpa_changes = []
                for provider in providers:
                    lines = required_cpa_lines(text, provider)
                    if not lines:
                        continue
                    latest, fixed_used, ignored_used = _resolve_provider_for_target(
                        provider,
                        lines,
                        source=args.source,
                        fixed_map=fixed_map,
                        ignore_set=ignore_set,
                        cache=discovery_cache,
                    )
                    for line, model_id in sorted(fixed_used.items()):
                        fixed_notes.append(f"[{target}] fixed {line} -> {model_id}")
                    for line, model_id in sorted(ignored_used.items()):
                        ignored_notes.append(f"[{target}] ignored {line}: skipped {model_id}")
                    skipped = frozenset(ignored_used)
                    updated, c_cpa = update_cpa_model_aliases(updated, latest, provider, skipped_lines=skipped)
                    cpa_changes.extend(c_cpa)

                if cpa_changes:
                    any_changes = True
                    for scope, old, new in cpa_changes:
                        print(f"cpa_model_alias[{scope}]: {old} -> {new}")
                    summary = f"{len(cpa_changes)} CLIProxyAPI model aliases"
                    planned_writes.append((target, path, original, updated, summary))

        for note in fixed_notes:
            print(note)
        for note in ignored_notes:
            print(note)

        if not any_changes:
            print("No changes needed for selected model aliases, provider models, or base_model mappings.")
            return 0

        if args.write:
            # Verify all files are unchanged before writing any of them.
            for _, path, original, _, _ in planned_writes:
                if path.read_bytes() != original:
                    raise UpdateError("Config changed during discovery; rerun before writing")
            for _, path, _, updated, summary in planned_writes:
                write_private_text(path, updated)
                print(f"Updated {summary} in {path}; no sync or deployment performed.")
        else:
            for _, _, _, _, summary in planned_writes:
                print(f"Dry run: {summary} would change; use --write to apply.")
        return 0
    except HTTPError as exc:
        print(f"Model discovery failed: HTTP {exc.code}", file=sys.stderr)
    except (URLError, TimeoutError):
        print("Model discovery network request failed", file=sys.stderr)
    except UpdateError as exc:
        print(f"Update aborted: {exc}", file=sys.stderr)
    except (OSError, ValueError):
        # No exception payloads: a malformed response/config may contain secrets.
        print("Update aborted: invalid JSON/encoding or unsafe/unwritable config file.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
