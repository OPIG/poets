"""把检索表扩成目录表：列表、搜索、计数只读这一张窄表。

原先每次浏览都要关联作品、版本、材料和审核四张大表；两个字的关键词也用不上三元组索引。
目录表由触发器与审核状态保持同步。它只决定“候选和数量”，展示原文前仍要经过
public_work_versions 实时核对，因此目录表即使有偏差也不会放出未获准的作品。

Revision ID: d41f7a90c2be
Revises: c84e19b3a5d1
"""
from alembic import op

revision = "d41f7a90c2be"
down_revision = "c84e19b3a5d1"
branch_labels = None
depends_on = None

FACTS = """
    SELECT v.id AS version_id, w.id AS work_id, w.genre,
           (v.is_current AND w.identity_status = 'normal') AS is_listed,
           CASE WHEN m.id IS NOT NULL AND v.is_current AND w.identity_status = 'normal'
                THEN coalesce(r.expires_at, 'infinity'::timestamptz) END AS public_until
      FROM work_versions v
      JOIN works w ON w.id = v.work_id
      LEFT JOIN public_materials m ON m.id = v.material_id AND m.kind = 'original'
                                  AND m.content_hash = v.content_hash
      LEFT JOIN rights_reviews r ON r.material_id = v.material_id AND r.is_current
"""

# 每条 SQL 只同步一次，批量审核几十万份材料时不必逐行触发。
CHANGED = {
    "works": ("UPDATE", "SELECT v.id FROM new_rows n JOIN old_rows o USING (id) JOIN work_versions v ON v.work_id = n.id "
                        "WHERE (n.identity_status, n.genre) IS DISTINCT FROM (o.identity_status, o.genre)"),
    "work_versions": ("UPDATE", "SELECT n.id FROM new_rows n JOIN old_rows o USING (id) "
                                "WHERE n.is_current IS DISTINCT FROM o.is_current"),
    "materials": ("UPDATE", "SELECT v.id FROM new_rows n JOIN old_rows o USING (id) JOIN work_versions v ON v.material_id = n.id "
                            "WHERE n.workflow_status IS DISTINCT FROM o.workflow_status"),
    "rights_reviews": ("INSERT UPDATE DELETE", None),
}
TRANSITIONS = {"INSERT": ["NEW TABLE AS new_rows"], "DELETE": ["OLD TABLE AS old_rows"],
               "UPDATE": ["OLD TABLE AS old_rows", "NEW TABLE AS new_rows"]}


def trigger_plan():
    """（表，事件，查出受影响版本的 SQL）；不同事件能用的过渡表不同，因此各建一个函数。"""
    for table, (events, query) in CHANGED.items():
        for event in events.split():
            if query is None:
                rows = " UNION ".join(f"SELECT material_id FROM {part.split()[-1]}" for part in TRANSITIONS[event])
                sql = f"SELECT v.id FROM work_versions v WHERE v.material_id IN ({rows})"
            else:
                sql = query
            yield table, event, sql


def upgrade() -> None:
    # 建表到装好触发器之间不能有写入，否则那段时间的改动不会同步。
    op.execute("LOCK TABLE works, work_versions, materials, rights_reviews, work_searches "
               "IN SHARE ROW EXCLUSIVE MODE")
    # 单字与相邻两字的词元：中文常用的一两个字关键词也能走索引。
    op.execute("""
        CREATE FUNCTION char_grams(value text) RETURNS text[]
        LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE COST 1000 AS $$
            SELECT coalesce(array_agg(DISTINCT gram), '{}'::text[])
              FROM generate_series(1, length(value)) i,
                   LATERAL (VALUES (substr(value, i, 1)), (substr(value, i, 2))) g(gram)
        $$""")
    # 新建后替换，按作品顺序紧凑存放；直接 UPDATE 全表会留下一倍的空洞。
    op.execute(f"""
        CREATE TABLE work_searches_new AS
        SELECT s.work_version_id, s.normalized_author, s.normalized_title, s.normalized_tags,
               f.work_id, f.genre, f.is_listed, f.public_until
          FROM work_searches s JOIN ({FACTS}) f ON f.version_id = s.work_version_id
         ORDER BY f.work_id, s.work_version_id""")
    op.execute("DROP TABLE work_searches")
    op.execute("ALTER TABLE work_searches_new RENAME TO work_searches")
    for name in ("work_version_id", "normalized_author", "normalized_title", "normalized_tags",
                 "work_id", "genre", "is_listed"):
        op.execute(f"ALTER TABLE work_searches ALTER COLUMN {name} SET NOT NULL")
    op.execute("""ALTER TABLE work_searches
        ADD CONSTRAINT work_searches_pkey PRIMARY KEY (work_version_id),
        ADD CONSTRAINT work_searches_work_version_id_fkey
            FOREIGN KEY (work_version_id) REFERENCES work_versions (id)""")
    for field in ("author", "title", "tags"):
        op.execute(f"CREATE INDEX ix_work_search_{field}_grams ON work_searches "
                   f"USING gin (char_grams(normalized_{field}))")
    op.execute("CREATE INDEX ix_work_search_listing ON work_searches (work_id) "
               "INCLUDE (work_version_id, genre, public_until) WHERE is_listed")
    op.execute("CREATE INDEX ix_work_search_genre_listing ON work_searches (genre, work_id) "
               "INCLUDE (work_version_id, public_until) WHERE is_listed")
    # 全文三元组索引从未被查询使用，却占用数百 MB 并拖慢写入。
    op.execute("DROP INDEX ix_work_version_search_trgm")

    op.execute(f"""
        CREATE FUNCTION fill_work_search() RETURNS trigger LANGUAGE plpgsql
        SET search_path = public, pg_temp AS $$
        BEGIN
            SELECT f.work_id, f.genre, f.is_listed, f.public_until
              INTO NEW.work_id, NEW.genre, NEW.is_listed, NEW.public_until
              FROM ({FACTS} WHERE v.id = NEW.work_version_id) f;
            RETURN NEW;
        END $$""")
    op.execute("CREATE TRIGGER fill_work_search BEFORE INSERT ON work_searches "
               "FOR EACH ROW EXECUTE FUNCTION fill_work_search()")
    # 每批 500 个：批次小，执行计划始终走主键，耗时随数量线性增长。
    op.execute(f"""
        CREATE FUNCTION sync_work_search(version_ids bigint[]) RETURNS void LANGUAGE plpgsql
        SET search_path = public, pg_temp AS $$
        BEGIN
            FOR batch_start IN 1 .. coalesce(cardinality(version_ids), 0) BY 500 LOOP
                -- 先等到行锁，下一条语句才会读到其他事务刚提交的状态。
                PERFORM 1 FROM work_searches
                  WHERE work_version_id = ANY (version_ids[batch_start:batch_start + 499])
                  ORDER BY work_version_id FOR UPDATE;
                UPDATE work_searches s
                   SET work_id = f.work_id, genre = f.genre, is_listed = f.is_listed, public_until = f.public_until
                  FROM ({FACTS} WHERE v.id = ANY (version_ids[batch_start:batch_start + 499])) f
                 WHERE s.work_version_id = f.version_id
                   AND (s.work_id, s.genre, s.is_listed, s.public_until)
                       IS DISTINCT FROM (f.work_id, f.genre, f.is_listed, f.public_until);
            END LOOP;
        END $$""")
    for table, event, sql in trigger_plan():
        name = f"sync_work_search_{table}_{event.lower()}"
        op.execute(f"""
            CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql
            SET search_path = public, pg_temp AS $$
            DECLARE
                ids bigint[] := ARRAY({sql});
            BEGIN
                IF cardinality(ids) > 0 THEN
                    PERFORM sync_work_search(ids);
                END IF;
                RETURN NULL;
            END $$""")
        op.execute(f"CREATE TRIGGER {name} AFTER {event} ON {table} "
                   f"REFERENCING {' '.join(TRANSITIONS[event])} FOR EACH STATEMENT EXECUTE FUNCTION {name}()")
    op.execute("ANALYZE work_searches")


def downgrade() -> None:
    op.execute("DROP TRIGGER fill_work_search ON work_searches")
    for table, event, _ in trigger_plan():
        name = f"sync_work_search_{table}_{event.lower()}"
        op.execute(f"DROP TRIGGER {name} ON {table}")
        op.execute(f"DROP FUNCTION {name}()")
    op.execute("DROP FUNCTION sync_work_search(bigint[])")
    op.execute("DROP FUNCTION fill_work_search()")
    for name in ("author_grams", "title_grams", "tags_grams", "listing", "genre_listing"):
        op.execute(f"DROP INDEX ix_work_search_{name}")
    op.execute("ALTER TABLE work_searches DROP COLUMN work_id, DROP COLUMN genre, "
               "DROP COLUMN is_listed, DROP COLUMN public_until")
    op.execute("DROP FUNCTION char_grams(text)")
    for field in ("author", "title", "tags"):
        op.execute(f"CREATE INDEX ix_work_search_{field}_trgm ON work_searches "
                   f"USING gin (normalized_{field} gin_trgm_ops)")
    op.execute("CREATE INDEX ix_work_version_search_trgm ON work_versions USING gin (search_text gin_trgm_ops)")
