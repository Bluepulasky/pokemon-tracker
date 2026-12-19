from flask import Blueprint, jsonify

from . import repo
from ..config import POKEDEX_MAX
from .collection import _priced

bp = Blueprint("pokedex", __name__, url_prefix="/api/pokedex")


@bp.get("")
def pokedex():
    """Every species up to POKEDEX_MAX, each with the copies held of it.

    A species with no copies is one still missing. Copies come priced and in
    set order, one per stored copy rather than one per card, so the view can
    pick the most valuable and list them all (#116).
    """
    r = repo()
    dex_of = r.dex_by_card(POKEDEX_MAX)
    copies: dict[int, list[dict]] = {}
    page = 1
    while True:
        rows, total = r.list_collection(page=page, page_size=500, group=False)
        mine = [row for row in rows if row["card_id"] in dex_of]
        for row in _priced(mine):
            copies.setdefault(dex_of[row["card_id"]], []).append(row)
        if not rows or page * 500 >= total:
            break
        page += 1
    species = r.list_species(POKEDEX_MAX)
    return jsonify({
        "max_dex": POKEDEX_MAX,
        "owned": sum(1 for s in species if s["dex"] in copies),
        "data": [{**s, "copies": copies.get(s["dex"], [])} for s in species],
    })
