# -*- coding: utf-8 -*-
"""
飞书机器人 Webhook API
接收飞书事件回调，解析消息，分发任务
"""

import asyncio
import json
from typing import Optional
from fastapi import APIRouter, Request, Response
from loguru import logger

from backend.services.feishu_client import get_feishu_client
from backend.services.feishu_intent_parser import get_feishu_intent_parser
from backend.services.feishu_task_handler import get_feishu_task_handler

router = APIRouter(prefix="/api/feishu", tags=["飞书机器人"])

log = logger.bind(module="飞书Webhook")

# ==================== 消息去重缓存 ====================

_processed_events: set = set()
_MAX_CACHE_SIZE = 1000


def _is_duplicate(event_id: str) -> bool:
    """检查事件是否已处理（简易内存去重）"""
    if event_id in _processed_events:
        return True
    _processed_events.add(event_id)
    # 防止内存泄漏
    if len(_processed_events) > _MAX_CACHE_SIZE:
        # 清理前半部分
        to_remove = list(_processed_events)[: _MAX_CACHE_SIZE // 2]
        for eid in to_remove:
            _processed_events.discard(eid)
    return False


# ==================== Webhook 入口 ====================


@router.post("/webhook")
async def feishu_webhook(request: Request):
    """
    飞书事件回调入口

    处理流程：
    1. 解析请求体
    2. 处理 URL 验证（首次配置时）
    3. 验证签名
    4. 提取消息内容
    5. AI 意图解析
    6. 异步执行任务
    7. 立即返回 200
    """
    feishu_client = get_feishu_client()

    # 1. 读取请求体
    try:
        body = await request.body()
        body_str = body.decode("utf-8")
        data = json.loads(body_str)
    except Exception as e:
        log.error(f"解析请求体失败: {e}")
        return Response(status_code=400)

    # 2. 处理 URL 验证挑战（首次配置飞书事件订阅时触发）
    if data.get("type") == "url_verification":
        challenge = data.get("challenge", "")
        token = data.get("token", "")
        log.info(f"收到 URL 验证请求, challenge: {challenge}")

        if feishu_client.verify_token(token):
            return {"challenge": challenge}
        else:
            log.warning("URL 验证 token 不匹配")
            return Response(status_code=403)

    # 3. 验证签名（如果有配置 Encrypt Key）
    timestamp = request.headers.get("X-Lark-Signature-Timestamp", "")
    nonce = request.headers.get("X-Lark-Signature-Nonce", "")
    signature = request.headers.get("X-Lark-Signature", "")

    if not feishu_client.verify_signature(timestamp, nonce, body_str, signature):
        log.warning("飞书 Webhook 签名验证失败")
        return Response(status_code=403)

    # 4. 解析事件数据
    header = data.get("header", {})
    event_id = header.get("event_id", "")
    event_type = header.get("event_type", "")

    log.info(f"📨 收到飞书事件: type={event_type}, event_id={event_id}")

    # 事件去重
    if _is_duplicate(event_id):
        log.debug(f"事件已处理，跳过: {event_id}")
        return {"code": 0}

    # 5. 处理消息事件
    if event_type == "im.message.receive_v1":
        event_data = data.get("event", {})
        message = event_data.get("message", {})
        sender = event_data.get("sender", {})

        # 提取关键信息
        chat_id = message.get("chat_id", "")
        msg_type = message.get("message_type", "")
        msg_content = message.get("content", "{}")
        user_id = sender.get("sender_id", {}).get("open_id", "")

        # 过滤机器人自身消息
        sender_type = sender.get("sender_type", "")
        if sender_type == "app":
            log.debug("忽略机器人自身消息")
            return {"code": 0}

        # 解析消息文本
        message_text = _extract_message_text(msg_type, msg_content)
        if not message_text:
            log.debug(f"无法提取文本内容, msg_type={msg_type}")
            return {"code": 0}

        log.info(f"💬 飞书消息: chat_id={chat_id}, user={user_id}, text={message_text[:100]}")

        # 6. 立即返回 200（飞书要求 3 秒内响应）
        # 然后异步处理意图解析和任务执行
        asyncio.create_task(
            _process_message_async(message_text, chat_id, user_id)
        )

    # 返回成功
    return {"code": 0}


# ==================== 辅助函数 ====================


def _extract_message_text(msg_type: str, content: str) -> Optional[str]:
    """
    从消息内容中提取纯文本

    支持的消息类型：
    - text: 纯文本
    - post: 富文本（取第一个段落的文本）
    """
    try:
        content_data = json.loads(content) if isinstance(content, str) else content
    except json.JSONDecodeError:
        return None

    if msg_type == "text":
        # {"text": "消息内容"}
        return content_data.get("text", "").strip()

    elif msg_type == "post":
        # {"title": "", "content": [[{"tag": "text", "text": "xxx"}, {"tag": "at", "user_id": "xxx"}]]}
        paragraphs = content_data.get("content", [])
        texts = []
        for paragraph in paragraphs:
            for element in paragraph:
                if element.get("tag") == "text":
                    texts.append(element.get("text", ""))
                elif element.get("tag") == "at":
                    # 忽略 @ 消息标签，只保留文本
                    pass
        return "".join(texts).strip()

    # 其他消息类型暂不支持
    return None


async def _process_message_async(message_text: str, chat_id: str, user_id: str):
    """
    异步处理消息：意图解析 → 任务执行

    所有耗时操作都在这里执行，确保 Webhook 端点能在 3 秒内返回。
    """
    try:
        # 1. 先回复用户"已收到"
        feishu_client = get_feishu_client()
        # 不立即回复，等意图解析后一起回复（通常 AI 解析只需 1-2 秒）

        # 2. 构建上下文（可选：注入已有客户列表帮助 AI 理解）
        context = await _build_context()

        # 3. AI 意图解析
        intent_parser = get_feishu_intent_parser()
        command = await intent_parser.parse(message_text, context)

        log.info(f"🎯 意图解析结果: action={command.action}, params={command.params}")

        # 4. 先发送 AI 的回复文字
        if command.reply:
            await feishu_client.send_text_message(chat_id, command.reply)

        # 5. 如果不是 unknown，分发任务执行
        if command.action != "unknown":
            task_handler = get_feishu_task_handler()
            await task_handler.dispatch(command, chat_id, user_id)

    except Exception as e:
        log.exception(f"异步处理飞书消息异常: {e}")


async def _build_context() -> dict:
    """
    构建意图解析的附加上下文

    注入已有客户/项目列表，帮助 AI 理解公司名匹配
    """
    from backend.database import SessionLocal
    from backend.database.models import Client

    context = {}

    try:
        db = SessionLocal()
        clients = (
            db.query(Client)
            .filter(Client.status == 1)
            .order_by(Client.created_at.desc())
            .limit(10)
            .all()
        )
        if clients:
            context["clients"] = [
                {"name": c.name, "company_name": c.company_name}
                for c in clients
            ]
        db.close()
    except Exception as e:
        log.warning(f"构建上下文失败: {e}")

    return context
