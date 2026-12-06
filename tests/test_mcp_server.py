"""Tests for local stdio MCP server and agy/codex setup helper."""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import mcp_server
from scripts import setup_mcp


def test_redact_amounts_hides_money_keeps_ratios():
    sample = {
        "total_assets": 250000.0,
        "today_pnl": -1200.5,
        "today_pnl_pct": -0.48,
        "holdings": [
            {
                "code": "600519",
                "name": "贵州茅台",
                "shares": 100,
                "cost_price": 1500.0,
                "price": 1550.0,
                "market_value": 155000.0,
                "weight_pct": 62.0,
                "浮动盈亏": 5000.0,
                "浮动盈亏%": 3.33,
            }
        ],
    }
    out = mcp_server.redact_amounts(sample)
    assert out["total_assets"] == "[REDACTED]"
    assert out["today_pnl"] == "[REDACTED]"
    assert out["today_pnl_pct"] == -0.48
    h = out["holdings"][0]
    assert h["code"] == "600519"
    assert h["shares"] == "[REDACTED]"
    assert h["market_value"] == "[REDACTED]"
    assert h["浮动盈亏"] == "[REDACTED]"
    assert h["cost_price"] == 1500.0
    assert h["price"] == 1550.0
    assert h["weight_pct"] == 62.0
    assert h["浮动盈亏%"] == 3.33


def test_mcp_server_initialize_list_and_call_isolated(tmp_path):
    db_path = tmp_path / "test_mcp.db"
    srv = mcp_server.LicaiMcpServer(db_path=str(db_path), redact=False, allow_write=False)

    async def run():
        init_resp = await srv.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        })
        assert init_resp["result"]["serverInfo"]["name"] == "licai"
        assert init_resp["result"]["protocolVersion"] == "2025-06-18"
        assert "instructions" in init_resp["result"]

        list_resp = await srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {t["name"] for t in list_resp["result"]["tools"]}
        assert "calc" in names
        assert "get_holdings" in names
        assert "get_user_memory" in names
        assert "get_deep_dive_pack" in names
        assert "get_briefing_pack" in names
        assert "get_eod_market_review" in names
        assert "web_search" not in names
        assert "dispatch_tasks" not in names
        assert "remember" not in names
        assert "save_trade_plan" not in names

        # Read-only guard blocks write tools even if invoked directly
        blocked = await srv.handle_request({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "remember", "arguments": {"text": "test"}},
        })
        assert blocked["result"]["isError"] is True

        # Pure calc tool works and returns structured JSON
        calc_resp = await srv.handle_request({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "calc", "arguments": {"op": "eval", "expr": "(12-10)/10*100"}},
        })
        assert calc_resp["result"]["isError"] is False
        data = json.loads(calc_resp["result"]["content"][0]["text"])
        assert data["结果"] == 20.0

        # Prompts list & get
        prompts = await srv.handle_request({"jsonrpc": "2.0", "id": 5, "method": "prompts/list"})
        pnames = {p["name"] for p in prompts["result"]["prompts"]}
        assert {"daily_portfolio_check", "morning_briefing", "deep_dive_multi_lens"} <= pnames
        pget = await srv.handle_request({
            "jsonrpc": "2.0",
            "id": 6,
            "method": "prompts/get",
            "params": {"name": "stock_deep_dive", "arguments": {"query": "贵州茅台"}},
        })
        assert "贵州茅台" in pget["result"]["messages"][0]["content"]["text"]

    asyncio.run(run())


def test_web_ai_silent_mode_semantics():
    import services.llm_client as llm

    orig_enabled = llm._web_ai_enabled
    orig_auto = llm._web_ai_runtime_auto
    orig_key = llm._api_key
    orig_fmt = llm._api_format
    try:
        llm._api_format = "anthropic"
        llm._api_key = ""
        llm._web_ai_enabled = None
        llm._web_ai_runtime_auto = False
        # Direct test calls without startup_config stay unblocked
        assert llm.is_web_ai_ready() is True

        # After startup_config loads with empty key, auto mode goes silent
        llm.configure_llm(web_ai_enabled=None, update_web_ai_enabled=True)
        assert llm.is_configured() is False
        assert llm.is_web_ai_ready() is False

        # Explicit override on / off works
        llm.configure_llm(web_ai_enabled=True, update_web_ai_enabled=True)
        assert llm.is_web_ai_ready() is True
        llm.configure_llm(web_ai_enabled=False, update_web_ai_enabled=True)
        assert llm.is_web_ai_ready() is False

        # With an API key configured in auto mode, web AI becomes ready automatically
        llm._api_key = "sk-test"
        llm.configure_llm(web_ai_enabled=None, update_web_ai_enabled=True)
        assert llm.is_configured() is True
        assert llm.is_web_ai_ready() is True
    finally:
        llm._web_ai_enabled = orig_enabled
        llm._web_ai_runtime_auto = orig_auto
        llm._api_key = orig_key
        llm._api_format = orig_fmt


def test_mcp_server_formats_multimodal_chart_image():
    srv = mcp_server.LicaiMcpServer(db_path=":memory:", redact=False)
    blocks, is_err = srv._format_tool_output({
        "code": "600519",
        "last_date": "2026-12-02",
        "_chart_png_b64": "iVBORw0KGgo=",
        "_chart_media": "image/png",
    })
    assert is_err is False
    assert len(blocks) == 2
    assert blocks[0]["type"] == "text"
    assert "_chart_png_b64" not in blocks[0]["text"]
    assert blocks[1] == {"type": "image", "data": "iVBORw0KGgo=", "mimeType": "image/png"}


def test_mcp_stdio_subprocess_roundtrip_clean_stdout(tmp_path):
    """Real subprocess stdio test: ensures no stray print() leaks onto stdout."""
    db_path = tmp_path / "stdio_test.db"
    root = Path(__file__).resolve().parent.parent
    env = {
        **os.environ,
        "LICAI_DB_PATH": str(db_path),
        "PYTHONUNBUFFERED": "1",
    }
    reqs = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "calc", "arguments": {"op": "eval", "expr": "2+3"}}}),
    ]) + "\n"
    proc = subprocess.run(
        [sys.executable, str(root / "mcp_server.py")],
        input=reqs,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert len(lines) == 2, f"unexpected stdout lines: {lines}"
    r1 = json.loads(lines[0])
    r2 = json.loads(lines[1])
    assert r1["id"] == 1 and r1["result"]["serverInfo"]["name"] == "licai"
    assert r2["id"] == 2 and json.loads(r2["result"]["content"][0]["text"])["结果"] == 5.0


def test_setup_mcp_agy_codex_gemini_idempotent(tmp_path):
    fake_home = tmp_path / "home"
    (fake_home / ".gemini" / "config").mkdir(parents=True)
    (fake_home / ".codex").mkdir(parents=True)
    (fake_home / ".gemini" / "config" / "mcp_config.json").write_text("", encoding="utf-8")
    (fake_home / ".gemini" / "settings.json").write_text('{"hooks": {"a": 1}}\n', encoding="utf-8")
    (fake_home / ".codex" / "config.toml").write_text('model = "gpt-5"\n\n[mcp_servers.other]\ncommand = "echo"\n', encoding="utf-8")

    fake_py = tmp_path / "venv" / "bin" / "python"
    fake_srv = tmp_path / "mcp_server.py"
    fake_db = str(tmp_path / "portfolio.db")

    setup_mcp.run_setup(
        targets=["agy", "codex", "gemini"],
        home=fake_home,
        python_bin=fake_py,
        server_script=fake_srv,
        db_path=fake_db,
        redact_amounts=True,
    )
    # Re-run idempotently
    setup_mcp.run_setup(
        targets=["agy", "codex", "gemini"],
        home=fake_home,
        python_bin=fake_py,
        server_script=fake_srv,
        db_path=fake_db,
        redact_amounts=True,
    )

    agy_cfg = json.loads((fake_home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
    assert agy_cfg["mcpServers"]["licai"]["command"] == str(fake_py)
    assert agy_cfg["mcpServers"]["licai"]["args"] == [str(fake_srv)]
    assert agy_cfg["mcpServers"]["licai"]["env"]["LICAI_MCP_REDACT_AMOUNTS"] == "1"

    gem_cfg = json.loads((fake_home / ".gemini" / "settings.json").read_text(encoding="utf-8"))
    assert gem_cfg["hooks"] == {"a": 1}
    assert "licai" in gem_cfg["mcpServers"]

    codex_text = (fake_home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert codex_text.count("[mcp_servers.licai]") == 1
    assert "[mcp_servers.other]" in codex_text
    assert 'LICAI_MCP_REDACT_AMOUNTS = "1"' in codex_text

    # Uninstall cleanly restores configs without touching other entries
    setup_mcp.run_setup(
        targets=["agy", "codex", "gemini"],
        home=fake_home,
        python_bin=fake_py,
        server_script=fake_srv,
        uninstall=True,
    )
    agy_after = json.loads((fake_home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
    assert "licai" not in agy_after["mcpServers"]
    codex_after = (fake_home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert "[mcp_servers.licai]" not in codex_after
    assert "[mcp_servers.other]" in codex_after
