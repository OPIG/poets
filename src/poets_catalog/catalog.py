"""诗词读取层：API 与服务端页面共用同一套检索和版权可见性规则。"""
import logging
import threading
import time
from urllib.parse import quote, urlsplit
from uuid import UUID

from sqlalchemy import and_, column, func, literal, or_, select, table
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from .importer import normalize
from .models import (
    Author, AuthorBiography, Material, Source, Work, WorkParagraph,
    WorkSearch, WorkVersion,
)

PUBLIC_VERSIONS = table("public_work_versions", column("version_id"), column("work_id"),
                        column("work_public_id"), column("genre"))
PUBLIC_MATERIALS = table("public_materials", column("id"))
GENRES = {"tang_poem": "唐诗", "song_poem": "宋诗", "song_ci": "宋词"}
FIELDS = {"all", "author", "title", "tag"}


class SearchIndexMissing(Exception):
    """数据库已迁移，但旧作品尚未执行 `poets-import reindex`。"""


def escaped_pattern(query: str) -> str:
    """防止输入中的百分号、下划线改变模糊检索的含义。"""
    return "%" + normalize(query).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def github_source_links(url: str | None, revision: str | None, relative_path: str) -> tuple[str | None, str | None]:
    """仓库地址、固定提交和相对路径共同组成可追溯的来源文件链接。"""
    parsed = urlsplit(url or "")
    if parsed.scheme != "https" or parsed.hostname != "github.com":
        return None, None
    parts = [piece for piece in parsed.path.split("/") if piece]
    if len(parts) < 2:
        return None, None
    repo = f"https://github.com/{quote(parts[0])}/{quote(parts[1])}"
    if not revision or not relative_path or relative_path.startswith("/") or ".." in relative_path.split("/"):
        return repo, None
    return repo, f"{repo}/blob/{quote(revision, safe='')}/{quote(relative_path, safe='/')}"


# 阅读站及检索 API 的默认分页条数；显式传入 size 仍可按 API 限制调整。
DEFAULT_PAGE_SIZE = 20
# 公开作品数量要关联全部作品才能算出，缓存一段时间；作品能否展示不走缓存，始终实时判断。
COUNT_TTL_SECONDS = 600


class CountCache:
    """只缓存数量。过期后先返回旧值、由一个后台线程更新，避免多个访问同时重算拖垮数据库。"""

    def __init__(self, compute, ttl: float = COUNT_TTL_SECONDS):
        self._compute, self._ttl = compute, ttl
        self._lock, self._value, self._until = threading.Lock(), None, 0.0

    def _refresh(self):
        try:
            self._value = self._compute()
            self._until = time.monotonic() + self._ttl
        finally:
            self._lock.release()

    def _refresh_quietly(self):
        try:
            self._refresh()
        except Exception:
            self._until = time.monotonic() + 30  # 半分钟后再试，不让每个访问都重试
            logging.getLogger(__name__).exception("更新公开作品数量失败，继续使用旧数量")

    def get(self):
        if self._value is None:
            self._lock.acquire()
            if self._value is None:
                self._refresh()
            else:
                self._lock.release()
        elif time.monotonic() >= self._until and self._lock.acquire(blocking=False):
            threading.Thread(target=self._refresh_quietly, daemon=True).start()
        return self._value


class CatalogRepository:
    """仅提供只读查询；public 模式从已审核视图过滤，preview 模式供本机校对。"""

    def __init__(self, db: Engine, mode: str):
        self.db = db
        self.mode = mode
        # 预览模式需要立即看到改动；测试会传入带事务的连接，不能交给别的线程使用。
        self._counts = CountCache(self._read_counts) if mode == "public" and isinstance(db, Engine) else None

    def _base(self, ordered: bool = False):
        """ordered 用于按 id 翻页：逐首判断能否公开，取够一页就停，不必先关联全部作品。

        数据库会严重低估公开作品的数量。直接关联视图时，它会把几十万首全部关联、排序后才取一页；
        标量子查询不会被展开成关联，因此能沿主键顺序提前结束。
        """
        stmt = (select(Work, WorkVersion, WorkSearch)
                .join(WorkVersion, and_(WorkVersion.work_id == Work.id, WorkVersion.is_current.is_(True)))
                .join(WorkSearch, WorkSearch.work_version_id == WorkVersion.id)
                .where(Work.identity_status == "normal"))
        if self.mode == "public" and ordered:
            stmt = stmt.where(select(literal(True)).select_from(PUBLIC_VERSIONS)
                              .where(PUBLIC_VERSIONS.c.version_id == WorkVersion.id)
                              .correlate(WorkVersion).scalar_subquery())
        elif self.mode == "public":
            stmt = stmt.join(PUBLIC_VERSIONS, PUBLIC_VERSIONS.c.version_id == WorkVersion.id)
        return stmt

    def _read_counts(self):
        """返回（各类别作品数，已索引版本数，版本总数）；公开模式只统计已审核作品。"""
        with Session(self.db) as session:
            if self.mode == "preview":
                counts = dict(session.execute(select(Work.genre, func.count())
                    .where(Work.identity_status == "normal").group_by(Work.genre)).all())
            else:
                counts = dict(session.execute(select(PUBLIC_VERSIONS.c.genre, func.count())
                    .join(WorkSearch, WorkSearch.work_version_id == PUBLIC_VERSIONS.c.version_id)
                    .group_by(PUBLIC_VERSIONS.c.genre)).all())
            indexed = session.scalar(select(func.count()).select_from(WorkSearch)) or 0
            versions = session.scalar(select(func.count()).select_from(WorkVersion)) or 0
        return counts, indexed, versions

    def metadata(self):
        """公开模式只统计已审核作品，避免首页泄露暂存数量；数量最多延迟 COUNT_TTL_SECONDS。"""
        counts, indexed, versions = self._counts.get() if self._counts else self._read_counts()
        return {"mode": self.mode, "counts": {key: counts.get(key, 0) for key in GENRES},
                "total": sum(counts.values()), "indexed_versions": indexed, "versions": versions}

    def search(self, q: str = "", field: str = "all", genre: str = "all", page: int = 1, size: int = DEFAULT_PAGE_SIZE):
        """作者／标题／标签 OR 命中；类别 AND 筛选；原文不参与关键词检索。"""
        browsing = not q.strip()
        # 先取数量再打开会话：不能占着一个连接去等另一个连接算数量，否则并发时会耗尽连接池。
        counts = self._counts.get()[0] if browsing and self._counts else None
        with Session(self.db) as session:
            if session.scalar(select(WorkSearch.work_version_id).limit(1)) is None:
                raise SearchIndexMissing()
            stmt = self._base(ordered=browsing)
            if genre != "all":
                stmt = stmt.where(Work.genre == genre)
            if q.strip():
                pattern = escaped_pattern(q.strip())
                conditions = {
                    "author": WorkSearch.normalized_author.ilike(pattern, escape="\\"),
                    "title": WorkSearch.normalized_title.ilike(pattern, escape="\\"),
                    "tag": WorkSearch.normalized_tags.ilike(pattern, escape="\\"),
                }
                stmt = stmt.where(or_(*conditions.values()) if field == "all" else conditions[field])
            if not q.strip() and self.mode == "preview":
                count_stmt = select(func.count()).select_from(Work).where(Work.identity_status == "normal")
                if genre != "all":
                    count_stmt = count_stmt.where(Work.genre == genre)
                total = session.scalar(count_stmt) or 0
            elif counts is not None:
                total = sum(counts.values()) if genre == "all" else counts.get(genre, 0)
            else:
                total = session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
            rows = session.execute(stmt.order_by(Work.id).limit(size).offset((page - 1) * size)).all()
        return {"total": total, "page": page, "size": size, "items": [
            {"id": str(w.public_id), "genre": w.genre, "author": w.original_author_name,
             "title": v.title or v.rhythmic or "无题", "rhythmic": v.rhythmic,
             "excerpt": " ".join(v.content_text.splitlines()[:2])[:90], "tags": v.tags[:5]}
            for w, v, _ in rows]}

    def detail(self, public_id: UUID):
        """只返回当前可见的原文；公开模式中的作者简介亦须独立权利审核。"""
        with Session(self.db) as session:
            row = session.execute(self._base().where(Work.public_id == public_id)).first()
            if row is None:
                return None
            work, version, _ = row
            paragraphs = session.scalars(select(WorkParagraph.body)
                                         .where(WorkParagraph.work_version_id == version.id)
                                         .order_by(WorkParagraph.paragraph_index)).all()
            biography = None
            author_public_id = None
            if work.author_id is not None:
                author = session.get(Author, work.author_id)
                if author is not None and author.identity_status != "archived":
                    author_public_id = author.public_id
                    # 新版已审核小传优先，不能让早期导入的待审资料遮住已发布版。
                    bio_stmt = (select(AuthorBiography.body)
                                .join(Material, Material.id == AuthorBiography.material_id)
                                .where(AuthorBiography.author_id == work.author_id))
                    approved = bio_stmt.join(PUBLIC_MATERIALS, PUBLIC_MATERIALS.c.id == Material.id)
                    biography = session.scalar(approved.order_by(AuthorBiography.id.desc()).limit(1))
                    if biography is None and self.mode == "preview":
                        # 本机预览允许查看尚未核权的材料，但不回退到已撤下的版本。
                        biography = session.scalar(bio_stmt.where(Material.workflow_status != "withdrawn")
                            .order_by(AuthorBiography.id.desc()).limit(1))
                    if biography and biography.strip() in {"--", "—", "-"}:
                        biography = None
            source = session.execute(select(Source.title, Source.url, Source.commit_sha)
                                     .where(Source.id == version.source_id)).one_or_none()
            source_url, file_url = github_source_links(source.url, source.commit_sha, version.source_path) if source else (None, None)
            return {"id": str(work.public_id), "genre": work.genre,
                    "author": work.original_author_name,
                    "author_id": str(author_public_id) if author_public_id else None,
                    "author_bio": biography, "title": version.title or version.rhythmic or "无题",
                    "rhythmic": version.rhythmic, "paragraphs": paragraphs, "tags": version.tags,
                    "prologue": version.prologue, "source": source.title if source else None,
                    "source_url": source_url, "source_file_url": file_url, "mode": self.mode}

    def public_ids(self, offset: int, limit: int):
        """按固定顺序分批枚举已公开作品；用于 sitemap，绝不扫描暂存作品。"""
        if self.mode != "public":
            return []
        with Session(self.db) as session:
            stmt = (select(PUBLIC_VERSIONS.c.work_public_id)
                    .join(WorkSearch, WorkSearch.work_version_id == PUBLIC_VERSIONS.c.version_id)
                    .order_by(PUBLIC_VERSIONS.c.work_id).offset(offset).limit(limit))
            return [str(item) for item in session.scalars(stmt)]
