"""Source-owned Claude/GPT model config refresher contracts (no live API calls)."""

from email.message import Message
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "refresh_model_config.py"


def updater(*, isolate_default_policy=True):
    spec = importlib.util.spec_from_file_location("refresh_model_config", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if isolate_default_policy:
        module.DEFAULT_POLICY_FILE = Path("/nonexistent-model-refresh-policy.json")
    return module


class UpdateClaudeAliasesTest(unittest.TestCase):
    def test_renames_only_claude_alias_keys_preserving_format_and_targets(self):
        module = updater()
        text = ('{\n  "other": {"claude-opus-5": "leave"},\n'
                '  "aliases": {\n'
                '    "claude-*": "a-1",\n'
                '    "claude-opus-5": {"model": "a-1", "hidden": true},\n'
                '    "openai/claude-opus-5": "o-1",\n'
                '    "gpt-6": "o-1"\n  }\n}\n')
        updated, changes = module.update_aliases(text, {"opus": "claude-opus-5-5"})
        expected = text.replace('"claude-opus-5": {', '"claude-opus-5-5": {').replace(
            '"openai/claude-opus-5":', '"openai/claude-opus-5-5":'
        )
        self.assertEqual(updated, expected)
        self.assertEqual(len(changes), 2)
        self.assertEqual(json.loads(updated)["other"], {"claude-opus-5": "leave"})

    def test_public_anthropic_uses_only_latest_api_id_row_without_auth(self):
        module = updater()
        document = ('# Models overview\n\n## Latest models\n'
                    '| Feature | Claude Opus | Claude Sonnet |\n'
                    '| Claude API ID | `claude-opus-9-1` | `claude-sonnet-9` |\n'
                    '| Amazon Bedrock ID | `claude-opus-99` |\n'
                    '## All models\n`claude-opus-99`\n')
        requests = []

        def open_document(request, timeout):
            requests.append(request)
            self.assertEqual(timeout, 30)
            return io.BytesIO(document.encode())

        latest = module.fetch_latest_public("anthropic", {"opus", "sonnet"}, open_url=open_document)
        self.assertEqual(latest, {"opus": "claude-opus-9-1", "sonnet": "claude-sonnet-9"})
        self.assertEqual(requests[0].full_url, "https://platform.claude.com/docs/en/models/overview.md")
        self.assertIsNone(requests[0].get_header("Authorization"))

    def test_claude_base_model_preserves_namespace_and_does_not_follow_route_alias(self):
        module = updater()
        text = ('{"aliases": {"claude-fable-5": "a-0"}, '
                '"model_name_base_model_map": {"a-0": "anthropic/claude-opus-5", "a-1": "gpt-6-sol"}}')
        updated, changes = module.update_base_models(text, {"opus": "claude-opus-5-5"})
        self.assertEqual(changes, [("a-0", "anthropic/claude-opus-5", "anthropic/claude-opus-5-5")])
        self.assertEqual(updated, text.replace('"anthropic/claude-opus-5"', '"anthropic/claude-opus-5-5"'))
        with self.assertRaisesRegex(module.UpdateError, "invalid latest model"):
            module.update_base_models(text, {"opus": "claude-fable-5"})

    def test_invalid_base_model_map_aborts_before_discovery(self):
        module = updater()
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            text = '{"aliases":{"claude-opus-5":"a-1"},"model_name_base_model_map":{"a-1":null}}'
            config.write_text(text)
            with patch.object(module, "fetch_latest_public") as fetch:
                with patch("sys.stderr", new_callable=io.StringIO) as output:
                    self.assertEqual(module.main(["--config", str(config), "--write"]), 1)
                fetch.assert_not_called()
                self.assertIn("model_name_base_model_map must be an object of strings", output.getvalue())
            self.assertEqual(config.read_text(), text)

    def test_fetches_newest_active_model_per_line_across_pages(self):
        module = updater()
        pages = [
            {"data": [
                {"line": "mythos", "id": "claude-fable-not-this", "lifecycle": "active"},
                {"line": "opus", "id": "opus-deprecated", "lifecycle": "deprecated"},
                {"line": "opus", "id": "claude-opus-5-5", "lifecycle": "active"},
                {"line": "opus", "id": "claude-opus-5", "lifecycle": "active"},
            ], "has_more": True, "last_id": "cursor /?"},
            {"data": [{"line": "fable", "id": "claude-fable-5-2", "lifecycle": "active"}],
             "has_more": False, "last_id": "claude-fable-5-2"},
        ]
        requests = []

        def open_page(request, timeout):
            requests.append(request)
            self.assertEqual(timeout, 30)
            return io.BytesIO(json.dumps(pages[len(requests) - 1]).encode())

        latest = module.fetch_latest("test-key", {"opus", "fable"}, open_url=open_page)
        self.assertEqual(latest, {"opus": "claude-opus-5-5", "fable": "claude-fable-5-2"})
        self.assertEqual(requests[0].get_header("Authorization"), "Bearer test-key")
        query = parse_qs(urlparse(requests[1].full_url).query)
        self.assertEqual(query["after_id"], ["cursor /?"])
        self.assertEqual(query["lifecycle[]"], ["active"])

    def test_cli_previews_then_writes_only_with_explicit_flag(self):
        module = updater()
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            original = '{"aliases": {"claude-opus-5": "a-1"}}\n'
            config.write_text(original)
            with patch.object(module, "fetch_latest", return_value={"opus": "claude-opus-5-5"}):
                with patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(module.main(["--source", "api", "--config", str(config)]), 0)
                self.assertEqual(config.read_text(), original)
                self.assertIn("Dry run", output.getvalue())
                with patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(module.main(["--source", "api", "--config", str(config), "--write"]), 0)
                self.assertEqual(json.loads(config.read_text())["aliases"], {"claude-opus-5-5": "a-1"})
                self.assertEqual(config.stat().st_mode & 0o777, 0o600)
                # A second run is byte-for-byte idempotent.
                before = config.stat().st_mtime_ns
                with patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(module.main(["--source", "api", "--config", str(config), "--write"]), 0)
                self.assertEqual(config.stat().st_mtime_ns, before)

    def test_missing_api_key_has_actionable_error_without_writing(self):
        module = updater()
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            original = '{"aliases": {"claude-opus-5": "a-1"}}'
            config.write_text(original)
            with patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
                with patch("sys.stderr", new_callable=io.StringIO) as output:
                    self.assertEqual(module.main(["--source", "api", "--config", str(config), "--write"]), 1)
            self.assertEqual(output.getvalue().strip(), "Update aborted: ANTHROPIC_API_KEY is required")
            self.assertEqual(config.read_text(), original)

    def test_repository_config_preserves_all_route_values_and_unrelated_sections(self):
        module = updater()
        config = SCRIPT.parents[1] / "configs/litellm/config.json"
        text = config.read_text()
        before = json.loads(text)
        latest = {"fable": "claude-fable-6-0", "opus": "claude-opus-6-0",
                  "sonnet": "claude-sonnet-6-0", "haiku": "claude-haiku-6-0"}
        self.assertEqual(module.required_lines(text), set(latest))
        updated, changes = module.update_aliases(text, latest)
        after = json.loads(updated)
        self.assertEqual(len(changes), 4)
        anthropic_models = after["providers"]["cli-proxy-api"]["interfaces"]["anthropic"]["models"]
        for index, line in enumerate(("fable", "opus", "sonnet", "haiku")):
            self.assertIn(latest[line], anthropic_models[f"a-{index}"]["aliases"])
            self.assertIn(f"claude-{line}-*", anthropic_models[f"a-{index}"]["aliases"])
        self.assertEqual(after["fallbacks"], before["fallbacks"])
        self.assertEqual(after["access_groups"], before["access_groups"])
        self.assertEqual(module.update_aliases(updated, latest), (updated, []))

    def test_collision_duplicate_keys_and_missing_line_fail_closed(self):
        module = updater()
        cases = [
            ('{"aliases":{"claude-opus-5":"a-1","claude-opus-5-5":"a-2"}}',
             {"opus": "claude-opus-5-5"}, "collision"),
            ('{"aliases":{"claude-opus-5":"a-1","claude-opus-5":"a-2"}}',
             {"opus": "claude-opus-5-5"}, "Duplicate"),
            ('{"aliases":{"claude-opus-5":"a-1"}}', {}, "Missing"),
        ]
        for text, latest, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                module.update_aliases(text, latest)

    def test_empty_or_malformed_catalogue_never_selects_a_fallback(self):
        module = updater()
        cases = [
            {"data": [], "has_more": False},
            {"data": [], "has_more": True, "last_id": "repeated"},
            {"data": []},
            {"data": "invalid"},
            {"data": [None]},
            {"data": [{"line": "opus", "lifecycle": "active", "id": ""}]},
        ]
        for page in cases:
            with self.subTest(page=page):
                def open_page(request, timeout):
                    return io.BytesIO(json.dumps(page).encode())
                with self.assertRaises(ValueError):
                    module.fetch_latest("test-key", {"opus"}, open_url=open_page)

    def test_network_error_redacts_response_and_does_not_write(self):
        module = updater()
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            original = '{"aliases": {"claude-opus-5": "a-1"}}'
            config.write_text(original)
            error = HTTPError("https://api.anthropic.com/v1/models", 401, "SECRET", Message(), io.BytesIO(b"SECRET"))
            with patch.object(module, "fetch_latest", side_effect=error):
                with patch("sys.stderr", new_callable=io.StringIO) as output:
                    self.assertEqual(module.main(["--source", "api", "--config", str(config), "--write"]), 1)
            self.assertEqual(output.getvalue().strip(), "Model discovery failed: HTTP 401")
            self.assertEqual(config.read_text(), original)

    def test_concurrent_edit_is_not_overwritten(self):
        module = updater()
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            config.write_text('{"aliases":{"claude-opus-5":"a-1"}}')
            concurrent = '{"aliases":{"claude-opus-5":"a-2"}}'

            def fetch(*args):
                config.write_text(concurrent)
                return {"opus": "claude-opus-5-5"}

            with patch.object(module, "fetch_latest", side_effect=fetch):
                with patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", new_callable=io.StringIO):
                    self.assertEqual(module.main(["--source", "api", "--config", str(config), "--write"]), 1)
            self.assertEqual(config.read_text(), concurrent)

    def test_symlink_input_is_rejected_before_discovery(self):
        module = updater()
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            config.write_text('{"aliases":{"claude-opus-5":"a-1"}}')
            link = config.with_name("link.json")
            link.symlink_to(config)
            with patch.object(module, "fetch_latest") as fetch:
                with patch("sys.stderr", new_callable=io.StringIO):
                    self.assertEqual(module.main(["--source", "api", "--config", str(link), "--write"]), 1)
            fetch.assert_not_called()
            self.assertTrue(link.is_symlink())

    def test_no_concrete_aliases_needs_no_credentials_or_network(self):
        module = updater()
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            text = '{"aliases":{"claude-*":"a-1","gpt-6":"o-1"}}'
            config.write_text(text)
            with patch.object(module, "fetch_latest") as fetch:
                with patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(module.main(["--source", "api", "--config", str(config), "--write"]), 0)
            fetch.assert_not_called()
            self.assertEqual(config.read_text(), text)


class UpdateGPTAliasesTest(unittest.TestCase):
    def test_public_openai_uses_featured_links_not_historical_versions(self):
        module = updater()
        document = ('# Models\n## Featured models\n'
                    '- [GPT Sol](/api/docs/models/gpt-9.1-sol.md): Current\n'
                    '- [GPT Astra](/api/docs/models/gpt-9-astra.md): Current\n'
                    '- [Preview](/api/docs/models/gpt-99-sol-preview.md): Excluded\n'
                    '## Browse our full catalog of models\n'
                    '- [Historical](/api/docs/models/gpt-99-sol.md): Excluded\n')
        requests = []

        def open_document(request, timeout):
            requests.append(request)
            return io.BytesIO(document.encode())

        latest = module.fetch_latest_public("openai", {"sol", "astra"}, open_url=open_document)
        self.assertEqual(latest, {"sol": "gpt-9.1-sol", "astra": "gpt-9-astra"})
        self.assertEqual(requests[0].full_url, "https://developers.openai.com/api/docs/models.md")
        self.assertIsNone(requests[0].get_header("Authorization"))

    def test_default_source_updates_both_providers_without_keys(self):
        module = updater()
        text = '{"aliases":{"claude-opus-5":"a-1","gpt-6-sol":"o-1"}}\n'
        catalogues = {"anthropic": {"opus": "claude-opus-9"}, "openai": {"sol": "gpt-9-sol"}}
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            config.write_text(text)
            with patch.dict(os.environ, {}, clear=True):
                with patch.object(module, "fetch_latest_public", side_effect=lambda provider, lines: catalogues[provider]) as public:
                    with patch.object(module, "fetch_latest") as api:
                        with patch("sys.stdout", new_callable=io.StringIO):
                            self.assertEqual(module.main(["--provider", "all", "--config", str(config), "--write"]), 0)
                        api.assert_not_called()
                    self.assertEqual(public.call_count, 2)
            self.assertEqual(json.loads(config.read_text())["aliases"], {"claude-opus-9": "a-1", "gpt-9-sol": "o-1"})

    def test_public_source_rejects_missing_ambiguous_or_changed_layout(self):
        module = updater()
        documents = [
            ("anthropic", "<html>Login required</html>"),
            ("anthropic", "## Latest models\n| Claude API ID | `claude-sonnet-9` |\n"),
            ("anthropic", "## Latest models\n| Claude API ID | `claude-opus-9` | `claude-opus-10` |\n"),
            ("anthropic", "## Latest models\n| Claude API alias | `claude-opus-9` |\n"),
            ("openai", "## Featured models\n- [Model](/api/docs/models/gpt-9-sol-preview.md): Preview\n"),
            ("openai", "## Featured models\n- [Model](https://example.org/gpt-9-sol.md): Wrong host\n"),
            ("openai", "## Featured models\n- [A](/api/docs/models/gpt-9-sol.md): A\n- [B](/api/docs/models/gpt-10-sol.md): B\n"),
            ("openai", "## Featured models\n## Featured models\n"),
        ]
        for provider, document in documents:
            with self.subTest(provider=provider, document=document):
                def open_document(request, timeout):
                    return io.BytesIO(document.encode())
                with self.assertRaises(module.UpdateError):
                    module.fetch_latest_public(provider, {"sol" if provider == "openai" else "opus"}, open_url=open_document)

    def test_public_failure_does_not_fallback_to_api_or_write_partial_changes(self):
        module = updater()
        text = '{"aliases":{"claude-opus-5":"a-1","gpt-6-sol":"o-1"}}\n'
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            config.write_text(text)
            def public(provider, lines):
                if provider == "openai":
                    raise module.UpdateError("Public catalogue is missing required model lines")
                return {"opus": "claude-opus-9"}
            with patch.object(module, "fetch_latest_public", side_effect=public):
                with patch.object(module, "fetch_latest") as api, patch.object(module, "fetch_latest_openai") as openai_api:
                    with patch("sys.stderr", new_callable=io.StringIO):
                        self.assertEqual(module.main(["--provider", "all", "--config", str(config), "--write"]), 1)
                    api.assert_not_called()
                    openai_api.assert_not_called()
            self.assertEqual(config.read_text(), text)

    def test_public_document_size_limit(self):
        module = updater()
        def open_document(request, timeout):
            return io.BytesIO(b"x" * 1_048_577)
        with self.assertRaisesRegex(module.UpdateError, "size limit"):
            module.fetch_latest_public("anthropic", {"opus"}, open_url=open_document)

    def test_cli_updates_base_models_even_when_alias_names_are_already_current(self):
        module = updater()
        text = ('{"aliases": {"gpt-6.2-sol": "o-1"}, '
                '"model_name_base_model_map": {"a-fallback-vision": "openai/gpt-6.1-sol", '
                '"o-1": "gpt-6.1-sol", "o-0-vision": "gpt-6-astra", '
                '"a-1": "claude-opus-5", "image": "openai/gpt-image-2.5-flare", '
                '"legacy_image": "gpt-image-1"}, '
                '"other": {"base_model": "gpt-6.1-sol"}}\n')
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            config.write_text(text)
            latest = {"sol": "gpt-6.2-sol", "astra": "gpt-6.2-astra", "flare": "gpt-image-2.6-flare"}
            with patch.object(module, "fetch_latest_public", return_value=latest) as fetch:
                args = ["--provider", "openai", "--config", str(config)]
                with patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(module.main([*args, "--dry-run"]), 0)
                self.assertIn("4 base_model mappings", output.getvalue())
                self.assertEqual(config.read_text(), text)
                with patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(module.main([*args, "--write"]), 0)
                fetch.assert_called_with("openai", {"sol", "astra", "flare"})
            expected = text.replace('"openai/gpt-6.1-sol"', '"openai/gpt-6.2-sol"').replace(
                '"o-1": "gpt-6.1-sol"', '"o-1": "gpt-6.2-sol"'
            ).replace('"o-0-vision": "gpt-6-astra"', '"o-0-vision": "gpt-6.2-astra"').replace(
                '"openai/gpt-image-2.5-flare"', '"openai/gpt-image-2.6-flare"'
            )
            self.assertEqual(config.read_text(), expected)

    def test_cli_openai_updates_aliases_and_base_models_together(self):
        module = updater()
        text = ('{"providers": {"cli-proxy-api": {"interfaces": {"openai": '
                '{"models": {"o-1": {}, "gpt-image-2.5-flare": {}, "gpt-image-2.5-sunburst": {}}}}}}, '
                '"aliases": {"gpt-6-sol": "o-1", "anthropic/gpt-6-sol": "a-1", '
                '"claude-opus-5": "a-1", "gpt-*": "o-1", '
                '"gpt-image-*": "gpt-image-2.5-flare", '
                '"gpt-image-2.5-flare": "gpt-image-2.5-flare", '
                '"gpt-image-2.5-sunburst": {"model": "gpt-image-2.5-sunburst", "hidden": true}}, '
                '"model_name_base_model_map": {"o-1": "gpt-6-sol"}}\n')
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            config.write_text(text)
            latest = {
                "sol": "gpt-6.1-sol",
                "flare": "gpt-image-2.6-flare",
                "sunburst": "gpt-image-2.6-sunburst",
            }
            with patch.object(module, "fetch_latest_openai", return_value=latest) as fetch:
                with patch.object(module, "fetch_latest") as anthropic:
                    with patch("sys.stdout", new_callable=io.StringIO) as output:
                        self.assertEqual(module.main(["--source", "api", "--provider", "openai", "--config", str(config)]), 0)
                    self.assertEqual(config.read_text(), text)
                    self.assertIn("Dry run: 4 aliases, 3 alias targets, 2 provider models and 1 base_model mappings", output.getvalue())
                    with patch("sys.stdout", new_callable=io.StringIO):
                        self.assertEqual(module.main(["--source", "api", "--provider", "openai", "--config", str(config), "--write"]), 0)
                    anthropic.assert_not_called()
                self.assertEqual(fetch.call_args.args[1], {"sol", "flare", "sunburst"})
            expected = (
                text.replace('"gpt-6-sol":', '"gpt-6.1-sol":')
                .replace('"anthropic/gpt-6-sol":', '"anthropic/gpt-6.1-sol":')
                .replace('"o-1": "gpt-6-sol"', '"o-1": "gpt-6.1-sol"')
                .replace('"gpt-image-2.5-flare"', '"gpt-image-2.6-flare"')
                .replace('"gpt-image-2.5-sunburst"', '"gpt-image-2.6-sunburst"')
            )
            self.assertEqual(config.read_text(), expected)

    def test_all_mode_writes_both_providers_once_and_is_idempotent(self):
        module = updater()
        text = '{"aliases":{"claude-opus-5":"a-1","gpt-6-sol":"o-1"}}\n'
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            config.write_text(text)
            with patch.object(module, "fetch_latest", return_value={"opus": "claude-opus-5-5"}):
                with patch.object(module, "fetch_latest_openai", return_value={"sol": "gpt-6.1-sol"}):
                    with patch("sys.stdout", new_callable=io.StringIO) as output:
                        self.assertEqual(module.main(["--source", "api", "--provider", "all", "--config", str(config), "--write"]), 0)
                    self.assertIn("Updated 2 aliases", output.getvalue())
                    self.assertEqual(config.read_text(), text.replace('"claude-opus-5":', '"claude-opus-5-5":').replace(
                        '"gpt-6-sol":', '"gpt-6.1-sol":'))
                    before = config.stat().st_mtime_ns
                    with patch("sys.stdout", new_callable=io.StringIO):
                        self.assertEqual(module.main(["--source", "api", "--provider", "all", "--config", str(config), "--write"]), 0)
                    self.assertEqual(config.stat().st_mtime_ns, before)

    def test_all_mode_second_provider_failure_leaves_original_bytes(self):
        module = updater()
        text = '{"aliases":{"claude-opus-5":"a-1","gpt-6-sol":"o-1"}}\n'
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            config.write_text(text)
            with patch.object(module, "fetch_latest", return_value={"opus": "claude-opus-5-5"}):
                with patch.object(module, "fetch_latest_openai", side_effect=module.UpdateError("Missing GPT line")):
                    with patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", new_callable=io.StringIO):
                        self.assertEqual(module.main(["--source", "api", "--provider", "all", "--config", str(config), "--write"]), 1)
            self.assertEqual(config.read_text(), text)

    def test_missing_openai_key_is_reported_without_anthropic_discovery(self):
        module = updater()
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            config.write_text('{"aliases":{"gpt-6-sol":"o-1"}}')
            with patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
                with patch("sys.stderr", new_callable=io.StringIO) as output:
                    self.assertEqual(module.main(["--source", "api", "--provider", "openai", "--config", str(config), "--write"]), 1)
            self.assertEqual(output.getvalue().strip(), "Update aborted: OPENAI_API_KEY is required")

    def test_openai_missing_lines_and_malformed_catalogue_fail_closed(self):
        module = updater()
        cases = [
            {"object": "list", "data": []},
            {"object": "list", "data": [None]},
            {"object": "list", "data": [{"id": "gpt-7-sol", "shutdown_date": "invalid"}]},
            {"object": "list", "data": [{"id": "gpt-7-sol"}, {"id": "gpt-7-sol"}]},
            {"object": "list", "data": [{"id": "gpt-7-sol-preview"}]},
            {"data": [{"id": "gpt-7-sol"}]},
        ]
        for page in cases:
            with self.subTest(page=page):
                def open_page(request, timeout):
                    return io.BytesIO(json.dumps(page).encode())
                with self.assertRaises(ValueError):
                    module.fetch_latest_openai("test-key", {"sol"}, open_url=open_page)

    def test_gpt_repository_aliases_and_collision_detection(self):
        module = updater()
        config = SCRIPT.parents[1] / "configs/litellm/config.json"
        text = config.read_text()
        # Synthetic future catalogue fixture, not a claim of live availability.
        latest = {
            **{line: f"gpt-7-{line}" for line in ("astra", "sol", "terra", "luna")},
            "flare": "gpt-image-3-flare",
            "sunburst": "gpt-image-3-sunburst",
        }
        self.assertEqual(module.required_lines(text, "openai"), set(latest))
        updated, changes = module.update_aliases(text, latest, "openai")
        updated, target_changes = module.update_alias_targets(updated, latest, "openai")
        updated, provider_changes = module.update_provider_models(updated, latest, "openai")
        updated, base_changes = module.update_base_models(updated, latest, "openai")
        updated, ag_changes = module.update_access_group_models(updated, latest, "openai")
        self.assertEqual(len(changes), 4)
        self.assertEqual(len(target_changes), 0)
        self.assertEqual(len(provider_changes), 2)
        self.assertEqual(len(base_changes), 10)
        self.assertEqual(len(ag_changes), 2)
        before = json.loads(text)
        after = json.loads(updated)
        anthropic_models = after["providers"]["cli-proxy-api"]["interfaces"]["anthropic"]["models"]
        openai_models = after["providers"]["cli-proxy-api"]["interfaces"]["openai"]["models"]
        self.assertEqual(anthropic_models["a-fallback"]["model_info"]["base_model"], "anthropic/gpt-7-sol")
        self.assertEqual(openai_models["o-fallback"]["model_info"]["base_model"], "gpt-7-sol")
        for index, line in enumerate(("astra", "sol", "terra", "luna")):
            self.assertIn(latest[line], openai_models[f"o-{index}"]["aliases"])
            self.assertIn(f"gpt-*-{line}", openai_models[f"o-{index}"]["aliases"])
            self.assertEqual(anthropic_models[f"a-{index}"]["model_info"]["base_model"], f"anthropic/{latest[line]}")
            self.assertEqual(openai_models[f"o-{index}"]["model_info"]["base_model"], latest[line])
        self.assertIn("gpt-image-3-flare", openai_models)
        self.assertIn("gpt-image-3-sunburst", openai_models)
        self.assertEqual(len(openai_models), len(before["providers"]["cli-proxy-api"]["interfaces"]["openai"]["models"]))
        general_models = after["access_groups"]["General"]["access_model_names"]
        self.assertIn("gpt-image-3-flare", general_models)
        self.assertIn("gpt-image-3-sunburst", general_models)
        self.assertNotIn("gpt-image-2.6-flare", general_models)
        self.assertNotIn("gpt-image-2.6-sunburst", general_models)
        collision = '{"aliases":{"gpt-6-sol":"o-1","gpt-7-sol":"o-2"}}'
        with self.assertRaisesRegex(ValueError, "collision"):
            module.update_aliases(collision, latest, "openai")
        model_alias_collision = (
            '{"providers":{"p":{"interfaces":{"openai":{"models":'
            '{"o-1":{"aliases":["gpt-6-sol"]},"o-2":{"aliases":["gpt-7-sol"]}}}}}}}'
        )
        with self.assertRaisesRegex(ValueError, "collision"):
            module.update_aliases(model_alias_collision, latest, "openai")
        provider_collision = ('{"providers":{"p":{"interfaces":{"openai":{"models":'
                              '{"gpt-image-2.5-flare":{},"gpt-image-3-flare":{}}}}}},'
                              '"aliases":{}}')
        with self.assertRaisesRegex(ValueError, "collision"):
            module.update_provider_models(provider_collision, latest, "openai")

    def test_public_openai_reads_image_models_from_full_catalog_highest_version(self):
        module = updater()
        document = ('# Models\n## Featured models\n'
                    '- [GPT Sol](/api/docs/models/gpt-6.2-sol.md): Current\n'
                    '## Browse our full catalog of models\n'
                    '- [Historical GPT](/api/docs/models/gpt-99-sol.md): Excluded for text\n'
                    '- [Image 2.5 Flare](/api/docs/models/gpt-image-2.5-flare.md): Old\n'
                    '- [Image 2.9 Flare](/api/docs/models/gpt-image-2.9-flare.md): Newer\n'
                    '- [Image 2.10 Flare](/api/docs/models/gpt-image-2.10-flare.md): Highest\n'
                    '- [Image Preview](/api/docs/models/gpt-image-99-flare-preview.md): Excluded\n'
                    '- [Image 2.5 Sunburst](/api/docs/models/gpt-image-2.5-sunburst.md): Old\n'
                    '- [Image 2.6 Sunburst](/api/docs/models/gpt-image-2.6-sunburst.md): Highest\n')

        def open_document(request, timeout):
            return io.BytesIO(document.encode())

        latest = module.fetch_latest_public("openai", {"sol", "flare", "sunburst"}, open_url=open_document)
        self.assertEqual(latest, {
            "sol": "gpt-6.2-sol",
            "flare": "gpt-image-2.10-flare",
            "sunburst": "gpt-image-2.6-sunburst",
        })
        # Image-only lookup does not require Featured models.
        image_only_doc = ('## Browse our full catalog of models\n'
                          '- [Image](/api/docs/models/gpt-image-2.6-flare.md): Current\n')
        self.assertEqual(
            module.fetch_latest_public("openai", {"flare"}, open_url=lambda r, timeout: io.BytesIO(image_only_doc.encode())),
            {"flare": "gpt-image-2.6-flare"},
        )

    def test_public_openai_image_errors_fail_closed(self):
        module = updater()
        documents = [
            "## Featured models\n- [GPT Sol](/api/docs/models/gpt-6.2-sol.md): Current\n",
            "## Browse our full catalog of models\n- [Preview](/api/docs/models/gpt-image-2.6-flare-preview.md): Preview\n",
            "## Browse our full catalog of models\n"
            "- [A](/api/docs/models/gpt-image-2.6-flare.md): A\n"
            "- [B](/api/docs/models/gpt-image-2.06-flare.md): Tie\n",
        ]
        for document in documents:
            with self.subTest(document=document):
                with self.assertRaises(module.UpdateError):
                    module.fetch_latest_public(
                        "openai", {"flare"}, open_url=lambda r, timeout: io.BytesIO(document.encode())
                    )

    def test_image_targets_and_provider_models_ignore_text_routes_and_reject_invalid_structure(self):
        module = updater()
        text = ('{"providers":{"cli-proxy-api":{"interfaces":{"openai":{"models":'
                '{"gpt-6-sol":{},"gpt-image-2.5-flare":{}}}}}},'
                '"aliases":{"gpt-6-sol":"o-1","pinned":"gpt-6-sol",'
                '"gpt-image-*":{"model":"gpt-image-2.5-flare","hidden":true}}}\n')
        latest = {"sol": "gpt-6.2-sol", "flare": "gpt-image-2.6-flare"}
        after_targets, target_changes = module.update_alias_targets(text, latest, "openai")
        self.assertEqual(target_changes, [("gpt-image-*", "gpt-image-2.5-flare", "gpt-image-2.6-flare")])
        self.assertEqual(json.loads(after_targets)["aliases"]["pinned"], "gpt-6-sol")
        after_models, model_changes = module.update_provider_models(after_targets, latest, "openai")
        self.assertEqual(model_changes, [("cli-proxy-api/openai", "gpt-image-2.5-flare", "gpt-image-2.6-flare")])
        models = json.loads(after_models)["providers"]["cli-proxy-api"]["interfaces"]["openai"]["models"]
        self.assertIn("gpt-6-sol", models)
        self.assertIn("gpt-image-2.6-flare", models)
        self.assertNotIn("gpt-image-2.5-flare", models)
        # Cross-family substitution is rejected.
        with self.assertRaisesRegex(module.UpdateError, "invalid latest model"):
            module.update_provider_models(text, {"flare": "gpt-6.2-flare"}, "openai")
        # Invalid providers or alias target structure aborts before discovery.
        for bad in (
            '{"providers":[],"aliases":{}}',
            '{"providers":{"p":{"interfaces":{"openai":{"models":[]}}}},"aliases":{}}',
            '{"aliases":{"gpt-image-*":{"model":123}}}',
        ):
            with self.subTest(bad=bad), self.assertRaises(module.UpdateError):
                module.required_lines(bad, "openai")

    def test_openai_uses_numeric_versions_not_response_order_or_creation_time(self):
        module = updater()
        models = [
            {"id": "gpt-6.9-sol", "created": 9999999999},
            {"id": "gpt-6.10-sol", "created": 1},
            {"id": "gpt-6.10-sol-2026-11-01", "created": 9999999999},
            {"id": "gpt-99-sol-preview", "created": 9999999999},
            {"id": "gpt-image-2.5-flare", "created": 9999999999},
            {"id": "gpt-image-2.6-flare", "created": 1},
            {"id": "gpt-image-2.10-flare-preview", "created": 9999999999},
            {"id": "gpt-image-3-flare", "shutdown_date": "2000-01-01"},
            {"id": "gpt-image-2.6-sunburst", "shutdown_date": None},
            {"id": "gpt-99-sol", "shutdown_date": "2000-01-01"},
            {"id": "gpt-7-astra", "shutdown_date": None},
        ]
        requests = []

        def open_page(request, timeout):
            requests.append(request)
            self.assertEqual(timeout, 30)
            return io.BytesIO(json.dumps({"object": "list", "data": models}).encode())

        latest = module.fetch_latest_openai("test-key", {"sol", "astra", "flare", "sunburst"}, open_url=open_page)
        self.assertEqual(latest, {
            "sol": "gpt-6.10-sol",
            "astra": "gpt-7-astra",
            "flare": "gpt-image-2.6-flare",
            "sunburst": "gpt-image-2.6-sunburst",
        })
        self.assertEqual(requests[0].full_url, "https://api.openai.com/v1/models")
        self.assertEqual(requests[0].get_header("Authorization"), "Bearer test-key")


class ModelRefreshPolicyAndCPATest(unittest.TestCase):
    def test_tracked_default_policy_file_is_valid(self):
        module = updater(isolate_default_policy=False)
        policy = module.load_refresh_policy(module.DEFAULT_POLICY_FILE, include_local=False)
        self.assertIsInstance(policy, dict)
        for target in module.VALID_TARGETS:
            fixed_map, ignore_set = module.resolve_target_policy(policy, target)
            self.assertIsInstance(fixed_map, dict)
            self.assertIsInstance(ignore_set, frozenset)
            self.assertTrue(set(policy.get("ignore", ())) <= ignore_set)

    def test_default_provider_is_all_across_both_providers(self):
        module = updater()
        text = '{"aliases":{"claude-opus-5":"a-1","gpt-6-sol":"o-1"}}\n'
        catalogues = {"anthropic": {"opus": "claude-opus-9"}, "openai": {"sol": "gpt-9-sol"}}
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            config.write_text(text)
            with patch.object(
                module, "fetch_latest_public", side_effect=lambda provider, lines: catalogues[provider]
            ) as public:
                with patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(module.main(["--config", str(config), "--write"]), 0)
            self.assertEqual(public.call_count, 2)
            self.assertEqual(
                json.loads(config.read_text())["aliases"],
                {"claude-opus-9": "a-1", "gpt-9-sol": "o-1"},
            )

    def test_fixed_pins_line_and_skips_network_discovery(self):
        module = updater()
        text = (
            '{"aliases":{"gpt-6.2-sol":"o-1","gpt-6.1-astra":"o-0"},'
            '"model_name_base_model_map":{"o-1":"gpt-6.2-sol","o-0":"gpt-6.1-astra"}}\n'
        )
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            policy = Path(temporary) / "model-refresh.json"
            config.write_text(text)
            policy.write_text(json.dumps({"fixed": ["gpt-6.1-sol", "gpt-6.1-astra"], "ignore": []}))
            with patch.object(module, "fetch_latest_public") as fetch:
                with patch("sys.stdout", new_callable=io.StringIO) as out:
                    self.assertEqual(
                        module.main(["--config", str(config), "--policy", str(policy), "--write"]),
                        0,
                    )
                fetch.assert_not_called()
                self.assertIn("[litellm] fixed sol -> gpt-6.1-sol", out.getvalue())
            after = json.loads(config.read_text())
            self.assertEqual(after["aliases"], {"gpt-6.1-sol": "o-1", "gpt-6.1-astra": "o-0"})
            self.assertEqual(
                after["model_name_base_model_map"],
                {"o-1": "gpt-6.1-sol", "o-0": "gpt-6.1-astra"},
            )

    def test_ignore_skips_specific_version_public_and_upgrades_on_next_release(self):
        module = updater()
        doc_62 = (
            "# Models\n## Featured models\n"
            "- [GPT Sol](/api/docs/models/gpt-6.2-sol.md): Current\n"
            "- [GPT Astra](/api/docs/models/gpt-6.3-astra.md): Current\n"
        )
        doc_63 = (
            "# Models\n## Featured models\n"
            "- [GPT Sol](/api/docs/models/gpt-6.3-sol.md): Next\n"
            "- [GPT Astra](/api/docs/models/gpt-6.3-astra.md): Current\n"
        )
        ignored_out = {}
        latest = module.fetch_latest_public(
            "openai",
            {"sol", "astra"},
            open_url=lambda r, timeout: io.BytesIO(doc_62.encode()),
            ignore={"gpt-6.2-sol"},
            ignored_out=ignored_out,
        )
        self.assertEqual(latest, {"astra": "gpt-6.3-astra"})
        self.assertEqual(ignored_out, {"sol": "gpt-6.2-sol"})

        # Next release gpt-6.3-sol is NOT ignored and updates normally.
        ignored_next = {}
        latest_next = module.fetch_latest_public(
            "openai",
            {"sol", "astra"},
            open_url=lambda r, timeout: io.BytesIO(doc_63.encode()),
            ignore={"gpt-6.2-sol"},
            ignored_out=ignored_next,
        )
        self.assertEqual(latest_next, {"sol": "gpt-6.3-sol", "astra": "gpt-6.3-astra"})
        self.assertEqual(ignored_next, {})

        # End-to-end CLI with ignored featured version preserves sol while updating astra.
        text = '{"aliases":{"gpt-6.1-sol":"o-1","gpt-6.2-astra":"o-0"}}\n'
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            policy = Path(temporary) / "model-refresh.json"
            config.write_text(text)
            policy.write_text(json.dumps({"fixed": [], "ignore": ["gpt-6.2-sol"]}))
            with patch.object(
                module,
                "fetch_latest_public",
                side_effect=lambda provider, lines, ignore=None, ignored_out=None: (
                    ignored_out.update({"sol": "gpt-6.2-sol"}) or {"astra": "gpt-6.3-astra"}
                ),
            ):
                with patch("sys.stdout", new_callable=io.StringIO) as out:
                    self.assertEqual(
                        module.main(["--config", str(config), "--policy", str(policy), "--write"]),
                        0,
                    )
                self.assertIn("[litellm] ignored sol: skipped gpt-6.2-sol", out.getvalue())
            self.assertEqual(
                json.loads(config.read_text())["aliases"],
                {"gpt-6.1-sol": "o-1", "gpt-6.3-astra": "o-0"},
            )

    def test_ignore_public_anthropic_and_openai_images(self):
        module = updater()
        anth_doc = (
            "## Latest models\n"
            "| Claude API ID | `claude-opus-5-6` | `claude-sonnet-5-6` |\n"
        )
        anth_ignored = {}
        anth_latest = module.fetch_latest_public(
            "anthropic",
            {"opus", "sonnet"},
            open_url=lambda r, timeout: io.BytesIO(anth_doc.encode()),
            ignore={"claude-opus-5-6"},
            ignored_out=anth_ignored,
        )
        self.assertEqual(anth_latest, {"sonnet": "claude-sonnet-5-6"})
        self.assertEqual(anth_ignored, {"opus": "claude-opus-5-6"})

        img_doc = (
            "## Browse our full catalog of models\n"
            "- [Img 2.6](/api/docs/models/gpt-image-2.6-flare.md): Stable\n"
            "- [Img 2.7](/api/docs/models/gpt-image-2.7-flare.md): Ignored\n"
            "- [Img 2.7 Sun](/api/docs/models/gpt-image-2.7-sunburst.md): OnlyIgnored\n"
        )
        img_ignored = {}
        img_latest = module.fetch_latest_public(
            "openai",
            {"flare", "sunburst"},
            open_url=lambda r, timeout: io.BytesIO(img_doc.encode()),
            ignore={"gpt-image-2.7-flare", "gpt-image-2.7-sunburst"},
            ignored_out=img_ignored,
        )
        self.assertEqual(img_latest, {"flare": "gpt-image-2.6-flare"})
        self.assertEqual(img_ignored, {"sunburst": "gpt-image-2.7-sunburst"})

    def test_ignore_api_sources_pick_next_non_ignored_or_skip_if_all_ignored(self):
        module = updater()
        openai_models = [
            {"id": "gpt-6.1-sol"},
            {"id": "gpt-6.2-sol"},
            {"id": "gpt-6.2-astra"},
        ]
        ignored_out = {}
        latest = module.fetch_latest_openai(
            "test-key",
            {"sol", "astra"},
            open_url=lambda r, timeout: io.BytesIO(json.dumps({"object": "list", "data": openai_models}).encode()),
            ignore={"gpt-6.2-sol", "gpt-6.2-astra"},
            ignored_out=ignored_out,
        )
        self.assertEqual(latest, {"sol": "gpt-6.1-sol"})
        self.assertEqual(ignored_out, {"astra": "gpt-6.2-astra"})

        # When gpt-6.3-sol releases, OpenAI API selects gpt-6.3-sol despite ignoring gpt-6.2-sol.
        openai_next = [*openai_models, {"id": "gpt-6.3-sol"}]
        latest_next = module.fetch_latest_openai(
            "test-key",
            {"sol"},
            open_url=lambda r, timeout: io.BytesIO(json.dumps({"object": "list", "data": openai_next}).encode()),
            ignore={"gpt-6.2-sol"},
        )
        self.assertEqual(latest_next, {"sol": "gpt-6.3-sol"})

        # Anthropic newest-first skips ignored entry and picks next active, or skips if all ignored.
        anth_pages = [
            {
                "data": [
                    {"line": "opus", "id": "claude-opus-5-6", "lifecycle": "active"},
                    {"line": "opus", "id": "claude-opus-5-5", "lifecycle": "active"},
                    {"line": "sonnet", "id": "claude-sonnet-5-6", "lifecycle": "active"},
                ],
                "has_more": False,
                "last_id": "claude-sonnet-5-6",
            }
        ]
        anth_ignored = {}
        anth_latest = module.fetch_latest(
            "test-key",
            {"opus", "sonnet"},
            open_url=lambda r, timeout: io.BytesIO(json.dumps(anth_pages[0]).encode()),
            ignore={"claude-opus-5-6", "claude-sonnet-5-6"},
            ignored_out=anth_ignored,
        )
        self.assertEqual(anth_latest, {"opus": "claude-opus-5-5"})
        self.assertEqual(anth_ignored, {"sonnet": "claude-sonnet-5-6"})

    def test_policy_validation_and_local_merge_fail_closed(self):
        module = updater()
        bad_policies = [
            ({"fixed": ["gpt-6.1-sol", "gpt-6.2-sol"]}, "Conflicting fixed"),
            ({"fixed": ["gpt-6.1-sol"], "ignore": ["gpt-6.1-sol"]}, "both fixed and ignored"),
            (
                {
                    "fixed": ["gpt-6.1-sol"],
                    "ignore": ["gpt-6.1-sol"],
                    "targets": {"litellm": {"fixed": ["gpt-6.2-sol"]}},
                },
                "both fixed and ignored",
            ),
            (
                {"ignore": ["gpt-6.2-sol"], "targets": {"litellm": {"fixed": ["gpt-6.2-sol"]}}},
                "both fixed and ignored",
            ),
            ({"fixed": ["openai/gpt-6.1-sol"]}, "Invalid canonical"),
            ({"fixed": ["gemini-4-neon-xhigh"]}, "Unsupported canonical"),
            ({"ignore": ["gpt-6.2-sol", "gpt-6.2-sol"]}, "Duplicate ignored"),
            ({"unknown": []}, "Unsupported key"),
            ({"targets": {"unknown": {}}}, "Unsupported refresh policy target"),
        ]
        for bad, pattern in bad_policies:
            with self.subTest(bad=bad), self.assertRaisesRegex(module.UpdateError, pattern):
                module.validate_refresh_policy(bad)

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary) / "model-refresh.json"
            local = Path(temporary) / "model-refresh.local.json"
            base.write_text(json.dumps({"fixed": ["gpt-6.1-sol"], "ignore": ["gpt-6.2-astra"]}))
            local.write_text(json.dumps({"targets": {"cli-proxy-api": {"fixed": ["gpt-6.0-sol"]}}}))
            merged = module.load_refresh_policy(base, include_local=True)
            self.assertEqual(
                module.resolve_target_policy(merged, "litellm"),
                ({("openai", "sol"): "gpt-6.1-sol"}, frozenset({"gpt-6.2-astra"})),
            )
            self.assertEqual(
                module.resolve_target_policy(merged, "cli-proxy-api"),
                ({("openai", "sol"): "gpt-6.0-sol"}, frozenset({"gpt-6.2-astra"})),
            )
            # --no-local skips sibling override.
            no_local = module.load_refresh_policy(base, include_local=False)
            self.assertEqual(
                module.resolve_target_policy(no_local, "cli-proxy-api"),
                ({("openai", "sol"): "gpt-6.1-sol"}, frozenset({"gpt-6.2-astra"})),
            )
            # Symlinked local policy (even broken) is rejected fail-closed.
            local.unlink()
            local.symlink_to(Path(temporary) / "missing.json")
            with self.assertRaisesRegex(module.UpdateError, "symlink"):
                module.load_refresh_policy(base, include_local=True)

    def test_cpa_repository_config_updates_only_codex_and_preserves_comments_and_regexes(self):
        module = updater()
        cpa_path = SCRIPT.parents[1] / "configs/cli-proxy-api/config.yaml"
        text = cpa_path.read_text(encoding="utf-8")
        self.assertEqual(module.required_cpa_lines(text, "openai"), {"astra", "sol", "terra", "luna"})
        self.assertEqual(module.required_cpa_lines(text, "anthropic"), set())

        # Synthetic future catalogue fixture, not a claim of live availability.
        latest = {line: f"gpt-7-{line}" for line in ("astra", "sol", "terra", "luna")}
        updated, changes = module.update_cpa_model_aliases(text, latest, "openai")
        self.assertEqual(len(changes), 36)
        self.assertEqual(module.update_cpa_model_aliases(updated, latest, "openai"), (updated, []))

        before_lines = text.splitlines()
        after_lines = updated.splitlines()
        self.assertEqual(len(before_lines), len(after_lines))
        changed_lines = [(i + 1, a, b) for i, (a, b) in enumerate(zip(before_lines, after_lines)) if a != b]
        self.assertEqual(len(changed_lines), 36)
        for _, old_line, new_line in changed_lines:
            self.assertRegex(old_line, r'^\s+name: "gpt-6(?:\.\d+)?-(astra|sol|terra|luna)"$')
            self.assertRegex(new_line, r'^\s+name: "gpt-7-(astra|sol|terra|luna)"$')

        # Comments, sensitive-patterns-replace regexes, and antigravity Gemini aliases are untouched.
        parsed_before = module._load_cpa_config(text)
        parsed_after = module._load_cpa_config(updated)
        self.assertEqual(
            parsed_after["oauth"]["model-alias"]["antigravity"],
            parsed_before["oauth"]["model-alias"]["antigravity"],
        )
        self.assertEqual(
            parsed_after["oauth"]["providers"],
            parsed_before["oauth"]["providers"],
        )
        self.assertEqual(parsed_after["requests"], parsed_before["requests"])
        self.assertEqual(len(parsed_after["oauth"]["model-alias"]["codex"]), 36)
        self.assertTrue(
            all(
                entry["name"].startswith("gpt-7-")
                for entry in parsed_after["oauth"]["model-alias"]["codex"]
            )
        )

    def test_cpa_yaml_scalar_styles_and_non_matching_sections(self):
        module = updater()
        cpa_yaml = (
            "# Header comment\n"
            "config-version: 8\n"
            "oauth:\n"
            "  providers:\n"
            "    nested:\n"
            "      model-alias:\n"
            "        codex:\n"
            "          - name: gpt-6.1-sol\n"
            "  model-alias:\n"
            "    codex:\n"
            "      - alias: a-0\n"
            "        name-extra: gpt-6.1-sol\n"
            '        name: "gpt-6.1-sol"  # double-quoted\n'
            "      - name: 'gpt-6.1-astra'  # dash-first single-quoted\n"
            "        alias: a-1\n"
            "      -\n"
            "        alias: a-2\n"
            "        name: gpt-6.1-terra # plain scalar\n"
            "    antigravity:\n"
            '      - name: "gemini-4-neon-xhigh"\n'
            '        alias: "a-0"\n'
            "requests:\n"
            "  payload:\n"
            "    override:\n"
            "      - models:\n"
            "          - name: gpt-6.1-sol\n"
        )
        latest = {"sol": "gpt-7-sol", "astra": "gpt-7-astra", "terra": "gpt-7-terra"}
        updated, changes = module.update_cpa_model_aliases(cpa_yaml, latest, "openai")
        self.assertEqual(len(changes), 3)
        self.assertIn('        name: "gpt-7-sol"  # double-quoted\n', updated)
        self.assertIn("      - name: 'gpt-7-astra'  # dash-first single-quoted\n", updated)
        self.assertIn("        name: gpt-7-terra # plain scalar\n", updated)
        # Unrelated sections & non-`name` keys must remain untouched.
        self.assertIn("          - name: gpt-6.1-sol\n", updated)
        self.assertIn("        name-extra: gpt-6.1-sol\n", updated)
        self.assertIn('      - name: "gemini-4-neon-xhigh"\n', updated)

    def test_multi_target_cli_shares_discovery_cache_and_applies_target_overrides_atomically(self):
        module = updater()
        litellm_text = (
            '{"providers":{"cli-proxy-api":{"interfaces":{"openai":{"models":'
            '{"o-1":{},"gpt-image-2.5-flare":{}}}}}},'
            '"aliases":{"gpt-6.1-sol":"o-1","gpt-6.1-astra":"o-0"}}\n'
        )
        cpa_text = (
            "config-version: 8\n"
            "oauth:\n"
            "  model-alias:\n"
            "    codex:\n"
            '      - alias: "o-0"\n'
            '        name: "gpt-6.1-astra"\n'
            '      - alias: "o-1"\n'
            '        name: "gpt-6.1-sol"\n'
        )
        with tempfile.TemporaryDirectory() as temporary:
            litellm_path = Path(temporary) / "config.json"
            cpa_path = Path(temporary) / "config.yaml"
            policy_path = Path(temporary) / "model-refresh.json"
            litellm_path.write_text(litellm_text)
            cpa_path.write_text(cpa_text)
            # Same empty policy -> discovery cache is shared across litellm + cli-proxy-api (1 fetch!).
            policy_path.write_text(json.dumps({"fixed": [], "ignore": []}))
            latest = {
                "sol": "gpt-6.3-sol",
                "astra": "gpt-6.3-astra",
                "flare": "gpt-image-2.6-flare",
            }
            with patch.object(module, "fetch_latest_public", return_value=latest) as fetch:
                with patch("sys.stdout", new_callable=io.StringIO) as out:
                    rc = module.main(
                        [
                            "--config", str(litellm_path),
                            "--cpa-config", str(cpa_path),
                            "--policy", str(policy_path),
                            "--write",
                        ]
                    )
                self.assertEqual(rc, 0)
                self.assertEqual(fetch.call_count, 1)
                self.assertIn("cpa_model_alias[codex/o-1]: gpt-6.1-sol -> gpt-6.3-sol", out.getvalue())
            self.assertIn('"gpt-6.3-sol":', litellm_path.read_text())
            self.assertIn('name: "gpt-6.3-sol"', cpa_path.read_text())
            self.assertIn('name: "gpt-6.3-astra"', cpa_path.read_text())

            # Target-specific override: pin CPA sol back to gpt-6.1-sol while leaving LiteLLM at gpt-6.3-sol.
            policy_path.write_text(
                json.dumps({"targets": {"cli-proxy-api": {"fixed": ["gpt-6.1-sol"]}}})
            )
            with patch.object(module, "fetch_latest_public", return_value=latest):
                with patch("sys.stdout", new_callable=io.StringIO):
                    rc = module.main(
                        [
                            "--config", str(litellm_path),
                            "--cpa-config", str(cpa_path),
                            "--policy", str(policy_path),
                            "--write",
                        ]
                    )
                self.assertEqual(rc, 0)
            self.assertIn('"gpt-6.3-sol":', litellm_path.read_text())
            self.assertIn('name: "gpt-6.1-sol"', cpa_path.read_text())
            self.assertIn('name: "gpt-6.3-astra"', cpa_path.read_text())

            # Concurrent edit on CPA during discovery aborts before writing EITHER file.
            litellm_before = litellm_path.read_text()
            cpa_concurrent = cpa_path.read_text() + "# concurrent edit\n"

            def mutate_cpa(provider, lines):
                cpa_path.write_text(cpa_concurrent)
                return {
                    "sol": "gpt-6.4-sol",
                    "astra": "gpt-6.4-astra",
                    "flare": "gpt-image-2.7-flare",
                }

            with patch.object(module, "fetch_latest_public", side_effect=mutate_cpa):
                with patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", new_callable=io.StringIO):
                    rc = module.main(
                        [
                            "--config", str(litellm_path),
                            "--cpa-config", str(cpa_path),
                            "--no-policy",
                            "--write",
                        ]
                    )
                self.assertEqual(rc, 1)
            self.assertEqual(litellm_path.read_text(), litellm_before)
            self.assertEqual(cpa_path.read_text(), cpa_concurrent)

    def test_cpa_only_target_and_invalid_cpa_config_fail_before_discovery(self):
        module = updater()
        with tempfile.TemporaryDirectory() as temporary:
            bad_cpa = Path(temporary) / "config.yaml"
            bad_cpa.write_text("config-version: 7\noauth: {}\n")
            with patch.object(module, "fetch_latest_public") as fetch:
                with patch("sys.stderr", new_callable=io.StringIO) as err:
                    self.assertEqual(module.main(["--cpa-config", str(bad_cpa), "--write"]), 1)
                fetch.assert_not_called()
                self.assertIn("v8 YAML mapping", err.getvalue())


if __name__ == "__main__":
    unittest.main()
