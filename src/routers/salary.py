"""`salary` facade.

All salary routes live in sibling modules sharing the router from
`salary_common`. Module attributes are re-exported through
``__getattr__`` for backward compatibility.
"""

from ..database.main_db import extra_work_categories_collection, salaries_collection

__all__ = ["extra_work_categories_collection", "salaries_collection"]

from . import salary_calc as _salary_calc
from . import salary_slips as _salary_slips
from . import salary_attendance as _salary_attendance
from . import salary_packages as _salary_packages
from . import salary_common as _salary_common

_FEATURE_MODULES = (_salary_calc, _salary_slips, _salary_attendance, _salary_packages, _salary_common)

def __getattr__(name):
    for _m in _FEATURE_MODULES:
        try:
            return getattr(_m, name)
        except AttributeError:
            pass
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

