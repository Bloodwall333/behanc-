"""Single AI router: ordered providers from env, per-provider timeout, circuit breaker.

Providers: gemini, groq, xai (Grok), openrouter. Order comes from AI_PROVIDERS.
No keys, prompts or provider answers are logged. Provider content refusals are
respected and never routed around.
"""
from __future__ import annotations
import asyncio
import logging
import os
import time
import httpx
from .mg101_ai_router import RobustAIRouter
from .be28_cognitive.providers import ProviderError, Completion

LOG = logging.getLogger('media_guard.be112')
BREAKER_THRESHOLD = 2      # consecutive failures before the breaker opens
BREAKER_MAX = 600.0        # longest breaker backoff, seconds
# Failures that say nothing about quota: do not charge the local daily budget.
_FREE_FAILURES = ('timeout', 'network_error', 'http_401', 'http_403', 'http_404', 'not_free_model')


def _num(key: str, default: float, low: float, high: float) -> float:
    try:
        return max(low, min(high, float(os.getenv(key, str(default)))))
    except ValueError:
        return default


class ReliableAIRouter(RobustAIRouter):
    def __init__(self, config, http, report):
        super().__init__(config, http, report)
        self.fails: dict[str, int] = {}

    def _record_failure(self, provider: str, cooldown: float) -> None:
        n = self.fails[provider] = self.fails.get(provider, 0) + 1
        if n >= BREAKER_THRESHOLD:   # circuit open: exponential backoff on top of the code-based cooldown
            cooldown = max(cooldown, min(BREAKER_MAX, 30.0 * 2 ** (n - BREAKER_THRESHOLD)))
        self.cooldown[provider] = time.monotonic() + cooldown

    def status(self) -> dict[str, str]:
        now = time.monotonic()
        out = {}
        for p in self.c.providers():
            wait = self.cooldown.get(p, 0) - now
            out[p] = 'ok' if wait <= 0 else 'paused %ds' % int(wait)
        return out

    async def complete(self, kind: str, system: str, prompt: str, max_tokens: int | None = None):
        self.last_failure = ''
        if await self.proactive_pause():
            self.last_failure = 'daily_limit'
            await self._report_safe('AI | status=local_daily_limit')
            return None
        configured = [p for p in self.routes(kind) if getattr(self.c, p + '_key', '')]
        if not configured:
            self.last_failure = 'no_keys'
            return None
        now = time.monotonic()
        available = [p for p in configured if now >= self.cooldown.get(p, 0)]
        if not available:
            self.last_failure = 'all_paused'
            await self._report_safe('AI | status=all_providers_paused')
            return None
        provider_timeout = _num('AI_PROVIDER_TIMEOUT', 20.0, 5.0, 60.0)
        total = _num('BE_COGNITIVE_TOTAL_TIMEOUT', 45.0, 12.0, 120.0)
        deadline = time.monotonic() + total - 2.0
        attempted = []
        for provider in available:
            remaining = deadline - time.monotonic()
            if remaining < 4.0:
                break
            async with self.lock:
                if self.daily_total >= self.soft_limit:
                    self.last_failure = 'daily_limit'
                    await self._report_safe('AI | status=local_daily_limit')
                    return None
                self.daily_total += 1
            begin = time.monotonic()
            try:
                result, model = await asyncio.wait_for(
                    self._complete_with_continuations(provider, kind, system, prompt, max_tokens),
                    timeout=min(provider_timeout, remaining),
                )
                if not isinstance(result, str) or not result.strip():
                    raise ProviderError('empty_completion')
                self.counts[provider] = self.counts.get(provider, 0) + 1
                self.fails[provider] = 0
                await self._report_safe('AI | provider=%s status=ok elapsed_ms=%d' %
                                        (provider, int((time.monotonic() - begin) * 1000)))
                return Completion(result.strip(), provider, model, time.monotonic() - begin)
            except asyncio.CancelledError:
                raise
            except (asyncio.TimeoutError, httpx.TimeoutException):
                code = 'timeout'
                self._record_failure(provider, 25)
            except ProviderError as error:
                code = error.code
                if code == 'content_restricted':
                    self.last_failure = 'restricted'
                    await self._report_safe('AI | provider=%s status=content_restricted' % provider)
                    return None
                if code in ('http_401', 'http_403', 'not_free_model'):
                    cooldown = 3600
                elif code == 'http_404':
                    cooldown = 120
                elif code == 'http_429':
                    cooldown = max(60.0, error.retry_after)
                else:
                    cooldown = max(15.0, min(90.0, self.c.provider_cooldown))
                self._record_failure(provider, cooldown)
            except httpx.RequestError:
                code = 'network_error'
                self._record_failure(provider, 20)
            except Exception as error:
                code = 'internal_' + type(error).__name__
                self._record_failure(provider, 40)
            if code in _FREE_FAILURES or code.startswith('internal_'):
                async with self.lock:
                    self.daily_total = max(0, self.daily_total - 1)
            attempted.append(provider + ':' + code)
            await self._report_safe('AI | provider=%s status=%s next=fallback' % (provider, code))
        self.last_failure = 'exhausted'
        await self._report_safe('AI | status=exhausted attempts=%s' % ','.join(attempted))
        return None
