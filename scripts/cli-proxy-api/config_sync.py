#!/usr/bin/env python3
"""Synchronize declarative CLIProxyAPI v8 YAML config via /v8/management/config.yaml."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

_REPO_ROOT_BOOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT_BOOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT_BOOT))

from scripts._lib import CommandError
from scripts._lib.cli_proxy_api import (
    DEFAULT_CONFIG_FILE,
    REPO_ROOT,
    check_declared_plugins,
    diff_cpa_configs,
    fetch_live_config,
    fetch_live_plugins,
    format_diff_entry,
    is_bcrypt_hash,
    load_cpa_config,
    put_live_config,
    render_cpa_yaml,
    resolve_cpa_connection,
    validate_cpa_config,
)
from scripts._lib.env import load_dotenv


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Diff and sync merged CLIProxyAPI v8 YAML config via "
            "GET/PUT /v8/management/config.yaml with ETag/If-Match optimistic locking."
        )
    )
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_FILE,
        help=f"Base YAML config (auto-merges sibling *.local.yaml unless --no-local; default: {DEFAULT_CONFIG_FILE.relative_to(REPO_ROOT)})",
    )
    parser.add_argument(
        "--no-local",
        action="store_true",
        help="Do not auto-merge sibling *.local.yaml (useful when passing a pre-generated YAML file)",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Override CLIProxyAPI base URL (defaults to CLI_PROXY_API_BASE_URL or https://$CLI_PROXY_API_HOST)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Read live CPA config and print redacted semantic diff without writing",
    )
    parser.add_argument(
        "--check-plugins",
        action="store_true",
        help="Also verify enabled plugins in config are installed and active via /v8/management/plugins",
    )
    return parser


def sync_cpa_config(
    *,
    config_path: Path = DEFAULT_CONFIG_FILE,
    include_local: bool = True,
    base_url: str | None = None,
    dry_run: bool = False,
    check_plugins: bool = False,
    root: Path = REPO_ROOT,
    open_url=None,
) -> int:
    load_dotenv(root / ".env")

    desired, _local_used = load_cpa_config(config_path, include_local=include_local)
    validate_cpa_config(desired, require_complete=True)

    resolved_url, management_key = resolve_cpa_connection(base_url=base_url)

    live, etag, _raw_live = fetch_live_config(
        resolved_url,
        management_key,
        open_url=open_url,
    )
    diffs = diff_cpa_configs(live, desired)

    if check_plugins:
        live_plugins = fetch_live_plugins(resolved_url, management_key, open_url=open_url)
        plugin_issues = check_declared_plugins(desired, live_plugins)
        for issue in plugin_issues:
            print(f"Plugin check failed: {issue}", file=sys.stderr)
        if plugin_issues:
            return 1
        print("Plugin check passed: all enabled plugins are installed and active.")

    if not diffs:
        print("CLIProxyAPI config is already up-to-date (0 diffs).")
        return 0

    added = sum(1 for d in diffs if d.kind == "added")
    removed = sum(1 for d in diffs if d.kind == "removed")
    changed = sum(1 for d in diffs if d.kind == "changed")
    print(
        f"CLIProxyAPI config diff: {len(diffs)} change(s) "
        f"(+{added} added, ~{changed} changed, -{removed} removed)"
    )
    for entry in diffs:
        print(f"  {format_diff_entry(entry)}")

    desired_secret = desired.get("management", {}).get("secret-key")
    plaintext_secret = isinstance(desired_secret, str) and not is_bcrypt_hash(desired_secret)
    if plaintext_secret:
        print(
            "Note: management.secret-key is plaintext; CPA will store a bcrypt hash on write "
            "(store the resulting bcrypt hash in config.local.yaml for zero-diff idempotency)."
        )

    if dry_run:
        print("Dry run complete; no changes written to CLIProxyAPI.")
        return 0

    if not etag:
        raise CommandError(
            "Live CPA GET /v8/management/config.yaml returned no ETag; refusing unprotected PUT"
        )

    payload_yaml = render_cpa_yaml(desired)
    put_live_config(
        resolved_url,
        management_key,
        payload_yaml,
        if_match=etag,
        open_url=open_url,
    )

    live_after, _etag_after, _raw_after = fetch_live_config(
        resolved_url,
        management_key,
        open_url=open_url,
    )
    remaining = diff_cpa_configs(live_after, desired)
    if plaintext_secret:
        # When plaintext was submitted, CPA hashes management.secret-key to bcrypt.
        remaining = [
            d
            for d in remaining
            if not (
                d.path == "management.secret-key"
                and is_bcrypt_hash(live_after.get("management", {}).get("secret-key"))
            )
        ]

    if remaining:
        print(
            f"Error: post-write readback did not converge ({len(remaining)} remaining diff(s)):",
            file=sys.stderr,
        )
        for entry in remaining:
            print(f"  {format_diff_entry(entry)}", file=sys.stderr)
        return 1

    print("CLIProxyAPI config updated and verified via readback (0 remaining diffs).")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return sync_cpa_config(
            config_path=args.config,
            include_local=not args.no_local,
            base_url=args.base_url,
            dry_run=args.dry_run,
            check_plugins=args.check_plugins,
        )
    except (CommandError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
