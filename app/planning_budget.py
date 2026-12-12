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
