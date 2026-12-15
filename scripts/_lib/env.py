"""Minimal .env file parser using Python stdlib only."""

from __future__ import annotations

import os
import shlex
from pathlib import Path


class EnvError(RuntimeError):
    """Raised for invalid environment configuration or parsing errors."""


def read_env_values(path: Path) -> dict[str, str]:
    file_values: dict[str, str] = {}
    if path.is_file():
        for line_number, raw_line in enumerate(path.read_text().splitlines(), 1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            if "=" not in line:
                raise EnvError(f"Invalid env line {line_number} in {path}")
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if value and value[0] in {'"', "'"}:
                try:
                    parsed = shlex.split(value, posix=True)
                except ValueError as exc:
                    raise EnvError(
                        f"Invalid quoted value on line {line_number} in {path}"
                    ) from exc
                value = parsed[0] if parsed else ""
            file_values[key] = value
    return file_values


def load_env_files(paths: list[Path]) -> dict[str, str]:
    values: dict[str, str] = {}
    for path in paths:
        values.update(read_env_values(path))
    return {**values, **os.environ}


def load_env_file(path: Path) -> dict[str, str]:
    return load_env_files([path])


def load_dotenv(file_path: Path | str = ".env") -> None:
    path = Path(file_path)
    if not path.is_file():
        return
    for key, value in read_env_values(path).items():
        os.environ.setdefault(key, value)
