import logging
import re
import sqlite3
from contextlib import asynccontextmanager
from hmac import compare_digest
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .agent import Agent, LlmFailure
from .body_limit import BodyLimit
from .demo import COOKIE, PREFIX, PUBLIC_BUYER, TTL, Demo
from .models import (
    Availability, Chat, ConfirmOffer, Criteria, DomainError, Identifier, ProductInput, SaveIntent,
)
from .payments import TransactionGuard
from .settings import ConfigurationError, Settings
from .store import DEMO, Store, event

bearer = HTTPBearer(auto_error=False)
DEMO_PATH = re.compile(r"^/v1/stores/(studio|brew)(?=/|$)")
WEB = Path(__file__).resolve().parents[1] / "frontend" / "dist"


def create_app(settings: Settings | None = None):
    @asynccontextmanager
    async def lifespan(app):
        try:
            config = settings or Settings.from_env()
        except ConfigurationError as exc:
            raise RuntimeError(str(exc)) from None
        for library in ("mcp", "httpx", "httpcore"):
            logger = logging.getLogger(library)
            logger.addHandler(logging.NullHandler())
            logger.propagate = False
        try:
            store = Store(config.database)
            store.seed_demo()
            store.provision_stores({store_id: access.name or store_id for store_id, access in config.access.items()})
        except (OSError, sqlite3.Error):
            raise RuntimeError("INTENTPAY_DB: cannot open or initialize the SQLite database") from None
        app.state.demo = Demo(store, config.demo_payment_limit) if config.demo_enabled else None
        app.state.store = store
        app.state.guard = TransactionGuard(store)
        app.state.config = config
        app.state.agent = Agent(store, config.llm, config.secrets_for_agent()) if config.llm else None
        yield

    app = FastAPI(title="Verion IntentPay", version="0.1.0", lifespan=lifespan)

    @app.exception_handler(DomainError)
    async def domain_error(_request, exc):
        content = {"error": exc.code}
        if isinstance(exc, LlmFailure):
            content["diagnostic"] = exc.diagnostic
        return JSONResponse(status_code=exc.status, content=content)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, _exc):
        return JSONResponse(status_code=422, content={"error": "invalid_request"})

    @app.middleware("http")
    async def public_session(request: Request, call_next):
        path = request.scope["path"]
        config = request.app.state.config
        demo = request.app.state.demo
        origin = request.headers.get("origin")
        public = not request.headers.get("authorization")
        if demo and public and path == "/v1/workspace" and request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"error": "cross_origin_request"}, status_code=403)
        if public and request.method in {"POST", "PUT", "DELETE", "PATCH"} and origin:
            if origin != f"{request.url.scheme}://{request.headers.get('host', '')}":
                return JSONResponse({"error": "cross_origin_request"}, status_code=403)
        if demo and public and (match := DEMO_PATH.match(path)):
            try:
                session = demo.resolve(request.cookies.get(COOKIE))
                if not session:
                    raise DomainError("demo_session_required", 401)
                demo.request(session, request.client.host if request.client else "unknown",
                             chat=path.endswith("/chat") and config.llm is not None)
            except DomainError as exc:
                return JSONResponse({"error": exc.code}, status_code=exc.status)
            request.state.demo_session = session
            request.state.demo_alias = match[1]
            rewritten = f"/v1/stores/{demo.store_id(session, match[1])}" + path[match.end():]
            request.scope["path"] = rewritten
            request.scope["raw_path"] = rewritten.encode()
        response = await call_next(request)
        if path.startswith("/v1/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/v1/workspace")
    def workspace(request: Request, response: Response,
                  credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
        config = request.app.state.config
        demo = request.app.state.demo
        providers = {"llm": config.llm.model if config.llm else None, "mcp": bool(config.payment_adapter)}
        if credentials and len(credentials.credentials) <= 512:
            stores = []
            token = credentials.credentials.encode()
            for alias, access in config.access.items():
                role = None
                if compare_digest(token, access.admin.get_secret_value().encode()):
                    role = "admin"
                elif any(compare_digest(token, key.get_secret_value().encode()) for key in access.buyers.values()):
                    role = "buyer"
                if role:
                    stores.append({"id": alias, "name": access.name or DEMO.get(alias, (alias,))[0],
                                   "role": role, "payments": config.payments_enabled and config.payment_store == alias})
            if stores:
                return {"mode": "private", "stores": stores, **providers}
        if request.headers.get("authorization"):
            raise DomainError("unauthorized", 401)
        if not demo:
            return {"mode": "private", "stores": [], **providers}
        cookie = demo.open(request.cookies.get(COOKIE), request.client.host if request.client else "unknown")
        if cookie:
            response.set_cookie(COOKIE, cookie, max_age=TTL, httponly=True,
                                secure=request.url.scheme == "https", samesite="lax")
        return {"mode": "demo", "stores": [
            {"id": alias, "name": item[0], "role": "buyer",
             "payments": alias == "studio" and bool(demo.payment_limit)}
            for alias, item in DEMO.items()
        ], **providers}

    @app.get("/", include_in_schema=False)
    def frontend():
        if not (WEB / "index.html").is_file():
            raise DomainError("frontend_not_built", 503)
        return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})

    if (WEB / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=WEB / "assets"), name="frontend-assets")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(WEB / "assets" / "favicon.svg", media_type="image/svg+xml")

    def principal(
        store_id: Identifier, request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ):
        session = getattr(request.state, "demo_session", None)
        if session and store_id == Demo.store_id(session, request.state.demo_alias):
            return PUBLIC_BUYER
        access = None if store_id.startswith(PREFIX) else request.app.state.config.access.get(store_id)
        if credentials is None or access is None or len(credentials.credentials) > 512:
            raise DomainError("unauthorized", 401)
        token = credentials.credentials.encode()
        if compare_digest(token, access.admin.get_secret_value().encode()):
            return None
        for buyer_id, secret in access.buyers.items():
            if compare_digest(token, secret.get_secret_value().encode()):
                return buyer_id
        raise DomainError("unauthorized", 401)

    def shopper(identity: Annotated[str | None, Depends(principal)]):
        if identity is None:
            raise DomainError("buyer_token_required", 403)
        return identity

    def admin(identity: Annotated[str | None, Depends(principal)]):
        if identity is not None:
            raise DomainError("admin_token_required", 403)

    @app.get("/health")
    def health():
        return {"ok": True}

    prefix = "/v1/stores/{store_id}"

    @app.get(prefix + "/overview")
    def overview(store_id: Identifier, request: Request,
                 identity: Annotated[str | None, Depends(principal)]):
        return request.app.state.store.overview(store_id, identity)

    @app.get(prefix + "/catalog", dependencies=[Depends(principal)])
    def search_catalog(
        store_id: Identifier, request: Request,
        query: Annotated[str, Query(max_length=100)] = "",
        max_price: Annotated[int | None, Query(gt=0, le=100_000_000)] = None,
        offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
    ):
        return request.app.state.store.search(store_id, query, max_price, offset=offset, limit=limit)

    @app.post(prefix + "/catalog/availability", dependencies=[Depends(principal)])
    def availability(store_id: Identifier, request: Request, body: Availability):
        return request.app.state.store.availability(store_id, **body.model_dump())

    @app.put(prefix + "/catalog/{sku}", dependencies=[Depends(admin)])
    def update_product(store_id: Identifier, sku: Identifier, request: Request, body: ProductInput):
        return request.app.state.store.put_product(store_id, sku, body)

    @app.post(prefix + "/offers/quote", dependencies=[Depends(shopper)])
    def quote(store_id: Identifier, request: Request, body: Criteria):
        return request.app.state.store.quote(store_id, body)

    @app.post(prefix + "/intents", status_code=201)
    def save_intent(store_id: Identifier, request: Request, body: SaveIntent, buyer: Annotated[str, Depends(shopper)]):
        return request.app.state.store.save_intent(store_id, buyer, body.criteria)

    @app.get(prefix + "/intents")
    def list_intents(store_id: Identifier, request: Request, buyer: Annotated[str, Depends(shopper)]):
        return request.app.state.store.list_intents(store_id, buyer)

    @app.get(prefix + "/intents/{intent_id}")
    def get_intent(store_id: Identifier, intent_id: UUID, request: Request, buyer: Annotated[str, Depends(shopper)]):
        return request.app.state.store.get_intent(store_id, buyer, str(intent_id))

    @app.delete(prefix + "/intents/{intent_id}", status_code=204)
    def cancel_intent(store_id: Identifier, intent_id: UUID, request: Request, buyer: Annotated[str, Depends(shopper)]):
        request.app.state.store.cancel_intent(store_id, buyer, str(intent_id))
        return Response(status_code=204)

    @app.post(prefix + "/intents/{intent_id}/confirm")
    def confirm(
        store_id: Identifier, intent_id: UUID, request: Request, body: ConfirmOffer,
        buyer: Annotated[str, Depends(shopper)],
    ):
        return request.app.state.guard.confirm(store_id, buyer, str(intent_id), body.offer_version)

    @app.get(prefix + "/orders")
    def orders(store_id: Identifier, request: Request, identity: Annotated[str | None, Depends(principal)]):
        return request.app.state.guard.list(store_id, identity)

    @app.post(prefix + "/demo-reprice")
    def demo_reprice(store_id: Identifier, request: Request, buyer: Annotated[str, Depends(shopper)]):
        if getattr(request.state, "demo_alias", None) != "studio":
            raise DomainError("demo_only", 403)
        store = request.app.state.store
        with store.transaction(write=True) as db:
            changed = db.execute(
                "UPDATE products SET unit_price_minor=650000 WHERE store_id=? AND sku='interface-2' "
                "AND unit_price_minor<>650000", (store_id,),
            ).rowcount
            if changed:
                event(db, store_id, "catalog_product_updated", "interface-2", buyer=buyer)
                evaluated = store.reassess_catalog(db, store_id)
            else:
                evaluated = 0
        return {"changed": bool(changed), "reassessed": evaluated}

    @app.get(prefix + "/orders/{order_id}")
    def order(store_id: Identifier, order_id: UUID, request: Request, buyer: Annotated[str, Depends(shopper)]):
        return request.app.state.guard.get(store_id, buyer, str(order_id))

    @app.post(prefix + "/orders/{order_id}/pay")
    async def pay(store_id: Identifier, order_id: UUID, request: Request, buyer: Annotated[str, Depends(shopper)]):
        config = request.app.state.config
        session = getattr(request.state, "demo_session", None)
        if session:
            demo = request.app.state.demo
            if request.state.demo_alias != "studio" or not demo.payment_limit:
                raise DomainError("demo_payment_disabled", 403)
            adapter = config.payment_for("studio", write=True)
            return await request.app.state.guard.start(
                store_id, buyer, str(order_id), adapter,
                before_dispatch=lambda db, amount: demo.charge_payment(db, session, amount),
            )
        adapter = config.payment_for(store_id, write=True)
        return await request.app.state.guard.start(store_id, buyer, str(order_id), adapter)

    @app.post(prefix + "/orders/{order_id}/refresh")
    async def refresh(store_id: Identifier, order_id: UUID, request: Request, buyer: Annotated[str, Depends(shopper)]):
        adapter = request.app.state.config.payment_for(
            getattr(request.state, "demo_alias", store_id), write=False,
        )
        return await request.app.state.guard.refresh(store_id, buyer, str(order_id), adapter)

    @app.get(prefix + "/events")
    def events(
        store_id: Identifier, request: Request, identity: Annotated[str | None, Depends(principal)],
        after: Annotated[int, Query(ge=0, le=9_223_372_036_854_775_807)] = 0,
    ):
        return request.app.state.store.events(store_id, identity, after)

    @app.post(prefix + "/chat")
    async def chat(store_id: Identifier, request: Request, body: Chat, buyer: Annotated[str, Depends(shopper)]):
        agent = request.app.state.agent
        if agent is None:
            raise DomainError("llm_not_configured", 503)
        return await agent.run(store_id, buyer, body.message, allow_save=body.allow_save,
                               history=[item.model_dump() for item in body.history])

    app.add_middleware(BodyLimit)
    return app


app = create_app()
