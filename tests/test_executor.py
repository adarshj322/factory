import unittest

from factory import cli


class ExecutorTests(unittest.TestCase):
    def test_opencode_command_new_and_legacy_config(self):
        legacy = {"opencode": {"bin": "/opt/opencode", "model": "m1"}}
        cmd = cli.executor_command(legacy, "PROMPT BODY", "title")
        self.assertEqual(cmd[0], "/opt/opencode")
        self.assertIn("--format", cmd)
        self.assertIn("m1", cmd)
        self.assertEqual(cmd[-1], "PROMPT BODY")

        new = {"executor": {"kind": "opencode", "bin": "opencode",
                            "model": "m2", "extra_args": ["--extra"]}}
        cmd = cli.executor_command(new, "PROMPT", "title")
        self.assertEqual(cmd[0], "opencode")
        self.assertIn("--extra", cmd)
        self.assertEqual(cmd[-1], "PROMPT")
        self.assertEqual(cli.executor_settings(new)["kind"], "opencode")

    def test_claude_and_codex_commands(self):
        claude = cli.executor_command(
            {"executor": {"kind": "claude", "bin": "claude", "extra_args": ["--x"]}},
            "PROMPT", "title")
        self.assertEqual(claude[0], "claude")
        self.assertEqual(claude[1:3], ["-p", "PROMPT"])
        self.assertIn("--output-format", claude)
        self.assertEqual(claude[-1], "--x")

        codex = cli.executor_command(
            {"executor": {"kind": "codex", "bin": "codex", "extra_args": ["--y"]}},
            "PROMPT", "title")
        self.assertEqual(codex[0], "codex")
        self.assertEqual(codex[1:3], ["exec", "--json"])
        self.assertEqual(codex[-2:], ["--y", "PROMPT"])

    def test_custom_command_and_errors(self):
        with self.assertRaises(ValueError):
            cli.executor_command({"executor": {"kind": "custom"}}, "P", "T")
        with self.assertRaises(ValueError):
            cli.executor_command({"executor": {"kind": "unknown"}}, "P", "T")
        cmd = cli.executor_command(
            {"executor": {"kind": "custom",
                          "command": ["runner", "--title", "{title}", "--", "{prompt}"]}},
            "P", "T")
        self.assertEqual(cmd, ["runner", "--title", "T", "--", "P"])

    def test_parse_model_outputs(self):
        oc = "\n".join([
            '{"sessionID":"s1","type":"text","part":{"text":"hello"}}',
            '{"type":"step_finish","part":{"cost":0.12}}',
        ])
        parsed = cli.parse_model_output(oc, "opencode")
        self.assertEqual(parsed, {"session": "s1", "cost": 0.12,
                                  "text": "hello", "errors": []})

        claude = '{"result":"finished","session_id":"c1","total_cost_usd":0.02}'
        parsed = cli.parse_model_output(claude, "claude")
        self.assertEqual(parsed["text"], "finished")
        self.assertEqual(parsed["session"], "c1")
        self.assertAlmostEqual(parsed["cost"], 0.02)
        self.assertEqual(parsed["errors"], [])

        codex = "\n".join([
            '{"type":"item","session_id":"t1","item":{"text":"did work"}}',
            '{"type":"turn.completed","total_cost_usd":0.03}',
        ])
        parsed = cli.parse_model_output(codex, "codex")
        self.assertEqual(parsed["text"], "did work")
        self.assertEqual(parsed["session"], "t1")
        self.assertAlmostEqual(parsed["cost"], 0.03)

        self.assertEqual(cli.parse_model_output("plain output", "claude")["text"],
                         "plain output")
        err = cli.parse_model_output('{"is_error":true,"result":"boom"}', "claude")
        self.assertTrue(err["errors"])


if __name__ == "__main__":
    unittest.main()
