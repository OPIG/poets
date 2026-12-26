"""诗词读取层：API 与服务端页面共用同一套检索和版权可见性规则。"""
import logging
import threading
import time
from urllib.parse import quote, urlsplit
from uuid import UUID

from sqlalchemy import ARRAY, Text, and_, cast, column, func, or_, select, table, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, defer

from .importer import normalize
from .models import (
    Author, AuthorBiography, Material, Source, Work, WorkParagraph,
    WorkSearch, WorkVersion,
)

PUBLIC_VERSIONS = table("public_work_versions", column("version_id"))
PUBLIC_MATERIALS = table("public_materials", column("id"))
GENRES = {"tang_poem": "唐诗", "song_poem": "宋诗", "song_ci": "宋词"}
FIELDS = {"all", "author", "title", "tag"}


class SearchIndexMissing(Exception):
    """数据库已迁移，但旧作品尚未执行 `poets-import reindex`。"""


def escaped_pattern(query: str) -> str:
    """防止输入中的百分号、下划线改变模糊检索的含义。"""
    return "%" + normalize(query).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def contains(target, query: str):
    """包含匹配：先用单字／双字词元走索引，再逐条核对完整关键词。"""
    word = normalize(query)
    grams = [word] if len(word) == 1 else sorted({word[i:i + 2] for i in range(len(word) - 1)})
    found = func.char_grams(target).op("@>")(cast(grams, ARRAY(Text)))
    # 一两个字时词元命中就是精确命中，不必再逐条核对。
    return found if len(word) <= 2 else and_(found, target.like(escaped_pattern(query), escape="\\"))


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
# 数量和翻页起点缓存五分钟；作品能否展示不走缓存，始终实时判断。
COUNT_TTL_SECONDS = 300
# 每隔多少首记一个起点：翻到很后面的页时从最近的起点开始，不必从第一首数起。
MARK_EVERY = 500


class CountsNotReady(Exception):
    """刚启动、数量还没算好，请访客稍后再试。"""


class CountCache:
    """只缓存数量和翻页起点。过期后先返回旧值、由一个后台线程更新，避免多个访问同时重算拖垮数据库。"""

    def __init__(self, compute, ttl: float = COUNT_TTL_SECONDS):
        self._compute, self._ttl = compute, ttl
        self._lock, self._value, self._until = threading.Lock(), None, 0.0

    def _refresh(self):
        try:
            self._value = self._compute()
            self._until = time.monotonic() + self._ttl
        except Exception:
            self._until = time.monotonic() + 30  # 半分钟后再试，不让每个访问都重试
            raise
        finally:
            self._lock.release()

    def _refresh_quietly(self):
        try:
            self._refresh()
        except Exception:
            logging.getLogger(__name__).exception("更新公开作品数量失败，继续使用旧数量")

    def get(self):
        if self._value is None:
            # 不无限等待：占满线程会让其他页面也打不开。
            if not self._lock.acquire(timeout=5):
                raise CountsNotReady()
            if self._value is None:
                self._refresh()
            else:
                self._lock.release()
        elif time.monotonic() >= self._until and self._lock.acquire(blocking=False):
            try:
                threading.Thread(target=self._refresh_quietly, daemon=True).start()
            except RuntimeError:  # 无法新建线程时放开锁，留给下次访问
                self._lock.release()
        return self._value


class CatalogRepository:
    """仅提供只读查询；public 模式从已审核视图过滤，preview 模式供本机校对。"""

    def __init__(self, db: Engine, mode: str):
        self.db = db
        self.mode = mode
        # 预览模式需要立即看到改动；测试会传入带事务的连接，不能交给别的线程使用。
        self._counts = CountCache(self._read_listing) if mode == "public" and isinstance(db, Engine) else None

    def warm_up(self):
        """启动后在后台先算好数量，重启后的第一位访客不用等；失败时由首次访问重试。"""
        def run():
            try:
                self._counts.get()
            except Exception:
                logging.getLogger(__name__).exception("预先统计作品数量失败")

        if self._counts:
            threading.Thread(target=run, daemon=True).start()

    def _listed(self):
        """目录表中当前可列出的作品；公开模式还要求授权尚未到期。"""
        conditions = [WorkSearch.is_listed.is_(True)]
        if self.mode == "public":
            conditions.append(WorkSearch.public_until > func.now())
        return conditions

    def _visible(self, stmt):
        """目录表只给出候选；读取原文前必须经公开视图实时核对授权。"""
        if self.mode == "public":
            return stmt.join(PUBLIC_VERSIONS, PUBLIC_VERSIONS.c.version_id == WorkVersion.id)
        return stmt

    @staticmethod
    def _allow_slow_count(session):
        """统计每几分钟只有一个在跑；重启后硬盘缓存是冷的，给它更长时间。"""
        session.execute(text("SET LOCAL statement_timeout = '120s'"))

    def _read_counts(self):
        """返回（各类别作品数，已索引版本数，版本总数）；公开模式只统计已审核作品。"""
        with Session(self.db) as session:
            if self._counts:
                self._allow_slow_count(session)
            counts = dict(session.execute(select(WorkSearch.genre, func.count())
                .where(*self._listed()).group_by(WorkSearch.genre)).all())
            indexed = session.scalar(select(func.count()).select_from(WorkSearch)) or 0
            versions = session.scalar(select(func.count()).select_from(WorkVersion)) or 0
        return counts, indexed, versions

    def _read_listing(self):
        """数量之外，再返回各类别（含全部）每 MARK_EVERY 首的起点作品编号。"""
        marks = {}
        with Session(self.db) as session:
            self._allow_slow_count(session)
            for name, partition in (("all", None), ("genre", WorkSearch.genre)):
                position = func.row_number().over(partition_by=partition, order_by=WorkSearch.work_id)
                listed = select(WorkSearch.genre, WorkSearch.work_id, position.label("n")).where(*self._listed()).subquery()
                for genre, work_id in session.execute(select(listed.c.genre, listed.c.work_id)
                                                      .where(listed.c.n % MARK_EVERY == 1).order_by(listed.c.work_id)):
                    marks.setdefault("all" if name == "all" else genre, []).append(work_id)
        return *self._read_counts(), marks

    def _read_cached_counts(self):
        return self._counts.get()[:3] if self._counts else self._read_counts()

    def metadata(self):
        """公开模式只统计已审核作品，避免首页泄露暂存数量；数量最多延迟 COUNT_TTL_SECONDS。"""
        counts, indexed, versions = self._read_cached_counts()
        return {"mode": self.mode, "counts": {key: counts.get(key, 0) for key in GENRES},
                "total": sum(counts.values()), "indexed_versions": indexed, "versions": versions}

    def search(self, q: str = "", field: str = "all", genre: str = "all", page: int = 1, size: int = DEFAULT_PAGE_SIZE):
        """作者／标题／标签 OR 命中；类别 AND 筛选；原文不参与关键词检索。"""
        query, conditions, offset = q.strip(), self._listed(), (page - 1) * size
        if genre != "all":
            conditions.append(WorkSearch.genre == genre)
        total = None
        if not query:
            # 先取数量再打开会话：不能占着一个连接去等另一个连接算数量，否则并发时会耗尽连接池。
            listing = self._counts.get() if self._counts else (*self._read_counts(), {})
            counts, starts = listing[0], listing[3].get(genre, [])
            nearest = min(offset // MARK_EVERY, len(starts) - 1)
            if nearest > 0:
                conditions.append(WorkSearch.work_id >= starts[nearest])
                offset -= nearest * MARK_EVERY
            total = sum(counts.values()) if genre == "all" else counts.get(genre, 0)
        else:
            matches = {name: contains(column, query) for name, column in (
                ("author", WorkSearch.normalized_author), ("title", WorkSearch.normalized_title),
                ("tag", WorkSearch.normalized_tags))}
            conditions.append(or_(*matches.values()) if field == "all" else matches[field])
        ids = select(WorkSearch.work_version_id, WorkSearch.work_id).where(*conditions)
        with Session(self.db) as session:
            if query:
                # 命中只找一遍，同时得到总数和本页编号。
                hits = ids.cte("hits").prefix_with("MATERIALIZED")
                page_ids = select(hits.c.work_version_id).order_by(hits.c.work_id).limit(size).offset(offset)
                total, versions = session.execute(select(
                    select(func.count()).select_from(hits).scalar_subquery(),
                    func.array(page_ids.scalar_subquery()))).one()
            else:
                versions = session.scalars(ids.order_by(WorkSearch.work_id).limit(size).offset(offset)).all()
            if not versions and session.scalar(select(WorkSearch.work_version_id).limit(1)) is None:
                raise SearchIndexMissing()
            rows = session.execute(self._visible(
                select(Work.public_id, Work.genre, Work.original_author_name, WorkVersion.title,
                       WorkVersion.rhythmic, WorkVersion.tags,
                       func.left(WorkVersion.content_text, 400).label("opening"))
                .join(WorkVersion, WorkVersion.work_id == Work.id)
                .where(WorkVersion.id.in_(versions), WorkVersion.is_current.is_(True),
                       Work.identity_status == "normal")).order_by(Work.id)).all() if versions else []
        return {"total": total, "page": page, "size": size, "items": [
            {"id": str(row.public_id), "genre": row.genre, "author": row.original_author_name,
             "title": row.title or row.rhythmic or "无题", "rhythmic": row.rhythmic,
             "excerpt": " ".join(row.opening.splitlines()[:2])[:90], "tags": row.tags[:5]}
            for row in rows]}

    def detail(self, public_id: UUID):
        """只返回当前可见的原文；公开模式中的作者简介亦须独立权利审核。"""
        with Session(self.db) as session:
            row = session.execute(self._visible(
                select(Work, WorkVersion).options(defer(WorkVersion.raw_payload), defer(WorkVersion.search_text))
                .join(WorkVersion, and_(WorkVersion.work_id == Work.id, WorkVersion.is_current.is_(True)))
                .where(Work.public_id == public_id, Work.identity_status == "normal"))).first()
            if row is None:
                return None
            work, version = row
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
            page = (select(WorkSearch.work_version_id).where(*self._listed())
                    .order_by(WorkSearch.work_id).offset(offset).limit(limit).subquery())
            stmt = self._visible(select(Work.public_id).join(WorkVersion, WorkVersion.work_id == Work.id)
                                 .join(page, page.c.work_version_id == WorkVersion.id)).order_by(Work.id)
            return [str(item) for item in session.scalars(stmt)]
