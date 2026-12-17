"""Tests for root stack manifests, configs.env, deploy.conf, and build.sh."""

from __future__ import annotations

import json
import os
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class StackManifestContractTest(unittest.TestCase):
    def test_required_root_files_exist(self):
        required = (
            "llmproxy-data.yaml",
            "llmproxy.yaml",
            "llmproxy.local.example.yaml",
            "deploy.conf",
            "configs.env",
            ".env.example",
            "scripts/build.sh",
            "scripts/refresh_model_config.py",
            "scripts/_lib/yaml_codec.py",
            "scripts/_lib/cli_proxy_api.py",
            "scripts/litellm/config_generate.py",
            "scripts/litellm/config_sync.py",
            "scripts/litellm/key_create.py",
            "scripts/litellm/key_limits.py",
            "scripts/cli-proxy-api/config_generate.py",
            "scripts/cli-proxy-api/config_sync.py",
            "configs/model-refresh.json",
            "configs/model-refresh.schema.json",
            "configs/litellm/bootstrap.yaml",
            "configs/litellm/tamntlib_hooks.py",
            "configs/litellm/config.json",
            "configs/litellm/config.schema.json",
            "configs/litellm/key-limits.json",
            "configs/litellm/key-limits.schema.json",
            "configs/cli-proxy-api/bootstrap.yaml",
            "configs/cli-proxy-api/config.yaml",
            "configs/cli-proxy-api/config.local.example.yaml",
        )
        for rel in required:
            with self.subTest(path=rel):
                self.assertTrue((ROOT / rel).is_file(), f"Missing {rel}")

    def test_deploy_conf_declares_portainer_default_for_llmproxy(self):
        text = (ROOT / "deploy.conf").read_text(encoding="utf-8")
        entries = {}
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            key, _, val = stripped.partition("=")
            entries[key.strip()] = val.strip()
        self.assertEqual(entries.get("DEPLOY_DRIVER"), "portainer")
        self.assertEqual(entries.get("DEPLOY_STACK"), "llmproxy")

    def test_configs_env_mappings_match_llmproxy_yaml_and_tracked_or_local_targets(self):
        yaml_text = (ROOT / "llmproxy.yaml").read_text(encoding="utf-8")
        entries: dict[str, tuple[str, str]] = {}
        for line in (ROOT / "configs.env").read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            env_var, _, rest = stripped.partition("=")
            base_name, _, rel_path = rest.partition(":")
            self.assertTrue(env_var and base_name and rel_path, f"Malformed line: {line}")
            entries[env_var] = (base_name, rel_path)

        self.assertEqual(
            set(entries.keys()),
            {
                "LITELLM_CONFIG_NAME",
                "LITELLM_HOOKS_CONFIG_NAME",
                "CLI_PROXY_API_CONFIG_NAME",
            },
        )
        for env_var, (base_name, rel_path) in entries.items():
            with self.subTest(env_var=env_var):
                self.assertIn(f"${{{env_var}:-{base_name}}}", yaml_text)
                self.assertNotIn(".local.", rel_path, f"Public configs.env must reference tracked bootstrap file: {rel_path}")
                self.assertTrue((ROOT / rel_path).is_file(), f"Missing config source: {rel_path}")

    def test_stack_manifests_omit_retired_headroom_service(self):
        for rel in ("llmproxy-data.yaml", "llmproxy.yaml", "llmproxy.local.example.yaml", ".env.example"):
            text = (ROOT / rel).read_text(encoding="utf-8").lower()
            self.assertNotIn("headroom", text, f"Retired headroom reference found in {rel}")

    def test_public_json_files_are_valid_json(self):
        for rel in (
            "configs/model-refresh.json",
            "configs/model-refresh.schema.json",
            "configs/litellm/config.json",
            "configs/litellm/config.schema.json",
            "configs/litellm/key-limits.json",
            "configs/litellm/key-limits.schema.json",
        ):
            with self.subTest(path=rel):
                data = json.loads((ROOT / rel).read_text(encoding="utf-8"))
                self.assertIsInstance(data, dict)

    def test_build_script_is_executable_and_valid_bash(self):
        build_sh = ROOT / "scripts" / "build.sh"
        self.assertTrue(os.access(build_sh, os.X_OK), "scripts/build.sh must be executable")
        res = subprocess.run(
            ["bash", "-n", str(build_sh)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, f"bash -n failed: {res.stderr}")

    def test_llmproxy_yaml_declares_expected_services_and_networks(self):
        yaml_text = (ROOT / "llmproxy.yaml").read_text(encoding="utf-8")
        for service in ("litellm:", "cli-proxy-api:", "cli-proxy-api-usage:"):
            self.assertIn(f"  {service}", yaml_text)
        self.assertEqual(
            yaml_text.count("MANAGEMENT_PASSWORD: ${CLI_PROXY_API_MANAGEMENT_KEY:-}"),
            1,
            "MANAGEMENT_PASSWORD must be declared on cli-proxy-api only",
        )
        data_text = (ROOT / "llmproxy-data.yaml").read_text(encoding="utf-8")
        self.assertIn("  db:", data_text)
        self.assertIn("bakabel.type: postgres", data_text)
        self.assertIn("bakabel.type: sqlite", yaml_text)

    def test_gitignore_protects_local_and_build_files(self):
        gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        for pattern in (".env*", "*.local*", "/build/", "!*.local.example.yaml"):
            self.assertTrue(
                re.search(rf"^{re.escape(pattern)}$", gitignore, re.MULTILINE),
                f".gitignore missing pattern: {pattern}",
            )

    def test_public_docs_only_mention_repo_backed_local_filenames(self):
        allowed_local_names = {
            "llmproxy.local.yaml",
            "llmproxy.local.example.yaml",
            "model-refresh.local.json",
            "config.local.json",
            "key-limits.local.json",
            "config.local.yaml",
            "config.local.example.yaml",
        }
        doc_files = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
        pattern = re.compile(r"\b[A-Za-z0-9_.-]+\.local\.[A-Za-z0-9_.-]+\b")
        for doc in doc_files:
            text = doc.read_text(encoding="utf-8")
            found = set(pattern.findall(text))
            unexpected = sorted(found - allowed_local_names)
            with self.subTest(doc=doc.relative_to(ROOT).as_posix()):
                self.assertEqual(
                    unexpected,
                    [],
                    f"Undocumented or private *.local.* filename(s) in {doc.name}: {unexpected}",
                )


if __name__ == "__main__":
    unittest.main()
