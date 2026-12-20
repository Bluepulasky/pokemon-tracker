"""Which Pokémon a card is of, worked out from its name (#116).

tcggo sends no Pokédex number, so it is derived: the card's name is split into
words and matched against the species list, longest name first. That is what
lets "Mr. Mime" win over "Mime Jr.", "Nidoran ♂" find its entry, and "Dark
Crobat" or "Sabrina's Mr. Mime" land on the Pokémon inside the name. A Mega
written with the M glued on ("MGardevoir EX") is read without it.

The result is stored in `card_dex`, one Pokémon per card. A name holding two
Pokémon (Tag Team and the like) is not a card of either, so it gets no row. A
row marked `manual` is a correction made by hand and is never replaced.
"""
from __future__ import annotations

import csv
import io
import re
import unicodedata
from pathlib import Path

BUNDLED = Path(__file__).resolve().parent.parent / "data" / "species.csv"


def _tokens(text: str | None) -> list[str]:
    s = (text or "").replace("♂", " m ").replace("♀", " f ")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.findall(r"[a-z0-9]+", re.sub(r"['’.]", "", s.lower()))


def bundled_species() -> list[dict]:
    """The shipped species list: [{dex, name, generation}], or [] if missing."""
    try:
        text = BUNDLED.read_text(encoding="utf-8-sig")
    except OSError:
        return []
    rows = []
    for r in csv.DictReader(io.StringIO(text), delimiter=";"):
        try:
            dex = int(r["dex"])
        except (KeyError, TypeError, ValueError):
            continue
        name = (r.get("name") or "").strip()
        if not name:
            continue
        gen = (r.get("generation") or "").strip()
        rows.append({"dex": dex, "name": name,
                     "generation": int(gen) if gen.isdigit() else None})
    return rows


class Pokedex:
    """Finds the species named in a card name."""

    def __init__(self, species):
        """`species` is rows carrying `dex` and `name`."""
        self.table = {key: s["dex"] for s in species
                      if (key := tuple(_tokens(s["name"])))}
        self.max_len = max((len(k) for k in self.table), default=0)

    def dex_for(self, card_name: str | None) -> list[int]:
        """Every distinct Pokédex number named, in order. Usually one."""
        toks = _tokens(card_name)
        found = self._scan(toks)
        if not found:
            # Mega cards are also written with the M glued on: "MGardevoir EX".
            found = self._scan([t[1:] if t.startswith("m") and len(t) > 1 else t
                                for t in toks])
        return sorted(found)

    def _scan(self, toks: list[str]) -> set[int]:
        found, i = set(), 0
        while i < len(toks):
            for n in range(min(self.max_len, len(toks) - i), 0, -1):
                dex = self.table.get(tuple(toks[i:i + n]))
                if dex:
                    found.add(dex)
                    i += n
                    break
            else:
                i += 1
        return found


def derive_dex(repo, card_ids=None) -> dict:
    """Work out the Pokémon of every Pokémon card, or of `card_ids` only.

    A name with one Pokémon is stored; one with none is reported as unmatched,
    to be corrected by hand; one with several is skipped. Cards corrected by
    hand are left as they are and counted as matched. No network.
    """
    dex = Pokedex(repo.list_species())
    cards = repo.pokemon_cards(card_ids)
    manual = repo.manual_dex_card_ids()
    matched, unmatched, skipped_multi = {}, [], 0
    for c in cards:
        if c["id"] in manual:
            continue
        found = dex.dex_for(c["name"])
        if len(found) == 1:
            matched[c["id"]] = found[0]
        elif not found:
            unmatched.append({"card_id": c["id"], "name": c["name"]})
        else:
            skipped_multi += 1
    repo.replace_auto_dex([c["id"] for c in cards], matched)
    in_scope_manual = sum(1 for c in cards if c["id"] in manual)
    return {"cards": len(cards), "matched": len(matched) + in_scope_manual,
            "skipped_multi": skipped_multi, "unmatched": unmatched}


def unmatched_cards(repo) -> list[dict]:
    """Pokémon cards with no Pokédex number whose name holds no Pokémon at all.

    The ones naming several are expected to have none, so they are left out.
    """
    dex = Pokedex(repo.list_species())
    return [c for c in repo.pokemon_cards_without_dex()
            if not dex.dex_for(c["name"])]
