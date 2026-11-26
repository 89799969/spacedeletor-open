"""Configuration management for SpaceDeletor runtime and analysis."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Tuple
from urllib.parse import urlsplit


def get_data_dir() -> Path:
    return Path(os.getenv("SPACEDELETOR_DATA_DIR", ".runtime"))


def get_llm_config() -> Tuple[str, str, str]:
    """Retrieve existing configured LLM provider without exposing secrets or altering .env."""
    try:
        from app.core.config import settings
        provider = (settings.LLM_PROVIDER or "deepseek").lower()
        if provider == "deepseek":
            return settings.DEEPSEEK_BASE_URL, settings.DEEPSEEK_API_KEY, settings.DEEPSEEK_MODEL
        if provider == "mimo":
            return settings.MIMO_BASE_URL, settings.MIMO_API_KEY, settings.MIMO_MODEL
        if provider == "siliconflow":
            return settings.SILICONFLOW_BASE_URL, settings.SILICONFLOW_API_KEY, settings.SILICONFLOW_MODEL
        return settings.LLM_BASE_URL, settings.LLM_API_KEY, settings.LLM_MODEL
    except Exception:
        return (
            os.getenv("LLM_BASE_URL", ""),
            os.getenv("LLM_API_KEY", ""),
            os.getenv("LLM_MODEL", ""),
        )


def get_generation_parameters(base_url: str, model: str) -> dict:
    """Bounded generation parameters including non-thinking mode for Flash/DeepSeek/MiMo."""
    host = urlsplit(base_url).hostname or ""
    if host == "api.deepseek.com" and model.startswith("deepseek-"):
        return {
            "temperature": 0,
            "max_tokens": 1000,
            "thinking": {"type": "disabled"},
        }
    if host == "api.xiaomimimo.com" and model.startswith("mimo-"):
        return {
            "temperature": 0,
            "max_completion_tokens": 1000,
            "thinking": {"type": "disabled"},
        }
    return {
        "temperature": 0,
        "max_tokens": 1000,
    }
