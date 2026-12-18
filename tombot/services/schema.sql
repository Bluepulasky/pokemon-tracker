-- TOMBOT POKEMON TRACKER — schema
-- Every connection must set foreign_keys=ON (SQLite defaults it OFF).

PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------------------
-- CATALOG  (external source of truth; safe to overwrite on re-import)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS official_sets (
    id             TEXT PRIMARY KEY,          -- 'base1'
    name           TEXT NOT NULL,             -- 'Base'
    series         TEXT,                      -- 'Base'
    printed_total  INTEGER,
    total          INTEGER,
    release_date   TEXT,                      -- 'YYYY/MM/DD' from source
    ptcgo_code     TEXT,
    logo_url       TEXT,
    symbol_url     TEXT,
    source         TEXT NOT NULL DEFAULT 'tcggo',
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS cards (
    id               TEXT PRIMARY KEY,        -- 'base1-4'
    official_set_id  TEXT NOT NULL REFERENCES official_sets(id) ON DELETE CASCADE,
    name             TEXT NOT NULL,
    name_key         TEXT,                    -- name reduced for matching: 'pokemoncenter' (#102)
    number           TEXT NOT NULL,           -- '4', 'H12', 'SH1' — string on purpose
    number_sort      REAL,                    -- derived; lexical sort puts #10 before #2
    rarity           TEXT,
    supertype        TEXT,                    -- Pokémon / Trainer / Energy
    subtypes_json    TEXT,
    types_json       TEXT,
    artist           TEXT,
    image_small_url  TEXT,
    image_large_url  TEXT,
    image_local      TEXT,                    -- cached path under media/catalog
    external_ids_json TEXT,                   -- {"pokemontcgio": "...", "cardmarket_url": "..."}
    source           TEXT NOT NULL DEFAULT 'tcggo',
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_cards_set    ON cards(official_set_id, number_sort);
CREATE INDEX IF NOT EXISTS idx_cards_name   ON cards(name);
CREATE INDEX IF NOT EXISTS idx_cards_name_key ON cards(name_key, artist);
CREATE INDEX IF NOT EXISTS idx_cards_rarity ON cards(rarity);

-- ---------------------------------------------------------------------------
-- PERSONAL SETS  (user-owned; a catalog re-import must never touch these)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS collection_sets (
    id           TEXT PRIMARY KEY,            -- 'base-set', 'jungle-no-holos'
    name         TEXT NOT NULL,
    description  TEXT,
    group_name   TEXT,                        -- 'Gen1' / 'Gen 2' / 'Gen 3'
    position     INTEGER NOT NULL DEFAULT 0,
    rules_json   TEXT,                        -- declarative rule
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Sets hidden from the collection. The set stays fully imported — its cards,
-- products and goal are untouched — it just drops off the Sets page and out of
-- the completion totals, for sets added by accident or while testing. A row
-- here means hidden; un-hiding is deleting it (done from Mantenimiento). It is
-- its own table on purpose: a new column would not appear on an already-created
-- database, but this CREATE ... IF NOT EXISTS does — so it ships without a
-- migration and without recreating anything.
CREATE TABLE IF NOT EXISTS set_hidden (
    set_id     TEXT PRIMARY KEY REFERENCES collection_sets(id) ON DELETE CASCADE,
    hidden_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Loose completion (experimental): a row here means "any owned printing of a
-- card counts toward this set's copy of it" — a Jungle Pikachu you hold fills
-- the Base Set Pikachu slot. Off (no row) is the strict default, where only the
-- set's own printing counts. Its own table for the same reason as set_hidden:
-- ships as CREATE ... IF NOT EXISTS, no migration.
CREATE TABLE IF NOT EXISTS set_loose_completion (
    set_id     TEXT PRIMARY KEY REFERENCES collection_sets(id) ON DELETE CASCADE,
    set_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

-- A slot is ONE completion target. Owning any member card completes it.
-- This is what lets reprints/variants collapse to a single logical card.
CREATE TABLE IF NOT EXISTS set_slots (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    set_id          TEXT NOT NULL REFERENCES collection_sets(id) ON DELETE CASCADE,
    position        INTEGER NOT NULL,
    label           TEXT,                     -- display name; defaults to primary card name
    display_card_id TEXT REFERENCES cards(id) ON DELETE SET NULL,
    source          TEXT NOT NULL DEFAULT 'rule',   -- 'rule' | 'manual'
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_slots_set ON set_slots(set_id, position);

CREATE TABLE IF NOT EXISTS set_slot_cards (
    slot_id  INTEGER NOT NULL REFERENCES set_slots(id) ON DELETE CASCADE,
    card_id  TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    set_id   TEXT NOT NULL REFERENCES collection_sets(id) ON DELETE CASCADE,  -- denormalised
    PRIMARY KEY (slot_id, card_id)
);

-- A catalog card may belong to at most one slot within a given personal set.
CREATE UNIQUE INDEX IF NOT EXISTS idx_slotcards_unique ON set_slot_cards(set_id, card_id);
CREATE INDEX IF NOT EXISTS idx_slotcards_card ON set_slot_cards(card_id);

-- Catalog printings of one logical card.
--
-- pokemontcg.io exposes no reprint relationship, and no name/number heuristic
-- reconstructs one reliably: Jynx #31 exists in Base Set and Neo Revelation as
-- entirely different cards. So groups come from two sources, recorded in
-- `source` so the weaker one can be told apart and overridden:
--
--   'slot'   the user grouped these cards in a personal set slot. Authoritative
--            -- it is a direct statement that they are the same logical card.
--   'auto'   the importer matched name + number + supertype. A hint only.
--   'manual' entered by hand.
--
-- print_group is the card_id of the earliest-released member, so it is stable
-- across re-imports.
CREATE TABLE IF NOT EXISTS card_printings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    print_group     TEXT NOT NULL,
    card_id         TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    official_set_id TEXT NOT NULL REFERENCES official_sets(id) ON DELETE CASCADE,
    is_reprint      INTEGER NOT NULL DEFAULT 0,
    display_name    TEXT,
    -- Physical variants this edition can come in, as a JSON list. Derived from
    -- the set era and the card's rarity: a WOTC holo rare exists as 1st Edition,
    -- Shadowless and Unlimited, a modern card does not.
    variants_json   TEXT,
    source          TEXT NOT NULL DEFAULT 'auto',
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (print_group, card_id)
);

CREATE INDEX IF NOT EXISTS idx_printings_card  ON card_printings(card_id);
CREATE INDEX IF NOT EXISTS idx_printings_group ON card_printings(print_group);

-- ---------------------------------------------------------------------------
-- COLLECTION  (user-owned; the source of truth on what is physically held)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS collection_items (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id    TEXT NOT NULL REFERENCES cards(id) ON DELETE RESTRICT,
    variant    TEXT NOT NULL DEFAULT 'normal',   -- normal|holo|reverse|first_edition|shadowless|other
    condition  TEXT NOT NULL DEFAULT 'M/NM',     -- see config.CONDITIONS
    language   TEXT NOT NULL DEFAULT 'es',       -- es|en|pt|other
    quantity   INTEGER NOT NULL DEFAULT 1 CHECK (quantity > 0),
    -- Which catalog printing this physical card is. Nullable: most cards exist
    -- in one printing, and card_id already identifies it.
    printing_id INTEGER REFERENCES card_printings(id) ON DELETE SET NULL,
    -- The Cardmarket product this row IS. Chosen in the modal from the real
    -- version list, so pricing becomes a lookup rather than a guess: no
    -- variant to translate, no printing to resolve, no field to pick.
    market_product_id INTEGER,
    notes      TEXT,
    first_edition INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    -- Without this, two rows of the same combination silently double the physical count.
    UNIQUE (card_id, variant, condition, language)
);

CREATE INDEX IF NOT EXISTS idx_items_card ON collection_items(card_id);

-- N photos per item. The spec's single image column could not
-- satisfy "one photo per variant, swipe through them in the modal".
CREATE TABLE IF NOT EXISTS collection_photos (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id        INTEGER NOT NULL REFERENCES collection_items(id) ON DELETE CASCADE,
    filename       TEXT NOT NULL,             -- under media/collection/
    thumb_filename TEXT,                      -- under media/thumbs/
    width          INTEGER,
    height         INTEGER,
    bytes          INTEGER,
    is_primary     INTEGER NOT NULL DEFAULT 0,
    -- The photo that represents the card's whole reprint group in a grid,
    -- chosen by hand. Overrides the best-condition rule in _attach_group and
    -- best_photos_for_cards; 0 everywhere means "automatic". Added by
    -- init_db's ALTER TABLE on a database from before it.
    is_cover       INTEGER NOT NULL DEFAULT 0,
    position       INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_photos_item ON collection_photos(item_id, position);
-- At most one primary photo per item. init_db demotes any extras before this
-- index is created, so it also applies to a database that already has some.
CREATE UNIQUE INDEX IF NOT EXISTS idx_photos_one_primary
    ON collection_photos(item_id) WHERE is_primary = 1;
-- At most one cover per item. set_cover_photo also clears the flag across
-- the item's reprint group, which the index cannot express.
CREATE UNIQUE INDEX IF NOT EXISTS idx_photos_one_cover
    ON collection_photos(item_id) WHERE is_cover = 1;

-- Hall of Fame rank, 0-8, per logical card.
--
-- Deliberately its own table rather than a column on cards: the rank is the
-- user's judgement and must survive a catalog re-import, which overwrites
-- everything in `cards`.
--
-- It is keyed by card and NOT by collection row. The rank answers "how much do I
-- like this card", which has nothing to do with which physical copy is in hand —
-- ranking the holo and the non-holo Ninetales separately is busywork that says
-- the same thing twice.
CREATE TABLE IF NOT EXISTS card_ratings (
    card_id    TEXT PRIMARY KEY REFERENCES cards(id) ON DELETE CASCADE,
    rating     INTEGER NOT NULL CHECK (rating BETWEEN 0 AND 8),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_card_ratings_rating ON card_ratings(rating);

-- How many copies of a card count as "done".
--
-- Its own table for the same reason as card_ratings: it is the user's intent, not
-- catalog data, so a re-import must not touch it. Absent means 1, so the default
-- costs no rows and behaves exactly as before this existed.
CREATE TABLE IF NOT EXISTS card_targets (
    card_id    TEXT PRIMARY KEY REFERENCES cards(id) ON DELETE CASCADE,
    target     INTEGER NOT NULL CHECK (target >= 1),
    note       TEXT,                          -- free text: which printing to chase, etc. (#94)
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ---------------------------------------------------------------------------
-- PRICES
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS price_cache (
    card_id     TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    variant     TEXT NOT NULL DEFAULT 'normal',
    source      TEXT NOT NULL DEFAULT 'cardmarket',
    currency    TEXT NOT NULL DEFAULT 'EUR',
    price       REAL,                         -- the chosen basis (see config PRICE_BASIS)
    price_low   REAL,
    price_trend REAL,
    price_avg30 REAL,
    raw_json    TEXT,                         -- full upstream payload, for later re-derivation
    -- Which printing this price describes, e.g. 'holo:shadowless'. Recorded so a
    -- price can be traced back to the exact print run rather than guessed at.
    variant_key TEXT,
    market_product_id INTEGER,
    updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (card_id, variant, source)
);

-- Every price we were quoted, from every provider and every market.
--
-- price_cache holds the ONE number a card is valued at. This holds all the
-- others, because a single number hides the thing that matters: when two
-- providers quoting the SAME market disagree by 4x, one of them is describing
-- a different card. Keeping the quotes is what makes that visible instead of
-- silently averaging into a number that is wrong in a plausible way.
-- Requests spent against a metered API, per UTC day.
--
-- Persisted rather than held in memory: a restart must not hand back a fresh
-- allowance, because the allowance is what keeps the card from being billed.
-- Which tcggo episode a set is, resolved once and kept.
--
-- Set filtering is the only reliable way to reach every printing of a card:
-- card numbers are stored inconsistently upstream ("BS 4" in Base Set, 19 in
-- Jungle), so a number filter silently drops versions. Looking the episode up
-- costs a request, so it is looked up once.
-- Every Cardmarket product in a set we care about, imported in bulk.
--
-- Asking per card is what made the allowance the bottleneck: registering 150
-- cards cost 150 requests, for products that all live in sets a handful of
-- requests could have fetched whole. A set comes back 100 products at a time,
-- so Base Set is four requests. After that the picker and the prices are
-- local, and adding a card costs nothing.
-- Sets the source knows about, remembered as we come across them.
--
-- Not fetched in bulk: the episode list pages twenty at a time and ignores a
-- larger page size, so caching all of them costs about twenty requests to
-- answer a question nobody asked. Searching costs one, and every set seen is
-- kept, so the list fills in as it gets used.
CREATE TABLE IF NOT EXISTS market_episodes (
    episode_id   INTEGER PRIMARY KEY,
    code         TEXT,
    name         TEXT NOT NULL,
    slug         TEXT,
    released_at  TEXT,
    logo         TEXT,
    cards_total  INTEGER,
    -- How many Cardmarket products tcggo holds for this set, from its own
    -- `prices.cardmarket.total`. NOT the same as cards_total, and that is the
    -- point (#75): tcggo lists "Celebrations: Classic Collection" as 25 cards
    -- and 0 products, because those 25 cards are filed under Celebrations
    -- itself. Importing it fetches nothing and costs a request to find out.
    -- NULL means we have not been told — which is not the same as zero, so an
    -- unknown set stays offered rather than being hidden on a guess.
    products_total INTEGER,
    seen_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- One row per PRINTING, not per Cardmarket product (#68).
--
-- This was keyed on Cardmarket's own product id, which cannot hold the data:
-- tcggo returns the same cardmarket_id for genuinely different print runs
-- (Base Set Charizard comes back as "1st Edition Shadowless" at 50,000 EUR and
-- "Shadowless" at 2,000 EUR, both stamped 660224), and sends no id at all on
-- others (31 Base Set printings, and the 11 Base Set 2 cards that were missing
-- from the catalogue entirely). Keyed that way, Base Set stored 193 of the 307
-- printings tcggo sends and there was nowhere to put the rest.
--
-- The identity of a printing is where it sits: which set, which card, which
-- print run. Note the key is card_id and not `code`: an episode can file two
-- different cards under one code — Celebrations has Reshiram and Blastoise both
-- at "CEL 2", both with no version — and resolve_collisions is what has already
-- given those their own card ids. Cardmarket's id is kept as an attribute,
-- nullable, because it is what the buy link and the price lookup need; it is
-- not what the row IS.
CREATE TABLE IF NOT EXISTS market_products (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,  -- our own printing id
    cardmarket_id INTEGER,                -- Cardmarket's id: nullable, NOT unique
    episode_id    INTEGER NOT NULL,
    card_id     TEXT NOT NULL DEFAULT '', -- the card these are versions of; half the
                                          -- key, so never NULL (see version below)
    code        TEXT,                    -- "BS 4"
    number      TEXT,
    name        TEXT,
    version     TEXT NOT NULL DEFAULT '', -- "Unlimited", "Shadowless", ... ('' when absent,
                                          -- never NULL: SQLite treats NULLs as distinct and
                                          -- the uniqueness below would stop holding)
    rarity      TEXT,
    currency    TEXT NOT NULL DEFAULT 'EUR',
    price       REAL,
    price_low   REAL,
    price_avg30 REAL,
    price_avg7  REAL,
    available   INTEGER,
    image       TEXT,
    market_url  TEXT,
    artist      TEXT,                    -- illustrator; part of the reprint key
    supertype   TEXT,                    -- Pokémon / Trainer / Energy (the type filter)
    updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
    -- What a printing IS. Re-importing a set updates these rows in place.
    UNIQUE (episode_id, card_id, version)
);

CREATE INDEX IF NOT EXISTS idx_market_products_episode
    ON market_products(episode_id, code);
CREATE INDEX IF NOT EXISTS idx_market_products_cardmarket
    ON market_products(cardmarket_id);

CREATE TABLE IF NOT EXISTS set_episodes (
    official_set_id TEXT PRIMARY KEY REFERENCES official_sets(id) ON DELETE CASCADE,
    episode_id      INTEGER NOT NULL,
    episode_name    TEXT,
    episode_code    TEXT,
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- One row per request actually sent, so the allowance can be counted over a
-- rolling window rather than a calendar day.
--
-- A per-day counter looks obedient and still overspends: the whole allowance
-- at 23:00 and the whole allowance again at 01:00 is twice the cap inside two
-- hours. RapidAPI reports usage as "Aug 27 - Aug 28", not per midnight, so a
-- calendar day was measuring the wrong thing.
CREATE TABLE IF NOT EXISTS api_requests (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    sent_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_api_requests_window
    ON api_requests(provider, sent_at);

CREATE TABLE IF NOT EXISTS api_budget (
    provider TEXT NOT NULL,
    day      TEXT NOT NULL,              -- YYYY-MM-DD, UTC
    count    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (provider, day)
);

CREATE TABLE IF NOT EXISTS price_quotes (
    card_id     TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    variant     TEXT NOT NULL DEFAULT 'normal',
    provider    TEXT NOT NULL,               -- who told us: tcgdex | pokemontcgio
    market      TEXT NOT NULL,               -- which market: cardmarket | tcgplayer
    printing    TEXT NOT NULL DEFAULT '',    -- print run, e.g. 'holo:shadowless'
    currency    TEXT NOT NULL,
    price       REAL,                        -- the headline number for this quote
    price_low   REAL,
    price_mid   REAL,
    price_high  REAL,
    price_trend REAL,
    price_avg30 REAL,
    product_id  INTEGER,                     -- the market's own product id
    -- 0 when this quote cannot be trusted, with the reason in distrust_reason.
    trusted     INTEGER NOT NULL DEFAULT 1,
    distrust_reason TEXT,
    updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (card_id, variant, provider, market, printing)
);

CREATE INDEX IF NOT EXISTS idx_price_quotes_card ON price_quotes(card_id, variant);

CREATE TABLE IF NOT EXISTS price_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id     TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    variant     TEXT NOT NULL DEFAULT 'normal',
    source      TEXT NOT NULL DEFAULT 'cardmarket',
    currency    TEXT NOT NULL DEFAULT 'EUR',
    price       REAL,
    captured_on TEXT NOT NULL,                -- 'YYYY-MM-DD', one row per day max
    UNIQUE (card_id, variant, source, captured_on)
);

CREATE INDEX IF NOT EXISTS idx_pricehist_card ON price_history(card_id, captured_on);

-- Condition price multipliers. No source prices by condition, so the value of a
-- played card is the near-mint product price scaled by an editable, local factor
-- (M/NM 1.00, down to PO). The `kind` column is kept general, but only
-- 'condition' is seeded, read and edited today.
CREATE TABLE IF NOT EXISTS price_modifiers (
    kind       TEXT NOT NULL,                 -- 'condition'
    key        TEXT NOT NULL,
    multiplier REAL NOT NULL DEFAULT 1.0,
    PRIMARY KEY (kind, key)
);

-- ---------------------------------------------------------------------------
-- HISTORY  (current state cannot answer "how many did I own in March" — §2.6)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS collection_snapshots (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_on    TEXT NOT NULL UNIQUE,      -- 'YYYY-MM-DD'
    unique_cards   INTEGER NOT NULL DEFAULT 0,
    physical_cards INTEGER NOT NULL DEFAULT 0,
    sets_total     INTEGER NOT NULL DEFAULT 0,
    sets_complete  INTEGER NOT NULL DEFAULT 0,
    completion_pct REAL NOT NULL DEFAULT 0,
    value_eur      REAL NOT NULL DEFAULT 0,
    breakdown_json TEXT,                      -- per-set detail
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS app_meta (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ---------------------------------------------------------------------------
-- POKÉDEX  (which Pokémon a card is of — #116)
-- ---------------------------------------------------------------------------

-- Every species, seeded from tombot/data/species.csv. Loaded whole even though
-- the app shows only up to POKEDEX_MAX, so raising that is a one-line change.
CREATE TABLE IF NOT EXISTS species (
    dex        INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    generation INTEGER
);

-- One card, one Pokémon. Its own table rather than a column on cards so that a
-- re-import, which rewrites cards, cannot lose it. A card naming more than one
-- Pokémon (Tag Team and the like) has no row.
CREATE TABLE IF NOT EXISTS card_dex (
    card_id TEXT PRIMARY KEY REFERENCES cards(id) ON DELETE CASCADE,
    dex     INTEGER NOT NULL REFERENCES species(dex),
    source  TEXT NOT NULL DEFAULT 'auto'      -- 'auto' | 'manual'; manual is never overwritten
);
CREATE INDEX IF NOT EXISTS idx_card_dex_dex ON card_dex(dex);
