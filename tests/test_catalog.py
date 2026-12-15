# -*- coding: utf-8 -*-
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from workbuddy.catalog import (
    merge_model_rosters,
    model_info_from_upstream,
    parse_credit_multiplier,
    parse_reasoning,
    parse_upstream_model,
    select_cli_models,
)


class CatalogTests(unittest.TestCase):
    def test_parse_multiplier(self):
        self.assertEqual(parse_credit_multiplier("x0.79 credits"), 0.79)
        self.assertEqual(parse_credit_multiplier("x0.00"), 0.0)
        self.assertIsNone(parse_credit_multiplier("free"))
        self.assertIsNone(parse_credit_multiplier(None))

    def test_parse_singular_reasoning(self):
        reasoning = parse_reasoning({"effort": "high"})
        self.assertIsNotNone(reasoning)
        self.assertIn("low", reasoning.supported_efforts)
        self.assertEqual(reasoning.default_effort, "high")
        self.assertTrue(reasoning.can_disable_thinking)

    def test_parse_model_and_router_filter(self):
        raw_models = [
            {
                "id": "glm-5.3",
                "name": "GLM-5.3",
                "maxInputTokens": 1_000_000,
                "maxOutputTokens": 48_000,
                "credits": "x0.79",
                "supportsImages": True,
                "supportsToolCall": True,
                "reasoning": {
                    "supportedEfforts": ["low", "high", "max"],
                    "canDisableThinking": True,
                },
            },
            {
                "id": "auto",
                "name": "Auto",
                "maxInputTokens": 100_000,
                "maxOutputTokens": 8_000,
            },
            {
                "id": "disabled",
                "disabled": True,
                "maxInputTokens": 100_000,
                "maxOutputTokens": 8_000,
            },
        ]
        agents = [{"name": "cli", "models": ["glm-5.3", "auto", "missing"]}]
        models = select_cli_models(raw_models, agents)
        self.assertEqual([m.id for m in models], ["glm-5.3"])
        model = models[0]
        self.assertEqual(model.credit_multiplier, 0.79)
        self.assertEqual(model.display_name(), "GLM-5.3 · x0.79")
        self.assertTrue(model.supports_images)
        self.assertTrue(model.reasoning.can_disable_thinking)

        info = model_info_from_upstream(model)
        self.assertEqual(info.id, "glm-5.3")
        self.assertEqual(info.name, "GLM-5.3 · x0.79")
        self.assertEqual(info.max_input_length, 1_000_000)
        self.assertTrue(info.supports_tool_calling)
        self.assertTrue(info.supports_image)
        self.assertIsNotNone(info.thinking_control)
        self.assertEqual(info.thinking_control.kind, "effort")
        self.assertEqual(list(info.thinking_control.efforts), ["low", "high", "max"])
        self.assertTrue(info.thinking_control.supports_off)

    def test_refuses_off_model(self):
        raw = {
            "id": "deepseek-v4.1-flash",
            "name": "DeepSeek",
            "maxInputTokens": 1_000_000,
            "maxOutputTokens": 128_000,
            "reasoning": {
                "supportedEfforts": ["low", "high"],
                "canDisableThinking": True,
            },
        }
        model = parse_upstream_model(raw)
        info = model_info_from_upstream(model)
        self.assertFalse(info.thinking_control.supports_off)

    def test_merge_rosters(self):
        primary = select_cli_models(
            [{"id": "a", "name": "A", "maxInputTokens": 1000, "maxOutputTokens": 100}],
            None,
        )
        secondary = select_cli_models(
            [
                {"id": "a", "name": "A2", "maxInputTokens": 1000, "maxOutputTokens": 100},
                {"id": "b", "name": "B", "maxInputTokens": 1000, "maxOutputTokens": 100},
            ],
            None,
        )
        merged = merge_model_rosters(primary, secondary)
        self.assertEqual([m.id for m in merged], ["a", "b"])
        self.assertEqual(merged[0].name, "A")


if __name__ == "__main__":
    unittest.main()
