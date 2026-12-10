"""Server-only configuration. Environment variables override the project .env."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env", override=False)


def flag(name, default=False):
    value = os.getenv(name, "1" if default else "0").strip().lower()
    if value not in {"1", "0", "true", "false"}:
        raise ValueError(f"{name} 须为 1/0 或 true/false")
    return value in {"1", "true"}


def integer(name, default, minimum, maximum):
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        raise ValueError(f"{name} 须为整数") from None
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} 须在 {minimum}–{maximum} 之间")
    return value


@dataclass(frozen=True)
class AISettings:
    enabled: bool = False
    base_url: str = "https://api.deepseek.com"
    api_key: str = field(default="", repr=False)
    model: str = "ds-v4.1f"
    vision: bool = True
    json_mode: bool = True
    disable_thinking: bool = True
    timeout: int = 90
    batch_timeout: int = 300
    max_tokens: int = 8192
    max_pages: int = 12
    max_calls: int = 20
    backup_api_keys: tuple[str, ...] = field(default=(), repr=False)
    reasoning_effort: str = ''
    reasoning_protocol: str = ''
    api_protocol: str = 'auto'

    @classmethod
    def from_env(cls):
        return cls(enabled=flag("TAXPEARLS_AI_ENABLED"),
                   base_url=os.getenv("TAXPEARLS_AI_BASE_URL", "https://api.deepseek.com").strip().rstrip("/"),
                   api_key=os.getenv("TAXPEARLS_AI_API_KEY", "").strip(),
                   backup_api_keys=tuple(os.getenv("TAXPEARLS_AI_BACKUP_API_KEYS", "").split(",")),
                   model=os.getenv("TAXPEARLS_AI_MODEL", "ds-v4.1f").strip(),
                   api_protocol=os.getenv('TAXPEARLS_AI_PROTOCOL', 'auto').strip(),
                   vision=flag("TAXPEARLS_AI_VISION", True),
                   json_mode=flag("TAXPEARLS_AI_JSON_MODE", True),
                   disable_thinking=flag("TAXPEARLS_AI_DISABLE_THINKING", True),
                   timeout=integer("TAXPEARLS_AI_TIMEOUT", 90, 5, 180),
                   batch_timeout=integer("TAXPEARLS_AI_BATCH_TIMEOUT", 300, 30, 600),
                   max_tokens=integer("TAXPEARLS_AI_MAX_TOKENS", 8192, 1024, 32768),
                   max_pages=integer("TAXPEARLS_AI_MAX_PAGES", 12, 1, 50),
                   max_calls=integer("TAXPEARLS_AI_MAX_CALLS", 20, 1, 100))

    @property
    def api_keys(self):
        # Preserve priority, ignoring blank entries and duplicate credentials.
        return tuple(dict.fromkeys(key.strip() for key in (self.api_key, *self.backup_api_keys) if key.strip()))

    @property
    def effective_model(self):
        if urlsplit(self.base_url).hostname == "api.deepseek.com" and self.model == "ds-v4.1f":
            return "deepseek-flash"
        return self.model

    def problem(self):
        from src.ai_reasoning import MODES, PROTOCOLS
        from src.ai_protocols import API_PROTOCOLS
        if self.api_protocol not in API_PROTOCOLS:
            return '模型调用协议无效。'
        if self.reasoning_effort and self.reasoning_effort not in MODES:
            return '思考程度配置无效。'
        if self.reasoning_effort not in ('', 'default') and self.reasoning_protocol not in PROTOCOLS:
            return '思考程度缺少已确认的上游协议。'
        if not self.enabled:
            return "AI 提取未启用；当前使用本地解析。"
        if not self.api_key or not self.base_url or not self.model:
            return "AI 未配置完整：请填写 .env 中的 API_KEY、BASE_URL 和 MODEL 后重启服务。"
        if len(self.api_keys) > 10:
            return "AI 主用与备用密钥去重后合计最多 10 把。"
        if any(any(ord(char) < 33 or ord(char) > 126 for char in key) for key in self.api_keys):
            return "AI 密钥格式错误：密钥须为不含空白的 ASCII 字符串。"
        try:
            parsed = urlsplit(self.base_url)
            _ = parsed.port
        except ValueError:
            return "AI 接口地址格式错误。"
        if parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.hostname:
            return "AI 接口地址须为不含认证信息或查询参数的基础地址。"
        if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}):
            return "AI 接口须使用 HTTPS（本机接口可使用 HTTP）。"
        if parsed.path.rstrip("/").endswith("chat/completions"):
            return "BASE_URL 填基础地址即可，不要包含 /chat/completions。"
        if parsed.path.rstrip('/').endswith(('/responses', '/messages', ':generateContent', ':streamGenerateContent')):
            return '请填写协议对应的基础地址，不要包含具体的生成接口。'
        from src.ai_providers import MODEL_PROFILES, identify
        profile = MODEL_PROFILES.get(identify(self.base_url), {}).get(self.effective_model, {})
        if profile.get('api_protocols') and ('chat' if self.api_protocol == 'auto' else self.api_protocol) not in profile['api_protocols']:
            return '该模型仅支持 OpenAI Responses，请切换调用协议。'
        return ""

    def public_status(self):
        problem = self.problem()
        display_model = self.effective_model
        if display_model != self.model:
            display_model += f"（配置名 {self.model}）"
        content = "文字及页面图片" if self.vision else "文字"
        return {"enabled": self.enabled, "ready": not problem, "model": self.model,
                "effective_model": self.effective_model, "vision": self.vision,
                "backup_key_count": max(0, len(self.api_keys) - 1),
                "message": problem or f"AI 已配置：{display_model}；所选材料的{content}会发送给配置的模型服务。"}
