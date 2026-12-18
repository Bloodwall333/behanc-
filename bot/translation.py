"""Portuguese translation with bounded requests and a persistent text-only cache."""
import asyncio
import hashlib
import html
import re
import time
from langdetect import detect, DetectorFactory, LangDetectException
from .web import SourceUnavailable

DetectorFactory.seed = 0

def clean(value):
    text = html.unescape(re.sub(r'<[^>]+>', '', str(value or '')))
    text = re.sub(r'[\U0001F000-\U0001FAFF\u2600-\u27BF\ufe0f\u200d]', '', text)
    return re.sub(r'\s+', ' ', text).replace('\u2014', ', ').strip()

def language(text):
    try: return detect(text)
    except LangDetectException: return 'unknown'

def chunks(text, maximum=450):
    """Keep complete Unicode characters and prefer boundaries between words."""
    current = ''
    for word in text.split():
        if current and len((current + ' ' + word).encode()) > maximum:
            yield current
            current = ''
        if len(word.encode()) > maximum:
            for char in word:
                if len((current + char).encode()) > maximum:
                    yield current
                    current = ''
                current += char
        else:
            current = (current + ' ' + word).strip()
    if current: yield current

class Translator:
    def __init__(self, service, web):
        self.s, self.web = service, web
        self.lock = asyncio.Lock()
        self.last_call = 0
        self.retry_at = 0

    async def to_pt(self, text, source='auto', allow_unchanged=False):
        """Best-effort translation. Never blocks or fails delivery: on any
        error or a slow service, the original text is returned unchanged."""
        try:
            return await asyncio.wait_for(self._to_pt_strict(text, source, allow_unchanged), 4)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.retry_at = max(self.retry_at, time.time() + 120)
            return clean(text)

    async def _to_pt_strict(self, text, source='auto', allow_unchanged=False):
        text = clean(text)
        if not text: return ''
        src = source.lower().split('-')[0]
        if src == 'auto': src = language(text)
        if src == 'pt': return text
        if src == 'unknown':
            raise SourceUnavailable('Não foi possível identificar o idioma do conteúdo.')
        if re.fullmatch(r'[\d\s.,%+/:()\-]+', text): return text
        key = hashlib.sha256(f'{src}|pt|{text}'.encode()).hexdigest()
        async with self.lock:
            cached = await self.s.db.query('SELECT translated FROM translation_cache WHERE cache_key=? AND created_at>?', (key, time.time()-30*86400), one=True)
            if cached: return cached['translated']
            if time.time() < self.retry_at:
                raise SourceUnavailable('Tradução temporariamente indisponível; aguardando nova tentativa.')
            result = []
            for part in chunks(text):
                await asyncio.sleep(max(0, .6 - (time.monotonic()-self.last_call)))
                self.last_call = time.monotonic()
                try:
                    value = await self.translate_part(part, src)
                except Exception as exc:
                    self.retry_at = time.time()+60
                    if isinstance(exc, SourceUnavailable): raise
                    raise SourceUnavailable('Falha ao consultar o serviço de tradução.') from exc
                result.append(clean(value))
            translated = ' '.join(result).strip()
            if not translated or (translated.casefold() == text.casefold() and not allow_unchanged and len(text.split()) >= 4):
                raise SourceUnavailable('O serviço não forneceu uma tradução válida para português.')
            await self.s.db.execute('INSERT OR REPLACE INTO translation_cache VALUES(?,?,?)', (key, translated, time.time()))
            return translated

    async def translate_part(self, part, source):
        cfg = self.s.config
        if cfg.libretranslate_url:
            payload = {'q':part, 'source':source, 'target':'pt', 'format':'text'}
            if cfg.libretranslate_key: payload['api_key'] = cfg.libretranslate_key
            try:
                result = await self.web.json(cfg.libretranslate_url.rstrip('/')+'/translate', method='POST', data=payload)
                if result.get('translatedText'): return result['translatedText']
            except Exception:
                pass
        params = {'q':part, 'langpair':f'{source}|pt'}
        if cfg.translation_email: params['de'] = cfg.translation_email
        result = await self.web.json('https://api.mymemory.translated.net/get', params=params)
        if str(result.get('responseStatus')) != '200' or result.get('quotaFinished'):
            raise SourceUnavailable('O serviço de tradução atingiu o limite ou rejeitou o pedido.')
        translated = result.get('responseData', {}).get('translatedText', '')
        if not translated or 'MYMEMORY WARNING' in translated.upper():
            raise SourceUnavailable('O serviço de tradução está indisponível.')
        return translated
