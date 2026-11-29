"""Agent 路由: 自然语言问数 + 运行时 LLM 配置读写。

鉴权/本机校验复用 web.api 里的依赖 (_chat_auth_required / _require_settings_local)。
"""

import logging

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from .. import api as _api
from ..schemas import AgentChatRequest, LLMSettingsRequest

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/api/agent/chat")
async def agent_chat(req: AgentChatRequest, _: None = Depends(_api._chat_auth_required)):
    """Agent 对话: 自然语言 -> 只读 SQL 查库 -> 中文作答 + 可选图表

    两阶段 Text2SQL 方法(生成 + 自纠错, 见 src/agent/pipeline.py); 问及持仓时自动注入模拟仓快照作为上下文。
    本机访问免鉴权; 非本机访问需 Authorization: Bearer WEB_CHAT_TOKEN。
    """
    if not _api.db_path.exists():
        return JSONResponse(content={"success": False, "message": "分析数据库不存在"})

    messages = req.messages or []
    if not messages or not messages[-1].get("content", "").strip():
        return JSONResponse(content={"success": False, "message": "问题不能为空"})

    try:
        from agent import pipeline as agent_pipeline
        from agent import portfolio as agent_portfolio
    except Exception as e:  # pragma: no cover
        logger.error("导入 agent 失败: %s", e)
        return JSONResponse(content={"success": False, "message": f"Agent 模块不可用: {e}"})

    question = (messages[-1].get("content") or "").strip()
    history = [{"role": m.get("role", "user"), "content": (m.get("content") or "")} for m in messages[:-1]]

    # 问及持仓/买卖时, 注入模拟仓快照帮助模型作答
    context = ""
    if any(k in question for k in ("持仓", "我的股票", "我买的", "减仓", "模拟", "止盈", "止损")):
        try:
            context = agent_portfolio.build_paper_context(_api.db_path)
        except Exception as e:
            logger.warning("加载持仓上下文失败: %s", e)

    result = agent_pipeline.run_question(_api.db_path, str(_api.PROJECT_ROOT), question, history, context)
    status = 200 if result.get("success") else 500
    return JSONResponse(content=result, status_code=status)


@router.get("/api/agent/settings", dependencies=[Depends(_api._require_settings_local)])
async def agent_settings():
    """读取当前 LLM 配置(供设置 Tab 展示)。api_key 脱敏返回。"""
    try:
        from agent import llm as agent_llm

        cfg = agent_llm.get_llm_config()
    except Exception as e:  # pragma: no cover
        return JSONResponse(content={"success": False, "message": f"读取配置失败: {e}"}, status_code=500)
    mask = cfg.get("api_key") or ""
    masked = (mask[:4] + "****" + mask[-4:]) if len(mask) > 8 else ("****" if mask else "")
    return JSONResponse(
        content={
            "success": True,
            "base_url": cfg.get("base_url", ""),
            "model": cfg.get("model", ""),
            "configured_api_key": bool(mask),
            "api_key_masked": masked,
        }
    )


@router.post("/api/agent/settings", dependencies=[Depends(_api._require_settings_local)])
async def agent_settings_save(req: LLMSettingsRequest):
    """保存运行时 LLM 配置覆盖。空字段表示该项沿用 .env 默认。"""
    try:
        from agent import llm as agent_llm

        base = agent_llm.get_llm_config()
        merged = {
            "base_url": (req.base_url or "").strip() or base["base_url"],
            "api_key": (req.api_key or "").strip() or base["api_key"],
            "model": (req.model or "").strip() or base["model"],
        }
        if not merged["api_key"]:
            return JSONResponse(content={"success": False, "message": "API Key 不能为空"})
        agent_llm.save_override(merged)
    except Exception as e:  # pragma: no cover
        return JSONResponse(content={"success": False, "message": f"保存失败: {e}"}, status_code=500)
    return JSONResponse(content={"success": True, "message": "已保存, 下次问答生效"})


@router.post("/api/agent/settings/reset", dependencies=[Depends(_api._require_settings_local)])
async def agent_settings_reset():
    """清除运行时覆盖, 恢复使用 .env 配置。"""
    try:
        from agent import llm as agent_llm

        agent_llm.clear_override()
    except Exception as e:  # pragma: no cover
        return JSONResponse(content={"success": False, "message": f"重置失败: {e}"}, status_code=500)
    return JSONResponse(content={"success": True, "message": "已恢复 .env 默认配置"})
