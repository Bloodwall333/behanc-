"""Bounded, opt-in group-call party controls; never creates a second MTProto stream."""
from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import dataclass, field


CHALLENGES = (
    'Name a movie using only three clues. Everyone else guesses.',
    'Describe the song playing with exactly five words.',
    'Each participant suggests a film soundtrack. Vote for one.',
    'In thirty seconds, invent the best title for a fictional album.',
    'Guess the release decade of the next song without searching.',
    'Pick a random letter. Everyone names a film beginning with it.',
    'Describe a famous character without saying their name.',
    'Everyone suggests a cinematic song for the next queue slot.',
    'Try to name five capital cities in fifteen seconds.',
    'Each participant gives one unusual but verifiable science fact.',
    'Guess the genre of the next song from its first ten seconds.',
    'Pitch a completely fictional movie in twenty seconds.',
)

MOODS = {
    'cinematic': 'Soundtracks, sweeping instrumentals and film themes.',
    'focus': 'Instrumental ambient, lo-fi and gentle electronic music.',
    'retro': 'Classic pop, synthwave and throwback playlists.',
    'energy': 'High-energy rock, hip-hop and electronic tracks.',
    'night': 'Downtempo, jazz and quiet late-night music.',
}


@dataclass
class VoteState:
    generation: int
    opened: float
    voters: set[int] = field(default_factory=set)
    item_key: tuple = ()


class Party:
    def __init__(self, service, *, clock=time.monotonic):
        self.s = service
        self.clock = clock
        self._vote = None
        self._last_skip_key = None
        self._lock = asyncio.Lock()
        self._last_challenge = None
        self._mood = 'cinematic'

    def status(self):
        lease = getattr(self.s, 'call_owner', None)
        health = lease.status() if lease else {'owner': 'unavailable', 'seconds': 0}
        voice = getattr(self.s, 'voice', None)
        music = getattr(self.s, 'music', None)
        screen = getattr(self.s, 'screen', None)
        queue = len(getattr(music, 'queue', ())) if music else 0
        screen_state = getattr(screen, '_state', 'idle') if screen else 'idle'
        return (f'PARTY | CALL PULSE\nOwner: {health["owner"]}\n'
                f'Voice connected: {bool(getattr(voice, "connected", False))}\n'
                f'Screen: {screen_state}\nQueued tracks: {queue}\nMood: {self._mood.upper()}\n'
                'Commands: /party pick A | B | C; /party challenge; /party mood; '
                '/party vote; /party pulse')

    def pick(self, options):
        choices = [text.strip() for text in options.split('|')]
        if not 2 <= len(choices) <= 8 or any(not value or len(value) > 65 for value in choices):
            raise ValueError('Use /party pick Option A | Option B [| Option C], maximum eight choices.')
        if len(set(x.casefold() for x in choices)) != len(choices):
            raise ValueError('Choices must be distinct.')
        return 'Party · Random pick\n' + secrets.choice(choices)

    def challenge(self):
        options = tuple(c for c in CHALLENGES if c != self._last_challenge)
        self._last_challenge = secrets.choice(options)
        return 'Party · Challenge\n' + self._last_challenge

    def mood(self, value=None):
        if value:
            value = value.strip().lower()
            if value not in MOODS:
                raise ValueError('Available moods: ' + ', '.join(MOODS))
            self._mood = value
        return f'PARTY | MOOD: {self._mood.upper()}\n{MOODS[self._mood]}\nThis is a suggestion, not an automatic music switch.'

    async def vote_skip(self, user_id):
        owner = getattr(self.s, 'call_owner', None)
        if not owner or owner.owner not in ('screen', 'music'):
            raise ValueError('No active screen or music playlist to skip.')
        generation = owner.generation
        if owner.owner == 'music':
            current = getattr(self.s.music, 'current', None)
            if current is None:
                raise ValueError('Music is preparing. Wait for the song to start.')
            key = (generation, 'music', id(current))
        else:
            if getattr(self.s.screen, '_state', None) != 'live':
                raise ValueError('Screen is not live yet. Try again after playback starts.')
            key = (generation, 'screen', getattr(self.s.screen, '_playlist_index', 0))
        async with self._lock:
            if key == self._last_skip_key:
                return 'Party · Skip already requested FOR THIS ITEM.'
            if (self._vote is None or self._vote.generation != generation or
                    self._vote.item_key != key or self.clock() - self._vote.opened > 90):
                self._vote = VoteState(generation, self.clock(), item_key=key)
            self._vote.voters.add(user_id)
            votes = len(self._vote.voters)
            threshold = 3
            if votes < threshold:
                return f'Party · Vote to skip\nVotes: {votes}/{threshold}\nExpires after 90 seconds.'
            # Disable repeat skip for this generation. A fresh vote in the same
            # song must never skip two different tracks immediately.
            self._last_skip_key = key
            self._vote = None
            if owner.owner == 'music':
                music = self.s.music
                if not music.current:
                    raise ValueError('No song is currently playing.')
                await music.skip()
            else:
                self.s.screen.next_item()
            return 'Party · Skip accepted\nThree unique members voted. Moving to the next item.'
