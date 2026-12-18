"""BEHANC 6.28.01 | guarded model discovery and bounded repair of empty AI output.

No new bot session, no prompts or tokens logged. This is a minimal compatibility
layer over the existing CHACAL v1.31 AIRouter API transport.
"""
from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from .be28_cognitive.providers import AIRouter, ProviderError, check_json_response

LOG = logging.getLogger('media_guard.be28.ai101')
_SAFE_ID = re.compile(r'^[A-Za-z0-9._:/-]{2,128}$')

# Preferences are only considered when the account/provider advertises them.
GROQ_PREFERENCE = ('openai/gpt-oss-20b', 'openai/gpt-oss-120b', 'qwen/qwen3.8-27b')
XAI_PREFERENCE = ('grok-4.5', 'grok-latest')
GEMINI_PREFERENCE = ('gemini-3.5-flash-lite', 'gemini-3.8-flash', 'gemini-3.5-flash', 'gemini-2.5-flash-lite', 'gemini-2.5-flash')


def choose_model(provider: str, obj: Any, current: str) -> str | None:
    """Choose a different, advertised model without trusting arbitrary URLs or IDs."""
    if not isinstance(obj, dict):
        return None
    candidates = []
    if provider in ('groq','xai'):
        for item in obj.get('data', []) if isinstance(obj.get('data'), list) else []:
            if not isinstance(item, dict) or item.get('active') is False:
                continue
            candidate = item.get('id')
            if isinstance(candidate, str) and _SAFE_ID.fullmatch(candidate) and '://' not in candidate:
                candidates.append(candidate)
        preferred = GROQ_PREFERENCE if provider == 'groq' else XAI_PREFERENCE
    elif provider == 'gemini':
        for item in obj.get('models', []) if isinstance(obj.get('models'), list) else []:
            if not isinstance(item, dict):
                continue
            methods = item.get('supportedGenerationMethods') or []
            if 'generateContent' not in methods:
                continue
            candidate = item.get('name') or ''
            if isinstance(candidate, str) and candidate.startswith('models/'):
                candidate = candidate[7:]
            if isinstance(candidate, str) and _SAFE_ID.fullmatch(candidate) and candidate.startswith('gemini-'):
                candidates.append(candidate)
        preferred = GEMINI_PREFERENCE
    else:
        return None
    unique = list(dict.fromkeys(candidates))
    options = [c for c in preferred if c in unique and c != current]
    if not options:
        options = [c for c in unique if c != current and (c.startswith('gemini-') if provider=='gemini' else (c.startswith('grok') and not any(w in c for w in ('image','imagine','video','vision'))) if provider=='xai' else True)]
    return options[0] if options else None


class RobustAIRouter(AIRouter):
    """Retry only conclusive invalid-model 404 once, with an advertised fallback.

    For OpenRouter free-route answers with no visible tokens, retry once with a
    larger output budget. Never publish partial reasoning or hallucinated text.
    """
    def __init__(self, config, http: httpx.AsyncClient, report):
        super().__init__(config,http,report)
        self._model_search_attempts: set[tuple[str, str]] = set()

    async def _discover(self, provider: str, current: str) -> str | None:
        key=getattr(self.c,provider+'_key','') if provider in ('gemini','groq','xai') else ''
        if not key or (provider, current) in self._model_search_attempts:
            return None
        self._model_search_attempts.add((provider,current))
        if provider == 'groq':
            url='https://api.groq.com/openai/v1/models'
            headers={'Authorization':f'Bearer {key}'}
        elif provider == 'xai':
            url='https://api.x.ai/v1/models'
            headers={'Authorization':f'Bearer {key}'}
        elif provider == 'gemini':
            url='https://generativelanguage.googleapis.com/v1beta/models'
            headers={'x-goog-api-key':key}
        else:
            return None
        try:
            r=await self.http.get(url,headers=headers,timeout=min(7.0,self.c.ai_timeout))
            obj=check_json_response(r)
            return choose_model(provider,obj,current)
        except (ProviderError,httpx.RequestError,ValueError,TypeError) as exc:
            await self._report_safe(f'AI101 MODEL_DISCOVERY | provider={provider} status={type(exc).__name__}')
            return None

    async def _call(self, provider: str, system: str, prompt: str, max_tokens: int | None = None):
        # Rely on upstream provider implementation for HTTPS, parsing and key handling.
        try:
            return await super()._call(provider,system,prompt,max_tokens=max_tokens)
        except ProviderError as exc:
            if exc.code == 'http_404' and provider in ('groq','gemini','xai'):
                attr=f'{provider}_model'
                current=getattr(self.c,attr)
                alternate=await self._discover(provider,current)
                if alternate:
                    setattr(self.c,attr,alternate)
                    await self._report_safe(f'AI101 MODEL_FALLBACK | provider={provider} status=discovered')
                    try:
                        return await super()._call(provider,system,prompt,max_tokens=max_tokens)
                    except ProviderError:
                        # Keep a verified alternative if successful on a later request;
                        # retain original error semantics and let normal router fallback.
                        raise
            if provider == 'openrouter' and exc.code in ('empty_completion','output_truncated') and not exc.partial:
                # Some free-route reasoning models exhaust a small token budget
                # without returning visible content. One bounded retry only.
                expanded=min(2000,max(1400,int(max_tokens or self.c.max_ai_tokens)*2))
                if expanded > int(max_tokens or self.c.max_ai_tokens):
                    await self._report_safe('AI101 OUTPUT_RETRY | provider=openrouter reason=no_visible_text')
                    return await super()._call(provider,system,prompt,max_tokens=expanded)
            raise
