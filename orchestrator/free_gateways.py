"""Reviewed OpenAI-compatible routes for OpenCode. Never guess prices from 'flash'."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re


@dataclass(frozen=True)
class Gateway:
    name: str
    base: str
    keys: str
    env: str
    models: tuple[str, ...]

    @property
    def setting(self) -> str:
        return self.env.lower()

    def config(self, *, legacy: bool = False) -> dict:
        settings = {"baseURL": self.base, "apiKey": "{env:" + self.env + "}"}
        models = {
            mid: ({"modalities": {"input": ["text", "image"], "output": ["text"]}}
                  if mid == "glm-4.6v-flash" else {})
            for mid in self.models
        }
        if legacy:
            return {"npm": "@ai-sdk/openai-compatible", "api": self.base,
                    "options": settings, "models": models}
        return {
            "package": "@opencode/ai/providers/openai-compatible",
            "settings": settings, "models": models,
        }


# Use dedicated IDs and credentials. In particular, never inherit a paid dl account key.
GATEWAYS = {
    "dl-free": Gateway("dl.new Free", "https://api.dl.new/v1", "https://dl.new/keys",
                       "DL_FREE_API_KEY", ("deepseek/deepseek-v4.1-flash-1214",)),
    "zai-free": Gateway("Z.ai", "https://api.z.ai/api/paas/v4", "https://z.ai/manage-apikey/apikey-list",
                        "ZAI_FREE_API_KEY", ("glm-4.7-flash", "glm-4.5-flash", "glm-4.6v-flash")),
    "nous-free": Gateway("Nous Portal", "https://inference-api.nousresearch.com/v1",
                         "https://portal.nousresearch.com/", "NOUS_FREE_API_KEY", ("upstage/solar-mini-4-5:free",)),
}


def approved(route: str) -> bool:
    provider, _, model = route.partition("/")
    return provider in GATEWAYS and model in GATEWAYS[provider].models


def excluded(route: str) -> bool:
    """Trial-only, scoring and tool-selection endpoints cannot handle general jobs."""
    return route.lower().startswith((
        "groq/", "openrouter/groq/", "opencode/crux-alpha", "openrouter/langchain/raven-",
        "openrouter/scaledown/toolcall", "openrouter/perplexity/pplx-decider",
    )) or (
        route.partition("/")[0] in GATEWAYS and not approved(route)
    )


def for_command(command: str) -> str:
    match = re.search(r"\bopencode run --model ([^\s]+)", command)
    return match[1] if match and approved(match[1]) else ""


def configure(config: dict, providers: list[str]) -> None:
    # 1.19.x reads provider/options. Newer OpenCode uses providers/settings.
    for field in ("provider", "providers"):
        configured = dict(config.get(field) or {})
        for pid in providers:
            configured[pid] = GATEWAYS[pid].config(legacy=field == "provider")
        config[field] = configured


def discovery_env(env: dict[str, str] | None) -> dict[str, str] | None:
    source = env if env is not None else os.environ
    providers = [pid for pid, gateway in GATEWAYS.items() if source.get(gateway.env)]
    if not providers:
        return env
    config = json.loads(source.get("OPENCODE_CONFIG_CONTENT") or "{}")
    configure(config, providers)
    return {**source, "OPENCODE_CONFIG_CONTENT": json.dumps(config)}
