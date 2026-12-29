"""Tests for the stdio MCP server (mocked stdio, no network, no keys)."""

import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proofbraid import mcp_server, propose as propose_mod  # noqa: E402

SAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sample_repo"


def _rpc(*messages):
    """Feed raw lines (str) or messages (dict) through serve()."""
    lines = [m if isinstance(m, str) else json.dumps(m) for m in messages]
    out = io.StringIO()
    mcp_server.serve(io.StringIO("\n".join(lines) + "\n"), out)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def _call(name, arguments, msg_id=1):
    return {"jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}


class TestMcpServer(unittest.TestCase):
    def test_initialize_returns_server_info(self):
        [resp] = _rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                       "params": {"protocolVersion": "2024-11-05"}},
                      {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(resp["jsonrpc"], "2.0")
        self.assertEqual(resp["id"], 1)
        self.assertEqual(resp["result"]["serverInfo"]["name"], "proofbraid")
        self.assertIn("tools", resp["result"]["capabilities"])

    def test_tools_list_returns_core_tools(self):
        [resp] = _rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = resp["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, {
            "index_repository", "get_graph", "verify_repo",
            "propose_change", "check_change", "apply_verified_change", "list_hypotheses"})
        self.assertTrue(all(t["description"] and t["inputSchema"] for t in tools))
        self.assertTrue(all("annotations" in t for t in tools))

    def test_verify_repo_on_sample_reports_fail(self):
        [resp] = _rpc(_call("verify_repo", {"repo_path": str(SAMPLE)}))
        result = resp["result"]
        self.assertTrue(result["isError"])
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload["result"], "fail")
        self.assertTrue(any("tests failed" in f for f in payload["failures"]))

    def test_propose_change_forwards_diff_and_retry(self):
        with mock.patch.object(propose_mod, "run_propose",
                               return_value={"ok": True}) as run:
            [resp] = _rpc(_call("propose_change", {
                "repo_path": str(SAMPLE), "task": "fix add",
                "diff": True, "retry": 3}))
        self.assertFalse(resp["result"]["isError"])
        self.assertEqual(run.call_args.kwargs["diff"], True)
        self.assertEqual(run.call_args.kwargs["retry"], 3)
        self.assertEqual(run.call_args.kwargs["apply"], False)

    def test_propose_change_defaults_to_diff_and_full_opts_out(self):
        with mock.patch.object(propose_mod, "run_propose",
                               return_value={"ok": True}) as run:
            _rpc(_call("propose_change", {
                "repo_path": str(SAMPLE), "task": "fix add"}))
            self.assertEqual(run.call_args.kwargs["diff"], True)
            _rpc(_call("propose_change", {
                "repo_path": str(SAMPLE), "task": "fix add", "full": True}))
            self.assertEqual(run.call_args.kwargs["diff"], False)

    def test_propose_change_runs_propose_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            shutil.copytree(SAMPLE, repo,
                            ignore=shutil.ignore_patterns(".proofbraid"))
            original = (repo / "calc.py").read_text()
            fixed = original.replace(
                "return a + b + 1  # BUG: off by one", "return a + b")
            with mock.patch.object(
                    propose_mod.providers, "chat_json",
                    return_value={"files": [{"path": "calc.py",
                                             "content": fixed}]}) as chat, \
                    mock.patch.object(propose_mod.aux_mod,
                                      "summarize_hypothesis", return_value=None):
                [resp] = _rpc(_call("propose_change", {
                    "repo_path": str(repo), "task": "fix add",
                    "provider": "baseten", "full": True}))
                [hyps] = _rpc(_call("list_hypotheses", {"repo_path": str(repo)}))
            payload = json.loads(resp["result"]["content"][0]["text"])
            self.assertFalse(resp["result"]["isError"])
            self.assertTrue(payload["ok"])
            self.assertFalse(payload["applied"])
            self.assertEqual(chat.call_args.args[0], "baseten")
            self.assertEqual((repo / "calc.py").read_text(), original)
            listed = json.loads(hyps["result"]["content"][0]["text"])
            self.assertEqual(listed["hypotheses"][0]["id"], payload["hypothesis"])

    def test_malformed_json_gets_parse_error_and_server_continues(self):
        responses = _rpc("{not json", {"jsonrpc": "2.0", "id": 3,
                                       "method": "nope"})
        self.assertEqual(responses[0]["error"]["code"], -32700)
        self.assertIsNone(responses[0]["id"])
        self.assertEqual(responses[1]["error"]["code"], -32601)

    def test_unknown_tool_is_protocol_error_missing_args_are_tool_errors(self):
        unknown, missing = _rpc(_call("rm_rf", {}), _call("verify_repo", {}, 2))
        self.assertEqual(unknown["error"]["code"], -32602)
        self.assertTrue(missing["result"]["isError"])
        payload = json.loads(missing["result"]["content"][0]["text"])
        self.assertIn("repo_path", payload["error"])

    def test_non_object_params_are_clean_errors_and_server_continues(self):
        bad_params, bad_args, listed = _rpc(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": [1]},
            _call("verify_repo", [str(SAMPLE)], 2),
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        self.assertEqual(bad_params["error"]["code"], -32602)
        self.assertTrue(bad_args["result"]["isError"])
        self.assertIn("tools", listed["result"])


if __name__ == "__main__":
    unittest.main()
