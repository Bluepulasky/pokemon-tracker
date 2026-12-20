"""The Pokédex: which Pokémon a card is of, and which ones are held (#116)."""
import pytest

from tombot.config import POKEDEX_MAX, Config
from tombot.services.health import check_pokedex
from tombot.services.pokedex import Pokedex, bundled_species, derive_dex
from tombot.services.repository import PokemonRepo


@pytest.fixture()
def repo(tmp_path):
    r = PokemonRepo(tmp_path / "r.db")
    r.init_db()
    r.upsert_official_set({"id": "s1", "name": "Set Uno", "series": "Base",
                           "printed_total": 100, "total": 100,
                           "release_date": "1999/01/09", "ptcgo_code": "S1",
                           "logo_url": None, "symbol_url": None})
    r.upsert_official_set({"id": "s2", "name": "Set Dos", "series": "Base",
                           "printed_total": 100, "total": 100,
                           "release_date": "2000/01/09", "ptcgo_code": "S2",
                           "logo_url": None, "symbol_url": None})
    return r


def _cards(repo, *cards, supertype="Pokémon"):
    """cards are (id, name); the set is the id's prefix."""
    repo.upsert_cards([{"id": cid, "official_set_id": cid.split("-")[0],
                        "name": name, "number": cid.split("-")[1],
                        "supertype": supertype} for cid, name in cards])


def _own(repo, card_id, **extra):
    return repo.upsert_collection_item({"card_id": card_id, "variant": "normal",
                                        "condition": "M/NM", "language": "en",
                                        **extra})


@pytest.fixture(scope="module")
def dex():
    return Pokedex(bundled_species())


# ------------------------------------------------------------------ the list

def test_the_shipped_list_has_every_species_in_order():
    species = bundled_species()
    assert [s["dex"] for s in species] == list(range(1, 1026))
    assert species[0]["name"] == "Bulbasaur"
    assert species[250] == {"dex": 251, "name": "Celebi", "generation": 2}


# --------------------------------------------------------------- the matcher

@pytest.mark.parametrize("name, number", [
    ("Pikachu", 25),
    ("Dark Crobat", 169),
    ("Light Dragonair", 148),
    ("Shining Magikarp", 129),
    ("Blaine's Growlithe", 58),
    ("Lt. Surge's Raichu", 26),
    ("Mr. Mime", 122),
    ("Sabrina's Mr. Mime", 122),
    ("Mime Jr.", 439),
    ("Nidoran ♀", 29),
    ("Nidoran ♂", 32),
    ("Nidoran M", 32),
    (r"Giovanni's Nidoran \[F\]", 29),
    ("Farfetch'd", 83),
    ("Farfetch’d", 83),
    ("Ho-Oh", 250),
    ("Porygon", 137),
    ("Porygon2", 233),
    ("Unown [A]", 201),
    ("Flabébé", 669),
    ("Charizard ex", 6),
    ("M Gardevoir EX", 282),
    ("MGardevoir EX", 282),
    ("Machop", 66),
    ("Mew", 151),
])
def test_a_card_name_finds_the_pokemon_in_it(dex, name, number):
    assert dex.dex_for(name) == [number]


def test_a_name_with_two_pokemon_returns_both(dex):
    assert dex.dex_for("Pikachu & Zekrom-GX") == [25, 644]


def test_the_same_pokemon_named_twice_is_one(dex):
    assert dex.dex_for("Pikachu and Pikachu") == [25]


@pytest.mark.parametrize("name", ["Professor Oak", "", None, "Mime", "M", "Moak"])
def test_a_name_with_no_pokemon_finds_nothing(dex, name):
    assert dex.dex_for(name) == []


# ----------------------------------------------------------------- deriving

def test_deriving_stores_one_pokemon_per_card(repo):
    _cards(repo, ("s1-1", "Dark Crobat"), ("s1-2", "Pikachu"))

    summary = derive_dex(repo)

    assert repo.dex_by_card() == {"s1-1": 169, "s1-2": 25}
    assert summary == {"cards": 2, "matched": 2, "skipped_multi": 0, "unmatched": []}


def test_a_card_that_is_not_a_pokemon_gets_no_number(repo):
    _cards(repo, ("s1-70", "Clefairy Doll"), supertype="Trainer")
    _cards(repo, ("s1-71", "Pikachu"), supertype=None)

    assert derive_dex(repo)["cards"] == 0
    assert repo.dex_by_card() == {}


def test_a_card_with_two_pokemon_is_skipped_and_not_reported_as_a_problem(repo):
    _cards(repo, ("s1-1", "Pikachu & Zekrom-GX"))

    summary = derive_dex(repo)

    assert summary["skipped_multi"] == 1 and summary["unmatched"] == []
    assert repo.dex_by_card() == {}
    assert check_pokedex(repo) == []


def test_a_pokemon_card_matching_no_species_is_reported(repo):
    _cards(repo, ("s1-1", "Pikachoo"))

    assert derive_dex(repo)["unmatched"] == [{"card_id": "s1-1", "name": "Pikachoo"}]
    [finding] = check_pokedex(repo)
    assert finding["level"] == "warning" and finding["detail"] == ["s1-1 Pikachoo"]


def test_a_number_set_by_hand_is_never_replaced(repo):
    _cards(repo, ("s1-1", "Pikachoo"), ("s1-2", "Raichu"))
    repo.set_manual_dex("s1-1", 25)
    repo.set_manual_dex("s1-2", 25)

    summary = derive_dex(repo)

    assert repo.dex_by_card() == {"s1-1": 25, "s1-2": 25}
    assert summary["matched"] == 2 and summary["unmatched"] == []
    assert check_pokedex(repo) == []


def test_a_renamed_card_does_not_keep_its_old_number(repo):
    _cards(repo, ("s1-1", "Pikachu"))
    derive_dex(repo)

    _cards(repo, ("s1-1", "Raichu"))
    derive_dex(repo)
    assert repo.dex_by_card() == {"s1-1": 26}

    _cards(repo, ("s1-1", "Professor Oak"))
    derive_dex(repo)
    assert repo.dex_by_card() == {}


def test_deriving_some_cards_leaves_the_others_alone(repo):
    _cards(repo, ("s1-1", "Pikachu"), ("s1-2", "Raichu"))
    derive_dex(repo)
    repo._all("UPDATE card_dex SET dex = 1 WHERE card_id = 's1-2'")

    derive_dex(repo, ["s1-1"])

    assert repo.dex_by_card() == {"s1-1": 25, "s1-2": 1}


def test_importing_the_cards_again_keeps_their_numbers(repo):
    _cards(repo, ("s1-1", "Pikachoo"))
    repo.set_manual_dex("s1-1", 25)

    _cards(repo, ("s1-1", "Pikachoo"))

    assert repo.dex_by_card() == {"s1-1": 25}


def test_a_database_from_before_the_pokedex_fills_itself_in_on_start(repo):
    _cards(repo, ("s1-1", "Pikachu"))
    assert repo.dex_by_card() == {}

    repo.init_db()

    assert repo.dex_by_card() == {"s1-1": 25}


def test_applying_card_meta_that_names_the_supertype_gives_the_card_its_number(repo):
    from tombot.services.card_meta import apply_fixes
    _cards(repo, ("s1-1", "Pikachu"), supertype=None)

    apply_fixes(repo, [{"card_id": "s1-1", "supertype": "Pokémon", "line": 2}])

    assert repo.dex_by_card() == {"s1-1": 25}


# -------------------------------------------------------- the dashboard count

def test_unique_pokemon_counts_a_species_once_however_many_cards_of_it(repo):
    _cards(repo, ("s1-1", "Pikachu"), ("s2-1", "Dark Pikachu"), ("s1-2", "Raichu"),
           ("s1-3", "Mew"))
    derive_dex(repo)
    _own(repo, "s1-1")
    _own(repo, "s2-1")
    _own(repo, "s1-2")

    totals = repo.collection_totals()

    assert totals["unique_pokemon"] == 2
    assert totals["unique_pokemon_target"] == POKEDEX_MAX


def test_a_pokemon_past_the_cap_does_not_count(repo):
    _cards(repo, ("s1-1", "Celebi"), ("s1-2", "Treecko"))
    derive_dex(repo)
    _own(repo, "s1-1")
    _own(repo, "s1-2")

    assert repo.collection_totals()["unique_pokemon"] == 1
    assert repo.collection_totals(max_dex=252)["unique_pokemon"] == 2
    assert repo.collection_totals(max_dex=252)["unique_pokemon_target"] == 252


# -------------------------------------------------------------- the endpoint

@pytest.fixture()
def client(tmp_path, monkeypatch):
    for attr, value in (("DB_PATH", tmp_path / "a.db"), ("DATA_DIR", tmp_path),
                        ("MEDIA_DIR", tmp_path / "m"),
                        ("CATALOG_IMG_DIR", tmp_path / "m" / "c"),
                        ("COLLECTION_IMG_DIR", tmp_path / "m" / "i"),
                        ("THUMB_DIR", tmp_path / "m" / "t")):
        monkeypatch.setattr(Config, attr, value)
    r = PokemonRepo(Config.DB_PATH)
    r.init_db()
    for sid, name, released in (("s1", "Set Uno", "1999/01/09"),
                                ("s2", "Set Dos", "2000/01/09")):
        r.upsert_official_set({"id": sid, "name": name, "series": "Base",
                               "printed_total": 100, "total": 100,
                               "release_date": released, "ptcgo_code": sid,
                               "logo_url": None, "symbol_url": None})
    from tombot import create_app
    app = create_app(Config)
    return app.test_client(), r


def test_the_pokedex_lists_every_species_up_to_the_cap_in_order(client):
    http, _ = client

    body = http.get("/api/pokedex").get_json()

    assert body["max_dex"] == POKEDEX_MAX and body["owned"] == 0
    assert [p["dex"] for p in body["data"]] == list(range(1, POKEDEX_MAX + 1))
    assert body["data"][24]["name"] == "Pikachu"
    assert all(p["copies"] == [] for p in body["data"])


def test_a_species_carries_every_copy_held_of_it_in_set_order(client):
    http, repo = client
    _cards(repo, ("s2-1", "Dark Pikachu"), ("s1-1", "Pikachu"), ("s1-2", "Raichu"),
           ("s1-9", "Treecko"))
    derive_dex(repo)
    _own(repo, "s2-1")
    _own(repo, "s1-1")
    _own(repo, "s1-1", condition="PL")
    _own(repo, "s1-9")

    body = http.get("/api/pokedex").get_json()

    pikachu = body["data"][24]
    assert [(c["card_id"], c["condition"]) for c in pikachu["copies"]] == [
        ("s1-1", "M/NM"), ("s1-1", "PL"), ("s2-1", "M/NM")]
    assert all("value" in c and c["set_name"] for c in pikachu["copies"])
    assert body["data"][25]["copies"] == []          # Raichu: in the catalogue, not held
    assert body["owned"] == 1                        # Treecko is past the cap


def test_the_dashboard_shows_the_same_count_as_the_pokedex(client):
    http, repo = client
    _cards(repo, ("s1-1", "Pikachu"), ("s2-1", "Dark Pikachu"), ("s1-2", "Raichu"))
    derive_dex(repo)
    for cid in ("s1-1", "s2-1", "s1-2"):
        _own(repo, cid)

    dash = http.get("/api/dashboard").get_json()
    dex = http.get("/api/pokedex").get_json()

    assert dash["unique_pokemon"] == dex["owned"] == 2
    assert dash["unique_pokemon_target"] == dex["max_dex"]


def test_deriving_from_maintenance_returns_the_cards_to_fix_by_hand(client):
    http, repo = client
    _cards(repo, ("s1-1", "Pikachu"), ("s1-2", "Pikachoo"))

    body = http.post("/api/maintenance/pokedex/derive").get_json()

    assert body["matched"] == 1
    assert body["unmatched"] == [{"card_id": "s1-2", "name": "Pikachoo"}]
    assert repo.dex_by_card() == {"s1-1": 25}
