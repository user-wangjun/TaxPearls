"""Own the optional Feishu connection for the lifetime of the Web listener."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path

BOT = Path(__file__).resolve().parents[1] / "integrations" / "feishu" / "bot.cjs"
LOG = logging.getLogger("uvicorn.error")
BOT_KEYS = frozenset({
    "TAXPEARLS_FEISHU_APP_ID", "TAXPEARLS_FEISHU_APP_SECRET",
    "TAXPEARLS_FEISHU_TENANT_KEY", "TAXPEARLS_FEISHU_ALLOWED_OPEN_IDS",
    "TAXPEARLS_FEISHU_BINDING_ENABLED", "TAXPEARLS_FEISHU_BRIDGE_URL",
    "TAXPEARLS_FEISHU_BRIDGE_KEY",
})


def bot_environment(host: str, port: int) -> dict[str, str] | None:
    if os.getenv("TAXPEARLS_FEISHU_AUTOSTART", "1").strip().lower() not in {"1", "true"}:
        return None
    if not all(os.getenv(key, "").strip() for key in ("TAXPEARLS_FEISHU_APP_ID", "TAXPEARLS_FEISHU_APP_SECRET")):
        return None
    # The website has already loaded .env. Do not pass database, AI or mail secrets to Node.
    runtime = {"PATH", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR", "NODE_EXTRA_CA_CERTS",
               "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
    env = {k: v for k, v in os.environ.items() if k.upper() in runtime or k in BOT_KEYS}
    if not env.get("TAXPEARLS_FEISHU_BRIDGE_URL", "").strip():
        address = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
        if ":" in address:
            address = f"[{address}]"
        env["TAXPEARLS_FEISHU_BRIDGE_URL"] = f"http://{address}:{port}"
    return env


@asynccontextmanager
async def run_bot(host: str, port: int):
    env = bot_environment(host, port)
    process = None
    if env is not None:
        try:
            process = await asyncio.create_subprocess_exec(
                "node", str(BOT), "--managed", env=env, stdin=asyncio.subprocess.PIPE,
            )
        except OSError:
            LOG.warning("飞书机器人未启动，请检查 Node.js 和飞书依赖。网站继续运行。")
    try:
        yield
    finally:
        if process is not None:
            # EOF also reaches the bot if the Web process is forcibly terminated.
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=3)
            except TimeoutError:
                if process.returncode is None:
                    process.kill()
                await process.wait()
