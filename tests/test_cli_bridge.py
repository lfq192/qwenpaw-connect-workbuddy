# -*- coding: utf-8 -*-
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from workbuddy import cli_bridge, runtime

FAKE_CLI = r'''
const fs = require("fs");
const logPath = process.env.FAKE_CLI_LOG || "";
let buffer = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
  buffer += chunk;
  let idx;
  while ((idx = buffer.indexOf("\n")) >= 0) {
    const line = buffer.slice(0, idx).trim();
    buffer = buffer.slice(idx + 1);
    if (!line) continue;
    let frame;
    try { frame = JSON.parse(line); } catch (e) { continue; }
    if (frame.type === "user") {
      if (logPath) {
        fs.writeFileSync(logPath, JSON.stringify({
          prompt: frame.message.content[0].text,
          hasToken: !!process.env.CODEBUDDY_AUTH_TOKEN,
          tokenPrefix: (process.env.CODEBUDDY_AUTH_TOKEN || "").slice(0, 7),
          argv: process.argv.slice(2),
        }));
      }
      process.stdout.write(JSON.stringify({
        type: "control_request",
        request_id: "req-1",
        request: { tool_name: "Bash", subtype: "can_use_tool" }
      }) + "\n");
    } else if (frame.type === "control_response") {
      process.stdout.write(JSON.stringify({
        type: "assistant",
        message: { content: [
          { type: "tool_use", name: "Read" },
          { type: "text", text: "fake answer" }
        ] }
      }) + "\n");
      process.stdout.write(JSON.stringify({
        type: "result",
        session_id: "sess-1",
        is_error: false,
        subtype: "success",
        num_turns: 2
      }) + "\n");
    }
  }
});
'''


class CliBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.work_dir = self.data_dir / "work"
        self.work_dir.mkdir()
        self.cli_path = self.data_dir / "fake_cli.js"
        self.cli_path.write_text(FAKE_CLI, encoding="utf-8")
        self.log_path = self.data_dir / "cli-log.json"
        os.environ["FAKE_CLI_LOG"] = str(self.log_path)
        config = {
            "cli_bridge": {
                "enabled": True,
                "binary": str(self.cli_path),
                "working_dir": str(self.work_dir),
                "permission_mode": "dontAsk",
                "max_turns": 3,
                "timeout_secs": 10,
            },
            "accounts": [
                {
                    "access_token": "test-token-123",
                    "domain": "www.workbuddy.cn",
                    "uid": "u1",
                    "uin": "10001",
                    "expires_at_ms": int(time.time() * 1000) + 3600 * 1000,
                }
            ],
        }
        self.state = runtime.configure("qwenpaw-connect-workbuddy", config, self.data_dir)

    def tearDown(self):
        os.environ.pop("FAKE_CLI_LOG", None)
        self.tmp.cleanup()

    def test_resolve_cli_entry_configured(self):
        entry, error = cli_bridge.resolve_cli_entry(str(self.cli_path))
        self.assertEqual(entry, str(self.cli_path))
        self.assertEqual(error, "")

    def test_run_codebuddy_turn(self):
        text = asyncio.run(cli_bridge.run_codebuddy(prompt="hello cli"))
        self.assertIn("fake answer", text)
        self.assertIn("sess-1", text)
        self.assertIn("Read x1", text)
        self.assertIn("已拒绝的工具请求: Bash", text)
        logged = json.loads(self.log_path.read_text(encoding="utf-8"))
        self.assertEqual(logged["prompt"], "hello cli")
        self.assertTrue(logged["hasToken"])
        self.assertEqual(logged["tokenPrefix"], "test-to")
        self.assertIn("--permission-mode", logged["argv"])
        self.assertIn("dontAsk", logged["argv"])
        self.assertIn("--max-turns", logged["argv"])

    def test_disabled_bridge_refuses(self):
        self.state.config["cli_bridge"]["enabled"] = False
        text = asyncio.run(cli_bridge.run_codebuddy(prompt="hello"))
        self.assertIn("未开启", text)

    def test_parse_command(self):
        prompt, mode, label = cli_bridge.parse_codebuddy_command("")
        self.assertEqual(mode, "dontAsk")
        self.assertIn("git diff", prompt)
        prompt2, mode2, _ = cli_bridge.parse_codebuddy_command("--edit fix bug")
        self.assertEqual(mode2, "acceptEdits")
        self.assertEqual(prompt2, "fix bug")

    def test_tool_schema(self):
        from agentscope.tool import FunctionTool

        tool = FunctionTool(func=cli_bridge.codebuddy_ask)
        props = tool.input_schema.get("properties", {})
        self.assertIn("message", props)
        self.assertIn("working_dir", props)
        self.assertIn("permission_mode", props)
        self.assertEqual(tool.input_schema.get("required"), ["message"])


if __name__ == "__main__":
    unittest.main()
