#!/usr/bin/env python3
"""将本地 licai MCP Server 一键注册到 Antigravity (agy) / Codex / Gemini CLI。

跨电脑使用方式（在任意电脑拉取仓库并完成 ./run.sh setup 后）:
  ./venv/bin/python scripts/setup_mcp.py --target all
  ./venv/bin/python scripts/setup_mcp.py --target agy --redact-amounts
  ./venv/bin/python scripts/setup_mcp.py --target codex
  ./venv/bin/python scripts/setup_mcp.py --target agy --dry-run
  ./venv/bin/python scripts/setup_mcp.py --target all --uninstall
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER_KEY = "licai"
TOML_BEGIN = "# BEGIN licai-mcp (managed by scripts/setup_mcp.py)"
TOML_END = "# END licai-mcp"


def default_python() -> Path:
    for rel in ("venv/bin/python", ".venv/bin/python", "venv/Scripts/python.exe", ".venv/Scripts/python.exe"):
        p = ROOT / rel
        if p.exists():
            return p
    return Path(sys.executable)


def build_env(db_path: str, redact_amounts: bool, allow_write: bool) -> dict[str, str]:
    env = {
        "PYTHONUNBUFFERED": "1",
        "LICAI_DB_PATH": db_path or str(ROOT / "portfolio.db"),
    }
    if redact_amounts:
        env["LICAI_MCP_REDACT_AMOUNTS"] = "1"
    if allow_write:
        env["LICAI_MCP_ALLOW_WRITE"] = "1"
    return env


def _backup_if_exists(path: Path) -> Path | None:
    if not path.exists() or path.stat().st_size == 0:
        return None
    ts = time.strftime("%Y%m%d-%H%M%S")
    bak = path.with_name(f"{path.name}.bak.{ts}")
    shutil.copy2(path, bak)
    return bak


def _load_json_dict(path: Path) -> dict:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{path} 顶层不是 JSON 对象")
    return data


def update_json_mcp(
    path: Path,
    *,
    python_bin: Path,
    server_script: Path,
    env: dict[str, str],
    uninstall: bool,
    dry_run: bool,
) -> str:
    data = _load_json_dict(path)
    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
    if not isinstance(servers, dict):
        raise ValueError(f"{path} 中的 mcpServers 不是 JSON 对象")

    if uninstall:
        removed = servers.pop(SERVER_KEY, None) is not None
        if not removed:
            return f"[skip] {path} 中没有 {SERVER_KEY}"
        data["mcpServers"] = servers
    else:
        servers[SERVER_KEY] = {
            "command": str(python_bin),
            "args": [str(server_script)],
            "env": env,
        }
        data["mcpServers"] = servers

    rendered = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if dry_run:
        return f"[dry-run] {path}:\n{rendered}"

    path.parent.mkdir(parents=True, exist_ok=True)
    bak = _backup_if_exists(path)
    path.write_text(rendered, encoding="utf-8")
    action = "removed" if uninstall else "updated"
    bak_note = f" (backup: {bak.name})" if bak else ""
    return f"[{action}] {path}{bak_note}"


def _toml_quote(s: str) -> str:
    escaped = s.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _render_codex_toml_block(python_bin: Path, server_script: Path, env: dict[str, str]) -> str:
    lines = [
        TOML_BEGIN,
        f"[mcp_servers.{SERVER_KEY}]",
        f"command = {_toml_quote(str(python_bin))}",
        f"args = [{_toml_quote(str(server_script))}]",
        "startup_timeout_sec = 30",
        "",
        f"[mcp_servers.{SERVER_KEY}.env]",
    ]
    for k, v in env.items():
        lines.append(f"{k} = {_toml_quote(v)}")
    lines.append(TOML_END)
    return "\n".join(lines)


def _strip_existing_codex_licai(text: str) -> tuple[str, bool]:
    # 1) 优先移除带注释标记的托管块
    managed_re = re.compile(
        rf"\n?{re.escape(TOML_BEGIN)}.*?{re.escape(TOML_END)}\n?",
        re.DOTALL,
    )
    new_text, count = managed_re.subn("\n", text)
    if count > 0:
        return new_text, True

    # 2) 回退移除手工写的 [mcp_servers.licai] / [mcp_servers.licai.*] 节
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    skipping = False
    removed = False
    header_re = re.compile(r"^\s*\[([^\]]+)\]\s*$")
    for line in lines:
        m = header_re.match(line)
        if m:
            sec = m.group(1).strip()
            if sec == f"mcp_servers.{SERVER_KEY}" or sec.startswith(f"mcp_servers.{SERVER_KEY}."):
                skipping = True
                removed = True
                continue
            skipping = False
        if not skipping:
            out.append(line)
    return "".join(out), removed


def update_codex_toml(
    path: Path,
    *,
    python_bin: Path,
    server_script: Path,
    env: dict[str, str],
    uninstall: bool,
    dry_run: bool,
) -> str:
    original = path.read_text(encoding="utf-8") if path.exists() else ""
    stripped, had_existing = _strip_existing_codex_licai(original)

    if uninstall:
        if not had_existing:
            return f"[skip] {path} 中没有 mcp_servers.{SERVER_KEY}"
        final = stripped.rstrip("\n") + ("\n" if stripped.strip() else "")
    else:
        block = _render_codex_toml_block(python_bin, server_script, env)
        base = stripped.rstrip("\n")
        final = (base + "\n\n" + block + "\n") if base else (block + "\n")

    if dry_run:
        preview = block if not uninstall else f"removed [mcp_servers.{SERVER_KEY}]"
        return f"[dry-run] {path}:\n{preview}\n"

    path.parent.mkdir(parents=True, exist_ok=True)
    bak = _backup_if_exists(path)
    path.write_text(final, encoding="utf-8")
    action = "removed" if uninstall else "updated"
    bak_note = f" (backup: {bak.name})" if bak else ""
    return f"[{action}] {path}{bak_note}"


def resolve_targets(requested: list[str], home: Path) -> list[str]:
    if "all" not in requested:
        seen: list[str] = []
        for t in requested:
            if t not in seen:
                seen.append(t)
        return seen

    found: list[str] = []
    if (home / ".gemini" / "config").exists() or (home / ".gemini" / "antigravity").exists() or Path("/Applications/Antigravity.app").exists():
        found.append("agy")
    if (home / ".codex").exists() or shutil.which("codex"):
        found.append("codex")
    if (home / ".gemini" / "settings.json").exists():
        found.append("gemini")
    return found or ["agy"]


def run_setup(
    *,
    targets: list[str],
    home: Path | None = None,
    python_bin: Path | None = None,
    server_script: Path | None = None,
    db_path: str = "",
    redact_amounts: bool = False,
    allow_write: bool = False,
    uninstall: bool = False,
    dry_run: bool = False,
) -> list[str]:
    home_dir = home or Path.home()
    # 绝对不能对 venv/bin/python 做 resolve(): Python 靠 symlink 路径本身定位 pyvenv.cfg 激活虚拟环境
    py = Path(os.path.abspath(str(python_bin or default_python())))
    srv = Path(os.path.abspath(str(server_script or (ROOT / "mcp_server.py"))))
    env = build_env(db_path, redact_amounts, allow_write)
    resolved = resolve_targets(targets, home_dir)

    messages: list[str] = []
    for t in resolved:
        if t == "agy":
            primary = home_dir / ".gemini" / "config" / "mcp_config.json"
            messages.append(
                update_json_mcp(primary, python_bin=py, server_script=srv, env=env, uninstall=uninstall, dry_run=dry_run)
            )
            legacy = home_dir / ".gemini" / "antigravity" / "mcp_config.json"
            if legacy.exists():
                messages.append(
                    update_json_mcp(legacy, python_bin=py, server_script=srv, env=env, uninstall=uninstall, dry_run=dry_run)
                )
        elif t == "gemini":
            p = home_dir / ".gemini" / "settings.json"
            messages.append(
                update_json_mcp(p, python_bin=py, server_script=srv, env=env, uninstall=uninstall, dry_run=dry_run)
            )
        elif t == "codex":
            p = home_dir / ".codex" / "config.toml"
            messages.append(
                update_codex_toml(p, python_bin=py, server_script=srv, env=env, uninstall=uninstall, dry_run=dry_run)
            )
        else:
            raise ValueError(f"Unsupported target: {t}")
    return messages


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Register licai local MCP server for Antigravity (agy), Codex, and Gemini CLI.")
    ap.add_argument(
        "--target",
        action="append",
        choices=["agy", "codex", "gemini", "all"],
        help="目标客户端（可重复传，默认 all 自动探测已安装客户端）",
    )
    ap.add_argument("--python", dest="python_bin", default="", help="Python 解释器路径（默认使用仓库 venv/bin/python）")
    ap.add_argument("--db", dest="db_path", default="", help="SQLite 数据库路径（默认仓库 portfolio.db）")
    ap.add_argument("--redact-amounts", action="store_true", help="启用金额/股数脱敏模式，仅向模型暴露比例与涨跌幅")
    ap.add_argument("--allow-write", action="store_true", help="开放 remember / save_trade_plan 两个写操作工具（默认只读）")
    ap.add_argument("--uninstall", action="store_true", help="从目标客户端配置中移除 licai MCP Server")
    ap.add_argument("--dry-run", action="store_true", help="仅预览变更，不修改配置文件")
    args = ap.parse_args(argv)

    targets = args.target or ["all"]
    py = Path(args.python_bin) if args.python_bin else None
    msgs = run_setup(
        targets=targets,
        python_bin=py,
        db_path=args.db_path,
        redact_amounts=args.redact_amounts,
        allow_write=args.allow_write,
        uninstall=args.uninstall,
        dry_run=args.dry_run,
    )
    for m in msgs:
        print(m)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
