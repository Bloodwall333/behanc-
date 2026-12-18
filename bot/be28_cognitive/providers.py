"""No-SDK, free-model-only AI transport with strict HTTP validation."""
from __future__ import annotations
import asyncio
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from email.utils import parsedate_to_datetime
import logging
from dataclasses import dataclass
from typing import Callable, Awaitable
import os
import re
import httpx
from .config import Config

class ProviderError(Exception):
    def __init__(self, code: str, retry_after: float = 0, *, partial: str = '', model: str = ''):
        super().__init__(code)
        self.code=code
        self.retry_after=retry_after
        # Partial output remains internal; never publish it or put it in logs.
        self.partial=partial
        self.model=model

@dataclass
class Completion:
    text: str
    provider: str
    model: str
    elapsed: float


def check_json_response(response: httpx.Response) -> dict:
    if response.status_code >= 400:
        # Retry-After may be a number of seconds OR an RFC 7231 HTTP date.
        # Do not raise while parsing error metadata: the provider fallback
        # must remain functional even for malformed headers.
        hdr=response.headers.get('retry-after','').strip()
        delay=0.0
        if hdr:
            try:
                delay=float(hdr)
            except (ValueError, OverflowError):
                try:
                    deadline=parsedate_to_datetime(hdr)
                    if deadline.tzinfo is None:
                        deadline=deadline.replace(tzinfo=timezone.utc)
                    delay=(deadline.astimezone(timezone.utc)-datetime.now(timezone.utc)).total_seconds()
                except (ValueError, TypeError, OverflowError, IndexError):
                    delay=0.0
        # Guard NaN and infinite values as well.
        if not (0.0 <= delay <= 3600.0):
            delay=3600.0 if delay > 3600 else 0.0
        raise ProviderError(f'http_{response.status_code}', delay)
    if 'json' not in response.headers.get('content-type','').lower():
        raise ProviderError('invalid_content_type')
    try:
        obj=response.json()
    except (ValueError,UnicodeDecodeError) as exc:
        raise ProviderError('invalid_json') from exc
    if not isinstance(obj,dict): raise ProviderError('invalid_json_schema')
    return obj


class AIRouter:
    def __init__(self,config:Config,http:httpx.AsyncClient, report:Callable[[str],Awaitable[None]]):
        self.c=config
        self.http=http
        self.report=report
        self.cooldown:dict[str,float]={}
        self.counts:dict[str,int]={}
        self.daily_total=0
        self.day_key=''
        self.lock=asyncio.Lock()
        try:
            value=int(os.getenv('AI_SOFT_LIMIT_DAILY','400'))
        except (ValueError,OverflowError):
            value=400
        self.soft_limit=max(1,min(5000,value))
        self.last_failure=''
        self.pause_until=0.0
        self.pause_reported_day=''
        self.provider_pause_reported={}

    @staticmethod
    def resumed_at(timestamp):
        """Format a quota-reset estimate even when Termux has no tzdata.

        Bahia currently uses UTC-03:00 year round. Missing timezone files
        must never turn a provider's HTTP 429 into an unhandled exception.
        """
        try:
            utc=datetime.fromtimestamp(float(timestamp),timezone.utc)
        except (ValueError,TypeError,OverflowError,OSError):
            return 'time unavailable (UTC)'
        try:
            local=utc.astimezone(ZoneInfo('America/Bahia'))
        except (ZoneInfoNotFoundError,ModuleNotFoundError,ImportError,OSError):
            local=utc.astimezone(timezone(timedelta(hours=-3)))
        return local.strftime('%d/%m/%Y at %H:%M:%S (Bahia)')

    async def _report_safe(self, event: str) -> None:
        """Telemetry failure must not disable AI fallback or response delivery."""
        try:
            await self.report(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.getLogger('ccg').warning(
                'AI telemetry failed: %s',type(exc).__name__)


    async def proactive_pause(self):
        now=time.time()
        if self.pause_until>now:return True
        day=datetime.now(timezone.utc).strftime('%Y-%m-%d')
        async with self.lock:
            if self.day_key!=day:
                self.day_key=day;self.daily_total=0;self.pause_reported_day='';self.pause_until=0.0
            if self.daily_total<self.soft_limit:return False
            tomorrow=datetime.now(timezone.utc).date()+timedelta(days=1)
            self.pause_until=datetime.combine(tomorrow,datetime.min.time(),timezone.utc).timestamp()
            if self.pause_reported_day!=day:
                self.pause_reported_day=day
                await self._report_safe(f'AI PAUSE | local limit {self.daily_total}/{self.soft_limit} calls | resumes {self.resumed_at(self.pause_until)}')
            return True


    def routes(self,kind):
        return {'technical':self.c.route_technical,'research':self.c.route_research,'debate':self.c.route_debate}.get(kind,self.c.route_chat)

    async def available(self):
        return [p for p in self.c.providers() if time.monotonic()>=self.cooldown.get(p,0)]

    @staticmethod
    def _merge_partials(previous: str, continuation: str) -> str:
        """Join plain continuation; remove echoed overlap and redundant fences."""
        previous=previous or ''
        continuation=continuation or ''
        if not previous:return continuation
        if not continuation:return previous
        # A provider may start its continuation with another Markdown opener.
        if previous.count('```') % 2 == 1:
            continuation=re.sub(r'^\s*```[a-zA-Z0-9_.+-]*\s*\n', '', continuation, count=1)
        # Recover common echoed suffixes without dropping Python characters.
        for n in range(min(350,len(previous),len(continuation)),19,-1):
            if previous[-n:]==continuation[:n]:
                return previous+continuation[n:]
        # Source-code fragments can split in the middle of a line.
        return previous+continuation

    @staticmethod
    def _continuation_prompt(original: str, partial: str) -> str:
        """Request continuation, not regeneration. Bound history to protect context."""
        return (
            'The previous answer was cut off by the output token limit. '
            'Continue EXACTLY from the last character of the prior answer. '
            'Do not repeat any existing line. Do not open a new Markdown fence. '
            'If a code fence remains open, finish its Python code, close it with ``` '
            'and stop. No preamble or apology.\n'
            'ORIGINAL TASK (summary excerpt):\n'+original[:650]+'\n'
            'PRIOR ANSWER TAIL (context only, DO NOT REPEAT):\n'+partial[-2600:]+'\n'
            'NOW WRITE ONLY THE MISSING CONTINUATION:'
        )

    async def _complete_with_continuations(self, provider: str, kind: str, system: str,
                                            prompt: str, tokens: int|None):
        """Resume bounded code generations on the same provider before fallback."""
        combined=''
        max_parts=max(1,min(4,int(os.getenv('CODE_CONTINUATION_PARTS','3')))) if kind=='technical' else 1
        for part in range(max_parts):
            query=prompt if part==0 else self._continuation_prompt(prompt,combined)
            if part:
                # Continuations consume quota independently and obey the same cap.
                async with self.lock:
                    if self.daily_total>=self.soft_limit:
                        raise ProviderError('local_daily_limit')
                    self.daily_total+=1
            try:
                piece,model=await self._call(provider,system,query,max_tokens=tokens)
                combined=self._merge_partials(combined,piece)
                if part:
                    await self._report_safe(f'AI CONTINUATION | provider={provider} part={part+1} status=complete chars={len(combined)}')
                return combined,model
            except ProviderError as exc:
                if exc.code!='output_truncated' or part>=max_parts-1 or not exc.partial:
                    if exc.code=='output_truncated':
                        await self._report_safe(f'AI CONTINUATION | provider={provider} status=exhausted parts={part+1} chars={len(combined)+len(exc.partial)}')
                    raise
                combined=self._merge_partials(combined,exc.partial)
                if len(combined)>18000:
                    raise ProviderError('output_too_large')
                await self._report_safe(f'AI CONTINUATION | provider={provider} part={part+1} status=truncated chars={len(combined)}')
        raise ProviderError('output_truncated')

    async def complete(self,kind:str,system:str,prompt:str, max_tokens:int|None=None)->Completion|None:
        if await self.proactive_pause():return None
        for provider in self.routes(kind):
            key=getattr(self.c,provider+'_key','')
            if not key or time.monotonic()<self.cooldown.get(provider,0): continue
            async with self.lock:
                # Conservative, independent hard budget; all costs must stay on the provider's free plan.
                if self.daily_total>=self.soft_limit:
                    await self._report_safe('AI LIMIT | local daily request ceiling reached')
                    return None
                self.daily_total+=1
            started=time.monotonic()
            try:
                answer,model=await self._complete_with_continuations(provider,kind,system,prompt,max_tokens)
                answer=answer.strip()
                if not answer: raise ProviderError('empty_completion')
                dt=time.monotonic()-started
                self.counts[provider]=self.counts.get(provider,0)+1
                await self._report_safe(f'AI REQUEST | provider={provider} model={model} task={kind} status=ok elapsed={dt:.1f}s')
                return Completion(answer,provider,model,dt)
            except ProviderError as exc:
                cooldown=3600 if exc.code in ('http_401','http_403','http_404','not_free_model') else (
                    max(5.0,exc.retry_after) if exc.code in ('empty_completion','output_truncated','content_restricted','invalid_response')
                    else max(self.c.provider_cooldown,exc.retry_after))
                self.cooldown[provider]=time.monotonic()+cooldown
                if exc.code=='http_429':
                    next_time=time.time()+cooldown
                    if self.provider_pause_reported.get(provider,0)<time.time():
                        self.provider_pause_reported[provider]=next_time
                        await self._report_safe(f'AI QUOTA | provider={provider} | resumes about {self.resumed_at(next_time)} | estimate from Retry-After or local cooldown')
                await self._report_safe(f'AI REQUEST | provider={provider} task={kind} status={exc.code} cooldown={int(cooldown)}s')
            except (httpx.RequestError,asyncio.TimeoutError) as exc:
                self.cooldown[provider]=time.monotonic()+self.c.provider_cooldown
                await self._report_safe(f'AI REQUEST | provider={provider} task={kind} status=network_{type(exc).__name__}')
            except Exception as exc:
                self.cooldown[provider]=time.monotonic()+self.c.provider_cooldown
                await self._report_safe(f'AI REQUEST | provider={provider} task={kind} status=internal_{type(exc).__name__}')
        return None

    async def _post_json(self,url:str,payload:dict,headers:dict)->dict:
        try:
            r=await self.http.post(url,json=payload,headers=headers,timeout=self.c.ai_timeout)
            return check_json_response(r)
        except httpx.TimeoutException as e: raise ProviderError('timeout') from e

    async def _call(self,provider:str,system:str,prompt:str,max_tokens:int|None=None)->tuple[str,str]:
        output_tokens=max(64,min(6144,int(max_tokens or self.c.max_ai_tokens)))
        if provider=='gemini':
            model=self.c.gemini_model
            url=f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent'
            obj=await self._post_json(url,{
                'systemInstruction': {'parts':[{'text':system}]},
                'contents':[{'role':'user','parts':[{'text':prompt}]}],
                'generationConfig':dict({'maxOutputTokens':output_tokens,'temperature':0.45},**({'thinkingConfig': {'thinkingLevel': 'minimal' if 'flash-lite' in model else 'low'}} if model.startswith('gemini-3') else {}))
            },{'x-goog-api-key':self.c.gemini_key})
            try:
                candidate=obj['candidates'][0]
                finish=str(candidate.get('finishReason') or '').upper()
                if finish in ('SAFETY','PROHIBITED_CONTENT','SPII','BLOCKLIST'):
                    raise ProviderError('content_restricted')
                parts=candidate['content']['parts']
                result='\n'.join(p['text'] for p in parts if isinstance(p,dict) and
                                 not p.get('thought',False) and isinstance(p.get('text'),str))
                if finish=='MAX_TOKENS':raise ProviderError('output_truncated',partial=result,model=model)
            except (KeyError,IndexError,TypeError) as exc: raise ProviderError('invalid_response') from exc
            return result,model
        if provider=='groq':
            model=self.c.groq_model
            url='https://api.groq.com/openai/v1/chat/completions'
            key=self.c.groq_key
        elif provider=='xai':
            model=self.c.xai_model
            url='https://api.x.ai/v1/chat/completions'
            key=self.c.xai_key
        else:
            model=self.c.openrouter_model
            # Hard guard against accidentally selecting a billed OpenRouter model.
            if model!='openrouter/free' and not model.endswith(':free'): raise ProviderError('not_free_model')
            url='https://openrouter.ai/api/v1/chat/completions'
            key=self.c.openrouter_key
        payload={'model':model,'messages':[{'role':'system','content':system},{'role':'user','content':prompt}],
                 'max_tokens':output_tokens,'temperature':0.3,'stream':False}
        if provider=='groq':
            payload['max_completion_tokens']=payload.pop('max_tokens')
            if model.startswith('openai/gpt-oss-'):
                payload['reasoning_effort']='low'
                payload['include_reasoning']=False
        obj=await self._post_json(url,payload,{'Authorization':f'Bearer {key}'})
        try:
            choice=obj['choices'][0]
            finish=str(choice.get('finish_reason') or '').lower()
            if finish=='content_filter':raise ProviderError('content_restricted')
            val=choice['message'].get('content')
            if val is not None and not isinstance(val,str): raise ProviderError('invalid_response')
            actual_model=str(obj.get('model') or model)
            if finish=='length':raise ProviderError('output_truncated',partial=val or '',model=actual_model)
            if val is None or not val.strip():raise ProviderError('empty_completion')
            return val,actual_model
        except (KeyError,IndexError,TypeError) as exc: raise ProviderError('invalid_response') from exc
