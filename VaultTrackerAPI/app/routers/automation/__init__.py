"""
Automation routers. Any module in this package that exposes `router` is mounted
so later slices can add endpoints without editing `main.py`.
"""

from __future__ import annotations

import importlib
import pkgutil

from fastapi import APIRouter

router = APIRouter()


@router.get("/automation/status", include_in_schema=False)
def automation_status():
    """Observable mount point before later slices add routes."""
    return {"mounted": True}


for _module_info in pkgutil.iter_modules(__path__):
    if _module_info.name.startswith("_"):
        continue
    _module = importlib.import_module(f"{__name__}.{_module_info.name}")
    _child = getattr(_module, "router", None)
    if _child is not None:
        router.include_router(_child)
