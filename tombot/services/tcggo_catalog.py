"""Build the catalog from tcggo alone.

The app used to take its card list from pokemontcg.io and its prices from
tcggo, joined on pokemontcg.io's id. That join was the problem: tcggo populates
`tcgid` on only some rows, so the join silently picked whichever row had one —
which is how a Base Set Charizard came back at 8.89 EUR.

With one source there is no join. A card is identified by where it sits in a
set, which is the one thing both halves of the data agree on:

    episode BS, number 4  ->  card "bs-4"

and the versions of it are the Cardmarket products carrying that code. The
import that fetches the catalog is the same import that fetches the prices, so
the card list costs nothing extra.
"""
from __future__ import annotations

import logging
import re
import unicodedata

log = logging.getLogger(__name__)


def card_id_for(episode_code: str, number) -> str:
    """A stable id from the set code and the card number.

    Not tcggo's row id: a card has several rows, one per version, and any of
    them could be the phantom. The position in the set is the identity.
    """
    code = re.sub(r"[^a-z0-9]+", "", (episode_code or "").lower())
    num = re.sub(r"[^a-z0-9]+", "-", str(number or "").lower()).strip("-")
    return f"{code}-{num}"


def split_code(card_code_number: str) -> tuple[str, str]:
    """"BS 4" -> ("BS", "4"). The number keeps letters: "SK H7" -> ("SK", "H7").

    A code with no space is a bare number, not a prefix: Southern Islands
    files its cards as "1", "14"… with no set code at all (#97).
    """
    parts = (card_code_number or "").strip().rsplit(" ", 1)
    return (parts[0], parts[1]) if len(parts) == 2 else ("", parts[0])


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def normalized_name(text: str) -> str:
    """A card name reduced to what two spellings of it agree on.

    tcggo does not spell a card the same way on every print run. The Base Set
    unlimited product says "Pokemon Center" where the shadowless one says
    "Pokémon Center", and "Nidoran M" where the other says "Nidoran ♂". Compared
    literally those read as two different cards; compared through here they do
    not. Gender signs first, because they carry no accent to strip.
    """
    s = (text or "").replace("♂", "m").replace("♀", "f")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def artist_key(artist: str | None) -> str:
    """The illustrator a credit is about, for telling two products apart.

    tcggo credits one card differently from one print run to the next. Every
    Neo-era card drawn with a CGI studio reads "Shin-ichi Yoshikawa, CR CG
    gangs" on its 1st Edition product and plain "Shin-ichi Yoshikawa" on the
    Unlimited one, and compared whole those are two artists — which split
    Dark Crobat (NDE 2) and 24 other Neo cards in two, one card per print run
    (#108). So only the lead illustrator counts: the part before the first
    "," or "&". The quote marks around a nickname go too, because tcggo sends
    "Big Mama" Tagawa with a different number of them on every product.
    """
    s = (artist or "").replace('"', "")
    s = re.split(r"[,&]", s, maxsplit=1)[0]
    return " ".join(s.split()).lower()


def _id_order(row: dict) -> tuple:
    """Sort key over Cardmarket ids where a missing one sorts last."""
    pid = row.get("cardmarket_id")
    return (pid is None, pid or 0, row.get("name") or "")


def resolve_collisions(rows: list[dict]) -> list[dict]:
    """Give genuinely different cards distinct card_ids, in place.

    card_id is `{setcode}-{number}`, which assumes code+number identifies a card
    within an episode. Some episodes break that: the tcggo "Celebrations" episode
    bundles the Classic Collection under the same CEL code, so its Blastoise
    ("CEL 2") lands on the same id as the base Reshiram ("CEL 2"), and five cards
    share "CEL 15".

    **The illustrator is what tells the two cases apart** (#69). Splitting on the
    name instead said that Base Set had 106 cards: tcggo spells four of them
    differently on the shadowless products than on the unlimited ones — "Nidoran
    ♂"/"Nidoran M", "Pokemon Center"/"Pokémon Center", "Pokémon Flute"/"Pokemon
    Flute", "Imposter Professor Oak"/"Impostor Professor Oak" — and each spelling
    became its own card. A reprint reuses the artwork, so two products of one
    card share an illustrator (all four pairs are Ken Sugimori or Keiji
    Kinebuchi) while two different cards under one code do not (every one of the
    twelve Celebrations collisions has a different artist). Note the last pair:
    "Imposter" vs "Impostor" is a real letter apart, so no amount of normalising
    the name would have merged it. The artist would.

    The artist is only used when every product in the group has one; a group
    where any of them is blank falls back to comparing normalised names, which
    is the weaker signal but still better than the raw string.

    When a split does happen the lowest Cardmarket product id keeps the plain id
    — the base card, added to Cardmarket first — and the others take
    `{id}-{name-slug}`, so every logical card ends up with its own id and its own
    products.
    """
    from collections import defaultdict
    by_id: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_id[r["card_id"]].append(r)

    for cid, group in by_id.items():
        artists = [artist_key(r.get("artist")) for r in group]
        buckets: dict[str, list[dict]] = defaultdict(list)
        if all(artists):
            for r, artist in zip(group, artists):
                buckets[artist].append(r)
        else:
            # No illustrator on at least one product: fall back to the name,
            # compared through normalized_name so an accent is not a new card.
            for r in group:
                buckets[normalized_name(r.get("name"))].append(r)
        if len(buckets) <= 1:
            continue                                   # one card, its printings
        # The bucket whose cheapest Cardmarket id is lowest keeps the plain id —
        # the base card, listed on Cardmarket first. A printing can have no id at
        # all (#68), so those sort last rather than blowing up, and the name is
        # the tie-break so the outcome does not depend on row order.
        ordered = sorted(buckets.values(), key=lambda sub: min(_id_order(x) for x in sub))
        used = {cid}
        for sub in ordered[1:]:
            name = min(sub, key=_id_order).get("name") or ""
            base = f"{cid}-{_slug(name)}" if _slug(name) else cid
            # Two different illustrators can still print under one name; the
            # suffix has to stay unique or the split would undo itself.
            new_id, n = base, 2
            while new_id in used:
                new_id, n = f"{base}-{n}", n + 1
            used.add(new_id)
            for r in sub:
                r["card_id"] = new_id
    return rows


def number_sort(number: str) -> float:
    """Numeric where it can be, so #10 does not sort before #2."""
    m = re.match(r"^(\d+)", str(number or ""))
    return float(m.group(1)) if m else 9e6


# Rarity decides which cards a rule-based set contains, and the source spells
# it three ways: "Rare Holo", "Holo Rare" and "rare". Jungle has sixteen holos
# and the source calls thirteen of them one thing and three another, so a rule
# excluding "Rare Holo" would drop thirteen and keep three — a set of 51 where
# it should be 48, with nothing to show anything went wrong.
RARITY_CANON = {
    "rare holo": "Rare Holo",
    "holo rare": "Rare Holo",
    "rare": "Rare",
    "common": "Common",
    "uncommon": "Uncommon",
    "rare holo ex": "Rare Holo EX",
    "classic collection": "Classic Collection",
    # Same rarity, other way round and shouted — it arrived with a later set and
    # lit up the health check as "Rare Secret / SECRET RARE" (#75). "Rare Secret"
    # is the spelling the rest of the app uses (printing_variants.HOLO_RARITIES).
    "secret rare": "Rare Secret",
    "rare secret": "Rare Secret",
}


def canonical_rarity(value: str | None) -> str | None:
    if not value:
        return None
    return RARITY_CANON.get(value.strip().lower(), value.strip())


def _print_run_rank(version: str | None) -> int:
    """Print runs in the order their records are trusted: first run first."""
    v = (version or "").lower()
    if "1st edition" in v or "first edition" in v:
        return 0
    if "shadowless" in v:
        return 1
    if "unlimited" in v:
        return 2
    if not v.strip():
        return 3                      # a set with one run has no version at all
    return 4                          # reverse holo and the like


def card_rarity(products: list[dict]) -> str | None:
    """One rarity for a card from the products of its print runs.

    tcggo files each print run as its own product, and the runs disagree on
    rarity more than they should: Team Rocket's TR 15 is "Rare Holo" as 1st
    Edition and "SECRET RARE" as Unlimited, Dark Muk (TR 41) "Uncommon" and
    "rare". Letting the run with the most sellers supply it — what the image
    is chosen by — made the rarity depend on that day's market (#105). The
    first print run's record wins instead: 1st Edition, then Shadowless, then
    Unlimited, then an unversioned single run. Among runs of one rank, one with
    a rarity beats one without, and a real offer behind it breaks the tie.
    """
    ranked = sorted(
        products,
        key=lambda r: (_print_run_rank(r.get("version")),
                       not canonical_rarity(r.get("rarity")),
                       r.get("price_low") is None,
                       -(r.get("available") or 0)))
    for r in ranked:
        rarity = canonical_rarity(r.get("rarity"))
        if rarity:
            return rarity
    return None


def rederive_stored_rarities(repo) -> dict:
    """Re-decide every card's rarity from the products already imported.

    The print-run rule in `card_rarity` only helps the next import on its own,
    and a reimport costs metered requests. The products are already here, so
    the same decision can be taken again from them for free. Only a card whose
    stored rarity differs from the one its runs give is written.
    """
    by_card: dict[str, list[dict]] = {}
    for p in repo._all("SELECT card_id, version, rarity, price_low, available "
                       "FROM market_products WHERE card_id IS NOT NULL"):
        by_card.setdefault(p["card_id"], []).append(p)
    if not by_card:
        return {"cards": 0}
    stored = {r["id"]: r["rarity"]
              for r in repo._all("SELECT id, rarity FROM cards")}
    changes = [(card_rarity(group), cid) for cid, group in by_card.items()
               if cid in stored and card_rarity(group)
               and card_rarity(group) != stored[cid]]
    if changes:
        with repo.tx() as c:
            c.executemany("UPDATE cards SET rarity=? WHERE id=?", changes)
        log.info("re-derived the rarity of %d card(s) from their print runs: %s",
                 len(changes), ", ".join(f"{cid} -> {r}" for r, cid in changes[:10]))
    return {"cards": len(changes),
            "detail": [f"{cid} → {r}" for r, cid in changes]}


def canonicalise_stored_rarities(repo) -> dict:
    """Rewrite rarities already in the database to their canonical spelling.

    A new entry in RARITY_CANON only helps the next import, and there is no
    reason to make someone re-import sixteen sets to clear a red line on the
    maintenance page. This walks what is stored and fixes the ones that now map
    to something different — nothing else is touched.
    """
    changes: list[tuple[str, str]] = []
    for row in repo._all("SELECT DISTINCT rarity FROM cards "
                         "WHERE rarity IS NOT NULL AND rarity <> ''"):
        canon = canonical_rarity(row["rarity"])
        if canon and canon != row["rarity"]:
            changes.append((canon, row["rarity"]))
    if not changes:
        return {"spellings": 0, "cards": 0}
    cards = 0
    with repo.tx() as c:
        for canon, old in changes:
            cards += c.execute("UPDATE cards SET rarity=? WHERE rarity=?",
                               (canon, old)).rowcount
    log.info("canonicalised %d rarity spelling(s) over %d card(s): %s",
             len(changes), cards, ", ".join(f"{o} -> {n}" for n, o in changes))
    return {"spellings": len(changes), "cards": cards,
            "detail": [f"{o} → {n}" for n, o in changes]}


def _text(value) -> str:
    """A display string, whatever shape the field arrives in."""
    if value is None:
        return ""
    if isinstance(value, dict):
        return str(value.get("name") or value.get("slug") or "")
    return str(value)


class TcggoCatalog:
    """Turns imported market products into sets and cards."""

    def __init__(self, repo):
        self.repo = repo

    def build_set(self, episode: dict) -> dict:
        """One episode's products into an official set and its cards."""
        episode_id = episode["id"]
        code = episode.get("code") or str(episode_id)
        products = self.repo._all(
            "SELECT * FROM market_products WHERE episode_id=? ORDER BY code",
            (episode_id,))
        if not products:
            return {"set_id": None, "cards": 0, "why": "nothing imported"}

        set_id = code.lower()
        self.repo.upsert_official_set({
            "id": set_id,
            "name": episode.get("name") or code,
            # `series` arrives as an object on some episodes and a string on
            # others, and sqlite will not bind a dict. It is stored as-is; the
            # Sets view groups by an era derived from release_date instead (see
            # services/tcg_series.py), because tcggo's series is too sparse.
            "series": _text(episode.get("series")),
            "printed_total": episode.get("cards_printed_total"),
            "total": episode.get("cards_total"),
            "release_date": (episode.get("released_at") or "").replace("-", "/"),
            "ptcgo_code": code,
            "logo_url": _text(episode.get("logo")) or None,
            "symbol_url": None,
        })

        # One card per card_id; its versions are the products sharing it. Grouping
        # by card_id (not code) is what keeps two different cards that upstream
        # gave the same code+number — Celebrations base vs Classic Collection —
        # apart: resolve_collisions has already given them distinct ids.
        by_card: dict[str, list[dict]] = {}
        for p in products:
            by_card.setdefault(p["card_id"], []).append(p)

        cards = []
        for card_id, group in by_card.items():
            _, number = split_code(group[0]["code"])
            # Every printing of a card shows the same picture, so any of them
            # can supply the display data — but a print run with nothing for
            # sale tends to carry the emptier record, so prefer one with a real
            # offer behind it. Rarity is the exception: the runs disagree on it,
            # so it is decided by `card_rarity`, not by who has stock today.
            best = max(group, key=lambda r: (r["price_low"] is not None,
                                             r["available"] or 0))
            cards.append({
                "id": card_id,
                "official_set_id": set_id,
                "name": best["name"],
                "number": number,
                "number_sort": number_sort(number),
                "rarity": card_rarity(group),
                "image_small_url": best["image"],
                "image_large_url": best["image"],
                # The illustrator, used as the reprint-group key: a reprint reuses
                # the artwork, so same name + same artist is the same logical card.
                "artist": best.get("artist"),
                # Pokémon / Trainer / Energy — the only card-type tcggo gives us
                # (its `type` field is the product kind, "singles"), and what the
                # Cartas "Tipo" filter runs on.
                "supertype": best.get("supertype"),
            })
        self.repo.upsert_cards(cards)
        # The set is now in whole, so anything left in it without a printing is
        # from an earlier import that grouped it differently — it would otherwise
        # sit there forever inflating the count (#69).
        dropped = self.repo.drop_orphan_cards(set_id)
        # Which Pokémon each card is of, from its name — so a set just imported
        # shows up in the Pokédex with nothing else to run (#116).
        from .pokedex import derive_dex
        dex = derive_dex(self.repo, [c["id"] for c in cards])

        # Products already carry their card_id from the import, so pricing is a
        # join on our own key rather than a guess.
        return {"set_id": set_id, "cards": len(cards), "products": len(products),
                "dropped": dropped, "dex_unmatched": dex["unmatched"]}
