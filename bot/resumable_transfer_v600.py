"""Pure, testable parsing and progress metrics for bounded HTTP Range transfers."""
import math
import re

RANGE = re.compile(r'^bytes (\d+)-(\d+)/(\d+|\*)$', re.I)


def parse_content_range(value):
    if not isinstance(value, str):
        return None
    match = RANGE.fullmatch(value.strip())
    if not match:
        return None
    begin, end = int(match[1]), int(match[2])
    total = None if match[3] == '*' else int(match[3])
    if end < begin or (total is not None and (total <= end or total < 1)):
        return None
    return begin, end, total


def transfer_statistics(downloaded, total, elapsed):
    if elapsed <= 0 or downloaded < 0 or (total is not None and total < downloaded):
        return None, None
    speed = downloaded / max(.01, elapsed)
    eta = (total - downloaded) / speed if total is not None and speed > 0 else None
    return (round(speed, 1) if math.isfinite(speed) else None,
            round(eta, 1) if eta is not None and math.isfinite(eta) else None)
