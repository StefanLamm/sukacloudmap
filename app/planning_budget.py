"""One budget policy for admission, job status and the worker deadline."""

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

    @staticmethod
    def evidence(row):
        rate = row['gain'] / max(.01, row['seconds'])
        yield_rate = row['valid'] / max(1, row['seen'])
        missing = row['missing']
        score = (rate + yield_rate) / (1 + missing / max(1, row['rounds']))
        return dict(gain_per_second=round(rate, 6), valid_candidate_rate=round(yield_rate, 6),
                    road_failures=missing, rounds=row['rounds'], score=round(score, 6))

    def choose(self, remaining, count, complete):
        evidence = {f'{p}/{m}': self.evidence(row) for (p, m), row in self.rows.items()}
        unseen = next((key for key, row in self.rows.items() if not row['rounds']), None)
        if unseen:
            key, reason = unseen, 'EXPLORE' if complete else 'FIRST_COMPLETE'
            duration = min(remaining / count, 20. if complete else 45.)
        else:
            key = max(self.rows, key=lambda item: (
                self.evidence(self.rows[item])['score'], -self.rows[item]['rounds']))
            reason = 'MARGINAL_GAIN' if complete else 'FIRST_COMPLETE'
            duration = min(remaining, remaining / count * 1.5)
            if complete and self.stagnation >= 2 * len(self.rows):
                reason, duration = 'STAGNATION_TO_SELECTION', 0.
        return key, duration, dict(reason=reason, stagnation=self.stagnation, profiles=evidence,
                                   remaining_search_seconds=round(remaining, 4))

    def observe(self, key, seconds, gain, added, attempts, failures):
        row = self.rows[key]
        row['rounds'] += 1
        row['seconds'] += max(0., seconds)
        row['gain'] += max(0., gain)
        row['valid'] += max(0, added)
        row['seen'] += max(added, attempts, 0)
        row['missing'] += max(0, failures)
        self.stagnation = 0 if gain > 0 else self.stagnation + 1
