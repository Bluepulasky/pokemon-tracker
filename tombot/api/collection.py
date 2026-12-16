from flask import Blueprint, current_app, jsonify, request

from . import cfg, paginate_args, repo, svc
from .. import ApiError
from ..config import CONDITIONS, LANGUAGES, MAX_RATING, VARIANTS
from ..services.images import ImageError, delete_files, process_upload
from ..services.market import market_url
from ..services.printing_variants import variant_from_product

bp = Blueprint("collection", __name__, url_prefix="/api/collection")


def _validate(body: dict) -> None:
    if body.get("variant") and body["variant"] not in VARIANTS:
        raise ApiError(f"variante inválida: {body['variant']}")
    if body.get("condition") and body["condition"] not in CONDITIONS:
        raise ApiError(f"condición inválida: {body['condition']}")
    if body.get("language") and body["language"] not in LANGUAGES:
        raise ApiError(f"idioma inválido: {body['language']}")
    if "quantity" in body and int(body["quantity"]) < 1:
        raise ApiError("la cantidad debe ser >= 1")
    if body.get("printing_id") is not None:
        printing = repo().get_printing(int(body["printing_id"]))
        if not printing:
            raise ApiError("edición no encontrada", "invalid_printing", 404)
        # card_id and printing_id must agree, or the collection would claim a
        # printing that belongs to a different card.
        if body.get("card_id") and body["card_id"] != printing["card_id"]:
            raise ApiError("la edición no corresponde a esta carta", "invalid_printing")
        body["card_id"] = printing["card_id"]
    # The version picker is the single selector: a chosen product decides which
    # card the row is and which variant it represents. Deriving the variant here
    # (rather than trusting a client field) keeps it authoritative and is what
    # lets two products of one card — e.g. Unlimited vs 1st Edition Shadowless —
    # sit in distinct rows under the (card_id, variant, condition, language) key.
    if body.get("market_product_id") is not None:
        product = repo().get_market_product(int(body["market_product_id"]))
        if not product:
            raise ApiError("producto de Cardmarket no encontrado",
                           "invalid_product", 404)
        if product.get("card_id"):
            if body.get("card_id") and body["card_id"] != product["card_id"]:
                raise ApiError("el producto no corresponde a esta carta",
                               "invalid_product")
            body["card_id"] = product["card_id"]
        body["variant"] = variant_from_product(product.get("version"),
                                               product.get("rarity"))
    if body.get("rating") is not None:
        try:
            rating = int(body["rating"])
        except (TypeError, ValueError):
            raise ApiError("el rating debe ser un entero entre 0 y 8",
                           "invalid_rating") from None
        if not 0 <= rating <= MAX_RATING:
            raise ApiError(f"el rating debe estar entre 0 y {MAX_RATING}",
                           "invalid_rating")
        body["_rating"] = rating       # applied to the card, not the row


def _rating_arg(name: str) -> int | None:
    """Parse a rating query parameter, rejecting out-of-range values.

    Silently ignoring a bad value would quietly return the unfiltered collection,
    which reads as "the filter does nothing" rather than "that was invalid".
    """
    raw = request.args.get(name)
    if raw is None or raw == "":
        return None
    try:
        value = int(raw)
    except ValueError:
        raise ApiError(f"{name} debe ser un entero entre 0 y {MAX_RATING}",
                       "invalid_rating") from None
    if not 0 <= value <= MAX_RATING:
        raise ApiError(f"{name} debe estar entre 0 y {MAX_RATING}", "invalid_rating")
    return value


def _price_now(item: dict | None) -> None:
    """Copy the stored price onto a copy that was just saved. Never blocks the save."""
    if not item:
        return
    try:
        svc("pricing").price_one(item["card_id"], item["variant"],
                                 item.get("market_product_id"))
    except Exception:                                    # noqa: BLE001
        current_app.logger.warning("could not price %s/%s on save",
                                   item.get("card_id"), item.get("variant"),
                                   exc_info=True)


def _priced(rows):
    pricing = svc("pricing")
    mods = repo().get_modifiers()
    locale = cfg().CARDMARKET_LOCALE
    # Grid art comes from the best-conditioned copy of the card, which may live
    # on a different row than the one being rendered. A grouped row already
    # chose one across its whole group, which is wider than one card_id, so it
    # is left alone.
    needs_art = [r["card_id"] for r in rows
                 if r.get("card_id") and "display_photo" not in r
                 and r.get("owned", True)]
    best = repo().best_photos_for_cards(needs_art)
    # The card's direct Cardmarket product match, for rows that never pinned an
    # exact version. Replaces the old card-level redirector, which now only 404s
    # (issue #27). One lookup for the whole page.
    by_card = repo().market_urls_for_cards([r["card_id"] for r in rows if r.get("card_id")])
    for r in rows:
        if "display_photo" not in r:
            r["display_photo"] = best.get(r["card_id"]) if r.get("owned", True) else None
        # A placeholder has no physical copy, so it has no estimated value —
        # pricing it would invent a number for a card that is not owned.
        # estimate_row, not estimate_item: a grid tile stands for every copy
        # of the card and is worth all of them (#78).
        r["value"] = (pricing.estimate_row(r, mods) if r.get("owned", True)
                      else {"unit": None, "total": None, "currency": "EUR",
                            "basis": "not_owned", "updated_at": None})
        # The members were only needed to price the tile; the client gets the
        # card ids and the count, not a second copy of every row.
        r.pop("group_items", None)
        r.pop("gkey", None)
        r["market_url"] = market_url(r, locale=locale) or by_card.get(r.get("card_id"))

    # A row that chose a version knows its exact Cardmarket product, so its link
    # is that product's URL — not the card-level match, which pointed a Normal
    # Flareon at the Holo listing (issue #27). One lookup for the whole page.
    product_ids = [r["market_product_id"] for r in rows if r.get("market_product_id")]
    if product_ids:
        products = repo().market_products_by_ids(product_ids)
        for r in rows:
            pid = r.get("market_product_id")
            prod = products.get(pid) if pid else None
            if prod and prod.get("market_url"):
                r["market_url"] = prod["market_url"]
    return rows


def _truthy(name: str) -> bool:
    return (request.args.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


@bp.get("")
def list_items():
    """Owned inventory, or every card in the personal sets when show_all=1.

    show_all keeps the same shape and filters so the front end can flip modes
    without a second code path; unowned rows come back with owned=false and no
    collection fields.
    """
    page, size = paginate_args()

    if _truthy("show_all"):
        rows, total = repo().list_slots_with_ownership(
            q=request.args.get("q", ""),
            set_id=request.args.get("set", ""),
            condition=request.args.get("condition", ""),
            variant=request.args.get("variant", ""),
            language=request.args.get("language", ""),
            rarity=request.args.get("rarity", ""),
            card_type=request.args.get("type", ""),
            energy_type=request.args.get("color", ""),
            edition=request.args.get("edition", ""),
            min_quantity=request.args.get("min_quantity", type=int),
            rating=_rating_arg("rating"),
            rating_min=_rating_arg("rating_min"),
            rating_max=_rating_arg("rating_max"),
            # One entry per card instead of one per printing (#76). Only this
            # mode takes it: "En colección" is already one tile per card, since
            # the copies you own of a card are that card (#78).
            unique_reprints=_truthy("unique_reprints"),
            sort=request.args.get("sort", "set"),
            page=page, page_size=size,
        )
        return jsonify({
            "data": _priced(rows), "page": page, "page_size": size, "total": total,
            "mode": "all",
            "totals": {**repo().collection_totals(),
                       **repo().slots_ownership_totals(request.args.get("set", ""))},
        })

    rows, total = repo().list_collection(
        q=request.args.get("q", ""),
        set_id=request.args.get("set", ""),
        condition=request.args.get("condition", ""),
        variant=request.args.get("variant", ""),
        language=request.args.get("language", ""),
        rarity=request.args.get("rarity", ""),
        card_type=request.args.get("type", ""),
        energy_type=request.args.get("color", ""),
        edition=request.args.get("edition", ""),
        min_quantity=request.args.get("min_quantity", type=int),
        rating=_rating_arg("rating"),
        rating_min=_rating_arg("rating_min"),
        rating_max=_rating_arg("rating_max"),
        sort=request.args.get("sort", "set"),
        page=page, page_size=size,
    )
    return jsonify({
        "data": _priced(rows), "page": page, "page_size": size, "total": total,
        "mode": "owned",
        # Unique vs physical counts, shown side by side.
        "totals": repo().collection_totals(),
    })


@bp.get("/<int:item_id>")
def get_item(item_id):
    row = repo().get_collection_item(item_id)
    if not row:
        raise ApiError("registro no encontrado", "not_found", 404)
    return jsonify(_priced([row])[0])


@bp.get("/by-card/<card_id>")
def by_card(card_id):
    """All physical variants held for one logical card — powers the modal.

    `reprints=1` is how the Cartas grid opens a tile it collapsed: that tile
    stands for the reprints too, so its modal has to list them whether or not
    the set is on loose completion (#78). Without the flag the modal stays
    strict, which is what the Sets page needs.
    """
    rows = repo().items_by_card(card_id, include_reprints=_truthy("reprints"))
    return jsonify({"data": _priced(rows)})


@bp.post("")
def add_item():
    body = request.get_json(silent=True) or {}
    if not body.get("card_id"):
        raise ApiError("card_id es obligatorio")
    if not repo().get_card(body["card_id"]):
        raise ApiError("carta no encontrada en el catálogo", "not_found", 404)
    _validate(body)
    # mode=add increments an existing (card, variant, condition, language) row
    # instead of creating a duplicate that would double the physical count.
    mode = body.get("mode", "add")
    item = repo().upsert_collection_item(body, mode=mode)
    _price_now(item)
    # The rank belongs to the card, so a rating sent with a collection write is
    # applied there. Kept working rather than rejected: it is a natural thing to
    # send when registering a card you already have an opinion about.
    if "_rating" in body:
        repo().set_card_rating(item["card_id"], body["_rating"])
        item["rating"] = body["_rating"]
    return jsonify(item), 201


@bp.put("/<int:item_id>")
def update_item(item_id):
    if not repo().get_collection_item(item_id):
        raise ApiError("registro no encontrado", "not_found", 404)
    body = request.get_json(silent=True) or {}
    _validate(body)
    current = repo().get_collection_item(item_id)
    if "_rating" in body:
        repo().set_card_rating(current["card_id"], body["_rating"])
    updated = repo().update_collection_item(item_id, body)
    # Quantity and condition do not change the printing's price (the multipliers
    # apply at valuation time); a new variant or product does.
    if updated and ("variant" in body or "market_product_id" in body):
        _price_now(updated)
    return jsonify(updated)


@bp.delete("/<int:item_id>")
def delete_item(item_id):
    if not repo().get_collection_item(item_id):
        raise ApiError("registro no encontrado", "not_found", 404)
    orphaned = repo().delete_collection_item(item_id)
    delete_files(orphaned, cfg())
    return jsonify({"deleted": item_id, "photos_removed": len(orphaned)})


# ------------------------------------------------------------------- photos
@bp.post("/<int:item_id>/photos")
def upload_photo(item_id):
    item = repo().get_collection_item(item_id)
    if not item:
        raise ApiError("registro no encontrado", "not_found", 404)
    f = request.files.get("photo") or request.files.get("file")
    if not f or not f.filename:
        raise ApiError("no se recibió ninguna imagen")
    try:
        processed = process_upload(f, cfg())
    except ImageError as e:
        raise ApiError(str(e), "invalid_image", 415) from e

    old = item.get("photos")
    if old is None:
        raise ApiError("get_collection_item no incluye las fotos", "server_error", 500)

    # Se inserta la nueva primero: si algo falla acá, las viejas siguen intactas.
    photo = repo().add_photo(item_id, processed)

    # La nueva hereda las marcas de las que reemplaza.
    if any(p.get("is_cover") for p in old):
        repo().set_cover_photo(photo["id"], True)
    if any(p.get("is_primary") for p in old):
        repo().set_primary_photo(photo["id"])

    # Recién ahora se borran las viejas, fila y archivo.
    for p in old:
        delete_files(repo().delete_photo(p["id"]), cfg())

    return jsonify(repo().get_photo(photo["id"])), 201


@bp.put("/photos/<int:photo_id>")
def update_photo(photo_id):
    if not repo().get_photo(photo_id):
        raise ApiError("foto no encontrada", "not_found", 404)
    body = request.get_json(silent=True) or {}
    if body.get("is_primary"):
        repo().set_primary_photo(photo_id)
    # true sets this photo as the cover of its reprint group, false clears it
    # (back to the best-condition rule); absent leaves it alone.
    if "is_cover" in body:
        repo().set_cover_photo(photo_id, bool(body["is_cover"]))
    return jsonify(repo().get_photo(photo_id))


@bp.delete("/photos/<int:photo_id>")
def delete_photo(photo_id):
    if not repo().get_photo(photo_id):
        raise ApiError("foto no encontrada", "not_found", 404)
    delete_files(repo().delete_photo(photo_id), cfg())
    return jsonify({"deleted": photo_id})
