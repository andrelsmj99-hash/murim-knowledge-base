"""
Migrate data from SQLite (murim_dev.db) to PostgreSQL.

Usage:
    DATABASE_URL=postgresql://... python scripts/migrate_sqlite_to_postgres.py

The script copies all rows in FK-safe order, converts UUIDs and
embedding_vec values, and prints a count comparison at the end.
"""

import json
import logging
import os
import sys
import uuid as uuid_mod

from sqlalchemy import create_engine, text

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Connection setup
# ---------------------------------------------------------------------------

SQLITE_URL = "sqlite:///murim_dev.db"
PG_URL = os.environ.get("DATABASE_URL", "")
if not PG_URL or not PG_URL.startswith("postgresql"):
    log.error("DATABASE_URL must be set to a PostgreSQL connection string.")
    sys.exit(1)

sqlite_engine = create_engine(SQLITE_URL, connect_args={"check_same_thread": False})
pg_engine = create_engine(PG_URL)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _uuid(value: str | None) -> str | None:
    """Normalize UUID string (strip hyphens added by different drivers)."""
    if value is None:
        return None
    try:
        return str(uuid_mod.UUID(str(value)))
    except ValueError:
        return str(value)


def _parse_embedding(raw: object) -> list[float] | None:
    """Convert a JSON-string or list embedding to a list of floats."""
    if raw is None:
        return None
    if isinstance(raw, list):
        return [float(x) for x in raw]
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [float(x) for x in parsed]
        except (json.JSONDecodeError, ValueError):
            pass
    return None


def _to_pg_vector(raw: object) -> str | None:
    """Return pgvector literal '[x,y,z,...]' or None."""
    floats = _parse_embedding(raw)
    if floats is None:
        return None
    return "[" + ",".join(f"{v:.8g}" for v in floats) + "]"


# ---------------------------------------------------------------------------
# Table migration functions
# ---------------------------------------------------------------------------


def _migrate_novels(src, dst) -> int:
    rows = src.execute(
        text(
            "SELECT id, title, author, genre, source_url, description, language, total_chapters FROM novels"
        )
    ).fetchall()
    if not rows:
        return 0
    dst.execute(
        text("""
        INSERT INTO novels (id, title, author, genre, source_url, description, language, total_chapters)
        VALUES (:id, :title, :author, :genre, :source_url, :description, :language, :total_chapters)
        ON CONFLICT DO NOTHING
    """),
        [
            {
                "id": _uuid(r[0]),
                "title": r[1],
                "author": r[2],
                "genre": r[3],
                "source_url": r[4],
                "description": r[5],
                "language": r[6],
                "total_chapters": r[7],
            }
            for r in rows
        ],
    )
    return len(rows)


def _migrate_locations(src, dst) -> int:
    rows = src.execute(
        text("SELECT id, name, type, description, region, realm, parent_location_id FROM locations")
    ).fetchall()
    if not rows:
        return 0
    dst.execute(
        text("""
        INSERT INTO locations (id, name, type, description, region, realm, parent_location_id)
        VALUES (:id, :name, :type, :description, :region, :realm, :parent_location_id)
        ON CONFLICT DO NOTHING
    """),
        [
            {
                "id": _uuid(r[0]),
                "name": r[1],
                "type": r[2],
                "description": r[3],
                "region": r[4],
                "realm": r[5],
                "parent_location_id": _uuid(r[6]),
            }
            for r in rows
        ],
    )
    return len(rows)


def _migrate_organizations(src, dst) -> int:
    rows = src.execute(
        text(
            "SELECT id, name, type, description, parent_org_id, headquarters_id FROM organizations"
        )
    ).fetchall()
    if not rows:
        return 0
    dst.execute(
        text("""
        INSERT INTO organizations (id, name, type, description, parent_org_id, headquarters_id)
        VALUES (:id, :name, :type, :description, :parent_org_id, :headquarters_id)
        ON CONFLICT DO NOTHING
    """),
        [
            {
                "id": _uuid(r[0]),
                "name": r[1],
                "type": r[2],
                "description": r[3],
                "parent_org_id": _uuid(r[4]),
                "headquarters_id": _uuid(r[5]),
            }
            for r in rows
        ],
    )
    return len(rows)


def _migrate_characters(src, dst) -> int:
    # SQLite characters table may not have novel_id
    cols = [row[1] for row in src.execute(text("PRAGMA table_info(characters)")).fetchall()]
    has_novel_id = "novel_id" in cols

    select_cols = "id, name, canonical_name, gender, description, first_appearance, appearance_frequency, embedding_vec, embedding, archetype"
    if has_novel_id:
        select_cols += ", novel_id"

    rows = src.execute(text(f"SELECT {select_cols} FROM characters")).fetchall()
    if not rows:
        return 0

    records = []
    for r in rows:
        novel_id = _uuid(r[10]) if has_novel_id else None
        vec = _to_pg_vector(r[7])
        records.append(
            {
                "id": _uuid(r[0]),
                "name": r[1],
                "canonical_name": r[2],
                "gender": r[3],
                "description": r[4],
                "first_appearance": r[5],
                "appearance_frequency": r[6],
                "embedding_vec": vec,
                "embedding": r[8],
                "archetype": r[9],
                "novel_id": novel_id,
            }
        )

    dst.execute(
        text("""
        INSERT INTO characters
            (id, name, canonical_name, gender, description, first_appearance,
             appearance_frequency, embedding_vec, embedding, archetype, novel_id)
        VALUES
            (:id, :name, :canonical_name, :gender, :description, :first_appearance,
             :appearance_frequency,
             CASE WHEN :embedding_vec IS NULL THEN NULL
                  ELSE (:embedding_vec)::vector END,
             :embedding, :archetype, :novel_id)
        ON CONFLICT DO NOTHING
    """),
        records,
    )
    return len(rows)


def _migrate_chapters(src, dst) -> int:
    rows = src.execute(
        text("SELECT id, novel_id, chapter_number, title, content, word_count FROM chapters")
    ).fetchall()
    if not rows:
        return 0
    dst.execute(
        text("""
        INSERT INTO chapters (id, novel_id, chapter_number, title, content, word_count)
        VALUES (:id, :novel_id, :chapter_number, :title, :content, :word_count)
        ON CONFLICT DO NOTHING
    """),
        [
            {
                "id": _uuid(r[0]),
                "novel_id": _uuid(r[1]),
                "chapter_number": r[2],
                "title": r[3],
                "content": r[4],
                "word_count": r[5],
            }
            for r in rows
        ],
    )
    return len(rows)


def _migrate_aliases(src, dst) -> int:
    rows = src.execute(
        text("SELECT id, character_id, alias_type, alias_value FROM aliases")
    ).fetchall()
    if not rows:
        return 0
    dst.execute(
        text("""
        INSERT INTO aliases (id, character_id, alias_type, alias_value)
        VALUES (:id, :character_id, :alias_type, :alias_value)
        ON CONFLICT DO NOTHING
    """),
        [
            {
                "id": _uuid(r[0]),
                "character_id": _uuid(r[1]),
                "alias_type": r[2],
                "alias_value": r[3],
            }
            for r in rows
        ],
    )
    return len(rows)


def _migrate_titles(src, dst) -> int:
    rows = src.execute(text("SELECT id, character_id, title FROM titles")).fetchall()
    if not rows:
        return 0
    dst.execute(
        text("""
        INSERT INTO titles (id, character_id, title)
        VALUES (:id, :character_id, :title)
        ON CONFLICT DO NOTHING
    """),
        [{"id": _uuid(r[0]), "character_id": _uuid(r[1]), "title": r[2]} for r in rows],
    )
    return len(rows)


def _migrate_relationships(src, dst) -> int:
    rows = src.execute(
        text("SELECT id, character_id, related_character_id, relationship_type FROM relationships")
    ).fetchall()
    if not rows:
        return 0
    dst.execute(
        text("""
        INSERT INTO relationships (id, character_id, related_character_id, relationship_type)
        VALUES (:id, :character_id, :related_character_id, :relationship_type)
        ON CONFLICT DO NOTHING
    """),
        [
            {
                "id": _uuid(r[0]),
                "character_id": _uuid(r[1]),
                "related_character_id": _uuid(r[2]),
                "relationship_type": r[3],
            }
            for r in rows
        ],
    )
    return len(rows)


def _migrate_character_locations(src, dst) -> int:
    rows = src.execute(text("SELECT character_id, location_id FROM character_locations")).fetchall()
    if not rows:
        return 0
    # Load valid IDs from PostgreSQL to skip orphaned junction rows.
    valid_chars = {r[0] for r in dst.execute(text("SELECT id::text FROM characters")).fetchall()}
    valid_locs = {r[0] for r in dst.execute(text("SELECT id::text FROM locations")).fetchall()}
    records = [
        {"character_id": _uuid(r[0]), "location_id": _uuid(r[1])}
        for r in rows
        if _uuid(r[0]) in valid_chars and _uuid(r[1]) in valid_locs
    ]
    skipped = len(rows) - len(records)
    if skipped:
        log.warning("character_locations: skipping %d orphaned rows", skipped)
    if not records:
        return 0
    dst.execute(
        text("""
        INSERT INTO character_locations (character_id, location_id)
        VALUES (:character_id, :location_id)
        ON CONFLICT DO NOTHING
    """),
        records,
    )
    return len(records)


def _migrate_character_organizations(src, dst) -> int:
    cols = [
        row[1] for row in src.execute(text("PRAGMA table_info(character_organizations)")).fetchall()
    ]
    has_role = "role" in cols
    rows = src.execute(
        text(
            "SELECT character_id, organization_id"
            + (", role" if has_role else "")
            + " FROM character_organizations"
        )
    ).fetchall()
    if not rows:
        return 0
    # Load valid IDs from PostgreSQL to skip orphaned junction rows.
    valid_chars = {r[0] for r in dst.execute(text("SELECT id::text FROM characters")).fetchall()}
    valid_orgs = {r[0] for r in dst.execute(text("SELECT id::text FROM organizations")).fetchall()}
    records = [
        {
            "character_id": _uuid(r[0]),
            "organization_id": _uuid(r[1]),
            "role": r[2] if has_role else None,
        }
        for r in rows
        if _uuid(r[0]) in valid_chars and _uuid(r[1]) in valid_orgs
    ]
    skipped = len(rows) - len(records)
    if skipped:
        log.warning("character_organizations: skipping %d orphaned rows", skipped)
    if not records:
        return 0
    dst.execute(
        text("""
        INSERT INTO character_organizations (character_id, organization_id, role)
        VALUES (:character_id, :organization_id, :role)
        ON CONFLICT DO NOTHING
    """),
        records,
    )
    return len(records)


def _migrate_organization_relationships(src, dst) -> int:
    rows = src.execute(
        text(
            "SELECT id, organization_id, related_organization_id, relationship_type FROM organization_relationships"
        )
    ).fetchall()
    if not rows:
        return 0
    dst.execute(
        text("""
        INSERT INTO organization_relationships (id, organization_id, related_organization_id, relationship_type)
        VALUES (:id, :organization_id, :related_organization_id, :relationship_type)
        ON CONFLICT DO NOTHING
    """),
        [
            {
                "id": _uuid(r[0]),
                "organization_id": _uuid(r[1]),
                "related_organization_id": _uuid(r[2]),
                "relationship_type": r[3],
            }
            for r in rows
        ],
    )
    return len(rows)


# ---------------------------------------------------------------------------
# Count comparison
# ---------------------------------------------------------------------------

TABLES = [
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
]


def _count(conn, table: str) -> int:
    row = conn.execute(text(f"SELECT COUNT(*) FROM {table}")).fetchone()
    return row[0] if row else 0


def _print_counts(src, dst) -> bool:
    ok = True
    log.info("%-30s %10s %10s %6s", "TABLE", "SQLITE", "POSTGRES", "MATCH")
    log.info("-" * 62)
    for table in TABLES:
        s = _count(src, table)
        d = _count(dst, table)
        match = "✓" if s == d else "✗"
        if s != d:
            ok = False
        log.info("%-30s %10d %10d %6s", table, s, d, match)
    return ok


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    log.info("Starting SQLite → PostgreSQL migration")
    log.info("SQLite: murim_dev.db")
    log.info("PostgreSQL: %s", PG_URL.split("@")[-1])

    with sqlite_engine.connect() as src, pg_engine.connect() as dst:
        # Migrate in FK-safe order
        steps = [
            ("novels", _migrate_novels),
            ("locations", _migrate_locations),
            ("organizations", _migrate_organizations),
            ("characters", _migrate_characters),
            ("chapters", _migrate_chapters),
            ("aliases", _migrate_aliases),
            ("titles", _migrate_titles),
            ("relationships", _migrate_relationships),
            ("character_locations", _migrate_character_locations),
            ("character_organizations", _migrate_character_organizations),
            ("organization_relationships", _migrate_organization_relationships),
        ]
        for table, fn in steps:
            log.info("Migrating %s ...", table)
            count = fn(src, dst)
            dst.commit()
            log.info("  → %d rows committed", count)

        log.info("\nCount comparison:")
        all_match = _print_counts(src, dst)

    if all_match:
        log.info("\n✓ Migration complete — all counts match.")
    else:
        log.error("\n✗ Migration complete — DIVERGENCE detected. Check counts above.")
        sys.exit(1)


if __name__ == "__main__":
    main()
