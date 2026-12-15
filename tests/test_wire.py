# -*- coding: utf-8 -*-
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from workbuddy.models import WorkBuddyCredential
from workbuddy.wire import (
    chat_headers,
    force_head_in_body,
    prepare_chat_body,
    resolve_cn_gateway,
    stable_conversation_id,
)


class WireTests(unittest.TestCase):
    def test_prepare_body_system_head_and_roles(self):
        body = {
            "model": "glm-5.3",
            "messages": [
                {"role": "developer", "content": "You are Claude Code, Anthropic's official CLI for Claude."},
                {"role": "user", "content": "hi"},
            ],
        }
        prepared = prepare_chat_body(body, model_id="glm-5.3")
        self.assertTrue(prepared["stream"])
        self.assertEqual(prepared["messages"][0]["role"], "system")
        self.assertEqual(
            prepared["messages"][0]["content"], "You are an autonomous coding agent."
        )
        self.assertEqual(prepared["messages"][1]["role"], "user")

    def test_system_head_added_when_missing(self):
        prepared = prepare_chat_body(
            {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
        )
        self.assertEqual(prepared["messages"][0]["role"], "system")
        self.assertIn("helpful assistant", prepared["messages"][0]["content"])

    def test_tool_choice_and_schema_normalization(self):
        body = {
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "t",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "arr": {"type": "array", "items": [{"type": "string"}]},
                                "n": {"type": "number", "minimum": 2, "exclusiveMinimum": True},
                            },
                            "required": "arr",
                        },
                    },
                }
            ],
            "tool_choice": {"type": "function", "function": {"name": "t"}},
        }
        prepared = prepare_chat_body(body)
        self.assertEqual(prepared["tool_choice"], "t")
        params = prepared["tools"][0]["function"]["parameters"]
        self.assertEqual(params["required"], ["arr"])
        self.assertEqual(params["properties"]["arr"]["prefixItems"], [{"type": "string"}])
        self.assertEqual(params["properties"]["n"]["exclusiveMinimum"], 2)
        self.assertNotIn("minimum", params["properties"]["n"])

    def test_tool_choice_none_removes_tools(self):
        prepared = prepare_chat_body(
            {
                "model": "m",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "function", "function": {"name": "t"}}],
                "tool_choice": "none",
            }
        )
        self.assertNotIn("tool_choice", prepared)
        self.assertNotIn("tools", prepared)

    def test_reasoning_effort_mapping_and_refusal(self):
        prepared = prepare_chat_body(
            {"model": "glm-5.3", "messages": [], "reasoning_effort": "none"},
            model_id="glm-5.3",
        )
        self.assertEqual(prepared["reasoning_effort"], "off")

        refused = prepare_chat_body(
            {"model": "deepseek-v4.1-flash", "messages": [], "reasoning_effort": "none"},
            model_id="deepseek-v4.1-flash",
        )
        self.assertNotIn("reasoning_effort", refused)

    def test_force_head(self):
        prepared = prepare_chat_body(
            {"model": "m", "messages": [{"role": "assistant", "content": "hello"}, {"role": "user", "content": "hi"}]}
        )
        forced = force_head_in_body(prepared, "system")
        self.assertIsNone(forced)  # only neutral system already starts with head
        all_forced = force_head_in_body(prepared, "all")
        self.assertIsNotNone(all_forced)
        self.assertTrue(
            any(
                "helpful assistant" in str(m.get("content"))
                for m in all_forced["messages"]
                if m.get("role") == "assistant"
            )
        )

    def test_stable_conversation_id(self):
        prepared = prepare_chat_body(
            {
                "model": "glm-5.3",
                "messages": [
                    {"role": "system", "content": "You are a helpful assistant."},
                    {"role": "user", "content": "hello"},
                ],
            }
        )
        first = stable_conversation_id(prepared)
        second = stable_conversation_id(prepared)
        self.assertEqual(first, second)
        self.assertRegex(first, r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")

    def test_chat_headers(self):
        credential = WorkBuddyCredential(
            access_token="tok", domain="workbuddy.cn", uid="u1", uin="123"
        )
        headers = chat_headers(
            credential, device_salt="a" * 64, stable_id="11111111-1111-4111-8111-111111111111"
        )
        self.assertEqual(headers["Authorization"] if "Authorization" in headers else "", "")
        self.assertEqual(headers["X-User-Id"], "u1")
        self.assertEqual(headers["X-Conversation-ID"], "11111111-1111-4111-8111-111111111111")
        self.assertEqual(headers["User-Agent"], "CLI/2.63.2 CodeBuddy/2.63.2")
        self.assertEqual(headers["X-Product"], "WorkBuddy")
        self.assertEqual(len(headers["X-Machine-ID"]), 36)
        conservative = chat_headers(credential, profile="conservative")
        self.assertEqual(conservative["X-Product"], "SaaS")
        self.assertNotIn("X-CodeBuddy-Request", conservative)

    def test_cn_gateway_allowlist(self):
        self.assertEqual(resolve_cn_gateway(""), "https://copilot.tencent.com")
        self.assertEqual(
            resolve_cn_gateway("https://wb.tencentbuddy.com"), "https://wb.tencentbuddy.com"
        )
        with self.assertRaises(ValueError):
            resolve_cn_gateway("https://evil.example.com")
        with self.assertRaises(ValueError):
            resolve_cn_gateway("http://copilot.tencent.com")


if __name__ == "__main__":
    unittest.main()
