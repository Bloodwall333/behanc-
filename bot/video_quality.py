"""Strict, deterministic editorial filters for short-form posts.

A keyword score is NOT a perceptual quality measurement. It rejects obviously
unrelated search results and requires operator approval for creator submissions.
"""
import re
import unicodedata
from datetime import datetime, timezone

EDIT_THEMES = (
    ('Thomas Shelby / Peaky Blinders', r'\b(?:thomas\s+shelby|peaky\s+blinders|arthur\s+shelby)\b', 'Thomas Shelby Peaky Blinders edit shorts'),
    ('Batman', r'\b(?:batman|bruce\s+wayne|dark\s+knight)\b', 'The Batman Bruce Wayne edit 4k shorts'),
    ('Patrick Bateman', r'\b(?:patrick\s+bateman|american\s+psycho)\b', 'Patrick Bateman American Psycho edit shorts'),
    ('Cristiano Ronaldo', r'\b(?:cristiano|ronaldo|cr7)\b', 'Cristiano Ronaldo football edit shorts'),
    ('Lionel Messi', r'\b(?:lionel\s+messi|\bmessi\b)\b', 'Lionel Messi cinematic edit shorts'),
    ('Neymar', r'\bneymar\b', 'Neymar football velocity edit shorts'),
    ('Baki', r'\b(?:baki|hanma|yujiro)\b', 'Baki Hanma anime edit shorts'),
    ('Black Clover', r'\b(?:black\s+clover|asta|yuno)\b', 'Black Clover Asta anime edit shorts'),
    ('La Casa de Papel', r'\b(?:la\s+casa\s+de\s+papel|money\s+heist|berlin|andres\s+de\s+fonollosa)\b', 'La Casa de Papel Berlin edit shorts'),
    ('Breaking Bad', r'\b(?:breaking\s+bad|walter\s+white|jesse\s+pinkman|heisenberg)\b', 'Breaking Bad Walter White cinematic edit shorts'),
    ('Game of Thrones', r'\b(?:game\s+of\s+thrones|jon\s+snow|daenerys|house\s+of\s+the\s+dragon)\b', 'Game of Thrones edit shorts'),
    ('Marvel', r'\b(?:iron\s+man|tony\s+stark|spider\s*man|thor|avengers|marvel)\b', 'Marvel Avengers cinematic edit shorts'),
    ('Formula 1', r'\b(?:formula\s*(?:1|one)|\bf1\b|verstappen|hamilton|leclerc|senna)\b', 'Formula 1 Verstappen F1 edit shorts'),
    ('UFC', r'\b(?:ufc|mma|mcgregor|khabib|pereira|adesanya|topuria)\b', 'UFC MMA cinematic fight edit shorts'),
    ('NBA', r'\b(?:nba|basketball|lebron|curry|jordan|kobe)\b', 'NBA basketball cinematic edit shorts'),
    ('Cars', r'\b(?:bmw|porsche|ferrari|lamborghini|skyline|supra|mercedes|audi)\b', 'Porsche BMW cinematic car edit shorts'),
    ('Gaming', r'\b(?:gta\s*(?:5|v|6|vi)|red\s+dead|cyberpunk\s*2077|call\s+of\s+duty|forza)\b', 'Cyberpunk 2077 gaming cinematic edit shorts'),
    ('Football', r'\b(?:football|futebol|soccer|vinicius|mbappe|haaland|bellingham)\b', 'football skills cinematic montage edit shorts'),
)
EDIT_MARKERS = re.compile(r'\b(?:edit|edits|edited|amv|mmv|velocity|montage|cinematic|fanmade|fan\s+edit|transition|remaster)\b', re.I)
REJECT = re.compile(
    r'\b(?:tutorial|how\s+to|how\s+i|preset|template|capcut\s+template|edit\s+pack|project\s+file|'
    r'compilation|reaction|reacts?|explained|walkthrough|guide|lesson|free\s+download|'
    r'greenscreen|green\s+screen|subscribe|full\s+movie|full\s+episode|'
    r'prank|funny\s+moments|shitpost|meme|memes|try\s+not\s+to\s+laugh|'
    r'comparison|ranking|top\s+10|clips?\s+for\s+edits|edit\s+audio|'
    r'before\s+and\s+after|reupload|watermark)\b', re.I)
NEWS_MARKERS = re.compile(
    r'\b(?:news|breaking\s+news|report|update|coverage|briefing|noticias?|'
    r'cybersecurity|ransomware|breach|vulnerability|malware|hackers?|'
    r'technology|tecnologia|inteligencia\s+artificial|artificial\s+intelligence|'
    r'cyberattack|ataque|global|world|mundo|security|ciencia|science|'
    r'election|eleicao|crise|crisis|economy|economia|politics|politica)\b', re.I)

def normalized(text):
    text = unicodedata.normalize('NFKD', str(text).casefold())
    return ''.join(c for c in text if not unicodedata.combining(c))


def edit_quality(title):
    """Return 0 for irrelevant/hype/tutorial videos. Positive means editorial fit."""
    t = normalized(title)
    if not 8 <= len(t) <= 190 or REJECT.search(t) or not EDIT_MARKERS.search(t):
        return 0
    matched = [topic for topic in EDIT_THEMES if re.search(topic[1], t, re.I)]
    if not matched:
        return 0
    score = 75 + (10 if re.search(r'\b(?:4k|1080p|after\s+effects|alight\s+motion|velocity)\b', t) else 0)
    # Scores express title suitability, not actual visual quality.
    return min(95, score + (4 if re.search(r'\b(?:cinematic|amv|montage)\b', t) else 0))


def news_quality(title, *, uploaded=None, maximum_age_days=14):
    t = normalized(title)
    if not 12 <= len(t) <= 190 or REJECT.search(t) or not NEWS_MARKERS.search(t):
        return 0
    if uploaded:
        try:
            date = datetime.strptime(str(uploaded)[:8], '%Y%m%d').replace(tzinfo=timezone.utc)
            days = (datetime.now(timezone.utc)-date).total_seconds()/86400
            if days > maximum_age_days or days < -2:
                return 0
        except (ValueError, TypeError):
            pass
    return 82


def headline_terms(title):
    """Distinctive words needed to relate a discovered video to an RSS headline."""
    stop = {'about','after','before','with','amid','from','this','that','into','their','over','under',
            'para','sobre','entre','pela','pelos','mais','após','apos','novo','novas','ainda','news',
            'says','said','will','have','onde','quando','world','today','video','report','update'}
    return [w for w in dict.fromkeys(re.findall(r'[a-z0-9]{4,}', normalized(title))) if w not in stop][:10]


def news_matches_headline(video_title, headline, *, min_shared=2):
    words = headline_terms(headline)
    if len(words) < min_shared:
        return False
    target = set(re.findall(r'[a-z0-9]{4,}', normalized(video_title)))
    return len(set(words) & target) >= min_shared
