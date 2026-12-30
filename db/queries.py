import json
import sqlite3
import pandas as pd
from pathlib import Path
from contextlib import contextmanager

DB_PATH = Path(__file__).parent.parent / "data" / "db.sqlite"

# ── 共用 SQL guard（見 CLAUDE.md 重要常識 1、8）──────────────────────────────
# election_results 的「摘要列」= district 為「全國」或舊式「地區(0, 0, 0)」。
# 總統與不分區同時有摘要列與縣市列，任何票數彙總都必須擇一，否則會重複計算。
# {t} 是 election_results 的別名。
SQL_IS_SUMMARY = "({t}.district = '全國' OR {t}.district LIKE '地區(0%')"
SQL_NOT_SUMMARY = "({t}.district != '全國' AND {t}.district NOT LIKE '地區(0%')"
# 每位候選人的總票數：優先取摘要列，沒有摘要列才 SUM 縣市列
SQL_VOTES_DEDUP = """COALESCE(
                     SUM(CASE WHEN {t}.district='全國' OR {t}.district LIKE '地區(0%' THEN {t}.votes END),
                     SUM(CASE WHEN {t}.district!='全國' AND {t}.district NOT LIKE '地區(0%' THEN {t}.votes END)
                   )"""
# 總統選舉正、副總統各有一組票數相同的列，跨候選人彙總只能算正總統
SQL_NOT_VP = "COALESCE(c.background, '正總統') != '副總統'"


@contextmanager
def get_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
    finally:
        conn.close()


def init_db():
    with get_connection() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS elections (
                election_id INTEGER PRIMARY KEY,
                name        TEXT NOT NULL,
                type        TEXT NOT NULL,
                date        DATE NOT NULL,
                status      TEXT NOT NULL,
                description TEXT,
                theme_id    TEXT UNIQUE
            );
            CREATE TABLE IF NOT EXISTS parties (
                party_id     INTEGER PRIMARY KEY,
                name         TEXT NOT NULL,
                abbreviation TEXT NOT NULL,
                color_hex    TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS candidates (
                candidate_id INTEGER PRIMARY KEY,
                name         TEXT NOT NULL,
                party_id     INTEGER REFERENCES parties(party_id),
                election_id  INTEGER REFERENCES elections(election_id),
                district     TEXT,
                background   TEXT,
                platform     TEXT,
                UNIQUE(name, election_id)
            );
            CREATE TABLE IF NOT EXISTS seats (
                seat_id     INTEGER PRIMARY KEY,
                election_id INTEGER REFERENCES elections(election_id),
                party_id    INTEGER REFERENCES parties(party_id),
                level       TEXT NOT NULL,
                count       INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS election_results (
                result_id    INTEGER PRIMARY KEY,
                election_id  INTEGER REFERENCES elections(election_id),
                candidate_id INTEGER REFERENCES candidates(candidate_id),
                district     TEXT,
                votes        INTEGER NOT NULL,
                elected      BOOLEAN NOT NULL DEFAULT 0,
                UNIQUE(election_id, candidate_id, district)
            );
        """)
        conn.commit()


# ── Elections ──────────────────────────────────────────────────────────────────

def get_all_elections() -> pd.DataFrame:
    with get_connection() as conn:
        return pd.read_sql_query(
            "SELECT * FROM elections ORDER BY date DESC", conn
        )


def get_elections_by_status(status: str) -> pd.DataFrame:
    with get_connection() as conn:
        return pd.read_sql_query(
            "SELECT * FROM elections WHERE status = ? ORDER BY date DESC",
            conn, params=(status,)
        )


def get_election_milestones(vote_date: str | None = None) -> pd.DataFrame:
    """選舉時程里程碑；未指定 vote_date 時回傳最近一個未來投票日的時程"""
    with get_connection() as conn:
        if vote_date is None:
            row = conn.execute(
                "SELECT MIN(vote_date) FROM election_milestones WHERE vote_date >= date('now')"
            ).fetchone()
            vote_date = row[0] if row else None
        if vote_date is None:
            return pd.DataFrame()
        return pd.read_sql_query(
            """SELECT vote_date, date, date_end, label, note, source_url
               FROM election_milestones WHERE vote_date = ? ORDER BY date""",
            conn, params=(vote_date,)
        )


def get_recall_results(election_id: int | None = None) -> pd.DataFrame:
    """罷免投票結果；未指定 election_id 時回傳全部（新→舊）"""
    with get_connection() as conn:
        sql = """SELECT r.election_id, e.name AS election_name, e.date,
                        r.target_name, r.target_office, r.party, r.district,
                        r.electors, r.threshold_votes, r.agree_votes, r.disagree_votes,
                        r.valid_votes, r.invalid_votes, r.total_votes,
                        r.threshold_met, r.passed, r.note, r.source_url
                 FROM recall_results r JOIN elections e ON e.election_id=r.election_id"""
        if election_id is not None:
            return pd.read_sql_query(
                sql + " WHERE r.election_id=? ORDER BY r.agree_votes DESC",
                conn, params=(election_id,))
        return pd.read_sql_query(sql + " ORDER BY e.date DESC, r.agree_votes DESC", conn)


def get_referendums() -> list[dict]:
    """全國性公投（新→舊），每案附縣市結果"""
    with get_connection() as conn:
        refs = pd.read_sql_query(
            "SELECT * FROM referendums ORDER BY vote_date DESC, case_type, case_no DESC", conn)
        areas = pd.read_sql_query(
            "SELECT * FROM referendum_area_results ORDER BY ref_id, votable_population DESC", conn)
    by_ref: dict[int, list[dict]] = {}
    for a in areas.to_dict("records"):
        by_ref.setdefault(a.pop("ref_id"), []).append(a)
    out = []
    for r in refs.to_dict("records"):
        r.pop("theme_id", None)
        r["areas"] = by_ref.get(r["ref_id"], [])
        out.append(r)
    return out


def get_election_by_id(election_id: int) -> dict | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT e.*, rs.source_url AS results_source_url, rs.data_time AS results_data_time, "
            "rs.note AS results_note "
            "FROM elections e LEFT JOIN result_sources rs ON rs.election_id = e.election_id "
            "WHERE e.election_id = ?", (election_id,)
        ).fetchone()
        return dict(row) if row else None


# ── Candidates ─────────────────────────────────────────────────────────────────

def get_candidates_by_election(election_id: int, county: str | None = None) -> pd.DataFrame:
    """county：只取選區以該縣市開頭者（村里長 1.4 萬人，前端按縣市分頁取）。"""
    county_sql = "AND c.district LIKE ? || '%'" if county else ""
    params = (election_id, county) if county else (election_id,)
    with get_connection() as conn:
        return pd.read_sql_query(
            f"""
            SELECT c.candidate_id, c.name, c.district, c.background, c.platform,
                   c.photo_path, bp.ballot_no,
                   p.name AS party_name, p.abbreviation, p.color_hex,
                   {SQL_VOTES_DEDUP.format(t="r")} AS votes,
                   MAX(r.elected) AS elected,
                   -- 上一屆（5 年內、同類型）同縣市同名者當選的年份；用來標「2022 當選」。
                   -- 以「同名＋同縣市＋同類型」判定，前端文字寫「當選」而非斷定為同一人現任
                   (SELECT MAX(substr(pe.date, 1, 4))
                      FROM elections pe
                      JOIN election_results pr ON pr.election_id = pe.election_id AND pr.elected = 1
                      JOIN candidates pc ON pc.candidate_id = pr.candidate_id
                     WHERE pe.type = ce.type AND pe.date < ce.date
                       AND pe.date >= date(ce.date, '-5 years')
                       AND pc.name = c.name
                       AND substr(pr.district, 1, 3) = substr(c.district, 1, 3)) AS prev_win_year
            FROM candidates c
            JOIN elections ce ON ce.election_id = c.election_id
            LEFT JOIN parties p ON c.party_id = p.party_id
            LEFT JOIN candidate_bulletin_profiles bp ON bp.candidate_id = c.candidate_id
            LEFT JOIN election_results r ON r.candidate_id = c.candidate_id
                                        AND r.election_id = c.election_id
            WHERE c.election_id = ? {county_sql}
            GROUP BY c.candidate_id
            ORDER BY votes DESC NULLS LAST, c.district, bp.ballot_no, c.candidate_id
            """,
            conn, params=params
        )


def get_candidate_county_counts(election_id: int) -> list[dict]:
    """各縣市候選人數（選區字串前三字為縣市名）。"""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT substr(district, 1, 3) AS county, COUNT(*) AS n FROM candidates "
            "WHERE election_id = ? GROUP BY county", (election_id,)).fetchall()
    return [{"county": r["county"], "n": r["n"]} for r in rows]


def get_candidate_by_id(candidate_id: int) -> dict | None:
    with get_connection() as conn:
        row = conn.execute(
            f"""
            SELECT c.*, p.name AS party_name, p.abbreviation, p.color_hex,
                   {SQL_VOTES_DEDUP.format(t="r")} AS votes,
                   MAX(r.elected) AS elected
            FROM candidates c
            LEFT JOIN parties p ON c.party_id = p.party_id
            LEFT JOIN election_results r ON r.candidate_id = c.candidate_id
            WHERE c.candidate_id = ?
            GROUP BY c.candidate_id
            """,
            (candidate_id,)
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["bulletin"] = get_bulletin_profile(conn, candidate_id)
        return d


def get_bulletin_profile(conn, candidate_id: int) -> dict | None:
    """選舉公報刊登的候選人資料（2026 起）。學經歷為公報逐行原文。"""
    r = conn.execute(
        "SELECT ballot_no, gender, birth_date_raw, birthplace, party_raw, education, career, "
        "       source_url, source_page FROM candidate_bulletin_profiles WHERE candidate_id=?",
        (candidate_id,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["education"] = json.loads(d["education"] or "[]")
    d["career"] = json.loads(d["career"] or "[]")
    return d


# ── Election results ───────────────────────────────────────────────────────────

def get_results_by_election(election_id: int, district: str | None = None) -> pd.DataFrame:
    with get_connection() as conn:
        if district:
            return pd.read_sql_query(
                """
                SELECT er.district, c.name AS candidate_name, c.background,
                       p.name AS party_name, p.color_hex,
                       er.votes, er.elected
                FROM election_results er
                JOIN candidates c ON er.candidate_id = c.candidate_id
                LEFT JOIN parties p ON c.party_id = p.party_id
                WHERE er.election_id = ? AND er.district = ?
                ORDER BY er.votes DESC
                """,
                conn, params=(election_id, district)
            )
        return pd.read_sql_query(
            """
            SELECT er.district, c.name AS candidate_name, c.background,
                   p.name AS party_name, p.color_hex,
                   er.votes, er.elected
            FROM election_results er
            JOIN candidates c ON er.candidate_id = c.candidate_id
            LEFT JOIN parties p ON c.party_id = p.party_id
            WHERE er.election_id = ?
            ORDER BY er.district, er.votes DESC
            """,
            conn, params=(election_id,)
        )


def get_national_totals(election_id: int) -> pd.DataFrame:
    """各候選人全國得票加總"""
    with get_connection() as conn:
        return pd.read_sql_query(
            f"""
            SELECT c.name AS candidate_name,
                   p.name AS party_name, p.color_hex,
                   {SQL_VOTES_DEDUP.format(t="er")} AS total_votes
            FROM election_results er
            JOIN candidates c ON er.candidate_id = c.candidate_id
            LEFT JOIN parties p ON c.party_id = p.party_id
            WHERE er.election_id = ?
            GROUP BY er.candidate_id
            ORDER BY total_votes DESC
            """,
            conn, params=(election_id,)
        )


def get_total_votes_by_election(election_id: int) -> int:
    """選舉有效票總數（每位候選人先去重摘要/縣市列，總統再排除副總統列）"""
    with get_connection() as conn:
        row = conn.execute(
            f"""
            SELECT SUM(v) FROM (
                SELECT {SQL_VOTES_DEDUP.format(t="er")} AS v
                FROM election_results er
                JOIN candidates c ON er.candidate_id = c.candidate_id
                WHERE er.election_id = ? AND {SQL_NOT_VP}
                GROUP BY er.candidate_id
            )
            """,
            (election_id,)
        ).fetchone()
        return int(row[0]) if row and row[0] else 0


# ── Parties & Seats ────────────────────────────────────────────────────────────

def get_all_parties() -> pd.DataFrame:
    with get_connection() as conn:
        return pd.read_sql_query(
            "SELECT * FROM parties ORDER BY party_id", conn
        )


def get_election_cycles_with_results() -> pd.DataFrame:
    """各選舉週期（投票日）的摘要，只取有當選資料的"""
    with get_connection() as conn:
        return pd.read_sql_query(
            """
            SELECT e.date, GROUP_CONCAT(DISTINCT e.type) AS types,
                   COUNT(er.result_id) AS total_elected
            FROM elections e
            JOIN election_results er ON e.election_id = er.election_id
            WHERE er.elected = 1
            GROUP BY e.date
            ORDER BY e.date DESC
            """,
            conn
        )


def get_party_results_by_date(date: str) -> pd.DataFrame:
    """指定投票日，各政黨當選人數（跨所有選舉類型）"""
    with get_connection() as conn:
        return pd.read_sql_query(
            """
            SELECT p.name AS party_name, p.color_hex,
                   e.type AS election_type,
                   e.description,
                   COUNT(*) AS elected_count
            FROM election_results er
            JOIN candidates c ON er.candidate_id = c.candidate_id
            JOIN elections e ON er.election_id = e.election_id
            LEFT JOIN parties p ON c.party_id = p.party_id
            WHERE e.date = ? AND er.elected = 1
              AND (e.description IS NULL OR e.description != '不分區政黨')
            GROUP BY c.party_id, e.type, e.description
            ORDER BY e.type, elected_count DESC
            """,
            conn, params=(date,)
        )


def get_elected_count_by_election() -> pd.DataFrame:
    """各選舉的當選人數"""
    with get_connection() as conn:
        return pd.read_sql_query(
            """
            SELECT e.election_id,
                   COUNT(er.result_id) AS elected_count
            FROM elections e
            LEFT JOIN election_results er ON er.election_id = e.election_id
                                         AND er.elected = 1
            GROUP BY e.election_id
            """,
            conn
        )


def get_presidential_vote_trend() -> pd.DataFrame:
    """歷屆總統選舉各候選人得票，依日期排序（只取正總統，避免正副重複計票）"""
    with get_connection() as conn:
        return pd.read_sql_query(
            f"""
            SELECT e.date, c.name AS candidate_name,
                   p.name AS party_name,
                   {SQL_VOTES_DEDUP.format(t="er")} AS votes
            FROM election_results er
            JOIN candidates c ON er.candidate_id = c.candidate_id
            JOIN elections e ON er.election_id = e.election_id
            LEFT JOIN parties p ON c.party_id = p.party_id
            WHERE e.type = 'presidential'
              AND {SQL_NOT_VP}
            GROUP BY e.election_id, c.candidate_id
            ORDER BY e.date, votes DESC
            """,
            conn
        )


def get_party_list_vote_trend() -> pd.DataFrame:
    """歷屆不分區政黨票，依日期排序。

    僅取 election_results.votes > 0 的政黨層級 row，排除後加入的
    34 位「不分區當選人候選人」row（他們票數=0）。
    """
    with get_connection() as conn:
        return pd.read_sql_query(
            """
            SELECT e.date, c.name AS party_name,
                   er.votes, er.elected
            FROM election_results er
            JOIN candidates c ON er.candidate_id = c.candidate_id
            JOIN elections e ON er.election_id = e.election_id
            WHERE e.description = '不分區政黨'
              AND er.votes > 0
            ORDER BY e.date, er.votes DESC
            """,
            conn
        )


def get_party_list_votes_by_date(date: str) -> pd.DataFrame:
    """立委不分區政黨票得票數（有資料才會有結果）"""
    with get_connection() as conn:
        return pd.read_sql_query(
            """
            SELECT c.name AS party_name,
                   er.votes,
                   er.elected
            FROM election_results er
            JOIN candidates c ON er.candidate_id = c.candidate_id
            JOIN elections e ON er.election_id = e.election_id
            WHERE e.date = ? AND e.description = '不分區政黨'
              AND er.votes > 0
            ORDER BY er.votes DESC
            """,
            conn, params=(date,)
        )


def get_seats_by_election(election_id: int) -> pd.DataFrame:
    with get_connection() as conn:
        return pd.read_sql_query(
            """
            SELECT p.name AS party_name, p.abbreviation, p.color_hex,
                   s.level, s.count
            FROM seats s
            JOIN parties p ON s.party_id = p.party_id
            WHERE s.election_id = ?
            ORDER BY s.count DESC
            """,
            conn, params=(election_id,)
        )


def get_person_targets(name: str) -> list[dict]:
    """取得某政治人物的所有政見追蹤目標（含進度資料點、多來源、父子結構）。

    回傳：父目標列表，每個父目標含 children[] 陣列。
    """
    with get_connection() as conn:
        tables = [r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='platform_targets'"
        )]
        if not tables:
            return []
        # 確認 v2 欄位存在（容錯）
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(platform_targets)")]
        has_parent = "parent_target_id" in cols
        has_kind = "data_source_kind" in cols
        has_rank = "rank" in cols
        has_pps = bool([r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='platform_progress_sources'"
        )])

        targets = conn.execute("""
            SELECT t.*,
                   e.name AS election_name, e.date AS election_date
            FROM platform_targets t
            LEFT JOIN elections e ON t.election_id = e.election_id
            WHERE t.person_name = ?
            ORDER BY t.rank, t.target_id
        """, (name,)).fetchall() if has_rank else conn.execute("""
            SELECT t.*,
                   e.name AS election_name, e.date AS election_date
            FROM platform_targets t
            LEFT JOIN elections e ON t.election_id = e.election_id
            WHERE t.person_name = ?
            ORDER BY t.category, t.target_id
        """, (name,)).fetchall()

        # 載入所有 progress + sources
        targets_by_id = {}
        for t in targets:
            row = dict(t)
            progress_rows = conn.execute("""
                SELECT progress_id, recorded_at, current_value, note, source_url
                FROM platform_target_progress
                WHERE target_id = ?
                ORDER BY recorded_at, progress_id
            """, (t["target_id"],)).fetchall()
            progress = []
            for p in progress_rows:
                p_dict = dict(p)
                # 多來源
                if has_pps:
                    src_rows = conn.execute("""
                        SELECT url, source_type, publisher, authority_level
                        FROM platform_progress_sources
                        WHERE progress_id = ?
                        ORDER BY authority_level, source_id
                    """, (p["progress_id"],)).fetchall()
                    p_dict["sources"] = [dict(s) for s in src_rows]
                else:
                    p_dict["sources"] = []
                progress.append(p_dict)
            row["progress"] = progress

            # 進度百分比：無 baseline 視為從 0 起算；超標不 cap（170% 是有意義的資訊）
            baseline = t["baseline_value"]
            target = t["target_value"]
            latest = progress[-1]["current_value"] if progress else None
            if target is not None and latest is not None:
                base = baseline if baseline is not None else 0
                if target != base:
                    pct = (latest - base) / (target - base) * 100
                    row["progress_pct"] = round(max(0.0, pct), 1)
                else:
                    row["progress_pct"] = None
                row["latest_value"] = latest
            else:
                row["progress_pct"] = None
                row["latest_value"] = None
            row["children"] = []
            targets_by_id[t["target_id"]] = row

        # 組成樹狀
        roots = []
        for tid, t in targets_by_id.items():
            parent_id = t.get("parent_target_id") if has_parent else None
            if parent_id and parent_id in targets_by_id:
                targets_by_id[parent_id]["children"].append(t)
            else:
                roots.append(t)
        return roots


def get_person_profile(name: str) -> dict:
    """聚合「同姓名」候選人跨選舉的所有資料。

    返回：候選人基本資料 + 每次參選紀錄（選舉、選區、政黨、得票、政見統計）。
    注意：同名候選人會合併。
    """
    with get_connection() as conn:
        # 候選人 id（同一姓名可能有多個 id，因為每場選舉新建一筆 candidate）
        # 將 election_results 按 candidate_id 聚合：
        # SUM(votes) 取得全國總票，MAX(elected) 表是否當選；
        # 避免總統選舉因為有「全國」與 22 個縣市的 row 而出現多筆。
        # 同一候選人若有多個 district（如 presidential per-county）只算一次。
        candidate_rows = conn.execute(f"""
            SELECT c.candidate_id, c.election_id, c.party_id, c.background,
                   c.district AS cand_district, c.photo_path,
                   p.name AS party_name, p.color_hex,
                   e.name AS election_name, e.type AS election_type,
                   e.date AS election_date, e.description AS election_desc,
                   -- 優先取全國摘要列；若無則取任一縣市
                   COALESCE(
                     c.district,
                     MAX(CASE WHEN {SQL_IS_SUMMARY.format(t="er")} THEN er.district END),
                     MIN(er.district)
                   ) AS district,
                   {SQL_VOTES_DEDUP.format(t="er")} AS votes,
                   MAX(er.elected) AS elected,
                   (SELECT COUNT(*) FROM platforms pl
                    WHERE pl.candidate_id = c.candidate_id) AS platform_count,
                   (SELECT COUNT(*) FROM platform_sources ps
                    WHERE ps.candidate_id = c.candidate_id
                          AND ps.source_type = 'image_platform') AS image_count
            FROM candidates c
            LEFT JOIN parties p ON c.party_id = p.party_id
            LEFT JOIN elections e ON c.election_id = e.election_id
            LEFT JOIN election_results er
                ON er.candidate_id = c.candidate_id
                   AND er.election_id = c.election_id
            WHERE c.name = ?
              -- 村里長 1.4 萬人同名機率高，個人頁按姓名合併會把不同人混在一起，先不併入
              AND COALESCE(e.type, '') != 'village_chief'
            GROUP BY c.candidate_id
            ORDER BY e.date DESC
        """, (name,)).fetchall()

        if not candidate_rows:
            return None  # type: ignore

        # 統整資料
        photo = None
        background = None
        for r in candidate_rows:
            if r["photo_path"] and not photo:
                photo = r["photo_path"]
            # 2026 登記階段的「[登記中未經審定]」是狀態標記，不是簡介，不能蓋掉舊屆資料
            if r["background"] and not background and not r["background"].startswith("[登記中"):
                background = r["background"]

        # 維基百科補的資料（同姓名取最新）
        bg_source_row = conn.execute(
            "SELECT background_source FROM candidates "
            "WHERE name=? AND background_source IS NOT NULL "
            "ORDER BY candidate_id DESC LIMIT 1",
            (name,),
        ).fetchone()
        background_source = bg_source_row["background_source"] if bg_source_row else None

        # 立法院官方學經歷 + 問政數據（同姓名取最新一屆）
        official_row = conn.execute(
            "SELECT edu_official, career_official, committees_official, official_source, "
            "       proposals_count, interpellations_count, votes_count "
            "FROM candidates WHERE name=? AND edu_official IS NOT NULL "
            "ORDER BY candidate_id DESC LIMIT 1",
            (name,),
        ).fetchone()
        official = dict(official_row) if official_row else None

        races = []
        seen_keys = set()
        for r in candidate_rows:
            key = (r["election_id"], r["district"] or "")
            if key in seen_keys:
                continue
            seen_keys.add(key)
            race_dict = {
                "candidate_id": r["candidate_id"],
                "election_id": r["election_id"],
                "election_name": r["election_name"],
                "election_type": r["election_type"],
                "election_date": r["election_date"],
                "election_description": r["election_desc"],
                "district": r["district"],
                "party_name": r["party_name"],
                "color_hex": r["color_hex"],
                "votes": r["votes"],
                "elected": r["elected"],
                "platform_count": r["platform_count"],
                "image_count": r["image_count"],
                "background": r["background"],
                "photo_path": r["photo_path"],
                "bulletin": get_bulletin_profile(conn, r["candidate_id"]),
            }
            # presidential：列出該候選人「在哪些縣市得票最高（勝選）」
            if r["election_type"] == "presidential":
                county_rows = conn.execute(f"""
                    SELECT er.district,
                           er.votes AS my_votes,
                           (SELECT MAX(er2.votes) FROM election_results er2
                            WHERE er2.election_id = er.election_id
                              AND er2.district = er.district) AS max_votes
                    FROM election_results er
                    WHERE er.election_id = ? AND er.candidate_id = ?
                      AND {SQL_NOT_SUMMARY.format(t="er")}
                """, (r["election_id"], r["candidate_id"])).fetchall()
                counties_won = [
                    c["district"]
                    for c in county_rows
                    if c["my_votes"] is not None and c["my_votes"] == c["max_votes"]
                ]
                race_dict["counties_won"] = counties_won
                race_dict["counties_total"] = len(county_rows)
            races.append(race_dict)

        # 政黨變遷：用「依日期由早到晚」的順序記錄首次出現
        # races 是 DESC 排序，需要反向迭代
        parties = []
        for r in reversed(races):
            p = r["party_name"] or "無黨籍"
            if not parties or parties[-1]["party"] != p:
                parties.append({
                    "party": p,
                    "color_hex": r["color_hex"],
                    "from_date": r["election_date"],
                })

        total_races = len(races)
        total_wins = sum(1 for r in races if r["elected"] == 1)
        # 尚未投票的選舉（2026）不算進勝選率，否則新人會顯示「勝選率 0%」
        import datetime as _dt
        today = _dt.date.today().isoformat()
        decided = [r for r in races if (r["election_date"] or "") < today]
        upcoming_races = total_races - len(decided)

        profile = {
            "name": name,
            "photo_path": photo,
            "background": background,
            "background_source": background_source,
            "edu_official": official["edu_official"] if official else None,
            "career_official": official["career_official"] if official else None,
            "committees_official": official["committees_official"] if official else None,
            "official_source": official["official_source"] if official else None,
            "proposals_count": official["proposals_count"] if official else None,
            "interpellations_count": official["interpellations_count"] if official else None,
            "votes_count": official["votes_count"] if official else None,
            "total_races": total_races,
            "total_wins": total_wins,
            "win_rate": total_wins / len(decided) if decided else 0,
            "decided_races": len(decided),
            "upcoming_races": upcoming_races,
            "races": races,
            "party_history": parties,
            "recalls": [dict(r) for r in conn.execute("""
                SELECT rr.election_id, e.name AS election_name, e.date,
                       rr.target_office, rr.district, rr.agree_votes, rr.disagree_votes,
                       rr.threshold_votes, rr.threshold_met, rr.passed, rr.note, rr.source_url
                FROM recall_results rr JOIN elections e ON e.election_id = rr.election_id
                WHERE rr.target_name = ? ORDER BY e.date""", (name,)).fetchall()],
            "asset_declarations": [dict(r) for r in conn.execute("""
                SELECT ad.decl_id, ad.candidate_id, e.name AS election_name, e.date,
                       ad.name AS declared_name, ad.election_type, ad.district,
                       ad.correction_no, ad.name_variant, ad.pdf_url, ad.source_url,
                       ad.announced_at, ad.totals_note
                FROM asset_declarations ad
                JOIN candidates c ON c.candidate_id = ad.candidate_id
                JOIN elections e ON e.election_id = c.election_id
                WHERE c.name = ? AND ad.is_latest = 1
                ORDER BY e.date DESC""", (name,)).fetchall()],
        }
        # 議會書面質詢（目前只有臺北市議會第 11–14 屆）：須該人確實是該屆臺北市議員參選人
        profile["council_questions"] = []
        for term, eids in COUNCIL_TERMS.items():
            if not conn.execute(f"""
                SELECT 1 FROM candidates c JOIN election_results er ON er.candidate_id = c.candidate_id
                WHERE c.name = ? AND c.election_id IN ({",".join(map(str, eids))})
                  AND er.elected = 1 AND COALESCE(NULLIF(c.district, ''), er.district) LIKE '臺北市%'""",
                (name,)).fetchone():
                continue
            stats = conn.execute("""
                SELECT COUNT(*) AS n, MIN(asked_on) AS first_on, MAX(asked_on) AS last_on
                FROM council_written_questions
                WHERE council = '臺北市議會' AND term = ? AND councillor = ?""", (term, name)).fetchone()
            per = sorted(r[0] for r in conn.execute("""
                SELECT COUNT(*) FROM council_written_questions
                WHERE council = '臺北市議會' AND term = ? GROUP BY councillor""", (term,)))
            depts = [dict(r) for r in conn.execute("""
                SELECT dept, COUNT(*) AS n FROM council_written_questions
                WHERE council = '臺北市議會' AND term = ? AND councillor = ?
                GROUP BY dept ORDER BY n DESC""", (term, name))]
            recent = [dict(r) for r in conn.execute("""
                SELECT asked_on, dept, title FROM council_written_questions
                WHERE council = '臺北市議會' AND term = ? AND councillor = ?
                ORDER BY asked_on DESC LIMIT 8""", (term, name))]
            profile["council_questions"].insert(0, {
                "council": "臺北市議會", "term": term, "count": stats["n"],
                "first_on": stats["first_on"], "last_on": stats["last_on"],
                "median_all": per[len(per) // 2] if per else None, "n_councillors": len(per),
                "rank": 1 + sum(1 for x in per if x > stats["n"]),
                "by_dept": depts, "recent": recent,
                "source_url": "https://gaz.tcc.gov.tw/search/dq/deptID/result.html",
            })
        profile["political_donations"] = [dict(r) for r in conn.execute("""
            SELECT pdr.*, e.name AS candidate_election_name
            FROM political_donation_reports pdr
            JOIN candidates c ON c.candidate_id = pdr.candidate_id
            JOIN elections e ON e.election_id = c.election_id
            WHERE c.name = ? ORDER BY pdr.report_id""", (name,)).fetchall()]
        for pd in profile["political_donations"]:
            pd["top_donors"] = [dict(r) for r in conn.execute("""
                SELECT kind, donor_name, amount, n_tx FROM political_donation_donors
                WHERE report_id = ? ORDER BY amount DESC LIMIT 10""", (pd["report_id"],))]
            pd["n_org_donors"] = conn.execute(
                "SELECT COUNT(*) FROM political_donation_donors WHERE report_id = ?",
                (pd["report_id"],)).fetchone()[0]
        for ad in profile["asset_declarations"]:
            rows = conn.execute(
                "SELECT field, value, page FROM asset_declaration_totals WHERE decl_id = ?",
                (ad["decl_id"],)).fetchall()
            ad["totals"] = {r["field"]: r["value"] for r in rows} or None
            ad["totals_pages"] = {r["field"]: r["page"] for r in rows} or None
        return profile


def get_person_platform_comparison(name: str) -> dict | None:
    """同一人同類型選舉的最近兩屆政見對照（跨屆連任/再戰比較）。

    回傳 None 表示該人沒有兩屆同類型且都有政見的參選紀錄。
    """
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT c.candidate_id, e.election_id, e.name AS election_name,
                   e.type, e.date, pl.content,
                   (SELECT MAX(er.elected) FROM election_results er
                    WHERE er.candidate_id = c.candidate_id) AS elected
            FROM candidates c
            JOIN elections e ON e.election_id = c.election_id
            JOIN platforms pl ON pl.candidate_id = c.candidate_id
            WHERE c.name = ?
            ORDER BY e.date DESC
        """, (name,)).fetchall()
        # 找同 type 的最近兩屆
        by_type: dict[str, list] = {}
        for r in rows:
            by_type.setdefault(r["type"], []).append(r)
        pair = next((v[:2] for v in by_type.values() if len(v) >= 2), None)
        if not pair:
            return None
        newer, older = pair

        def topics_of(candidate_id: int) -> list[str]:
            return [r[0] for r in conn.execute("""
                SELECT DISTINCT pt.name FROM platform_topic_links ptl
                JOIN platform_topics pt ON pt.topic_id = ptl.topic_id
                JOIN platforms pl ON pl.platform_id = ptl.platform_id
                WHERE pl.candidate_id = ? ORDER BY ptl.score DESC
            """, (candidate_id,)).fetchall()]

        t_new, t_old = topics_of(newer["candidate_id"]), topics_of(older["candidate_id"])

        def pack(r):
            return {
                "election_id": r["election_id"], "election_name": r["election_name"],
                "date": r["date"], "content": r["content"], "elected": r["elected"],
            }
        return {
            "person_name": name,
            "election_type": newer["type"],
            "older": pack(older),
            "newer": pack(newer),
            "topics_continued": [t for t in t_new if t in t_old],
            "topics_added": [t for t in t_new if t not in t_old],
            "topics_dropped": [t for t in t_old if t not in t_new],
        }


def unified_search(query: str, limit: int = 50) -> dict:
    """跨站搜尋：候選人、政黨、選舉、政見內容。"""
    q_like = f"%{query}%"
    with get_connection() as conn:
        # 1. 候選人（按出現次數聚合）
        candidates = conn.execute("""
            SELECT c.name, COUNT(DISTINCT c.election_id) AS election_count,
                   MIN(c.election_id) AS sample_election_id,
                   MAX(CASE WHEN er.elected = 1 THEN 1 ELSE 0 END) AS ever_elected,
                   GROUP_CONCAT(DISTINCT p.name) AS parties
            FROM candidates c
            LEFT JOIN election_results er
                ON er.candidate_id = c.candidate_id
            LEFT JOIN parties p ON c.party_id = p.party_id
            WHERE c.name LIKE ?
            GROUP BY c.name
            ORDER BY election_count DESC, ever_elected DESC
            LIMIT ?
        """, (q_like, limit)).fetchall()

        # 2. 政黨
        parties = conn.execute("""
            SELECT party_id, name, abbreviation, color_hex
            FROM parties
            WHERE name LIKE ? OR abbreviation LIKE ?
            LIMIT ?
        """, (q_like, q_like, limit)).fetchall()

        # 3. 選舉
        elections = conn.execute("""
            SELECT election_id, name, type, date, status, description
            FROM elections
            WHERE name LIKE ? OR description LIKE ?
            ORDER BY date DESC
            LIMIT ?
        """, (q_like, q_like, limit)).fetchall()

        # 4. 政見內容（取前 N 個 snippet）
        platforms = conn.execute("""
            SELECT pl.platform_id, pl.candidate_id, pl.election_id, pl.content,
                   c.name AS candidate_name,
                   p.name AS party_name, p.color_hex,
                   e.name AS election_name, e.date AS election_date
            FROM platforms pl
            JOIN candidates c ON pl.candidate_id = c.candidate_id
            JOIN elections e ON pl.election_id = e.election_id
            LEFT JOIN parties p ON c.party_id = p.party_id
            WHERE pl.content LIKE ?
            ORDER BY e.date DESC
            LIMIT ?
        """, (q_like, limit)).fetchall()

        # 5. OCR 文字
        ocr_cols = [r["name"] for r in conn.execute("PRAGMA table_info(platform_sources)")]
        ocr_hits = []
        if "ocr_text" in ocr_cols:
            ocr_rows = conn.execute("""
                SELECT ps.candidate_id, ps.election_id, ps.ocr_text, ps.local_path,
                       c.name AS candidate_name,
                       p.name AS party_name, p.color_hex,
                       e.name AS election_name, e.date AS election_date
                FROM platform_sources ps
                JOIN candidates c ON ps.candidate_id = c.candidate_id
                JOIN elections e ON ps.election_id = e.election_id
                LEFT JOIN parties p ON c.party_id = p.party_id
                WHERE ps.source_type = 'image_platform' AND ps.ocr_text LIKE ?
                ORDER BY e.date DESC
                LIMIT ?
            """, (q_like, limit)).fetchall()
            # 抽取包含關鍵字的片段
            for r in ocr_rows:
                text = r["ocr_text"]
                idx = text.find(query)
                if idx == -1:
                    continue
                start = max(0, idx - 40)
                end = min(len(text), idx + len(query) + 80)
                snippet = ("..." if start > 0 else "") + text[start:end] + ("..." if end < len(text) else "")
                ocr_hits.append({
                    **dict(r),
                    "snippet": snippet,
                })

        # 為 platforms 也產生 snippet
        platforms_with_snippet = []
        for r in platforms:
            content = r["content"]
            idx = content.find(query)
            if idx == -1:
                idx = 0
            start = max(0, idx - 40)
            end = min(len(content), idx + len(query) + 80)
            snippet = ("..." if start > 0 else "") + content[start:end] + ("..." if end < len(content) else "")
            platforms_with_snippet.append({
                **dict(r),
                "snippet": snippet,
            })

        return {
            "query": query,
            "candidates": [dict(r) for r in candidates],
            "parties": [dict(r) for r in parties],
            "elections": [dict(r) for r in elections],
            "platforms": platforms_with_snippet,
            "ocr": ocr_hits,
            "total": (
                len(candidates) + len(parties) + len(elections)
                + len(platforms_with_snippet) + len(ocr_hits)
            ),
        }


def get_legislative_seats(year: str) -> dict:
    """回傳指定年份立法院席次組成。
    113 席 = 73 區域 + 3 山地原住民 + 3 平地原住民 + 34 不分區（Hare quota）
    """
    import math
    with get_connection() as conn:
        # 找到該年的選舉 ID
        elections = conn.execute("""
            SELECT election_id, description FROM elections
            WHERE type = 'legislative' AND date LIKE ?
        """, (f"{year}%",)).fetchall()
        if not elections:
            return {"parties": [], "members": []}

        ids = {e["description"]: e["election_id"] for e in elections}

        results = {
            "regional": [],     # 73
            "highland": [],     # 3
            "lowland": [],      # 3
            "party_list": [],   # 34
        }

        # ── 1. 區域立委：每選區 elected=1 一名 ──
        if "區域" in ids:
            rows = conn.execute("""
                SELECT er.district, c.name, p.name as party, p.color_hex, er.votes
                FROM election_results er
                JOIN candidates c ON er.candidate_id = c.candidate_id
                LEFT JOIN parties p ON c.party_id = p.party_id
                WHERE er.election_id = ? AND er.elected = 1
            """, (ids["區域"],)).fetchall()
            for r in rows:
                results["regional"].append({
                    "kind": "regional",
                    "district": r["district"],
                    "candidate": r["name"],
                    "party": r["party"] or "無黨籍",
                    "color_hex": r["color_hex"],
                    "votes": r["votes"],
                })

        # ── 2. 山地原住民：取前 3 高票 ──
        for kind, key, eid_key in [("highland", "山地原住民", "山地原住民"),
                                    ("lowland", "平地原住民", "平地原住民")]:
            eid = ids.get(eid_key)
            if not eid:
                continue
            rows = conn.execute("""
                SELECT c.name, p.name as party, p.color_hex, er.votes
                FROM election_results er
                JOIN candidates c ON er.candidate_id = c.candidate_id
                LEFT JOIN parties p ON c.party_id = p.party_id
                WHERE er.election_id = ?
                ORDER BY er.votes DESC LIMIT 3
            """, (eid,)).fetchall()
            for r in rows:
                results[kind].append({
                    "kind": kind,
                    "district": "全國",
                    "candidate": r["name"],
                    "party": r["party"] or "無黨籍",
                    "color_hex": r["color_hex"],
                    "votes": r["votes"],
                })

        # ── 3. 不分區：Hare quota 計算 34 席 ──
        if "不分區政黨" in ids:
            rows = conn.execute("""
                SELECT c.name as party, p.color_hex, er.votes
                FROM election_results er
                JOIN candidates c ON er.candidate_id = c.candidate_id
                LEFT JOIN parties p ON p.name = c.name
                WHERE er.election_id = ?
                ORDER BY er.votes DESC
            """, (ids["不分區政黨"],)).fetchall()

            total_seats = 34
            threshold = 0.05
            total_votes = sum(r["votes"] for r in rows)
            # 過門檻政黨
            qualifying = [r for r in rows if r["votes"] >= total_votes * threshold]
            qual_votes = sum(r["votes"] for r in qualifying)

            if qual_votes > 0:
                quota = qual_votes / total_seats
                seats_dict = {}
                remainders = {}
                for r in qualifying:
                    base = math.floor(r["votes"] / quota)
                    seats_dict[r["party"]] = base
                    remainders[r["party"]] = (r["votes"] / quota) - base

                # 用最大餘數法分配剩餘席次
                remaining = total_seats - sum(seats_dict.values())
                sorted_parties = sorted(remainders.items(), key=lambda x: -x[1])
                for i in range(remaining):
                    party = sorted_parties[i % len(sorted_parties)][0]
                    seats_dict[party] = seats_dict.get(party, 0) + 1

                for party, seats in seats_dict.items():
                    color = next((r["color_hex"] for r in rows if r["party"] == party), None)
                    # 嘗試從 candidates 表取真實 (黨內 順位) 名單
                    real_names = conn.execute("""
                        SELECT c.name, c.background
                        FROM candidates c
                        LEFT JOIN parties p ON c.party_id = p.party_id
                        WHERE c.election_id = ?
                          AND p.name = ?
                          AND c.background LIKE '不分區立委%'
                        ORDER BY c.background  -- 含「第 N 順位」字串依字典序大致符合 rank
                    """, (ids["不分區政黨"], party)).fetchall()
                    # 解析 background 取 rank
                    parsed = []
                    for nr in real_names:
                        import re as _re
                        m = _re.search(r"第\s*(\d+)\s*順位", nr["background"] or "")
                        if m:
                            parsed.append((int(m.group(1)), nr["name"]))
                    parsed.sort()
                    for i in range(seats):
                        if i < len(parsed):
                            name = parsed[i][1]
                        else:
                            name = f"({party} 第 {i+1} 順位)"
                        results["party_list"].append({
                            "kind": "party_list",
                            "district": "不分區",
                            "candidate": name,
                            "party": party,
                            "color_hex": color,
                            "votes": 0,
                        })

        # ── 整合：合併所有 113 席 ──
        all_members = (results["regional"] + results["highland"] +
                       results["lowland"] + results["party_list"])

        # 計算各黨總席次
        party_counts = {}
        for m in all_members:
            p = m["party"]
            if p not in party_counts:
                party_counts[p] = {
                    "name": p, "color_hex": m["color_hex"],
                    "regional": 0, "aboriginal": 0, "party_list": 0, "total": 0,
                }
            if m["kind"] == "regional":
                party_counts[p]["regional"] += 1
            elif m["kind"] in ("highland", "lowland"):
                party_counts[p]["aboriginal"] += 1
            elif m["kind"] == "party_list":
                party_counts[p]["party_list"] += 1
            party_counts[p]["total"] += 1

        parties = sorted(party_counts.values(), key=lambda p: -p["total"])

        return {
            "year": year,
            "total_seats": len(all_members),
            "parties": parties,
            "members": all_members,
        }


def _compute_party_list_seats(conn, election_id: int, total_seats: int = 34) -> dict[str, int]:
    """Hare quota + 最大餘數法計算不分區席次。"""
    rows = conn.execute("""
        SELECT c.name AS party_name, er.votes
        FROM election_results er
        JOIN candidates c ON er.candidate_id = c.candidate_id
        WHERE er.election_id = ? AND er.elected = 1 AND er.votes > 0
    """, (election_id,)).fetchall()
    if not rows:
        return {}
    total = sum(r["votes"] for r in rows)
    if total == 0:
        return {}
    quota = total / total_seats
    base = {}
    remainder = {}
    for r in rows:
        b = int(r["votes"] // quota)
        base[r["party_name"]] = b
        remainder[r["party_name"]] = r["votes"] - b * quota
    allocated = sum(base.values())
    leftover = total_seats - allocated
    for party, _ in sorted(remainder.items(), key=lambda x: -x[1])[:leftover]:
        base[party] = base.get(party, 0) + 1
    return {p: s for p, s in base.items() if s > 0}


def get_presidential_county_winners(merge_old_counties: bool = True) -> list[dict]:
    """歷屆總統選舉各縣市勝出政黨。

    `merge_old_counties=True`：把升格前的舊縣（臺北縣/桃園縣/臺中縣/臺南縣/
    高雄縣）合併到升格後直轄市，方便跨年比較。
    `merge_old_counties=False`：保留原始名（高雄縣/高雄市等仍然分開顯示）。
    """
    case_clause = """CASE er.district
                         WHEN '臺北縣' THEN '新北市'
                         WHEN '桃園縣' THEN '桃園市'
                         WHEN '臺中縣' THEN '臺中市'
                         WHEN '臺南縣' THEN '臺南市'
                         WHEN '高雄縣' THEN '高雄市'
                         ELSE er.district
                       END""" if merge_old_counties else "er.district"
    with get_connection() as conn:
        rows = conn.execute(f"""
            WITH normalized AS (
                SELECT strftime('%Y', e.date) AS year,
                       {case_clause} AS county,
                       c.candidate_id, c.name AS candidate,
                       COALESCE(p.name, '無黨籍') AS party,
                       p.color_hex, er.votes
                FROM election_results er
                JOIN candidates c ON er.candidate_id = c.candidate_id
                JOIN elections e ON er.election_id = e.election_id
                LEFT JOIN parties p ON c.party_id = p.party_id
                WHERE e.type='presidential'
                  AND {SQL_NOT_SUMMARY.format(t="er")}
                  AND {SQL_NOT_VP}
            ),
            agg AS (
                SELECT year, county, candidate_id, candidate, party, color_hex,
                       SUM(votes) AS votes
                FROM normalized
                GROUP BY year, county, candidate_id
            ),
            per_county AS (
                SELECT year, county, candidate, party, color_hex, votes,
                       SUM(votes) OVER (PARTITION BY year, county) AS county_total,
                       RANK() OVER (PARTITION BY year, county
                                    ORDER BY votes DESC) AS rk
                FROM agg
            )
            SELECT year, county, party, color_hex,
                   ROUND(votes * 100.0 / NULLIF(county_total, 0), 2) AS pct
            FROM per_county
            WHERE rk = 1
            ORDER BY year, county
        """).fetchall()
        return [dict(r) for r in rows]


def get_mayoral_county_winners(merge_old_counties: bool = True) -> list[dict]:
    """歷屆縣市長選舉各縣市勝出政黨。

    `merge_old_counties=True`：把升格前的舊縣合併到升格後直轄市。
    `merge_old_counties=False`：保留原始名稱分開顯示。
    """
    case_clause = """CASE er.district
                         WHEN '臺北縣' THEN '新北市'
                         WHEN '桃園縣' THEN '桃園市'
                         WHEN '臺中縣' THEN '臺中市'
                         WHEN '臺南縣' THEN '臺南市'
                         WHEN '高雄縣' THEN '高雄市'
                         ELSE er.district
                       END""" if merge_old_counties else "er.district"
    with get_connection() as conn:
        rows = conn.execute(f"""
            WITH normalized AS (
                SELECT strftime('%Y', e.date) AS year,
                       e.election_id,
                       {case_clause} AS county,
                       c.name AS candidate,
                       COALESCE(p.name, '無黨籍') AS party,
                       p.color_hex,
                       er.votes
                FROM election_results er
                JOIN candidates c ON er.candidate_id = c.candidate_id
                JOIN elections e ON er.election_id = e.election_id
                LEFT JOIN parties p ON c.party_id = p.party_id
                WHERE e.type='mayoral'
                  AND er.district != '全國'
                  AND er.district NOT LIKE '地區%'
                  -- 2026 起直轄市長／縣市長分兩場，description 標場別；補選等仍排除
                  AND (e.description IS NULL OR e.description IN ('', '直轄市長', '縣市長'))
            ),
            -- 同一年同一縣市合併縣市票（高雄縣+高雄市等）
            agg AS (
                SELECT year, election_id, county, candidate, party, color_hex,
                       SUM(votes) AS votes
                FROM normalized
                GROUP BY year, county, candidate
            ),
            per_county AS (
                SELECT year, county, candidate, party, color_hex, votes,
                       SUM(votes) OVER (PARTITION BY year, county) AS county_total,
                       RANK() OVER (PARTITION BY year, county ORDER BY votes DESC) AS rk
                FROM agg
            )
            SELECT year, county, candidate, party, color_hex,
                   ROUND(votes * 100.0 / NULLIF(county_total, 0), 2) AS pct
            FROM per_county
            WHERE rk = 1
            ORDER BY year, county
        """).fetchall()
        return [dict(r) for r in rows]


def get_legislative_trend() -> list[dict]:
    """歷屆立委選舉各黨席次（區域+原住民+不分區）。

    立委選舉年份：2008、2012、2016、2020、2024（每屆 113 席）
    - 區域: 73 + 山地原住民 3 + 平地原住民 3 = 79 席
      → 直接 COUNT(elected=1)
    - 不分區: 34 席（Hare quota 配額計算）
      → 由「不分區政黨」選舉的得票率計算
    """
    with get_connection() as conn:
        # 區域 + 原住民
        regional_rows = conn.execute("""
            SELECT strftime('%Y', e.date) AS year,
                   COALESCE(p.name, '無黨籍') AS party,
                   p.color_hex,
                   COUNT(*) AS seats
            FROM election_results er
            JOIN candidates c ON er.candidate_id = c.candidate_id
            JOIN elections e ON er.election_id = e.election_id
            LEFT JOIN parties p ON c.party_id = p.party_id
            WHERE e.type='legislative' AND er.elected = 1
              AND strftime('%Y', e.date) IN ('2008','2012','2016','2020','2024')
              AND (e.description IS NULL OR e.description NOT LIKE '%不分區%')
            GROUP BY year, party
        """).fetchall()
        seat_map: dict[tuple[str, str], dict] = {}
        for r in regional_rows:
            key = (r["year"], r["party"])
            seat_map[key] = {
                "year": r["year"],
                "party": r["party"],
                "color_hex": r["color_hex"],
                "seats": r["seats"],
            }

        # 不分區（Hare quota）
        pl_elections = conn.execute("""
            SELECT election_id, strftime('%Y', date) AS year
            FROM elections
            WHERE type='legislative' AND description LIKE '%不分區%'
              AND strftime('%Y', date) IN ('2008','2012','2016','2020','2024')
        """).fetchall()
        for e in pl_elections:
            seats = _compute_party_list_seats(conn, e["election_id"])
            # 取得 color_hex
            for party_name, n in seats.items():
                color = conn.execute(
                    "SELECT color_hex FROM parties WHERE name = ?", (party_name,)
                ).fetchone()
                key = (e["year"], party_name)
                if key in seat_map:
                    seat_map[key]["seats"] += n
                else:
                    seat_map[key] = {
                        "year": e["year"],
                        "party": party_name,
                        "color_hex": color["color_hex"] if color else None,
                        "seats": n,
                    }

        out = sorted(seat_map.values(), key=lambda x: (x["year"], -x["seats"]))
        return out


def get_mayoral_history() -> pd.DataFrame:
    """歷屆縣市長選舉當選結果（含補選、重新選舉）"""
    with get_connection() as conn:
        return pd.read_sql_query(
            """
            SELECT e.date, er.district, c.name AS candidate_name,
                   p.name AS party_name, er.votes,
                   e.description AS election_note
            FROM election_results er
            JOIN candidates c ON er.candidate_id = c.candidate_id
            JOIN elections e ON er.election_id = e.election_id
            LEFT JOIN parties p ON c.party_id = p.party_id
            WHERE e.type = 'mayoral' AND er.elected = 1
              AND (
                e.description IS NULL
                OR e.description IN ('直轄市長', '縣市長')
                OR e.description LIKE '%補選%'
                OR e.description LIKE '%重新%'
                OR e.description LIKE '%重行%'
                OR e.description LIKE '%罷免%'
              )
            ORDER BY e.date, er.votes DESC
            """,
            conn
        )


def get_platforms_by_election(election_id: int) -> pd.DataFrame:
    """某選舉中所有有政見的候選人，及他們的政見條目。"""
    with get_connection() as conn:
        return pd.read_sql_query(
            """
            SELECT c.candidate_id, c.name AS candidate_name,
                   p.name AS party_name, p.color_hex,
                   pl.seq, pl.content, pl.content_raw, pl.source_url, pl.note,
                   -- 該選舉跑過量化抽取才回傳數字，否則 NULL（避免把「未抽取」誤標為「無可量化」）
                   CASE WHEN EXISTS (
                        SELECT 1 FROM platform_targets pt2
                        JOIN platforms pl2 ON pt2.source_platform_id = pl2.platform_id
                        WHERE pl2.election_id = pl.election_id)
                   THEN (SELECT COUNT(*) FROM platform_targets pt
                         WHERE pt.source_platform_id = pl.platform_id)
                   END AS target_count
            FROM platforms pl
            JOIN candidates c ON pl.candidate_id = c.candidate_id
            LEFT JOIN parties p ON c.party_id = p.party_id
            WHERE pl.election_id = ?
            ORDER BY c.candidate_id, pl.seq
            """,
            conn, params=(election_id,)
        )


def get_platforms_by_candidate(candidate_id: int, election_id: int) -> pd.DataFrame:
    """某候選人在某場選舉的政見條目。"""
    with get_connection() as conn:
        return pd.read_sql_query(
            """
            SELECT c.candidate_id, c.name AS candidate_name,
                   p.name AS party_name, p.color_hex,
                   pl.seq, pl.content, pl.content_raw, pl.source_url, pl.note,
                   -- 該選舉跑過量化抽取才回傳數字，否則 NULL（避免把「未抽取」誤標為「無可量化」）
                   CASE WHEN EXISTS (
                        SELECT 1 FROM platform_targets pt2
                        JOIN platforms pl2 ON pt2.source_platform_id = pl2.platform_id
                        WHERE pl2.election_id = pl.election_id)
                   THEN (SELECT COUNT(*) FROM platform_targets pt
                         WHERE pt.source_platform_id = pl.platform_id)
                   END AS target_count
            FROM platforms pl
            JOIN candidates c ON pl.candidate_id = c.candidate_id
            LEFT JOIN parties p ON c.party_id = p.party_id
            WHERE pl.candidate_id = ? AND pl.election_id = ?
            ORDER BY pl.seq
            """,
            conn, params=(candidate_id, election_id)
        )


def get_platform_sources(candidate_id: int, election_id: int) -> pd.DataFrame:
    """某候選人在某場選舉的政見來源。"""
    with get_connection() as conn:
        return pd.read_sql_query(
            """
            SELECT source_type, url, local_path, description, fetched_at
            FROM platform_sources
            WHERE candidate_id = ? AND election_id = ?
            ORDER BY fetched_at DESC
            """,
            conn, params=(candidate_id, election_id)
        )


def get_elections_with_platforms() -> pd.DataFrame:
    """有政見資料或有政見來源紀錄的選舉清單。"""
    with get_connection() as conn:
        return pd.read_sql_query(
            """
            SELECT DISTINCT e.election_id, e.name, e.date, e.type, e.status, e.description
            FROM elections e
            WHERE e.election_id IN (
                SELECT election_id FROM platforms
                UNION
                SELECT election_id FROM platform_sources
            )
            ORDER BY e.date DESC
            """,
            conn
        )


def get_candidates_with_platform_status(election_id: int, district: str | None = None) -> pd.DataFrame:
    """某選舉所有候選人，含政見條數、圖片政見張數、來源資訊。
    用於政見頁面顯示——包含未繳交政見的候選人。
    """
    with get_connection() as conn:
        # 容錯：photo_path 欄位可能還不存在
        cols_check = [r["name"] for r in conn.execute("PRAGMA table_info(candidates)")]
        photo_col = "c.photo_path" if "photo_path" in cols_check else "NULL AS photo_path"
        base_cols = f"""
            c.candidate_id, c.name AS candidate_name,
            p.name AS party_name, p.color_hex, c.background,
            COALESCE(er.district, c.district) AS district, er.votes, er.elected,
            {photo_col},
            bp.source_url AS bulletin_url, bp.source_page AS bulletin_page,
            (SELECT COUNT(*) FROM platforms pl
             WHERE pl.candidate_id = c.candidate_id AND pl.election_id = ?) AS platform_count,
            (SELECT COUNT(*) FROM platform_sources ps
             WHERE ps.candidate_id = c.candidate_id AND ps.election_id = ?
                   AND ps.source_type = 'image_platform') AS image_count
        """
        if district:
            q = f"""
                SELECT {base_cols}
                FROM candidates c
                LEFT JOIN election_results er
                    ON er.candidate_id = c.candidate_id AND er.election_id = c.election_id
                LEFT JOIN parties p ON c.party_id = p.party_id
                LEFT JOIN candidate_bulletin_profiles bp ON bp.candidate_id = c.candidate_id
                WHERE c.election_id = ? AND COALESCE(er.district, c.district) = ?
                ORDER BY er.elected DESC, er.votes DESC, c.district, c.candidate_id
            """
            params = (election_id, election_id, election_id, district)
        else:
            q = f"""
                SELECT {base_cols}
                FROM candidates c
                LEFT JOIN election_results er
                    ON er.candidate_id = c.candidate_id AND er.election_id = c.election_id
                LEFT JOIN parties p ON c.party_id = p.party_id
                LEFT JOIN candidate_bulletin_profiles bp ON bp.candidate_id = c.candidate_id
                WHERE c.election_id = ?
                GROUP BY c.candidate_id
                ORDER BY er.elected DESC, er.votes DESC, c.district, c.candidate_id
            """
            params = (election_id, election_id, election_id)
        return pd.read_sql_query(q, conn, params=params)


def get_platform_images(candidate_id: int, election_id: int) -> pd.DataFrame:
    """某候選人的圖片版政見（含 OCR 文字）。"""
    with get_connection() as conn:
        # 容錯：ocr_text 欄位可能還不存在
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(platform_sources)")]
        ocr_col = ", ocr_text" if "ocr_text" in cols else ", NULL as ocr_text"
        return pd.read_sql_query(
            f"""
            SELECT local_path, url, description{ocr_col}
            FROM platform_sources
            WHERE candidate_id = ? AND election_id = ? AND source_type = 'image_platform'
            ORDER BY source_id
            """,
            conn, params=(candidate_id, election_id)
        )


def get_districts_for_election(election_id: int) -> pd.DataFrame:
    """某選舉的所有選區清單。"""
    with get_connection() as conn:
        return pd.read_sql_query(
            """
            SELECT DISTINCT district FROM election_results
            WHERE election_id = ?
            UNION
            -- 尚未開票：沒有 election_results，改用候選人登記的選區
            SELECT DISTINCT district FROM candidates
            WHERE election_id = ? AND district IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM election_results WHERE election_id = ?)
            ORDER BY district
            """,
            conn, params=(election_id, election_id, election_id)
        )


def get_election_district_info(election_id: int) -> list[dict]:
    """選舉區範圍、應選名額（election_districts，來源為中選會選舉公告）。"""
    with get_connection() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='election_districts'").fetchone():
            return []
        rows = conn.execute(
            "SELECT district, area, seats, women_seats, source_url FROM election_districts "
            "WHERE election_id = ? ORDER BY district", (election_id,)).fetchall()
    return [dict(r) for r in rows]


def search_candidates(query: str) -> pd.DataFrame:
    """跨選舉搜尋候選人"""
    with get_connection() as conn:
        return pd.read_sql_query(
            f"""
            SELECT c.name, c.district, c.background AS role,
                   e.date, e.name AS election_name, e.type AS election_type,
                   p.name AS party_name,
                   {SQL_VOTES_DEDUP.format(t="r")} AS votes,
                   MAX(r.elected) AS elected
            FROM candidates c
            JOIN elections e ON c.election_id = e.election_id
            LEFT JOIN parties p ON c.party_id = p.party_id
            LEFT JOIN election_results r ON r.candidate_id = c.candidate_id AND r.election_id = c.election_id
            WHERE c.name LIKE ?
              AND e.type != 'village_chief'  -- 同 get_person_profile：不併入個人頁
            GROUP BY c.candidate_id
            ORDER BY e.date DESC
            """,
            conn, params=(f"%{query}%",)
        )


def get_township_results(election_id: int, county: str | None = None) -> list[dict]:
    """鄉鎮市區層級得票（總統選舉）"""
    sql = """
        SELECT tr.county, tr.township, tr.votes,
               c.name AS candidate_name, c.background,
               p.name AS party_name, p.color_hex
        FROM township_results tr
        JOIN candidates c ON tr.candidate_id = c.candidate_id
        LEFT JOIN parties p ON c.party_id = p.party_id
        WHERE tr.election_id = ?
    """
    params: list = [election_id]
    if county:
        sql += " AND tr.county = ?"
        params.append(county)
    sql += " ORDER BY tr.county, tr.township, tr.votes DESC"
    with get_connection() as conn:
        df = pd.read_sql_query(sql, conn, params=params)
    return df.to_dict(orient="records")


def list_platform_topics() -> list[dict]:
    """所有主題與政見數量"""
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT t.topic_id, t.name, t.icon, t.rank,
                   COUNT(DISTINCT l.platform_id) AS platform_count
            FROM platform_topics t
            LEFT JOIN platform_topic_links l ON t.topic_id = l.topic_id
            GROUP BY t.topic_id
            ORDER BY t.rank, platform_count DESC
        """).fetchall()
        return [dict(r) for r in rows]


def get_topic_platforms(
    topic_name: str,
    *,
    election_type: str | None = None,
    party: str | None = None,
    person: str | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
) -> list[dict]:
    """主題下的政見列表（含篩選）"""
    sql = f"""
        SELECT p.platform_id, p.content, l.score,
               c.candidate_id, c.name AS candidate_name,
               e.election_id, e.date AS election_date, e.name AS election_name,
               e.type AS election_type, e.description AS election_desc,
               COALESCE(er.district, c.district) AS district,
               pa.name AS party_name, pa.color_hex
        FROM platform_topic_links l
        JOIN platform_topics t ON l.topic_id = t.topic_id
        JOIN platforms p ON l.platform_id = p.platform_id
        JOIN candidates c ON p.candidate_id = c.candidate_id
        JOIN elections e ON p.election_id = e.election_id
        LEFT JOIN parties pa ON c.party_id = pa.party_id
        LEFT JOIN election_results er
            ON er.candidate_id = c.candidate_id AND er.election_id = e.election_id
            AND {SQL_NOT_SUMMARY.format(t="er")}
        WHERE t.name = ?
    """
    params: list = [topic_name]
    if election_type:
        sql += " AND e.type = ?"
        params.append(election_type)
    if party:
        sql += " AND pa.name = ?"
        params.append(party)
    if person:
        sql += " AND c.name = ?"
        params.append(person)
    if year_from:
        sql += " AND strftime('%Y', e.date) >= ?"
        params.append(str(year_from))
    if year_to:
        sql += " AND strftime('%Y', e.date) <= ?"
        params.append(str(year_to))
    sql += " ORDER BY e.date DESC, l.score DESC LIMIT 500"
    with get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
        # 去除 district 重複（presidential 會有 22 縣市）
        seen = set()
        out = []
        for r in rows:
            key = (r["platform_id"], r["candidate_id"], r["election_id"])
            if key in seen:
                continue
            seen.add(key)
            out.append(dict(r))
        return out


def get_topic_stats(topic_name: str) -> dict:
    """主題彙總統計"""
    with get_connection() as conn:
        # 年度政見次數
        years = conn.execute("""
            SELECT strftime('%Y', e.date) AS year, COUNT(DISTINCT p.platform_id) AS n
            FROM platform_topic_links l
            JOIN platforms p ON l.platform_id = p.platform_id
            JOIN platform_topics t ON l.topic_id = t.topic_id
            JOIN elections e ON p.election_id = e.election_id
            WHERE t.name = ?
            GROUP BY year ORDER BY year
        """, (topic_name,)).fetchall()
        # 各政黨次數
        parties = conn.execute("""
            SELECT COALESCE(pa.name, '無黨籍') AS party, pa.color_hex,
                   COUNT(DISTINCT p.platform_id) AS n
            FROM platform_topic_links l
            JOIN platforms p ON l.platform_id = p.platform_id
            JOIN platform_topics t ON l.topic_id = t.topic_id
            JOIN candidates c ON p.candidate_id = c.candidate_id
            LEFT JOIN parties pa ON c.party_id = pa.party_id
            WHERE t.name = ?
            GROUP BY pa.party_id ORDER BY n DESC LIMIT 20
        """, (topic_name,)).fetchall()
        # 最常提及該主題的候選人
        people = conn.execute("""
            SELECT c.name, COALESCE(pa.name, '無黨籍') AS party, pa.color_hex,
                   COUNT(DISTINCT e.election_id) AS times,
                   SUM(l.score) AS total_score
            FROM platform_topic_links l
            JOIN platforms p ON l.platform_id = p.platform_id
            JOIN platform_topics t ON l.topic_id = t.topic_id
            JOIN candidates c ON p.candidate_id = c.candidate_id
            JOIN elections e ON p.election_id = e.election_id
            LEFT JOIN parties pa ON c.party_id = pa.party_id
            WHERE t.name = ?
            GROUP BY c.name
            HAVING times >= 1
            ORDER BY times DESC, total_score DESC LIMIT 20
        """, (topic_name,)).fetchall()
        # 各選舉類型
        types = conn.execute("""
            SELECT e.type, COUNT(DISTINCT p.platform_id) AS n
            FROM platform_topic_links l
            JOIN platforms p ON l.platform_id = p.platform_id
            JOIN platform_topics t ON l.topic_id = t.topic_id
            JOIN elections e ON p.election_id = e.election_id
            WHERE t.name = ?
            GROUP BY e.type
        """, (topic_name,)).fetchall()
        # 政府開放資料來源
        sources = conn.execute("""
            SELECT s.label, s.url, s.notes
            FROM topic_data_sources s
            JOIN platform_topics t ON s.topic_id = t.topic_id
            WHERE t.name = ?
            ORDER BY s.rank
        """, (topic_name,)).fetchall()
        return {
            "topic": topic_name,
            "by_year": [dict(r) for r in years],
            "by_party": [dict(r) for r in parties],
            "by_person": [dict(r) for r in people],
            "by_type": [dict(r) for r in types],
            "data_sources": [dict(r) for r in sources],
        }


def get_person_topic_distribution(person_name: str) -> list[dict]:
    """某政治人物各主題政見數量分布（用於雷達圖）"""
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT t.name AS topic, t.icon,
                   COUNT(DISTINCT p.platform_id) AS n,
                   SUM(l.score) AS total_score
            FROM platforms p
            JOIN candidates c ON p.candidate_id = c.candidate_id
            JOIN platform_topic_links l ON p.platform_id = l.platform_id
            JOIN platform_topics t ON l.topic_id = t.topic_id
            WHERE c.name = ?
            GROUP BY t.topic_id
            ORDER BY n DESC
        """, (person_name,)).fetchall()
        return [dict(r) for r in rows]


def get_auto_targets_by_topic(topic_name: str) -> list[dict]:
    """主題的所有量化承諾"""
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT pt.target_id, pt.person_name, pt.title, pt.description,
                   pt.metric_unit, pt.target_value, pt.election_id,
                   pt.source_platform_id, pt.status,
                   pt.tense, pt.verification_status,
                   e.date AS election_date, e.name AS election_name,
                   e.type AS election_type, e.description AS election_desc,
                   pa.name AS party_name, pa.color_hex
            FROM platform_targets pt
            LEFT JOIN elections e ON pt.election_id = e.election_id
            LEFT JOIN candidates c ON c.name = pt.person_name AND c.election_id = pt.election_id
            LEFT JOIN parties pa ON c.party_id = pa.party_id
            WHERE pt.auto_extracted = 1 AND pt.category = ?
              AND pt.target_value IS NOT NULL
            ORDER BY (pt.tense='future') DESC, pt.target_value DESC
        """, (topic_name,)).fetchall()
        return [dict(r) for r in rows]


def get_flagship_targets() -> list[dict]:
    """首頁兌現追蹤看板：旗艦承諾 + 最新進度（只含有進度記錄者）。

    party 資訊透過該場選舉的 candidates 連結取得；person_name 本身是政黨
    （如「民主進步黨」）時 join 不到，前端用黨名 fallback 上色。
    """
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT t.target_id, t.person_name, t.title, t.category,
                   t.target_value, t.metric_unit, t.baseline_value, t.target_date,
                   t.status, t.verification_status, t.verification_source, t.verification_note,
                   t.announce_value, t.announce_date, t.announce_source_url, t.announce_note,
                   pa.name AS party_name, pa.color_hex
            FROM platform_targets t
            LEFT JOIN candidates c
                   ON c.election_id = t.election_id AND c.name = t.person_name
            LEFT JOIN parties pa ON c.party_id = pa.party_id
            WHERE t.flagship = 1
        """).fetchall()
        out = []
        for r in rows:
            row = dict(r)
            p = conn.execute("""
                SELECT progress_id, recorded_at, current_value, note, source_url
                FROM platform_target_progress
                WHERE target_id = ? ORDER BY recorded_at DESC, progress_id DESC LIMIT 1
            """, (r["target_id"],)).fetchone()
            if not p or p["current_value"] is None:
                continue  # 看板只列已有進度記錄的
            # 多來源（官方/媒體交叉），authority_level 升冪 = 官方在前
            srcs = conn.execute("""
                SELECT url, publisher, authority_level FROM platform_progress_sources
                WHERE progress_id = ? ORDER BY authority_level, source_id
            """, (p["progress_id"],)).fetchall()
            # 口徑拆解：官方統計常把「完工／興建中／待開工／包租代管」加總為單一
            # 數字，直接顯示會讓寬鬆口徑看起來像達標（2026-09 使用者回饋 R1）。
            # 有拆解的承諾一併回傳各項與「已交付」小計，由前端分層呈現。
            bd = conn.execute("""
                SELECT label, value, delivered, note FROM platform_progress_breakdown
                WHERE progress_id = ? ORDER BY rank, breakdown_id
            """, (p["progress_id"],)).fetchall()
            base = row["baseline_value"] if row["baseline_value"] is not None else 0
            tv = row["target_value"]

            def _pct(v):
                if tv is None or tv == base or v is None:
                    return None
                return round(max(0.0, (v - base) / (tv - base) * 100), 1)

            delivered_value = (
                sum(b["value"] for b in bd if b["delivered"]) if bd else None
            )
            # 已交付佔目標的比例，直接用 delivered/target，不扣 baseline：
            # baseline 是「含包租代管的累計基準」，與「完工數」口徑不同，
            # 相減會得到負值（曾算出 0.0%）。兩個百分比算法不同，前端必須註明。
            delivered_of_target_pct = (
                round(delivered_value / tv * 100, 1)
                if delivered_value is not None and tv else None
            )
            row.update(
                latest_value=p["current_value"],
                recorded_at=p["recorded_at"],
                progress_note=p["note"],
                progress_source_url=p["source_url"],
                sources=[dict(s) for s in srcs],
                progress_pct=_pct(p["current_value"]),
                breakdown=[dict(b) for b in bd],
                # 官方數字口徑的異議來源（2026-09 回饋 R2）：人工審過、引句照抄原文。
                # 不算正反比例、不下判決，只並列給讀者看。
                disputes=[dict(x) for x in conn.execute("""
                    SELECT source_type, publisher, title, url, quote, published_at
                    FROM platform_target_disputes
                    WHERE target_id = ?
                    ORDER BY CASE source_type WHEN 'oversight' THEN 0 WHEN 'factcheck' THEN 1
                                              WHEN 'ngo' THEN 2 ELSE 3 END, dispute_id
                """, (r["target_id"],)).fetchall()],
                # 只計實際交付（完工/已實現）的值與百分比；無拆解資料時為 None
                delivered_value=delivered_value,
                delivered_of_target_pct=delivered_of_target_pct,
                # 政見公布時已達目標的比例（2026-10 回饋）：高代表低標承諾
                announce_of_target_pct=(
                    round(row["announce_value"] / tv * 100, 1)
                    if row["announce_value"] is not None and tv else None
                ),
            )
            out.append(row)
        out.sort(key=lambda x: -(x["progress_pct"] or 0))
        return out


def get_person_bill_matches(name: str) -> list[dict]:
    """某立委的政見×提案對照（match_platform_bills.py 產出），按政見條目分組。

    語意是「相關提案」，不是「已兌現」；規則見 scripts/match_platform_bills.py LEXICON。
    """
    with get_connection() as conn:
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='platform_bill_matches'"
        ).fetchall()
        if not tables:
            return []
        rows = conn.execute("""
            SELECT item_seq, item_text, keyword, bill_no, bill_title, bill_status, bill_url
            FROM platform_bill_matches
            WHERE person_name = ?
            ORDER BY item_seq, keyword, bill_no
        """, (name,)).fetchall()
        by_item: dict[int, dict] = {}
        for r in rows:
            it = by_item.setdefault(r["item_seq"], {
                "item_seq": r["item_seq"],
                "item_text": r["item_text"],
                "keywords": [],
                "bills": [],
            })
            if r["keyword"] not in it["keywords"]:
                it["keywords"].append(r["keyword"])
            # bill_no='NONE' = 有政策關鍵詞但零相關提案（bills 留空）
            if r["bill_no"] == "NONE":
                continue
            # 同一法案可能被多個關鍵詞命中，去重
            if not any(b["no"] == r["bill_no"] for b in it["bills"]):
                it["bills"].append({
                    "no": r["bill_no"], "title": r["bill_title"],
                    "status": r["bill_status"], "url": r["bill_url"],
                })
        return list(by_item.values())


def get_bill_match_highlights(limit: int = 6) -> dict:
    """首頁「政見×提案」精選：總覽數字 + 對照數最多的立委各取一筆代表對照。"""
    with get_connection() as conn:
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='platform_bill_matches'"
        ).fetchall()
        if not tables:
            return {"people": 0, "matches": 0, "highlights": []}
        # bill_no='NONE' 是「零相關提案」標記列，不算進對照數
        people, matches = conn.execute(
            "SELECT COUNT(DISTINCT person_name), COUNT(*) FROM platform_bill_matches "
            "WHERE bill_no != 'NONE'"
        ).fetchone()
        # 每人取「該人對照數」與一筆代表（關鍵詞去重後最短標題的法案，較易讀）
        rows = conn.execute("""
            WITH per_person AS (
                SELECT person_name, COUNT(*) AS n
                FROM platform_bill_matches WHERE bill_no != 'NONE'
                GROUP BY person_name
                ORDER BY n DESC LIMIT ?
            )
            SELECT p.person_name, p.n,
                   (SELECT keyword FROM platform_bill_matches m
                    WHERE m.person_name = p.person_name AND m.bill_no != 'NONE'
                    ORDER BY length(m.bill_title) LIMIT 1) AS keyword,
                   (SELECT bill_title FROM platform_bill_matches m
                    WHERE m.person_name = p.person_name AND m.bill_no != 'NONE'
                    ORDER BY length(m.bill_title) LIMIT 1) AS bill_title
            FROM per_person p
        """, (limit,)).fetchall()
        return {
            "people": people, "matches": matches,
            "highlights": [dict(r) for r in rows],
        }


def get_quantification_stats() -> dict:
    """政見量化統計：漏斗（條目→量化→當選→有進度→達標）+ 政黨量化比例 + 歷年。

    「條目」= 政見全文按 1. 2. 3. 拆分的項目數；
    「量化承諾」= platform_targets（LLM/manual 抽取，有具體數字或可檢驗事實）。
    """
    import re
    item_split = re.compile(r"\n(?=\d+[\.、）\)])")

    def n_items(content: str | None) -> int:
        if not content:
            return 0
        parts = [p for p in item_split.split(content) if len(p.strip()) >= 8]
        return len(parts) if len(parts) >= 2 else 1

    with get_connection() as conn:
        rows = conn.execute("""
            SELECT pl.platform_id, pl.content, pl.election_id,
                   substr(e.date,1,4) AS year, e.type,
                   COALESCE(pa.name,'無黨籍/未載明') AS party_name,
                   COALESCE(MAX(er.elected),0) AS elected
            FROM platforms pl
            JOIN candidates c ON pl.candidate_id = c.candidate_id
            JOIN elections e ON pl.election_id = e.election_id
            LEFT JOIN parties pa ON c.party_id = pa.party_id
            LEFT JOIN election_results er
                   ON er.candidate_id = c.candidate_id AND er.election_id = pl.election_id
            GROUP BY pl.platform_id
        """).fetchall()
        # 每份政見的量化承諾數
        tmap = {r[0]: r[1] for r in conn.execute(
            "SELECT source_platform_id, COUNT(*) FROM platform_targets "
            "WHERE source_platform_id IS NOT NULL GROUP BY source_platform_id")}
        # 承諾層級：總數 / 當選者 / 有進度 / 達標
        total_targets = conn.execute("SELECT COUNT(*) FROM platform_targets").fetchone()[0]
        elected_targets = conn.execute(
            "SELECT COUNT(*) FROM platform_targets WHERE verification_status='in_office'"
        ).fetchone()[0]
        prog = conn.execute("""
            SELECT t.target_id, t.baseline_value, t.target_value,
                   (SELECT current_value FROM platform_target_progress p
                    WHERE p.target_id=t.target_id ORDER BY recorded_at DESC, progress_id DESC LIMIT 1) AS latest
            FROM platform_targets t
            WHERE EXISTS (SELECT 1 FROM platform_target_progress p WHERE p.target_id=t.target_id)
        """).fetchall()
        with_progress = len(prog)
        met = 0
        for r in prog:
            base = r["baseline_value"] if r["baseline_value"] is not None else 0
            tv = r["target_value"]
            if tv is not None and r["latest"] is not None and tv != base:
                if (r["latest"] - base) / (tv - base) >= 1:
                    met += 1

        # 聚合：政黨 / 歷年
        by_party: dict[str, dict] = {}
        by_year: dict[str, dict] = {}
        items_total = 0
        for r in rows:
            n = n_items(r["content"])
            t = tmap.get(r["platform_id"], 0)
            items_total += n
            p = by_party.setdefault(r["party_name"], {
                "party": r["party_name"], "platforms": 0, "items": 0,
                "targets": 0, "with_target": 0})
            p["platforms"] += 1
            p["items"] += n
            p["targets"] += t
            p["with_target"] += 1 if t else 0
            y = by_year.setdefault(r["year"], {
                "year": r["year"], "platforms": 0, "items": 0, "targets": 0})
            y["platforms"] += 1
            y["items"] += n
            y["targets"] += t
        parties = sorted(by_party.values(), key=lambda x: -x["platforms"])
        for p in parties:
            p["quantified_pct"] = round(p["with_target"] / p["platforms"] * 100, 1) if p["platforms"] else 0
        years = sorted(by_year.values(), key=lambda x: x["year"])

        return {
            "funnel": {
                # platforms 是政見總筆數；不可用 parties 加總代替——
                # parties 只回前 10 大政黨，加總會少算（883 → 746）
                "platforms": len(rows),
                "items": items_total,
                "targets": total_targets,
                "elected_targets": elected_targets,
                "with_progress": with_progress,
                "met": met,
            },
            "parties": parties[:10],
            "years": years,
        }


def get_council_seats_by_county() -> list[dict]:
    """各縣市議會歷屆政黨席次（當選人數，中選會 elcand「*」）。

    只取 2014 起：2014／2018／2022 已用 import_council_results.py 以 (姓名, 選區) 重匯、
    原住民選區完整；2009／2010 舊匯入資料選區未解析，不納入以免誤導。
    縣市 = 選區字串前三字（直轄市原住民選區以縣市為名，一併計入）。
    """
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT CAST(substr(e.date, 1, 4) AS INTEGER) AS year,
                   substr(r.district, 1, 3) AS county,
                   COALESCE(p.name, '無黨籍及未經政黨推薦') AS party,
                   p.color_hex AS color,
                   SUM(r.elected) AS seats
            FROM election_results r
            JOIN elections e ON e.election_id = r.election_id
            JOIN candidates c ON c.candidate_id = r.candidate_id
            LEFT JOIN parties p ON p.party_id = c.party_id
            WHERE e.type = 'council' AND e.status = 'completed'
              AND e.date >= '2014-01-01' AND r.elected = 1
            GROUP BY year, county, party
            ORDER BY year, county, seats DESC
            """
        ).fetchall()
    return [dict(r) for r in rows]


# 臺北市議會屆次 → 選出該屆的 election_id（區域＋平地／山地原住民）
COUNCIL_TERMS = {11: (22, 23, 25), 12: (31, 32, 34), 13: (40, 41, 43), 14: (93, 94, 95)}


def get_asset_overview() -> list[dict]:
    """2026 縣市長／議員候選人財產申報合計總覽（每人最新一份）。

    金額為申報表各節印好的合計，股票、債券為面額，土地、建物只有筆數
    沒有價額，所以不能加總成身價。空白／看不清的欄不在 totals 裡。
    """
    with get_connection() as conn:
        rows = [dict(r) for r in conn.execute("""
            SELECT ad.decl_id, c.name, ad.election_type, ad.district,
                   p.name AS party, p.color_hex AS party_color,
                   (SELECT MAX(er.elected) FROM election_results er
                     WHERE er.candidate_id = ad.candidate_id) AS elected,
                   ad.totals_note IS NOT NULL AS has_note
            FROM asset_declarations ad
            JOIN candidates c ON c.candidate_id = ad.candidate_id
            LEFT JOIN parties p ON p.party_id = c.party_id
            WHERE ad.is_latest = 1
            ORDER BY ad.decl_id""").fetchall()]
        totals: dict[int, dict] = {}
        for r in conn.execute("SELECT decl_id, field, value FROM asset_declaration_totals"):
            totals.setdefault(r["decl_id"], {})[r["field"]] = r["value"]
        for r in rows:
            r["elected"] = bool(r["elected"])
            r["has_note"] = bool(r["has_note"])
            r["totals"] = totals.get(r["decl_id"], {})
        return rows
