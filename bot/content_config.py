"""Validated schedules shared by commands, workers and the database."""
from dataclasses import dataclass
import random
from .config import parse_duration

KINDS = ('news', 'quiz', 'philosophy', 'memes', 'facts', 'debate', 'videonews', 'headlines', 'cyber', 'science', 'history', 'brain')
DEFAULTS = {'news': 360, 'quiz': 600, 'philosophy': 600, 'memes': 900, 'facts': 900, 'debate': 1800, 'videonews': 1800, 'headlines': 900, 'cyber': 1200, 'science': 1500, 'history': 3600, 'brain': 1200}
DIFFICULTIES = ('random', 'easy', 'medium', 'hard')

@dataclass(frozen=True)
class Interval:
    minimum: int
    maximum: int
    def next_seconds(self):
        return random.randint(self.minimum, self.maximum)
    def label(self):
        def fmt(value):
            if value % 3600 == 0: return f'{value // 3600}h'
            if value % 60 == 0: return f'{value // 60}m'
            return f'{value}s'
        a, b = fmt(self.minimum), fmt(self.maximum)
        return a if a == b else f'{a}-{b}'

def parse_interval(value):
    parts = value.lower().split('-')
    if len(parts) not in (1, 2):
        raise ValueError('Use 30s, 5m, or 5m-10m for a random interval.')
    low = parse_duration(parts[0])
    high = parse_duration(parts[-1])
    if high < low:
        raise ValueError('The maximum interval must be greater than the minimum.')
    return Interval(low, high)
