#!/usr/bin/env python3
"""Merge CLIProxyAPI v8 config layers (config.yaml + optional config.local.yaml)."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

_REPO_ROOT_BOOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT_BOOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT_BOOT))

from scripts._lib import CommandError
from scripts._lib.atomic_write import write_private_text
from scripts._lib.cli_proxy_api import (
    DEFAULT_CONFIG_FILE,
    DEFAULT_OUTPUT_FILE,
    REPO_ROOT,
    load_cpa_config,
    render_cpa_yaml,
    validate_cpa_config,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Merge CLIProxyAPI v8 config.yaml + optional config.local.yaml into build/cli-proxy-api.gen.yaml (mode 0600)."
    )
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_FILE,
        help=f"Base YAML config path (default: {DEFAULT_CONFIG_FILE.relative_to(REPO_ROOT)})",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help=f"Output YAML file path (default: {DEFAULT_OUTPUT_FILE})",
    )
    parser.add_argument(
        "--no-local",
        action="store_true",
        help="Ignore sibling config.local.yaml and render public config only",
    )
    parser.add_argument(
        "--require-complete",
        action="store_true",
        help="Fail unless required local secrets (server-id, api-keys, secret-key) are present",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        merged, local_used = load_cpa_config(
            args.config,
            include_local=not args.no_local,
        )
        validate_cpa_config(merged, require_complete=args.require_complete)
        rendered = render_cpa_yaml(merged)
        output = args.output or (REPO_ROOT / DEFAULT_OUTPUT_FILE)
        write_private_text(
            output,
            rendered,
            confinement_root=REPO_ROOT if args.output is None else None,
        )
    except (CommandError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(
        f"Generated CLIProxyAPI v8 config (local_override={'yes' if local_used else 'no'}) -> {output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
