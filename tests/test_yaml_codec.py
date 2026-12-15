"""Tests for pure-stdlib YAML 1.2 subset parser and canonical emitter."""

from __future__ import annotations

import unittest
from pathlib import Path

from scripts._lib.yaml_codec import YamlError, dumps_yaml, loads_yaml

ROOT = Path(__file__).resolve().parents[1]


class YamlCodecTest(unittest.TestCase):
    def test_scalars_and_types_follow_yaml_1_2_core_schema(self):
        doc = """
        empty_val:
        null_word: null
        null_tilde: ~
        bool_true: true
        bool_false: false
        yaml11_yes: yes
        yaml11_no: no
        yaml11_on: on
        yaml11_off: off
        int_dec: 8317
        int_neg: -42
        int_hex: 0x10
        int_oct: 0o10
        float_val: 1.25
        semver: 0.2.0
        duration: 250ms
        quoted_bool: "true"
        quoted_int: "42"
        quoted_empty: ""
        plain_apostrophe: Rewrites request's value ('default', '') cleanly # trailing comment
        url: https://raw.githubusercontent.com/tamntlib/cpa-plugins/main/registry.json
        """
        parsed = loads_yaml(doc)
        self.assertIsNone(parsed["empty_val"])
        self.assertIsNone(parsed["null_word"])
        self.assertIsNone(parsed["null_tilde"])
        self.assertIs(parsed["bool_true"], True)
        self.assertIs(parsed["bool_false"], False)
        self.assertEqual(parsed["yaml11_yes"], "yes")
        self.assertEqual(parsed["yaml11_no"], "no")
        self.assertEqual(parsed["yaml11_on"], "on")
        self.assertEqual(parsed["yaml11_off"], "off")
        self.assertEqual(parsed["int_dec"], 8317)
        self.assertEqual(parsed["int_neg"], -42)
        self.assertEqual(parsed["int_hex"], 16)
        self.assertEqual(parsed["int_oct"], 8)
        self.assertEqual(parsed["float_val"], 1.25)
        self.assertEqual(parsed["semver"], "0.2.0")
        self.assertEqual(parsed["duration"], "250ms")
        self.assertEqual(parsed["quoted_bool"], "true")
        self.assertEqual(parsed["quoted_int"], "42")
        self.assertEqual(parsed["quoted_empty"], "")
        self.assertEqual(parsed["plain_apostrophe"], "Rewrites request's value ('default', '') cleanly")
        self.assertTrue(parsed["url"].startswith("https://"))

        # Round-trip must preserve every type and value identically.
        reparsed = loads_yaml(dumps_yaml(parsed))
        self.assertEqual(reparsed, parsed)
        self.assertIs(reparsed["bool_true"], True)
        self.assertIsInstance(reparsed["quoted_bool"], str)
        self.assertEqual(reparsed["quoted_bool"], "true")

    def test_single_and_double_quoted_regexes_and_escapes_round_trip(self):
        doc = r"""
rules:
  - pattern: "(?m)^You are (?:a Claude agent, built on Anthropic's Claude Agent SDK)[^\\n]*"
    replacement: "You are a helpful coding assistant."
  - pattern: '(?i)Dual-use security tools\s*\([^)]*\)\s*require[^.\n]*\.?'
    replacement: ""
  - pattern: 'it''s a literal ''quoted'' regex\s+with\nno-newline'
    replacement: "line1\nline2\t\"quoted\" \\slash\\ \u00e9"
  - pattern: '"status":\s*"RESOURCE_EXHAUSTED"\s*\}\s*\}\s*$'
    replacement: ""
"""
        parsed = loads_yaml(doc)
        rules = parsed["rules"]
        self.assertEqual(len(rules), 4)
        self.assertIn(r"[^\n]*", rules[0]["pattern"])
        self.assertEqual(rules[1]["pattern"], r"(?i)Dual-use security tools\s*\([^)]*\)\s*require[^.\n]*\.?")
        self.assertEqual(rules[2]["pattern"], r"it's a literal 'quoted' regex\s+with\nno-newline")
        self.assertEqual(rules[2]["replacement"], 'line1\nline2\t"quoted" \\slash\\ é')
        self.assertEqual(rules[3]["pattern"], r'"status":\s*"RESOURCE_EXHAUSTED"\s*\}\s*\}\s*$')

        reparsed = loads_yaml(dumps_yaml(parsed))
        self.assertEqual(reparsed, parsed)

    def test_flow_collections_block_scalars_and_nested_sequences(self):
        doc = """
---
empty_map: {}
empty_list: []
flow_map: {url: https://example.test:8443/v1, enabled: true, tags: ["a", 'b,c', 3]}
nested_seq:
  - - x
    - y
same_indent_seq:
- one
- two
literal_strip: |-
  line a
  line b
folded_clip: >
  hello
  world
...
"""
        parsed = loads_yaml(doc)
        self.assertEqual(parsed["empty_map"], {})
        self.assertEqual(parsed["empty_list"], [])
        self.assertEqual(
            parsed["flow_map"],
            {"url": "https://example.test:8443/v1", "enabled": True, "tags": ["a", "b,c", 3]},
        )
        self.assertEqual(parsed["nested_seq"], [["x", "y"]])
        self.assertEqual(parsed["same_indent_seq"], ["one", "two"])
        self.assertEqual(parsed["literal_strip"], "line a\nline b")
        self.assertEqual(parsed["folded_clip"], "hello world\n")
        self.assertEqual(loads_yaml(dumps_yaml(parsed)), parsed)

    def test_round_trips_all_public_repo_yaml_files(self):
        yaml_files = (
            "configs/litellm/bootstrap.yaml",
            "configs/cli-proxy-api/bootstrap.yaml",
            "configs/cli-proxy-api/config.yaml",
            "configs/cli-proxy-api/config.local.example.yaml",
            "llmproxy.yaml",
            "llmproxy-data.yaml",
            "llmproxy.local.example.yaml",
        )
        for rel in yaml_files:
            with self.subTest(path=rel):
                raw = (ROOT / rel).read_text(encoding="utf-8")
                parsed = loads_yaml(raw)
                self.assertIsInstance(parsed, dict)
                dumped = dumps_yaml(parsed)
                self.assertEqual(loads_yaml(dumped), parsed)

    def test_rejects_duplicate_keys_and_unsupported_yaml_fail_closed(self):
        invalid_samples = [
            ("duplicate block key", "a: 1\na: 2\n"),
            ("duplicate flow key", "m: {a: 1, a: 2}\n"),
            ("tab indentation", "a:\n\tb: 1\n"),
            ("anchor", "a: &ref 1\n"),
            ("alias", "a: *ref\n"),
            ("explicit tag", "a: !!str 1\n"),
            ("merge key", "a:\n  <<: *base\n"),
            ("complex key", "? [a, b]\n: 1\n"),
            ("unterminated double quote", 'a: "unterminated\n'),
            ("unterminated single quote", "a: 'unterminated\n"),
            ("multi document", "a: 1\n---\nb: 2\n"),
            ("unknown escape", 'a: "\\q"\n'),
        ]
        for label, sample in invalid_samples:
            with self.subTest(case=label):
                with self.assertRaises(YamlError):
                    loads_yaml(sample)


if __name__ == "__main__":
    unittest.main()
