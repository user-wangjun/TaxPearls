"""Web-owned Feishu startup must not make the website depend on Node or the network."""
import os
import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from webapp.feishu_process import BOT, bot_environment, run_bot, notify_pending


CREDS = {"TAXPEARLS_FEISHU_APP_ID": "cli_test", "TAXPEARLS_FEISHU_APP_SECRET": "test-only"}


class FeishuProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_skip_incomplete_or_disabled(self):
        with patch("asyncio.create_subprocess_exec") as start:
            for env in ({}, {**CREDS, "TAXPEARLS_FEISHU_APP_SECRET": " "},
                        {**CREDS, "TAXPEARLS_FEISHU_AUTOSTART": "0"}):
                with patch.dict(os.environ, env, clear=True):
                    async with run_bot("127.0.0.1", 8000):
                        start.assert_not_called()

    async def test_single_child_uses_bound_port_and_exits_on_server_error(self):
        child = Mock(wait=AsyncMock(return_value=0))
        env = {**CREDS, "TAXPEARLS_FEISHU_APP_TENANT_KEY": "website-only",
               "TAXPEARLS_FEISHU_BRIDGE_URL": ""}
        with patch.dict(os.environ, env, clear=True), patch("asyncio.create_subprocess_exec", return_value=child) as start:
            with self.assertRaisesRegex(RuntimeError, "server stopped"):
                async with run_bot("0.0.0.0", 9012):
                    start.assert_awaited_once()
                    self.assertEqual(start.call_args.args, ("node", str(BOT), "--managed"))
                    passed = start.call_args.kwargs["env"]
                    self.assertNotIn("TAXPEARLS_FEISHU_APP_TENANT_KEY", passed)
                    self.assertEqual(passed["TAXPEARLS_FEISHU_BRIDGE_URL"], "http://127.0.0.1:9012")
                    child.stdin.close.assert_not_called()
                    raise RuntimeError("server stopped")
            child.stdin.close.assert_called_once()
            child.wait.assert_awaited_once()
            child.kill.assert_not_called()

    async def test_only_managed_local_bridge_gets_commit_wakes(self):
        child = Mock(wait=AsyncMock(return_value=0))
        child.stdin.is_closing.return_value = False
        env = {**CREDS, "TAXPEARLS_FEISHU_BINDING_ENABLED": "1"}
        with patch.dict(os.environ, env, clear=True), patch("asyncio.create_subprocess_exec", return_value=child) as start:
            async with run_bot("0.0.0.0", 9012):
                self.assertEqual(start.call_args.kwargs["env"]["TAXPEARLS_FEISHU_PIPE"], "1")
                await asyncio.to_thread(notify_pending)
                await asyncio.sleep(0)
            notify_pending()
            await asyncio.sleep(0)
            child.stdin.write.assert_called_once_with(b"pending\n")
            os.environ["TAXPEARLS_FEISHU_BRIDGE_URL"] = "https://remote.example"
            async with run_bot("0.0.0.0", 9012):
                self.assertNotIn("TAXPEARLS_FEISHU_PIPE", start.call_args.kwargs["env"])

    def test_explicit_bridge_takes_priority(self):
        env = {**CREDS, "TAXPEARLS_FEISHU_BRIDGE_URL": "https://internal.example"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(bot_environment("127.0.0.1", 8000), env)

    async def test_missing_node_keeps_web_running(self):
        with patch.dict(os.environ, CREDS, clear=True), patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError):
            with self.assertLogs("uvicorn.error", "WARNING") as logs:
                async with run_bot("127.0.0.1", 8000):
                    self.assertIn("Node.js", logs.output[0])

    async def test_stuck_child_is_reaped(self):
        child = Mock(returncode=None, wait=AsyncMock(side_effect=[TimeoutError, 0]))
        with patch.dict(os.environ, {**CREDS, "TAXPEARLS_FEISHU_AUTOSTART": "1"}, clear=True):
            with patch("asyncio.create_subprocess_exec", return_value=child):
                async with run_bot("127.0.0.1", 8000):
                    pass
        child.kill.assert_called_once()
        self.assertEqual(child.wait.await_count, 2)
