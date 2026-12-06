#!/usr/bin/env python3
"""licai 本地 MCP Server (stdio JSON-RPC 2.0).

把 licai 已有的持仓账本、行情、基本面、穿透敞口、复盘与记忆等投研工具
以标准 MCP (Model Context Protocol) 暴露给本机的 Antigravity (agy)、Codex、
Gemini CLI 等客户端，全部只用 Python 标准库 + 仓库既有虚拟环境，不依赖外部 MCP 包，
也不启动任何后台定时任务或数据库备份。

常用环境变量:
  LICAI_DB_PATH             指定 SQLite 数据库路径 (默认仓库根目录 portfolio.db)
  LICAI_MCP_REDACT_AMOUNTS  设为 1 时递归脱敏持仓金额/股数/成本/盈亏金额，仅保留比例与涨跌幅
  LICAI_MCP_ALLOW_WRITE     设为 1 时才暴露写操作工具 (remember / save_trade_plan)，默认严格只读
  LICAI_MCP_MAX_CHARS       单次工具返回 JSON 文本最大字符数 (默认 120000)
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import json
import logging
import os
import sys
import warnings
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 清掉环境里的系统代理，避免 akshare / requests 走代理被国内行情源拒绝（与 run.py 保持一致）
for _k in (
    "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
    "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy",
):
    os.environ.pop(_k, None)

warnings.filterwarnings("ignore", message=".*OpenSSL.*", module="urllib3")
logging.basicConfig(
    level=getattr(logging, os.environ.get("LICAI_MCP_LOG_LEVEL", "WARNING").upper(), logging.WARNING),
    format="%(asctime)s %(levelname)s [licai-mcp] %(message)s",
    stream=sys.stderr,
    force=True,
)
logger = logging.getLogger("licai.mcp")

SERVER_NAME = "licai"
SERVER_VERSION = "1.0.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

# 依赖网页版内部会话循环或 Anthropic 服务端能力的工具，不适合对外暴露
_EXCLUDED_TOOLS = frozenset({
    "web_search",
    "dispatch_tasks",
    "get_tasks",
    "schedule_task",
    "cancel_scheduled",
})
# 会写回用户数据库的工具，默认关闭，只有 LICAI_MCP_ALLOW_WRITE=1 才开启
_WRITE_TOOLS = frozenset({"remember", "save_trade_plan"})

# 金额脱敏规则：保留占比/涨跌幅/比率/单价类指标，遮蔽绝对资金规模与持股数量
_KEEP_KEY_FRAGMENTS = (
    "pct", "ratio", "rate", "weight", "占比", "比例", "涨跌", "胜率", "换手",
    "pe", "pb", "roe", "roa", "eps", "bps", "price", "nav", "现价", "均价", "净值",
    "days", "天数", "date", "日期", "time", "时刻", "code", "代码", "name", "名称",
    "count", "笔数", "家数", "次数", "rank", "排名", "score", "评分",
)
_REDACT_KEY_FRAGMENTS = (
    "shares", "股数", "份额", "数量",
    "market_value", "total_value", "total_assets", "总资产", "总市值", "市值",
    "cost_value", "total_cost", "成本额", "投入", "本金", "principal", "balance", "余额", "现金",
    "today_pnl", "realized_pnl", "unrealized_pnl", "floating_pnl", "total_pnl", "pnl",
    "盈亏额", "浮动盈亏", "已实现盈亏", "当日盈亏", "总盈亏", "收益额", "毛利", "净利额",
    "amount", "金额", "成交额", "买入额", "卖出额", "净额", "fee", "佣金", "费用", "手续费", "分红额",
)


def _env_truthy(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _should_redact_key(key: str) -> bool:
    low = key.lower()
    if "%" in key or any(r in low for r in ("pct", "ratio", "rate", "weight", "占比", "比例")):
        return False
    if any(k in low for k in _KEEP_KEY_FRAGMENTS):
        if not any(r in low for r in _REDACT_KEY_FRAGMENTS):
            return False
    return any(r in low for r in _REDACT_KEY_FRAGMENTS)


def redact_amounts(obj: Any) -> Any:
    """递归脱敏持仓与资金绝对金额字段，保留占比、涨跌幅和结构信息。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and _should_redact_key(str(k)):
                out[k] = "[REDACTED]"
            else:
                out[k] = redact_amounts(v)
        return out
    if isinstance(obj, list):
        return [redact_amounts(item) for item in obj]
    return obj


def _normalize_input_schema(schema: dict | None) -> dict:
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    out = dict(schema)
    out.setdefault("type", "object")
    out.setdefault("properties", {})
    return out


def _to_mcp_tool(tool: dict) -> dict:
    return {
        "name": tool["name"],
        "description": tool.get("description", ""),
        "inputSchema": _normalize_input_schema(tool.get("input_schema") or tool.get("inputSchema")),
    }


_EXTRA_TOOLS = [
    {
        "name": "get_user_memory",
        "description": (
            "读取用户已生效的个人画像记忆与个股档案索引（只读）。"
            "在首次分析用户的持仓或偏好时调用，可了解其长期约束、资产口径与已有个股档案列表。"
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_deep_dive_pack",
        "description": (
            "一键并发拉取某只股票的完整共享事实包（Fact Pack）与四层多视角检查框架，"
            "包含实时行情、近60日量价与结构、公司画像与主营构成、基本面与估值、同行对照、客观红线、"
            "所属概念与筹码解禁。用于完整替代网页版的「四层交叉多视角对抗深挖」流程。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "标准股票代码（A股6位 / HK.00700 / US.AAPL）"},
            },
            "required": ["code"],
        },
    },
    {
        "name": "get_briefing_pack",
        "description": (
            "拉取当前全部在持个股与场内 ETF 的隔夜新闻、公告、近5日量价与基本面健康度输入数据包（只读），"
            "用于在 Antigravity / Codex 中直接生成每日持仓早盘简报，替代网页版早报 LLM。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "codes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选，仅拉指定持仓代码；留空拉全部在持个股与场内 ETF",
                },
            },
        },
    },
    {
        "name": "get_eod_market_review",
        "description": (
            "拉取每日收盘大盘全景客观复盘数据包（情绪广度、涨跌停、炸板率、今日主线板块、领涨吸金样本与机构净买卖）。"
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
]


def _server_instructions() -> str:
    today = _dt.date.today()
    wk = "一二三四五六日"[today.weekday()]
    monday = (today - _dt.timedelta(days=today.weekday())).isoformat()
    mode = "只读模式（不修改本地账本）" if not _env_truthy("LICAI_MCP_ALLOW_WRITE") else "读写模式"
    return (
        f"你是连接到用户本地 licai 投研账本与行情工具集的 MCP 服务（{mode}）。\n"
        f"今天是 {today.isoformat()} 周{wk}（本周一 {monday}，本月 1 日 {today.replace(day=1).isoformat()}）。\n"
        "使用原则：\n"
        "1. 仅做客观事实与数据梳理，不直接替用户下达买卖操作指令。\n"
        "2. 涉及持仓、当日盈亏、总盈亏、穿透敞口或复盘时，务必调用对应工具取实测数据，严禁凭记忆编造数字。\n"
        "3. 关键乘除、涨跌幅与市值换算可调用 calc 工具核验；查中文股名时先调用 resolve_stock 获取标准代码（A 股 6 位代码、港股 HK.00700、美股 US.AAPL）。\n"
        "4. 首次会话可调用 get_user_memory 获取用户画像和已有个股档案索引，涉及已建档个股时用 get_stock_notes 读取。"
    )


_PROMPTS = [
    {
        "name": "daily_portfolio_check",
        "description": "全面体检当前持仓、当日盈亏、穿透敞口与盯盘员发现",
        "arguments": [],
    },
    {
        "name": "morning_briefing",
        "description": "基于真实持仓的隔夜新闻、公告与量价数据生成今日早盘简报（替代网页早报）",
        "arguments": [],
    },
    {
        "name": "deep_dive_multi_lens",
        "description": "按四层视角（生意护城河 / 盈利质量与估值位置 / 行业格局 / 红线与筹码）做多视角对抗深挖并挑出冲突与证伪条件",
        "arguments": [
            {"name": "query", "description": "股票名称或代码（支持 A 股 / HK. / US.）", "required": True},
        ],
    },
    {
        "name": "stock_deep_dive",
        "description": "对单只股票做行情、量价趋势、公告、基本面、筹码与持仓逻辑的客观深挖",
        "arguments": [
            {"name": "query", "description": "股票名称或代码（支持 A 股 / HK. / US.）", "required": True},
        ],
    },
    {
        "name": "period_trade_review",
        "description": "基于真实成交记录做按月或按年的客观交易复盘",
        "arguments": [
            {"name": "period", "description": "复盘期间，如 2026-11 或 2026，留空表示最近一期", "required": False},
        ],
    },
]


def _render_prompt(name: str, arguments: dict | None) -> dict:
    args = arguments or {}
    if name == "daily_portfolio_check":
        text = (
            "请调用 licai MCP 工具依次查询 get_user_memory、get_holdings、get_today_pnl、"
            "get_asset_allocation、get_exposure 和 get_watch_findings，"
            "若 get_watch_findings 中有重要异动或公告，再按需补查 get_announcements / get_news / get_trend 深挖原因。"
            "按「全账户概况 → 今日主要盈亏贡献 → 同源风险与敞口集中度 → 盯盘异动深挖」四部分给出客观体检报告，"
            "所有数字必须来自工具返回值，不给买卖指令。"
        )
    elif name == "morning_briefing":
        text = (
            "请调用 licai MCP 的 get_briefing_pack（以及 get_market_sentiment / get_global_indices），"
            "为每只持仓给出客观消息面倾向（偏暖 / 中性 / 偏冷 / 警惕，不是操作指令）、2-4 条带日期与数字的事实要点以及单列风险提示；"
            "最后汇总今日隔夜外盘与需要盯紧的事件清单。"
        )
    elif name == "deep_dive_multi_lens":
        q = str(args.get("query") or "").strip() or "目标股票"
        text = (
            f"请对「{q}」执行与 licai 网页版一致的四层多视角对抗深挖："
            "先调用 resolve_stock 获取标准代码，再调用 get_deep_dive_pack 一次性取齐共享事实包与四层检查清单"
            "（不要在四层分析里用记忆补造事实包外的数字，取数失败的项明确写入缺口）。"
            "请严格分四层（①生意与护城河 ②盈利质量与估值位置 ③行业格局与同行 ④红线与筹码）各自给出果断结论、支撑事实和失效条件；"
            "最后单列「交叉综合」，只做三件事：挑出四层之间的实质冲突、区分可验证事实与未经验证的假设、给每条假设标明可观测证伪条件。"
            "硬护栏：不给买卖建议、仓位、目标价或打分。"
        )
    elif name == "stock_deep_dive":
        q = str(args.get("query") or "").strip() or "目标股票"
        text = (
            f"请对「{q}」做客观投研梳理：先调用 resolve_stock 获取标准代码，再按需调用 "
            "get_stock_notes、get_quote、get_trend、get_announcements、get_news、get_fundamentals、"
            "get_company_profile、get_shareholders 和 get_thesis。"
            "按「近期走势与量价结构 → 消息/公告催化 → 基本面与估值 → 筹码与风险红线 → 与我持仓/既有逻辑的对照」输出客观结论。"
        )
    elif name == "period_trade_review":
        period = str(args.get("period") or "").strip()
        hint = f"期间 {period}" if period else "最近有交易记录的期间"
        text = (
            f"请调用 get_period_review（{hint}）与 get_trades，梳理交易频次、换手率、费用占比、"
            "按持有天数分档的胜率与已实现盈亏，以及买点之后 5/20 日表现，给出纯客观复盘。"
        )
    else:
        raise KeyError(f"Unknown prompt: {name}")
    return {
        "description": next((p["description"] for p in _PROMPTS if p["name"] == name), ""),
        "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
    }


class LicaiMcpServer:
    """Stateful stdio MCP server wrapping licai's existing stock_agent tools."""

    def __init__(
        self,
        *,
        db_path: str | None = None,
        redact: bool | None = None,
        allow_write: bool | None = None,
        max_chars: int | None = None,
    ):
        self.db_path = db_path or os.environ.get("LICAI_DB_PATH") or ""
        self.redact = _env_truthy("LICAI_MCP_REDACT_AMOUNTS") if redact is None else redact
        self.allow_write = _env_truthy("LICAI_MCP_ALLOW_WRITE") if allow_write is None else allow_write
        self.max_chars = max_chars or int(os.environ.get("LICAI_MCP_MAX_CHARS", "120000"))
        self._ready = False
        self._init_lock: asyncio.Lock | None = None

    async def ensure_ready(self) -> None:
        """只读加载本地数据源配置；绝不修改已有数据库，也不启动后台循环。"""
        if self._ready:
            return
        if self._init_lock is None:
            self._init_lock = asyncio.Lock()
        async with self._init_lock:
            if self._ready:
                return
            os.chdir(ROOT)
            from config import config as app_config
            import database

            if self.db_path:
                app_config.db_path = self.db_path

            db_file = Path(app_config.db_path)
            if not db_file.is_absolute():
                db_file = ROOT / db_file
            if not db_file.exists():
                # 仅在数据库完全不存在时初始化空库；已有真实库不主动触发写入或迁移
                await database.init_db()

            await self._apply_readonly_config(app_config, database)
            self._ready = True

    async def _apply_readonly_config(self, app_config, database) -> None:
        """从 app_config 只读加载代理/TDX/扩展数据源/知识星球配置，绝不写回 DB。"""
        async def _safe_cfg(key: str) -> str:
            try:
                return (await database.get_config(key)) or ""
            except Exception:
                return ""

        try:
            from services import proxy_config
            stored_proxy = await _safe_cfg("network_proxy")
            if stored_proxy:
                await asyncio.to_thread(proxy_config.resolve_and_apply, stored_proxy)
        except Exception as e:
            logger.debug("proxy config skipped: %s", e)

        try:
            from services import tdx_client
            tdx_url = (
                os.environ.get("TDX_BASE_URL")
                or await _safe_cfg("tdx_base_url")
                or getattr(app_config, "tdx_base_url", "")
                or ""
            )
            tdx_client.configure(tdx_url)
        except Exception as e:
            logger.debug("tdx config skipped: %s", e)

        try:
            from services.providers import get_provider
            if not os.environ.get("MARKET_PROVIDER") and not await _safe_cfg("market_provider"):
                mp = getattr(app_config, "market_provider", "") or ""
                if mp:
                    os.environ["MARKET_PROVIDER"] = mp
            await get_provider()
        except Exception as e:
            logger.debug("provider config skipped: %s", e)

        try:
            from services import zsxq_client
            raw_groups = await _safe_cfg("zsxq_groups")
            try:
                groups = json.loads(raw_groups) if raw_groups else []
            except (ValueError, TypeError):
                groups = []
            url = os.environ.get("ZSXQ_MCP_URL") or await _safe_cfg("zsxq_mcp_url")
            zsxq_client.configure(url, groups if isinstance(groups, list) else [])
        except Exception as e:
            logger.debug("zsxq config skipped: %s", e)

    async def list_tools(self) -> list[dict]:
        await self.ensure_ready()
        from services import stock_agent as sa

        tools = list(sa._TOOLS)
        try:
            from services import zsxq_client
            if not zsxq_client.is_enabled():
                tools = [t for t in tools if t.get("name") not in sa._ZSXQ_TOOLS]
        except Exception:
            tools = [t for t in tools if t.get("name") not in sa._ZSXQ_TOOLS]

        try:
            from services.providers import gateway
            caps = await gateway.capabilities()
        except Exception:
            caps = frozenset()
        tools = [t for t in tools if sa._PROVIDER_TOOLS.get(t.get("name")) in (None, *caps)]

        blocked = set(_EXCLUDED_TOOLS)
        if not self.allow_write:
            blocked.update(_WRITE_TOOLS)

        mcp_tools = []
        for t in tools:
            name = t.get("name")
            if not name or name in blocked or t.get("type") == "web_search_20250305":
                continue
            if name not in sa._EXECUTORS:
                continue
            mcp_tools.append(_to_mcp_tool(t))

        for extra in _EXTRA_TOOLS:
            mcp_tools.append(_to_mcp_tool(extra))
        return mcp_tools

    async def _exec_user_memory(self) -> dict:
        from services import stock_notes, user_memory

        profile_items = user_memory.active_sync()
        note_index = stock_notes.index_sync()
        return {
            "user_memories": profile_items,
            "stock_notes_index": note_index,
        }

    async def _exec_deep_dive_pack(self, code: str) -> dict:
        from services import multi_lens
        from services.market_data import normalize_stock_code

        norm = normalize_stock_code(code)
        if not norm:
            return {"error": "缺股票代码 code"}
        pack_text, missing = await multi_lens._fact_pack(norm)
        return {
            "code": norm,
            "lenses": [{"key": l["key"], "name": l["name"], "checklist": l["checklist"]} for l in multi_lens._LENSES],
            "missing": missing,
            "fact_pack": pack_text,
            "synthesis_rules": "分四层独立按 checklist 写出结论+支撑事实+失效条件，再交叉挑冲突、分开事实与假设并标证伪条件；不给买卖/仓位/目标价/评分。",
        }

    async def _exec_briefing_pack(self, filter_codes: list[str] | None = None) -> dict:
        from database import get_all_holdings, list_external_actions, list_external_assets
        from services.external_assets import _is_onchain_etf, fund_theme_word
        from services.external_ledger import compute_external_state
        from services.market_data import get_realtime_quotes, is_a_share, normalize_stock_code, split_stock_code
        from services.morning_briefing import _briefing_inputs

        allow = {normalize_stock_code(c) for c in (filter_codes or []) if str(c).strip()}
        targets: list[dict] = []
        for h in await get_all_holdings():
            code = h["stock_code"]
            if not ((is_a_share(code) or split_stock_code(code)[0] in ("HK", "US")) and (h.get("shares") or 0) > 0):
                continue
            if allow and normalize_stock_code(code) not in allow:
                continue
            targets.append({
                "kind": "stock",
                "code": code,
                "name": h.get("stock_name") or code,
                "shares": int(h.get("shares") or 0),
                "cost_price": float(h.get("cost_price") or 0),
                "theme": "",
            })
        for x in await list_external_assets():
            code = str(x.get("code") or "")
            if x.get("asset_type") != "FUND" or not _is_onchain_etf(code):
                continue
            if allow and normalize_stock_code(code) not in allow:
                continue
            st = compute_external_state(await list_external_actions(x["id"]), "FUND")
            sh = float(st.get("shares") or 0)
            if sh <= 0:
                continue
            targets.append({
                "kind": "etf",
                "code": code,
                "name": x.get("name") or code,
                "shares": sh,
                "cost_price": (float(st.get("diluted_cost") or 0) / sh) if sh else 0.0,
                "theme": fund_theme_word(x.get("name") or ""),
            })
        if not targets:
            return {"date": _dt.date.today().isoformat(), "items": []}

        quotes = await get_realtime_quotes([t["code"] for t in targets])
        sem = asyncio.Semaphore(4)

        async def _one(t: dict) -> dict:
            async with sem:
                q = quotes.get(t["code"]) or {}
                cur = float(q.get("price") or t["cost_price"] or 0)
                inp = await _briefing_inputs(
                    stock_code=t["code"],
                    stock_name=t["name"],
                    current_price=cur,
                    cost_price=t["cost_price"],
                    shares=t["shares"],
                    sector_hint=t["theme"],
                )
                return {
                    "code": t["code"],
                    "name": t["name"],
                    "kind": t["kind"],
                    "price": cur,
                    "cost_price": t["cost_price"],
                    "shares": t["shares"],
                    "pnl_pct": round(float(inp.get("pnl_pct") or 0), 2),
                    "sector": inp.get("sector") or "",
                    "kline_stats": inp.get("kline_stats") or {},
                    "health": inp.get("health") or {},
                    "brief_context": inp.get("user_prompt") or "",
                }

        items = await asyncio.gather(*[_one(t) for t in targets], return_exceptions=True)
        clean = []
        for t, item in zip(targets, items):
            if isinstance(item, Exception):
                clean.append({"code": t["code"], "name": t["name"], "error": str(item)})
            else:
                clean.append(item)
        return {"date": _dt.date.today().isoformat(), "count": len(clean), "items": clean}

    async def _exec_eod_market_review(self) -> dict:
        from services.eod_market_review import build_market_review
        return await build_market_review()

    def _format_tool_output(self, out: Any) -> tuple[list[dict], bool]:
        """把工具返回值转成标准 MCP content 块列表，支持多模态 K 线/分时 PNG 图片。"""
        is_error = isinstance(out, dict) and bool(out.get("error")) and len(out) <= 2
        chart_b64 = None
        chart_media = "image/png"

        payload = out
        if isinstance(out, dict) and out.get("_chart_png_b64"):
            payload = dict(out)
            chart_b64 = payload.pop("_chart_png_b64")
            chart_media = payload.pop("_chart_media", "image/png") or "image/png"

        if self.redact:
            payload = redact_amounts(payload)

        text = json.dumps(payload, ensure_ascii=False, default=str) if not isinstance(payload, str) else payload
        if len(text) > self.max_chars:
            text = (
                text[: self.max_chars]
                + f"\n... [truncated: original length {len(text)} chars, limit {self.max_chars}]"
            )

        blocks: list[dict] = [{"type": "text", "text": text}]
        if chart_b64:
            blocks.append({"type": "image", "data": chart_b64, "mimeType": chart_media})
        return blocks, is_error

    async def call_tool(self, name: str, arguments: dict | None) -> dict:
        await self.ensure_ready()
        args = arguments if isinstance(arguments, dict) else {}

        if name in _EXCLUDED_TOOLS:
            return {
                "content": [{"type": "text", "text": json.dumps({"error": f"工具 {name} 未在本地 MCP 中开放"}, ensure_ascii=False)}],
                "isError": True,
            }
        if name in _WRITE_TOOLS and not self.allow_write:
            return {
                "content": [{"type": "text", "text": json.dumps(
                    {"error": f"工具 {name} 属于写操作，当前为只读模式（设置 LICAI_MCP_ALLOW_WRITE=1 可开启）"},
                    ensure_ascii=False,
                )}],
                "isError": True,
            }

        if name == "get_user_memory":
            try:
                out = await self._exec_user_memory()
            except Exception as e:
                out = {"error": str(e)}
            blocks, is_error = self._format_tool_output(out)
            return {"content": blocks, "isError": is_error}

        if name == "get_deep_dive_pack":
            try:
                out = await self._exec_deep_dive_pack(str(args.get("code") or ""))
            except Exception as e:
                out = {"error": str(e)}
            blocks, is_error = self._format_tool_output(out)
            return {"content": blocks, "isError": is_error}

        if name == "get_briefing_pack":
            try:
                raw_codes = args.get("codes")
                codes = raw_codes if isinstance(raw_codes, list) else None
                out = await self._exec_briefing_pack(codes)
            except Exception as e:
                out = {"error": str(e)}
            blocks, is_error = self._format_tool_output(out)
            return {"content": blocks, "isError": is_error}

        if name == "get_eod_market_review":
            try:
                out = await self._exec_eod_market_review()
            except Exception as e:
                out = {"error": str(e)}
            blocks, is_error = self._format_tool_output(out)
            return {"content": blocks, "isError": is_error}

        from services import stock_agent as sa

        fn = sa._EXECUTORS.get(name)
        if not fn:
            return {
                "content": [{"type": "text", "text": json.dumps({"error": f"未知工具: {name}"}, ensure_ascii=False)}],
                "isError": True,
            }
        try:
            # 直接调 _EXECUTORS 而不是 _run_tool，避免 tool_gaps.record 静默往 portfolio.db 写记录
            out = await fn(args)
        except Exception as e:
            logger.exception("tool %s failed", name)
            out = {"error": str(e)}
        blocks, is_error = self._format_tool_output(out)
        return {"content": blocks, "isError": is_error}

    async def handle_request(self, req: dict) -> dict | None:
        mid = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        # 通知类消息没有 id，按 JSON-RPC 2.0 规范不回包
        if method in ("notifications/initialized", "notifications/cancelled"):
            return None

        try:
            if method == "initialize":
                req_ver = params.get("protocolVersion")
                proto = req_ver if req_ver in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
                result = {
                    "protocolVersion": proto,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "prompts": {"listChanged": False},
                    },
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": _server_instructions(),
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": await self.list_tools()}
            elif method == "tools/call":
                tool_name = str(params.get("name") or "")
                result = await self.call_tool(tool_name, params.get("arguments"))
            elif method == "prompts/list":
                result = {"prompts": _PROMPTS}
            elif method == "prompts/get":
                result = _render_prompt(str(params.get("name") or ""), params.get("arguments"))
            elif method == "resources/list":
                result = {"resources": []}
            elif method == "resources/templates/list":
                result = {"resourceTemplates": []}
            else:
                if mid is None:
                    return None
                return {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
        except KeyError as e:
            if mid is None:
                return None
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32602, "message": str(e)},
            }
        except Exception as e:
            logger.exception("request %s failed", method)
            if mid is None:
                return None
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32603, "message": str(e)},
            }

        if mid is None:
            return None
        return {"jsonrpc": "2.0", "id": mid, "result": result}


def _read_message(stream) -> tuple[dict | None, str]:
    """读取一条 JSON-RPC 消息，同时兼容 NDJSON（MCP 标准）与 Content-Length 帧。"""
    while True:
        line = stream.readline()
        if not line:
            return None, "ndjson"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith("content-length:"):
            length = int(stripped.split(":", 1)[1].strip())
            while True:
                hdr = stream.readline()
                if not hdr or hdr in ("\r\n", "\n"):
                    break
            body = stream.read(length)
            if not body:
                return None, "lsp"
            return json.loads(body), "lsp"
        return json.loads(stripped), "ndjson"


def _write_message(stream, msg: dict, framing: str = "ndjson") -> None:
    raw = json.dumps(msg, ensure_ascii=False)
    if framing == "lsp":
        encoded = raw.encode("utf-8")
        stream.write(f"Content-Length: {len(encoded)}\r\n\r\n{raw}")
    else:
        stream.write(raw + "\n")
    stream.flush()


async def serve_stdio(
    server: LicaiMcpServer | None = None,
    proto_in=None,
    proto_out=None,
) -> None:
    # 保护 stdio 协议通道：服务层里的 print(...) 全部导向 stderr，
    # 只通过保留下来的 proto_out 写合法 JSON-RPC 消息。
    real_out = proto_out or sys.stdout
    real_in = proto_in or sys.stdin
    orig_stdout = sys.stdout
    if proto_out is None:
        sys.stdout = sys.stderr
    srv = server or LicaiMcpServer()
    loop = asyncio.get_running_loop()
    try:
        while True:
            try:
                req, framing = await loop.run_in_executor(None, _read_message, real_in)
            except json.JSONDecodeError as e:
                logger.warning("invalid JSON input ignored: %s", e)
                continue
            if req is None:
                break
            resp = await srv.handle_request(req)
            if resp is not None:
                _write_message(real_out, resp, framing=framing)
    finally:
        if proto_out is None:
            sys.stdout = orig_stdout


def main() -> None:
    try:
        asyncio.run(serve_stdio())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
