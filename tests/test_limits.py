"""登录并发、外网登录与慢查询的上限。"""
import os
import threading
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout

from poets_catalog.admin import auth
from poets_catalog.api import create_app
from poets_catalog.db import engine, web_engine
from poets_catalog.importer import load

pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="需要独立的 PostgreSQL 测试库")
LOGIN = {"username": "nobody", "password": "wrong-password"}


@pytest.fixture(autouse=True)
def database(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    monkeypatch.delenv("ADMIN_ALLOW_REMOTE", raising=False)


def test_only_one_password_check_at_a_time(monkeypatch):
    entered, leave, codes = threading.Event(), threading.Event(), []

    def slow(*_):
        entered.set()
        leave.wait(5)

    monkeypatch.setattr(auth, "authenticate", slow)
    with TestClient(create_app(mode="public"), base_url="http://localhost") as client:
        first = threading.Thread(target=lambda: codes.append(client.post("/admin/api/login", json=LOGIN).status_code))
        first.start()
        assert entered.wait(5)
        blocked = client.post("/admin/api/login", json=LOGIN)
        assert blocked.status_code == 429 and blocked.headers["retry-after"] == "3"
        leave.set()
        first.join()
        assert codes == [401]
        monkeypatch.setattr(auth, "authenticate", lambda *_: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            client.post("/admin/api/login", json=LOGIN)
    assert not auth.LOGIN_SLOT.locked()  # 出错后也要放开


def test_remote_login_is_refused_before_password_check(monkeypatch):
    monkeypatch.setattr(auth, "authenticate", lambda *_: pytest.fail("不应校验密码"))
    with TestClient(create_app(mode="public"), base_url="http://localhost", client=("203.0.113.9", 1)) as client:
        assert client.post("/admin/api/login", json=LOGIN).status_code == 403


def test_slow_query_is_cancelled_and_reported_busy(monkeypatch):
    """用默认连接，确保网站真的启用了限制。"""
    monkeypatch.setattr("poets_catalog.db.WEB_QUERY_SECONDS", 1)
    made = []
    monkeypatch.setattr("poets_catalog.api.web_engine", lambda: made.append(web_engine()) or made[0])
    app = create_app(mode="public")
    db, = made

    @app.get("/slow")
    def slow():
        with db.connect() as connection:
            connection.rollback()  # 回滚后限制仍须有效
            connection.execute(text("SELECT pg_sleep(5)"))

    @app.get("/broken")
    def broken():
        raise OperationalError("x", {}, Exception("别的故障"))

    @app.get("/full")
    def full():
        raise PoolTimeout()

    with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
        for _ in range(2):
            response = client.get("/slow")
            assert response.status_code == 503 and response.headers["retry-after"] == "5"
            db.dispose()  # 重连后限制仍在
        assert client.get("/full").status_code == 503
        assert client.get("/broken").status_code == 500
        assert client.get("/api/meta").status_code == 200
    db.dispose()
    tool = engine()
    with tool.connect() as connection:
        assert connection.scalar(text("SHOW statement_timeout")) == "0"
    tool.dispose()


def test_failed_commit_is_never_reported_as_success(monkeypatch):
    """归档在提交时才写库；等锁超时必须报忙，不能先回“成功”。"""
    monkeypatch.setattr("poets_catalog.db.WEB_QUERY_SECONDS", 1)
    load(Path(__file__).parent / "fixtures" / "v1", ["tang"], "listing-fixture")
    tool, name = engine(), "limit_" + uuid4().hex[:10]
    auth.create_user(tool, name, "Test-password-12-characters!")
    try:
        with TestClient(create_app(mode="public"), base_url="http://localhost") as client, tool.connect() as other:
            token = client.post("/admin/api/login", json={"username": name, "password": "Test-password-12-characters!"}).json()["csrf_token"]
            work = other.scalar(text("SELECT work_id FROM work_searches WHERE is_listed ORDER BY 1 LIMIT 1 FOR UPDATE"))
            response = client.delete(f"/admin/api/works/{work}", headers={"X-CSRF-Token": token})
            assert response.status_code == 503
            other.rollback()
            assert other.scalar(text("SELECT identity_status FROM works WHERE id = :id"), {"id": work}) == "normal"
    finally:
        with tool.begin() as connection:
            connection.execute(text("DELETE FROM admin_sessions WHERE user_id = (SELECT id FROM admin_users WHERE username = :n)"), {"n": name})
            connection.execute(text("DELETE FROM admin_users WHERE username = :n"), {"n": name})
        tool.dispose()
