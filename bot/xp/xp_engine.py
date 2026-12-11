"""Integer-only, deterministic experience mathematics; no floating XP or retroactive awards."""
from __future__ import annotations
from dataclasses import dataclass
from math import isqrt

CYCLE = 5
COEFFICIENT_A, COEFFICIENT_B = 10, -5
FORMULA_VERSION = 1


def calculate_required_messages(level: int) -> int:
    if not isinstance(level, int) or level < 0:
        raise ValueError('level must be a non-negative integer')
    return COEFFICIENT_A * level * level + COEFFICIENT_B * level


def calculate_required_xp(level: int) -> int:
    # 5 XP / 5 legitimate messages, so the boundary is numerically identical.
    return calculate_required_messages(level)


def calculate_level(messages: int) -> int:
    if not isinstance(messages, int) or messages < 0:
        raise ValueError('messages must be a non-negative integer')
    # T(L)=10L^2-5L <= n => L <= (5+sqrt(25+40n))/20.
    estimate = (5 + isqrt(25 + 40 * messages)) // 20
    while calculate_required_messages(estimate + 1) <= messages:
        estimate += 1
    while calculate_required_messages(estimate) > messages:
        estimate -= 1
    return estimate


def get_level_threshold(level: int) -> int:
    return calculate_required_messages(level)


def award_xp(legitimate_messages: int) -> int:
    if legitimate_messages < 0:
        raise ValueError('negative message count')
    return (legitimate_messages // CYCLE) * CYCLE


def process_message_batch(previous: int, added: int) -> dict:
    if previous < 0 or added < 0:
        raise ValueError('invalid counts')
    total = previous + added
    return {'messages': total, 'partial': total % CYCLE,
            'xp_before': award_xp(previous), 'xp': award_xp(total),
            'xp_awarded': award_xp(total) - award_xp(previous)}


def detect_level_up(previous: int, updated: int) -> tuple[int, ...]:
    if previous < 0 or updated < previous:
        raise ValueError('invalid level interval')
    return tuple(range(calculate_level(previous) + 1, calculate_level(updated) + 1))


def calculate_progress(messages: int) -> dict:
    level = calculate_level(messages)
    start, end = calculate_required_xp(level), calculate_required_xp(level + 1)
    xp = award_xp(messages)
    ratio = max(0.0, min(1.0, (xp - start) / (end - start)))
    return {'level': level, 'xp': xp, 'xp_start': start, 'xp_next': end,
            'xp_remaining': end - xp, 'percent': round(ratio * 100, 2),
            'fill_ratio': ratio, 'messages': messages, 'partial_messages': messages % CYCLE,
            'messages_next': calculate_required_messages(level + 1) - messages}
