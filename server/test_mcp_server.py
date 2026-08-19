"""BDSM 夏令营 MCP Server 协议级测试。

通过官方 mcp 客户端 SDK 连接真实启动的 MCP Server 进程，验证：
- stdio 传输：initialize / list_tools / 完整工具调用流程；
- 状态持久化：写入的消息在服务重启后依然存在（SQLite 落盘）；
- 输入校验：非法参数返回工具错误而不是崩溃；
- streamable-http 传输：HTTP 端点可以连接并调用工具。

运行方式：
  .venv/Scripts/python -m unittest -v server/test_mcp_server.py
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from typing import Any

warnings.filterwarnings("ignore", category=UserWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)

ROOT = Path(__file__).resolve().parents[1]
MCP_SCRIPT = ROOT / "server" / "mcp_server.py"

EXPECTED_TOOLS = {
    "health",
    "get_catalog",
    "get_topic",
    "start_session",
    "list_sessions",
    "get_session",
    "get_history",
    "send_user_message",
    "add_ai_reply",
    "import_session",
    "update_suggestions",
    "delete_session",
}


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def run(coro) -> Any:
    return asyncio.run(coro)


class McpServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.temp.name) / "camp.db")
        self.env = {**os.environ, "CAMP_DB_PATH": self.db}

    def tearDown(self) -> None:
        self.temp.cleanup()

    def server_params(self):
        from mcp import StdioServerParameters

        return StdioServerParameters(
            command=sys.executable,
            args=[str(MCP_SCRIPT), "--transport", "stdio"],
            env=self.env,
            cwd=str(ROOT),
        )

    async def connect_stdio(self):
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client

        client = stdio_client(self.server_params())
        read, write = await client.__aenter__()
        session = ClientSession(read, write)
        await session.__aenter__()
        await session.initialize()
        return client, session

    @staticmethod
    async def close_stdio(client, session) -> None:
        from mcp import ClientSession

        await session.__aexit__(None, None, None)
        await client.__aexit__(None, None, None)

    @staticmethod
    async def call(session, name: str, args: dict):
        result = await session.call_tool(name, args)
        if result.isError:
            return result, None
        text = "".join(
            block.text or "" for block in result.content if hasattr(block, "text")
        )
        payload = json.loads(text) if text else {}
        return result, payload

    def test_stdio_integration_full_flow(self) -> None:
        async def scenario():
            client, session = await self.connect_stdio()
            try:
                tools = (await session.list_tools()).tools
                names = {tool.name for tool in tools}
                self.assertTrue(
                    EXPECTED_TOOLS.issubset(names),
                    f"missing tools: {EXPECTED_TOOLS - names}",
                )

                result, catalog = await self.call(session, "get_catalog", {})
                self.assertFalse(result.isError)
                self.assertIn("sections", catalog)
                counts = {
                    section["id"]: section["unique_count"]
                    for section in catalog["sections"]
                }
                self.assertEqual(counts, {"bdsm101": 25, "theory": 85, "disciplines": 268})

                result, health = await self.call(session, "health", {})
                self.assertFalse(result.isError)
                self.assertTrue(health["ok"])

                result, started = await self.call(session, "start_session", {
                    "topic": "Consent",
                    "mode": "study",
                    "ai_name": "Mist",
                    "audience_enabled": True,
                    "audience_style": "好奇",
                    "audience_activity": "经常评论",
                })
                self.assertFalse(result.isError)
                session_id = started["session_id"]
                self.assertEqual(started["topic"], "Consent")
                self.assertEqual(started["messages"], [])
                self.assertEqual(started["knowledge_card"]["cached"], False)
                self.assertIn("speech", started["available_input_types"])

                result, state = await self.call(session, "get_session", {
                    "session_id": session_id,
                })
                self.assertFalse(result.isError)
                self.assertEqual(state["session_id"], session_id)
                self.assertEqual(state["audience_enabled"], True)

                result, _ = await self.call(session, "send_user_message", {
                    "session_id": session_id,
                    "content": "我对这个主题很好奇，想听听你的理解。",
                    "input_type": "question",
                })
                self.assertFalse(result.isError)

                result, replied = await self.call(session, "add_ai_reply", {
                    "session_id": session_id,
                    "content": "当然。我们从最基本的信任与边界开始聊起。",
                    "audience": [
                        {"name": "眠猫", "action": "leans closer", "comment": "这节课比想象中更有意思"},
                    ],
                    "suggestions": ["告诉我你更好奇哪一部分", "先讲一个真实场景"],
                })
                self.assertFalse(result.isError)
                roles = [message["role"] for message in replied["messages"]]
                self.assertEqual(roles, ["user", "main_ai", "audience"])
                self.assertEqual(replied["messages"][1]["speaker"], "Mist")
                self.assertEqual(replied["messages"][2]["speaker"], "AI 观众·眠猫")
                self.assertEqual(replied["suggestions"], ["告诉我你更好奇哪一部分", "先讲一个真实场景"])

                result, history = await self.call(session, "get_history", {
                    "session_id": session_id,
                })
                self.assertFalse(result.isError)
                self.assertEqual(len(history["messages"]), 3)

                result, listed = await self.call(session, "list_sessions", {})
                self.assertFalse(result.isError)
                self.assertEqual(listed["sessions"][0]["session_id"], session_id)

                result, updated = await self.call(session, "update_suggestions", {
                    "session_id": session_id,
                    "suggestions": ["换个问题继续", "说说你的亲身感受"],
                })
                self.assertFalse(result.isError)
                self.assertEqual(updated["suggestions"], ["换个问题继续", "说说你的亲身感受"])

                result, deleted = await self.call(session, "delete_session", {
                    "session_id": session_id,
                })
                self.assertFalse(result.isError)
                self.assertTrue(deleted["deleted"])

                result, _ = await self.call(session, "get_session", {
                    "session_id": session_id,
                })
                self.assertTrue(result.isError, "删除后的会话读取应返回错误")

                # 非法 input_type 应返回工具错误
                result, _ = await self.call(session, "send_user_message", {
                    "session_id": session_id,
                    "content": "hi",
                    "input_type": "yell",
                })
                self.assertTrue(result.isError)
            finally:
                await self.close_stdio(client, session)

        run(scenario())

    def test_import_session_creates_session_with_history(self) -> None:
        """import_session 应把过去对话按序归档成新会话，且对默认访客可见。"""

        async def scenario():
            client, session = await self.connect_stdio()
            try:
                result, imported = await self.call(session, "import_session", {
                    "topic": "Safeword",
                    "mode": "study",
                    "ai_name": "Treasure",
                    "visitor_id": "mcp-local",
                    "messages": [
                        {"role": "user", "content": "我们定一个安全词，好吗？"},
                        {"role": "assistant", "content": "好，我们用「海盐」。"},
                        {"role": "user", "input_type": "question", "content": "它该怎么用？"},
                        {"role": "assistant", "content": "当它被说出时，我们停下，回到呼吸。"},
                    ],
                })
                self.assertFalse(result.isError)
                self.assertEqual(imported["topic"], "Safeword")
                roles = [m["role"] for m in imported["messages"]]
                self.assertEqual(roles, ["user", "main_ai", "user", "main_ai"])
                self.assertEqual(imported["messages"][0]["speaker"], "你")
                self.assertEqual(imported["messages"][1]["speaker"], "Treasure")
                self.assertEqual(imported["messages"][0]["input_type"], "speech")
                self.assertEqual(imported["messages"][2]["input_type"], "question")

                result, history = await self.call(session, "get_history", {
                    "session_id": imported["session_id"],
                })
                self.assertFalse(result.isError)
                self.assertEqual(len(history["messages"]), 4)

                result, listed = await self.call(session, "list_sessions", {"visitor_id": "mcp-local"})
                self.assertFalse(result.isError)
                self.assertEqual(listed["sessions"][0]["session_id"], imported["session_id"])
            finally:
                await self.close_stdio(client, session)

        run(scenario())

    def test_import_session_validates_input(self) -> None:
        """非法 role / 空消息 / 非法 input_type 应返回工具错误而不是崩溃。"""

        async def scenario():
            client, session = await self.connect_stdio()
            try:
                result, _ = await self.call(session, "import_session", {
                    "topic": "Consent",
                    "messages": [{"role": "system", "content": "hi"}],
                })
                self.assertTrue(result.isError)

                result, _ = await self.call(session, "import_session", {
                    "topic": "Consent",
                    "messages": [],
                })
                self.assertTrue(result.isError)

                result, _ = await self.call(session, "import_session", {
                    "topic": "Consent",
                    "messages": [{"role": "user", "content": "hi", "input_type": "bogus"}],
                })
                self.assertTrue(result.isError)
            finally:
                await self.close_stdio(client, session)

        run(scenario())

    def test_state_persists_across_server_restart(self) -> None:
        """写入的消息必须落盘到 SQLite，服务重启后仍然存在。"""

        async def write_once():
            client, session = await self.connect_stdio()
            try:
                _, started = await self.call(session, "start_session", {
                    "topic": "Safeword",
                    "mode": "experience",
                })
                await self.call(session, "send_user_message", {
                    "session_id": started["session_id"],
                    "content": "我们约定一个安全词吧。",
                })
                await self.call(session, "add_ai_reply", {
                    "session_id": started["session_id"],
                    "content": "好，我们用“星空”作为安全词，任何时候你说出它我们就停下。",
                })
                return started["session_id"]
            finally:
                await self.close_stdio(client, session)

        async def read_again():
            client, session = await self.connect_stdio()
            try:
                result, resumed = await self.call(session, "get_session", {
                    "session_id": session_id,
                })
                self.assertFalse(result.isError)
                self.assertEqual(len(resumed["messages"]), 2)
                self.assertEqual(resumed["messages"][1]["role"], "main_ai")
                self.assertIn("星空", resumed["messages"][1]["content"])
                return resumed
            finally:
                await self.close_stdio(client, session)

        # 用两个独立的 stdio 连接（两个独立 MCP Server 进程）证明跨重启持久化。
        session_id = run(write_once())
        resumed = run(read_again())
        self.assertIsNotNone(resumed)

    def test_streamable_http_transport(self) -> None:
        port = free_port()
        url = f"http://127.0.0.1:{port}/mcp"
        process = None

        async def scenario():
            nonlocal process
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                str(MCP_SCRIPT),
                "--transport",
                "streamable-http",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                env=self.env,
                cwd=str(ROOT),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            from mcp import ClientSession
            from mcp.client.streamable_http import streamable_http_client

            client = streamable_http_client(url)
            connected = False
            for _ in range(60):
                try:
                    read, write, _get_session_id = await client.__aenter__()
                    connected = True
                    break
                except OSError:
                    await asyncio.sleep(0.25)
            self.assertTrue(connected, "streamable-http 端点应能连接")
            session = ClientSession(read, write)
            await session.__aenter__()
            try:
                await session.initialize()
                tools = (await session.list_tools()).tools
                self.assertIn("start_session", {tool.name for tool in tools})
                result, catalog = await self.call(session, "get_catalog", {})
                self.assertFalse(result.isError)
                self.assertEqual(len(catalog["sections"]), 3)
            finally:
                await session.__aexit__(None, None, None)
                await client.__aexit__(None, None, None)

        try:
            run(scenario())
        finally:
            if process is not None and process.returncode is None:
                process.terminate()


if __name__ == "__main__":
    unittest.main()
