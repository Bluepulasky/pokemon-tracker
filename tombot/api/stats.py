from flask import Blueprint, jsonify

from . import repo, svc

bp = Blueprint("stats", __name__, url_prefix="/api")


@bp.get("/dashboard")
def dashboard():
    """The full dashboard payload in one response."""
    r = repo()
    totals = r.collection_totals()
    progress = r.set_progress()
    for p in progress:
        target = p.get("target") or 0
        owned = p.get("owned") or 0
        p["completion_pct"] = round(100.0 * owned / target, 1) if target else 0.0
        p["missing"] = target - owned
        # Copy progress is a separate question: you can hold every card in a set
        # and still be short of the copies you want.
        held, want = p.get("copies_held") or 0, p.get("copies_target") or 0
        p["copies_pct"] = round(100.0 * held / want, 1) if want else 0.0
        p["copies_missing"] = max(0, want - held)

    target_total = sum(p.get("target") or 0 for p in progress)
    owned_total = sum(p.get("owned") or 0 for p in progress)
    complete_total = sum(p.get("complete") or 0 for p in progress)
    copies_held = sum(p.get("copies_held") or 0 for p in progress)
    copies_target = sum(p.get("copies_target") or 0 for p in progress)
    value = svc("pricing").value_collection()
    official_of = {r["id"]: r["official_id"] for r in r._all(
        "SELECT id, json_extract(rules_json, '$.include_sets[0]') AS official_id "
        "FROM collection_sets")}
    by_set = value.get("by_official_set", {})
    for p in progress:
        oid = official_of.get(p["id"])
        p["value_eur"] = by_set.get(oid, 0.0) if oid else None

    # A set holding every card has its own row (#109). Left in "most complete"
    # it would sit at the top for good, and a few of them fill the row and push
    # out the sets still being worked on.
    completed = [p for p in progress if p["target"] and p["missing"] <= 0]
    in_progress = [p for p in progress if not (p["target"] and p["missing"] <= 0)]
    by_completion = sorted(in_progress, key=lambda p: p["completion_pct"], reverse=True)
    by_missing = sorted(in_progress, key=lambda p: p["missing"], reverse=True)

    return jsonify({
        "unique_cards": totals["unique_cards"],
        "physical_cards": totals["physical_cards"],
        "unique_pokemon": totals["unique_pokemon"],
        "unique_pokemon_target": totals["unique_pokemon_target"],
        "sets_total": len(progress),
        "sets_complete": len(completed),
        # Unique completion: do I have the card at all.
        "completion_pct": round(100.0 * owned_total / target_total, 1) if target_total else 0.0,
        # Copy completion: do I have as many as I set out to.
        "copies_pct": round(100.0 * copies_held / copies_target, 1) if copies_target else 0.0,
        "copies_held": copies_held,
        "copies_target": copies_target,
        "complete_cards": complete_total,
        "target_cards": target_total,
        "owned_cards": owned_total,
        "value": value,
        "sets": progress,
        "completed": completed,
        "most_complete": by_completion[:5],
        "most_missing": by_missing[:5],
        "top_value": _top_value(),
        # The date of the newest price, not of the last click (#114).
        "last_price_refresh": _date(r.latest_market_price_at()),
    })


def _date(stamp: str | None) -> str | None:
    return stamp[:10] if stamp else None


def _top_value(limit: int = 20):
    r = repo()
    pricing = svc("pricing")
    mods = r.get_modifiers()

    valued = []
    page = 1
    while True:
        rows, total = r.list_collection(page=page, page_size=500, group=False)
        if not rows:
            break
        for row in rows:
            est = pricing.estimate_row(row, mods)
            if est["unit"] is not None:
                valued.append({
                    "card_id": row["card_id"], "name": row["name"],
                    "number": row["number"], "set_name": row.get("set_name"),
                    "variant": row["variant"], "condition": row["condition"],
                    "quantity": row.get("quantity"),
                    "value": est["unit"],
                })
        if page * 500 >= total:
            break
        page += 1

    return sorted(valued, key=lambda v: v["value"], reverse=True)[:limit]

@bp.get("/stats/history")
def history():
    """Collection evolution. Comes from snapshots, because current
    state cannot answer 'how many did I own in March'."""
    return jsonify({"data": list(reversed(repo().list_snapshots()))})
