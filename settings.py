# -*- coding: utf-8 -*-
from __future__ import annotations

from dataclasses import dataclass

# Reuse the production namespace from GeoID v0.1.x so this package upgrades the
# earlier production plugin without colliding with the separate review build.
ORG_PREFIX = "OpenForis/GeoIDQGIS"
DEFAULT_BASE_URL = "https://data.apps.fao.org/geoid"
DEFAULT_REGISTRATION_PATH = "/items/bulk"
DEFAULT_BATCH_SIZE = 1000
DEFAULT_RESOLVE_PATH = "/bulk_resolve"
DEFAULT_RESOLVE_BATCH_SIZE = 4000
MAX_BATCH_SIZE = 4000


@dataclass
class GeoIdSettings:
    base_url: str = DEFAULT_BASE_URL
    registration_path: str = DEFAULT_REGISTRATION_PATH
    batch_size: int = DEFAULT_BATCH_SIZE
    resolve_path: str = DEFAULT_RESOLVE_PATH
    resolve_batch_size: int = DEFAULT_RESOLVE_BATCH_SIZE
    # Public production operations require no authentication. This optional
    # QGIS auth config is retained only for compatible private deployments.
    auth_cfg: str = ""

    @classmethod
    def load(cls) -> "GeoIdSettings":
        # Production plugin uses fixed defaults. There is intentionally no
        # user-facing GeoID settings dialog in the streamlined UI.
        return cls()

    def save(self) -> None:
        # Kept as a compatibility no-op for older code paths.
        return None
