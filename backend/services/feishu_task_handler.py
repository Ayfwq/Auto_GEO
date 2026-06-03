# -*- coding: utf-8 -*-
"""
飞书任务编排器
将解析后的意图指令桥接到现有业务服务（文章生成、发布、查询状态）
并在关键节点通过飞书推送进度通知
"""

import asyncio
import json
from typing import Optional, Dict, Any, List
from datetime import datetime

from loguru import logger
from sqlalchemy.orm import Session

from backend.database import SessionLocal
from backend.database.models import (
    Project,
    Keyword,
    GeoArticle,
    Account,
    AutoPublishTask,
    AutoPublishRecord,
    Client,
)
from backend.services.feishu_client import get_feishu_client
from backend.services.feishu_intent_parser import FeishuCommand
from backend.services.geo_article_service import GeoArticleService
from backend.services.n8n_service import get_n8n_service
from backend.config import PLATFORMS

log = logger.bind(module="飞书任务编排")


class FeishuTaskHandler:
    """
    飞书任务编排器

    根据 FeishuCommand.action 将任务分发到对应的处理方法，
    每个处理方法复用现有服务并在关键节点推送飞书通知。
    """

    def __init__(self):
        self._feishu = get_feishu_client()

    async def dispatch(self, command: FeishuCommand, chat_id: str, user_id: str):
        """
        根据指令类型分发任务

        Args:
            command: 解析后的指令
            chat_id: 飞书群聊 ID
            user_id: 飞书用户 open_id
        """
        action = command.action
        params = command.params

        log.info(f"📤 飞书任务分发: action={action}, chat_id={chat_id}")

        try:
            if action == "generate_and_publish":
                await self._handle_generate_and_publish(params, chat_id)
            elif action == "generate":
                await self._handle_generate(params, chat_id)
            elif action == "publish":
                await self._handle_publish(params, chat_id)
            elif action == "query_status":
                await self._handle_query_status(params, chat_id)
            else:
                await self._feishu.send_text_message(
                    chat_id,
                    "抱歉，暂时不支持这个操作 🤔\n\n目前支持：\n• 生成文章\n• 发布文章\n• 查询任务进度",
                )
        except Exception as e:
            log.exception(f"飞书任务执行异常: {e}")
            await self._feishu.send_progress_card(
                chat_id,
                title="❌ 任务执行出错",
                status="失败",
                detail=f"错误信息: {str(e)[:200]}\n\n请联系管理员处理。",
            )

    # ==================== 生成 + 发布（核心流程） ====================

    async def _handle_generate_and_publish(self, params: Dict[str, Any], chat_id: str):
        """
        生成并发布文章的完整流程

        流程：
        1. 查找匹配的项目
        2. 获取/准备关键词
        3. 逐个生成文章
        4. 创建批量发布任务
        5. 推送完成通知
        """
        company_name = params.get("company_name", "")
        keywords = params.get("keywords", [])
        quantity = params.get("quantity", 1)
        target_platforms = params.get("platforms", [])
        publish_strategy = params.get("publish_strategy", "immediate")

        # 获取平台中文名
        platform_names = [
            PLATFORMS.get(p, {}).get("name", p) for p in target_platforms
        ]
        platform_text = "、".join(platform_names) if platform_names else "自动选择"

        # 1. 通知开始
        await self._feishu.send_progress_card(
            chat_id,
            title=f"📝 收到！正在为【{company_name or '默认'}】处理文章任务",
            status="处理中",
            detail=f"📋 计划生成 **{quantity}** 篇文章\n🎯 目标平台: {platform_text}\n⏳ 预计需要几分钟，请耐心等待...",
        )

        db = SessionLocal()
        try:
            # 2. 查找项目
            project = self._find_project(db, company_name)
            if not project and company_name:
                await self._feishu.send_text_message(
                    chat_id,
                    f"⚠️ 未在系统中找到公司【{company_name}】对应的项目，将使用默认配置生成文章。",
                )

            company_name_resolved = company_name or (project.company_name if project else "默认")

            # 3. 准备关键词
            keyword_objects = self._resolve_keywords(db, project, keywords, quantity)

            if not keyword_objects:
                await self._feishu.send_progress_card(
                    chat_id,
                    title="❌ 无法准备关键词",
                    status="失败",
                    detail="未找到可用的关键词，请先在管理后台添加项目和关键词。",
                )
                return

            keyword_names = [kw.keyword for kw in keyword_objects]
            await self._feishu.send_text_message(
                chat_id,
                f"🔑 已准备 {len(keyword_names)} 个关键词: {', '.join(keyword_names[:5])}{'...' if len(keyword_names) > 5 else ''}",
            )

            # 4. 逐个生成文章
            service = GeoArticleService(db)
            article_ids = []
            total = len(keyword_objects)

            for i, kw_obj in enumerate(keyword_objects):
                # 通知进度
                await self._feishu.send_text_message(
                    chat_id,
                    f"⏳ 第 {i + 1}/{total} 篇文章正在生成中（关键词: {kw_obj.keyword}）...",
                )

                try:
                    result = await service.generate(
                        keyword_id=kw_obj.id,
                        company_name=company_name_resolved,
                        target_platforms=target_platforms if target_platforms else None,
                        publish_strategy=publish_strategy,
                    )

                    if result.get("success"):
                        article_id = result.get("article_id")
                        article_ids.append(article_id)

                        # 查询文章标题
                        article = db.query(GeoArticle).filter(GeoArticle.id == article_id).first()
                        title = article.title if article else "生成中"
                        score = article.ai_score if article else None
                        score_text = f"（AI评分: {score}分）" if score else ""

                        await self._feishu.send_text_message(
                            chat_id,
                            f"✅ 第 {i + 1} 篇生成完成{score_text}: 《{title[:30]}{'...' if len(title) > 30 else ''}》",
                        )
                    else:
                        await self._feishu.send_text_message(
                            chat_id,
                            f"❌ 第 {i + 1} 篇生成失败: {result.get('message', '未知错误')}",
                        )
                except Exception as e:
                    log.error(f"文章生成异常 (keyword_id={kw_obj.id}): {e}")
                    await self._feishu.send_text_message(
                        chat_id,
                        f"❌ 第 {i + 1} 篇生成异常: {str(e)[:100]}",
                    )

            # 5. 处理发布
            if not article_ids:
                await self._feishu.send_progress_card(
                    chat_id,
                    title="❌ 文章生成全部失败",
                    status="失败",
                    detail="所有文章均生成失败，请检查后台日志。",
                )
                return

            # 如果是 immediate 策略且有目标平台，创建自动发布任务
            if publish_strategy == "immediate" and target_platforms:
                await self._feishu.send_text_message(
                    chat_id,
                    f"📊 {len(article_ids)} 篇文章生成完成，开始发布到 {platform_text}...",
                )
                await self._create_and_execute_publish_task(
                    db, article_ids, target_platforms, chat_id,
                )
            elif publish_strategy == "immediate" and not target_platforms:
                # 没有指定平台，文章已设为 generating/completed，通知用户到后台配置
                await self._feishu.send_result_card(
                    chat_id,
                    title="✅ 文章生成完成",
                    success=True,
                    summary=f"共成功生成 **{len(article_ids)}** 篇文章，已保存为草稿。\n\n请到管理后台配置发布平台和账号。",
                )
            else:
                await self._feishu.send_result_card(
                    chat_id,
                    title="✅ 文章生成完成",
                    success=True,
                    summary=f"共成功生成 **{len(article_ids)}** 篇文章，状态为草稿。",
                )

        except Exception as e:
            log.exception(f"生成+发布流程异常: {e}")
            await self._feishu.send_progress_card(
                chat_id,
                title="❌ 任务执行异常",
                status="失败",
                detail=f"错误: {str(e)[:200]}",
            )
        finally:
            db.close()

    # ==================== 仅生成 ====================

    async def _handle_generate(self, params: Dict[str, Any], chat_id: str):
        """仅生成文章（不自动发布）"""
        # 与 generate_and_publish 相同，但策略为 draft
        params["publish_strategy"] = "draft"
        await self._handle_generate_and_publish(params, chat_id)

    # ==================== 仅发布 ====================

    async def _handle_publish(self, params: Dict[str, Any], chat_id: str):
        """
        发布已有文章

        查找最近完成的未发布文章并执行发布
        """
        target_platforms = params.get("platforms", [])
        platform_names = [
            PLATFORMS.get(p, {}).get("name", p) for p in target_platforms
        ]
        platform_text = "、".join(platform_names) if platform_names else "所有可用平台"

        await self._feishu.send_progress_card(
            chat_id,
            title="📤 正在准备发布文章",
            status="处理中",
            detail=f"目标平台: {platform_text}",
        )

        db = SessionLocal()
        try:
            # 查找最近完成的待发布文章
            query = db.query(GeoArticle).filter(
                GeoArticle.publish_status.in_(["completed", "failed"])
            ).order_by(GeoArticle.created_at.desc()).limit(10)

            articles = query.all()

            if not articles:
                await self._feishu.send_text_message(
                    chat_id,
                    "⚠️ 没有找到可发布的文章。请先生成文章。",
                )
                return

            article_ids = [a.id for a in articles]

            if target_platforms:
                await self._create_and_execute_publish_task(
                    db, article_ids, target_platforms, chat_id,
                )
            else:
                # 未指定平台，提示用户
                available = []
                for pid, pconf in PLATFORMS.items():
                    # 检查该平台是否有已授权账号
                    account = db.query(Account).filter(
                        Account.platform == pid, Account.status == 1
                    ).first()
                    if account:
                        available.append(pconf["name"])

                await self._feishu.send_text_message(
                    chat_id,
                    f"请指定发布平台。当前可用平台: {', '.join(available[:10])}\n\n"
                    "例如: 帮我把文章发到知乎和搜狐",
                )

        finally:
            db.close()

    # ==================== 查询状态 ====================

    async def _handle_query_status(self, params: Dict[str, Any], chat_id: str):
        """查询最近的任务状态"""
        db = SessionLocal()
        try:
            # 查询最近的文章
            recent_articles = (
                db.query(GeoArticle)
                .order_by(GeoArticle.created_at.desc())
                .limit(5)
                .all()
            )

            # 查询最近的自动发布任务
            recent_tasks = (
                db.query(AutoPublishTask)
                .order_by(AutoPublishTask.created_at.desc())
                .limit(3)
                .all()
            )

            if not recent_articles and not recent_tasks:
                await self._feishu.send_text_message(chat_id, "📭 暂无任务记录。")
                return

            # 构建状态卡片
            status_map = {
                "generating": "🔄 生成中",
                "completed": "✅ 已生成",
                "scheduled": "📅 已排期",
                "publishing": "🚀 发布中",
                "published": "🎉 已发布",
                "failed": "❌ 失败",
                "draft": "📝 草稿",
            }

            lines = ["## 📋 最近文章状态\n"]
            for article in recent_articles:
                status_text = status_map.get(article.publish_status, article.publish_status)
                title = article.title[:25] + ("..." if len(article.title) > 25 else "")
                lines.append(f"- {status_text} 《{title}》")

            if recent_tasks:
                lines.append("\n## 📦 最近发布任务\n")
                task_status_map = {
                    "pending": "⏳ 待执行",
                    "running": "🔄 执行中",
                    "completed": "✅ 已完成",
                    "failed": "❌ 失败",
                    "cancelled": "🚫 已取消",
                }
                for task in recent_tasks:
                    ts = task_status_map.get(task.status, task.status)
                    lines.append(
                        f"- {ts} {task.name} "
                        f"({task.completed_count}/{task.total_count})"
                    )

            await self._feishu.send_card_message(
                chat_id,
                {
                    "header": {
                        "title": {"tag": "plain_text", "content": "📊 任务状态总览"},
                        "template": "blue",
                    },
                    "elements": [
                        {"tag": "markdown", "content": "\n".join(lines)},
                    ],
                },
            )

        finally:
            db.close()

    # ==================== 内部辅助方法 ====================

    def _find_project(self, db: Session, company_name: str) -> Optional[Project]:
        """
        根据公司名查找匹配的项目

        模糊匹配：公司名包含关系
        """
        if not company_name:
            # 返回第一个活跃项目
            return db.query(Project).filter(Project.status == 1).first()

        # 精确匹配
        project = (
            db.query(Project)
            .filter(Project.company_name == company_name, Project.status == 1)
            .first()
        )
        if project:
            return project

        # 模糊匹配
        project = (
            db.query(Project)
            .filter(Project.company_name.contains(company_name), Project.status == 1)
            .first()
        )
        if project:
            return project

        # 通过客户名匹配
        client = (
            db.query(Client)
            .filter(
                (Client.name.contains(company_name) | Client.company_name.contains(company_name)),
                Client.status == 1,
            )
            .first()
        )
        if client:
            project = (
                db.query(Project)
                .filter(Project.client_id == client.id, Project.status == 1)
                .first()
            )
            if project:
                return project

        return None

    def _resolve_keywords(
        self,
        db: Session,
        project: Optional[Project],
        user_keywords: List[str],
        quantity: int,
    ) -> List[Keyword]:
        """
        准备关键词列表

        优先级：
        1. 用户指定的关键词
        2. 项目下已有的关键词（按需取前 N 个）
        3. 任意项目下可用的关键词
        """
        # 如果用户指定了关键词
        if user_keywords:
            keyword_objects = []
            for kw_text in user_keywords:
                kw = (
                    db.query(Keyword)
                    .filter(Keyword.keyword == kw_text)
                    .first()
                )
                if kw:
                    keyword_objects.append(kw)
                else:
                    # 创建临时关键词（需要关联项目）
                    project_id = project.id if project else None
                    if not project_id:
                        # 取第一个活跃项目
                        any_project = db.query(Project).filter(Project.status == 1).first()
                        project_id = any_project.id if any_project else None

                    if project_id:
                        new_kw = Keyword(
                            project_id=project_id,
                            keyword=kw_text,
                            status="active",
                        )
                        db.add(new_kw)
                        db.commit()
                        db.refresh(new_kw)
                        keyword_objects.append(new_kw)

            return keyword_objects[:quantity]

        # 从项目下获取
        if project:
            keywords = (
                db.query(Keyword)
                .filter(Keyword.project_id == project.id, Keyword.status == "active")
                .order_by(Keyword.created_at.desc())
                .limit(quantity)
                .all()
            )
            if keywords:
                return keywords

        # 兜底：任意项目的关键词
        keywords = (
            db.query(Keyword)
            .filter(Keyword.status == "active")
            .order_by(Keyword.created_at.desc())
            .limit(quantity)
            .all()
        )
        return keywords

    async def _create_and_execute_publish_task(
        self,
        db: Session,
        article_ids: List[int],
        target_platforms: List[str],
        chat_id: str,
    ):
        """
        创建并执行自动发布任务

        复用 AutoPublishTask 和 AutoPublishRecord 的创建逻辑
        """
        # 查找目标平台的已授权账号
        account_ids = []
        for platform in target_platforms:
            accounts = (
                db.query(Account)
                .filter(Account.platform == platform, Account.status == 1)
                .all()
            )
            for acc in accounts:
                if acc.id not in account_ids:
                    account_ids.append(acc.id)

        if not account_ids:
            await self._feishu.send_progress_card(
                chat_id,
                title="⚠️ 未找到已授权账号",
                status="失败",
                detail="请先在管理后台授权对应平台的账号。",
            )
            return

        # 创建发布任务
        total_count = len(article_ids) * len(account_ids)
        task = AutoPublishTask(
            name=f"飞书任务-{datetime.now().strftime('%m%d%H%M')}",
            description="由飞书机器人触发",
            article_ids=article_ids,
            account_ids=account_ids,
            exec_type="immediate",
            total_count=total_count,
            completed_count=0,
            failed_count=0,
            status="pending",
        )
        db.add(task)
        db.commit()
        db.refresh(task)

        # 创建子任务记录
        for article_id in article_ids:
            for account_id in account_ids:
                record = AutoPublishRecord(
                    task_id=task.id,
                    article_id=article_id,
                    account_id=account_id,
                    status="pending",
                )
                db.add(record)
        db.commit()

        # 异步执行发布任务
        from backend.api.auto_publish import execute_auto_publish_task
        asyncio.create_task(execute_auto_publish_task(task.id, db))

        await self._feishu.send_text_message(
            chat_id,
            f"🚀 发布任务已启动！\n📝 文章数: {len(article_ids)}\n👤 账号数: {len(account_ids)}\n📊 总发布数: {total_count}",
        )


# ==================== 单例 ====================

_instance: Optional[FeishuTaskHandler] = None


def get_feishu_task_handler() -> FeishuTaskHandler:
    global _instance
    if _instance is None:
        _instance = FeishuTaskHandler()
    return _instance
