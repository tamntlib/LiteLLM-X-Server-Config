"""Shared stdlib-only helpers for LiteLLM operational scripts."""

from __future__ import annotations


class CommandError(RuntimeError):
    """Raised for invalid operational inputs, API failures, or safety aborts."""
