"""Local language detection and lossless, XML-byte-bounded text segmentation."""
from __future__ import annotations
from collections import Counter
import html
import re
import unicodedata

# Known Edge voice names. Other languages use the live Edge voice catalog.
VOICES = {
    'af':'af-ZA-AdriNeural', 'am':'am-ET-MekdesNeural', 'ar':'ar-EG-SalmaNeural',
    'az':'az-AZ-BanuNeural', 'bg':'bg-BG-KalinaNeural', 'bn':'bn-BD-NabanitaNeural',
    'bs':'bs-BA-VesnaNeural', 'ca':'ca-ES-JoanaNeural', 'cs':'cs-CZ-VlastaNeural',
    'cy':'cy-GB-NiaNeural', 'da':'da-DK-ChristelNeural', 'de':'de-DE-KatjaNeural',
    'el':'el-GR-AthinaNeural', 'en':'en-US-EmmaMultilingualNeural',
    'es':'es-ES-ElviraNeural', 'et':'et-EE-AnuNeural', 'eu':'eu-ES-AinhoaNeural',
    'fa':'fa-IR-DilaraNeural', 'fi':'fi-FI-NooraNeural', 'fil':'fil-PH-BlessicaNeural',
    'fr':'fr-FR-DeniseNeural', 'ga':'ga-IE-OrlaNeural', 'gl':'gl-ES-SabelaNeural',
    'gu':'gu-IN-DhwaniNeural', 'he':'he-IL-HilaNeural', 'hi':'hi-IN-SwaraNeural',
    'hr':'hr-HR-GabrijelaNeural', 'hu':'hu-HU-NoemiNeural', 'hy':'hy-AM-AnahitNeural',
    'id':'id-ID-GadisNeural', 'is':'is-IS-GudrunNeural', 'it':'it-IT-ElsaNeural',
    'ja':'ja-JP-NanamiNeural', 'jv':'jv-ID-SitiNeural', 'ka':'ka-GE-EkaNeural',
    'kk':'kk-KZ-AigulNeural', 'km':'km-KH-SreymomNeural', 'kn':'kn-IN-SapnaNeural',
    'ko':'ko-KR-SunHiNeural', 'lo':'lo-LA-KeomanyNeural', 'lt':'lt-LT-OnaNeural',
    'lv':'lv-LV-EveritaNeural', 'mk':'mk-MK-MarijaNeural', 'ml':'ml-IN-SobhanaNeural',
    'mn':'mn-MN-YesuiNeural', 'mr':'mr-IN-AarohiNeural', 'ms':'ms-MY-YasminNeural',
    'mt':'mt-MT-GraceNeural', 'my':'my-MM-NilarNeural', 'nb':'nb-NO-PernilleNeural',
    'ne':'ne-NP-HemkalaNeural', 'nl':'nl-NL-ColetteNeural', 'pl':'pl-PL-ZofiaNeural',
    'ps':'ps-AF-LatifaNeural', 'pt':'pt-BR-FranciscaNeural', 'ro':'ro-RO-AlinaNeural',
    'ru':'ru-RU-SvetlanaNeural', 'si':'si-LK-ThiliniNeural', 'sk':'sk-SK-ViktoriaNeural',
    'sl':'sl-SI-PetraNeural', 'so':'so-SO-UbaxNeural', 'sq':'sq-AL-AnilaNeural',
    'sr':'sr-RS-SophieNeural', 'su':'su-ID-TutiNeural', 'sv':'sv-SE-SofieNeural',
    'sw':'sw-KE-ZuriNeural', 'ta':'ta-IN-PallaviNeural', 'te':'te-IN-ShrutiNeural',
    'th':'th-TH-PremwadeeNeural', 'tr':'tr-TR-EmelNeural', 'uk':'uk-UA-PolinaNeural',
    'ur':'ur-PK-UzmaNeural', 'uz':'uz-UZ-MadinaNeural', 'vi':'vi-VN-HoaiMyNeural',
    'zh':'zh-CN-XiaoxiaoNeural', 'zh-tw':'zh-TW-HsiaoChenNeural',
    'zu':'zu-ZA-ThandoNeural',
}
ALIASES = {'no':'nb', 'tl':'fil', 'iw':'he', 'in':'id', 'zh-cn':'zh', 'zh-hans':'zh',
           'zh-hant':'zh-tw', 'zh-tw':'zh-tw', 'pt-br':'pt', 'pt-pt':'pt'}
ALTERNATES = {'pt':'pt-BR-AntonioNeural','en':'en-US-AriaNeural',
    'es':'es-ES-AlvaroNeural','fr':'fr-FR-HenriNeural','de':'de-DE-ConradNeural',
    'it':'it-IT-DiegoNeural','ru':'ru-RU-DmitryNeural','ja':'ja-JP-KeitaNeural',
    'zh':'zh-CN-YunxiNeural','ko':'ko-KR-InJoonNeural','ar':'ar-EG-ShakirNeural',
    'hi':'hi-IN-MadhurNeural','tr':'tr-TR-AhmetNeural','uk':'uk-UA-OstapNeural'}
# Unambiguous scripts missing from langdetect's 55-language model.
SCRIPTS = (
    (0x3040,0x30ff,'ja'), (0xac00,0xd7af,'ko'), (0x1100,0x11ff,'ko'),
    (0x0e00,0x0e7f,'th'), (0x0e80,0x0eff,'lo'), (0x1780,0x17ff,'km'),
    (0x1000,0x109f,'my'), (0x10a0,0x10ff,'ka'), (0x0530,0x058f,'hy'),
    (0x0590,0x05ff,'he'), (0x0980,0x09ff,'bn'), (0x0a80,0x0aff,'gu'),
    (0x0b80,0x0bff,'ta'), (0x0c00,0x0c7f,'te'), (0x0c80,0x0cff,'kn'),
    (0x0d00,0x0d7f,'ml'), (0x0d80,0x0dff,'si'), (0x1200,0x137f,'am'),
)
_factory = None


def canonical(code):
    value = str(code or '').strip().lower().replace('_','-')
    return ALIASES.get(value, value.split('-')[0])


def clean_text(value):
    # Preserve literal markup, accents, punctuation and all spoken words.
    # XML-incompatible controls cannot be sent to the synthesis endpoint.
    return ''.join(c for c in str(value or '') if c in '\n\r\t' or
                   (ord(c)>=32 and not 0xd800<=ord(c)<=0xdfff and ord(c) not in (0xfffe,0xffff))).strip()


def script_language(text):
    counts = Counter()
    for char in text:
        code = ord(char)
        for low,high,language in SCRIPTS:
            if low<=code<=high:
                counts[language] += 1
                break
    return counts.most_common(1)[0][0] if counts else ''


def detect_language(text, hint='pt'):
    scripted = script_language(text)
    if scripted:
        return scripted
    letters = ''.join(c for c in text if c.isalpha())
    if not letters:
        return canonical(hint) or 'pt'
    # Statistical detectors have very little evidence for one-word greetings.
    short = unicodedata.normalize('NFC', letters).casefold()
    if len(text.split())<=3:
        for language, words in (
            ('en',{'hello','hi','thanks','thankyou','okay','okidc','goodmorning','goodnight'}),
            ('pt',{'oi','olá','ola','obrigado','obrigada','bomdia','boanoite'}),
            ('fr',{'bonjour','bonsoir','merci'}), ('es',{'hola','gracias','buenosdías'}),
            ('it',{'ciao','grazie'}), ('de',{'hallo','danke','gutenmorgen'})):
            if short in words:
                return language
    global _factory
    from langdetect import DetectorFactory, LangDetectException
    from langdetect.detector_factory import PROFILES_DIRECTORY
    if _factory is None:
        _factory = DetectorFactory()
        _factory.seed = 0
        _factory.load_profile(PROFILES_DIRECTORY)
    try:
        detector = _factory.create()
        detector.append(text)
        choices = detector.get_probabilities()
        if choices:
            return canonical(choices[0].lang)
    except LangDetectException:
        pass
    return canonical(hint) or 'pt'


def split_text(text, maximum=1800):
    """Every character survives; even unbroken escaped UTF-8 stays below limit."""
    if maximum<8:
        raise ValueError('chunk limit too small')
    start, n = 0, len(text)
    while start<n:
        end, size, soft = start, 0, None
        while end<n:
            char = text[end]
            cost = len(html.escape(char, quote=False).encode('utf-8'))
            if size+cost>maximum:
                break
            size += cost
            end += 1
            if char.isspace() and size>=maximum//2:
                soft = end
        if end==start:
            raise ValueError('character exceeds chunk limit')
        if end<n and soft is not None:
            end = soft
        yield text[start:end]
        start = end


def plan(text, hint='pt'):
    whole = detect_language(text, hint)
    # Sentence/paragraph boundaries allow different languages in one message.
    sentences = re.split(r'(?<=[.!?。！？])(?=\s)|(?<=\n)', text)
    result = []
    for sentence in sentences:
        if not sentence.strip():
            if result:
                language, previous = result[-1]
                result[-1] = (language, previous+sentence)
            continue
        language = detect_language(sentence, whole) if sum(c.isalpha() for c in sentence)>=8 else (script_language(sentence) or whole)
        if result and result[-1][0]==language:
            language, previous = result.pop()
            sentence = previous+sentence
        result.append((language,sentence))
    return [(language,part) for language,sentence in result for part in split_text(sentence)]
