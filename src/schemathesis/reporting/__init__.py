"""Report writers shared by the CLI and the pytest plugin."""

from __future__ import annotations

import importlib.util
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from schemathesis.config import ReportsConfig

ALLURE_EXTRA_HINT = "Allure reports require the `allure` extra: `pip install 'schemathesis[allure]'`"


def is_allure_extra_missing(reports: ReportsConfig) -> bool:
    return reports.allure.enabled and importlib.util.find_spec("allure_commons") is None
