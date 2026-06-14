"""
12 PostgreSQL smoke tests — must all pass (no skips).

Run with:
    DATABASE_URL=postgresql://murim_user:murim_password@localhost:5432/murim_db \
        pytest tests/test_postgres_smoke.py -v
"""

from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, text

PG_URL = os.environ.get(
    "DATABASE_URL", "postgresql://murim_user:murim_password@localhost:5432/murim_db"
)

EXPECTED_TABLES = {
    "novels",
    "chapters",
    "characters",
    "organizations",
    "locations",
    "aliases",
    "titles",
    "relationships",
    "character_locations",
    "character_organizations",
    "organization_relationships",
}


@pytest.fixture(scope="module")
def pg_conn():
    """Module-scoped raw SQLAlchemy connection to PostgreSQL."""
    engine = create_engine(PG_URL)
    with engine.connect() as conn:
        yield conn


# ---------------------------------------------------------------------------
# Test 1 — PostgreSQL connection works
# ---------------------------------------------------------------------------


def test_postgres_connection(pg_conn):
    row = pg_conn.execute(text("SELECT 1 AS ok")).fetchone()
    assert row is not None and row[0] == 1, "PostgreSQL connection failed"


# ---------------------------------------------------------------------------
# Test 2 — All 11 expected tables exist
# ---------------------------------------------------------------------------


def test_all_tables_exist(pg_conn):
    rows = pg_conn.execute(
        text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        )
    ).fetchall()
    found = {r[0] for r in rows}
    missing = EXPECTED_TABLES - found
    assert not missing, f"Missing tables: {missing}"


# ---------------------------------------------------------------------------
# Test 3 — embedding_vec column type is vector(384)
# ---------------------------------------------------------------------------


def test_embedding_vec_is_vector_384(pg_conn):
    row = pg_conn.execute(
        text(
            "SELECT udt_name, character_maximum_length "
            "FROM information_schema.columns "
            "WHERE table_name = 'characters' AND column_name = 'embedding_vec'"
        )
    ).fetchone()
    assert row is not None, "embedding_vec column not found in characters"
    udt_name = row[0]
    assert udt_name == "vector", f"embedding_vec type is '{udt_name}', expected 'vector'"
    # pgvector stores dimension in pg_attribute.atttypmod — verify via pg catalog
    row2 = pg_conn.execute(
        text(
            "SELECT atttypmod FROM pg_attribute pa "
            "JOIN pg_class pc ON pc.oid = pa.attrelid "
            "WHERE pc.relname = 'characters' AND pa.attname = 'embedding_vec'"
        )
    ).fetchone()
    assert row2 is not None
    dim = row2[0]
    assert dim == 384, f"embedding_vec dimension is {dim}, expected 384"


# ---------------------------------------------------------------------------
# Test 4 — HNSW index exists on embedding_vec
# ---------------------------------------------------------------------------


def test_hnsw_index_exists(pg_conn):
    row = pg_conn.execute(
        text(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE tablename = 'characters' AND indexname = 'idx_characters_embedding_hnsw'"
        )
    ).fetchone()
    assert row is not None, "HNSW index 'idx_characters_embedding_hnsw' not found"
    assert "hnsw" in row[1].lower(), f"Index definition does not mention hnsw: {row[1]}"
    assert "embedding_vec" in row[1], f"Index not on embedding_vec: {row[1]}"


# ---------------------------------------------------------------------------
# Test 5 — novel_id column exists in characters
# ---------------------------------------------------------------------------


def test_novel_id_column_exists(pg_conn):
    row = pg_conn.execute(
        text(
            "SELECT column_name, data_type "
            "FROM information_schema.columns "
            "WHERE table_name = 'characters' AND column_name = 'novel_id'"
        )
    ).fetchone()
    assert row is not None, "novel_id column not found in characters"
    assert "uuid" in row[1].lower(), f"novel_id data_type is '{row[1]}', expected uuid"


# ---------------------------------------------------------------------------
# Test 6 — characters count >= 5401
# ---------------------------------------------------------------------------


def test_characters_count(pg_conn):
    count = pg_conn.execute(text("SELECT COUNT(*) FROM characters")).fetchone()[0]
    assert count >= 5401, f"Expected ≥5401 characters, got {count}"


# ---------------------------------------------------------------------------
# Test 7 — chapters count >= 1680
# ---------------------------------------------------------------------------


def test_chapters_count(pg_conn):
    count = pg_conn.execute(text("SELECT COUNT(*) FROM chapters")).fetchone()[0]
    assert count >= 1680, f"Expected ≥1680 chapters, got {count}"


# ---------------------------------------------------------------------------
# Test 8 — >= 95% characters have embedding_vec
# ---------------------------------------------------------------------------


def test_embedding_coverage(pg_conn):
    total = pg_conn.execute(text("SELECT COUNT(*) FROM characters")).fetchone()[0]
    embedded = pg_conn.execute(
        text("SELECT COUNT(*) FROM characters WHERE embedding_vec IS NOT NULL")
    ).fetchone()[0]
    pct = 100.0 * embedded / total if total > 0 else 0
    assert pct >= 95.0, f"Embedding coverage {pct:.1f}% < 95% ({embedded}/{total})"


# ---------------------------------------------------------------------------
# Test 9 — >= 95% characters have archetype
# ---------------------------------------------------------------------------


def test_archetype_coverage(pg_conn):
    total = pg_conn.execute(text("SELECT COUNT(*) FROM characters")).fetchone()[0]
    classified = pg_conn.execute(
        text("SELECT COUNT(*) FROM characters WHERE archetype IS NOT NULL")
    ).fetchone()[0]
    pct = 100.0 * classified / total if total > 0 else 0
    assert pct >= 95.0, f"Archetype coverage {pct:.1f}% < 95% ({classified}/{total})"


# ---------------------------------------------------------------------------
# Test 10 — semantic search returns results for a test query
# ---------------------------------------------------------------------------


def test_semantic_search_returns_results(pg_conn):
    import json

    row = pg_conn.execute(
        text("SELECT embedding FROM characters WHERE embedding IS NOT NULL LIMIT 1")
    ).fetchone()
    assert row is not None, "No character with embedding found"
    emb = json.loads(row[0]) if isinstance(row[0], str) else row[0]
    vec_str = "[" + ",".join(f"{v:.8g}" for v in emb) + "]"

    results = pg_conn.execute(
        text(
            "SELECT id::text, 1 - (embedding_vec <=> (:vec)::vector) AS similarity "
            "FROM characters "
            "WHERE embedding_vec IS NOT NULL "
            "ORDER BY embedding_vec <=> (:vec)::vector "
            "LIMIT 5"
        ),
        {"vec": vec_str},
    ).fetchall()
    assert len(results) > 0, "Semantic search returned no results"
    top_sim = results[0][1]
    assert top_sim >= 0.99, f"Top similarity for self-query should be ~1.0, got {top_sim}"


# ---------------------------------------------------------------------------
# Test 11 — pgvector cosine distance operator works (<=>)
# ---------------------------------------------------------------------------


def test_pgvector_cosine_operator(pg_conn):
    row = pg_conn.execute(
        text("SELECT '[1,0,0]'::vector <=> '[0,1,0]'::vector AS dist")
    ).fetchone()
    assert row is not None
    dist = float(row[0])
    assert abs(dist - 1.0) < 1e-6, f"Expected cosine distance 1.0 for orthogonal vectors, got {dist}"


# ---------------------------------------------------------------------------
# Test 12 — composite unique constraint uix_canonical_name_novel exists
# ---------------------------------------------------------------------------


def test_composite_unique_constraint_exists(pg_conn):
    row = pg_conn.execute(
        text(
            "SELECT conname, contype FROM pg_constraint "
            "WHERE conrelid = 'characters'::regclass AND conname = 'uix_canonical_name_novel'"
        )
    ).fetchone()
    assert row is not None, "Constraint 'uix_canonical_name_novel' not found in characters"
    assert row[1] == "u", f"Expected unique constraint (type='u'), got type='{row[1]}'"
