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


_listener = None


def notify_pending():
    """Notify only after commit. No account data or credentials cross this pipe."""
    listener = _listener
    if listener:
        loop, writer = listener

        def wake():
            if _listener is listener and not writer.is_closing():
                try:
                    writer.write(b"pending\n")
                except OSError:
                    LOG.warning("飞书通知管道已关闭，待发卡片将在重连后补发。")

        try:
            loop.call_soon_threadsafe(wake)
        except RuntimeError:
            pass  # Listener already stopped. The queue is durable.


@asynccontextmanager
async def run_bot(host: str, port: int):
    global _listener
    env = bot_environment(host, port)
    process = None
    if env is not None:
        if env.get("TAXPEARLS_FEISHU_BINDING_ENABLED") == "1" and env["TAXPEARLS_FEISHU_BRIDGE_URL"].rstrip("/") in {
            f"http://{name}:{port}" for name in ("localhost", "127.0.0.1", "[::1]")
        }:
            env["TAXPEARLS_FEISHU_PIPE"] = "1"
        try:
            process = await asyncio.create_subprocess_exec(
                "node", str(BOT), "--managed", env=env, stdin=asyncio.subprocess.PIPE,
            )
        except OSError:
            LOG.warning("飞书机器人未启动，请检查 Node.js 和飞书依赖。网站继续运行。")
    if process and env.get("TAXPEARLS_FEISHU_PIPE"):
        _listener = (asyncio.get_running_loop(), process.stdin)
    try:
        yield
    finally:
        if process is not None:
            # EOF also reaches the bot if the Web process is forcibly terminated.
            if _listener and _listener[1] is process.stdin:
                _listener = None
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=3)
            except TimeoutError:
                if process.returncode is None:
                    process.kill()
                await process.wait()
