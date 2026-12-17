import json

from flask import Blueprint, Response, current_app, jsonify, request

from . import cfg, page_response, paginate_args, repo, svc
from .. import ApiError
from ..services import bulk
from ..services.market import attach, market_url

bp = Blueprint("catalog", __name__, url_prefix="/api")


@bp.get("/healthz")
def healthz():
    r = repo()
    from ..version import get_version
    return jsonify({"ok": True, "cards": r.count_cards(),
                    "schema_version": r.get_meta("schema_version"),
                    "version": get_version()})


@bp.get("/meta")
def meta():
    """Vocabularies the UI needs, so the front end never hardcodes them."""
    from ..config import (CONDITIONS, CONDITION_LABELS, LANGUAGES, LANGUAGE_LABELS,
                          LANGUAGE_MULTIPLIERS, RATING_LABELS, VARIANTS, VARIANT_LABELS)
    r = repo()
    return jsonify({
        "conditions": [{"key": k, "label": CONDITION_LABELS[k]} for k in CONDITIONS],
        "languages": [{"key": k, "label": LANGUAGE_LABELS[k],
                       "multiplier": LANGUAGE_MULTIPLIERS[k]} for k in LANGUAGES],
        "variants": [{"key": k, "label": VARIANT_LABELS[k]} for k in VARIANTS],
        "rarities": r.rarities(),
        "types": r.card_supertypes(),
        "energy_types": r.card_energy_types(),
        "editions": [{"key": "first_edition", "label": "1st Edition"},
                     {"key": "unlimited", "label": "Unlimited"}],
        "ratings": [{"value": v, "label": lbl} for v, lbl in
                    sorted(RATING_LABELS.items())],
        "official_sets": r.list_official_sets(),
        "last_price_refresh": (r.latest_market_price_at() or "")[:10] or None,
        "version": __import__("tombot.version", fromlist=["get_version"]).get_version(),
    })


@bp.get("/cards")
def list_cards():
    page, size = paginate_args()
    rows, total = repo().search_cards(
        q=request.args.get("q", ""),
        official_set=request.args.get("set", ""),
        rarity=request.args.get("rarity", ""),
        page=page, page_size=size,
    )
    return page_response(attach(rows, locale=cfg().CARDMARKET_LOCALE, repo=repo()),
                         total, page, size)


@bp.get("/cards/<card_id>")
def get_card(card_id):
    card = repo().get_card(card_id)
    if not card:
        raise ApiError("carta no encontrada", "not_found", 404)
    card["items"] = repo().items_by_card(card_id)
    card["prices"] = repo().get_prices_for_card(card_id)
    # Empty when the card has no sibling printings, so the UI can skip the
    # edition selector rather than showing a one-option dropdown.
    printings = repo().printings_for_card(card_id)
    # Parse the variant list so the client does not have to, and fall back to the
    # era rules for a card that has no printing row of its own.
    for pr in printings:
        pr["variants"] = json.loads(pr.get("variants_json") or "[]")
    products = repo().market_products_for_card(card_id)
    # The Cardmarket link is the card's direct product match (or a resolved
    # direct URL if one was ever stored). No redirector fallback: a card with no
    # product gets no link rather than the dead prices.pokemontcg.io one (#27).
    card["market_url"] = (
        market_url(card, locale=cfg().CARDMARKET_LOCALE)
        or next((p["market_url"] for p in products if p.get("market_url")), None))

    if not printings:
        from ..services.printing_variants import variants_for
        printings = [{
            "id": None, "card_id": card_id,
            "official_set_id": card["official_set_id"],
            "display_name": card.get("set_name"), "is_reprint": 0,
            "variants": variants_for(
                card["official_set_id"], card.get("rarity"),
                (repo().get_official_set(card["official_set_id"]) or {}).get("release_date")),
            "source": "single",
        }]
    card["available_printings"] = printings
    card["rating"] = repo().get_card_rating(card_id)
    card.update(repo().get_card_target_row(card_id))     # target, note
    return jsonify(card)


@bp.put("/cards/<card_id>/target")
def set_card_target(card_id):
    """How many copies of this card count as complete, and a free-text note
    (which printing to chase, say). Either field may be sent alone; the other
    keeps its value.

    Belongs to the card, like the rank: wanting three Charizards is a statement
    about the card, not about any one copy.
    """
    if not repo().get_card(card_id):
        raise ApiError("carta no encontrada", "not_found", 404)
    body = request.get_json(silent=True) or {}
    if "target" not in body and "note" not in body:
        raise ApiError("hay que enviar target o note", "invalid_target")

    target = None
    if "target" in body:
        try:
            target = int(body.get("target"))
        except (TypeError, ValueError):
            raise ApiError("el objetivo debe ser un entero >= 1", "invalid_target") from None
        if target < 1:
            raise ApiError("el objetivo debe ser al menos 1", "invalid_target")

    note = None
    if "note" in body:
        note = body.get("note")
        if note is not None and not isinstance(note, str):
            raise ApiError("la nota debe ser texto", "invalid_note")
        note = (note or "").strip()
        if len(note) > bulk.MAX_NOTE:
            raise ApiError(f"la nota supera los {bulk.MAX_NOTE} caracteres", "invalid_note")

    repo().set_card_target(card_id, target, note)
    return jsonify({"card_id": card_id, **repo().get_card_target_row(card_id)})


@bp.put("/cards/<card_id>/rating")
def set_card_rating(card_id):
    """Hall of Fame rank for the card itself.

    It lived on the collection row, which meant ranking the holo and the non-holo
    of one card separately — two answers to a question that has one.
    """
    from ..config import MAX_RATING
    if not repo().get_card(card_id):
        raise ApiError("carta no encontrada", "not_found", 404)
    body = request.get_json(silent=True) or {}
    try:
        rating = int(body.get("rating"))
    except (TypeError, ValueError):
        raise ApiError(f"el rating debe ser un entero entre 0 y {MAX_RATING}",
                       "invalid_rating") from None
    if not 0 <= rating <= MAX_RATING:
        raise ApiError(f"el rating debe estar entre 0 y {MAX_RATING}", "invalid_rating")
    repo().set_card_rating(card_id, rating)
    return jsonify({"card_id": card_id, "rating": repo().get_card_rating(card_id)})


@bp.get("/search")
def search():
    """Global search across catalog and collection.

    The catalog half lists one row per logical card, shown as its earliest
    printing, with `owned` set when any printing is held (#104).

    A rating filter narrows the collection half only — the catalog has no ranks,
    and silently dropping catalog hits when one is set would look like the search
    was broken.
    """
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"cards": [], "collection": []})

    from .collection import _rating_arg
    rating = _rating_arg("rating")
    rating_min = _rating_arg("rating_min")
    rating_max = _rating_arg("rating_max")

    cards = repo().search_cards_grouped(q, limit=25)
    for c in cards:
        c["owned"] = bool(c.pop("owned"))
        c.pop("rn", None)
    items, _ = repo().list_collection(
        q=q, rating=rating, rating_min=rating_min, rating_max=rating_max,
        page=1, page_size=25)
    return jsonify({"cards": attach(cards, locale=cfg().CARDMARKET_LOCALE, repo=repo()),
                    "collection": items})


@bp.post("/maintenance/sync-catalog")
def sync_catalog():
    """Pull tcggo's whole set list into the local cache, once.

    The set search matches tcggo's own names, which disagree with what people
    type (it calls Base Set "Base"), and it only looks past the local cache when
    nothing local matches — so uncached sets stay invisible. Caching every set
    up front makes the search fully local: instant, complete, and free per
    query. It spends about a dozen requests (one per page); importing a set
    still costs its own. Not idempotent in cost — each run re-fetches — so the
    button warns before it runs.
    """
    source = svc("versions_source")
    if source is None or not source.configured:
        raise ApiError("no hay fuente configurada (TCGGO_API_KEY)",
                       "not_configured", 503)
    try:
        episodes = source.list_all_episodes()
    except Exception as e:                                   # noqa: BLE001
        # Includes the budget running out mid-sync: report it, keep what cached.
        raise ApiError(str(e), "source_error", 502) from None
    stored = repo().remember_episodes(episodes)
    return jsonify({"synced": stored})


@bp.get("/maintenance/targets/export")
def export_targets():
    """The current targets as CSV, ready to edit and send back.

    The import needs card ids, and copying 100 of them by hand is the tedium it
    was meant to remove, so the file the user edits comes from here.
    """
    import csv
    import io

    set_id = request.args.get("set_id")
    if set_id:
        if not repo().get_collection_set(set_id):
            raise ApiError("set no encontrado", "not_found", 404)
        slots = repo().get_set_slots(set_id)
    else:
        hidden = {s["id"] for s in repo().list_hidden_sets()}
        slots = [s for cs in repo().list_collection_sets()
                 if cs["id"] not in hidden
                 for s in repo().get_set_slots(cs["id"])]

    buf = io.StringIO()
    # utf-8-sig on the way out: Excel shows accents as mojibake without a BOM.
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(["card_id", "card_name", "target_quantity", "note"])
    notes = repo().card_notes()
    seen = set()
    for slot in slots:
        card_id = slot.get("card_id")
        if not card_id or card_id in seen:
            continue
        seen.add(card_id)
        writer.writerow([card_id, slot.get("name") or slot.get("label") or "",
                         slot.get("target") or 1, notes.get(card_id, "")])

    name = f"objetivos-{set_id}.csv" if set_id else "objetivos.csv"
    return Response(
        "\ufeff" + buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@bp.post("/maintenance/targets/import")
def import_targets():
    """Apply a CSV of target quantities and, when the column is there, notes.

    Every problem is reported at once with its line number: a spreadsheet gets
    fixed in one pass, not by resubmitting to discover the next bad row.
    """
    if "file" in request.files:
        raw = request.files["file"].read()
    else:
        raw = request.get_data()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Excel on Windows still writes cp1252 unless told otherwise.
        text = raw.decode("cp1252", errors="replace")

    rows, errors = bulk.parse_csv(text)
    result = bulk.apply_targets(repo(), rows)
    problems = errors + result["missing"]
    return jsonify({
        "updated": len(result["updated"]),
        "unchanged": len(result["unchanged"]),
        "errors": len(problems),
        "changes": result["updated"][:200],
        "problems": problems[:200],
    })


# ----------------------------------------------------------- card-metadata fixes
def _overwrite_flag() -> bool:
    return (request.args.get("overwrite") or "").strip().lower() in ("1", "true", "yes", "on")


def _card_meta_result(text):
    from ..services import card_meta
    rows, errors = card_meta.parse_csv(text)
    if errors:
        return jsonify({"changed": {}, "errors": errors, "unknown": 0}), 400
    result = card_meta.apply_fixes(repo(), rows, overwrite=_overwrite_flag())
    return jsonify({
        "changed": result["changed"],               # {'artist': n, 'supertype': n, 'types': n}
        "overwrite": result["overwrite"],
        "cards_in_file": result["cards_in_file"],
        "unknown": len(result["missing"]),
        "unknown_ids": [m["card_id"] for m in result["missing"][:50]],
    })


@bp.post("/maintenance/card-meta/apply")
def apply_bundled_card_meta():
    """Apply the fix file shipped with the app — the one-click self-heal.

    Fills blank illustrators/supertypes/energy types from data bundled in the
    image, so an older install gets them without re-importing (which would cost
    the cap) — and the energy type has no other way in, tcggo does not send it.
    `?overwrite=1` replaces existing values too."""
    from ..services import card_meta
    text = card_meta.bundled_text()
    if text is None:
        raise ApiError("no hay archivo de correcciones incluido", "not_found", 404)
    return _card_meta_result(text)


@bp.post("/maintenance/card-meta/import")
def import_card_meta():
    """Apply an uploaded fix CSV (card_id + the columns to fill). `?overwrite=1`
    replaces existing values too."""
    if "file" in request.files:
        raw = request.files["file"].read()
    else:
        raw = request.get_data()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    return _card_meta_result(text)


@bp.get("/maintenance/card-meta/export")
def export_card_meta():
    """Current card metadata as CSV, so gaps are visible and easy to fill by hand."""
    import csv
    import io
    from ..services.card_meta import join_list
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(["card_id", "name", "set", "supertype", "types", "artist"])
    for r in repo().cards_meta_rows():
        writer.writerow([r["card_id"], r["name"] or "", r["set"] or "",
                         r["supertype"] or "", join_list(r["types"]), r["artist"] or ""])
    return Response(
        "﻿" + buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="card-meta.csv"'},
    )


@bp.post("/maintenance/pokedex/derive")
def derive_pokedex():
    """Work out again which Pokémon every card is of, from the names stored.

    No request to tcggo. Returns the cards whose name matched no species, which
    are the ones to correct by hand."""
    from ..services.pokedex import derive_dex
    return jsonify(derive_dex(repo()))


@bp.get("/maintenance/episodes")
def list_episodes():
    """Sets available to add, with whether they are already imported.

    Answers from what we already know first. Only an explicit search with no
    local match reaches the network, because the set list pages twenty at a
    time and pulling all of it costs about twenty requests to answer a question
    nobody asked.
    """
    q = (request.args.get("q") or "").strip()
    known = repo().search_known_episodes(q or None)

    if q and not known:
        source = svc("versions_source")
        if source is not None and source.configured:
            try:
                found = source.search_episodes(q)
                repo().remember_episodes(found)
                known = repo().search_known_episodes(q)
            except Exception as e:                           # noqa: BLE001
                raise ApiError(str(e), "source_error", 502) from None

    return jsonify({"query": q, "episodes": [{
        "id": e["episode_id"], "code": e["code"], "name": e["name"],
        "released_at": e["released_at"], "logo": e["logo"],
        "cards_total": e["cards_total"],
        "imported": bool(e["products"]), "products": e["products"],
        # tcggo lists sets it holds no products for — "Celebrations: Classic
        # Collection" says 25 cards and has none, because those cards are filed
        # under Celebrations itself. Importing one fetches nothing and spends a
        # request to discover that, so it is not offered (#75). Unknown is not
        # empty: a set we were never told a total for stays addable.
        "empty": e["products_total"] == 0,
    } for e in known]})


@bp.post("/maintenance/episodes/<int:episode_id>/import")
def import_episode(episode_id):
    """Bring one set in: its products, its cards, and the set itself."""
    from ..services.market_import import ImportInterrupted, MarketImporter
    from ..services.tcggo_catalog import TcggoCatalog

    # What is being asked for is settled before whether we could serve it: both
    # of these are certain from what is already stored, and neither needs a
    # source, a key or a request. Asking "is tcggo configured" first would
    # answer 503 to a set that could never be imported by anyone.
    episode = repo()._one(
        "SELECT * FROM market_episodes WHERE episode_id=?", (episode_id,))
    if not episode:
        raise ApiError("set desconocido; buscalo primero", "not_found", 404)
    # The button is hidden for these, but the endpoint is reachable without it,
    # and spending a metered request to fetch nothing is the thing to avoid.
    if "products_total" in episode.keys() and episode["products_total"] == 0:
        raise ApiError(
            f"tcggo no tiene cartas para «{episode['name']}», así que importarlo "
            f"no traería nada. Si sus cartas existen, están dentro de otro set.",
            "empty_episode", 409)

    source = svc("versions_source")
    if source is None or not source.configured:
        raise ApiError("no hay fuente configurada (TCGGO_API_KEY)",
                       "not_configured", 503)

    budget = (current_app.extensions.get("budgets") or {}).get("tcggo")
    if budget is not None and not budget.can_afford(6):
        raise ApiError(
            f"quedan {budget.remaining()} consultas y un set necesita unas 6. "
            f"Probá de nuevo cuando se libere la cuota.", "budget", 429)

    importer = MarketImporter(repo(), source, budget)
    try:
        result = importer.import_episode(episode_id)
    except ImportInterrupted as e:
        # Nothing was written: the set stays as it was before the click.
        why = ("se acabó la cuota del día" if e.reason == "budget"
               else "tcggo pidió esperar un minuto (429)")
        raise ApiError(f"la importación se cortó en la página {e.page}: {why}. "
                       f"No se cambió nada del set; probá de nuevo más tarde.",
                       "budget", 429) from None
    built = TcggoCatalog(repo()).build_set({
        "id": episode_id, "code": episode["code"], "name": episode["name"],
        "released_at": episode["released_at"], "logo": episode["logo"],
        "cards_total": episode["cards_total"],
    })

    # Importing a set adds it to the catalogue; the Sets page lists what you
    # are collecting. Adding one without the other means pressing "Añadir" and
    # seeing nothing happen, so a goal to collect the whole set comes with it.
    # It is a starting point — narrowing it later is what the rules are for.
    # An owned row saved before #68 points at a Cardmarket id, which is not a
    # printing id any more. Re-importing is what makes the printings exist, so
    # it is also where those rows can be reattached.
    relinked = repo().relink_collection_products()

    goal = _ensure_collection_set(built.get("set_id"), episode["name"])
    return jsonify({**result, **built, "name": episode["name"],
                    "collection_set": goal, "relinked": relinked})


def _ensure_collection_set(set_id: str | None, name: str) -> dict | None:
    """A goal to collect this set, unless one already covers it."""
    if not set_id:
        return None
    import json as _json

    matched = None
    for existing in repo().list_collection_sets():
        rules = _json.loads(existing.get("rules_json") or "{}")
        if set_id in (rules.get("include_sets") or []):
            # Reimport can add cards to the catalogue that no slot yet covers — a
            # de-collided printing split onto its own id. Rebuild the goal's rule
            # slots so they pick those up (manual slots and owned copies survive).
            built = svc("setbuilder").build(existing["id"])
            if matched is None:
                matched = {"id": existing["id"], "name": existing["name"],
                           "created": False,
                           "slots": built.get("slots") if isinstance(built, dict) else built}
    if matched:
        return matched

    # No group is assigned here: the Sets view groups by the catalogue set's
    # series and orders by its release date, so an imported set files itself
    # into its era. There is no "added vs seeded" distinction any more.
    goal_id = f"{set_id}-completo"
    repo().upsert_collection_set({
        "id": goal_id, "name": name, "description": f"{name} completo.",
        "rules_json": _json.dumps({"include_sets": [set_id]}),
    })
    slots = svc("setbuilder").build(goal_id)
    return {"id": goal_id, "name": name, "created": True,
            "slots": slots.get("slots") if isinstance(slots, dict) else slots}


@bp.get("/maintenance/hidden-sets")
def maintenance_hidden_sets():
    """Sets hidden from the collection, so they can be shown again from here.

    Hiding lives on the Sets page (its X); showing again lives here, so a hidden
    set never clutters the grid it was hidden from.
    """
    return jsonify({"data": repo().list_hidden_sets()})


@bp.get("/maintenance/health")
def maintenance_health():
    """Look for vocabulary mismatches before they become wrong numbers.

    Every silent-fallback bug this app has had answered plausibly instead of
    failing: a missing multiplier is 1.00, an unknown set id is "modern". These
    checks look for the mismatch itself, so the next rename shows up here
    rather than in a price nobody questions.
    """
    from ..config import CONDITIONS
    from ..services.health import run_checks

    return jsonify(run_checks(repo(), CONDITIONS))


@bp.get("/maintenance/status")
def maintenance_status():
    """Job state, plus what is left of the metered allowance.

    Shown because the number is otherwise invisible until a run stops halfway:
    knowing 62 of 80 remain is what lets someone decide whether to press the
    button now or tomorrow.
    """
    return jsonify({**svc("jobs").status(), "budgets": _budget_status()})


def _budget_status() -> list[dict]:
    budgets = current_app.extensions.get("budgets") or {}
    out = []
    for name, budget in budgets.items():
        if not budget.limit:
            continue                    # not configured, nothing to report
        out.append({
            "provider": name,
            "used": budget.used(),
            "limit": budget.limit,
            "remaining": budget.remaining(),
            "window_hours": 24,
        })
    return out

