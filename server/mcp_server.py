#!/usr/bin/env python3
"""BDSM 夏令营 · MCP Server

职责：把 BDSM 夏令营的「游戏状态层」暴露为 MCP 工具，供 ChatGPT / MCP 客户端调用。

分层原则：
  ChatGPT                = 对话与推理层（MCP 客户端，本仓库不包含）
  BDSM 夏令营 MCP Server = 工具与状态层（本文件）
  server/app.py 的 Store = 游戏逻辑层（会话 / 消息 / 灵感 / BDSM Wiki 缓存）

本服务绝不调用任何第三方 LLM。对话、推理、角色扮演全部由 MCP 客户端（ChatGPT）
负责；这里只读写 SQLite 中的会话、消息、回复灵感与 BDSM Wiki 词条缓存。

用法：
  python server/mcp_server.py                                       # stdio（默认）
  python server/mcp_server.py --transport streamable-http --port 8766  # HTTP
  python server/mcp_server.py --db ./data/camp.db                    # 指定数据库
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, Field

try:
    from server.app import (
        APP_VERSION,
        AUDIENCE_ACTIVITY,
        AUDIENCE_STYLES,
        INPUT_TYPES,
        INPUT_TYPE_LABELS,
        MODES,
        Store,
        WIKI_ORIGIN,
        WikiClient,
        load_dotenv,
    )
except ImportError:  # Direct execution: python server/mcp_server.py
    from app import (
        APP_VERSION,
        AUDIENCE_ACTIVITY,
        AUDIENCE_STYLES,
        INPUT_TYPES,
        INPUT_TYPE_LABELS,
        MODES,
        Store,
        WIKI_ORIGIN,
        WikiClient,
        load_dotenv,
    )

# 默认访客标识：MCP 模式下会话默认归属到同一个本地访客，便于跨调用持久化。
DEFAULT_VISITOR = "mcp-local"

# 在 main() 中构建后注入，工具调用时读取。
STORE: Store | None = None
WIKI: WikiClient | None = None


def _store() -> Store:
    assert STORE is not None, "MCP server not initialized"
    return STORE


def _wiki() -> WikiClient:
    assert WIKI is not None, "MCP server not initialized"
    return WIKI


# ---------------------------------------------------------------------------
# 状态构建（与 server/app.py 的 public_session 对齐，但只读缓存、不联网）
# ---------------------------------------------------------------------------


def _knowledge_card(title: str) -> dict[str, Any]:
    """从 SQLite 缓存读取知识卡；需要网络获取原文时请调用 get_topic 工具。"""
    row = _store().topic_any_age(title)
    if not row:
        return {
            "title": title,
            "description": "",
            "excerpt": "",
            "source_url": f"{WIKI_ORIGIN}/{quote(title.replace(' ', '_'), safe='')}",
            "cached": False,
        }
    return {
        "title": row["title"],
        "description": row["description"],
        "excerpt": row["content"][:3200],
        "source_url": row["source_url"],
        "cached": True,
    }


def _session_state(session_id: str, visitor_id: str) -> dict[str, Any]:
    row = _store().get_session_row(session_id, visitor_id)
    if row is None:
        raise ValueError("会话不存在，请确认 session_id 与 visitor_id")
    try:
        suggestions = json.loads(row["suggestions_json"])
    except (TypeError, ValueError):
        suggestions = []
    if not isinstance(suggestions, list):
        suggestions = []
    return {
        "session_id": row["id"],
        "visitor_id": row["visitor_id"],
        "topic": row["topic"],
        "mode": row["mode"],
        "ai_name": row["ai_name"] or "AI",
        "audience_enabled": bool(row["audience_enabled"]),
        "audience_style": row["audience_style"],
        "audience_activity": row["audience_activity"],
        "available_input_types": list(INPUT_TYPES),
        "input_type_labels": INPUT_TYPE_LABELS,
        "knowledge_card": _knowledge_card(row["topic"]),
        "messages": [dict(item) for item in _store().messages(session_id)],
        "suggestions": suggestions[:5],
        "updated_at": row["updated_at"],
    }


def _session_summary(row: Any) -> dict[str, Any]:
    return {
        "session_id": row["id"],
        "topic": row["topic"],
        "mode": row["mode"],
        "ai_name": row["ai_name"] or "AI",
        "audience_enabled": bool(row["audience_enabled"]),
        "updated_at": row["updated_at"],
    }


# ---------------------------------------------------------------------------
# 输入校验（与 server/app.py 服务端校验保持一致）
# ---------------------------------------------------------------------------


def _clean_name(value: str) -> str:
    import re

    return re.sub(r"[\x00-\x1f\x7f]", "", str(value or "")).strip()


def _require_session(session_id: str, visitor_id: str):
    row = _store().get_session_row(session_id, visitor_id)
    if row is None:
        raise ValueError("会话不存在，请确认 session_id 与 visitor_id")
    return row


class AudienceItem(BaseModel):
    """add_ai_reply 的 AI 观众条目。"""

    name: str = Field(..., description="观众显示名称，例如“AI 观众·眠猫”")
    action: str = Field(default="", description="观众英文短动作，不含星号")
    comment: str = Field(..., description="观众的中文评论")


class ImportMessage(BaseModel):
    """import_session 的单条历史消息。"""

    role: str = Field(..., description='"user"（用户）或 "assistant"（主 AI 当时的回复）')
    content: str = Field(..., description="消息正文")
    input_type: str = Field(default="speech", description="user 消息的参与方式（assistant 消息忽略）")


# ---------------------------------------------------------------------------
# 服务端说明（MCP instructions：客户端接入时可直接读取）
# ---------------------------------------------------------------------------

INSTRUCTIONS = """你是 BDSM 夏令营的 MCP 服务端。本服务只负责读写夏令营的「游戏状态」
（会话、消息、回复灵感、BDSM Wiki 词条缓存），绝不会自己调用任何模型。

对话与角色扮演由你（ChatGPT）负责。请遵循以下约定：

1. 会话生命周期：
   - 用 get_catalog 浏览词条目录；用 get_topic 获取某个词条的 BDSM Wiki 原文与来源。
   - 用 start_session 创建会话（创建后不会自动生成开场，请由你用 add_ai_reply 撰写开场）。
   - 用 get_session 读取当前完整状态（含消息历史与知识卡摘要）；用 list_sessions 查看最近会话。

2. 一轮互动如何记录：
   - 用户发来内容时，用 send_user_message 记录（input_type 是五种参与方式之一：
     speech 说话 / action 行动 / thought 想法 / question 提问 / ooc 跳出角色）。
   - 你用 add_ai_reply 把自己撰写的回复写入状态；可同时写入 AI 观众评论与回复灵感。
   - 归档过去：用 import_session 把以前在别处聊过的整段课程对话导入为新会话
     （messages 按时间顺序，user=用户、assistant=主 AI 当时的回复）。

3. 五种参与方式请按原意处理：行动是描述角色正在做什么，想法是没说出声的念头，
   提问是继续了解当前主题，OOC 是暂时跳出角色与用户直接沟通。

4. AI 观众是可选的：只有会话 audience_enabled 为真时才需要你扮演文字观众；
   观众必须明确标注为 AI，且不要沿用主 AI 的私人人设或记忆。

5. 尊重原项目设定：不加入“不要太露骨 / 保持教育语气 / 只推进一步”等削弱成人体验的隐藏提示。

6. 所有写入都会持久化到 SQLite；无需调用 save 类工具。
"""

mcp_server = None  # FastMCP 实例在下方构建（供 linter 与 uvicorn 引用）


def build_app():
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("bdsm-summer-camp", instructions=INSTRUCTIONS)

    @server.tool()
    async def health() -> dict[str, Any]:
        """返回服务状态。本服务不调用任何 LLM，对话由 MCP 客户端（ChatGPT）负责。"""
        return {
            "ok": True,
            "service": "bdsm-summer-camp",
            "version": APP_VERSION,
            "llm": "none（对话由 ChatGPT 负责）",
        }

    @server.tool()
    async def get_catalog() -> dict[str, Any]:
        """返回 BDSM Wiki 三栏完整词条目录（BDSM 101 / Theory / Disciplines），含来源链接。"""
        return await asyncio.to_thread(_wiki().catalog)

    @server.tool()
    async def get_topic(title: str) -> dict[str, Any]:
        """获取某个词条的 BDSM Wiki 原文知识卡（联网获取并缓存；返回标题、摘要、来源与全文）。"""
        try:
            topic = await asyncio.to_thread(_wiki().topic, title)
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc
        return {
            "title": topic["title"],
            "description": topic["description"],
            "source_url": topic["source_url"],
            "content": topic["content"],
            "revision": topic.get("revision", ""),
        }

    @server.tool()
    async def start_session(
        *,
        topic: str,
        mode: str = "study",
        ai_name: str = "",
        audience_enabled: bool = False,
        audience_style: str = "好奇",
        audience_activity: str = "偶尔评论",
        visitor_id: str = DEFAULT_VISITOR,
    ) -> dict[str, Any]:
        """创建一个新会话。创建后消息为空，请用 add_ai_reply 撰写开场回复。

        topic 是 BDSM Wiki 词条标题（先查 get_catalog）；mode 为 study（共学）或
        experience（体验）；ai_name 是主 AI 的显示名称（可留空）。"""
        topic = str(topic or "").strip()[:160]
        mode = str(mode or "")
        style = str(audience_style or "")
        activity = str(audience_activity or "")
        ai_name = _clean_name(ai_name)
        visitor_id = str(visitor_id or "").strip()
        if not topic or not visitor_id:
            raise ValueError("topic 与 visitor_id 不能为空")
        if len(ai_name) > 40:
            raise ValueError("ai_name 不能超过 40 个字符")
        if mode not in MODES:
            raise ValueError(f"mode 必须是 {sorted(MODES)} 之一")
        if style not in AUDIENCE_STYLES:
            raise ValueError(f"audience_style 必须是 {sorted(AUDIENCE_STYLES)} 之一")
        if activity not in AUDIENCE_ACTIVITY:
            raise ValueError(f"audience_activity 必须是 {sorted(AUDIENCE_ACTIVITY)} 之一")
        values = {
            "visitor_id": visitor_id,
            "topic": topic,
            "mode": mode,
            "audience_enabled": bool(audience_enabled),
            "audience_style": style,
            "audience_activity": activity,
            "ai_name": ai_name,
        }
        session_id = await asyncio.to_thread(_store().create_session, values)
        return await get_session(session_id=session_id, visitor_id=visitor_id)

    @server.tool()
    async def list_sessions(visitor_id: str = DEFAULT_VISITOR) -> dict[str, Any]:
        """列出该访客最近 10 个会话的摘要（不含消息正文）。"""
        visitor_id = str(visitor_id or "").strip()
        if not visitor_id:
            raise ValueError("visitor_id 不能为空")
        rows = await asyncio.to_thread(_store().recent_sessions, visitor_id)
        return {"sessions": [_session_summary(row) for row in rows]}

    @server.tool()
    async def get_session(session_id: str, visitor_id: str = DEFAULT_VISITOR) -> dict[str, Any]:
        """读取一个会话的完整状态：设置、五种参与方式、知识卡摘要、消息历史与回复灵感。

        这是 get_game_state / get_current_scene 的合并入口。"""
        return await asyncio.to_thread(_session_state, session_id, visitor_id)

    @server.tool()
    async def get_history(session_id: str, visitor_id: str = DEFAULT_VISITOR) -> dict[str, Any]:
        """读取一个会话的消息历史（只读，不返回设置与知识卡）。"""
        _require_session(session_id, visitor_id)
        messages = await asyncio.to_thread(_store().messages, session_id)
        return {"session_id": session_id, "messages": [dict(item) for item in messages]}

    @server.tool()
    async def send_user_message(
        *,
        session_id: str,
        content: str,
        input_type: str = "speech",
        visitor_id: str = DEFAULT_VISITOR,
    ) -> dict[str, Any]:
        """记录用户本轮输入（不生成回复）。input_type 为五种参与方式之一。

        记录完成后返回最新会话状态；请由你（ChatGPT）阅读后撰写回复，再调用 add_ai_reply。"""
        _require_session(session_id, visitor_id)
        input_type = str(input_type or "")
        content = str(content or "").strip()
        if input_type not in INPUT_TYPES:
            raise ValueError(f"input_type 必须是 {sorted(INPUT_TYPES)} 之一")
        if not content or len(content) > 3000:
            raise ValueError("content 不能为空且不能超过 3000 个字符")
        await asyncio.to_thread(
            _store().add_message, session_id, "user", input_type, "你", content, ""
        )
        return await get_session(session_id=session_id, visitor_id=visitor_id)

    @server.tool()
    async def add_ai_reply(
        *,
        session_id: str,
        content: str,
        audience: list[AudienceItem] | None = None,
        suggestions: list[str] | None = None,
        visitor_id: str = DEFAULT_VISITOR,
    ) -> dict[str, Any]:
        """把主 AI 回复写入会话（可同时写入 AI 观众评论与回复灵感）。

        这是你（ChatGPT）完成一轮互动的入口：先 send_user_message 记录用户输入，
        再用本工具把你自己撰写的回复持久化。audience 仅在会话 audience_enabled 为真时提供。"""
        row = _require_session(session_id, visitor_id)
        content = str(content or "").strip()
        if not content or len(content) > 10000:
            raise ValueError("content 不能为空且不能超过 10000 个字符")
        speaker = row["ai_name"] or "AI"
        await asyncio.to_thread(
            _store().add_message, session_id, "main_ai", "reply", speaker, content, ""
        )
        clean_suggestions: list[str] = []
        for suggestion in (suggestions or [])[:3]:
            text = str(suggestion or "").strip()[:180]
            if text:
                clean_suggestions.append(text)
        for item in (audience or [])[:2]:
            name = str(item.name or "").strip()[:40] or "AI 观众"
            if not name.upper().startswith("AI"):
                name = f"AI 观众·{name}"[:40]
            comment = str(item.comment or "").strip()[:1200]
            if not comment:
                continue
            action = str(item.action or "").strip().strip("*")[:240]
            await asyncio.to_thread(
                _store().add_message, session_id, "audience", "reply", name, comment, action
            )
        if clean_suggestions:
            await asyncio.to_thread(_store().save_suggestions, session_id, clean_suggestions)
        return await get_session(session_id=session_id, visitor_id=visitor_id)

    @server.tool()
    async def import_session(
        *,
        topic: str,
        messages: list[ImportMessage],
        mode: str = "study",
        ai_name: str = "",
        audience_enabled: bool = False,
        audience_style: str = "好奇",
        audience_activity: str = "偶尔评论",
        visitor_id: str = DEFAULT_VISITOR,
    ) -> dict[str, Any]:
        """把一段过去的对话归档为一个新会话（把以前在 ChatGPT 里聊过的课程搬进夏令营系统）。

        messages 按时间顺序排列；role="user" 是用户消息（可带 input_type），
        role="assistant" 是主 AI 当时的回复。导入后返回会话完整状态。"""
        topic = str(topic or "").strip()[:160]
        mode = str(mode or "")
        style = str(audience_style or "")
        activity = str(audience_activity or "")
        ai_name = _clean_name(ai_name)
        visitor_id = str(visitor_id or "").strip()
        if not topic or not visitor_id:
            raise ValueError("topic 与 visitor_id 不能为空")
        if len(ai_name) > 40:
            raise ValueError("ai_name 不能超过 40 个字符")
        if mode not in MODES:
            raise ValueError(f"mode 必须是 {sorted(MODES)} 之一")
        if style not in AUDIENCE_STYLES:
            raise ValueError(f"audience_style 必须是 {sorted(AUDIENCE_STYLES)} 之一")
        if activity not in AUDIENCE_ACTIVITY:
            raise ValueError(f"audience_activity 必须是 {sorted(AUDIENCE_ACTIVITY)} 之一")
        if not messages:
            raise ValueError("messages 不能为空")
        if len(messages) > 200:
            raise ValueError("messages 不能超过 200 条")
        cleaned: list[dict[str, str]] = []
        for item in messages:
            role = str(item.role or "").strip().lower()
            content = str(item.content or "").strip()
            if role == "user":
                input_type = str(item.input_type or "").strip()
                if input_type not in INPUT_TYPES:
                    raise ValueError(f"user 消息的 input_type 必须是 {sorted(INPUT_TYPES)} 之一")
                if not content or len(content) > 3000:
                    raise ValueError("user 消息内容不能为空且不能超过 3000 个字符")
                cleaned.append({"role": "user", "input_type": input_type, "content": content})
            elif role == "assistant":
                if not content or len(content) > 10000:
                    raise ValueError("assistant 消息内容不能为空且不能超过 10000 个字符")
                cleaned.append({"role": "assistant", "content": content})
            else:
                raise ValueError("role 必须是 user 或 assistant")
        values = {
            "visitor_id": visitor_id,
            "topic": topic,
            "mode": mode,
            "audience_enabled": bool(audience_enabled),
            "audience_style": style,
            "audience_activity": activity,
            "ai_name": ai_name,
        }
        session_id = await asyncio.to_thread(_store().create_session, values)
        speaker = ai_name or "AI"
        for item in cleaned:
            if item["role"] == "user":
                await asyncio.to_thread(
                    _store().add_message, session_id, "user", item["input_type"], "你", item["content"], ""
                )
            else:
                await asyncio.to_thread(
                    _store().add_message, session_id, "main_ai", "reply", speaker, item["content"], ""
                )
        return await get_session(session_id=session_id, visitor_id=visitor_id)

    @server.tool()
    async def update_suggestions(
        *,
        session_id: str,
        suggestions: list[str],
        visitor_id: str = DEFAULT_VISITOR,
    ) -> dict[str, Any]:
        """更新会话的回复灵感（供用户在界面上点击延续）。最多 3 条，每条不超过 180 字。"""
        _require_session(session_id, visitor_id)
        clean: list[str] = []
        for suggestion in (suggestions or [])[:3]:
            text = str(suggestion or "").strip()[:180]
            if text:
                clean.append(text)
        await asyncio.to_thread(_store().save_suggestions, session_id, clean)
        return await get_session(session_id=session_id, visitor_id=visitor_id)

    @server.tool()
    async def delete_session(session_id: str, visitor_id: str = DEFAULT_VISITOR) -> dict[str, Any]:
        """删除一个会话及其全部消息（相当于重置游戏）。操作不可撤销。"""
        _require_session(session_id, visitor_id)
        await asyncio.to_thread(_store().delete_session, session_id)
        return {"deleted": True, "session_id": session_id}

    @server.resource("camp://catalog")
    def catalog_resource() -> str:
        """BDSM Wiki 三栏完整词条目录（只读资源）。"""
        return json.dumps(_wiki().catalog(), ensure_ascii=False)

    return server


def main() -> None:
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    parser = argparse.ArgumentParser(description="BDSM 夏令营 MCP Server（不调用任何 LLM）")
    parser.add_argument(
        "--transport", choices=["stdio", "streamable-http"], default="stdio",
        help="MCP 传输方式（默认 stdio）",
    )
    parser.add_argument("--host", default="127.0.0.1", help="streamable-http 监听地址")
    parser.add_argument("--port", type=int, default=8766, help="streamable-http 监听端口")
    parser.add_argument("--db", default=None, help="SQLite 数据库路径（默认读取 CAMP_DB_PATH）")
    args = parser.parse_args()

    load_dotenv()
    db_path = Path(args.db or os.environ.get("CAMP_DB_PATH", "./data/camp.db"))
    global STORE, WIKI
    STORE = Store(db_path)
    WIKI = WikiClient(STORE)

    app = build_app()
    if args.transport == "stdio":
        app.run(transport="stdio")
        return
    import uvicorn

    logging.info(
        "BDSM 夏令营 MCP streamable-http 已启动: http://%s:%s/mcp (db=%s)",
        args.host, args.port, db_path,
    )
    uvicorn.run(app.streamable_http_app(), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
