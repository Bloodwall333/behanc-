"""BEHANC 6.28.12: bounded, actual per-provider AI failover.

Exclusively extends existing MG101 transport; no keys, user prompts, sessions or
provider responses are logged. Does not bypass provider content restrictions.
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

class ReliableAIRouter(RobustAIRouter):
    async def complete(self, kind: str, system: str, prompt: str, max_tokens: int | None = None):
        if await self.proactive_pause():
            await self._report_safe('MG112 AI | status=local_daily_limit')
            return None
        credentials = {'gemini': self.c.gemini_key, 'groq': self.c.groq_key,
                       'openrouter': self.c.openrouter_key}
        route = list(dict.fromkeys(p for p in self.routes(kind) if p in credentials and credentials[p]))
        available = [p for p in route if time.monotonic() >= self.cooldown.get(p, 0)]
        if not available:
            await self._report_safe('MG112 AI | status=all_providers_unavailable')
            return None
        # The outer CognitiveHub limit defaults to 32s. Reserve time for both
        # Telegram delivery and fallback. Each HTTP attempt has its own ceiling.
        try:
            total = max(12.0, min(75.0, float(os.getenv('BE_COGNITIVE_TOTAL_TIMEOUT', '32'))))
        except ValueError:
            total = 32.0
        per = max(5.0, min(18.0, (total - 5.0) / len(available) - 0.4))
        attempted = []
        for provider in available:
            async with self.lock:
                if self.daily_total >= self.soft_limit:
                    await self._report_safe('MG112 AI | status=local_daily_limit')
                    return None
                self.daily_total += 1
            begin = time.monotonic()
            try:
                result, model = await asyncio.wait_for(
                    self._complete_with_continuations(provider, kind, system, prompt, max_tokens),
                    timeout=per,
                )
                if not isinstance(result, str) or not result.strip():
                    raise ProviderError('empty_completion')
                self.counts[provider] = self.counts.get(provider, 0) + 1
                await self._report_safe('MG112 AI | provider=%s status=ok elapsed_ms=%d' %
                                        (provider, int((time.monotonic()-begin)*1000)))
                return Completion(result.strip(), provider, model, time.monotonic()-begin)
            except asyncio.CancelledError:
                raise
            except (asyncio.TimeoutError, httpx.TimeoutException):
                code = 'timeout'
                self.cooldown[provider] = time.monotonic() + 25
            except ProviderError as error:
                code = error.code
                if code == 'content_restricted':
                    # Respect provider's explicit refusal, not a signal to route
                    # through another provider to circumvent safeguards.
                    await self._report_safe('MG112 AI | provider=%s status=content_restricted' % provider)
                    return None
                if code in ('http_401', 'http_403', 'not_free_model'):
                    cooldown = 3600
                elif code == 'http_404':
                    cooldown = 120  # MG101 has already attempted discovery
                elif code == 'http_429':
                    cooldown = max(60.0, error.retry_after)
                else:
                    cooldown = max(15.0, min(90.0, self.c.provider_cooldown))
                self.cooldown[provider] = time.monotonic() + cooldown
            except httpx.RequestError:
                code = 'network_error'
                self.cooldown[provider] = time.monotonic() + 20
            except Exception as error:
                code = 'internal_' + type(error).__name__
                self.cooldown[provider] = time.monotonic() + 40
            attempted.append(provider + ':' + code)
            await self._report_safe('MG112 AI | provider=%s status=%s next=continue' % (provider, code))
        # Single, structural failure line; never include query/keys/model content.
        await self._report_safe('MG112 AI | status=exhausted attempts=%s' % ','.join(attempted))
        return None
