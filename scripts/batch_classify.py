"""
Batch classify archetypes for all characters in PostgreSQL.

Uses character name + description as text corpus, augmented by chapter mentions
when available. Stores results as JSON in the `archetype` column.

Usage:
    DATABASE_URL=postgresql://... python scripts/batch_classify.py [--force] [--report]

Options:
    --force   Re-classify even if archetype is already set
    --report  Print distribution of NarrativeRole and CombatStyle after completion
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from collections import Counter, defaultdict

from sqlalchemy import create_engine, text

# Add project root to path so we can import app modules.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.entities.archetype import CharacterArchetype  # noqa: E402
from app.nlp.archetype_classifier import ArchetypeClassifier  # noqa: E402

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


def _build_corpus(name: str, description: str | None, chapter_texts: list[str]) -> str:
    """Combine name, description, and relevant chapter excerpts into a text corpus."""
    parts = [name]
    if description:
        parts.append(description)
    # Add chapter excerpts where character is mentioned
    for text_content in chapter_texts[:3]:  # cap at 3 chapters
        # Extract sentences containing the character's name
        sentences = [s.strip() for s in text_content.split(".") if name.lower() in s.lower()]
        if sentences:
            parts.append(". ".join(sentences[:10]))  # at most 10 sentences per chapter
    return " ".join(parts)


def run(force: bool = False, report: bool = False, batch_size: int = 200) -> None:
    engine = create_engine(PG_URL)
    classifier = ArchetypeClassifier()

    with engine.connect() as conn:
        # Load characters to classify.
        if force:
            q = "SELECT id::text, name, canonical_name, description FROM characters ORDER BY name"
        else:
            q = "SELECT id::text, name, canonical_name, description FROM characters WHERE archetype IS NULL ORDER BY name"
        characters = conn.execute(text(q)).fetchall()
        total = len(characters)
        log.info("Characters to classify: %d (force=%s)", total, force)
        if total == 0:
            log.info("Nothing to do.")
            if report:
                _print_report(conn)
            return

        # Pre-load chapter content indexed by chapter id.
        # We'll do name-based lookup in memory to avoid N+1 queries.
        log.info("Loading chapter content for corpus building ...")
        chapter_rows = conn.execute(
            text("SELECT id::text, content FROM chapters WHERE content IS NOT NULL")
        ).fetchall()
        # Build character-name → excerpt mapping (case-insensitive)
        # For efficiency, we scan chapters once and build a reverse index.
        log.info("  Loaded %d chapters, building name→excerpt index ...", len(chapter_rows))

        # Build set of character names for quick lookup
        name_set = {r[1].lower(): r[0] for r in characters}  # canonical_name.lower → char_id

        # For each chapter, collect excerpts per character name
        name_to_excerpts: dict[str, list[str]] = defaultdict(list)
        for _chap_id, content in chapter_rows:
            if not content:
                continue
            content_lower = content.lower()
            for char_name_lower, char_id in name_set.items():
                if char_name_lower in content_lower and len(name_to_excerpts[char_id]) < 3:
                    name_to_excerpts[char_id].append(content)

        log.info("  Index built for %d characters.", len(name_to_excerpts))

        # Classify in batches.
        done = 0
        errors = 0
        t0 = time.time()

        for i, row in enumerate(characters):
            char_id, name, _canonical_name, description = row[0], row[1], row[2], row[3]

            # Build corpus
            excerpts = name_to_excerpts.get(char_id, [])
            corpus = _build_corpus(name, description, excerpts)

            # Classify
            try:
                archetype: CharacterArchetype = classifier.classify(char_id, corpus)
                archetype_json = json.dumps(
                    {
                        "narrative_role": archetype.narrative_role.value,
                        "combat_style": archetype.combat_style.value,
                        "personality_traits": [t.value for t in archetype.personality_traits],
                        "role_confidence": archetype.role_confidence,
                        "combat_confidence": archetype.combat_confidence,
                        "trait_scores": archetype.trait_scores,
                        "classified_by": archetype.classified_by,
                    }
                )
            except Exception as exc:
                log.warning("Classification failed for %s (%s): %s", char_id, name, exc)
                errors += 1
                continue

            try:
                conn.execute(
                    text("UPDATE characters SET archetype = :archetype WHERE id::text = :id"),
                    {"archetype": archetype_json, "id": char_id},
                )
                done += 1
            except Exception as exc:
                log.warning("DB update failed for %s: %s", char_id, exc)
                errors += 1
                continue

            # Commit in batches
            if (i + 1) % batch_size == 0:
                conn.commit()
                elapsed = time.time() - t0
                rate = done / elapsed if elapsed > 0 else 0
                remaining = (total - i - 1) / rate if rate > 0 else 0
                log.info(
                    "Progress: %d/%d classified (%d errors) — %.0f/s — ETA %.0fs",
                    done,
                    total,
                    errors,
                    rate,
                    remaining,
                )

        conn.commit()
        elapsed = time.time() - t0
        log.info("\nDone: %d classified, %d errors in %.1fs", done, errors, elapsed)

        # Validation
        row_count = conn.execute(
            text("SELECT COUNT(*) FROM characters WHERE archetype IS NOT NULL")
        ).fetchone()
        classified = row_count[0] if row_count else 0
        total_chars = conn.execute(text("SELECT COUNT(*) FROM characters")).fetchone()[0]
        pct = 100.0 * classified / total_chars if total_chars > 0 else 0
        log.info(
            "Validation: %d/%d characters have archetype (%.1f%%)",
            classified,
            total_chars,
            pct,
        )
        if pct < 95.0:
            log.error("Coverage below 95%% threshold!")
            sys.exit(1)
        else:
            log.info("✓ Coverage ≥ 95%% — archetype step complete.")

        if report:
            _print_report(conn)


def _print_report(conn) -> None:
    """Print distribution of NarrativeRole and CombatStyle."""
    rows = conn.execute(
        text("SELECT archetype FROM characters WHERE archetype IS NOT NULL")
    ).fetchall()

    role_counter: Counter = Counter()
    style_counter: Counter = Counter()
    role_conf_total = 0.0
    style_conf_total = 0.0
    n = 0

    for (archetype_json,) in rows:
        try:
            data = json.loads(archetype_json)
            role_counter[data.get("narrative_role", "unknown")] += 1
            style_counter[data.get("combat_style", "unknown")] += 1
            role_conf_total += data.get("role_confidence", 0.0)
            style_conf_total += data.get("combat_confidence", 0.0)
            n += 1
        except (json.JSONDecodeError, TypeError):
            continue

    log.info("\n=== Archetype Distribution Report ===")
    log.info("Total classified: %d", n)

    log.info("\nNarrativeRole distribution:")
    for role, count in role_counter.most_common():
        log.info("  %-20s %5d (%5.1f%%)", role, count, 100.0 * count / n)

    log.info("\nCombatStyle distribution:")
    for style, count in style_counter.most_common():
        log.info("  %-20s %5d (%5.1f%%)", style, count, 100.0 * count / n)

    if n > 0:
        log.info("\nAverage confidences:")
        log.info("  NarrativeRole: %.4f", role_conf_total / n)
        log.info("  CombatStyle:   %.4f", style_conf_total / n)
    log.info("=====================================\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Batch classify archetypes for all characters")
    parser.add_argument("--force", action="store_true", help="Re-classify already-classified chars")
    parser.add_argument("--report", action="store_true", help="Print distribution after completion")
    args = parser.parse_args()
    run(force=args.force, report=args.report)


if __name__ == "__main__":
    main()
