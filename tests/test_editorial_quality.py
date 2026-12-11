"""Offline tests for the v4 editorial filter (no Telegram or network)."""
from bot.video_quality import (
    EDIT_THEMES, edit_quality, news_quality, news_matches_headline,
    headline_terms,
)


def test_named_fan_edits_are_accepted():
    for title in (
        'Thomas Shelby Peaky Blinders cinematic edit 4K',
        'Cristiano Ronaldo football velocity edit shorts',
        'Patrick Bateman American Psycho cinematic edit',
        'Baki Hanma anime edit shorts',
        'Black Clover Asta AMV edit',
        'Formula 1 Max Verstappen cinematic montage',
    ):
        assert edit_quality(title) >= 75, title


def test_irrelevant_clickbait_is_rejected():
    for title in (
        'funny Batman memes compilation',
        'generic 4k aesthetic wallpaper',
        'how to make a Patrick Bateman edit tutorial',
        'Peaky Blinders edit pack for free download',
        'capcut cinematic preset tutorial',
        'top 10 breaking bad episodes explained',
    ):
        assert edit_quality(title) == 0, title


def test_news_filter_disallows_movie_named_breaking_bad():
    assert news_quality('Breaking Bad cinematic edit') == 0
    assert news_quality('Technology news report on cybersecurity') > 0
    assert news_quality('Celebrity prank funny moments') == 0


def test_news_matches_article_subject():
    headline = 'Space agency launches new lunar probe after months of delays'
    assert len(headline_terms(headline)) >= 3
    assert news_matches_headline('Space agency lunar probe launch report', headline)
    assert not news_matches_headline('Celebrity red carpet video 4K', headline)


def test_every_search_topic_has_subject_anchor():
    assert len(EDIT_THEMES) >= 12
    assert len({q for _, _, q in EDIT_THEMES}) == len(EDIT_THEMES)
