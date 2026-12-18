"""Checks for the failure this app keeps having.

Five bugs so far came from the same shape, none of them raised, and none of
them failed a test:

  * a condition grade was renamed and the multiplier lookup fell back to 1.00,
    valuing played cards as mint
  * the source spells one rarity three ways, so a rule excluding "Rare Holo"
    kept three holos and built a 51-card set called 48
  * a card number arrives as "BS 4" on some rows and 4 on others, so one card
    became two
  * print runs were inferred from a hardcoded list of catalogue set ids, so a
    set that plainly had a 1st Edition was reported as never having had one
  * the same list decided the era, so every Base Set common was offered as a
    reverse holo — a variant that did not exist until 2002

The common thread is a lookup that misses and returns something plausible. A
missing multiplier is 1.00. An unlisted grade sorts last. An unknown set id is
"modern". Each answer is reasonable in isolation and wrong in fact, and nothing
anywhere says so.

These checks look for the mismatch itself rather than its consequences, so the
next rename is a warning on a page instead of a wrong price nobody questions.
"""
from __future__ import annotations

import logging

log = logging.getLogger(__name__)

# Reverse holos begin with Legendary Collection; anything earlier cannot have
# one, and a set with no release date cannot be judged either way.
REVERSE_HOLO_FROM = "2002/05/24"


def _finding(level: str, check: str, message: str, detail=None) -> dict:
    return {"level": level, "check": check, "message": message,
            "detail": detail or []}


def check_conditions(repo, conditions) -> list[dict]:
    """Every stored grade must be one the app still offers, and must have a
    price multiplier — a grade with neither is valued as mint in silence."""
    out = []
    rows = repo._all(
        "SELECT DISTINCT condition FROM collection_items WHERE condition IS NOT NULL")
    unknown = sorted({r["condition"] for r in rows} - set(conditions))
    if unknown:
        out.append(_finding(
            "error", "conditions",
            f"{len(unknown)} condición(es) de tus cartas ya no existen. "
            f"No tienen multiplicador, así que esas cartas se valúan como mint.",
            unknown))

    rows = repo._all("SELECT key FROM price_modifiers WHERE kind='condition'")
    stale = sorted({r["key"] for r in rows} - set(conditions))
    if stale:
        out.append(_finding(
            "warning", "conditions",
            f"{len(stale)} multiplicador(es) son de condiciones que ya no existen.",
            stale))

    missing = sorted(set(conditions) - {r["key"] for r in rows})
    if missing:
        out.append(_finding(
            "error", "conditions",
            f"{len(missing)} condición(es) no tienen multiplicador y caen a 1,00.",
            missing))
    return out


def check_rarities(repo) -> list[dict]:
    """Two spellings of one rarity make a rule quietly select the wrong cards."""
    rows = repo._all(
        "SELECT DISTINCT rarity FROM cards WHERE rarity IS NOT NULL AND rarity <> ''")
    # Sorted words, not just lowercase: the spellings that actually collided
    # were "Rare Holo" and "Holo Rare", which differ by order and would hash
    # apart under any gentler comparison. Lowercasing alone would have missed
    # the very bug this check exists for.
    def fingerprint(value: str) -> str:
        return " ".join(sorted(value.strip().lower().split()))

    seen: dict[str, list[str]] = {}
    for r in rows:
        seen.setdefault(fingerprint(r["rarity"]), []).append(r["rarity"])
    clashes = {k: v for k, v in seen.items() if len(set(v)) > 1}

    out = []
    if clashes:
        out.append(_finding(
            "error", "rarities",
            "La misma rareza está guardada de más de una forma. Una regla que "
            "excluye una escritura deja pasar las otras en silencio.",
            [" / ".join(sorted(set(v))) for v in clashes.values()]))

    blank = repo._one(
        "SELECT COUNT(*) AS n FROM cards WHERE rarity IS NULL OR rarity = ''")
    if blank and blank["n"]:
        out.append(_finding(
            "warning", "rarities",
            f"{blank['n']} carta(s) no tienen rareza, así que cualquier regla de "
            f"rareza las saltea en silencio.", []))
    return out


def check_set_dates(repo) -> list[dict]:
    """Without a release date the era has to be guessed from the set id."""
    rows = repo._all(
        "SELECT id, name FROM official_sets "
        " WHERE release_date IS NULL OR release_date = ''")
    if not rows:
        return []
    return [_finding(
        "warning", "set_dates",
        f"{len(rows)} set(s) no tienen fecha de salida. Qué tiradas y variantes "
        f"existen se infiere entonces del id del set, que es lo que ofrecía "
        f"reverse holos en Base Set.",
        [f"{r['id']} {r['name']}" for r in rows])]


def check_card_numbers(repo) -> list[dict]:
    """A number that still carries its set code means the id was built wrong."""
    rows = repo._all(
        "SELECT id, number FROM cards WHERE number LIKE '% %' OR number = ''")
    if not rows:
        return []
    return [_finding(
        "error", "card_numbers",
        f"{len(rows)} número(s) de carta se ven mal — un número no debería tener "
        f"un espacio. Así es como una carta se partió en dos.",
        [f"{r['id']} -> {r['number']!r}" for r in rows[:10]])]


def check_secret_rare_numbers(repo) -> list[dict]:
    """A secret rare numbered inside the set is almost certainly mis-rated.

    A secret rare sits past the printed total — Team Rocket's Dark Raichu is
    83/82 — so "Rare Secret" on a card numbered within it (TR 15, #105) is a
    rarity that arrived wrong from the import, and it files the card under the
    secret-rare filter beside the real ones. Only sets whose printed total is
    known can be checked; a blank total says nothing either way.
    """
    rows = repo._all(
        """SELECT c.id, c.name, c.number, os.printed_total
             FROM cards c JOIN official_sets os ON os.id = c.official_set_id
            WHERE c.rarity = 'Rare Secret'
              AND os.printed_total IS NOT NULL
              AND c.number_sort IS NOT NULL
              AND c.number_sort <= os.printed_total
            ORDER BY c.official_set_id, c.number_sort""")
    if not rows:
        return []
    return [_finding(
        "warning", "secret_rare_numbers",
        f"{len(rows)} carta(s) figuran como Rare Secret con un número dentro del "
        f"total impreso del set. Una secret rare va después del total (83/82), "
        f"así que esa rareza seguramente llegó mal del import.",
        [f"{r['id']} {r['name']} ({r['number']}/{r['printed_total']})"
         for r in rows[:10]])]


def check_products(repo) -> list[dict]:
    """A set with no products imported answers the version picker from the network."""
    try:
        rows = repo._all(
            """SELECT s.id, s.name FROM official_sets s
                WHERE NOT EXISTS (SELECT 1 FROM market_products m
                                   WHERE m.card_id LIKE s.id || '-%')""")
    except Exception:                                        # noqa: BLE001
        return []                        # table not present; nothing to say
    if not rows:
        return []
    return [_finding(
        "info", "products",
        f"{len(rows)} set(s) del catálogo viejo no tienen productos importados. "
        f"Sus cartas cuestan una consulta cada vez que las abrís. Si ya "
        f"importaste ese set desde Mantenimiento, quedó como un set nuevo "
        f"aparte (ej. \"bs\" en vez de \"base1\").",
        [f"{r['id']} {r['name']}" for r in rows])]


def check_card_types(repo) -> list[dict]:
    """A Pokémon card with no energy type is invisible to the Color filter.

    tcggo never sends the type, so it only arrives via the card-meta CSV; a blank
    here means the fix file was not applied (or does not cover the set)."""
    rows = repo._all(
        """SELECT official_set_id AS set_id, COUNT(*) AS n FROM cards
            WHERE supertype = 'Pokémon'
              AND (types_json IS NULL OR types_json IN ('', '[]'))
            GROUP BY official_set_id ORDER BY official_set_id""")
    if not rows:
        return []
    total = sum(r["n"] for r in rows)
    return [_finding(
        "info", "card_types",
        f"{total} carta(s) Pokémon sin color (Fuego, Agua…), así que el filtro "
        f"«Color» no las encuentra. Aplicá las correcciones incluidas en "
        f"Mantenimiento; si el set no está en el archivo, subí un CSV con la "
        f"columna types.",
        [f"{r['set_id']}: {r['n']}" for r in rows])]


def check_reprint_ratings(repo) -> list[dict]:
    """Two printings of one card holding two Hall of Fame ranks.

    The rank is a judgement about the card, so every printing of it carries the
    same one; ranking and importing both keep them together (#76). A split here
    means something wrote a rank without going through that, and the symptom is
    a card that sorts in two different places in the Hall of Fame.
    """
    rows = repo._all(
        """SELECT MIN(c.name) AS name, c.artist, COUNT(DISTINCT r.rating) AS ranks,
                  COUNT(r.card_id) AS rated, COUNT(*) AS printings
             FROM cards c JOIN card_ratings r ON r.card_id = c.id
            GROUP BY c.name_key, IFNULL(c.artist,'')
           HAVING COUNT(DISTINCT r.rating) > 1""")
    if not rows:
        return []
    return [_finding(
        "warning", "reprint_ratings",
        f"{len(rows)} carta(s) tienen dos puntajes distintos de Hall of Fame "
        f"entre sus reimpresiones. Son la misma carta, así que deberían tener "
        f"el mismo. Volvé a puntuar cualquiera de ellas y se emparejan.",
        [f"{r['name']} ({r['artist'] or 'sin ilustrador'}): {r['ranks']} puntajes"
         for r in rows[:10]])]


def check_pokedex(repo) -> list[dict]:
    """A Pokémon card whose name matches no species is missing from the Pokédex.

    Cards naming several Pokémon (Tag Team and the like) have no number on
    purpose, so they are not counted here."""
    from .pokedex import unmatched_cards
    rows = unmatched_cards(repo)
    if not rows:
        return []
    return [_finding(
        "warning", "pokedex",
        f"{len(rows)} carta(s) Pokémon sin número de Pokédex: el nombre no "
        f"coincide con ninguna especie, así que no aparecen en la Pokédex ni "
        f"cuentan en «Pokémon únicos». Se corrigen a mano en card_dex con "
        f"source='manual'.",
        [f"{r['card_id']} {r['name']}" for r in rows[:10]])]


def run_checks(repo, conditions) -> dict:
    findings: list[dict] = []
    for fn, args in ((check_conditions, (repo, conditions)),
                     (check_rarities, (repo,)),
                     (check_set_dates, (repo,)),
                     (check_card_numbers, (repo,)),
                     (check_secret_rare_numbers, (repo,)),
                     (check_products, (repo,)),
                     (check_card_types, (repo,)),
                     (check_reprint_ratings, (repo,)),
                     (check_pokedex, (repo,))):
        try:
            findings.extend(fn(*args))
        except Exception:                                    # noqa: BLE001
            log.warning("health check %s failed", fn.__name__, exc_info=True)
    order = {"error": 0, "warning": 1, "info": 2}
    findings.sort(key=lambda f: order.get(f["level"], 3))
    return {
        "ok": not any(f["level"] == "error" for f in findings),
        "errors": sum(1 for f in findings if f["level"] == "error"),
        "warnings": sum(1 for f in findings if f["level"] == "warning"),
        "findings": findings,
    }
