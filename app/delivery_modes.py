"""Store delivery policy shared by master data, planning and verification."""
from typing import Literal


DeliveryMode = Literal['AUTO', 'DEDICATED_ONLY', 'COMMON_ONLY']

DELIVERY_MODE_LABELS: dict[DeliveryMode, str] = {
    'DEDICATED_ONLY': '专车配送',
    'COMMON_ONLY': '共配',
    'AUTO': '专车+共配',
}


def allows_dedicated(mode: DeliveryMode) -> bool:
    return mode in ('AUTO', 'DEDICATED_ONLY')


def allows_common(mode: DeliveryMode) -> bool:
    return mode in ('AUTO', 'COMMON_ONLY')


def configuration_warnings(store):
    warnings = list(store['dedicated_config_missing'])
    if allows_common(store.get('delivery_mode', 'AUTO')) and not store['common_available']:
        warnings.append('未配置共配单价')
    return warnings


def apply_delivery_mode(task):
    """Expose only allowed prices to all solvers, on their private task copy."""
    mode = task.get('delivery_mode', 'AUTO')
    if mode not in DELIVERY_MODE_LABELS:
        raise ValueError('门店配送方式无效')
    task['delivery_mode'] = mode
    if not allows_dedicated(mode):
        task['quote'] = None
    if not allows_common(mode):
        task['common_unit_price'] = None
