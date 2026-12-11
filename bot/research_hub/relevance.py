"""Deterministic, explainable relevance gate for topic-specific news searches.

No LLM, background user profiling or unbounded crawling. The user-supplied
subject and event must both be supported by the headline and/or lead.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata

STOP = frozenset('a o as os um uma uns umas de da do das dos e ou em no na nos nas por para com sem sobre noticias noticia ultimas ultima ultimos ultimo recente recentes latest news about on the and for que qual quando onde como brasil brasileira brasileiro hoje ontem amanha atual atualizacao'.split())
EVENTS = {
    'release': frozenset('soltura solto solta soltos soltas soltar liberdade libertacao libertado libertada liberado liberada liberacao habeas corpus revogacao relaxamento desencarceramento domiciliar release released freed bail'.split()),
    'arrest': frozenset('prisao preso presa presos presas prisões prisoes detido detida detencao prender encarcerado cadeia arrest arrested jailed'.split()),
    'death': frozenset('morte morreu morre falecimento obito assassinato assassinado falecido morto morta dead death died killed'.split()),
    'election': frozenset('eleicao eleicoes eleito eleita eleitoral voto votacao urnas venceu vitoria candidatura election elections elected vote voting'.split()),
    'lawsuit': frozenset('processo julgamento tribunal denuncia denunciado condenado condenacao absolvido absolvida sentenca sentenciado lawsuit trial convicted acquitted'.split()),
    'resignation': frozenset('renuncia renunciou demissao demitido demitida desligamento afastamento exoneracao resignation resign fired dismissed'.split()),
}
# Related terms are relevant context only; arrest alone must not satisfy 'soltura'.
RELEASE_PHRASES = ('habeas corpus', 'prisao domiciliar', 'revogar prisao', 'revogacao da prisao', 'deixar a prisao', 'sair da prisao', 'pedido de liberdade', 'pedido de soltura', 'liberdade provisoria', 'libertado da prisao')


def normalize(value):
    folded = unicodedata.normalize('NFKD', str(value or '').casefold())
    return ' '.join(re.findall(r'[a-z0-9]+', ''.join(c for c in folded if not unicodedata.combining(c))))


def tokens(value):
    return normalize(value).split()


@dataclass(frozen=True)
class Topic:
    query: str
    anchors: tuple[str, ...]
    event: str = ''
    event_terms: tuple[str, ...] = ()
    phrase: str = ''


def interpret(query):
    words = [w for w in tokens(query) if w not in STOP]
    event = ''
    for key, variants in EVENTS.items():
        if any(w in variants for w in words) or (key == 'release' and any(p in normalize(query) for p in RELEASE_PHRASES)):
            event = key
            break
    event_terms = EVENTS[event] if event else frozenset()
    anchors = [w for w in words if w not in event_terms]
    # 'de Daniel Vorcaro' should remain a specific identity. There is no global
    # synonym expansion of names: 'Vorcaro' must appear in the story's headline.
    anchors = list(dict.fromkeys(anchors))
    if not anchors:
        anchors = list(dict.fromkeys(words))
        event = ''
    return Topic(query=query, anchors=tuple(anchors), event=event,
                 event_terms=tuple(event_terms), phrase=' '.join(anchors))


def score_article(topic, article):
    """Return score and reason. score=0 means the document is not on topic."""
    title = normalize(article.get('title', ''))
    summary = normalize(article.get('summary', ''))[:1800]
    full = title + ' ' + summary
    title_words, all_words = set(title.split()), set(full.split())
    anchors = topic.anchors
    if not anchors:
        return 0, 'empty_topic'
    title_hits = sum(a in title_words for a in anchors)
    all_hits = sum(a in all_words for a in anchors)
    if not all_hits:
        return 0, 'subject_absent'
    if len(anchors) == 1:
        if title_hits != 1:
            return 0, 'subject_missing_from_headline'
    elif len(anchors) == 2:
        if title_hits == 0 or all_hits != 2:
            return 0, 'named_subject_not_established'
        # Named-person searches must be anchored in the headline, not a passing
        # reference in an unrelated economics or political article.
        if len(anchors[0]) >= 3 and len(anchors[-1]) >= 4 and anchors[-1] not in title_words:
            return 0, 'primary_name_not_in_headline'
    else:
        # More complex topics should not match on a single generic word.
        if title_hits == 0 or all_hits < max(2, (len(anchors) + 1)//2):
            return 0, 'insufficient_subject_overlap'
    score = 20 + 25 * title_hits + 12 * (all_hits - title_hits)
    if topic.phrase and topic.phrase in title:
        score += 45
    elif topic.phrase and topic.phrase in full:
        score += 18
    if topic.event:
        event_words = set(topic.event_terms)
        event_hit_title = bool(title_words & event_words)
        event_hit_body = bool(all_words & event_words)
        phrase_hit_title = topic.event == 'release' and any(p in title for p in RELEASE_PHRASES)
        phrase_hit_body = topic.event == 'release' and any(p in full for p in RELEASE_PHRASES)
        if not (event_hit_body or phrase_hit_body):
            return 0, 'requested_event_not_covered'
        if not (event_hit_title or phrase_hit_title):
            # An entity in title, plus event in the lead excerpt, is acceptable.
            # Do not rank as highly as a headline explicitly about that event.
            score += 5
        else:
            score += 40
    if len(anchors) >= 2 and title_hits == len(anchors):
        score += 25
    return score, 'relevant'


def search_phrase(topic):
    """Prefer search-engine constraints when an explicit entity/event was given."""
    if topic.event and topic.anchors:
        exact = ' '.join(topic.anchors[:4])
        synonyms = {
            'release': 'soltura OR solto OR liberdade OR "habeas corpus"',
            'arrest': 'prisão OR preso OR detido',
            'death': 'morte OR morreu OR falecimento',
            'election': 'eleição OR eleições OR votação',
            'lawsuit': 'julgamento OR processo OR condenado',
            'resignation': 'demissão OR afastamento OR renúncia',
        }
        return '"' + exact + '" (' + synonyms[topic.event] + ')'
    return topic.query
