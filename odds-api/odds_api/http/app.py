import hmac
import json
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, Security
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader, APIKeyQuery
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from odds_api.application.services import OddsQueryService, QueryError
from odds_api.http.schemas import (
    ErrorResponse,
    EventResponse,
    HealthResponse,
    OddsResponse,
    SportResponse,
    StatusResponse,
    ValidationErrorResponse,
)
from odds_api.infrastructure.bet365_ingestion import MAX_CAPTURE_BYTES, Capture, ingest_capture
from odds_api.infrastructure.clock import SystemClock
from odds_api.infrastructure.config import Settings
from odds_api.infrastructure.normalization import BET_NAMES, PERIOD_NAMES
from odds_api.infrastructure.propline_normalization import public_markets
from odds_api.infrastructure.storage import create_repository
from scripts.organize_bet365_league_dump import NHL_NATIVE_MARKETS

header_key = APIKeyHeader(name="X-API-Key", auto_error=False)
query_key = APIKeyQuery(name="apiKey", auto_error=False)
ERRORS = {
    401: {"model": ErrorResponse, "description": "Missing or invalid product API key"},
    404: {"model": ErrorResponse, "description": "Unknown sport or event"},
    422: {
        "model": ValidationErrorResponse,
        "description": "Invalid format, time bounds, or unsupported filter",
    },
    503: {"model": ErrorResponse, "description": "Internal dependency unavailable"},
}


def create_app(settings=None, repository=None, clock=None):
    settings, clock = settings or Settings(), clock or SystemClock()

    @asynccontextmanager
    async def lifespan(app):
        if not settings.api_keys.get_secret_value().strip():
            raise RuntimeError("Set API_KEYS to one or more comma-separated product keys")
        app.state.repository = repository or create_repository(settings, clock)
        bases = set(BET_NAMES.values()) | set(settings.unabated_bet_type_map.values())
        periods = set(PERIOD_NAMES.values()) | set(settings.unabated_period_map.values())
        markets = {
            base + alt + suffix
            for base in bases
            for alt in ("", "_alternate")
            for suffix in ("", *("_" + p for p in periods if p != "full"))
        }
        markets.update(public_markets())
        markets.add("totals")
        markets.update(definition[1] for definition in NHL_NATIVE_MARKETS.values())
        app.state.query = OddsQueryService(
            app.state.repository,
            clock,
            settings.collected_ttl,
            settings.source_ttl,
            markets,
            settings.props_cache_ttl,
            settings.bet365_max_age,
            settings.propline_collected_ttl,
            settings.bet365_enabled,
        )
        yield
        if repository is None:
            app.state.repository.close()

    app = FastAPI(
        title="In-House Odds API",
        version="1.0.0",
        description="Persisted sportsbook moneylines and player props, including Bet365. Auth uses your product key. "
        "Source timestamps can be null. See /v1/status for collection freshness.",
        lifespan=lifespan,
    )

    @app.exception_handler(RedisError)
    @app.exception_handler(SQLAlchemyError)
    async def database_error(_, error):
        return JSONResponse(status_code=503, content={"detail": "Database temporarily unavailable"})

    @app.exception_handler(QueryError)
    async def query_error(_, error):
        return JSONResponse(status_code=error.status, content={"detail": str(error)})

    async def authenticate(
        header: str | None = Security(header_key), query: str | None = Security(query_key)
    ):
        supplied = header or query or ""
        keys = [k.strip() for k in settings.api_keys.get_secret_value().split(",") if k.strip()]
        if not supplied or not any(hmac.compare_digest(supplied.encode(), k.encode()) for k in keys):
            raise HTTPException(401, "Missing or invalid product API key")

    def queries(request: Request):
        return request.app.state.query

    async def authenticate_collector(request: Request):
        expected = settings.bet365_ingest_key.get_secret_value()
        supplied = request.headers.get("X-Collector-Key", "")
        if not expected or not supplied or not hmac.compare_digest(supplied.encode(), expected.encode()):
            raise HTTPException(401, "Missing or invalid collector key")
        if not settings.bet365_enabled:
            raise HTTPException(503, "Bet365 ingestion is disabled")

    @app.post("/v1/ingest/bet365", dependencies=[Depends(authenticate_collector)], tags=["Collection"])
    async def bet365_ingest(request: Request):
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_CAPTURE_BYTES:
                raise HTTPException(413, "Capture is too large")
        try:
            capture = Capture.model_validate_json(body)
            return await run_in_threadpool(
                ingest_capture, capture, request.app.state.repository, settings, clock.now()
            )
        except (ValueError, KeyError, TypeError, OverflowError, ZeroDivisionError):
            raise HTTPException(422, "Invalid Bet365 capture") from None

    def make_filters(default_markets):
        def filters(
            request: Request,
            markets: Annotated[
                str,
                Query(
                    description="Comma-separated public market keys, or all_props for every supported player prop"
                ),
            ] = default_markets,
            bookmakers: Annotated[
                str | None, Query(description="Stable sportsbook keys, e.g. draftkings or bet365")
            ] = None,
            oddsFormat: Annotated[
                Literal["american", "decimal"], Query(description="Output price format")
            ] = "decimal",
            commenceTimeFrom: Annotated[
                datetime | None, Query(description="Inclusive ISO 8601 time with UTC offset")
            ] = None,
            commenceTimeTo: Annotated[
                datetime | None, Query(description="Inclusive ISO 8601 time with UTC offset")
            ] = None,
            freshOnly: Annotated[
                bool,
                Query(
                    description="Return only quotes within collection, source, and expiry freshness limits"
                ),
            ] = False,
            includeBetLinks: Annotated[
                bool, Query(description="Include fresh selection URLs and provider IDs for link generation")
            ] = False,
            includeQuoteFreshness: Annotated[
                bool, Query(description="Include each outcome's collection time")
            ] = False,
        ):
            allowed = {
                "markets",
                "bookmakers",
                "oddsFormat",
                "commenceTimeFrom",
                "commenceTimeTo",
                "apiKey",
                "freshOnly",
                "includeBetLinks",
                "includeQuoteFreshness",
            }
            if set(request.query_params) - allowed:
                raise QueryError("Unsupported query parameter")
            return {
                "markets": markets,
                "bookmakers": bookmakers,
                "odds_format": oddsFormat,
                "start": commenceTimeFrom,
                "end": commenceTimeTo,
                "fresh_only": freshOnly,
                "include_bet_links": includeBetLinks,
                "include_quote_freshness": includeQuoteFreshness,
            }

        return filters

    filters = make_filters("h2h")
    props_filters = make_filters("all_props")

    def freshness(response: Response):
        response.headers["X-Odds-Retention"] = "until-kickoff"
        response.headers["X-Odds-Observed-At"] = clock.now().isoformat()
        response.headers["X-Odds-Collected-TTL"] = str(settings.collected_ttl)
        response.headers["X-Odds-Source-TTL"] = str(settings.source_ttl)
        response.headers["X-Odds-Props-Cache-TTL"] = str(settings.props_cache_ttl)
        response.headers["X-Odds-Bet365-TTL"] = str(settings.bet365_max_age)
        response.headers["X-Odds-PropLine-TTL"] = str(settings.propline_collected_ttl)
        response.headers["Cache-Control"] = "no-store"

    def odds_payload(payload, response, service):
        if service.prepared_responses:
            # Prepared JSON already has the public shape and wire types. Avoid
            # constructing/validating thousands of Pydantic response objects.
            headers = {key: value for key, value in response.headers.items() if key != "content-length"}
            return JSONResponse(content=payload, headers=headers)
        return payload

    @app.get(
        "/health/live", response_model=HealthResponse, tags=["Health"], summary="Check HTTP process liveness"
    )
    def live():
        return {"status": "ok"}

    @app.get(
        "/health/ready",
        response_model=HealthResponse,
        responses={503: ERRORS[503]},
        tags=["Health"],
        summary="Check database connectivity and migration revision",
    )
    def ready(request: Request):
        if not request.app.state.repository.ready():
            raise HTTPException(503, "Database unavailable or migration required")
        return {"status": "ready"}

    @app.get(
        "/v1/status",
        response_model=StatusResponse,
        dependencies=[Depends(authenticate)],
        responses=ERRORS,
        tags=["Health"],
        summary="Inspect collection health and freshness",
    )
    def status(request: Request):
        result = request.app.state.repository.status(
            clock.now(), settings.collected_ttl, settings.source_ttl, settings.propline_collected_ttl
        )
        bet365 = {"enabled": settings.bet365_enabled, "jobs": {}}
        if settings.bet365_enabled:
            if hasattr(request.app.state.repository, "bet365_ingestion_status"):
                bet365["jobs"] = request.app.state.repository.bet365_ingestion_status()
            else:
                try:
                    bet365["jobs"] = json.loads(
                        (Path(settings.bet365_output_dir) / "status.json").read_text()
                    )
                except (OSError, ValueError):
                    bet365["state"] = "unavailable"
        propline = {"enabled": settings.propline_enabled}
        if settings.propline_enabled:
            try:
                propline.update(json.loads((Path(settings.propline_output_dir) / "status.json").read_text()))
            except (OSError, ValueError):
                propline["state"] = "unavailable"
        return {
            **result,
            "unabated": {
                "enabled": settings.unabated_enabled,
                "odds_enabled": settings.unabated_odds_enabled,
            },
            "bet365": bet365,
            "propline": propline,
        }

    @app.get(
        "/v1/sports",
        response_model=list[SportResponse],
        dependencies=[Depends(authenticate)],
        responses=ERRORS,
        tags=["Odds"],
        summary="List configured leagues",
    )
    def sports(service=Depends(queries)):
        return service.sports()

    @app.get(
        "/v1/sports/{sport}/events",
        response_model=list[EventResponse],
        dependencies=[Depends(authenticate)],
        responses=ERRORS,
        tags=["Odds"],
        summary="List events whose commence time is still in the future",
    )
    def events(
        sport: str,
        request: Request,
        commenceTimeFrom: Annotated[
            datetime | None, Query(description="Inclusive ISO 8601 lower bound")
        ] = None,
        commenceTimeTo: Annotated[
            datetime | None, Query(description="Inclusive ISO 8601 upper bound")
        ] = None,
        service=Depends(queries),
    ):
        if set(request.query_params) - {"commenceTimeFrom", "commenceTimeTo", "apiKey"}:
            raise QueryError("Unsupported query parameter")
        return service.events(sport, commenceTimeFrom, commenceTimeTo)

    @app.get(
        "/v1/sports/{sport}/odds",
        response_model=list[OddsResponse],
        response_model_exclude_unset=True,
        dependencies=[Depends(authenticate)],
        responses=ERRORS,
        tags=["Odds"],
        summary="Retrieve last-known moneylines and spreads across events",
    )
    def odds(sport: str, response: Response, options=Depends(filters), service=Depends(queries)):
        freshness(response)
        return odds_payload(service.moneylines(sport, **options), response, service)

    @app.get(
        "/v1/events/{event_id}/odds",
        response_model=OddsResponse,
        response_model_exclude_unset=True,
        dependencies=[Depends(authenticate)],
        responses=ERRORS,
        tags=["Odds"],
        summary="Retrieve event moneylines and player props",
        description="Last-known prices are retained until kickoff. Outcomes use the same fields for every provider. "
        "Use freshOnly=true for fresh prices; markets=all_props selects all supported props. "
        "Prop queries include an event-level freshness summary.",
    )
    def event_odds(event_id: str, response: Response, options=Depends(filters), service=Depends(queries)):
        freshness(response)
        payload = service.event_odds(event_id, **options)
        if "freshness" in payload:
            response.headers["X-Odds-Data-Status"] = payload["freshness"]["status"]
        return odds_payload(payload, response, service)

    @app.get(
        "/v1/events/{event_id}/props",
        response_model=OddsResponse,
        response_model_exclude_unset=True,
        dependencies=[Depends(authenticate)],
        responses=ERRORS,
        tags=["Odds"],
        summary="Retrieve all supported player props, alternates, and periods for an event",
        description="Returns stored props from every book with an event-level freshness summary. "
        "Outcomes contain name, price, and optional point/description. Use freshOnly=true for fresh prices only.",
    )
    def event_props(
        event_id: str,
        response: Response,
        options=Depends(props_filters),
        service=Depends(queries),
    ):
        freshness(response)
        payload = service.event_props(event_id, **options)
        response.headers["X-Odds-Data-Status"] = payload["freshness"]["status"]
        return odds_payload(payload, response, service)

    return app
