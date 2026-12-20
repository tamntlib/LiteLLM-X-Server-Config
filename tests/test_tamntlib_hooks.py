"""Contract and runtime tests for standalone LiteLLM callback hooks."""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import os
import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
HOOKS_PATH = ROOT / "configs" / "litellm" / "tamntlib_hooks.py"
LITELLM_YAML_PATH = ROOT / "configs" / "litellm" / "bootstrap.yaml"
CONFIGS_ENV_PATH = ROOT / "configs.env"
COMPOSE_YAML_PATH = ROOT / "llmproxy.yaml"

HAS_LITELLM = (
    importlib.util.find_spec("litellm") is not None
    and importlib.util.find_spec("backoff") is not None
)


class TamntlibHooksContractTest(unittest.TestCase):
    def test_configs_env_declares_hooks_docker_config(self):
        text = CONFIGS_ENV_PATH.read_text()
        self.assertIn(
            "LITELLM_HOOKS_CONFIG_NAME=llmproxy_litellm-hooks-py:configs/litellm/tamntlib_hooks.py",
            text,
        )

    def test_compose_uses_upstream_main_stable_and_mounts_hooks(self):
        text = COMPOSE_YAML_PATH.read_text()
        self.assertIn("image: ghcr.io/berriai/litellm:main-stable", text)
        self.assertNotIn("tamntlib/litellm-database", text)
        self.assertNotIn("LITELLM_VISION_MODEL_ROUTER_MODELS", text)
        self.assertIn("LITELLM_FORWARD_CLIENT_USER_AGENT", text)
        self.assertIn("source: litellm-hooks-py", text)
        self.assertIn("target: /app/tamntlib_hooks.py", text)
        self.assertIn("name: ${LITELLM_HOOKS_CONFIG_NAME:-llmproxy_litellm-hooks-py}", text)

    def test_litellm_yaml_registers_callbacks_in_policy_order(self):
        raw_lines = LITELLM_YAML_PATH.read_text().splitlines()
        callbacks: list[str] = []
        in_callbacks = False
        callbacks_indent = 0
        for raw_line in raw_lines:
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(raw_line) - len(raw_line.lstrip(" "))
            if not in_callbacks:
                if stripped == "callbacks:":
                    in_callbacks = True
                    callbacks_indent = indent
                continue
            if indent <= callbacks_indent:
                break
            if stripped.startswith("- "):
                callbacks.append(
                    stripped.removeprefix("-").strip().strip('"').strip("'")
                )
        self.assertEqual(
            callbacks,
            [
                "s3_v2",
                "tamntlib_hooks.client_restriction",
                "tamntlib_hooks.endpoint_routing",
                "tamntlib_hooks.alias_router",
                "tamntlib_hooks.fast_mode",
                "tamntlib_hooks.client_user_agent",
            ],
        )

    def test_litellm_yaml_disables_cooldowns_in_router_settings(self):
        raw_lines = LITELLM_YAML_PATH.read_text().splitlines()
        in_router_settings = False
        router_indent = 0
        disable_cooldowns_value = None
        for raw_line in raw_lines:
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(raw_line) - len(raw_line.lstrip(" "))
            if not in_router_settings:
                if stripped == "router_settings:":
                    in_router_settings = True
                    router_indent = indent
                continue
            if indent <= router_indent:
                break
            if stripped.startswith("disable_cooldowns:"):
                disable_cooldowns_value = stripped.split(":", 1)[1].split("#", 1)[0].strip().lower()
                break
        self.assertEqual(disable_cooldowns_value, "true")

    def test_hooks_module_is_cli_independent_and_exports_five_instances(self):
        tree = ast.parse(HOOKS_PATH.read_text())
        assigned = set()
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        assigned.add(target.id)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                assigned.add(node.target.id)
        self.assertTrue(
            {
                "client_restriction",
                "endpoint_routing",
                "alias_router",
                "fast_mode",
                "client_user_agent",
            }.issubset(assigned)
        )
        self.assertNotIn("vision_router", assigned)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertFalse(any(alias.name == "argparse" for alias in node.names))
            elif isinstance(node, ast.ImportFrom):
                self.assertNotEqual(node.module, "argparse")


@unittest.skipUnless(HAS_LITELLM, "requires litellm runtime (run inside ghcr.io/berriai/litellm:main-stable)")
class TamntlibHooksRuntimeTest(unittest.TestCase):
    def setUp(self):
        import litellm
        from litellm.integrations.custom_logger import CustomLogger
        from litellm.litellm_core_utils import get_model_cost_map as gmcm
        from litellm.litellm_core_utils import model_cost_table as mct

        self.litellm = litellm
        self.CustomLogger = CustomLogger
        self._gmcm = gmcm
        self._mct = mct
        self._saved_model_cost = dict(litellm.model_cost)
        self._saved_model_cost_inputs = gmcm.model_cost_inputs.snapshot()
        self._saved_callbacks = list(litellm.callbacks)
        self._saved_success_callbacks = list(litellm.success_callback)
        self._saved_async_success_callbacks = list(litellm._async_success_callback)
        self._saved_failure_callbacks = list(litellm.failure_callback)
        self._saved_async_failure_callbacks = list(litellm._async_failure_callback)
        self._saved_alias_map = dict(litellm.model_alias_map)
        self._saved_headers = litellm.headers
        litellm.callbacks = []
        litellm.success_callback = []
        litellm._async_success_callback = []
        litellm.failure_callback = []
        litellm._async_failure_callback = []

        spec = importlib.util.spec_from_file_location("tamntlib_hooks_test_mod", HOOKS_PATH)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.hooks = module

    def tearDown(self):
        self._gmcm.model_cost_inputs.restore(self._saved_model_cost_inputs)
        self._mct.publish(dict(self._saved_model_cost))
        self.litellm.callbacks = self._saved_callbacks
        self.litellm.success_callback = self._saved_success_callbacks
        self.litellm._async_success_callback = self._saved_async_success_callbacks
        self.litellm.failure_callback = self._saved_failure_callbacks
        self.litellm._async_failure_callback = self._saved_async_failure_callbacks
        self.litellm.model_alias_map = self._saved_alias_map
        self.litellm.headers = self._saved_headers

    def test_upstream_callback_loader_resolves_sibling_tamntlib_hooks_py(self):
        import yaml
        from litellm.proxy.common_utils.callback_utils import initialize_callbacks_on_proxy

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            config_yaml = tmp / "config.yaml"
            shutil.copy2(LITELLM_YAML_PATH, config_yaml)
            shutil.copy2(HOOKS_PATH, tmp / "tamntlib_hooks.py")
            parsed = yaml.safe_load(config_yaml.read_text())
            self.litellm.callbacks = []

            initialize_callbacks_on_proxy(
                value=parsed["litellm_settings"]["callbacks"],
                premium_user=False,
                config_file_path=str(config_yaml),
                litellm_settings=parsed["litellm_settings"],
            )

            loaded_names = [
                cb if isinstance(cb, str) else type(cb).__name__
                for cb in self.litellm.callbacks
            ]
            self.assertEqual(
                loaded_names,
                [
                    "s3_v2",
                    "ModelClientRestrictionHook",
                    "EndpointModelRoutingHook",
                    "AliasRouterHook",
                    "FastModeHook",
                    "ClientUserAgentHook",
                ],
            )
            for cb in self.litellm.callbacks[1:]:
                self.assertIsInstance(cb, self.CustomLogger)

    def test_pre_call_pipeline_enforces_client_endpoint_and_alias_specificity(self):
        from fastapi import HTTPException
        from litellm import Router
        from litellm.proxy import proxy_server
        from litellm.proxy._types import UserAPIKeyAuth
        from litellm.proxy.common_request_processing import ProxyBaseLLMRequestProcessing
        from litellm.proxy.common_utils.user_api_key_cache import UserApiKeyCache
        from litellm.proxy.proxy_server import ProxyConfig
        from litellm.proxy.utils import ProxyLogging
        from starlette.requests import Request

        router = Router(
            model_list=[
                {
                    "model_name": "a-1",
                    "litellm_params": {"model": "anthropic/a-1", "api_key": "offline", "order": 1},
                    "model_info": {"id": "dep-a-1-text", "supports_vision": False},
                },
                {
                    "model_name": "a-1",
                    "litellm_params": {"model": "anthropic/a-1-vision", "api_key": "offline", "order": 2},
                    "model_info": {"id": "dep-a-1-vision", "supports_vision": True},
                },
                {
                    "model_name": "a-2",
                    "litellm_params": {"model": "anthropic/a-2", "api_key": "offline"},
                    "model_info": {"id": "dep-a-2"},
                },
                {
                    "model_name": "a-3",
                    "litellm_params": {"model": "anthropic/a-3", "api_key": "offline"},
                    "model_info": {"id": "dep-a-3"},
                },
                {
                    "model_name": "o-1",
                    "litellm_params": {"model": "openai/o-1", "api_key": "offline", "order": 1},
                    "model_info": {"id": "dep-o-1-text", "supports_vision": False},
                },
                {
                    "model_name": "o-1",
                    "litellm_params": {"model": "openai/o-1-vision", "api_key": "offline", "order": 2},
                    "model_info": {"id": "dep-o-1-vision", "supports_vision": True},
                },
                {
                    "model_name": "gpt-image-2.6-flare",
                    "litellm_params": {"model": "openai/gpt-image-2.6-flare", "api_key": "offline"},
                    "model_info": {"id": "dep-gpt-image-flare"},
                },
                {
                    "model_name": "gpt-image-2.6-sunburst",
                    "litellm_params": {"model": "openai/gpt-image-2.6-sunburst", "api_key": "offline"},
                    "model_info": {"id": "dep-gpt-image-sunburst"},
                },
            ],
            model_group_alias={
                "claude-*": {"model": "a-1", "hidden": True},
                "claude-*-fast": {"model": "a-1-fast", "hidden": True},
                "claude-fable-*": {"model": "a-0", "hidden": True},
                "claude-fable-*-fast": {"model": "a-0-fast", "hidden": True},
                "claude-fable-5-2": "a-0",
                "claude-fable-5-2-fast": "a-0-fast",
                "claude-abc-*": {"model": "a-2", "hidden": True},
                "claude-abc-1": "a-3",
                "claude-opus-5-5": "a-1",
                "openai/claude-*": {"model": "o-1", "hidden": True},
                "gpt-*": {"model": "o-1", "hidden": True},
                "gpt-*-fast": {"model": "o-1-fast", "hidden": True},
                "gpt-*-terra": {"model": "o-2", "hidden": True},
                "gpt-*-terra-fast": {"model": "o-2-fast", "hidden": True},
                "gpt-6.2-sol": "o-1",
                "anthropic/gpt-*": {"model": "a-1", "hidden": True},
                "gpt-image-*": {"model": "gpt-image-2.6-flare", "hidden": True},
                "gpt-image-*-flare": {"model": "gpt-image-2.6-flare", "hidden": True},
                "gpt-image-*-sunburst": {"model": "gpt-image-2.6-sunburst", "hidden": True},
            },
        )
        env = {
            "MODEL_CLIENT_RESTRICTIONS": (
                "claude-*:claude-cli/2.1.309,Claude/3.6556.2;"
                "gpt-*:codex-tui/0.164.0,Codex Desktop/0.164.0,codex_vscode/0.164.0,codex_exec/0.164.0"
            ),
            "ANTHROPIC_ONLY_MODELS": "a-*,claude-*",
            "OPENAI_ONLY_MODELS": "o-*,gpt-*",
        }

        async def run_pre_call(payload: dict, *, path: str, route_type: str, user_agent: str | None = None):
            headers = []
            if user_agent is not None:
                headers.append((b"user-agent", user_agent.encode()))
            request = Request(
                {"type": "http", "method": "POST", "path": path, "query_string": b"", "headers": headers}
            )
            logging_obj = ProxyLogging(user_api_key_cache=UserApiKeyCache())
            self.litellm.callbacks = [
                self.hooks.client_restriction,
                self.hooks.endpoint_routing,
                self.hooks.alias_router,
                self.hooks.client_user_agent,
            ]
            logging_obj._init_litellm_callbacks(llm_router=router)
            processor = ProxyBaseLLMRequestProcessing(data=dict(payload))
            data, _ = await processor.common_processing_pre_call_logic(
                request=request,
                general_settings={},
                proxy_logging_obj=logging_obj,
                user_api_key_dict=UserAPIKeyAuth(),
                proxy_config=ProxyConfig(),
                route_type=route_type,
                llm_router=router,
            )
            return data

        with patch.dict(os.environ, env, clear=False), patch.object(proxy_server, "llm_router", router):
            # 1. Global alias claude-opus-5-5 -> a-1 still triggers MODEL_CLIENT_RESTRICTIONS
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    run_pre_call(
                        {"model": "claude-opus-5-5", "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/messages",
                        route_type="anthropic_messages",
                        user_agent="curl/8.0",
                    )
                )
            self.assertEqual(ctx.exception.status_code, 403)

            # 2. Missing UA header cannot be bypassed via metadata.user_agent spoof
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    run_pre_call(
                        {
                            "model": "claude-opus-5-5",
                            "messages": [{"role": "user", "content": "hi"}],
                            "metadata": {"user_agent": "claude-cli/2.1.309"},
                        },
                        path="/v1/messages",
                        route_type="anthropic_messages",
                        user_agent=None,
                    )
                )
            self.assertEqual(ctx.exception.status_code, 403)

            # 3. Below-minimum version returns 400
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    run_pre_call(
                        {"model": "claude-opus-5-5", "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/messages",
                        route_type="anthropic_messages",
                        user_agent="claude-cli/2.1.100",
                    )
                )
            self.assertEqual(ctx.exception.status_code, 400)

            # 4. Alias precedence: exact > specific wildcard > broad wildcard (even when claude-* declared first)
            for requested, expected in (
                ("claude-abc-1", "a-3"),
                ("claude-abc-2", "a-2"),
                ("claude-xyz-1", "a-1"),
                ("claude-xyz-1-fast", "a-1-fast"),
                ("claude-fable-5-2", "a-0"),
                ("claude-fable-5-2-fast", "a-0-fast"),
                ("claude-fable-6-0", "a-0"),
                ("claude-fable-6-0-fast", "a-0-fast"),
                ("claude-opus-5-5", "a-1"),
            ):
                resolved = asyncio.run(
                    run_pre_call(
                        {"model": requested, "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/messages",
                        route_type="anthropic_messages",
                        user_agent="claude-cli/2.1.309",
                    )
                )
                self.assertEqual(resolved["model"], expected)

            # 5. Native vision routing leaves model group as a-1 (no -vision suffix rewrite)
            data_vision = asyncio.run(
                run_pre_call(
                    {
                        "model": "claude-opus-5-5",
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "tool_result",
                                        "content": [{"type": "image", "source": {"type": "base64", "data": "AA=="}}],
                                    }
                                ],
                            }
                        ],
                    },
                    path="/v1/messages",
                    route_type="anthropic_messages",
                    user_agent="claude-cli/2.1.309",
                )
            )
            self.assertEqual(data_vision["model"], "a-1")

            # 6. claude-opus-5-5 rejected on /v1/chat/completions
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    run_pre_call(
                        {"model": "claude-opus-5-5", "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/chat/completions",
                        route_type="acompletion",
                        user_agent="claude-cli/2.1.309",
                    )
                )
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertIn("/v1/messages", str(ctx.exception.detail))

            # 7. Cross-protocol wildcards resolve through alias_router and enforce target endpoint policies
            data_openai_claude = asyncio.run(
                run_pre_call(
                    {"model": "openai/claude-unknown", "messages": [{"role": "user", "content": "hi"}]},
                    path="/v1/chat/completions",
                    route_type="acompletion",
                    user_agent="curl/8.0",
                )
            )
            self.assertEqual(data_openai_claude["model"], "o-1")

            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    run_pre_call(
                        {"model": "openai/claude-unknown", "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/messages",
                        route_type="anthropic_messages",
                        user_agent="curl/8.0",
                    )
                )
            self.assertEqual(ctx.exception.status_code, 400)

            data_anthropic_gpt = asyncio.run(
                run_pre_call(
                    {"model": "anthropic/gpt-unknown", "messages": [{"role": "user", "content": "hi"}]},
                    path="/v1/messages",
                    route_type="anthropic_messages",
                    user_agent="curl/8.0",
                )
            )
            self.assertEqual(data_anthropic_gpt["model"], "a-1")

            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    run_pre_call(
                        {"model": "anthropic/gpt-unknown", "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/chat/completions",
                        route_type="acompletion",
                        user_agent="curl/8.0",
                    )
                )
            self.assertEqual(ctx.exception.status_code, 400)

            # 8. Direct a-1 / o-1 are NOT client-restricted, still enforce endpoint
            data_direct_a = asyncio.run(
                run_pre_call(
                    {"model": "a-1", "messages": [{"role": "user", "content": "hi"}]},
                    path="/v1/messages",
                    route_type="anthropic_messages",
                    user_agent="curl/8.0",
                )
            )
            self.assertEqual(data_direct_a["model"], "a-1")

            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    run_pre_call(
                        {"model": "a-1", "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/chat/completions",
                        route_type="acompletion",
                        user_agent="curl/8.0",
                    )
                )
            self.assertEqual(ctx.exception.status_code, 400)

            # 9. gpt-* enforces Codex UA, gpt-image-* beats gpt-*, exact group gpt-image-2.6-sunburst preserved
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    run_pre_call(
                        {"model": "gpt-6.2-sol", "input": "hi"},
                        path="/v1/responses",
                        route_type="aresponses",
                        user_agent="curl/8.0",
                    )
                )
            self.assertEqual(ctx.exception.status_code, 403)

            for requested_gpt, expected_gpt in (
                ("gpt-9-unknown", "o-1"),
                ("gpt-9-unknown-fast", "o-1-fast"),
                ("gpt-7-terra", "o-2"),
                ("gpt-7-terra-fast", "o-2-fast"),
            ):
                data_gpt_wildcard = asyncio.run(
                    run_pre_call(
                        {"model": requested_gpt, "input": "hi"},
                        path="/v1/responses",
                        route_type="aresponses",
                        user_agent="codex-tui/0.164.0",
                    )
                )
                self.assertEqual(data_gpt_wildcard["model"], expected_gpt)

            data_ws = asyncio.run(
                run_pre_call(
                    {"model": "gpt-6.2-sol", "input": "hi"},
                    path="/v1/responses",
                    route_type="_aresponses_websocket",
                    user_agent="codex-tui/0.164.0",
                )
            )
            self.assertEqual(data_ws["model"], "o-1")

            data_compact = asyncio.run(
                run_pre_call(
                    {"model": "gpt-6.2-sol", "input": "hi"},
                    path="/v1/responses/compact",
                    route_type="acompact_responses",
                    user_agent="codex-tui/0.164.0",
                )
            )
            self.assertEqual(data_compact["model"], "o-1")

            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    run_pre_call(
                        {"model": "gpt-6.2-sol", "input": "hi"},
                        path="/v1/responses/compact",
                        route_type="acompact_responses",
                        user_agent="curl/8.0",
                    )
                )
            self.assertEqual(ctx.exception.status_code, 403)

            for anthropic_model, ua in (("claude-opus-5-5", "claude-cli/2.1.309"), ("a-1", "curl/8.0")):
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(
                        run_pre_call(
                            {"model": anthropic_model, "input": "hi"},
                            path="/v1/responses/compact",
                            route_type="acompact_responses",
                            user_agent=ua,
                        )
                    )
                self.assertEqual(ctx.exception.status_code, 400)
                self.assertIn("/v1/messages", str(ctx.exception.detail))

            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    run_pre_call(
                        {"model": "gpt-6.2-sol", "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/messages",
                        route_type="anthropic_messages",
                        user_agent="codex-tui/0.164.0",
                    )
                )
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertIn("OpenAI endpoints", str(ctx.exception.detail))

            for requested_img, expected_img in (
                ("gpt-image-2.6-sunburst", "gpt-image-2.6-sunburst"),
                ("gpt-image-3.0-sunburst", "gpt-image-2.6-sunburst"),
                ("gpt-image-3.0-flare", "gpt-image-2.6-flare"),
                ("gpt-image-99-unknown", "gpt-image-2.6-flare"),
            ):
                for image_route, image_path in (
                    ("aimage_generation", "/v1/images/generations"),
                    ("aimage_edit", "/v1/images/edits"),
                ):
                    data_img = asyncio.run(
                        run_pre_call(
                            {"model": requested_img, "prompt": "cat"},
                            path=image_path,
                            route_type=image_route,
                            user_agent="codex_exec/0.164.0",
                        )
                    )
                    self.assertEqual(data_img["model"], expected_img)

            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    run_pre_call(
                        {"model": "gpt-image-2.6-flare", "prompt": "cat"},
                        path="/v1/images/generations",
                        route_type="aimage_generation",
                        user_agent="curl/8.0",
                    )
                )
            self.assertEqual(ctx.exception.status_code, 403)

            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    run_pre_call(
                        {"model": "a-1", "prompt": "cat"},
                        path="/v1/images/generations",
                        route_type="aimage_generation",
                        user_agent="curl/8.0",
                    )
                )
            self.assertEqual(ctx.exception.status_code, 400)

            # 10. Deployment ID targeting dep-a-1-text still triggers endpoint restriction
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    run_pre_call(
                        {"model": "dep-a-1-text", "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/chat/completions",
                        route_type="acompletion",
                        user_agent="curl/8.0",
                    )
                )
            self.assertEqual(ctx.exception.status_code, 400)

            # 11. Comma-separated batch completion cannot bypass client or endpoint policies
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    run_pre_call(
                        {"model": "o-1, claude-opus-5-5", "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/chat/completions",
                        route_type="acompletion",
                        user_agent="curl/8.0",
                    )
                )
            self.assertEqual(ctx.exception.status_code, 403)

            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    run_pre_call(
                        {"model": "o-1, a-1", "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/chat/completions",
                        route_type="acompletion",
                        user_agent="curl/8.0",
                    )
                )
            self.assertEqual(ctx.exception.status_code, 400)

    def test_client_user_agent_hook_is_opt_in_and_request_local(self):
        from litellm.llms.custom_httpx.http_handler import get_default_headers
        from litellm.types.utils import CallTypes

        default_ua = get_default_headers()["User-Agent"]
        original_headers = {"X-Keep": "1", "User-Agent": "old"}
        kwargs = {
            "proxy_server_request": {"headers": {"User-Agent": "claude-cli/2.1.309"}},
            "headers": original_headers,
            "extra_headers": {"X-Extra": "2"},
        }

        with patch.dict(os.environ, {"LITELLM_FORWARD_CLIENT_USER_AGENT": "false"}, clear=False):
            result_off = asyncio.run(
                self.hooks.client_user_agent.async_pre_call_deployment_hook(kwargs, CallTypes.anthropic_messages)
            )
            self.assertIsNone(result_off)

        with patch.dict(os.environ, {"LITELLM_FORWARD_CLIENT_USER_AGENT": "true"}, clear=False):
            result_on = asyncio.run(
                self.hooks.client_user_agent.async_pre_call_deployment_hook(kwargs, CallTypes.anthropic_messages)
            )
            self.assertIsNotNone(result_on)
            assert result_on is not None
            self.assertEqual(result_on["headers"]["User-Agent"], f"claude-cli/2.1.309 {default_ua}")
            self.assertEqual(result_on["extra_headers"]["User-Agent"], f"claude-cli/2.1.309 {default_ua}")
            self.assertEqual(original_headers["User-Agent"], "old")

            crlf_kwargs = {"proxy_server_request": {"headers": {"user-agent": "bad\r\nX-Injected: 1"}}}
            result_crlf = asyncio.run(
                self.hooks.client_user_agent.async_pre_call_deployment_hook(crlf_kwargs, CallTypes.acompletion)
            )
            assert result_crlf is not None
            self.assertEqual(result_crlf["headers"]["User-Agent"], default_ua)

            result_compact = asyncio.run(
                self.hooks.client_user_agent.async_pre_call_deployment_hook(
                    {"proxy_server_request": {"headers": {"User-Agent": "codex-tui/0.164.0"}}},
                    CallTypes.acompact_responses,
                )
            )
            assert result_compact is not None
            self.assertEqual(result_compact["headers"]["User-Agent"], f"codex-tui/0.164.0 {default_ua}")

    def test_anthropic_fast_pricing_hook_forwards_speed_and_bills_2x_without_response_speed(self):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from litellm import Router
        from litellm.integrations.custom_logger import CustomLogger
        from litellm.proxy import proxy_server
        from litellm.proxy._types import UserAPIKeyAuth
        from litellm.caching.caching import DualCache

        received: list[dict[str, object]] = []
        billed: list[dict[str, object]] = []

        class SpyLogger(CustomLogger):
            async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
                billed.append(
                    {
                        "model": kwargs.get("model"),
                        "cost": kwargs.get("response_cost"),
                        "speed": getattr(getattr(response_obj, "usage", None), "speed", None),
                    }
                )

        class MockAnthropicHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                req = json.loads(self.rfile.read(length) or b"{}")
                content = req["messages"][0]["content"]
                received.append(
                    {
                        "model": req.get("model"),
                        "speed": req.get("speed"),
                        "beta": self.headers.get("anthropic-beta"),
                    }
                )
                resp_usage: dict[str, object] = {"input_tokens": 300, "output_tokens": 5}
                if content == "downgrade_standard":
                    resp_usage["speed"] = "standard"

                if req.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    u_start = dict(resp_usage)
                    u_start["output_tokens"] = 1
                    u_delta: dict[str, object] = {"output_tokens": 5}
                    if "speed" in resp_usage:
                        u_delta["speed"] = resp_usage["speed"]
                    events = (
                        (
                            "message_start",
                            {
                                "type": "message_start",
                                "message": {
                                    "id": "msg_s",
                                    "type": "message",
                                    "role": "assistant",
                                    "model": req.get("model"),
                                    "content": [],
                                    "stop_reason": None,
                                    "usage": u_start,
                                },
                            },
                        ),
                        (
                            "content_block_start",
                            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                        ),
                        (
                            "content_block_delta",
                            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "OK"}},
                        ),
                        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                        (
                            "message_delta",
                            {
                                "type": "message_delta",
                                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                "usage": u_delta,
                            },
                        ),
                        ("message_stop", {"type": "message_stop"}),
                    )
                    for event_name, payload in events:
                        self.wfile.write(f"event: {event_name}\ndata: {json.dumps(payload)}\n\n".encode())
                    self.wfile.flush()
                    return

                body = json.dumps(
                    {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "model": req.get("model"),
                        "stop_reason": "end_turn",
                        "content": [{"type": "text", "text": "OK"}],
                        "usage": resp_usage,
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = HTTPServer(("127.0.0.1", 0), MockAnthropicHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        saved_drop_params = self.litellm.drop_params
        test_keys = (
            "anthropic/gpt-6-luna",
            "a-3-fast-test",
            "anthropic/a-3-fast-test",
            "a-3-norm-test",
            "anthropic/a-3-norm-test",
            "a-claude-opus-test",
            "anthropic/a-claude-opus-test",
            "a-claude-haiku-test",
            "anthropic/a-claude-haiku-test",
        )
        saved_cost_entries = {key: self.litellm.model_cost.get(key) for key in test_keys}

        try:
            self.litellm.drop_params = True
            self.litellm.callbacks = [SpyLogger()]

            router = Router(
                model_list=[
                    {
                        "model_name": "a-3-norm-test",
                        "litellm_params": {
                            "model": "anthropic/a-3-norm-test",
                            "api_base": f"http://127.0.0.1:{port}",
                            "api_key": "k",
                        },
                        "model_info": {"base_model": "anthropic/gpt-6-luna"},
                    },
                    {
                        "model_name": "a-3-fast-test",
                        "litellm_params": {
                            "model": "anthropic/a-3-fast-test",
                            "api_base": f"http://127.0.0.1:{port}",
                            "api_key": "k",
                            "speed": "fast",
                        },
                        "model_info": {"base_model": "anthropic/gpt-6-luna"},
                    },
                    {
                        "model_name": "a-claude-opus-test",
                        "litellm_params": {
                            "model": "anthropic/a-claude-opus-test",
                            "api_base": f"http://127.0.0.1:{port}",
                            "api_key": "k",
                        },
                        "model_info": {"base_model": "claude-opus-5-5"},
                    },
                    {
                        "model_name": "a-claude-haiku-test",
                        "litellm_params": {
                            "model": "anthropic/a-claude-haiku-test",
                            "api_base": f"http://127.0.0.1:{port}",
                            "api_key": "k",
                        },
                        "model_info": {"base_model": "claude-haiku-5-5"},
                    },
                ]
            )

            hook = self.hooks.FastModeHook()
            with patch.object(proxy_server, "llm_router", router):
                async def run_all():
                    # Trigger hook on /v1/messages (first call registers; second is O(1) cache hit)
                    await hook.async_pre_call_hook(
                        UserAPIKeyAuth(), DualCache(), {"model": "a-3-norm-test"}, "anthropic_messages"
                    )
                    self.assertEqual(hook.sync_from_router(), 0)
                    # Native Claude capability propagation: opus gets supports_speed, haiku does not
                    self.assertIs(self.litellm.model_cost["a-claude-opus-test"].get("supports_speed"), True)
                    self.assertNotIn("a-claude-haiku-test", self.litellm.model_cost)

                    # 1. normal non-stream (1x)
                    await router.aanthropic_messages(
                        model="a-3-norm-test", max_tokens=16, messages=[{"role": "user", "content": "ok"}]
                    )
                    # 2. req speed=fast, response omits usage.speed (2x)
                    await router.aanthropic_messages(
                        model="a-3-norm-test", max_tokens=16, speed="fast", messages=[{"role": "user", "content": "ok"}]
                    )
                    # 3. req speed=fast, response downgrades to standard (1x)
                    await router.aanthropic_messages(
                        model="a-3-norm-test",
                        max_tokens=16,
                        speed="fast",
                        messages=[{"role": "user", "content": "downgrade_standard"}],
                    )
                    # 4. a-3-fast without client speed (2x via litellm_params.speed)
                    await router.aanthropic_messages(
                        model="a-3-fast-test", max_tokens=16, messages=[{"role": "user", "content": "ok"}]
                    )
                    # 5. a-3-fast WITH client speed=fast (idempotent 2x, not 4x)
                    await router.aanthropic_messages(
                        model="a-3-fast-test", max_tokens=16, speed="fast", messages=[{"role": "user", "content": "ok"}]
                    )
                    # 6. stream normal (1x)
                    s1 = await router.aanthropic_messages(
                        model="a-3-norm-test", max_tokens=16, stream=True, messages=[{"role": "user", "content": "ok"}]
                    )
                    async for _ in s1:
                        pass
                    # 7. stream speed=fast without response usage.speed (2x)
                    s2 = await router.aanthropic_messages(
                        model="a-3-norm-test",
                        max_tokens=16,
                        stream=True,
                        speed="fast",
                        messages=[{"role": "user", "content": "ok"}],
                    )
                    async for _ in s2:
                        pass
                    # 8. stream a-3-fast without client speed (2x)
                    s3 = await router.aanthropic_messages(
                        model="a-3-fast-test", max_tokens=16, stream=True, messages=[{"role": "user", "content": "ok"}]
                    )
                    async for _ in s3:
                        pass
                    await asyncio.sleep(0.5)

                asyncio.run(run_all())

            self.assertEqual(len(received), 8)
            self.assertEqual(len(billed), 8)
            # Speed forwarding under drop_params=True
            self.assertIsNone(received[0]["speed"])
            for idx in (1, 2, 3, 4, 6, 7):
                self.assertEqual(received[idx]["speed"], "fast", f"case {idx + 1} dropped speed")
                self.assertIn("fast-mode-2026-02-01", str(received[idx]["beta"]))
            self.assertIsNone(received[5]["speed"])

            # Billing ratios relative to normal (1x)
            base_cost = float(billed[0]["cost"])
            self.assertGreater(base_cost, 0.0)
            self.assertAlmostEqual(float(billed[1]["cost"]), base_cost * 2, places=10)
            self.assertAlmostEqual(float(billed[2]["cost"]), base_cost, places=10)
            self.assertAlmostEqual(float(billed[3]["cost"]), base_cost * 2, places=10)
            self.assertAlmostEqual(float(billed[4]["cost"]), base_cost * 2, places=10)
            self.assertAlmostEqual(float(billed[5]["cost"]), base_cost, places=10)
            self.assertAlmostEqual(float(billed[6]["cost"]), base_cost * 2, places=10)
            self.assertAlmostEqual(float(billed[7]["cost"]), base_cost * 2, places=10)
        finally:
            server.shutdown()
            server.server_close()
            self.litellm.drop_params = saved_drop_params
            for key, prev in saved_cost_entries.items():
                if prev is None:
                    self.litellm.model_cost.pop(key, None)
                else:
                    self.litellm.model_cost[key] = prev

    def test_fast_mode_hook_locks_configured_speed_and_service_tier_against_client_overrides(self):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from litellm import Router
        from litellm.integrations.custom_logger import CustomLogger
        from litellm.proxy import proxy_server
        from litellm.proxy._types import UserAPIKeyAuth
        from litellm.proxy.common_request_processing import ProxyBaseLLMRequestProcessing
        from litellm.proxy.common_utils.user_api_key_cache import UserApiKeyCache
        from litellm.proxy.proxy_server import ProxyConfig
        from litellm.proxy.utils import ProxyLogging
        from starlette.requests import Request

        received: list[dict[str, object]] = []
        billed: list[dict[str, object]] = []

        class SpyLogger(CustomLogger):
            async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
                billed.append(
                    {
                        "model": kwargs.get("model"),
                        "cost": kwargs.get("response_cost"),
                    }
                )

        class MockUpstreamHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                req = json.loads(self.rfile.read(length) or b"{}")
                received.append(
                    {
                        "path": self.path,
                        "model": req.get("model"),
                        "speed": req.get("speed"),
                        "service_tier": req.get("service_tier"),
                    }
                )
                if self.path.endswith("/v1/messages"):
                    if req.get("stream"):
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.end_headers()
                        events = (
                            (
                                "message_start",
                                {
                                    "type": "message_start",
                                    "message": {
                                        "id": "msg_s",
                                        "type": "message",
                                        "role": "assistant",
                                        "model": req.get("model"),
                                        "content": [],
                                        "stop_reason": None,
                                        "usage": {"input_tokens": 300, "output_tokens": 1},
                                    },
                                },
                            ),
                            (
                                "content_block_start",
                                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                            ),
                            (
                                "content_block_delta",
                                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "OK"}},
                            ),
                            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                            (
                                "message_delta",
                                {
                                    "type": "message_delta",
                                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                    "usage": {"output_tokens": 5},
                                },
                            ),
                            ("message_stop", {"type": "message_stop"}),
                        )
                        for event_name, payload in events:
                            self.wfile.write(f"event: {event_name}\ndata: {json.dumps(payload)}\n\n".encode())
                        self.wfile.flush()
                        return

                    body = json.dumps(
                        {
                            "id": "msg_1",
                            "type": "message",
                            "role": "assistant",
                            "model": req.get("model"),
                            "stop_reason": "end_turn",
                            "content": [{"type": "text", "text": "OK"}],
                            "usage": {"input_tokens": 300, "output_tokens": 5},
                        }
                    ).encode()
                elif self.path.endswith("/responses") or self.path.endswith("/responses/compact"):
                    body = json.dumps(
                        {
                            "id": "resp_1",
                            "object": "response",
                            "created_at": 1700000000,
                            "status": "completed",
                            "model": req.get("model"),
                            "service_tier": req.get("service_tier") or "default",
                            "output": [
                                {
                                    "id": "msg_out_1",
                                    "type": "message",
                                    "role": "assistant",
                                    "status": "completed",
                                    "content": [{"type": "output_text", "text": "OK", "annotations": []}],
                                }
                            ],
                            "usage": {"input_tokens": 300, "output_tokens": 5, "total_tokens": 305},
                        }
                    ).encode()
                else:
                    body = json.dumps(
                        {
                            "id": "chatcmpl_1",
                            "object": "chat.completion",
                            "created": 1700000000,
                            "model": req.get("model"),
                            "service_tier": req.get("service_tier") or "default",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": "OK"},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {"prompt_tokens": 300, "completion_tokens": 5, "total_tokens": 305},
                        }
                    ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = HTTPServer(("127.0.0.1", 0), MockUpstreamHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        saved_drop_params = self.litellm.drop_params
        test_keys = (
            "anthropic/gpt-6-luna",
            "a-3-lock-norm",
            "anthropic/a-3-lock-norm",
            "a-3-lock-fast",
            "anthropic/a-3-lock-fast",
            "a-3-lock-vision-fast",
            "anthropic/a-3-lock-vision-fast",
        )
        saved_cost_entries = {key: self.litellm.model_cost.get(key) for key in test_keys}

        try:
            self.litellm.drop_params = True
            router = Router(
                model_list=[
                    {
                        "model_name": "a-3-lock-norm",
                        "litellm_params": {
                            "model": "anthropic/a-3-lock-norm",
                            "api_base": f"http://127.0.0.1:{port}",
                            "api_key": "k",
                            "order": 1,
                        },
                        "model_info": {"id": "dep-a-lock-norm", "base_model": "anthropic/gpt-6-luna"},
                    },
                    {
                        "model_name": "a-3-lock-fast",
                        "litellm_params": {
                            "model": "anthropic/a-3-lock-fast",
                            "api_base": f"http://127.0.0.1:{port}",
                            "api_key": "k",
                            "order": 1,
                            "speed": "fast",
                        },
                        "model_info": {
                            "id": "dep-a-lock-fast-text",
                            "base_model": "anthropic/gpt-6-luna",
                            "supports_vision": False,
                        },
                    },
                    {
                        "model_name": "a-3-lock-fast",
                        "litellm_params": {
                            "model": "anthropic/a-3-lock-vision-fast",
                            "api_base": f"http://127.0.0.1:{port}",
                            "api_key": "k",
                            "order": 2,
                            "speed": "fast",
                        },
                        "model_info": {
                            "id": "dep-a-lock-vision-fast",
                            "base_model": "anthropic/gpt-6-luna",
                            "supports_vision": True,
                        },
                    },
                    {
                        "model_name": "a-3-lock-mixed",
                        "litellm_params": {
                            "model": "anthropic/a-3-lock-fast",
                            "api_base": f"http://127.0.0.1:{port}",
                            "api_key": "k",
                            "speed": "fast",
                        },
                        "model_info": {"id": "dep-a-mixed-fast", "base_model": "anthropic/gpt-6-luna"},
                    },
                    {
                        "model_name": "a-3-lock-mixed",
                        "litellm_params": {
                            "model": "anthropic/a-3-lock-norm",
                            "api_base": f"http://127.0.0.1:{port}",
                            "api_key": "k",
                        },
                        "model_info": {"id": "dep-a-mixed-norm", "base_model": "anthropic/gpt-6-luna"},
                    },
                    {
                        "model_name": "o-3-lock-norm",
                        "litellm_params": {
                            "model": "openai/o-3-lock-norm",
                            "api_base": f"http://127.0.0.1:{port}/v1",
                            "api_key": "k",
                            "order": 1,
                        },
                        "model_info": {"id": "dep-o-lock-norm", "base_model": "gpt-6-luna"},
                    },
                    {
                        "model_name": "o-3-lock-fast",
                        "litellm_params": {
                            "model": "openai/o-3-lock-fast",
                            "api_base": f"http://127.0.0.1:{port}/v1",
                            "api_key": "k",
                            "order": 1,
                            "service_tier": "priority",
                        },
                        "model_info": {
                            "id": "dep-o-lock-fast-text",
                            "base_model": "gpt-6-luna",
                            "supports_vision": False,
                        },
                    },
                    {
                        "model_name": "o-3-lock-fast",
                        "litellm_params": {
                            "model": "openai/o-3-lock-vision-fast",
                            "api_base": f"http://127.0.0.1:{port}/v1",
                            "api_key": "k",
                            "order": 2,
                            "service_tier": "priority",
                        },
                        "model_info": {
                            "id": "dep-o-lock-vision-fast",
                            "base_model": "gpt-6-luna",
                            "supports_vision": True,
                        },
                    },
                ],
                model_group_alias={
                    "alias-a-fast": "a-3-lock-fast",
                    "alias-o-fast": "o-3-lock-fast",
                },
            )

            fast_hook = self.hooks.FastModeHook()
            spy = SpyLogger()

            async def run_pre_call(payload: dict, *, path: str, route_type: str):
                request = Request({"type": "http", "method": "POST", "path": path, "query_string": b"", "headers": []})
                logging_obj = ProxyLogging(user_api_key_cache=UserApiKeyCache())
                self.litellm.callbacks = [self.hooks.alias_router, fast_hook, spy]
                logging_obj._init_litellm_callbacks(llm_router=router)
                processor = ProxyBaseLLMRequestProcessing(data=dict(payload))
                data, _ = await processor.common_processing_pre_call_logic(
                    request=request,
                    general_settings={},
                    proxy_logging_obj=logging_obj,
                    user_api_key_dict=UserAPIKeyAuth(),
                    proxy_config=ProxyConfig(),
                    route_type=route_type,
                    llm_router=router,
                )
                return data

            with patch.object(proxy_server, "llm_router", router):
                async def run_all():
                    # Pre-call locking checks across routes, aliases, deployment IDs, extra_body, and mixed groups
                    d_a_std = await run_pre_call(
                        {"model": "a-3-lock-fast", "speed": "standard", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/messages",
                        route_type="anthropic_messages",
                    )
                    self.assertEqual(d_a_std["speed"], "fast")

                    d_a_extra = await run_pre_call(
                        {
                            "model": "a-3-lock-fast",
                            "extra_body": {"speed": "standard", "keep": 1},
                            "max_tokens": 16,
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                        path="/v1/messages",
                        route_type="anthropic_messages",
                    )
                    self.assertEqual(d_a_extra["speed"], "fast")
                    self.assertEqual(d_a_extra["extra_body"], {"keep": 1})

                    d_a_alias = await run_pre_call(
                        {"model": "alias-a-fast", "speed": "standard", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/messages",
                        route_type="anthropic_messages",
                    )
                    self.assertEqual(d_a_alias["model"], "a-3-lock-fast")
                    self.assertEqual(d_a_alias["speed"], "fast")

                    d_a_norm = await run_pre_call(
                        {"model": "a-3-lock-norm", "speed": "standard", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/messages",
                        route_type="anthropic_messages",
                    )
                    self.assertEqual(d_a_norm["speed"], "standard")

                    d_a_mixed = await run_pre_call(
                        {"model": "a-3-lock-mixed", "speed": "standard", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/messages",
                        route_type="anthropic_messages",
                    )
                    self.assertEqual(d_a_mixed["speed"], "standard")

                    d_a_dep = await run_pre_call(
                        {"model": "dep-a-mixed-fast", "speed": "standard", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/messages",
                        route_type="anthropic_messages",
                    )
                    self.assertEqual(d_a_dep["speed"], "fast")

                    for route_type, path in (
                        ("acompletion", "/v1/chat/completions"),
                        ("aresponses", "/v1/responses"),
                        ("_aresponses_websocket", "/v1/responses"),
                        ("acompact_responses", "/v1/responses/compact"),
                    ):
                        for client_tier in ("flex", "default", "auto", "standard", "ultrafast"):
                            d_o = await run_pre_call(
                                {"model": "o-3-lock-fast", "service_tier": client_tier, "messages": [{"role": "user", "content": "hi"}]},
                                path=path,
                                route_type=route_type,
                            )
                            self.assertEqual(d_o["service_tier"], "priority", f"{route_type}/{client_tier}")

                    d_o_extra = await run_pre_call(
                        {
                            "model": "alias-o-fast",
                            "extra_body": {"service_tier": "flex", "other": True},
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                        path="/v1/chat/completions",
                        route_type="acompletion",
                    )
                    self.assertEqual(d_o_extra["model"], "o-3-lock-fast")
                    self.assertEqual(d_o_extra["service_tier"], "priority")
                    self.assertEqual(d_o_extra["extra_body"], {"other": True})

                    d_o_compact_extra = await run_pre_call(
                        {
                            "model": "alias-o-fast",
                            "extra_body": {"service_tier": "flex", "other": True},
                            "input": "hi",
                        },
                        path="/v1/responses/compact",
                        route_type="acompact_responses",
                    )
                    self.assertEqual(d_o_compact_extra["model"], "o-3-lock-fast")
                    self.assertEqual(d_o_compact_extra["service_tier"], "priority")
                    self.assertEqual(d_o_compact_extra["extra_body"], {"other": True})

                    d_o_dep = await run_pre_call(
                        {"model": "dep-o-lock-fast-text", "service_tier": "flex", "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/responses",
                        route_type="aresponses",
                    )
                    self.assertEqual(d_o_dep["service_tier"], "priority")

                    d_o_norm = await run_pre_call(
                        {"model": "o-3-lock-norm", "service_tier": "flex", "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/chat/completions",
                        route_type="acompletion",
                    )
                    self.assertEqual(d_o_norm["service_tier"], "flex")

                    d_o_compact_norm = await run_pre_call(
                        {"model": "o-3-lock-norm", "input": "hi"},
                        path="/v1/responses/compact",
                        route_type="acompact_responses",
                    )
                    self.assertNotIn("service_tier", d_o_compact_norm)

                    # End-to-end router dispatch + billing checks using pre-call outputs
                    self.litellm.callbacks = [spy]
                    # 1. a-3-lock-norm normal (1x baseline)
                    await router.aanthropic_messages(**d_a_norm)
                    # 2. a-3-lock-fast with client speed=standard -> locked to fast, 2x
                    await router.aanthropic_messages(**d_a_std)
                    # 3. a-3-lock-fast stream with client speed=standard -> locked to fast, 2x
                    d_a_stream = await run_pre_call(
                        {
                            "model": "a-3-lock-fast",
                            "speed": "standard",
                            "stream": True,
                            "max_tokens": 16,
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                        path="/v1/messages",
                        route_type="anthropic_messages",
                    )
                    self.litellm.callbacks = [spy]
                    stream_resp = await router.aanthropic_messages(**d_a_stream)
                    async for _ in stream_resp:
                        pass
                    # 4. o-3-lock-norm normal (1x baseline)
                    d_o_norm_default = await run_pre_call(
                        {"model": "o-3-lock-norm", "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/chat/completions",
                        route_type="acompletion",
                    )
                    self.litellm.callbacks = [spy]
                    await router.acompletion(**d_o_norm_default)
                    # 5. o-3-lock-norm with service_tier=flex -> preserved (0.5x)
                    await router.acompletion(**d_o_norm)
                    # 6. o-3-lock-fast with client service_tier=flex -> locked to priority (2x)
                    d_o_fast_flex = await run_pre_call(
                        {"model": "o-3-lock-fast", "service_tier": "flex", "messages": [{"role": "user", "content": "hi"}]},
                        path="/v1/chat/completions",
                        route_type="acompletion",
                    )
                    self.litellm.callbacks = [spy]
                    await router.acompletion(**d_o_fast_flex)
                    # 7. /v1/responses o-3-lock-fast with client service_tier=flex -> locked to priority (2x)
                    d_o_resp_fast_flex = await run_pre_call(
                        {"model": "o-3-lock-fast", "service_tier": "flex", "input": "hi"},
                        path="/v1/responses",
                        route_type="aresponses",
                    )
                    self.litellm.callbacks = [spy]
                    await router.aresponses(**d_o_resp_fast_flex)
                    # 8. /v1/responses/compact o-3-lock-norm without service_tier -> no tier injected (1x)
                    self.litellm.callbacks = [spy]
                    await router.acompact_responses(**d_o_compact_norm)
                    # 9. /v1/responses/compact o-3-lock-fast with client service_tier=flex -> locked to priority (2x)
                    d_o_compact_fast_flex = await run_pre_call(
                        {"model": "o-3-lock-fast", "service_tier": "flex", "input": "hi"},
                        path="/v1/responses/compact",
                        route_type="acompact_responses",
                    )
                    self.litellm.callbacks = [spy]
                    await router.acompact_responses(**d_o_compact_fast_flex)
                    await asyncio.sleep(0.5)

                asyncio.run(run_all())

            self.assertEqual(len(received), 9)
            self.assertEqual(len(billed), 9)

            # Anthropic upstream speed + billing
            self.assertEqual(received[0]["speed"], "standard")
            self.assertEqual(received[1]["speed"], "fast")
            self.assertEqual(received[2]["speed"], "fast")
            anth_base = float(billed[0]["cost"])
            self.assertGreater(anth_base, 0.0)
            self.assertAlmostEqual(float(billed[1]["cost"]), anth_base * 2, places=10)
            self.assertAlmostEqual(float(billed[2]["cost"]), anth_base * 2, places=10)

            # OpenAI upstream service_tier + billing
            self.assertIsNone(received[3]["service_tier"])
            self.assertEqual(received[4]["service_tier"], "flex")
            self.assertEqual(received[5]["service_tier"], "priority")
            self.assertEqual(received[6]["service_tier"], "priority")
            self.assertIsNone(received[7]["service_tier"])
            self.assertEqual(received[8]["service_tier"], "priority")
            oai_base = float(billed[3]["cost"])
            self.assertGreater(oai_base, 0.0)
            self.assertAlmostEqual(float(billed[4]["cost"]), oai_base * 0.5, places=10)
            self.assertAlmostEqual(float(billed[5]["cost"]), oai_base * 2, places=10)
            self.assertAlmostEqual(float(billed[6]["cost"]), oai_base * 2, places=10)
            self.assertAlmostEqual(float(billed[7]["cost"]), oai_base, places=10)
            self.assertAlmostEqual(float(billed[8]["cost"]), oai_base * 2, places=10)
        finally:
            server.shutdown()
            server.server_close()
            self.litellm.drop_params = saved_drop_params
            for key, prev in saved_cost_entries.items():
                if prev is None:
                    self.litellm.model_cost.pop(key, None)
                else:
                    self.litellm.model_cost[key] = prev

    def test_fast_mode_hook_tracks_full_source_row_across_price_reloads_and_landed_keys(self):
        import json
        from litellm import Router
        from litellm.litellm_core_utils import get_model_cost_map as gmcm
        from litellm.proxy import proxy_server

        bundled_path = Path(self.litellm.__file__).parent / "model_prices_and_context_window_backup.json"
        bundled = json.loads(bundled_path.read_bytes())

        router = Router(
            model_list=[
                {
                    "model_name": "a-3-reload-test",
                    "litellm_params": {"model": "anthropic/a-3-reload-test", "api_key": "k"},
                    "model_info": {"id": "dep-a-reload", "base_model": "anthropic/gpt-6-luna"},
                }
            ]
        )
        hook = self.hooks.FastModeHook()

        try:
            with patch.object(proxy_server, "llm_router", router):
                self.assertGreater(hook.sync_from_router(), 0)
                self.assertEqual(hook.sync_from_router(), 0)

                orig_cache_read = bundled["gpt-6-luna"]["cache_read_input_token_cost"]
                updated_cache_read = orig_cache_read * 3.0
                reloaded = dict(bundled)
                reloaded["gpt-6-luna"] = {
                    **bundled["gpt-6-luna"],
                    "cache_read_input_token_cost": updated_cache_read,
                }
                reload_result = gmcm.install_model_cost_map(json.dumps(reloaded).encode())
                self.assertIsInstance(reload_result, gmcm.ModelCostMapReloaded)

                # Registered entries survive reload via persist_across_reloads=True
                for key in ("anthropic/gpt-6-luna", "a-3-reload-test", "anthropic/a-3-reload-test"):
                    self.assertIn(key, self.litellm.model_cost)

                # Next sync catches secondary-field price changes (not just input/output)
                self.assertGreater(hook.sync_from_router(), 0)
                for key in ("anthropic/gpt-6-luna", "a-3-reload-test", "anthropic/a-3-reload-test"):
                    row = self.litellm.model_cost[key]
                    self.assertAlmostEqual(float(row["cache_read_input_token_cost"]), updated_cache_read, places=12)
                    self.assertIs(row.get("supports_speed"), True)
                    self.assertEqual(row.get("provider_specific_entry", {}).get("fast"), 2)
                self.assertEqual(hook.sync_from_router(), 0)

                # Overwriting a registered row with {} (losing supports_speed) triggers re-sync
                self.litellm.model_cost["anthropic/a-3-reload-test"] = {}
                self.assertGreater(hook.sync_from_router(), 0)
                self.assertIs(self.litellm.model_cost["anthropic/a-3-reload-test"].get("supports_speed"), True)
                self.assertEqual(hook.sync_from_router(), 0)

            # Non-Router registry where prefixed anthropic/<model> folds onto bare <model> still caches cleanly
            class BareRegistry:
                def all(self):
                    return [
                        {
                            "model_name": "a-3-bare-registry-test",
                            "litellm_params": {"model": "anthropic/a-3-bare-registry-test"},
                            "model_info": {"base_model": "anthropic/gpt-6-luna"},
                        }
                    ]

            bare_hook = self.hooks.FastModeHook()
            with patch.object(self.hooks, "_get_router_registry", return_value=BareRegistry()):
                self.assertGreater(bare_hook.sync_from_router(), 0)
                self.assertIn("a-3-bare-registry-test", self.litellm.model_cost)
                self.assertEqual(bare_hook.sync_from_router(), 0)
        finally:
            self._gmcm.model_cost_inputs.restore(self._saved_model_cost_inputs)
            self._mct.publish(dict(self._saved_model_cost))

    def test_proxy_config_boot_preserves_yaml_disable_cooldowns_across_db_reload(self):
        from fastapi import HTTPException
        from litellm.proxy import proxy_server

        saved_prisma = proxy_server.prisma_client
        saved_store_in_db = proxy_server.store_model_in_db
        saved_router = proxy_server.llm_router
        saved_proxy_config = proxy_server.proxy_config
        saved_master_key = proxy_server.master_key

        try:
            proxy_server.prisma_client = None
            proxy_server.store_model_in_db = True

            with tempfile.TemporaryDirectory() as tmpdir:
                tmp = Path(tmpdir)
                config_yaml = tmp / "config.yaml"
                shutil.copy2(LITELLM_YAML_PATH, config_yaml)
                shutil.copy2(HOOKS_PATH, tmp / "tamntlib_hooks.py")

                cfg = proxy_server.ProxyConfig()
                router, _model_list, _general_settings = asyncio.run(
                    cfg.load_config(router=None, config_file_path=str(config_yaml))
                )
            self.assertIsNotNone(router)
            self.assertIs(router.settings().disable_cooldowns, True)
            self.assertEqual(cfg.router_settings.source("disable_cooldowns"), "config")

            cfg.router_settings.apply_db_row(
                "router_settings",
                {
                    "cooldown_time": 0.0,
                    "disable_cooldowns": True,
                    "model_group_alias": {"claude-opus-5-5": "a-1"},
                },
            )
            resolved = cfg.router_settings.resolved()
            proxy_server.ProxyConfig._apply_router_settings(
                router,
                resolved,
                content_policy_owned_by_config=False,
                content_policy_rules_changed=False,
            )

            self.assertIs(router.settings().disable_cooldowns, True)
            self.assertEqual(router.settings().cooldown_time, 0)
            self.assertEqual(cfg.router_settings.source("disable_cooldowns"), "config")
            self.assertEqual(cfg.router_settings.source("cooldown_time"), "db")

            # Same-value updates from config_sync.py readback must remain allowed
            cfg.reject_config_owned_writes(
                section_name="router_settings",
                changed_keys={"disable_cooldowns": True, "cooldown_time": 0.0},
            )
            with self.assertRaises(HTTPException) as exc_info:
                cfg.reject_config_owned_writes(
                    section_name="router_settings",
                    changed_keys={"disable_cooldowns": False},
                )
            self.assertEqual(exc_info.exception.status_code, 400)
        finally:
            proxy_server.prisma_client = saved_prisma
            proxy_server.store_model_in_db = saved_store_in_db
            proxy_server.llm_router = saved_router
            proxy_server.proxy_config = saved_proxy_config
            proxy_server.master_key = saved_master_key

    def test_router_native_vision_routing_selects_order_1_text_and_order_2_vision(self):
        from litellm import Router

        router = Router(
            model_list=[
                {
                    "model_name": "a-1",
                    "litellm_params": {"model": "anthropic/a-1", "api_key": "offline", "order": 1},
                    "model_info": {"id": "dep-a-1-text", "supports_vision": False},
                },
                {
                    "model_name": "a-1",
                    "litellm_params": {"model": "anthropic/a-1-vision", "api_key": "offline", "order": 2},
                    "model_info": {"id": "dep-a-1-vision", "supports_vision": True},
                },
                {
                    "model_name": "a-1-fast",
                    "litellm_params": {"model": "anthropic/a-1-fast", "api_key": "offline", "order": 1, "speed": "fast"},
                    "model_info": {"id": "dep-a-1-fast-text", "supports_vision": False},
                },
                {
                    "model_name": "a-1-fast",
                    "litellm_params": {
                        "model": "anthropic/a-1-vision-fast",
                        "api_key": "offline",
                        "order": 2,
                        "speed": "fast",
                    },
                    "model_info": {"id": "dep-a-1-vision-fast", "supports_vision": True},
                },
                {
                    "model_name": "o-1",
                    "litellm_params": {"model": "openai/o-1", "api_key": "offline", "order": 1},
                    "model_info": {"id": "dep-o-1-text", "supports_vision": False},
                },
                {
                    "model_name": "o-1",
                    "litellm_params": {"model": "openai/o-1-vision", "api_key": "offline", "order": 2},
                    "model_info": {"id": "dep-o-1-vision", "supports_vision": True},
                },
            ]
        )

        text_messages = [{"role": "user", "content": "hello"}]
        anthropic_tool_result_image = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "content": [{"type": "image", "source": {"type": "base64", "data": "AA=="}}],
                    }
                ],
            }
        ]
        anthropic_image = [
            {"role": "user", "content": [{"type": "image", "source": {"type": "base64", "data": "AA=="}}]}
        ]
        openai_chat_image = [
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}
        ]
        openai_responses_image = [
            {"role": "user", "content": [{"type": "input_image", "image_url": "data:image/png;base64,AA=="}]}
        ]

        self.assertEqual(
            router.get_available_deployment(model="a-1", messages=text_messages)["litellm_params"]["model"],
            "anthropic/a-1",
        )
        self.assertEqual(
            router.get_available_deployment(model="a-1", messages=anthropic_tool_result_image)["litellm_params"]["model"],
            "anthropic/a-1-vision",
        )
        self.assertEqual(
            router.get_available_deployment(model="a-1-fast", messages=text_messages)["litellm_params"]["model"],
            "anthropic/a-1-fast",
        )
        self.assertEqual(
            router.get_available_deployment(model="a-1-fast", messages=anthropic_image)["litellm_params"]["model"],
            "anthropic/a-1-vision-fast",
        )
        self.assertEqual(
            router.get_available_deployment(model="o-1", messages=text_messages)["litellm_params"]["model"],
            "openai/o-1",
        )
        self.assertEqual(
            router.get_available_deployment(model="o-1", messages=openai_chat_image)["litellm_params"]["model"],
            "openai/o-1-vision",
        )
        self.assertEqual(
            router.get_available_deployment(model="o-1", request_kwargs={"input": openai_responses_image})[
                "litellm_params"
            ]["model"],
            "openai/o-1-vision",
        )

    def test_fast_mode_hook_handles_scheduled_pricing_and_late_arriving_base_model(self):
        import json
        from litellm import Router
        from litellm.litellm_core_utils import get_model_cost_map as gmcm
        from litellm.litellm_core_utils import model_cost_table as mct
        from litellm.proxy import proxy_server

        bundled_path = Path(self.litellm.__file__).parent / "model_prices_and_context_window_backup.json"
        bundled = json.loads(bundled_path.read_bytes())

        future_schedule = [
            {
                "effective_at": "2099-03-01T08:00:00Z",
                "output_cost_per_token": 9e-05,
            }
        ]
        due_and_future_schedule = [
            {
                "effective_at": "2020-01-01T00:00:00Z",
                "input_cost_per_token": 3.5e-06,
            },
            *future_schedule,
        ]

        router = Router(
            model_list=[
                {
                    "model_name": "a-1-sched-test",
                    "litellm_params": {"model": "anthropic/a-1-sched-test", "api_key": "k"},
                    "model_info": {"id": "dep-a-sched", "base_model": "anthropic/gpt-sched-test"},
                },
                {
                    "model_name": "a-0-late-test",
                    "litellm_params": {"model": "anthropic/a-0-late-test", "api_key": "k"},
                    "model_info": {"id": "dep-a-late", "base_model": "anthropic/gpt-late-arrival-test"},
                },
            ]
        )
        hook = self.hooks.FastModeHook()

        with patch.object(proxy_server, "llm_router", router):
            # Initial reload: gpt-sched-test carries future scheduled_pricing; gpt-late-arrival-test is absent
            initial_catalog = dict(bundled)
            initial_catalog["gpt-sched-test"] = {
                **bundled["gpt-6.2-sol"],
                "scheduled_pricing": future_schedule,
            }
            self.assertIsInstance(
                gmcm.install_model_cost_map(json.dumps(initial_catalog).encode()),
                gmcm.ModelCostMapReloaded,
            )

            self.assertGreater(hook.sync_from_router(), 0)
            for key in ("anthropic/gpt-sched-test", "a-1-sched-test", "anthropic/a-1-sched-test"):
                sched_row = self.litellm.model_cost[key]
                self.assertIs(sched_row.get("supports_speed"), True)
                self.assertEqual(sched_row.get("provider_specific_entry", {}).get("fast"), 2)
                self.assertEqual(sched_row.get("scheduled_pricing"), future_schedule)
            self.assertNotIn("a-0-late-test", self.litellm.model_cost)
            self.assertEqual(hook.sync_from_router(), 0)

            # Second reload: gpt-sched-test gains a due scheduled_pricing entry and gpt-late-arrival-test arrives
            reloaded_catalog = dict(initial_catalog)
            reloaded_catalog["gpt-sched-test"] = {
                **bundled["gpt-6.2-sol"],
                "scheduled_pricing": due_and_future_schedule,
            }
            reloaded_catalog["gpt-late-arrival-test"] = {
                **bundled["gpt-6-luna"],
                "input_cost_per_token": 8e-06,
                "output_cost_per_token": 4e-05,
            }
            self.assertIsInstance(
                gmcm.install_model_cost_map(json.dumps(reloaded_catalog).encode()),
                gmcm.ModelCostMapReloaded,
            )

            # Apply due scheduled_pricing and verify FastModeHook syncs both due pricing and late-arriving model
            mct.model_cost_version()
            self.assertGreater(hook.sync_from_router(), 0)
            mct.model_cost_version()

            for key in ("anthropic/gpt-sched-test", "a-1-sched-test", "anthropic/a-1-sched-test"):
                row = self.litellm.model_cost[key]
                self.assertAlmostEqual(float(row["input_cost_per_token"]), 3.5e-06, places=12)
                self.assertIs(row.get("supports_speed"), True)
                self.assertEqual(row.get("provider_specific_entry", {}).get("fast"), 2)
                self.assertEqual(row.get("scheduled_pricing"), due_and_future_schedule)

            for key in ("anthropic/gpt-late-arrival-test", "a-0-late-test", "anthropic/a-0-late-test"):
                row = self.litellm.model_cost[key]
                self.assertIs(row.get("supports_speed"), True)
                self.assertEqual(row.get("provider_specific_entry", {}).get("fast"), 2)
                self.assertAlmostEqual(float(row["input_cost_per_token"]), 8e-06, places=12)
            self.assertEqual(hook.sync_from_router(), 0)
