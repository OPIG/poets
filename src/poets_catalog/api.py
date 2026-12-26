"""只读 JSON API 与服务端页面的共同入口。"""
import logging
import os
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from starlette.middleware.gzip import GZipMiddleware
from psycopg.errors import QueryCanceled
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout

from .catalog import CatalogRepository, CountsNotReady, DEFAULT_PAGE_SIZE, FIELDS, GENRES, SearchIndexMissing
from .db import web_engine
from .site import register_site_routes
from .admin import register_admin


class PublicGZip(GZipMiddleware):
    """压缩公开页面；后台响应含会话校验值，不压缩以免被体积差异推测。"""

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith("/admin"):
            await self.app(scope, receive, send)
        else:
            await super().__call__(scope, receive, send)


def create_app(db: Engine | None = None, mode: str | None = None, allow_test_client: bool = False) -> FastAPI:
    """将权利审核模式固定在进程启动时，预览模式只允许回环地址访问。"""
    selected_mode = mode or os.getenv("CATALOG_VIEW", "preview")
    if selected_mode not in {"preview", "public"}:
        raise ValueError("CATALOG_VIEW must be preview or public")
    database = db or web_engine()
    catalog = CatalogRepository(database, selected_mode)

    @asynccontextmanager
    async def lifespan(_):
        catalog.warm_up()
        yield

    app = FastAPI(title="诗卷 · 诗词检索", version="0.3.0", lifespan=lifespan)

    @app.middleware("http")
    async def local_preview_only(request: Request, call_next):
        if selected_mode == "preview":
            client = request.client.host if request.client else ""
            host = request.url.hostname or ""
            allowed = {"127.0.0.1", "::1", "localhost"}
            if allow_test_client:
                allowed.add("testclient")
            if client not in allowed or host not in {"127.0.0.1", "::1", "localhost"}:
                return JSONResponse({"detail": "Private preview is available only on localhost"}, status_code=403)
        response = await call_next(request)
        # 预览与筛选结果不参与索引；JSON API 也不是搜索引擎的落地页。
        if selected_mode == "preview" or request.url.path.startswith(("/api/", "/search")):
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    @app.get("/api/meta")
    def metadata():
        return catalog.metadata()

    @app.get("/api/works")
    def works(q: str = Query("", max_length=80), field: str = "all", genre: str = "all",
              page: int = Query(1, ge=1, le=10000), size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=30)):
        if field not in FIELDS or genre not in {*GENRES, "all"}:
            raise HTTPException(422, "Unsupported field or genre")
        try:
            return catalog.search(q, field, genre, page, size)
        except SearchIndexMissing as exc:
            raise HTTPException(503, "Search index missing; run `poets-import reindex`") from exc

    @app.get("/api/works/{public_id}")
    def work_detail(public_id: UUID):
        item = catalog.detail(public_id)
        if item is None:
            raise HTTPException(404, "Work not found or not approved for publication")
        return item

    def busy(request: Request, exc: Exception):
        # 只记路径和原因，不记访客输入的关键词。
        logging.getLogger("uvicorn.error").warning("暂时繁忙 %s %s：%s", request.method, request.url.path, type(exc).__name__)
        return JSONResponse({"detail": "访问人数较多，请稍后再试"}, status_code=503,
                            headers={"Retry-After": "5", "Cache-Control": "no-store"})

    app.add_exception_handler(PoolTimeout, busy)
    app.add_exception_handler(CountsNotReady, busy)

    @app.exception_handler(OperationalError)
    def query_canceled(request: Request, exc: OperationalError):
        if isinstance(exc.orig, QueryCanceled):
            return busy(request, exc.orig)
        raise exc

    app.add_middleware(PublicGZip, minimum_size=800, compresslevel=5)
    register_site_routes(app, catalog)
    register_admin(app, database)
    return app


app = create_app()
