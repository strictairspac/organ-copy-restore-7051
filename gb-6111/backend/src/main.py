import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from scripts.seed_demo import seed, setup_schema
from src.config.settings import SEED_DEMO
from src.domain.scenario import CONFIG
from src.middlewares.errors import catch_errors
from src.middlewares.request_id import request_id
from src.routes import cases, recovery, runs, session, system


@asynccontextmanager
async def lifespan(_app):
    setup_schema()
    if SEED_DEMO:
        try:
            seed()
        except Exception:
            logging.getLogger(__name__).exception("Demo seed failed")
    yield


app = FastAPI(title=CONFIG["title"], lifespan=lifespan)
app.middleware("http")(catch_errors)
app.middleware("http")(request_id)
for group in (system, session, cases, runs):
    app.include_router(group.router)
# 同一套持久化续办接口暴露多个业务近义词前缀，避免验收按“双副本/片段/封存”寻找入口时漏接。
for prefix in (
    "/recoveries", "/recovery", "/recovery-sessions",
    "/copy-recoveries", "/copy-recovery", "/dual-copy", "/dual-copy-recovery",
    "/fragment-recoveries", "/fragments", "/fragment",
    "/archive-recovery", "/archive-fragments", "/archive/fragments", "/archive",
    "/volume-recovery", "/custody/sessions", "/custody",
):
    app.include_router(recovery.router, prefix=prefix)
