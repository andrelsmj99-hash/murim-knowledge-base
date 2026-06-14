"""
Generate sentence-transformers embeddings in batch for all characters in PostgreSQL.

Usage:
    DATABASE_URL=postgresql://... python scripts/batch_embed.py [--force] [--batch-size N]

Options:
    --force       Re-generate embeddings even if embedding_vec is already populated
    --batch-size  Number of characters to encode per inference call (default: 128)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time

from sqlalchemy import create_engine, text

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

PG_URL = os.environ.get("DATABASE_URL", "")
if not PG_URL or not PG_URL.startswith("postgresql"):
    log.error("DATABASE_URL must be set to a PostgreSQL connection string.")
    sys.exit(1)


def _to_pg_vector(floats: list[float]) -> str:
    return "[" + ",".join(f"{v:.8g}" for v in floats) + "]"


def run(force: bool = False, batch_size: int = 128) -> None:
    engine = create_engine(PG_URL)

    # Load model early so we can fail fast if unavailable.
    log.info("Loading sentence-transformers model ...")
    try:
        from sentence_transformers import SentenceTransformer

        model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")
    except ImportError:
        log.error("sentence-transformers not installed. Run: pip install sentence-transformers")
        sys.exit(1)
    log.info("Model loaded.")

    with engine.connect() as conn:
        # Fetch characters (optionally skip already-embedded ones).
        if force:
            q = "SELECT id::text, name, description FROM characters ORDER BY name"
        else:
            q = "SELECT id::text, name, description FROM characters WHERE embedding_vec IS NULL ORDER BY name"
        rows = conn.execute(text(q)).fetchall()
        total = len(rows)
        log.info("Characters to embed: %d (force=%s)", total, force)
        if total == 0:
            log.info("Nothing to do.")
            return

        done = 0
        errors = 0
        t0 = time.time()

        for batch_start in range(0, total, batch_size):
            batch = rows[batch_start : batch_start + batch_size]
            # Build text representation for each character.
            texts = [f"{r[1]}. {r[2]}" if r[2] else r[1] for r in batch]
            # Batch encode.
            try:
                vecs = model.encode(texts, convert_to_numpy=True, show_progress_bar=False)
            except Exception as exc:
                log.error("Batch encode failed at offset %d: %s", batch_start, exc)
                errors += len(batch)
                continue

            # Persist each vector.
            for row, vec in zip(batch, vecs, strict=False):
                char_id = row[0]
                vec_str = _to_pg_vector(vec.tolist())
                embedding_json = json.dumps(vec.tolist())
                try:
                    conn.execute(
                        text(
                            "UPDATE characters SET "
                            "embedding_vec = (:vec)::vector, "
                            "embedding = :emb "
                            "WHERE id::text = :id"
                        ),
                        {"vec": vec_str, "emb": embedding_json, "id": char_id},
                    )
                except Exception as exc:
                    log.warning("Failed to persist embedding for %s: %s", char_id, exc)
                    errors += 1
                    continue
                done += 1

            conn.commit()
            elapsed = time.time() - t0
            rate = done / elapsed if elapsed > 0 else 0
            remaining = (total - done - errors) / rate if rate > 0 else 0
            log.info(
                "Progress: %d/%d embedded (%d errors) — %.1f/s — ETA %.0fs",
                done,
                total,
                errors,
                rate,
                remaining,
            )

    elapsed = time.time() - t0
    log.info(
        "\nDone: %d embedded, %d errors in %.1fs",
        done,
        errors,
        elapsed,
    )

    # Validation query.
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT COUNT(*) FROM characters WHERE embedding_vec IS NOT NULL")
        ).fetchone()
        embedded_count = row[0] if row else 0
        total_chars = conn.execute(text("SELECT COUNT(*) FROM characters")).fetchone()[0]
        pct = 100.0 * embedded_count / total_chars if total_chars > 0 else 0
        log.info(
            "Validation: %d/%d characters have embedding_vec (%.1f%%)",
            embedded_count,
            total_chars,
            pct,
        )
        if pct < 95.0:
            log.error("Coverage below 95%% threshold!")
            sys.exit(1)
        else:
            log.info("✓ Coverage ≥ 95%% — embedding step complete.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Batch generate embeddings for all characters")
    parser.add_argument("--force", action="store_true", help="Re-embed already-embedded characters")
    parser.add_argument("--batch-size", type=int, default=128, help="Inference batch size")
    args = parser.parse_args()
    run(force=args.force, batch_size=args.batch_size)


if __name__ == "__main__":
    main()
