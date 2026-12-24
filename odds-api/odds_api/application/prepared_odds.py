"""Prepare event responses at collection time, retaining private merge metadata."""

from datetime import datetime
from decimal import Decimal

from odds_api.application.bet_links import bet_link
from odds_api.application.quote_merge import select_public_quotes
from odds_api.domain.college import COLLEGE_LEAGUES, consolidate_rows
from odds_api.domain.models import decimal_odds
from odds_api.domain.sportsbooks import sportsbook_key, sportsbook_title

QUOTE_METADATA_FIELDS = (
    "period",
    "player_id",
    "point",
    "alternate",
    "source_market_id",
    "source_selection_id",
    "price",
    "state",
    "deep_link",
    "app_link",
)
QUOTE_TIMES = ("collected_at", "source_updated_at", "expires_at")
PUBLIC_OUTCOME_FIELDS = ("name", "price", "point", "description")


def time_value(value):
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def wire_time(value):
    value = time_value(value)
    return value.isoformat().replace("+00:00", "Z") if value is not None else None


def stored_event(document):
    return document["_storage"]["event"] if "_storage" in document else document["event"]


def stored_rows(document):
    if "quotes" in document:
        yield from document["quotes"].items()
        return
    for book in document["bookmakers"]:
        for market in book["markets"]:
            for outcome in market["outcomes"]:
                metadata = outcome["_storage"]
                quote = {key: metadata.get(key) for key in QUOTE_METADATA_FIELDS}
                times = outcome.get("freshness", metadata)
                quote.update({key: times[key] for key in QUOTE_TIMES})
                quote.update(
                    event_id=document["id"],
                    book_id=book["_storage"]["id"],
                    market=market["key"],
                    name=outcome["name"],
                    description=outcome.get("description", metadata.get("description")),
                )
                yield (
                    metadata["selection_id"],
                    {
                        "quote": quote,
                        "book_key": book["key"],
                        "book_title": book["title"],
                    },
                )


def quote_is_fresh(quote, now, collected_ttl, source_ttl):
    collected = time_value(quote["collected_at"])
    source = time_value(quote["source_updated_at"])
    expiry = time_value(quote["expires_at"])
    source_valid = (source is None or (now - source).total_seconds() <= source_ttl) and (
        expiry is None or expiry > now
    )
    return (now - collected).total_seconds() <= collected_ttl and source_valid


def response_freshness(now, fresh, stale):
    return {
        "observed_at": now,
        "status": "mixed" if fresh and stale else "stale" if stale else "fresh" if fresh else "unavailable",
        "fresh_outcomes": fresh,
        "stale_outcomes": stale,
        "max_cache_age_seconds": None,
    }


def prepare_document(event, rows):
    """Store the public hierarchy once; private metadata preserves exact quote identities."""
    document = {
        "id": event["id"],
        "sport_key": event["league_key"],
        "sport_title": event["sport_title"],
        "commence_time": wire_time(event["start"]),
        "home_team": event["home"],
        "away_team": event["away"],
        "bookmakers": [],
        "_storage": {"version": 2, "event": event},
    }
    books = {}
    for selection_id, row in rows.items():
        quote = row["quote"]
        book = books.setdefault(
            row["book_key"],
            {
                "key": row["book_key"],
                "title": row["book_title"],
                "last_update": None,
                "markets": {},
                "_storage": {"id": quote["book_id"]},
            },
        )
        market = book["markets"].setdefault(
            quote["market"], {"key": quote["market"], "last_update": None, "outcomes": []}
        )
        source_time = time_value(quote["source_updated_at"])
        if source_time is not None:
            for item in (book, market):
                item["last_update"] = max(filter(None, (item["last_update"], source_time)))
        outcome = {
            "name": quote["name"],
            "price": float(decimal_odds(quote["price"]).quantize(Decimal("0.0001")))
            if quote["price"] is not None
            else None,
        }
        if quote["point"] is not None:
            outcome["point"] = float(quote["point"])
        if quote["description"]:
            outcome["description"] = quote["description"]
        # Keep only fields absent from (or rounded in) the public outcome. The
        # canonical quote can be restored without storing a second full copy.
        metadata = {key: quote.get(key) for key in QUOTE_METADATA_FIELDS}
        metadata["selection_id"] = selection_id
        metadata.update({key: quote[key] for key in QUOTE_TIMES})
        if quote["description"] is not None and "description" not in outcome:
            metadata["description"] = quote["description"]
        outcome["_storage"] = metadata
        market["outcomes"].append(outcome)
    for key in sorted(books):
        book = books[key]
        book["last_update"] = wire_time(book["last_update"])
        book["markets"] = [book["markets"][key] for key in sorted(book["markets"])]
        for market in book["markets"]:
            market["last_update"] = wire_time(market["last_update"])
            market["outcomes"].sort(key=lambda o: (o.get("description", ""), o.get("point", 0), o["name"]))
        document["bookmakers"].append(book)
    return document


def project_response(
    document,
    *,
    now,
    markets,
    bookmakers,
    odds_format,
    start,
    end,
    fresh_only,
    collected_ttl,
    source_ttl,
    props_cache_ttl,
    propline_collected_ttl,
    include_freshness=False,
    include_bet_links=False,
    include_quote_freshness=False,
    bet365_enabled=True,
    bet365_collected_ttl=600,
):
    """Filter prepared JSON without rebuilding domain quotes or grouping prices."""
    payload = {key: value for key, value in document.items() if key not in {"_storage", "bookmakers"}}
    payload["bookmakers"] = []
    fresh_outcomes = stale_outcomes = 0
    if include_freshness:
        payload["freshness"] = response_freshness(wire_time(now), 0, 0)
    event = stored_event(document)
    commence = time_value(event["start"])
    if (
        event["status"] in {"final", "cancelled", "unknown"}
        or (start and commence < start)
        or (end and commence > end)
    ):
        return payload
    candidates = []
    # College player names can require evidence from other markets. Game
    # selections without descriptions cannot depend on that evidence, so avoid
    # constructing and sorting every retained player prop for those requests.
    filter_college_markets = (
        event["league_key"] in COLLEGE_LEAGUES
        and markets is not None
        and not any(
            outcome.get("description", outcome["_storage"].get("description"))
            for book in document["bookmakers"]
            for market in book["markets"]
            if market["key"] in markets
            for outcome in market["outcomes"]
        )
    )
    for stored_book in document["bookmakers"]:
        if stored_book["key"] == "bet365" and not bet365_enabled:
            continue
        # College affiliation resolution needs peer context; professional leagues
        # can discard unrelated books and markets before constructing candidates.
        early_filter = event["league_key"] not in COLLEGE_LEAGUES
        if (
            early_filter
            and bookmakers
            and sportsbook_key(stored_book["key"], stored_book["title"]) not in bookmakers
        ):
            continue
        for market in stored_book["markets"]:
            if (early_filter or filter_college_markets) and markets and market["key"] not in markets:
                continue
            for outcome in market["outcomes"]:
                metadata = outcome["_storage"]
                times = outcome.get("freshness", metadata)
                candidates.append(
                    {
                        "book_key": stored_book["key"],
                        "book_title": stored_book["title"],
                        "outcome": outcome,
                        "quote": {
                            **metadata,
                            **{k: times[k] for k in QUOTE_TIMES},
                            "event_id": document["id"],
                            "market": market["key"],
                            "name": outcome["name"],
                            "description": outcome.get("description", metadata.get("description")),
                        },
                    }
                )
    books = {}
    candidates = consolidate_rows(candidates, {document["id"]: event})
    for row in select_public_quotes(candidates, now, collected_ttl, source_ttl, propline_collected_ttl):
        quote = row["quote"]
        public_key = sportsbook_key(row["book_key"], row["book_title"])
        if (bookmakers and public_key not in bookmakers) or (markets and quote["market"] not in markets):
            continue
        ttl = (
            bet365_collected_ttl
            if row["book_key"] == "bet365"
            else propline_collected_ttl
            if row["book_key"].startswith("propline_")
            else collected_ttl
        )
        fresh = quote_is_fresh(quote, now, ttl, source_ttl)
        if fresh_only and not fresh:
            continue
        book = books.setdefault(
            public_key,
            {
                "key": public_key,
                "title": sportsbook_title(public_key, row["book_title"]),
                "last_update": None,
                "markets": {},
            },
        )
        market = book["markets"].setdefault(
            quote["market"],
            {
                "key": quote["market"],
                "last_update": None,
                "outcomes": [],
            },
        )
        outcome = {key: row["outcome"][key] for key in PUBLIC_OUTCOME_FIELDS if key in row["outcome"]}
        if include_quote_freshness:
            outcome["collected_at"] = wire_time(quote.get("collected_at"))
        if odds_format == "american":
            outcome["price"] = quote["price"]
        if include_bet_links and (link := bet_link(quote, row["book_key"], fresh)):
            outcome["bet_link"] = link
        market["outcomes"].append(outcome)
        if fresh:
            fresh_outcomes += 1
        else:
            stale_outcomes += 1
        source = time_value(quote["source_updated_at"])
        if source is not None:
            for item in (book, market):
                item["last_update"] = max(filter(None, (item["last_update"], source)))
    for key in sorted(books):
        book = books[key]
        book["last_update"] = wire_time(book["last_update"])
        book["markets"] = [book["markets"][key] for key in sorted(book["markets"])]
        for market in book["markets"]:
            market["last_update"] = wire_time(market["last_update"])
            market["outcomes"].sort(key=lambda o: (o.get("description", ""), o.get("point", 0), o["name"]))
        payload["bookmakers"].append(book)
    if include_freshness:
        payload["freshness"] = response_freshness(wire_time(now), fresh_outcomes, stale_outcomes)
    return payload
