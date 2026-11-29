"""Find actual joined IMDb rows for the literal slots of JOB-sample 23 and 28."""


# The eligible movie IDs bound the expensive cast/metadata joins. Selecting a
# complete_cast row before sampling also keeps the rarer family 28 productive.
MOVIES = {
    23: """
        SELECT t.id AS movie_id, t.title, t.production_year
        FROM title t
        JOIN kind_type kt ON kt.id = t.kind_id
        WHERE kt.kind = 'movie' AND t.production_year BETWEEN 1950 AND 2014
          AND t.title IS NOT NULL
    """,
    28: """
        SELECT DISTINCT ON (t.id)
               t.id AS movie_id, t.title, t.production_year,
               cc.id AS cc_id, cct1.kind AS subject_kind, cct2.kind AS status_kind,
               cct1.id AS subject_id, cct2.id AS status_id
        FROM complete_cast cc
        JOIN comp_cast_type cct1 ON cct1.id = cc.subject_id
        JOIN comp_cast_type cct2 ON cct2.id = cc.status_id
        JOIN title t ON t.id = cc.movie_id
        WHERE cct1.kind = 'cast' AND cct2.kind = 'complete+verified'
          AND t.production_year BETWEEN 1950 AND 2014 AND t.title IS NOT NULL
        ORDER BY t.id, cc.id
    """,
}


def witnesses(family, cursor):
    """Yield one fully joined witness per movie, in a fixed order, up to 256."""
    family = int(family)
    if family not in MOVIES:
        raise ValueError(f"No special witness source for family {family}")

    # Every interpolated fragment is fixed code; no data or SQL identifiers
    # supplied by an external caller are inserted into the query.
    height_cte = height_join = height_fields = extra_output = ""
    if family == 28:
        height_cte = """
            height AS (
                SELECT DISTINCT ON (pi.person_id)
                       pi.person_id, pi.id AS pi_id, it3.id AS it3_id, it3.info
                FROM people p JOIN person_info pi ON pi.person_id = p.person_id
                JOIN info_type it3 ON it3.id = pi.info_type_id
                WHERE it3.info = 'height'
                ORDER BY pi.person_id, pi.id
            ),
        """
        height_join = "JOIN height h ON h.person_id = a.person_id"
        height_fields = ", h.pi_id, h.it3_id, h.info AS person_info_type"
        extra_output = """
            , t.cc_id AS "cc.id", t.subject_id AS "cct1.id", t.status_id AS "cct2.id"
            , t.subject_kind AS "cct1.kind", t.status_kind AS "cct2.kind"
            , a.pi_id AS "pi.id", a.it3_id AS "it3.id", a.person_info_type AS "it3.info"
        """

    query = f"""
        WITH movie_pool AS ({MOVIES[family]}),
        eligible AS MATERIALIZED (
            SELECT m.*, md5('fresh-3407/{family}/' || movie_id::text) AS sampling_key
            FROM movie_pool m
            ORDER BY sampling_key, movie_id
            LIMIT 8000
        ),
        actors AS MATERIALIZED (
            SELECT ci.movie_id, ci.id AS ci_id, ci.person_id, ci.note, n.name,
                   n.gender, rt.id AS rt_id, rt.role, chn.id AS chn_id, chn.name AS character_name
            FROM eligible t JOIN cast_info ci ON ci.movie_id = t.movie_id
            JOIN name n ON n.id = ci.person_id
            JOIN char_name chn ON chn.id = ci.person_role_id
            JOIN role_type rt ON rt.id = ci.role_id
            WHERE rt.role IN ('actor', 'actress') AND n.gender IN ('m', 'f')
              AND length(n.name) >= 3 AND length(chn.name) > 0
              AND ci.note IN ('(voice)', '(voice) (uncredited)', '(uncredited)',
                              '(voice: Japanese version)', '(voice: English version)')
        ),
        people AS MATERIALIZED (SELECT DISTINCT person_id FROM actors),
        alias AS (
            SELECT an.person_id, min(an.id) AS an_id
            FROM people p JOIN aka_name an ON an.person_id = p.person_id
            GROUP BY an.person_id
        ),
        {height_cte}
        actor AS MATERIALIZED (
            SELECT DISTINCT ON (a.movie_id) a.*, an.an_id {height_fields}
            FROM actors a JOIN alias an ON an.person_id = a.person_id
            {height_join}
            ORDER BY a.movie_id, a.ci_id
        ),
        company AS (
            SELECT DISTINCT ON (mc.movie_id)
                   mc.movie_id, mc.id AS mc_id, cn.id AS cn_id, cn.country_code
            FROM actor a JOIN movie_companies mc ON mc.movie_id = a.movie_id
            JOIN company_name cn ON cn.id = mc.company_id
            WHERE length(cn.country_code) > 0
            ORDER BY mc.movie_id, mc.id
        ),
        keyword_row AS (
            SELECT DISTINCT ON (mk.movie_id)
                   mk.movie_id, mk.id AS mk_id, k.id AS k_id, k.keyword
            FROM actor a JOIN movie_keyword mk ON mk.movie_id = a.movie_id
            JOIN keyword k ON k.id = mk.keyword_id
            WHERE length(k.keyword) > 0
            ORDER BY mk.movie_id, mk.id
        ),
        release_row AS (
            SELECT DISTINCT ON (mi.movie_id)
                   mi.movie_id, mi.id AS mi_id, it.id AS it_id, it.info AS info_type, mi.info
            FROM actor a JOIN movie_info mi ON mi.movie_id = a.movie_id
            JOIN info_type it ON it.id = mi.info_type_id
            WHERE it.info = 'release dates'
              AND mi.info ~ '^[^:]+:[^:]* (18|19|20)[0-9]{{2}}'
            ORDER BY mi.movie_id, mi.id
        )
        SELECT t.movie_id AS witness_movie_id, t.movie_id AS "t.id", t.title AS "t.title",
               t.production_year AS "t.production_year", a.ci_id AS "ci.id", a.note AS "ci.note",
               a.person_id AS "n.id", a.name AS "n.name", a.gender AS "n.gender",
               a.an_id AS "an.id", a.chn_id AS "chn.id", a.character_name AS "chn.name",
               a.rt_id AS "rt.id", a.role AS "rt.role", c.mc_id AS "mc.id",
               c.cn_id AS "cn.id", c.country_code AS "cn.country_code",
               k.mk_id AS "mk.id", k.k_id AS "k.id", k.keyword AS "k.keyword",
               r.mi_id AS "mi.id", r.it_id AS "it.id", r.info_type AS "it.info",
               r.info AS "mi.info" {extra_output}
        FROM eligible t JOIN actor a ON a.movie_id = t.movie_id
        JOIN company c ON c.movie_id = t.movie_id
        JOIN keyword_row k ON k.movie_id = t.movie_id
        JOIN release_row r ON r.movie_id = t.movie_id
        ORDER BY t.sampling_key, t.movie_id
        LIMIT 256
    """
    cursor.execute(query)
    fields = [column[0] for column in cursor.description]
    for values in cursor.fetchall():
        yield dict(zip(fields, values))
