"""Tests for CLIProxyAPI v8 config generation, validation, redacted diff, and sync."""

from __future__ import annotations

import copy
import importlib.util
import io
import json
import os
import stat
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from scripts._lib.cli_proxy_api import (
    CpaConfigError,
    DEFAULT_CONFIG_FILE,
    check_declared_plugins,
    diff_cpa_configs,
    format_diff_entry,
    is_bcrypt_hash,
    is_sensitive_path,
    load_cpa_config,
    render_cpa_yaml,
    resolve_cpa_connection,
    validate_cpa_config,
)
from scripts._lib.yaml_codec import dumps_yaml, loads_yaml

ROOT = Path(__file__).resolve().parents[1]
GEN_SCRIPT = ROOT / "scripts" / "cli-proxy-api" / "config_generate.py"
SYNC_SCRIPT = ROOT / "scripts" / "cli-proxy-api" / "config_sync.py"
SYNTHETIC_BCRYPT = "$2a$10$" + ("a" * 53)
SYNTHETIC_LOCAL_OVERLAY = {
    "server": {"server-id": "11111111-2222-3333-4444-555555555555"},
    "access": {"api-keys": ["sk-synthetic-canary-1", "sk-synthetic-canary-2"]},
    "management": {"secret-key": SYNTHETIC_BCRYPT},
}


def _load_script(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeResponse:
    def __init__(self, body: bytes | str, *, headers: dict[str, str] | None = None, status: int = 200):
        self._body = body.encode("utf-8") if isinstance(body, str) else body
        self.status = status
        msg = Message()
        for k, v in (headers or {}).items():
            msg[k] = v
        self.headers = msg

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class CpaRepoConfigsTest(unittest.TestCase):
    def test_bootstrap_yaml_is_minimal_v8_with_zero_secrets(self):
        cfg = loads_yaml((ROOT / "configs/cli-proxy-api/bootstrap.yaml").read_text(encoding="utf-8"))
        validate_cpa_config(cfg, require_complete=False)
        self.assertEqual(cfg["config-version"], 8)
        self.assertEqual(cfg["server"], {"port": 8317})
        self.assertEqual(cfg["management"], {"allow-remote": True})
        self.assertEqual(cfg["oauth"], {"auth-dir": "/CLIProxyAPI/auth"})
        self.assertEqual(cfg["plugins"], {"dir": "/CLIProxyAPI/plugins"})
        self.assertNotIn("access", cfg)
        self.assertNotIn("secret-key", cfg["management"])
        self.assertNotIn("server-id", cfg["server"])

    def test_public_config_yaml_contains_no_secrets_and_expected_sections(self):
        cfg, local_used = load_cpa_config(DEFAULT_CONFIG_FILE, include_local=False)
        self.assertFalse(local_used)
        validate_cpa_config(cfg, require_complete=False)
        self.assertEqual(cfg["config-version"], 8)
        self.assertNotIn("access", cfg)
        self.assertNotIn("server-id", cfg["server"])
        self.assertNotIn("secret-key", cfg["management"])

        rules = cfg["oauth"]["providers"]["antigravity"]["sensitive-patterns-replace"]
        self.assertEqual(len(rules), 13)
        self.assertEqual(len(cfg["oauth"]["model-alias"]["codex"]), 36)
        self.assertEqual(len(cfg["oauth"]["model-alias"]["antigravity"]), 16)
        self.assertTrue(cfg["plugins"]["configs"]["service-tier-sync"]["enabled"])
        self.assertEqual(len(cfg["requests"]["payload"]["override"]), 2)

        # Public config alone must fail require_complete (blocks accidental secret wipe).
        with self.assertRaises(CpaConfigError):
            validate_cpa_config(cfg, require_complete=True)

    def test_validation_rejects_bad_versions_placeholders_and_readonly_fields(self):
        base, _ = load_cpa_config(DEFAULT_CONFIG_FILE, include_local=False)
        complete = copy.deepcopy(base)
        complete["server"]["server-id"] = SYNTHETIC_LOCAL_OVERLAY["server"]["server-id"]
        complete["access"] = copy.deepcopy(SYNTHETIC_LOCAL_OVERLAY["access"])
        complete["management"]["secret-key"] = SYNTHETIC_BCRYPT
        validate_cpa_config(complete, require_complete=True)

        bad_version = copy.deepcopy(complete)
        bad_version["config-version"] = True
        with self.assertRaises(CpaConfigError):
            validate_cpa_config(bad_version, require_complete=True)

        placeholder = copy.deepcopy(complete)
        placeholder["server"]["server-id"] = "00000000-0000-0000-0000-000000000000"
        with self.assertRaises(CpaConfigError):
            validate_cpa_config(placeholder, require_complete=True)

        readonly = copy.deepcopy(complete)
        readonly["plugins"]["auth-revision"] = 42
        with self.assertRaises(CpaConfigError):
            validate_cpa_config(readonly, require_complete=True)

    def test_redacted_diff_never_leaks_secrets_and_distinguishes_bool_from_int(self):
        self.assertTrue(is_bcrypt_hash(SYNTHETIC_BCRYPT))
        self.assertFalse(is_bcrypt_hash("plaintext-secret"))
        self.assertTrue(is_sensitive_path("access.api-keys"))
        self.assertTrue(is_sensitive_path("management.secret-key"))
        self.assertTrue(is_sensitive_path("server.server-id"))
        self.assertTrue(is_sensitive_path("oauth.providers.codex.live-media-relay.ice-servers[0].credential"))
        self.assertFalse(is_sensitive_path("credentials.concurrency.max-limit"))
        self.assertFalse(is_sensitive_path("credentials.in-flight.max-details"))

        live = {
            "config-version": 8,
            "server": {"server-id": "OLD-SECRET-UUID", "port": 8317},
            "access": {"api-keys": ["sk-OLD-CANARY-VALUE"]},
            "management": {"secret-key": "$2a$10$" + ("x" * 53)},
            "routing": {"session-affinity": 1},
            "credentials": {"concurrency": {"max-limit": 1000000}},
        }
        desired = {
            "config-version": 8,
            "server": {"server-id": "NEW-SECRET-UUID", "port": 8317},
            "access": {"api-keys": ["sk-NEW-CANARY-1", "sk-NEW-CANARY-2"]},
            "management": {"secret-key": SYNTHETIC_BCRYPT},
            "routing": {"session-affinity": True},
            "credentials": {"concurrency": {"max-limit": 2000000}},
        }
        diffs = diff_cpa_configs(live, desired)
        rendered = "\n".join(format_diff_entry(d) for d in diffs)
        self.assertIn("routing.session-affinity", rendered)
        self.assertIn("credentials.concurrency.max-limit", rendered)
        self.assertIn("access.api-keys: <REDACTED> (count=1 -> 2)", rendered)
        for secret in (
            "OLD-SECRET-UUID",
            "NEW-SECRET-UUID",
            "sk-OLD-CANARY-VALUE",
            "sk-NEW-CANARY-1",
            "sk-NEW-CANARY-2",
            SYNTHETIC_BCRYPT,
            "x" * 20,
        ):
            self.assertNotIn(secret, rendered)


class CpaScriptsWorkflowTest(unittest.TestCase):
    def _write_temp_configs(self, tmpdir: Path, *, local_override: dict | None = None) -> Path:
        base_cfg, _ = load_cpa_config(DEFAULT_CONFIG_FILE, include_local=False)
        base_path = tmpdir / "config.yaml"
        base_path.write_text(render_cpa_yaml(base_cfg), encoding="utf-8")
        if local_override is not None:
            local_path = tmpdir / "config.local.yaml"
            local_path.write_text(dumps_yaml(local_override), encoding="utf-8")
        return base_path

    def test_config_generate_merges_local_writes_0600_and_rejects_symlinks(self):
        gen = _load_script("cpa_config_generate", GEN_SCRIPT)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = self._write_temp_configs(root, local_override=SYNTHETIC_LOCAL_OVERLAY)
            out_path = root / "out.yaml"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = gen.main(["--config", str(cfg_path), "-o", str(out_path), "--require-complete"])
            self.assertEqual(rc, 0)
            self.assertEqual(stat.S_IMODE(out_path.stat().st_mode), 0o600)
            merged = loads_yaml(out_path.read_text(encoding="utf-8"))
            self.assertEqual(merged["access"]["api-keys"], SYNTHETIC_LOCAL_OVERLAY["access"]["api-keys"])
            self.assertEqual(merged["server"]["server-id"], SYNTHETIC_LOCAL_OVERLAY["server"]["server-id"])

            # Symlinked config.local.yaml must fail closed.
            real_local = root / "real.yaml"
            (root / "config.local.yaml").rename(real_local)
            (root / "config.local.yaml").symlink_to(real_local)
            err = io.StringIO()
            with redirect_stderr(err):
                rc_sym = gen.main(["--config", str(cfg_path), "-o", str(out_path)])
            self.assertEqual(rc_sym, 1)
            self.assertIn("symlink", err.getvalue().lower())

    def test_resolve_cpa_connection_prefers_base_url_else_https_host(self):
        url, key = resolve_cpa_connection(
            env={"CLI_PROXY_API_HOST": "cpa.example.test", "CLI_PROXY_API_MANAGEMENT_KEY": "mgmt-key"}
        )
        self.assertEqual(url, "https://cpa.example.test")
        self.assertEqual(key, "mgmt-key")

        url2, _ = resolve_cpa_connection(
            base_url="http://127.0.0.1:8317/",
            env={"CLI_PROXY_API_HOST": "ignored.test", "CLI_PROXY_API_MANAGEMENT_KEY": "mgmt-key"},
        )
        self.assertEqual(url2, "http://127.0.0.1:8317")

        with self.assertRaises(CpaConfigError):
            resolve_cpa_connection(env={"CLI_PROXY_API_HOST": "cpa.example.test"})

    def test_sync_noop_dry_run_apply_412_and_readback_convergence(self):
        sync = _load_script("cpa_config_sync", SYNC_SCRIPT)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = self._write_temp_configs(root, local_override=SYNTHETIC_LOCAL_OVERLAY)
            desired, _ = load_cpa_config(cfg_path, include_local=True)
            desired_yaml = render_cpa_yaml(desired)

            env = {
                "CLI_PROXY_API_BASE_URL": "https://cpa.invalid",
                "CLI_PROXY_API_MANAGEMENT_KEY": "synthetic-mgmt-key",
            }

            # 1. Zero-diff idempotency: GET only, never PUT.
            calls: list[tuple[str, str, str | None]] = []

            def open_noop(req, timeout=30.0):
                calls.append((req.get_method(), req.full_url, req.get_header("If-match")))
                if req.get_method() == "GET" and req.full_url.endswith("/v8/management/plugins"):
                    return _FakeResponse(
                        json.dumps({"plugins": [{"id": "service-tier-sync", "registered": True, "effective_enabled": True}]})
                    )
                return _FakeResponse(desired_yaml, headers={"ETag": '"sha256-aaa"'})

            out = io.StringIO()
            with patch.dict(os.environ, env, clear=True), redirect_stdout(out):
                rc = sync.sync_cpa_config(
                    config_path=cfg_path, check_plugins=True, root=root, open_url=open_noop
                )
            self.assertEqual(rc, 0)
            self.assertIn("0 diffs", out.getvalue())
            self.assertEqual([c[0] for c in calls], ["GET", "GET"])

            # 2. Dry-run with diff prints redacted changes and never PUTs.
            drifted = copy.deepcopy(desired)
            drifted["routing"]["strategy"] = "fill-first"
            drifted["access"]["api-keys"] = ["sk-old-live-secret"]
            drifted_yaml = render_cpa_yaml(drifted)
            dry_calls: list[str] = []

            def open_drifted(req, timeout=30.0):
                dry_calls.append(req.get_method())
                return _FakeResponse(drifted_yaml, headers={"ETag": '"sha256-bbb"'})

            out = io.StringIO()
            with patch.dict(os.environ, env, clear=True), redirect_stdout(out):
                rc = sync.sync_cpa_config(
                    config_path=cfg_path, dry_run=True, root=root, open_url=open_drifted
                )
            self.assertEqual(rc, 0)
            self.assertEqual(dry_calls, ["GET"])
            self.assertIn("routing.strategy", out.getvalue())
            self.assertIn("access.api-keys: <REDACTED>", out.getvalue())
            self.assertNotIn("sk-old-live-secret", out.getvalue())
            self.assertNotIn("sk-synthetic-canary-1", out.getvalue())

            # 3. Full apply sends If-Match ETag and verifies readback convergence.
            server_state = {"yaml": drifted_yaml, "etag": '"sha256-bbb"'}
            apply_log: list[tuple[str, str | None, str | None]] = []

            def open_apply(req, timeout=30.0):
                method = req.get_method()
                apply_log.append((method, req.get_header("If-match"), req.get_header("Authorization")))
                if method == "GET":
                    return _FakeResponse(server_state["yaml"], headers={"ETag": server_state["etag"]})
                if method == "PUT":
                    self.assertEqual(req.get_header("If-match"), '"sha256-bbb"')
                    server_state["yaml"] = req.data.decode("utf-8")
                    server_state["etag"] = '"sha256-ccc"'
                    return _FakeResponse('{"status":"ok"}', headers={"ETag": server_state["etag"]})
                raise AssertionError(f"Unexpected method {method}")

            out = io.StringIO()
            with patch.dict(os.environ, env, clear=True), redirect_stdout(out):
                rc = sync.sync_cpa_config(config_path=cfg_path, root=root, open_url=open_apply)
            self.assertEqual(rc, 0)
            self.assertEqual([x[0] for x in apply_log], ["GET", "PUT", "GET"])
            self.assertIn("0 remaining diffs", out.getvalue())

            # 4. Missing ETag refuses PUT fail-closed.
            def open_no_etag(req, timeout=30.0):
                self.assertEqual(req.get_method(), "GET")
                return _FakeResponse(drifted_yaml, headers={})

            with patch.dict(os.environ, env, clear=True):
                with self.assertRaises(Exception) as ctx:
                    sync.sync_cpa_config(config_path=cfg_path, root=root, open_url=open_no_etag)
            self.assertIn("ETag", str(ctx.exception))

            # 5. HTTP 412 concurrent modification fails closed cleanly.
            def open_412(req, timeout=30.0):
                if req.get_method() == "GET":
                    return _FakeResponse(drifted_yaml, headers={"ETag": '"sha256-bbb"'})
                raise urllib.error.HTTPError(
                    req.full_url, 412, "Precondition Failed", Message(), io.BytesIO(b'{"error":"precondition_failed"}')
                )

            with patch.dict(os.environ, env, clear=True):
                with self.assertRaises(CpaConfigError) as ctx:
                    sync.sync_cpa_config(config_path=cfg_path, root=root, open_url=open_412)
            self.assertIn("412", str(ctx.exception))

            # 6. Non-converging post-write readback fails closed (returns 1).
            def open_stale_readback(req, timeout=30.0):
                if req.get_method() == "GET":
                    return _FakeResponse(drifted_yaml, headers={"ETag": '"sha256-bbb"'})
                return _FakeResponse('{"status":"ok"}', headers={"ETag": '"sha256-ccc"'})

            err = io.StringIO()
            with patch.dict(os.environ, env, clear=True), redirect_stderr(err), redirect_stdout(io.StringIO()):
                rc_bad = sync.sync_cpa_config(config_path=cfg_path, root=root, open_url=open_stale_readback)
            self.assertEqual(rc_bad, 1)
            self.assertIn("did not converge", err.getvalue())

    def test_check_declared_plugins_detects_missing_or_inactive(self):
        desired, _ = load_cpa_config(DEFAULT_CONFIG_FILE, include_local=False)
        self.assertEqual(
            check_declared_plugins(
                desired, [{"id": "service-tier-sync", "registered": True, "effective_enabled": True}]
            ),
            [],
        )
        missing = check_declared_plugins(desired, [])
        self.assertEqual(len(missing), 1)
        self.assertIn("not installed", missing[0])
        inactive = check_declared_plugins(
            desired, [{"id": "service-tier-sync", "registered": True, "effective_enabled": False}]
        )
        self.assertEqual(len(inactive), 1)
        self.assertIn("inactive", inactive[0])


if __name__ == "__main__":
    unittest.main()
