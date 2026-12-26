"""Pure low-level infrastructure package with zero upward business dependencies."""
from __future__ import annotations

from .file_lock import file_lock as acquire_file_lock
from .hooks import (
    InputAdapterProtocol,
    create_input_adapter,
    get_service,
    has_input_adapter_factory,
    register_input_adapter_factory,
    register_service,
    register_stop_hook,
    run_stop_hooks,
    unregister_stop_hook,
)
from .regions import (
    ALL_MAP_REGIONS,
    FIXED_MAP_HEADERS,
    KNOWN_NON_HOME_REGIONS,
    MIRALAND_REGIONS,
    OVERLAY_MAP_REGIONS,
    PROVINCE_FIRST_REGION,
    WANXIANG_REGIONS,
    detect_map_mismatch,
    is_known_non_home_region,
    match_map_region,
)

__all__ = [
    "ALL_MAP_REGIONS",
    "FIXED_MAP_HEADERS",
    "InputAdapterProtocol",
    "KNOWN_NON_HOME_REGIONS",
    "MIRALAND_REGIONS",
    "OVERLAY_MAP_REGIONS",
    "PROVINCE_FIRST_REGION",
    "WANXIANG_REGIONS",
    "acquire_file_lock",
    "create_input_adapter",
    "detect_map_mismatch",
    "get_service",
    "has_input_adapter_factory",
    "is_known_non_home_region",
    "match_map_region",
    "register_input_adapter_factory",
    "register_service",
    "register_stop_hook",
    "run_stop_hooks",
    "unregister_stop_hook",
]
