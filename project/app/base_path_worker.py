"""UvicornWorker that honours the outpost's public base path.

gunicorn's UvicornWorker does not forward its root_path setting to uvicorn,
so deployments behind a path-stripping reverse proxy (Traefik/nginx serving
the outpost under OUTPOST_BASE_PATH) would generate URLs without that
prefix (openapi, docs, redirects). CONFIG_KWARGS are merged into uvicorn's
Config, which keeps everything else at uvicorn's defaults.

Empty OUTPOST_BASE_PATH (the default) -> root_path "", i.e. the plain
behaviour every non-base-path deployment expects.
"""

import os

from uvicorn.workers import UvicornWorker


class BasePathUvicornWorker(UvicornWorker):
    CONFIG_KWARGS = {
        **UvicornWorker.CONFIG_KWARGS,
        "root_path": os.environ.get("OUTPOST_BASE_PATH", "").rstrip("/"),
    }
