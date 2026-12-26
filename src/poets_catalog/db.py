"""集中管理 PostgreSQL 连接，导入器与 Alembic 使用同一 DATABASE_URL。"""
import os
from sqlalchemy import create_engine, event

# 不设置环境变量时使用本机 Unix socket 与当前系统用户名连接开发库。
DEFAULT_URL = "postgresql+psycopg:///poets_dev"


def database_url() -> str:
    """读取连接串；生产/测试环境应显式设置 DATABASE_URL。"""
    return os.environ.get("DATABASE_URL", DEFAULT_URL)


def engine():
    """为一次 CLI 操作创建连接池，调用方结束时负责 dispose。"""
    return create_engine(database_url(), pool_pre_ping=True)


# 网站单条查询的上限；导入、迁移和命令行工具不受此限制。
WEB_QUERY_SECONDS = 15


def web_engine():
    """网站专用连接池：异常查询到时自动取消，连接用尽时尽快报忙，不让请求无限堆积。"""
    db = create_engine(database_url(), pool_pre_ping=True, pool_timeout=5)

    @event.listens_for(db, "connect")
    def limit_queries(connection, _):
        with connection.cursor() as cursor:
            cursor.execute(f"SET statement_timeout = '{WEB_QUERY_SECONDS}s'")
        connection.commit()  # 不提交的话，首次回滚会把设置一起撤销

    return db
