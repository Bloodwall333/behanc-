"""Auditable, non-monetary two-player random games.

Credits are recreational counters with no cash value or redemption mechanism.
Rolls are derived from a committed cryptographic secret. A revealed secret can
be checked against the commitment after completion. No bank or payment fields.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import secrets


@dataclass(frozen=True)
class Game:
    title: str
    faces: int
    throws: int = 1
    minimum: int = 1
    scoring: str = 'sum'


GAMES: dict[str, Game] = {
    'dice': Game('Classic Dice', 6),
    'd20': Game('Twenty-Sided Dice', 20),
    'coin': Game('Coin Duel', 2, minimum=0),
    'number': Game('Number Duel', 100),
    'thousand': Game('Thousand Duel', 1000),
    'cards': Game('High Card', 13),
    'wheel': Game('Wheel Duel', 37, minimum=0),
    'doubledice': Game('Double Dice', 6, 2),
    'tripledice': Game('Triple Dice', 6, 3),
    'darts': Game('Darts Duel', 20, 3),
    'domino': Game('Domino Duel', 7, 2, minimum=0),
    'gems': Game('Gem Duel', 9, 3),
    'highfive': Game('High Five', 10, 5),
    'jackpot': Game('Jackpot Symbols', 6, 3, scoring='pairs'),
    'closest7': Game('Closest to Seven', 6, 2, scoring='close7'),
}


def new_secret() -> tuple[str, str]:
    seed = secrets.token_hex(32)
    return seed, hashlib.sha256(bytes.fromhex(seed)).hexdigest()


def fair_number(seed: bytes, label: str, bound: int) -> int:
    """Unbiased deterministic value in range(bound), using HMAC rejection."""
    if not 1 <= bound <= 1000000:
        raise ValueError('Invalid random upper bound')
    limit = (1 << 256) - ((1 << 256) % bound)
    nonce = 0
    while True:
        stream = hmac.new(seed, f'{label}|{nonce}'.encode(), hashlib.sha256).digest()
        value = int.from_bytes(stream, 'big')
        if value < limit:
            return value % bound
        nonce += 1


def evaluate(game_name: str, seed_hex: str) -> dict:
    game = GAMES[game_name]
    seed = bytes.fromhex(seed_hex)
    if len(seed) != 32:
        raise ValueError('Invalid seed')
    sets = []
    scores = []
    for person in range(2):
        rolls = [fair_number(seed, f'{game_name}/{person}/{i}', game.faces) + game.minimum
                 for i in range(game.throws)]
        sets.append(rolls)
        if game.scoring == 'pairs':
            identical = max(rolls.count(value) for value in set(rolls))
            score = (identical, sum(rolls))
        elif game.scoring == 'close7':
            score = (-abs(sum(rolls) - 7), sum(rolls))
        else:
            score = (sum(rolls),)
        scores.append(score)
    result = 0 if scores[0] > scores[1] else 1 if scores[1] > scores[0] else None
    return {'game': game_name, 'rolls': sets, 'scores': [list(s) for s in scores],
            'winner_index': result}


def verify(game_name: str, seed_hex: str, commitment: str, result: dict) -> bool:
    try:
        return (hashlib.sha256(bytes.fromhex(seed_hex)).hexdigest() == commitment and
                evaluate(game_name, seed_hex) == result)
    except (ValueError, KeyError, TypeError):
        return False


def game_catalog() -> str:
    return '\n'.join(f'{name}: {game.title}' for name, game in GAMES.items())
