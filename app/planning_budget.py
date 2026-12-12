"""One budget policy for admission, job status and the worker deadline."""

from collections import deque


PLANNING_BUDGET_OPTIONS = ((1000, '基础规划'), (2000, '进阶规划'), (3000, '复杂规划'))
DEFAULT_PLANNING_BUDGET_SECONDS = PLANNING_BUDGET_OPTIONS[0][0]
DEFAULT_MANUAL_BUDGET_SECONDS = 300
MAX_PLANNING_BUDGET_SECONDS = 24000
EXTRA_MULTIPLIER = 2
MIN_EXTRA_SECONDS = 120
MAX_EXTRA_SECONDS = 1800


def planning_wall_budget_seconds(compute_seconds, explicit=None):
    if explicit is not None:
        return explicit
    extra = min(MAX_EXTRA_SECONDS, max(MIN_EXTRA_SECONDS, compute_seconds * EXTRA_MULTIPLIER))
    return compute_seconds + extra


def default_wall_wait_policy():
    return {
        'formula': f'compute + min({MAX_EXTRA_SECONDS}, max({MIN_EXTRA_SECONDS}, {EXTRA_MULTIPLIER} * compute))',
        'extra_compute_multiplier': EXTRA_MULTIPLIER,
        'extra_min_seconds': MIN_EXTRA_SECONDS,
        'extra_max_seconds': MAX_EXTRA_SECONDS,
        'includes_queue': True,
        'includes_road_wait': True,
        'scope': 'ACCEPTANCE_TO_PUBLICATION_INCLUDING_QUEUE_PREPARATION_ROADS_AND_VERIFICATION',
        'authority': 'SERVER_DEADLINE',
    }


class RoundAllocator:
    """Allocate only the multi-start slice. Never borrow the final validation reserve."""
    def __init__(self, profiles):
        self.rows = {key: dict(rounds=0, gain=0., seconds=0., valid=0, seen=0, missing=0)
                     for key in profiles}
        self.stagnation = 0
        self.windows = {key: deque(maxlen=4) for key in self.rows}
        self.last_used = dict.fromkeys(self.rows, 0)
        self.total = 0

    @staticmethod
    def evidence(row):
        rate = row['gain'] / max(.01, row['seconds'])
        yield_rate = row['valid'] / max(1, row['seen'])
        missing = row['missing']
        score = rate  # verified savings per second, no mixing units
        return dict(gain_per_second=round(rate, 6), valid_candidate_rate=round(yield_rate, 6),
                    road_failures=missing, rounds=row['rounds'], score=round(score, 6))

    def choose(self, remaining, count, complete):
        evidence = {f'{p}/{m}': dict(self.evidence(row), recent_rounds=len(self.windows[p, m]))
                    for (p, m), row in self.rows.items()}
        unseen = next((key for key, row in self.rows.items() if not row['rounds']), None)
        if unseen:
            key, reason = unseen, 'EXPLORE' if complete else 'FIRST_COMPLETE'
            duration = min(remaining / count, 20. if complete else 45.)
        else:
            def priority(item):
                row = self.evidence(self.rows[item])
                return (row['score'], row['valid_candidate_rate'], -row['road_failures'],
                        -self.last_used[item])
            key = max(self.rows, key=priority)
            reason = 'MARGINAL_GAIN' if complete else 'FIRST_COMPLETE'
            if self.total % (len(self.rows) + 1) == 0:
                key = min(self.last_used, key=self.last_used.get)
                reason = 'REVISIT'
            duration = min(remaining, remaining / count * 1.5)
            if complete and self.stagnation >= 2 * len(self.rows):
                reason, duration = 'STAGNATION_TO_SELECTION', 0.
        return key, duration, dict(reason=reason, stagnation=self.stagnation, profiles=evidence,
                                   remaining_search_seconds=round(remaining, 4))

    def observe(self, key, seconds, gain, added, attempts, failures):
        row = self.rows[key]
        self.total += 1
        self.last_used[key] = self.total
        row['rounds'] += 1
        window = self.windows[key]
        window.append(dict(seconds=max(0., seconds), gain=max(0., gain), valid=max(0, added),
                           seen=max(added, attempts, 0), missing=max(0, failures)))
        for metric in window[-1]:
            row[metric] = sum(sample[metric] for sample in window)
        self.stagnation = 0 if gain > 0 else self.stagnation + 1
