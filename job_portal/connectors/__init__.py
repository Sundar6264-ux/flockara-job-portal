"""Connector registry. Keyed by the `ats` string stored on every board and
posting row."""

from __future__ import annotations

from .ashby import CONNECTOR as _ashby
from .base import BoardInfo, Connector, StillListed
from .greenhouse import CONNECTOR as _greenhouse
from .icims import CONNECTOR as _icims
from .lever import CONNECTOR as _lever
from .smartrecruiters import CONNECTOR as _smartrecruiters
from .workable import CONNECTOR as _workable
from .workday import CONNECTOR as _workday

CONNECTORS: dict[str, Connector] = {
    _greenhouse.ats: _greenhouse,
    _lever.ats: _lever,
    _ashby.ats: _ashby,
    _workable.ats: _workable,
    _smartrecruiters.ats: _smartrecruiters,
    _workday.ats: _workday,
    _icims.ats: _icims,
}

__all__ = ["CONNECTORS", "BoardInfo", "Connector", "StillListed"]
