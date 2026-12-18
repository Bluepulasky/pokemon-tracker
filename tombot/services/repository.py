"""PokemonRepo — the only module in the app that issues SQL.

Spec §22/§31: Flask routes must never touch SQLite directly. Services call the
repo too; nothing else opens a connection.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Sequence

log = logging.getLogger(__name__)

from ..config import (CONDITIONS, DEFAULT_CONDITION, DEFAULT_MODIFIERS,
                      POKEDEX_MAX, RETIRED_CONDITIONS)
from .printing_variants import variants_for

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SCHEMA_VERSION = "1"

# The one answer to "how many copies of this slot do I hold?" (#82).
#
# Four views asked it and only one of them read the "any version counts" flag,
# so a set with loose completion on reported a card as held on the Sets page and
# as entirely missing in the Faltantes list — the same card, two answers on two
# screens. Every caller now selects from this, and a change to what counts as
# held lands on all of them at once.
#
# Strict (the default): only the set's own printing counts. Loose (the set has a
# set_loose_completion row): any owned reprint of a slot member counts, a reprint
# being the same name AND illustrator — so the Fossil Magneton fills a Fossil
# slot but the Base Set one, which shares only the name, does not.
SLOT_HELD_CTE = """
    WITH slot_held AS (
        SELECT sl.id AS slot_id, sl.set_id AS set_id,
               COALESCE(t.target, 1) AS want,
               CASE WHEN lc.set_id IS NOT NULL THEN
                 (SELECT COALESCE(SUM(i.quantity), 0)
                    FROM collection_items i
                    JOIN cards ci ON ci.id = i.card_id
                   WHERE EXISTS (
                       SELECT 1 FROM set_slot_cards m2
                       JOIN cards c2 ON c2.id = m2.card_id
                      WHERE m2.slot_id = sl.id
                        AND c2.name_key = ci.name_key
                        AND IFNULL(c2.artist,'') = IFNULL(ci.artist,'')))
               ELSE
                 (SELECT COALESCE(SUM(i.quantity), 0)
                    FROM set_slot_cards m
                    JOIN collection_items i ON i.card_id = m.card_id
                   WHERE m.slot_id = sl.id)
               END AS held
          FROM set_slots sl
          LEFT JOIN card_targets t ON t.card_id = sl.display_card_id
          LEFT JOIN set_loose_completion lc ON lc.set_id = sl.set_id
    )
"""


def _number_sort(number: str) -> float:
    """Sort key for card numbers.

    Numbers are strings ('4', 'H12', 'SH1', 'TG04'); sorting lexically puts #10
    before #2. Prefixed numbers sort after plain ones so promos land at the end.
    """
    if not number:
        return 999999.0
    m = re.search(r"(\d+)", number)
    if not m:
        return 999998.0
    n = float(m.group(1))
    return n + 100000.0 if number[0].isalpha() else n


class PokemonRepo:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()

    # ------------------------------------------------------------------ conn
    # Columns of collection_items are listed explicitly wherever a query also
    # computes `rating`. An upgraded database still carries the retired
    # collection_items.rating column, and `SELECT i.*` would emit a second
    # column of that name which shadows the real value — a bug that appears only
    # on installs that have been through the migration.

    def connect(self) -> sqlite3.Connection:
        """This thread's connection, opened once and reused.

        Opening a fresh connection per query cost 362 connections for a single
        collection page, each re-running the four PRAGMAs below. `journal_mode =
        WAL` needs a brief exclusive lock, so with a writer active (a catalog
        import, a price run) those all queued on the lock and the app stalled.
        One connection per thread removes that contention entirely.
        """
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        try:
            conn.row_factory = sqlite3.Row
            # SQLite defaults foreign_keys OFF; without this every FK is decorative.
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")  # writers must not block readers
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA synchronous = NORMAL")
        except Exception:
            conn.close()        # a half-configured connection must not leak
            raise
        self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    @contextmanager
    def tx(self):
        """Transaction scope, re-entrant.

        Several repo methods call others (get_collection_item -> get_photos), so
        nested blocks must join the outer transaction rather than commit half of
        it and leave the rest uncommitted.
        """
        conn = self.connect()
        depth = getattr(self._local, "depth", 0)
        self._local.depth = depth + 1
        try:
            yield conn
            if depth == 0:
                conn.commit()
        except Exception:
            if depth == 0:
                conn.rollback()
            raise
        finally:
            self._local.depth = depth

    def _all(self, sql: str, params: Sequence = ()) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute(sql, params).fetchall()]

    def _one(self, sql: str, params: Sequence = ()) -> dict | None:
        with self.tx() as c:
            r = c.execute(sql, params).fetchone()
            return dict(r) if r else None

    def _scalar(self, sql: str, params: Sequence = ()) -> Any:
        with self.tx() as c:
            r = c.execute(sql, params).fetchone()
            return r[0] if r else None

    # ---------------------------------------------------------------- schema
    def init_db(self) -> None:
        """Create the schema. schema.sql is the single source of truth.

        Every statement is CREATE ... IF NOT EXISTS, so this is safe to run on
        every start and does nothing to an existing database. There are no
        migrations: a schema change is a change to schema.sql, and a database
        from before it is recreated (the app is rebuilt from set imports, so
        there is nothing to preserve). Keep it that simple."""
        with self.tx() as c:
            self._retire_product_keyed_market_products(c)
            self._keep_one_primary_photo_per_item(c)
            self._add_cover_column_to_photos(c)
            self._add_name_key_column_to_cards(c)
            c.executescript(SCHEMA_PATH.read_text())
            self._fill_missing_name_keys(c)
            cols = {r["name"] for r in c.execute("PRAGMA table_info(collection_items)")}
            if "first_edition" not in cols:
                c.execute("ALTER TABLE collection_items ADD COLUMN first_edition INTEGER NOT NULL DEFAULT 0")
            cols = {r["name"] for r in c.execute("PRAGMA table_info(card_targets)")}
            if "note" not in cols:
                c.execute("ALTER TABLE card_targets ADD COLUMN note TEXT")
            # Seed the condition multipliers. INSERT OR IGNORE keeps any the user
            # has edited, and costs nothing on a database that already has them.
            for kind, key, mult in DEFAULT_MODIFIERS:
                c.execute(
                    "INSERT OR IGNORE INTO price_modifiers(kind, key, multiplier) "
                    "VALUES (?,?,?)", (kind, key, mult))
            c.execute(
                "INSERT INTO app_meta(key, value) VALUES ('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_at=datetime('now')", (SCHEMA_VERSION,))
        # A new entry in RARITY_CANON otherwise only helps the next import, and
        # a rarity stored two ways is a live error on the maintenance page — a
        # rule excluding one spelling silently keeps the other. Cheap and
        # idempotent: one DISTINCT over a column that has a handful of values.
        from .tcggo_catalog import (canonicalise_stored_rarities,
                                    rederive_stored_rarities)
        canonicalise_stored_rarities(self)
        # A rarity decided by whichever print run had stock on import day is
        # re-decided from the runs themselves (#105), free, since the products
        # are already here.
        rederive_stored_rarities(self)
        # Same shape of problem: ranks were stored per printing, so one card
        # could hold two of them. Resolving it on start is what clears the
        # Blastoise that is a 3 in Base and a 4 in Celebrations (#76).
        self.unify_reprint_ratings()
        # The species list ships with the app, and which Pokémon a card is of
        # comes from its name (#116). Both are free, so a database from before
        # the Pokédex fills itself in on start.
        from .pokedex import bundled_species, derive_dex
        self.seed_species(bundled_species())
        derive_dex(self)
        # A card an earlier import split on its illustrator's co-credit is
        # joined back from the products already stored (#108), and any goal
        # over its set is rebuilt so the dropped half's slot goes with it.
        rejoined = self.rejoin_split_cards()
        if rejoined["moved"]:
            from .setbuilder import SetBuilder
            for cset in self.list_collection_sets():
                rules = json.loads(cset.get("rules_json") or "{}")
                if set(rules.get("include_sets") or []) & set(rejoined["sets"]):
                    SetBuilder(self).build(cset["id"])

    @staticmethod
    def _retire_product_keyed_market_products(c) -> None:
        """Drop a market_products still keyed on Cardmarket's product id (#68).

        `schema.sql` is CREATE ... IF NOT EXISTS, so a changed table is the one
        thing init_db cannot deliver on its own — the old shape would survive
        untouched and every insert would still collapse two print runs into one.

        Dropping it is safe in a way dropping most tables is not: market_products
        holds nothing the user typed. It is rebuilt in full by re-importing a
        set, which is the same action that created it. What the user owns lives
        in collection_items, which is left alone — `relink_collection_products`
        reattaches those rows after the re-import.
        """
        cols = {r["name"] for r in c.execute("PRAGMA table_info(market_products)")}
        if not cols or "id" in cols:
            return                       # absent, or already the printing-keyed shape
        n = c.execute("SELECT COUNT(*) FROM market_products").fetchone()[0]
        log.warning("market_products is keyed on the Cardmarket product id; "
                    "dropping %d row(s) so the printing-keyed table can be "
                    "created. Re-import your sets to refill it (#68).", n)
        c.execute("DROP TABLE market_products")

    @staticmethod
    def _add_cover_column_to_photos(c) -> None:
        """Add collection_photos.is_cover to a database from before it.

        Unlike the other ALTER TABLE self-heals this one has to run before
        schema.sql, because schema.sql creates a partial index on the column
        and CREATE INDEX fails with "no such column" if it is not there yet.
        On a fresh database the table does not exist and CREATE TABLE
        brings the column itself.
        """
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='collection_photos'").fetchone():
            return
        cols = {r["name"] for r in c.execute("PRAGMA table_info(collection_photos)")}
        if "is_cover" not in cols:
            c.execute("ALTER TABLE collection_photos ADD COLUMN is_cover INTEGER NOT NULL DEFAULT 0")

    @staticmethod
    def _add_name_key_column_to_cards(c) -> None:
        """Add cards.name_key to a database from before it (#102).

        Runs before schema.sql for the same reason `_add_cover_column_to_photos`
        does: schema.sql indexes the column, and CREATE INDEX fails with "no
        such column" on a table that predates it. The values are filled in
        afterwards by `_fill_missing_name_keys`, once the table surely exists.
        """
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='cards'").fetchone():
            return
        cols = {r["name"] for r in c.execute("PRAGMA table_info(cards)")}
        if "name_key" not in cols:
            c.execute("ALTER TABLE cards ADD COLUMN name_key TEXT")

    @staticmethod
    def _fill_missing_name_keys(c) -> None:
        """Compute name_key for every card that has none.

        The key is `normalized_name` of the card name, and that is Python
        (unicode decomposition), not something SQLite can derive for itself —
        so a database that got the column from the ALTER above still has to be
        filled here. Idempotent: a card with a key is not touched.
        """
        from .tcggo_catalog import normalized_name
        rows = c.execute("SELECT id, name FROM cards WHERE name_key IS NULL").fetchall()
        if rows:
            c.executemany("UPDATE cards SET name_key = ? WHERE id = ?",
                          [(normalized_name(r["name"]), r["id"]) for r in rows])

    @staticmethod
    def _keep_one_primary_photo_per_item(c) -> None:
        """Leave each item with exactly one primary photo (#93).

        Runs before schema.sql so the unique index on (item_id) WHERE
        is_primary = 1 can be created on a database that already holds
        duplicates. The photo that keeps the flag is the first by position,
        then by id; an item whose photos have no primary gets its first one.
        """
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='collection_photos'").fetchone():
            return
        demoted = c.execute(
            """UPDATE collection_photos SET is_primary = 0
               WHERE is_primary = 1 AND id <> (
                   SELECT p.id FROM collection_photos p
                   WHERE p.item_id = collection_photos.item_id AND p.is_primary = 1
                   ORDER BY p.position, p.id LIMIT 1)""").rowcount
        promoted = c.execute(
            """UPDATE collection_photos SET is_primary = 1
               WHERE id IN (
                   SELECT (SELECT p.id FROM collection_photos p
                           WHERE p.item_id = q.item_id ORDER BY p.position, p.id LIMIT 1)
                   FROM collection_photos q GROUP BY q.item_id
                   HAVING SUM(q.is_primary) = 0)""").rowcount
        if demoted or promoted:
            log.warning("collection_photos: %d extra primary flag(s) cleared, "
                        "%d item(s) given one (#93)", demoted, promoted)

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        v = self._scalar("SELECT value FROM app_meta WHERE key = ?", (key,))
        return v if v is not None else default

    def set_meta(self, key: str, value: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO app_meta(key, value) VALUES (?,?) ON CONFLICT(key) "
                "DO UPDATE SET value=excluded.value, updated_at=datetime('now')",
                (key, value),
            )

    # --------------------------------------------------------------- catalog
    def upsert_official_set(self, s: dict) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO official_sets
                     (id,name,series,printed_total,total,release_date,ptcgo_code,logo_url,symbol_url,source)
                   VALUES (:id,:name,:series,:printed_total,:total,:release_date,:ptcgo_code,
                           :logo_url,:symbol_url,:source)
                   ON CONFLICT(id) DO UPDATE SET
                     name=excluded.name, series=excluded.series,
                     printed_total=excluded.printed_total, total=excluded.total,
                     release_date=excluded.release_date, ptcgo_code=excluded.ptcgo_code,
                     logo_url=excluded.logo_url, symbol_url=excluded.symbol_url,
                     updated_at=datetime('now')""",
                {"source": "pokemontcgio", **s},
            )

    def upsert_cards(self, cards: Iterable[dict]) -> int:
        """Bulk upsert. Never clears image_local — a re-import must not throw away
        the cached image files (external data must not overwrite local state).
        The same goes for types_json: tcggo never sends an energy type, so it is
        filled locally (the card-meta CSV) and an import carrying an empty list
        must leave the filled one in place."""
        from .tcggo_catalog import normalized_name
        rows = []
        for c in cards:
            rows.append({
                "id": c["id"],
                "official_set_id": c["official_set_id"],
                "name": c["name"],
                "name_key": normalized_name(c["name"]),
                "number": str(c.get("number") or ""),
                "number_sort": _number_sort(str(c.get("number") or "")),
                "rarity": c.get("rarity"),
                "supertype": c.get("supertype"),
                "subtypes_json": json.dumps(c.get("subtypes") or []),
                "types_json": json.dumps(c.get("types") or []),
                "artist": c.get("artist"),
                "image_small_url": c.get("image_small_url"),
                "image_large_url": c.get("image_large_url"),
                "external_ids_json": json.dumps(c.get("external_ids") or {}),
                "source": c.get("source", "pokemontcgio"),
            })
        if not rows:
            return 0
        with self.tx() as conn:
            conn.executemany(
                """INSERT INTO cards
                     (id,official_set_id,name,name_key,number,number_sort,rarity,supertype,
                      subtypes_json,types_json,artist,image_small_url,image_large_url,
                      external_ids_json,source)
                   VALUES (:id,:official_set_id,:name,:name_key,:number,:number_sort,:rarity,:supertype,
                           :subtypes_json,:types_json,:artist,:image_small_url,:image_large_url,
                           :external_ids_json,:source)
                   ON CONFLICT(id) DO UPDATE SET
                     official_set_id=excluded.official_set_id, name=excluded.name,
                     name_key=excluded.name_key,
                     number=excluded.number, number_sort=excluded.number_sort,
                     rarity=excluded.rarity, supertype=excluded.supertype,
                     subtypes_json=excluded.subtypes_json,
                     types_json=CASE WHEN excluded.types_json IN ('', '[]')
                                     THEN cards.types_json ELSE excluded.types_json END,
                     artist=excluded.artist, image_small_url=excluded.image_small_url,
                     image_large_url=excluded.image_large_url,
                     external_ids_json=excluded.external_ids_json,
                     updated_at=datetime('now')""",
                rows,
            )
        # A card ranked before this set existed has reprints in it now, and they
        # arrived unranked. Catching that here rather than leaving it to the
        # next start is what stops an import re-opening the split (#76); scoped
        # to the names just written, so it costs nothing on a big catalogue.
        self.unify_reprint_ratings([r["name_key"] for r in rows])
        return len(rows)

    def set_card_image_local(self, card_id: str, rel_path: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE cards SET image_local=? WHERE id=?", (rel_path, card_id))

    def set_card_market_url(self, card_id: str, url: str) -> None:
        """Store the resolved Cardmarket product URL alongside the other external ids."""
        with self.tx() as c:
            c.execute(
                "UPDATE cards SET external_ids_json = "
                "json_set(COALESCE(external_ids_json, '{}'), '$.cardmarket_direct', ?), "
                "updated_at = datetime('now') WHERE id = ?",
                (url, card_id),
            )

    def set_card_market_urls(self, pairs: list[tuple[str, str]]) -> int:
        """Store many resolved URLs in ONE transaction.

        The per-card version below is fine for a handful, but a full catalog run
        is 1100+ writes: taken one transaction at a time it holds the write lock
        almost continuously and starves concurrent reads, which makes the web UI
        hang while an import is running.
        """
        if not pairs:
            return 0
        with self.tx() as c:
            c.executemany(
                "UPDATE cards SET external_ids_json = "
                "json_set(COALESCE(external_ids_json, '{}'), '$.cardmarket_direct', ?), "
                "updated_at = datetime('now') WHERE id = ?",
                [(url, cid) for cid, url in pairs],
            )
        return len(pairs)

    def count_market_urls(self) -> int:
        return self._scalar(
            "SELECT COUNT(*) FROM cards "
            "WHERE json_extract(external_ids_json, '$.cardmarket_direct') IS NOT NULL"
        ) or 0

    def cards_missing_local_image(self, limit: int = 5000) -> list[dict]:
        return self._all(
            "SELECT id, image_small_url FROM cards "
            "WHERE image_local IS NULL AND image_small_url IS NOT NULL LIMIT ?", (limit,)
        )

    def get_card(self, card_id: str) -> dict | None:
        return self._one(
            "SELECT c.*, os.name AS set_name, os.ptcgo_code "
            "FROM cards c JOIN official_sets os ON os.id=c.official_set_id WHERE c.id=?",
            (card_id,),
        )

    def list_official_sets(self) -> list[dict]:
        return self._all("SELECT * FROM official_sets ORDER BY release_date")

    def search_cards(self, q: str = "", official_set: str = "", rarity: str = "",
                     page: int = 1, page_size: int = 60) -> tuple[list[dict], int]:
        where, params = ["1=1"], []
        if q:
            where.append("(c.name LIKE ? OR c.number LIKE ? OR c.id LIKE ?)")
            params += [f"%{q}%", f"{q}%", f"%{q}%"]
        if official_set:
            where.append("c.official_set_id = ?")
            params.append(official_set)
        if rarity:
            where.append("c.rarity = ?")
            params.append(rarity)
        w = " AND ".join(where)
        total = self._scalar(f"SELECT COUNT(*) FROM cards c WHERE {w}", params) or 0
        rows = self._all(
            f"""SELECT c.*, os.name AS set_name FROM cards c
                JOIN official_sets os ON os.id=c.official_set_id
                WHERE {w} ORDER BY os.release_date, c.number_sort
                LIMIT ? OFFSET ?""",
            params + [page_size, (page - 1) * page_size],
        )
        return rows, total

    def search_cards_grouped(self, q: str, limit: int = 25) -> list[dict]:
        """Catalogue hits for the global search, one per logical card (#104).

        A card printed in four sets is one answer, not four: the hits are
        grouped by reprint — same name key and illustrator, the definition the
        version picker uses — and the group is shown as its earliest printing,
        the set the card is originally from. Each row says whether any printing
        of it is in the collection, so the "en colección" tag does not depend
        on which printing happens to be held.

        A card from a hidden set is left out. Hidden is a fact about a
        collecting goal, so a catalogue set counts as hidden when some hidden
        goal is built on it and no visible goal is.
        """
        like = f"%{q}%"
        return self._all(
            """WITH hits AS (
                    SELECT c.*, os.name AS set_name, os.release_date AS set_release,
                           ROW_NUMBER() OVER (
                               PARTITION BY c.name_key, IFNULL(c.artist, '')
                               ORDER BY os.release_date, c.number_sort, c.id) AS rn,
                           EXISTS (SELECT 1 FROM collection_items i
                                     JOIN cards oc ON oc.id = i.card_id
                                    WHERE oc.name_key = c.name_key
                                      AND IFNULL(oc.artist,'') = IFNULL(c.artist,'')) AS owned
                      FROM cards c
                      JOIN official_sets os ON os.id = c.official_set_id
                     WHERE (c.name LIKE ? OR c.number LIKE ? OR c.id LIKE ?)
                       AND NOT (
                           EXISTS (SELECT 1 FROM set_hidden h
                                     JOIN collection_sets s ON s.id = h.set_id
                                     JOIN json_each(s.rules_json, '$.include_sets') j
                                    WHERE j.value = c.official_set_id)
                           AND NOT EXISTS (SELECT 1 FROM collection_sets s
                                     JOIN json_each(s.rules_json, '$.include_sets') j
                                    WHERE j.value = c.official_set_id
                                      AND NOT EXISTS (SELECT 1 FROM set_hidden h
                                                       WHERE h.set_id = s.id)))
                )
                SELECT * FROM hits WHERE rn = 1
                 ORDER BY set_release, number_sort
                 LIMIT ?""",
            (like, f"{q}%", like, limit))

    def count_cards(self) -> int:
        return self._scalar("SELECT COUNT(*) FROM cards") or 0

    # ------------------------------------------------------------- printings
    def printings_for_card(self, card_id: str) -> list[dict]:
        """Every catalog printing of the logical card this card belongs to.

        Returns [] when the card has no siblings — the UI then has nothing to ask
        about and skips the edition selector entirely.
        """
        return self._all(
            """SELECT p.*, c.name, c.number, c.rarity, c.image_local,
                      c.image_small_url, os.release_date
               FROM card_printings p
               JOIN cards c ON c.id = p.card_id
               JOIN official_sets os ON os.id = p.official_set_id
               WHERE p.print_group = (SELECT print_group FROM card_printings
                                       WHERE card_id = ? LIMIT 1)
               ORDER BY os.release_date""",
            (card_id,),
        )

    def get_printing(self, printing_id: int) -> dict | None:
        return self._one("SELECT * FROM card_printings WHERE id = ?", (printing_id,))

    def count_printings(self) -> int:
        return self._scalar("SELECT COUNT(*) FROM card_printings") or 0

    # --------------------------------------------------------- personal sets
    def upsert_collection_set(self, s: dict) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO collection_sets(id,name,description,group_name,position,rules_json)
                   VALUES (:id,:name,:description,:group_name,:position,:rules_json)
                   ON CONFLICT(id) DO UPDATE SET
                     name=excluded.name, description=excluded.description,
                     group_name=excluded.group_name, position=excluded.position,
                     rules_json=excluded.rules_json, updated_at=datetime('now')""",
                {"description": None, "group_name": None, "position": 0, "rules_json": None, **s},
            )

    def get_collection_set(self, set_id: str) -> dict | None:
        return self._one("SELECT * FROM collection_sets WHERE id=?", (set_id,))

    def list_collection_sets(self) -> list[dict]:
        return self._all("SELECT * FROM collection_sets ORDER BY position, name")

    def delete_collection_set(self, set_id: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM collection_sets WHERE id=?", (set_id,))

    # ----------------------------------------------------------- hidden sets
    def set_hidden(self, set_id: str, hidden: bool) -> None:
        """Hide or show a set. Hiding keeps everything; it only marks the set so
        it drops off the Sets page and out of the completion totals."""
        with self.tx() as c:
            if hidden:
                c.execute("INSERT OR IGNORE INTO set_hidden(set_id) VALUES (?)",
                          (set_id,))
            else:
                c.execute("DELETE FROM set_hidden WHERE set_id=?", (set_id,))

    # ------------------------------------------------- loose completion (exp.)
    def set_loose_completion(self, set_id: str, on: bool) -> None:
        """Turn 'any owned printing counts' on or off for one set."""
        with self.tx() as c:
            if on:
                c.execute("INSERT OR IGNORE INTO set_loose_completion(set_id) "
                          "VALUES (?)", (set_id,))
            else:
                c.execute("DELETE FROM set_loose_completion WHERE set_id=?",
                          (set_id,))

    def is_loose_completion(self, set_id: str) -> bool:
        return self._one("SELECT 1 AS x FROM set_loose_completion WHERE set_id=?",
                         (set_id,)) is not None

    def list_hidden_sets(self) -> list[dict]:
        """Hidden sets, with the logo, so Mantenimiento can list and un-hide them."""
        return self._all(
            """SELECT s.id, s.name, h.hidden_at,
                      COALESCE(NULLIF(os.logo_url, ''), me.logo) AS logo_url
                 FROM set_hidden h
                 JOIN collection_sets s ON s.id = h.set_id
                 LEFT JOIN official_sets os
                        ON os.id = json_extract(s.rules_json, '$.include_sets[0]')
                 LEFT JOIN set_episodes se ON se.official_set_id = os.id
                 LEFT JOIN market_episodes me ON me.episode_id = se.episode_id
                ORDER BY os.release_date, s.name""")

    def set_cards_with_state(self, set_id: str) -> list[dict]:
        """Every card in this set's source sets, tagged for the set view.

        The whole set is shown, not just the rule's slots. Each card carries:
          collecting — is it part of what you are trying to complete (a slot)?
          owned      — do you have it, in any variant?
        A rarity rule ("sin holos") flips `collecting` in bulk; the per-card
        toggle overrides it. `owned` is independent of both.
        """
        import json as _json

        cset = self.get_collection_set(set_id)
        if not cset:
            return []
        sources = (_json.loads(cset.get("rules_json") or "{}").get("include_sets") or [])
        if not sources:
            return []

        # Loose completion: a card counts as owned when any reprint of it is held
        # — a reprint being the same logical card (same name and illustrator, the
        # latter standing in for the shared artwork). This is what separates the
        # Base Set Magneton from the Fossil one, which share only a name. Strict:
        # only this exact card_id. Same rule the completion count uses, so the
        # grid and the progress bar agree.
        if self.is_loose_completion(set_id):
            owned_expr = ("COALESCE((SELECT SUM(i.quantity) FROM collection_items i "
                          "JOIN cards ci ON ci.id = i.card_id "
                          "WHERE ci.name_key = c.name_key "
                          "AND IFNULL(ci.artist,'') = IFNULL(c.artist,'')), 0)")
        else:
            owned_expr = ("COALESCE((SELECT SUM(i.quantity) FROM collection_items i "
                          "WHERE i.card_id = c.id), 0)")

        marks = ",".join("?" * len(sources))
        return self._all(
            f"""SELECT c.id, c.name, c.number, c.number_sort, c.rarity,
                       c.supertype, c.types_json,
                       c.image_small_url, c.image_local, c.official_set_id,
                       COALESCE(cr.rating, 0) AS rating,
                       EXISTS (SELECT 1 FROM set_slot_cards m
                                WHERE m.set_id = ? AND m.card_id = c.id) AS collecting,
                       {owned_expr} AS owned_qty
                  FROM cards c
                  LEFT JOIN card_ratings cr ON cr.card_id = c.id
                 WHERE c.official_set_id IN ({marks})
                 ORDER BY c.number_sort, c.number""",
            (set_id, *sources))

    def replace_rule_slots(self, set_id: str, slots: list[dict]) -> int:
        """Re-materialise rule-built slots. Manual slots and manual member edits survive
        — a catalog refresh must not wipe hand curation."""
        with self.tx() as c:
            manual_cards = {
                r["card_id"] for r in c.execute(
                    "SELECT ssc.card_id FROM set_slot_cards ssc "
                    "JOIN set_slots s ON s.id=ssc.slot_id "
                    "WHERE s.set_id=? AND s.source='manual'", (set_id,)
                ).fetchall()
            }
            c.execute("DELETE FROM set_slots WHERE set_id=? AND source='rule'", (set_id,))
            max_pos = c.execute(
                "SELECT COALESCE(MAX(position), -1) FROM set_slots WHERE set_id=?", (set_id,)
            ).fetchone()[0]
            written = 0
            for i, slot in enumerate(slots):
                members = [cid for cid in slot["cards"] if cid not in manual_cards]
                if not members:
                    continue
                cur = c.execute(
                    "INSERT INTO set_slots(set_id,position,label,display_card_id,source) "
                    "VALUES (?,?,?,?,'rule')",
                    (set_id, slot.get("position", i), slot.get("label"),
                     slot.get("display_card_id") or members[0]),
                )
                slot_id = cur.lastrowid
                c.executemany(
                    "INSERT OR IGNORE INTO set_slot_cards(slot_id,card_id,set_id) VALUES (?,?,?)",
                    [(slot_id, cid, set_id) for cid in members],
                )
                written += 1
            _ = max_pos
            return written

    def get_set_slots(self, set_id: str) -> list[dict]:
        """Slots with ownership state. A slot counts as owned if ANY member card is held —
        this is what makes reprints/variants collapse to one logical card."""
        return self._all(
            SLOT_HELD_CTE + """
               SELECT sl.id AS slot_id, sl.position, sl.source,
                      COALESCE(sl.label, c.name) AS label,
                      c.id AS card_id, c.name, c.number, c.number_sort, c.rarity,
                      c.image_small_url, c.image_local, c.official_set_id,
                      h.want AS target,
                      -- Three states, not two. Holding a single copy takes the
                      -- card out of the greyed-out treatment; reaching the target
                      -- is what earns the tick.
                      h.held > 0 AS owned,
                      h.held >= h.want AS complete,
                      h.held AS quantity,
                      (SELECT COUNT(*) FROM set_slot_cards m WHERE m.slot_id = sl.id) AS member_count
               FROM set_slots sl
               JOIN slot_held h ON h.slot_id = sl.id
               LEFT JOIN cards c ON c.id = sl.display_card_id
               WHERE sl.set_id = ?
               ORDER BY sl.position, c.number_sort""",
            (set_id,),
        )

    def set_progress(self, set_id: str | None = None) -> list[dict]:
        """Completion per personal set. COUNT(DISTINCT slot) on the owned side is what
        stops Charizard-holo + Charizard-non-holo counting twice.

        Listing all sets skips the hidden ones, so they leave both the Sets page
        and every completion total (dashboard, snapshots) at once. Asking for one
        set by id returns it either way — a hidden set is still viewable, e.g. to
        confirm before un-hiding.
        """
        if set_id:
            where = "WHERE s.id = ?"
            params: tuple = (set_id,)
        else:
            where = ("WHERE NOT EXISTS "
                     "(SELECT 1 FROM set_hidden h WHERE h.set_id = s.id)")
            params = ()
        # A slot counts once the copies held reach its target. With no target set
        # the target is 1, which is the same "do I have one" question as before.
        # The set's series and release date come from the catalogue set the rule
        # is built on (its first include_sets entry). They drive the Sets view:
        # grouped by series (Base / Gym / Neo / …), ordered oldest-first. Both
        # are catalogue facts, so a set files itself — no manual group to keep.
        return self._all(
            SLOT_HELD_CTE + f"""
                SELECT s.id, s.name, s.group_name, s.position,
                       json_extract(s.rules_json, '$.include_sets[0]') AS official_set_id,
                       os.series AS series, os.release_date AS release_date,
                       -- The set logo: the one stored at import, or the cached
                       -- episode logo when import stored none (tcggo omits it on
                       -- a few, but the catalogue sync has them all).
                       COALESCE(NULLIF(os.logo_url, ''), me.logo) AS logo_url,
                       COUNT(DISTINCT sl.slot_id) AS target,
                       COUNT(DISTINCT CASE WHEN sl.held > 0 THEN sl.slot_id END) AS owned,
                       COUNT(DISTINCT CASE WHEN sl.held >= sl.want THEN sl.slot_id END) AS complete,
                       -- Copy progress caps each slot at its target so a pile of
                       -- spares cannot push the set past 100%.
                       COALESCE(SUM(MIN(sl.held, sl.want)), 0) AS copies_held,
                       COALESCE(SUM(sl.want), 0) AS copies_target
                FROM collection_sets s
                LEFT JOIN official_sets os
                       ON os.id = json_extract(s.rules_json, '$.include_sets[0]')
                LEFT JOIN set_episodes se ON se.official_set_id = os.id
                LEFT JOIN market_episodes me ON me.episode_id = se.episode_id
                LEFT JOIN slot_held sl ON sl.set_id = s.id
                {where}
                GROUP BY s.id, s.name, s.group_name, s.position, s.rules_json, os.series,
                         os.release_date, os.logo_url, me.logo
                ORDER BY os.release_date, s.name""",
            params,
        )

    def missing_slots(self, set_id: str, sort: str = "number") -> list[dict]:
        order = {
            "number": "c.number_sort",
            "name": "COALESCE(sl.label, c.name)",
            "rarity": "c.rarity, c.number_sort",
            "still_needed": "still_needed DESC, c.number_sort",
        }.get(sort, "c.number_sort")
        # Short of the target counts as missing, and the shortfall is reported so
        # the wishlist can say how many are still needed rather than just "none".
        # What counts as held is the shared definition, so a set with "any version
        # counts" on does not list a card here that the Sets page calls complete.
        return self._all(
            SLOT_HELD_CTE + f"""
                SELECT sl.id AS slot_id, COALESCE(sl.label, c.name) AS label,
                       c.id AS card_id, c.number, c.rarity, c.image_small_url,
                       c.image_local,
                       h.want AS target,
                       h.held AS held,
                       h.want - h.held AS still_needed,
                       h.held = 0 AS missing_entirely,
                       NULLIF(t.note, '') AS note
                FROM set_slots sl
                JOIN slot_held h ON h.slot_id = sl.id
                LEFT JOIN cards c ON c.id = sl.display_card_id
                LEFT JOIN card_targets t ON t.card_id = sl.display_card_id
                WHERE sl.set_id = ?
                  AND h.held < h.want
                ORDER BY {order}""",
            (set_id,),
        )

    # ------------------------------------------------------------ collection
    def upsert_collection_item(self, item: dict, mode: str = "add") -> dict:
        """Insert or update. On the unique combination (card, variant, condition, language)
        `add` increments the quantity instead of creating a duplicate row — without this
        the physical count silently doubles."""
        payload = {
            "card_id": item["card_id"],
            "variant": item.get("variant", "normal"),
            "condition": item.get("condition") or DEFAULT_CONDITION,
            "language": item.get("language", "es"),
            "market_product_id": item.get("market_product_id"),
            "quantity": int(item.get("quantity", 1)),
            "printing_id": item.get("printing_id"),
            "notes": item.get("notes"),
            "first_edition": 1 if item.get("first_edition") else 0,
        }
        conflict = ("quantity = collection_items.quantity + excluded.quantity"
                    if mode == "add" else "quantity = excluded.quantity")
        with self.tx() as c:
            c.execute(
                f"""INSERT INTO collection_items
                      (card_id,variant,condition,language,quantity,printing_id,
                       market_product_id,notes,first_edition)
                    VALUES (:card_id,:variant,:condition,:language,:quantity,
                            :printing_id,:market_product_id,:notes,:first_edition)
                    ON CONFLICT(card_id,variant,condition,language) DO UPDATE SET
                      {conflict}, notes=COALESCE(excluded.notes, collection_items.notes),
                      printing_id=COALESCE(excluded.printing_id,
                                           collection_items.printing_id),
                      market_product_id=COALESCE(excluded.market_product_id,
                                                 collection_items.market_product_id),
                      updated_at=datetime('now')""",
                payload,
            )
            row = c.execute(
                "SELECT * FROM collection_items WHERE card_id=? AND variant=? "
                "AND condition=? AND language=?",
                (payload["card_id"], payload["variant"], payload["condition"], payload["language"]),
            ).fetchone()
        return dict(row)

    def update_collection_item(self, item_id: int, fields: dict) -> dict | None:
        allowed = {"variant", "condition", "language", "quantity",
                   "printing_id", "notes", "first_edition", "market_product_id"}
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets:
            return self.get_collection_item(item_id)
        clause = ", ".join(f"{k}=:{k}" for k in sets)
        sets["id"] = item_id
        with self.tx() as c:
            c.execute(
                f"UPDATE collection_items SET {clause}, updated_at=datetime('now') WHERE id=:id",
                sets,
            )
        return self.get_collection_item(item_id)

    def get_collection_item(self, item_id: int) -> dict | None:
        row = self._one(
            "SELECT i.id, i.card_id, i.variant, i.condition, i.language, i.quantity, i.printing_id, i.market_product_id, i.notes, i.first_edition, i.created_at, i.updated_at, c.name, c.number, c.rarity, c.official_set_id, "
            "c.image_small_url, c.image_local, c.external_ids_json, "
            "COALESCE(cr.rating, 0) AS rating "
            "FROM collection_items i JOIN cards c ON c.id=i.card_id "
            "LEFT JOIN card_ratings cr ON cr.card_id = i.card_id WHERE i.id=?",
            (item_id,),
        )
        if row:
            row["photos"] = self.get_photos(item_id)
        return row

    def delete_collection_item(self, item_id: int) -> list[str]:
        """Returns the filenames the caller must unlink — the repo does not touch disk."""
        photos = self.get_photos(item_id)
        with self.tx() as c:
            c.execute("DELETE FROM collection_items WHERE id=?", (item_id,))
        files = []
        for p in photos:
            files.append(p["filename"])
            if p.get("thumb_filename"):
                files.append(p["thumb_filename"])
        return files

    def items_by_card(self, card_id: str, *,
                      include_reprints: bool = False) -> list[dict]:
        """Owned copies of this card. When the card is collected by a loose set,
        this also returns the owned reprints — same name and illustrator, in
        other sets — so the modal shows what the loose set grid already counts
        (issue #47). Reprint rows are flagged `is_reprint` and sorted after the
        card's own copies.

        `include_reprints` drops the loose-set condition and returns them
        always. The Cartas grid shows one tile per logical card (#78), so the
        modal that tile opens has to list the same copies whichever member card
        represents it — otherwise the tile reads ×2 and the modal shows one.
        Strict stays the default everywhere else: opening a card you do not own
        from the Sets page must not list a reprint, which would read as owning
        the card you are looking at.
        """
        ref = self._one("SELECT name_key, artist FROM cards WHERE id = ?", (card_id,))
        name = ref["name_key"] if ref else None
        artist = ref["artist"] if ref else None
        loose = "1" if include_reprints else (
            "EXISTS (SELECT 1 FROM set_slot_cards ssc "
            "         JOIN set_loose_completion lc ON lc.set_id = ssc.set_id "
            "        WHERE ssc.card_id = ?)")
        gate_params = () if include_reprints else (card_id,)
        rows = self._all(
            "SELECT i.id, i.card_id, i.variant, i.condition, i.language, i.quantity, i.printing_id, i.market_product_id, i.notes, i.first_edition, i.created_at, i.updated_at, c.name, c.number, c.rarity, c.official_set_id, "
            "c.image_small_url, c.image_local, c.external_ids_json, "
            "os.name AS printing_name, COALESCE(cr.rating, 0) AS rating, "
            # The set code of the copy in hand, which is not the code of the
            # card the modal was opened on: a grouped tile lists reprints from
            # other sets, and "BS-18" beside "B2-22" is the only thing on the
            # row that tells them apart (#83). Falls back to the set id when
            # tcggo sent no code, which is still this copy's set and not a guess.
            "COALESCE(NULLIF(os.ptcgo_code, ''), UPPER(os.id)) AS set_code, "
            "(i.card_id <> ?) AS is_reprint "
            "FROM collection_items i JOIN cards c ON c.id = i.card_id "
            "JOIN official_sets os ON os.id = c.official_set_id "
            "LEFT JOIN card_ratings cr ON cr.card_id = i.card_id "
            "WHERE i.card_id = ? "
            f"   OR ({loose} "
            "       AND c.name_key = ? AND IFNULL(c.artist,'') = IFNULL(?,'')) "
            f"ORDER BY is_reprint, {self._CONDITION_RANK}, i.variant",
            (card_id, card_id, *gate_params, name, artist),
        )
        for r in rows:
            r["is_reprint"] = bool(r["is_reprint"])
            r["photos"] = self.get_photos(r["id"])
        return rows

    def list_collection(self, *, q: str = "", set_id: str = "", condition: str = "",
                        variant: str = "", language: str = "", rarity: str = "",
                        card_type: str = "", energy_type: str = "",
                        edition: str = "", min_quantity: int | None = None,
                        rating: int | None = None, rating_min: int | None = None,
                        rating_max: int | None = None,
                        sort: str = "set", page: int = 1, page_size: int = 60,
                        group: bool = True) -> tuple[list[dict], int]:
        """Owned rows, one per logical card by default (#78).

        `group=False` gives one row per stored copy instead. That is what
        accounting wants: a total or a per-set breakdown has to see every
        physical card and file each under the set it is actually from, and the
        collapsed view would drop the copies folded away and post the whole
        group's value to the representative's set. Grouping is a fact about the
        grid, not about the collection.
        """
        where, params = ["1=1"], []
        if q:
            where.append("(c.name LIKE ? OR c.number LIKE ? OR c.id LIKE ?)")
            params += [f"%{q}%", f"{q}%", f"%{q}%"]
        if set_id:
            # An owned card belongs to a set filter when it is a slot member, or
            # — when the set has loose completion on — when it is a reprint (same
            # name and illustrator) of one. Without the loose arm a Base Set 2
            # Snorlax held for the Jungle set drops out of a Jungle filter even
            # though the set counts it (issue #47).
            where.append(
                "EXISTS (SELECT 1 FROM set_slot_cards m JOIN cards mc ON mc.id=m.card_id "
                " WHERE m.set_id=? AND (mc.id = i.card_id "
                "   OR (EXISTS (SELECT 1 FROM set_loose_completion lc WHERE lc.set_id=?) "
                "       AND mc.name_key = c.name_key "
                "       AND IFNULL(mc.artist,'') = IFNULL(c.artist,''))))")
            params += [set_id, set_id]
        for col, val in (("condition", condition), ("variant", variant),
                         ("language", language)):
            if val:
                where.append(f"i.{col} = ?")
                params.append(val)
        if rarity:
            where.append("c.rarity = ?")
            params.append(rarity)
        # Two independent axes: the supertype (Pokémon / Trainer / Energy), which
        # tcggo carries, and the energy type / colour (Fire, Water, …), which it
        # does not — that one is filled from the card-meta CSV into types_json.
        if card_type:
            where.append("c.supertype = ?")
            params.append(card_type)
        if energy_type:
            where.append(self._ENERGY_TYPE_MATCH)
            params.append(energy_type)
        # Edition maps onto the physical variant. Unlimited is "neither of the
        # early-run markings" rather than a stored value, because that is what it
        # means: an ordinary copy from the open print run.
        if edition == "first_edition":
            where.append("i.variant = 'first_edition'")
        elif edition == "unlimited":
            where.append("i.variant NOT IN ('first_edition', 'shadowless')")
        # Total copies held of the card, not of this one row — "2 or more" is a
        # question about the card, and three copies split across a holo row and a
        # normal row is three copies. The card here is the logical one the grid
        # shows a tile for, so the filter and the ×N badge agree (#78).
        if min_quantity is not None:
            where.append(
                "(SELECT COALESCE(SUM(q.quantity), 0) FROM collection_items q "
                "   JOIN cards qc ON qc.id = q.card_id "
                "  WHERE qc.name_key = c.name_key "
                "    AND IFNULL(qc.artist,'') = IFNULL(c.artist,'')) >= ?")
            params.append(int(min_quantity))
        # COALESCE because an unranked card has no card_ratings row at all.
        if rating is not None:
            where.append("COALESCE(cr.rating, 0) = ?")
            params.append(int(rating))
        # Ranges drive the Top Tier / Favourites quick filters.
        if rating_min is not None:
            where.append("COALESCE(cr.rating, 0) >= ?")
            params.append(int(rating_min))
        if rating_max is not None:
            where.append("COALESCE(cr.rating, 0) <= ?")
            params.append(int(rating_max))
        w = " AND ".join(where)
        order = {
            "set": "os.release_date, c.number_sort",
            "rating": "COALESCE(cr.rating, 0) DESC, c.name",
            "name": "c.name",
            "number": "c.number_sort",
            "rarity": "c.rarity, c.number_sort",
            "recent": "i.created_at DESC",
            # The badge counts every copy in the tile, so the sort has to as
            # well, or "por cantidad" puts a ×1 above a ×3.
            "quantity": "g.group_quantity DESC",
        }.get(sort, "os.release_date, c.number_sort")

        # One tile per logical card, not one per stored row (#78). A Dragonair
        # held M/NM in Base and EX in Base Set 2 is two rows and one card:
        # showing both counted the card twice, split its value across two
        # prices, and gave one tile a modal listing both copies while the other
        # listed one. The whole group is collapsed onto its best-conditioned
        # row, which is also the copy whose photo represents it.
        key, rank = self._LOGICAL_CARD, self._CONDITION_RANK
        src = ("FROM collection_items i JOIN cards c ON c.id = i.card_id "
               "LEFT JOIN card_ratings cr ON cr.card_id = i.card_id")
        cols = """i.id, i.card_id, i.variant, i.condition, i.language, i.quantity, i.printing_id, i.market_product_id, i.notes, i.first_edition, i.created_at, i.updated_at, c.name, c.number, c.rarity, c.official_set_id,
                    c.image_small_url, c.image_local, c.external_ids_json,
                    c.supertype, c.types_json,
                    os.name AS set_name, os.name AS printing_name,
                    COALESCE(cr.rating, 0) AS rating"""
        if not group:
            # There is no group to count, so "por cantidad" is the row's own.
            if sort == "quantity":
                order = "i.quantity DESC"
            total = self._scalar(f"SELECT COUNT(*) {src} WHERE {w}", params) or 0
            rows = self._all(
                f"""SELECT {cols}
                    {src} JOIN official_sets os ON os.id = c.official_set_id
                    WHERE {w} ORDER BY {order} LIMIT ? OFFSET ?""",
                params + [page_size, (page - 1) * page_size],
            )
            by_item = self.photos_for_items([r["id"] for r in rows])
            for r in rows:
                r["photos"] = by_item.get(r["id"], [])
            return rows, total
        total = self._scalar(
            f"SELECT COUNT(*) FROM (SELECT 1 {src} WHERE {w} GROUP BY {key})",
            params,
        ) or 0
        rows = self._all(
            f"""WITH matched AS (
                    SELECT i.id AS item_id, {key} AS gkey, i.quantity AS qty,
                           {rank} AS crank
                    {src} WHERE {w})
                SELECT {cols}, g.gkey, g.group_quantity, g.group_rows
                FROM (SELECT gkey, SUM(qty) AS group_quantity,
                             COUNT(*) AS group_rows,
                             (SELECT m2.item_id FROM matched m2
                               WHERE m2.gkey = m.gkey
                               ORDER BY m2.crank, m2.item_id LIMIT 1) AS item_id
                        FROM matched m GROUP BY gkey) g
                JOIN collection_items i ON i.id = g.item_id
                JOIN cards c ON c.id = i.card_id
                JOIN official_sets os ON os.id = c.official_set_id
                LEFT JOIN card_ratings cr ON cr.card_id = i.card_id
                ORDER BY {order} LIMIT ? OFFSET ?""",
            params + [page_size, (page - 1) * page_size],
        )
        if not rows:
            return rows, total
        keys = [r["gkey"] for r in rows]
        members = self._all(
            f"""SELECT i.id, i.card_id, i.variant, i.condition, i.language,
                       i.quantity, i.market_product_id, i.first_edition,
                       c.official_set_id, {key} AS gkey
                {src}
                WHERE ({w}) AND {key} IN ({",".join("?" * len(keys))})
                ORDER BY {rank}, i.id""",
            params + keys,
        )
        self._attach_group(rows, members, "gkey")
        return rows, total

    def _attach_group(self, rows: list[dict], members: list[dict],
                      key: str) -> None:
        """Fold the rows a grid tile stands for onto the row that represents it.

        Each tile carries `group_items` (every copy behind it, best condition
        first, so the caller can sum their value), `group_card_ids`, and the
        photo to show: the nicest copy owned, even when that copy is a
        different printing. Photos come back in one query rather than one per
        row, which is what the page-at-a-time grid wants.
        """
        by_item = self.photos_for_items([m["id"] for m in members if m["id"]])
        grouped: dict = {}
        for m in members:
            m["photos"] = by_item.get(m["id"], [])
            grouped.setdefault(m[key], []).append(m)
        for r in rows:
            mates = grouped.get(r[key], [])
            r["group_items"] = mates
            r["group_card_ids"] = list(dict.fromkeys(m["card_id"] for m in mates))
            r["photos"] = by_item.get(r["id"], []) if r["id"] else []
            # A cover chosen by hand wins. Members are already in condition
            # order and each row's photos are primary-first, so with no cover
            # the first photo found is the best copy's best photo, and with
            # more than one cover (a slot wider than one reprint group) the
            # best copy's cover. Falling through to none is right: catalog art
            # beats a photo of a card you did not take.
            photos = [p for m in mates for p in m["photos"]]
            r["display_photo"] = next((p for p in photos if p["is_cover"]),
                                      next(iter(photos), None))

    def photos_for_items(self, item_ids: Sequence[int]) -> dict[int, list[dict]]:
        """Photos for many rows at once, primary first, keyed by item id."""
        ids = list(dict.fromkeys(item_ids))
        if not ids:
            return {}
        out: dict[int, list[dict]] = {}
        for p in self._all(
                f"""SELECT * FROM collection_photos
                     WHERE item_id IN ({",".join("?" * len(ids))})
                     ORDER BY item_id, is_primary DESC, position""", ids):
            out.setdefault(p["item_id"], []).append(p)
        return out

    def list_slots_with_ownership(
            self, *, q: str = "", set_id: str = "", condition: str = "",
            variant: str = "", language: str = "", rarity: str = "",
            card_type: str = "", energy_type: str = "", edition: str = "",
            min_quantity: int | None = None,
            rating: int | None = None, rating_min: int | None = None,
            rating_max: int | None = None, unique_reprints: bool = False,
            sort: str = "set", page: int = 1, page_size: int = 60
    ) -> tuple[list[dict], int]:
        """Every card in the personal sets, owned or not ("All" view mode).

        One row per slot, owned or not. The ownership join goes through a
        subquery rather than joining set_slot_cards directly: a slot can group
        several catalog cards, and a direct join would emit one duplicate
        placeholder per member card for the slots that are not owned at all.
        Owning a slot several times over — a Hitmonchan in EX and in GD — used
        to emit one row per copy and draw the same card twice (#78); the copies
        are folded onto the best-conditioned one and counted in the badge.

        `unique_reprints` shows a card once instead of once per printing (#76):
        of the slots that survived the filters, only the earliest printing of
        each card is kept. Earliest by release date, so Blastoise is the Base
        Set one rather than the Base Set 2 or Celebrations reprint. It is
        deliberately not "the one you own" — this view is the catalogue, and
        which printing you happen to hold is the other toggle's question.

        Filters that describe a physical copy — condition, variant, language,
        rating — can only match owned rows, so applying any of them drops
        placeholders. That is the intended behaviour for the Hall of Fame filter
        and is equally right for the others.
        """
        where, params = ["1=1"], []
        if set_id:
            where.append("sl.set_id = ?")
            params.append(set_id)
        if q:
            where.append("(c.name LIKE ? OR c.number LIKE ? OR c.id LIKE ?)")
            params += [f"%{q}%", f"{q}%", f"%{q}%"]
        if rarity:
            where.append("c.rarity = ?")
            params.append(rarity)
        for col, val in (("condition", condition), ("variant", variant),
                         ("language", language)):
            if val:
                where.append(f"i.{col} = ?")
                params.append(val)
        if card_type:
            where.append("c.supertype = ?")
            params.append(card_type)
        if energy_type:
            where.append(self._ENERGY_TYPE_MATCH)
            params.append(energy_type)
        # Edition describes a copy in hand, so it drops placeholders — unlike the
        # rank below, which belongs to the card.
        if edition == "first_edition":
            where.append("i.variant = 'first_edition'")
        elif edition == "unlimited":
            where.append("i.variant IS NOT NULL "
                         "AND i.variant NOT IN ('first_edition', 'shadowless')")
        # Counted over the slot, which is what a tile stands for here, so the
        # filter and the ×N badge agree (#78).
        if min_quantity is not None:
            where.append("(SELECT COALESCE(SUM(q.quantity), 0) FROM collection_items q "
                         " WHERE q.card_id IN (SELECT card_id FROM set_slot_cards "
                         "                      WHERE slot_id = sl.id)) >= ?")
            params.append(int(min_quantity))

        # No ownership condition. The rank is a judgement about the card, so a
        # card you have ranked but not yet acquired must still match.
        if rating is not None:
            where.append("COALESCE(cr.rating, 0) = ?")
            params.append(int(rating))
        if rating_min is not None:
            where.append("COALESCE(cr.rating, 0) >= ?")
            params.append(int(rating_min))
        if rating_max is not None:
            where.append("COALESCE(cr.rating, 0) <= ?")
            params.append(int(rating_max))
        w = " AND ".join(where)

        # Placeholders have no collection row, so anything ordering by an item
        # column must fall back to a card column or they sort unpredictably.
        order = {
            "set": "cs.position, c.number_sort",
            "name": "COALESCE(sl.label, c.name)",
            "number": "c.number_sort",
            "rarity": "c.rarity, c.number_sort",
            "rating": "COALESCE(cr.rating, -1) DESC, c.number_sort",
            "quantity": "COALESCE(g.group_quantity, 0) DESC, c.number_sort",
            "owned": "owned DESC, c.number_sort",
            "recent": "COALESCE(i.created_at, '') DESC, c.number_sort",
        }.get(sort, "cs.position, c.number_sort")

        base = f"""
            FROM set_slots sl
            JOIN collection_sets cs ON cs.id = sl.set_id
            LEFT JOIN cards c ON c.id = sl.display_card_id
            LEFT JOIN official_sets os ON os.id = c.official_set_id
            LEFT JOIN collection_items i
                   ON i.card_id IN (SELECT card_id FROM set_slot_cards
                                     WHERE slot_id = sl.id)
            -- Ranks belong to the card, so a slot has one whether or not a copy
            -- is in hand. Joining on i.card_id gave placeholders a NULL rank and
            -- made them invisible to the Hall of Fame filter — you could rank a
            -- card you were still hunting for and then never find it again.
            LEFT JOIN card_ratings cr ON cr.card_id = COALESCE(i.card_id, c.id)
            WHERE {w}"""

        rank = self._CONDITION_RANK
        # The card a slot stands for. A slot whose display card is missing gets
        # a key of its own rather than grouping with every other such slot.
        group_cols = ("""SELECT sl.id AS slot_id,
                                IFNULL(c.name, 'slot:' || sl.id) AS gname,
                                IFNULL(c.artist, '') AS gartist,
                                os.release_date AS rel, c.number_sort AS ns """
                      + base + " GROUP BY sl.id")
        if unique_reprints:
            total = self._scalar(
                f"""WITH slots AS ({group_cols})
                    SELECT COUNT(*) FROM (SELECT 1 FROM slots s
                                           GROUP BY s.gname, s.gartist)""",
                params) or 0
        else:
            total = self._scalar(f"SELECT COUNT(DISTINCT sl.id) {base}", params) or 0

        # Under the reprints toggle the card shown is the earliest printing,
        # which is often one you do not have while holding the reprint. Saying
        # "owned" there would claim a card you have not got; saying nothing at
        # all draws your Blastoise as missing. So the row carries the fact
        # separately and the tile says which it is (#76).
        #
        # A set with "any version counts" on asks the same question of every
        # tile, toggle or no toggle: the holo Muk fills the slot for the plain
        # one, so drawing that slot as plain missing contradicts the header
        # above it, which counts it (#82). `owned` stays false either way — the
        # copy in hand is a different printing, and claiming it here would put
        # its condition and its price on a card it does not belong to.
        held_elsewhere = (
            "EXISTS (SELECT 1 FROM collection_items ri "
            "          JOIN cards rc ON rc.id = ri.card_id "
            "         WHERE rc.name_key = c.name_key "
            "           AND IFNULL(rc.artist,'') = IFNULL(c.artist,''))")
        asks = ("1" if unique_reprints else
                "EXISTS (SELECT 1 FROM set_loose_completion lc "
                "         WHERE lc.set_id = sl.set_id)")
        reprint_owned = f"(({asks}) AND {held_elsewhere})"
        ctes = [f"""matched AS (
                    SELECT sl.id AS slot_id, i.id AS item_id, i.quantity AS qty,
                           CASE WHEN i.id IS NULL THEN 9 ELSE {rank} END AS crank
                    {base})"""]
        row_params, keep = list(params), ""
        if unique_reprints:
            # NULLs last: a set with no release date must not win "earliest" by
            # default — that is a guess dressed up as an answer.
            ctes.append(f"""slots AS ({group_cols})""")
            ctes.append("""picked AS (
                    SELECT (SELECT s2.slot_id FROM slots s2
                             WHERE s2.gname = s.gname AND s2.gartist = s.gartist
                             ORDER BY s2.rel IS NULL, s2.rel, s2.ns, s2.slot_id
                             LIMIT 1) AS slot_id
                      FROM slots s GROUP BY s.gname, s.gartist)""")
            row_params = list(params) + list(params)
            keep = " WHERE sl.id IN (SELECT slot_id FROM picked)"
        rows = self._all(
            f"""WITH {", ".join(ctes)}
                SELECT sl.id AS slot_id, COALESCE(sl.label, c.name) AS label,
                       cs.id AS personal_set_id, cs.name AS personal_set_name,
                       c.id AS card_id, c.name, c.number, c.number_sort, c.rarity,
                       c.official_set_id, c.image_small_url, c.image_local,
                       c.external_ids_json, c.supertype, c.types_json, os.name AS set_name,
                       i.id AS id, i.variant, i.condition, i.language,
                       i.quantity, i.notes,
                       COALESCE(cr.rating, 0) AS rating,
                       i.created_at, i.updated_at,
                       g.group_quantity, g.group_rows,
                       {reprint_owned} AS reprint_owned,
                       CASE WHEN i.id IS NULL THEN 0 ELSE 1 END AS owned
                FROM (SELECT slot_id, SUM(qty) AS group_quantity,
                             COUNT(item_id) AS group_rows,
                             (SELECT m2.item_id FROM matched m2
                               WHERE m2.slot_id = m.slot_id
                               ORDER BY m2.crank, m2.item_id LIMIT 1) AS item_id
                        FROM matched m GROUP BY slot_id) g
                JOIN set_slots sl ON sl.id = g.slot_id
                JOIN collection_sets cs ON cs.id = sl.set_id
                LEFT JOIN cards c ON c.id = sl.display_card_id
                LEFT JOIN official_sets os ON os.id = c.official_set_id
                LEFT JOIN collection_items i ON i.id = g.item_id
                LEFT JOIN card_ratings cr ON cr.card_id = COALESCE(i.card_id, c.id)
                {keep}
                ORDER BY {order} LIMIT ? OFFSET ?""",
            row_params + [page_size, (page - 1) * page_size],
        )
        for r in rows:
            r["owned"] = bool(r["owned"])
            r["reprint_owned"] = bool(r["reprint_owned"]) and not r["owned"]
            r["photos"] = []
        owned_rows = [r for r in rows if r["owned"]]
        if owned_rows:
            ids = [r["slot_id"] for r in owned_rows]
            members = self._all(
                f"""SELECT sl.id AS slot_id, i.id, i.card_id, i.variant,
                           i.condition, i.language, i.quantity,
                           i.market_product_id, i.first_edition
                    {base} AND i.id IS NOT NULL
                      AND sl.id IN ({",".join("?" * len(ids))})
                    ORDER BY {rank}, i.id""",
                params + ids,
            )
            self._attach_group(owned_rows, members, "slot_id")
        return rows, total

    def slots_ownership_totals(self, set_id: str = "") -> dict:
        """The "X / Y cartas conseguidas" line over the Cartas grid.

        It reads the same held definition the Sets page does, so the count and
        the tiles under it cannot disagree.
        """
        where = "WHERE h.set_id = ?" if set_id else ""
        params = (set_id,) if set_id else ()
        return self._one(
            SLOT_HELD_CTE + f"""
                SELECT COUNT(*) AS slots,
                       COUNT(CASE WHEN h.held > 0 THEN 1 END) AS owned_slots
                FROM slot_held h
                {where}""", params
        ) or {"slots": 0, "owned_slots": 0}

    def collection_totals(self, max_dex: int = POKEDEX_MAX) -> dict:
        """Unique logical cards vs physical copies: 67 cartas / 94 físicas.

        `unique_pokemon` is the species held out of the Pokédex up to `max_dex`,
        the same count the Pokédex view shows (#116).
        """
        return self._one(
            """
            SELECT
                COUNT(DISTINCT card_id)    AS unique_cards,
                COALESCE(SUM(quantity), 0) AS physical_cards,
                COUNT(*)                   AS item_rows,
                (SELECT COUNT(DISTINCT cd.dex)
                   FROM collection_items ci
                   JOIN card_dex cd ON cd.card_id = ci.card_id
                  WHERE cd.dex <= :max_dex) AS unique_pokemon,
                (SELECT COUNT(*) FROM species
                  WHERE dex <= :max_dex)    AS unique_pokemon_target
            FROM collection_items
            """, {"max_dex": max_dex}
        ) or {"unique_cards": 0, "physical_cards": 0, "item_rows": 0,
              "unique_pokemon": 0, "unique_pokemon_target": 0}

    # A rank is a judgement about the card, and every printing of it is the
    # same card — same artwork, same power level. Ranking the Base Set Blastoise
    # 3 and the Celebrations one 4 is two answers to one question (#76). This
    # matches every reprint: same name, same illustrator, the definition the
    # version picker and loose completion already use.
    _REPRINTS_OF = ("SELECT id FROM cards WHERE name_key = ? "
                    "AND IFNULL(artist,'') = IFNULL(?,'')")

    def set_card_rating(self, card_id: str, rating: int) -> None:
        """Rank the card — every printing of it, not the one in front of you.

        0 clears the rank rather than storing it: 0 means unranked, and a row
        saying so is indistinguishable from no row while making every average
        and count query carry a `rating > 0` guard.
        """
        ref = self._one("SELECT name_key, artist FROM cards WHERE id = ?", (card_id,))
        # A card the catalogue does not know has no findable reprints, so it
        # ranks alone rather than silently ranking nothing.
        where, args = (("name_key = ? AND IFNULL(artist,'') = IFNULL(?,'')",
                        (ref["name_key"], ref["artist"])) if ref
                       else ("id = ?", (card_id,)))
        with self.tx() as c:
            if int(rating) <= 0:
                c.execute("DELETE FROM card_ratings WHERE card_id IN "
                          f"(SELECT id FROM cards WHERE {where})", args)
            else:
                c.execute(
                    "INSERT INTO card_ratings(card_id, rating) "
                    f"SELECT id, ? FROM cards WHERE {where} "
                    "ON CONFLICT(card_id) DO UPDATE SET rating=excluded.rating, "
                    "updated_at=datetime('now')",
                    (int(rating), *args),
                )

    def unify_reprint_ratings(self, names: Sequence[str] | None = None) -> dict:
        """Give every printing of a card the one rank the card has (#76).

        Ranking used to write a single row, so the same card could hold two
        ranks across two sets, and a set imported after the card was ranked
        brought in a printing with none. Both are the same fault — the rank is
        a fact about the card, and it was stored per printing.

        The most recently set rank wins, because it is the last thing the user
        decided; the older one is a leftover from before they saw the other
        printing. Idempotent: rows already holding the winning value are not
        rewritten, so the timestamps that decide the winner stay put.

        `names` scopes the pass to the cards just imported, as name keys
        (`cards.name_key`). Without it the whole catalogue is checked, which is
        what `init_db` wants.
        """
        scope, args = "", []
        if names is not None:
            uniq = list(dict.fromkeys(names))
            if not uniq:
                return {"cards_ranked": 0, "groups": 0}
            scope = f" WHERE c.name_key IN ({','.join('?' * len(uniq))})"
            args = uniq
        groups = self._all(
            f"""SELECT c.name_key, c.artist
                  FROM cards c LEFT JOIN card_ratings r ON r.card_id = c.id
                  {scope}
                 GROUP BY c.name_key, IFNULL(c.artist,'')
                HAVING COUNT(r.card_id) > 0
                   AND (COUNT(r.card_id) <> COUNT(*)
                        OR COUNT(DISTINCT r.rating) > 1)""", args)
        if not groups:
            return {"cards_ranked": 0, "groups": 0}
        changed = 0
        with self.tx() as c:
            for g in groups:
                winner = c.execute(
                    "SELECT r.rating FROM card_ratings r JOIN cards k ON k.id = r.card_id "
                    "WHERE k.name_key = ? AND IFNULL(k.artist,'') = IFNULL(?,'') "
                    "ORDER BY r.updated_at DESC, r.card_id DESC LIMIT 1",
                    (g["name_key"], g["artist"])).fetchone()[0]
                changed += c.execute(
                    "INSERT INTO card_ratings(card_id, rating) "
                    f"SELECT id, ? FROM ({self._REPRINTS_OF}) AS k "
                    "  WHERE NOT EXISTS (SELECT 1 FROM card_ratings r "
                    "                     WHERE r.card_id = k.id AND r.rating = ?) "
                    "ON CONFLICT(card_id) DO UPDATE SET rating=excluded.rating, "
                    "updated_at=datetime('now')",
                    (winner, g["name_key"], g["artist"], winner)).rowcount
        log.info("unified the Hall of Fame rank across %d reprint group(s), "
                 "%d printing(s) changed", len(groups), changed)
        return {"cards_ranked": changed, "groups": len(groups)}

    def set_card_target(self, card_id: str, target: int | None = None,
                        note: str | None = None) -> None:
        """Set the copies wanted and/or the note. An argument left None keeps
        its current value.

        The default (target 1, no note) is stored as absence — a row saying so
        would just be noise to keep in sync.
        """
        current = self.get_card_target_row(card_id)
        new_target = int(target) if target is not None else current["target"]
        new_note = (note.strip() if note is not None else current["note"]) or None
        with self.tx() as c:
            if new_target <= 1 and not new_note:
                c.execute("DELETE FROM card_targets WHERE card_id = ?", (card_id,))
            else:
                c.execute(
                    "INSERT INTO card_targets(card_id, target, note) VALUES (?,?,?) "
                    "ON CONFLICT(card_id) DO UPDATE SET target=excluded.target, "
                    "note=excluded.note, updated_at=datetime('now')",
                    (card_id, max(1, new_target), new_note),
                )

    def get_card_target_row(self, card_id: str) -> dict:
        """`{"target": int, "note": str | None}`, defaults when there is no row."""
        row = self._one("SELECT target, note FROM card_targets WHERE card_id = ?", (card_id,))
        return {"target": row["target"] if row else 1,
                "note": (row["note"] or None) if row else None}

    def get_card_target(self, card_id: str) -> int:
        return self.get_card_target_row(card_id)["target"]

    def card_notes(self) -> dict[str, str]:
        """Every card that has a note, keyed by card id."""
        return {r["card_id"]: r["note"] for r in self._all(
            "SELECT card_id, note FROM card_targets WHERE note IS NOT NULL AND note <> ''")}

    def get_card_rating(self, card_id: str) -> int:
        return self._scalar(
            "SELECT rating FROM card_ratings WHERE card_id = ?", (card_id,)) or 0

    def rating_stats(self) -> dict:
        """Hall of Fame summary.

        The average deliberately excludes rating 0. Zero means "not ranked yet",
        not "ranked zero", so averaging it in would drag the number toward 0 and
        make it say more about how much ranking is left to do than about the
        collection.
        """
        # Counted over cards, not collection rows: two variants of one card are
        # one opinion, and counting them twice would skew the average toward
        # whatever the user happens to own duplicates of.
        row = self._one(
            """SELECT COUNT(*) AS rated,
                      COALESCE(AVG(r.rating), 0) AS average,
                      COALESCE(MAX(r.rating), 0) AS best
               FROM card_ratings r
               WHERE r.rating > 0
                 AND EXISTS (SELECT 1 FROM collection_items i WHERE i.card_id = r.card_id)"""
        ) or {}
        dist = {r["rating"]: r["n"] for r in self._all(
            """SELECT r.rating, COUNT(*) AS n FROM card_ratings r
               WHERE r.rating > 0
                 AND EXISTS (SELECT 1 FROM collection_items i WHERE i.card_id = r.card_id)
               GROUP BY r.rating""")}
        owned_cards = self._scalar(
            "SELECT COUNT(DISTINCT card_id) FROM collection_items") or 0
        return {
            "rated": row.get("rated", 0) or 0,
            "unrated": max(0, owned_cards - (row.get("rated", 0) or 0)),
            "average": round(row.get("average", 0) or 0, 2),
            "best": row.get("best", 0) or 0,
            "top_tier": self._scalar(
                """SELECT COUNT(*) FROM card_ratings r WHERE r.rating >= 7
                   AND EXISTS (SELECT 1 FROM collection_items i
                                WHERE i.card_id = r.card_id)""") or 0,
            "distribution": {str(k): v for k, v in sorted(dist.items())},
        }

    def owned_card_variants(self) -> list[dict]:
        """Distinct (card, variant) pairs actually held — the price job's work list.
        Spec §11/§30: one lookup per card/variant, never one per physical copy."""
        return self._all(
            """SELECT card_id, variant, MAX(market_product_id) AS market_product_id
                 FROM collection_items GROUP BY card_id, variant ORDER BY card_id"""
        )

    # ---------------------------------------------------------------- photos
    def add_photo(self, item_id: int, p: dict) -> dict:
        """Store a photo row; it is the primary only if the item has none yet.

        One INSERT decides both the flag and the position, so two uploads
        landing at once cannot both read "no primary yet" and both take it —
        which is how an item ended up with every photo primary (#93).
        """
        with self.tx() as c:
            cur = c.execute(
                """INSERT INTO collection_photos
                     (item_id,filename,thumb_filename,width,height,bytes,is_primary,position)
                   VALUES (?,?,?,?,?,?,
                     NOT EXISTS (SELECT 1 FROM collection_photos
                                 WHERE item_id = ? AND is_primary = 1),
                     (SELECT COALESCE(MAX(position), -1) + 1 FROM collection_photos
                      WHERE item_id = ?))""",
                (item_id, p["filename"], p.get("thumb_filename"), p.get("width"),
                 p.get("height"), p.get("bytes"), item_id, item_id),
            )
            row = c.execute("SELECT * FROM collection_photos WHERE id=?", (cur.lastrowid,)).fetchone()
        return dict(row)

    def get_photos(self, item_id: int) -> list[dict]:
        return self._all(
            "SELECT * FROM collection_photos WHERE item_id=? ORDER BY is_primary DESC, position",
            (item_id,),
        )

    def best_photos_for_cards(self, card_ids: Sequence[str]) -> dict[str, dict]:
        """Best photo to represent each card in a grid.

        A card owned in several conditions should show the nicest copy, not
        whichever row happens to sort first — seeing a Damaged scan when a Near
        Mint one exists misrepresents the collection. A cover chosen by hand
        comes first; otherwise ranked by condition, then by the primary flag
        within that condition.

        One query for the whole page rather than one per card.
        """
        if not card_ids:
            return {}
        ids = list(dict.fromkeys(card_ids))
        rows = self._all(
            f"""SELECT i.card_id, i.condition, p.*
                FROM collection_photos p
                JOIN collection_items i ON i.id = p.item_id
                WHERE i.card_id IN ({",".join("?" * len(ids))})
                ORDER BY i.card_id,
                         p.is_cover DESC,
                         -- Best condition first. These are the grade keys
                         -- from config.CONDITIONS; a key that is not listed
                         -- sorts last rather than failing, so a rename here
                         -- goes unnoticed unless a test catches it.
                         CASE i.condition WHEN 'M/NM' THEN 0 WHEN 'EX' THEN 1
                                          WHEN 'GD' THEN 2 WHEN 'PL' THEN 3
                                          ELSE 4 END,
                         p.is_primary DESC, p.position""",
            ids,
        )
        best: dict[str, dict] = {}
        for r in rows:
            best.setdefault(r["card_id"], r)      # ORDER BY put the winner first
        return best

    def get_photo(self, photo_id: int) -> dict | None:
        return self._one("SELECT * FROM collection_photos WHERE id=?", (photo_id,))

    def set_primary_photo(self, photo_id: int) -> None:
        with self.tx() as c:
            row = c.execute("SELECT item_id FROM collection_photos WHERE id=?",
                            (photo_id,)).fetchone()
            if not row:
                return
            c.execute("UPDATE collection_photos SET is_primary=0 WHERE item_id=?", (row["item_id"],))
            c.execute("UPDATE collection_photos SET is_primary=1 WHERE id=?", (photo_id,))

    def set_cover_photo(self, photo_id: int, on: bool = True) -> None:
        """Make one photo the cover of its card's reprint group, or clear it.

        The group is the same one the Cartas grid folds into a tile (same
        name and illustrator, _LOGICAL_CARD), so setting a cover on a Base
        Set 2 copy clears the one on the Base Set copy: one cover per tile,
        which the per-item unique index alone cannot promise. Clearing puts
        the tile back on the best-condition rule.
        """
        with self.tx() as c:
            row = c.execute("SELECT item_id FROM collection_photos WHERE id=?",
                            (photo_id,)).fetchone()
            if not row:
                return
            c.execute(
                f"""UPDATE collection_photos SET is_cover = 0
                    WHERE is_cover = 1 AND item_id IN (
                        SELECT i.id FROM collection_items i JOIN cards c ON c.id = i.card_id
                        WHERE {self._LOGICAL_CARD} = (
                            SELECT {self._LOGICAL_CARD}
                            FROM collection_photos p
                            JOIN collection_items i ON i.id = p.item_id
                            JOIN cards c ON c.id = i.card_id
                            WHERE p.id = ?))""",
                (photo_id,))
            if on:
                c.execute("UPDATE collection_photos SET is_cover = 1 WHERE id = ?", (photo_id,))

    def delete_photo(self, photo_id: int) -> list[str]:
        p = self.get_photo(photo_id)
        if not p:
            return []
        with self.tx() as c:
            c.execute("DELETE FROM collection_photos WHERE id=?", (photo_id,))
            # keep exactly one primary per item
            c.execute(
                "UPDATE collection_photos SET is_primary=1 WHERE id = ("
                "  SELECT id FROM collection_photos WHERE item_id=? ORDER BY position LIMIT 1)"
                " AND NOT EXISTS (SELECT 1 FROM collection_photos WHERE item_id=? AND is_primary=1)",
                (p["item_id"], p["item_id"]),
            )
        files = [p["filename"]]
        if p.get("thumb_filename"):
            files.append(p["thumb_filename"])
        return files

    # ---------------------------------------------------------------- prices
    def upsert_price(self, card_id: str, variant: str, source: str, currency: str,
                     price: float | None, low: float | None, trend: float | None,
                     avg30: float | None, raw: dict | None,
                     variant_key: str | None = None,
                     market_product_id: int | None = None) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO price_cache
                     (card_id,variant,source,currency,price,price_low,price_trend,
                      price_avg30,raw_json,variant_key,market_product_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(card_id,variant,source) DO UPDATE SET
                     currency=excluded.currency, price=excluded.price,
                     price_low=excluded.price_low, price_trend=excluded.price_trend,
                     price_avg30=excluded.price_avg30, raw_json=excluded.raw_json,
                     variant_key=excluded.variant_key,
                     market_product_id=excluded.market_product_id,
                     updated_at=datetime('now')""",
                (card_id, variant, source, currency, price, low, trend, avg30,
                 json.dumps(raw) if raw else None, variant_key, market_product_id),
            )

    def set_manual_price(self, card_id: str, variant: str, price: float | None,
                         currency: str = "EUR") -> None:
        """A price the user typed in. Stored as its own source so a refresh can
        never overwrite it, and so it can be removed to fall back to the feed."""
        with self.tx() as c:
            if price is None:
                c.execute("DELETE FROM price_cache WHERE card_id=? AND variant=? "
                          "AND source='manual'", (card_id, variant))
            else:
                c.execute(
                    """INSERT INTO price_cache
                         (card_id,variant,source,currency,price,variant_key)
                       VALUES (?,?, 'manual', ?, ?, 'manual')
                       ON CONFLICT(card_id,variant,source) DO UPDATE SET
                         price=excluded.price, currency=excluded.currency,
                         updated_at=datetime('now')""",
                    (card_id, variant, currency, float(price)),
                )

    def append_price_history(self, card_id: str, variant: str, source: str,
                             currency: str, price: float | None,
                             captured_on: str | None = None) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO price_history"
                "(card_id,variant,source,currency,price,captured_on) VALUES (?,?,?,?,?,?)",
                (card_id, variant, source, currency, price,
                 captured_on or date.today().isoformat()),
            )

    def get_official_set(self, set_id: str) -> dict | None:
        return self._one("SELECT * FROM official_sets WHERE id=?", (set_id,))

    # ------------------------------------------------------ price modifiers
    def get_modifiers(self) -> dict[str, dict[str, float]]:
        """The condition price multipliers, as {'condition': {grade: factor}}.

        Only condition is read: language and variant are priced per-product, so
        any stale rows of those kinds left in the table are ignored.
        """
        out: dict[str, dict[str, float]] = {}
        for r in self._all("SELECT key, multiplier FROM price_modifiers "
                           "WHERE kind = 'condition'"):
            out.setdefault("condition", {})[r["key"]] = r["multiplier"]
        return out

    def set_modifier(self, kind: str, key: str, multiplier: float) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO price_modifiers(kind, key, multiplier) VALUES (?,?,?) "
                "ON CONFLICT(kind, key) DO UPDATE SET multiplier=excluded.multiplier",
                (kind, key, float(multiplier)),
            )

    # ------------------------------------------------------- market episodes
    def remember_episodes(self, episodes: list[dict]) -> int:
        """Keep every set we are told about, so the list fills in as it is used."""
        rows = [{
            "episode_id": e.get("id"), "code": e.get("code"),
            "name": e.get("name") or "", "slug": e.get("slug"),
            "released_at": e.get("released_at"), "logo": e.get("logo"),
            "cards_total": e.get("cards_total"),
            # What the import would actually fetch. See schema.sql (#75).
            "products_total": (((e.get("prices") or {}).get("cardmarket") or {})
                               .get("total")),
        } for e in episodes if e.get("id") and e.get("name")]
        if not rows:
            return 0
        with self.tx() as c:
            # This column postdates the table, and init_db only adds new tables,
            # so a database from before it does not gain it on its own.
            cols = {r["name"] for r in c.execute("PRAGMA table_info(market_episodes)")}
            if "products_total" not in cols:
                c.execute("ALTER TABLE market_episodes ADD COLUMN products_total INTEGER")
            c.executemany(
                """INSERT INTO market_episodes(episode_id, code, name, slug,
                       released_at, logo, cards_total, products_total, seen_at)
                   VALUES(:episode_id,:code,:name,:slug,:released_at,:logo,
                          :cards_total,:products_total,datetime('now'))
                   ON CONFLICT(episode_id) DO UPDATE SET
                     code=excluded.code, name=excluded.name, slug=excluded.slug,
                     released_at=excluded.released_at, logo=excluded.logo,
                     cards_total=excluded.cards_total,
                     products_total=excluded.products_total""",
                rows)
        return len(rows)

    def search_known_episodes(self, q: str | None) -> list[dict]:
        """Sets we already know of, with whether they have been imported.

        The match is bidirectional on the name: an episode matches when its name
        contains the query OR the query contains its name. That second half is
        what makes "Base Set" find the set tcggo simply calls "Base" — the typed
        name is longer than the stored one, so a plain contains-search misses
        it. Code is matched the ordinary way.
        """
        # products_total may not exist on a database from before #75, and
        # SELECT e.* would then simply not carry it; asking for it explicitly
        # would be an error instead. So it is read through a guarded alias.
        has_total = any(
            r["name"] == "products_total"
            for r in self.connect().execute("PRAGMA table_info(market_episodes)"))
        total = "e.products_total" if has_total else "NULL"
        sql = f"""SELECT e.*, {total} AS products_total,
                        (SELECT COUNT(*) FROM market_products m
                          WHERE m.episode_id = e.episode_id) AS products
                   FROM market_episodes e"""
        params: tuple = ()
        if q:
            sql += (" WHERE e.name LIKE ? OR e.code LIKE ?"
                    "    OR ? LIKE '%' || e.name || '%'")
            params = (f"%{q}%", f"%{q}%", q)
        return self._all(sql + " ORDER BY e.released_at DESC", params)

    # -------------------------------------------------------- market products
    def upsert_market_products(self, rows: list[dict]) -> int:
        """Store a set's products. Re-importing refreshes prices in place."""
        if not rows:
            return 0
        with self.tx() as c:
            # A database created before these columns existed does not gain them
            # on init_db (that only adds new tables), so add them here — the same
            # self-heal link_products_to_cards uses for card_id.
            cols = {r["name"] for r in c.execute("PRAGMA table_info(market_products)")}
            for col in ("artist", "supertype"):
                if col not in cols:
                    c.execute(f"ALTER TABLE market_products ADD COLUMN {col} TEXT")
            c.executemany(
                """INSERT INTO market_products(cardmarket_id, episode_id, card_id, code,
                       number, name, version, rarity, currency, price, price_low,
                       price_avg30, price_avg7, available, image, market_url,
                       artist, supertype, updated_at)
                   VALUES(:cardmarket_id,:episode_id,:card_id,:code,:number,:name,
                          :version,:rarity,:currency,:price,:price_low,
                          :price_avg30,:price_avg7,:available,:image,
                          :market_url,:artist,:supertype,datetime('now'))
                   ON CONFLICT(episode_id, card_id, version) DO UPDATE SET
                     cardmarket_id=excluded.cardmarket_id,
                     code=excluded.code,
                     number=excluded.number, name=excluded.name,
                     rarity=excluded.rarity,
                     currency=excluded.currency, price=excluded.price,
                     price_low=excluded.price_low, price_avg30=excluded.price_avg30,
                     price_avg7=excluded.price_avg7, available=excluded.available,
                     image=excluded.image, market_url=excluded.market_url,
                     artist=excluded.artist, supertype=excluded.supertype,
                     updated_at=datetime('now')""",
                # version is half the key: a NULL there would make SQLite treat
                # every row as distinct and the uniqueness would stop holding,
                # which is the bug this table was rebuilt to fix.
                [{"artist": None, "supertype": None, **r,
                  "card_id": r.get("card_id") or "",
                  "version": (r.get("version") or "").strip()} for r in rows])
        return len(rows)

    def episodes_by_price_age(self, min_age_hours: float = 0) -> list[dict]:
        """Every imported set, the one with the oldest prices first.

        The order a price refresh works in, so a run the allowance cuts short
        has still renewed the sets that needed it most, and the next run picks
        up the rest.

        `min_age_hours` leaves out the sets whose newest price is younger than
        that: re-fetching them spends requests on numbers that have not moved.
        With 0 (the default) nothing is left out.
        """
        having, params = "", []
        if min_age_hours and min_age_hours > 0:
            having = "HAVING MAX(m.updated_at) < datetime('now', ?)"
            params.append(f"-{min_age_hours} hours")
        return self._all(
            f"""SELECT m.episode_id, e.name, MAX(m.updated_at) AS prices_at,
                       COUNT(*) AS products
                  FROM market_products m
                  LEFT JOIN market_episodes e ON e.episode_id = m.episode_id
                 GROUP BY m.episode_id
                 {having}
                 ORDER BY prices_at ASC, m.episode_id""",
            params)

    def latest_market_price_at(self) -> str | None:
        """When the newest price in the database was fetched (UTC).

        What "Última actualización" means: the date of the prices, not of the
        last click on a button that may have fetched nothing (#114).
        """
        row = self._one("SELECT MAX(updated_at) AS at FROM market_products")
        return row["at"] if row else None

    def link_products_to_cards(self, set_id: str, episode_code: str) -> int:
        """Give every product the id of the card it is a version of."""
        with self.tx() as c:
            cols = {r["name"] for r in c.execute("PRAGMA table_info(market_products)")}
            if "card_id" not in cols:
                c.execute("ALTER TABLE market_products ADD COLUMN card_id TEXT")
            cur = c.execute(
                """UPDATE market_products
                      SET card_id = ? || '-' || LOWER(number)
                    WHERE code LIKE ? || ' %'""",
                (episode_code.lower(), episode_code))
            return cur.rowcount

    def backfill_card_meta(self, product_meta: dict[int, dict]) -> dict:
        """Fill catalog metadata (artist, supertype) on already-imported data.

        Writes each field onto the market_product by its Cardmarket id, then
        carries it up to the card. Existing imports predate these columns, and
        re-importing to fill them would spend the metered allowance; this reads
        them out of the on-disk request cache instead. No network.
        """
        if not product_meta:
            return {"products": 0, "cards": 0}
        fields = ("artist", "supertype")
        with self.tx() as c:
            cols = {r["name"] for r in c.execute("PRAGMA table_info(market_products)")}
            for f in fields:
                if f not in cols:
                    c.execute(f"ALTER TABLE market_products ADD COLUMN {f} TEXT")
            for f in fields:
                pairs = [(m[f], pid) for pid, m in product_meta.items() if m.get(f)]
                if pairs:
                    c.executemany(
                        f"UPDATE market_products SET {f}=? WHERE cardmarket_id=?",
                        pairs)
            products = c.execute(
                "SELECT COUNT(*) FROM market_products "
                "WHERE artist IS NOT NULL AND artist <> ''").fetchone()[0]
            cards = 0
            # One card, several products; take any product that named the field.
            for f in fields:
                cards = c.execute(
                    f"""UPDATE cards SET {f} = (
                            SELECT mp.{f} FROM market_products mp
                             WHERE mp.card_id = cards.id AND mp.{f} IS NOT NULL
                             LIMIT 1)
                         WHERE ({f} IS NULL OR {f} = '')
                           AND EXISTS (SELECT 1 FROM market_products mp
                                        WHERE mp.card_id = cards.id
                                          AND mp.{f} IS NOT NULL)""").rowcount
        return {"products": products, "cards": cards}

    def existing_card_ids(self, ids) -> set:
        """Which of these card ids are in the catalog — so a fix file can report
        the rows that match nothing rather than silently doing nothing."""
        ids = [i for i in dict.fromkeys(ids) if i]
        if not ids:
            return set()
        marks = ",".join("?" * len(ids))
        return {r["id"] for r in self._all(
            f"SELECT id FROM cards WHERE id IN ({marks})", tuple(ids))}

    # The only card columns a CSV fix may write. A hard whitelist: the field name
    # is interpolated into SQL, so it must never come from the file.
    _FIXABLE_COLUMNS = ("artist", "supertype", "types_json")

    # A card matches an energy type when its types_json list contains it. A
    # dual-type card (modern) lists two, so this is a membership test, not `=`.
    _ENERGY_TYPE_MATCH = ("EXISTS (SELECT 1 FROM json_each(c.types_json) "
                          "WHERE json_each.value = ?)")

    # Grades best-first, as config.CONDITIONS orders them. A grade that is not
    # listed sorts last rather than failing, so a rename here goes unnoticed
    # unless a test catches it.
    _CONDITION_RANK = ("CASE i.condition WHEN 'M/NM' THEN 0 WHEN 'EX' THEN 1 "
                       "WHEN 'GD' THEN 2 WHEN 'PL' THEN 3 ELSE 4 END")

    # What makes two owned rows the same *card* for the Cartas grid: the same
    # printing, or a reprint of it — same name and illustrator, which is the
    # definition loose completion and the version picker already use (#47).
    # A separator no card name or illustrator contains, so the two fields
    # cannot run together and forge a match: ("Dark Dragonair", no illustrator)
    # and ("Dark", "Dragonair") stay two different cards.
    _LOGICAL_CARD = "c.name || CHAR(31) || IFNULL(c.artist, '')"

    def fill_card_fields(self, updates: dict[str, list],
                         overwrite: bool = False) -> dict[str, int]:
        """Write card columns from (value, card_id) pairs, per field.

        Default is fill-only: a value is written only where the column is blank
        (NULL, '' — or '[]' for a JSON list column), so it never touches data
        already there and is safe to re-run. With overwrite=True it replaces an existing value too — for
        deliberately correcting a wrong one. Either way the count is rows
        actually changed (a no-op equal value is not counted), so re-running or
        overwriting with the same value reports 0.
        """
        counts: dict[str, int] = {}
        with self.tx() as c:
            for field, pairs in updates.items():
                if field not in self._FIXABLE_COLUMNS:
                    raise ValueError(f"campo no permitido: {field}")
                if not pairs:
                    counts[field] = 0
                    continue
                if overwrite:
                    # Change only where the value actually differs.
                    cur = c.executemany(
                        f"UPDATE cards SET {field}=?, updated_at=datetime('now') "
                        f"WHERE id=? AND IFNULL({field},'') <> ?",
                        [(v, cid, v) for v, cid in pairs])
                else:
                    cur = c.executemany(
                        f"UPDATE cards SET {field}=?, updated_at=datetime('now') "
                        f"WHERE id=? AND ({field} IS NULL OR {field} IN ('', '[]'))",
                        pairs)
                # sqlite3 sums the per-statement counts into rowcount for
                # executemany, which SELECT changes() (last statement only) does not.
                counts[field] = cur.rowcount
        return counts

    def cards_meta_rows(self) -> list[dict]:
        """Every card's fixable metadata, for the CSV export.

        `set` is a SQL keyword, so the alias must be quoted — an unquoted
        `AS set` is a syntax error that 500s the export.
        """
        rows = self._all(
            'SELECT id AS card_id, name, official_set_id AS "set", supertype, artist, '
            "types_json FROM cards ORDER BY official_set_id, number_sort")
        for r in rows:
            r["types"] = json.loads(r.pop("types_json") or "[]")
        return rows

    # --------------------------------------------------------------- pokédex
    def seed_species(self, species: Iterable[dict]) -> int:
        """Add the species not stored yet. Existing rows are left alone."""
        with self.tx() as c:
            cur = c.executemany(
                "INSERT OR IGNORE INTO species(dex, name, generation) "
                "VALUES (:dex, :name, :generation)", list(species))
            return cur.rowcount

    def list_species(self, max_dex: int | None = None) -> list[dict]:
        if max_dex is None:
            return self._all("SELECT dex, name, generation FROM species ORDER BY dex")
        return self._all(
            "SELECT dex, name, generation FROM species WHERE dex <= ? ORDER BY dex",
            (max_dex,))

    def pokemon_cards(self, card_ids: Iterable[str] | None = None) -> list[dict]:
        """Id and name of the Pokémon cards: all of them, or those in `card_ids`."""
        if card_ids is None:
            return self._all(
                "SELECT id, name FROM cards WHERE supertype = 'Pokémon' ORDER BY id")
        ids = list(card_ids)
        rows: list[dict] = []
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            rows += self._all(
                f"SELECT id, name FROM cards WHERE supertype = 'Pokémon' "
                f"AND id IN ({','.join('?' * len(chunk))}) ORDER BY id", chunk)
        return rows

    def pokemon_cards_without_dex(self) -> list[dict]:
        return self._all(
            """SELECT c.id AS card_id, c.name FROM cards c
                WHERE c.supertype = 'Pokémon'
                  AND NOT EXISTS (SELECT 1 FROM card_dex d WHERE d.card_id = c.id)
                ORDER BY c.official_set_id, c.number_sort""")

    def manual_dex_card_ids(self) -> set[str]:
        return {r["card_id"] for r in self._all(
            "SELECT card_id FROM card_dex WHERE source = 'manual'")}

    def replace_auto_dex(self, card_ids: Iterable[str], matched: dict[str, int]) -> None:
        """Store the derived Pokémon of `card_ids`: `matched` is card id -> dex.

        A card in `card_ids` that is not in `matched` loses the number it was
        given before, so a renamed card does not keep a stale one. Numbers set
        by hand are never touched, whatever is passed.
        """
        ids = list(card_ids)
        with self.tx() as c:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                c.execute(
                    f"DELETE FROM card_dex WHERE source = 'auto' "
                    f"AND card_id IN ({','.join('?' * len(chunk))})", chunk)
            c.executemany(
                "INSERT INTO card_dex(card_id, dex, source) VALUES (?, ?, 'auto') "
                "ON CONFLICT(card_id) DO NOTHING", list(matched.items()))

    def set_manual_dex(self, card_id: str, dex: int) -> None:
        """Say by hand which Pokémon a card is of. Derivation leaves it alone."""
        with self.tx() as c:
            c.execute(
                "INSERT INTO card_dex(card_id, dex, source) VALUES (?, ?, 'manual') "
                "ON CONFLICT(card_id) DO UPDATE SET dex = excluded.dex, "
                "source = 'manual'", (card_id, dex))

    def dex_by_card(self, max_dex: int | None = None) -> dict[str, int]:
        """Card id -> Pokédex number, for every card that has one."""
        if max_dex is None:
            rows = self._all("SELECT card_id, dex FROM card_dex")
        else:
            rows = self._all(
                "SELECT card_id, dex FROM card_dex WHERE dex <= ?", (max_dex,))
        return {r["card_id"]: r["dex"] for r in rows}

    def market_products_for_card(self, card_id: str) -> list[dict]:
        return self._all(
            "SELECT * FROM market_products WHERE card_id=? ORDER BY version",
            (card_id,))

    def market_products_for_code(self, episode_id: int, code: str) -> list[dict]:
        """Every version of one card, from what was imported."""
        return self._all(
            """SELECT * FROM market_products
                WHERE episode_id=? AND code=? ORDER BY version""",
            (episode_id, code))

    def market_products_for_reprint(self, card_id: str) -> list[dict]:
        """Every product of this card's reprints, across every imported set.

        A reprint is the same logical card — same name and illustrator — so the
        version picker opened on the Fossil Magneton lists the Fossil and
        Legendary Collection ones (both Ken Sugimori) but not the Base Set
        Magneton, which only shares the name. Each row keeps its own card_id and
        set, so a pick records the printing it actually is.
        """
        ref = self._one("SELECT name_key, artist FROM cards WHERE id = ?", (card_id,))
        if not ref:
            return []
        return self._all(
            """SELECT mp.*, os.name AS set_name, os.release_date AS set_release,
                      c.official_set_id AS set_id
                 FROM market_products mp
                 JOIN cards c ON c.id = mp.card_id
                 JOIN official_sets os ON os.id = c.official_set_id
                WHERE c.name_key = ?
                  AND IFNULL(c.artist,'') = IFNULL(?,'')
                ORDER BY os.release_date, mp.code, mp.version""",
            (ref["name_key"], ref["artist"]))

    def market_products_for_name(self, name: str) -> list[dict]:
        """Every product of a card by name, across every set already imported.

        This is what makes reprints show up in the version picker: a Pikachu is
        a Pikachu whether it is Base Set, Jungle or Neo Genesis, and someone
        holding one wants to find their exact printing without caring which set
        window they opened. market_products only ever holds imported sets, so
        this costs no request — the reprint is already in the database. Each row
        carries its own card_id and set, so a pick records the printing it is,
        not the card the modal happened to be opened on.
        """
        from .tcggo_catalog import normalized_name
        return self._all(
            """SELECT mp.*, os.name AS set_name, os.release_date AS set_release,
                      c.official_set_id AS set_id
                 FROM market_products mp
                 JOIN cards c ON c.id = mp.card_id
                 JOIN official_sets os ON os.id = c.official_set_id
                WHERE c.name_key = ?
                ORDER BY os.release_date, mp.code, mp.version""",
            (normalized_name(name),))

    def get_market_product(self, product_id: int) -> dict | None:
        """One printing, by our own id (not Cardmarket's — see schema.sql)."""
        return self._one("SELECT * FROM market_products WHERE id=?",
                         (product_id,))

    def market_products_by_ids(self, ids: list[int]) -> dict:
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        rows = self._all(
            f"SELECT * FROM market_products WHERE id IN ({marks})",
            tuple(ids))
        return {r["id"]: r for r in rows}

    def rejoin_split_cards(self) -> dict:
        """Put back together cards an earlier import split by mistake (#108).

        resolve_collisions decides once, at import, which products under one
        code are the same card, and the answer is stored as the product's
        card_id. A better decision only reaches a set on its next import, which
        spends the metered allowance. The products it needs are already stored,
        though, so this re-runs the decision over them for free: every code
        whose products sit under more than one card_id is reset to the plain
        id and split again, and any product the new answer files elsewhere is
        moved there. A card left with no products goes the way any orphan does
        (drop_orphan_cards): dropped if it is pure catalogue, kept if the user
        put anything on it.

        Idempotent — once the stored ids agree with the rule nothing moves.
        """
        from .tcggo_catalog import resolve_collisions

        rows = self._all(
            """SELECT id, cardmarket_id, episode_id, card_id, code, name,
                      version, artist
                 FROM market_products
                WHERE (episode_id, code) IN (
                      SELECT episode_id, code FROM market_products
                       GROUP BY episode_id, code
                      HAVING COUNT(DISTINCT card_id) > 1)""")
        groups: dict[tuple, list[dict]] = {}
        for r in rows:
            groups.setdefault((r["episode_id"], r["code"]), []).append(r)

        moves: list[tuple[dict, str]] = []
        for group in groups.values():
            plain = min((r["card_id"] for r in group), key=len)
            # Only a group the splitter made — the plain id plus suffixes of it.
            if not all(r["card_id"] == plain or r["card_id"].startswith(plain + "-")
                       for r in group):
                continue
            fresh = [{**r, "card_id": plain} for r in group]
            resolve_collisions(fresh)
            moves += [(old, new["card_id"]) for old, new in zip(group, fresh)
                      if new["card_id"] != old["card_id"]]
                # Cartas vacías cuyo id es el de otra carta + sufijo: la mitad que quedó
        # sin productos. Se detectan por estado y no por lo que se movió ahora,
        # así una limpieza que falló una vez se reintenta en el próximo arranque.
        phantoms = self._all(
            """SELECT c.id AS old_id, b.id AS new_id, c.official_set_id AS set_id
                 FROM cards c
                 JOIN cards b ON b.official_set_id = c.official_set_id
                             AND b.name = c.name
                             AND substr(c.id, 1, length(b.id) + 1) = b.id || '-'
                WHERE NOT EXISTS (SELECT 1 FROM market_products mp
                                   WHERE mp.card_id = c.id)
                  AND EXISTS (SELECT 1 FROM market_products mp
                               WHERE mp.card_id = b.id)""")
        if not moves and not phantoms:
            return {"moved": 0, "dropped": []}

        vacated = {old["card_id"] for old, _ in moves}
        sets = {p["set_id"] for p in phantoms}
        with self.tx() as c:
            for old, new_id in moves:
                twin = c.execute(
                    "SELECT id FROM market_products "
                    "WHERE episode_id = ? AND card_id = ? AND version = ?",
                    (old["episode_id"], new_id, old["version"])).fetchone()
                if twin:
                    c.execute("UPDATE collection_items SET market_product_id = ? "
                              "WHERE market_product_id = ?", (twin["id"], old["id"]))
                    c.execute("DELETE FROM market_products WHERE id = ?", (old["id"],))
                else:
                    c.execute("UPDATE market_products SET card_id = ? WHERE id = ?",
                              (new_id, old["id"]))
            if vacated:
                marks = ",".join("?" * len(vacated))
                sets |= {r["official_set_id"] for r in c.execute(
                    f"SELECT DISTINCT official_set_id FROM cards WHERE id IN ({marks})",
                    tuple(vacated))}
            # Lo que el usuario puso sobre la mitad fantasma pasa a la carta que
            # queda. Si la sobreviviente ya tiene el suyo, ese gana.
            for p in phantoms:
                for table in ("card_targets", "card_ratings"):
                    c.execute(f"UPDATE OR IGNORE {table} SET card_id = ? WHERE card_id = ?",
                              (p["new_id"], p["old_id"]))
                    c.execute(f"DELETE FROM {table} WHERE card_id = ?", (p["old_id"],))
        dropped = [cid for s in sorted(sets) for cid in self.drop_orphan_cards(s)]
        log.warning("rejoined %d product(s) split onto the wrong card; dropped %d "
                    "empty card(s): %s (#108)", len(moves), len(dropped),
                    ", ".join(dropped[:8]))
        return {"moved": len(moves), "dropped": dropped, "sets": sorted(sets)}

    def drop_orphan_cards(self, set_id: str) -> list[str]:
        """Cards of a fully-imported set that no longer have a single printing.

        A set is imported whole, so after an import every real card in it has at
        least one printing. A card with none is a leftover from an earlier import
        that grouped the set differently — the four Base Set cards that #69 split
        on a misspelling, which stayed behind as empty rows and kept the set
        reading 106 when it has 102. Importing only ever inserts and updates, so
        nothing else ever removes them.

        Only rows that are purely catalogue are dropped. Anything the user put
        there keeps the card: a copy in the collection, a Hall of Fame rank, a
        target. Those last two would go with it silently — the FK cascades — and
        they are the user's intent, not catalogue data, so they are checked for
        rather than relied on. A card in the collection could not be deleted
        anyway (that FK restricts), but a failure here would abort the import,
        so it is excluded rather than attempted.
        """
        rows = self._all(
            """SELECT c.id FROM cards c
                WHERE c.official_set_id = ?
                  AND NOT EXISTS (SELECT 1 FROM market_products mp
                                   WHERE mp.card_id = c.id)
                  AND NOT EXISTS (SELECT 1 FROM collection_items i
                                   WHERE i.card_id = c.id)
                  AND NOT EXISTS (SELECT 1 FROM card_ratings r
                                   WHERE r.card_id = c.id)
                  AND NOT EXISTS (SELECT 1 FROM card_targets t
                                   WHERE t.card_id = c.id)""",
            (set_id,))
        ids = [r["id"] for r in rows]
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        with self.tx() as c:
            c.execute(f"DELETE FROM cards WHERE id IN ({marks})", tuple(ids))
        log.info("dropped %d card(s) of %s with no printings: %s",
                 len(ids), set_id, ", ".join(ids[:8]))
        return ids

    def prune_market_products(self, episode_id: int, keep: list[tuple[str, str]],
                              dry_run: bool = False) -> int:
        """Delete this episode's products that a fresh import did not send.

        An import upserts by (episode, card_id, version), so a product stored
        under an id the importer no longer derives — the "1-" rows a set with
        prefix-less codes produced (#97) — would otherwise survive every
        re-import and keep a phantom card alive next to the real one.

        A product an owned copy points at is kept whatever the import says: the
        copy's printing must not vanish under it. Returns how many were removed
        — or, with `dry_run`, how many would be, deleting nothing.
        """
        if not keep:
            return 0
        with self.tx() as c:
            c.execute("CREATE TEMP TABLE IF NOT EXISTS fresh_products(card_id TEXT, version TEXT)")
            c.execute("DELETE FROM fresh_products")
            c.executemany("INSERT INTO fresh_products VALUES (?, ?)", keep)
            cur = c.execute(
                f"""{"SELECT COUNT(*)" if dry_run else "DELETE"} FROM market_products
                   WHERE episode_id = ?
                     AND NOT EXISTS (SELECT 1 FROM fresh_products f
                                     WHERE f.card_id = market_products.card_id
                                       AND f.version = market_products.version)
                     AND NOT EXISTS (SELECT 1 FROM collection_items i
                                     WHERE i.market_product_id = market_products.id)""",
                (episode_id,))
            n = cur.fetchone()[0] if dry_run else cur.rowcount
            c.execute("DELETE FROM fresh_products")
        return n

    def relink_collection_products(self) -> dict:
        """Reattach owned rows to their printing after the #68 re-import.

        `collection_items.market_product_id` used to hold Cardmarket's product
        id, because that was the key. It is now our own printing id, so every
        row written before the change points at nothing and prices as unpriced.

        The old value is still Cardmarket's id, so it can be matched — but one
        Cardmarket id can now name several printings (that is the whole bug), so
        matching on it alone would pick a print run at random. The row already
        records which one it is: `variant`. So a candidate only wins if the
        variant its version implies is the variant the row was saved as, and an
        id that stays ambiguous is left alone rather than guessed at — a wrong
        printing is a wrong price, which is worse than none.
        """
        from .printing_variants import variant_from_product

        rows = self._all(
            """SELECT i.id, i.variant, i.market_product_id
                 FROM collection_items i
                WHERE i.market_product_id IS NOT NULL
                  AND NOT EXISTS (SELECT 1 FROM market_products mp
                                   WHERE mp.id = i.market_product_id)""")
        if not rows:
            return {"relinked": 0, "ambiguous": 0, "unmatched": 0}

        relinked = ambiguous = unmatched = 0
        pairs: list[tuple[int, int]] = []
        for row in rows:
            cands = self._all(
                "SELECT id, version, rarity FROM market_products WHERE cardmarket_id=?",
                (row["market_product_id"],))
            if not cands:
                unmatched += 1
                continue
            fits = [c for c in cands
                    if variant_from_product(c["version"], c["rarity"]) == row["variant"]]
            if len(fits) == 1:
                pairs.append((fits[0]["id"], row["id"]))
                relinked += 1
            elif len(cands) == 1 and not fits:
                # One printing carries that id and the variant disagrees: the
                # printing is still the right row, the variant was the guess.
                pairs.append((cands[0]["id"], row["id"]))
                relinked += 1
            else:
                ambiguous += 1
        if pairs:
            with self.tx() as c:
                c.executemany(
                    "UPDATE collection_items SET market_product_id=?, "
                    "updated_at=datetime('now') WHERE id=?", pairs)
        log.info("relinked %d owned row(s); %d ambiguous, %d unmatched",
                 relinked, ambiguous, unmatched)
        return {"relinked": relinked, "ambiguous": ambiguous, "unmatched": unmatched}

    def market_urls_for_cards(self, card_ids: Sequence[str]) -> dict[str, str]:
        """One representative Cardmarket URL per card, from the imported products.

        Every catalogue card in an imported set maps directly to Cardmarket
        products (tcggo <-> MKM), so a card-level link — the catalog grid, the
        card modal, a collection row that never pinned an exact version — comes
        from that direct match, not from a guess. A card with no product simply
        gets no link: that is an unimported/stale card, and a missing link beats
        a link to the dead redirector.
        """
        ids = [c for c in dict.fromkeys(card_ids) if c]
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        rows = self._all(
            f"""SELECT card_id, market_url FROM market_products
                 WHERE card_id IN ({marks})
                   AND market_url IS NOT NULL AND market_url <> ''
                 ORDER BY card_id, version""",
            tuple(ids))
        out: dict[str, str] = {}
        for r in rows:                    # first per card; ORDER BY makes it stable
            out.setdefault(r["card_id"], r["market_url"])
        return out

    def episode_is_imported(self, episode_id: int) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM market_products WHERE episode_id=?",
            (episode_id,))
        return int(row["n"]) if row else 0

    # -------------------------------------------------------------- episodes
    def get_set_episode(self, official_set_id: str) -> dict | None:
        return self._one("SELECT * FROM set_episodes WHERE official_set_id=?",
                         (official_set_id,))

    def set_set_episode(self, official_set_id: str, episode_id: int,
                        name: str | None = None, code: str | None = None) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO set_episodes(official_set_id, episode_id,
                       episode_name, episode_code, updated_at)
                   VALUES(?,?,?,?,datetime('now'))
                   ON CONFLICT(official_set_id) DO UPDATE SET
                     episode_id=excluded.episode_id,
                     episode_name=excluded.episode_name,
                     episode_code=excluded.episode_code,
                     updated_at=datetime('now')""",
                (official_set_id, episode_id, name, code))

    # ---------------------------------------------------------------- budget
    WINDOW_HOURS = 24

    def budget_used_in_window(self, provider: str) -> int:
        row = self._one(
            f"""SELECT COUNT(*) AS n FROM api_requests
                 WHERE provider=? AND sent_at > datetime('now', '-{self.WINDOW_HOURS} hours')""",
            (provider,))
        return int(row["n"]) if row else 0

    def budget_reserve_window(self, provider: str, n: int, limit: int) -> int | None:
        """Claim n requests against a rolling window, or return None.

        The prune runs first on purpose: it is a write, so the transaction takes
        SQLite's write lock before anything is counted. Counting first lets two
        threads both read the last free slot and both take it.
        """
        if n > limit:
            return None
        with self.tx() as c:
            c.execute(
                f"""DELETE FROM api_requests
                     WHERE provider=? AND sent_at <= datetime('now', '-{self.WINDOW_HOURS} hours')""",
                (provider,))
            used = c.execute(
                f"""SELECT COUNT(*) FROM api_requests
                     WHERE provider=? AND sent_at > datetime('now', '-{self.WINDOW_HOURS} hours')""",
                (provider,)).fetchone()[0]
            if used + n > limit:
                return None
            c.executemany(
                "INSERT INTO api_requests(provider, sent_at) VALUES(?, datetime('now'))",
                [(provider,)] * n)
            return used + n

    def minute_window_wait(self, provider: str, per_minute: int, n: int = 1) -> float:
        """Seconds to wait before `n` more requests fit under the per-minute cap.

        0.0 when they fit right now. Reads the same api_requests rows the daily
        budget writes, so no extra bookkeeping. The wait is always bounded by the
        60s window — a slot cannot take longer than that to age out."""
        if per_minute <= 0 or n <= 0:
            return 0.0
        rows = self._all(
            "SELECT sent_at FROM api_requests WHERE provider=? "
            "AND sent_at > datetime('now', '-60 seconds') ORDER BY sent_at",
            (provider,))
        if len(rows) + n <= per_minute:
            return 0.0
        # The (len+n-per_minute)-th oldest request must age past 60s to make room.
        idx = len(rows) + n - per_minute - 1
        if idx < 0 or idx >= len(rows):
            return 0.0
        age = self._scalar(
            "SELECT (julianday('now') - julianday(?)) * 86400.0", (rows[idx]["sent_at"],))
        return max(0.0, 60.0 - float(age or 0.0))

    def budget_used(self, provider: str, day: str) -> int:
        row = self._one("SELECT count FROM api_budget WHERE provider=? AND day=?",
                        (provider, day))
        return int(row["count"]) if row else 0

    def budget_reserve(self, provider: str, day: str, n: int,
                       limit: int) -> int | None:
        """Claim n requests for today, or return None if that would exceed limit.

        The read and the write share one transaction: two threads must not both
        see the same last slot as free and each spend it.
        """
        # Note the absence of a truthiness check on limit: `if limit and ...`
        # would read a limit of 0 as "no limit" and allow every request, which
        # is the exact opposite of what 0 means here.
        if n > limit:
            return None
        with self.tx() as c:
            # One statement decides and writes. Reading the count first and
            # then updating loses the race: two threads both see the last slot
            # free, both increment, and the day ends one request over the cap —
            # which is a charge, not a rounding error. The WHERE on DO UPDATE
            # makes the check part of the write, and the write takes SQLite's
            # lock before anyone else can read.
            cur = c.execute(
                """INSERT INTO api_budget(provider, day, count) VALUES(?,?,?)
                   ON CONFLICT(provider, day)
                   DO UPDATE SET count = api_budget.count + excluded.count
                    WHERE api_budget.count + excluded.count <= ?""",
                (provider, day, n, limit))
            if cur.rowcount == 0:
                return None
            row = c.execute(
                "SELECT count FROM api_budget WHERE provider=? AND day=?",
                (provider, day)).fetchone()
            return int(row["count"])

    def get_prices_for_card(self, card_id: str) -> list[dict]:
        return self._all("SELECT * FROM price_cache WHERE card_id=?", (card_id,))

    # ---------------------------------------------------------------- quotes
    def upsert_quote(self, card_id: str, variant: str, provider: str, market: str,
                     printing: str, currency: str, price, low=None, mid=None,
                     high=None, trend=None, avg30=None, product_id=None,
                     trusted: bool = True, distrust_reason: str | None = None) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO price_quotes(card_id, variant, provider, market,
                       printing, currency, price, price_low, price_mid, price_high,
                       price_trend, price_avg30, product_id, trusted,
                       distrust_reason, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))
                   ON CONFLICT(card_id, variant, provider, market, printing)
                   DO UPDATE SET currency=excluded.currency, price=excluded.price,
                       price_low=excluded.price_low, price_mid=excluded.price_mid,
                       price_high=excluded.price_high, price_trend=excluded.price_trend,
                       price_avg30=excluded.price_avg30, product_id=excluded.product_id,
                       trusted=excluded.trusted,
                       distrust_reason=excluded.distrust_reason,
                       updated_at=datetime('now')""",
                (card_id, variant, provider, market, printing or "", currency, price,
                 low, mid, high, trend, avg30, product_id,
                 1 if trusted else 0, distrust_reason),
            )

    def quotes_for_card(self, card_id: str, variant: str | None = None) -> list[dict]:
        """Every quote we hold, worst-trusted last so the UI can lead with the good ones."""
        sql = "SELECT * FROM price_quotes WHERE card_id=?"
        params: list = [card_id]
        if variant is not None:
            sql += " AND variant=?"
            params.append(variant)
        return self._all(sql + " ORDER BY trusted DESC, market, provider, printing",
                         tuple(params))

    def get_price(self, card_id: str, variant: str,
                  source: str | None = None) -> dict | None:
        """Price for this printing. A manual entry always wins over the feed."""
        if source:
            return self._one(
                "SELECT * FROM price_cache WHERE card_id=? AND variant=? AND source=?",
                (card_id, variant, source),
            )
        return self._one(
            "SELECT * FROM price_cache WHERE card_id=? AND variant=? "
            "ORDER BY CASE source WHEN 'manual' THEN 0 ELSE 1 END LIMIT 1",
            (card_id, variant),
        )

    def stale_priced_pairs(self, stale_days: int) -> list[dict]:
        """Owned (card, variant) pairs that need re-pricing.

        Age is not the only reason a price is stale. A row written before prices
        were resolved per print run has no `variant_key`, and it is wrong no
        matter how recently it was fetched — it holds one number for every
        printing of the card. Those rows must be refreshed on the next run or a
        collection entered before the change keeps its old prices forever, while
        newly added cards price correctly. That asymmetry is exactly what was
        reported.

        Manual prices are excluded: they are never refreshed.
        """
        return self._all(
            """SELECT DISTINCT i.card_id, i.variant FROM collection_items i
               LEFT JOIN price_cache p
                 ON p.card_id = i.card_id AND p.variant = i.variant
                AND p.source <> 'manual'
               WHERE NOT EXISTS (SELECT 1 FROM price_cache m
                                  WHERE m.card_id = i.card_id
                                    AND m.variant = i.variant
                                    AND m.source = 'manual')
                 AND (p.card_id IS NULL
                      OR p.variant_key IS NULL
                      OR julianday('now') - julianday(p.updated_at) > ?)
               ORDER BY i.card_id""",
            (stale_days,),
        )

    def count_legacy_prices(self) -> int:
        """Cached prices that predate per-print-run resolution."""
        return self._scalar(
            "SELECT COUNT(*) FROM price_cache "
            "WHERE variant_key IS NULL AND source <> 'manual'") or 0

    def price_history(self, card_id: str | None = None, set_id: str | None = None) -> list[dict]:
        if card_id:
            return self._all(
                "SELECT captured_on, SUM(price) AS price FROM price_history "
                "WHERE card_id=? GROUP BY captured_on ORDER BY captured_on", (card_id,)
            )
        if set_id:
            return self._all(
                """SELECT h.captured_on, SUM(h.price) AS price FROM price_history h
                   WHERE h.card_id IN (SELECT card_id FROM set_slot_cards WHERE set_id=?)
                   GROUP BY h.captured_on ORDER BY h.captured_on""", (set_id,)
            )
        return self._all(
            "SELECT captured_on, SUM(price) AS price FROM price_history "
            "GROUP BY captured_on ORDER BY captured_on"
        )

    # ------------------------------------------------------------- snapshots
    def write_snapshot(self, snap: dict) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO collection_snapshots
                     (captured_on,unique_cards,physical_cards,sets_total,sets_complete,
                      completion_pct,value_eur,breakdown_json)
                   VALUES (:captured_on,:unique_cards,:physical_cards,:sets_total,
                           :sets_complete,:completion_pct,:value_eur,:breakdown_json)
                   ON CONFLICT(captured_on) DO UPDATE SET
                     unique_cards=excluded.unique_cards, physical_cards=excluded.physical_cards,
                     sets_total=excluded.sets_total, sets_complete=excluded.sets_complete,
                     completion_pct=excluded.completion_pct, value_eur=excluded.value_eur,
                     breakdown_json=excluded.breakdown_json""",
                snap,
            )

    def list_snapshots(self, limit: int = 365) -> list[dict]:
        return self._all(
            "SELECT * FROM collection_snapshots ORDER BY captured_on DESC LIMIT ?", (limit,)
        )

    # ------------------------------------------------------------ dashboards
    def card_supertypes(self) -> list[str]:
        """Distinct supertypes in the catalog (Pokémon / Trainer / Energy).

        This is the "Tipo" filter. tcggo, the only source, carries the supertype
        and nothing finer — its `type` field is the product kind ("singles").
        """
        return [r["supertype"] for r in self._all(
            "SELECT DISTINCT supertype FROM cards "
            "WHERE supertype IS NOT NULL AND supertype <> '' ORDER BY supertype")]

    def card_energy_types(self) -> list[str]:
        """Distinct energy types / colours in the catalog (Fire, Water, …).

        This is the "Color" filter. tcggo never sends it, so types_json is only
        ever filled locally, by the card-meta CSV; an empty list here means the
        fix file has not been applied.
        """
        return [r["value"] for r in self._all(
            "SELECT DISTINCT json_each.value AS value "
            "FROM cards, json_each(cards.types_json) ORDER BY value")]

    def rarities(self) -> list[str]:
        return [r["rarity"] for r in self._all(
            "SELECT DISTINCT rarity FROM cards WHERE rarity IS NOT NULL ORDER BY rarity")]
