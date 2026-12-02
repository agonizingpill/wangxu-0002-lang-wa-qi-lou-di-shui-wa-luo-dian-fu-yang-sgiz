"""Whole-street joint trial orders, street registry and tile stock ledger."""
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response

from core.access import allow
from core.db import transaction
from domain import street_book
from domain.contracts import StreetCreate, StreetOrderRequest, TileStockUpdate
from domain.street_plan import normalize_order

router = APIRouter(tags=["Street batch trials"])

Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]


def _idempotency_key(request: Request) -> str | None:
    return request.headers.get("idempotency-key") or request.headers.get("x-idempotency-key")


def _submit(body: StreetOrderRequest, request: Request, response: Response, user: dict,
            path_street_ref: str | None = None) -> dict:
    order = normalize_order(body, header_key=_idempotency_key(request), path_street_ref=path_street_ref)
    with transaction() as conn:
        result = street_book.open_street_order(conn, order, user["id"])
    # A retried idempotent submission replays the original order with 200 and
    # never deducts stock again.
    response.status_code = 200 if result.get("replayed") else 201
    return result


@router.post("/street-orders", status_code=201)
@router.post("/streets/orders", status_code=201)
@router.post("/street-batches", status_code=201)
@router.post("/street-batch", status_code=201)
@router.post("/street-trials", status_code=201)
def submit_street_order(
    body: StreetOrderRequest,
    request: Request,
    response: Response,
    user=Depends(allow("admin", "operator")),
):
    return _submit(body, request, response, user)


@router.post("/streets/{street_ref}/orders", status_code=201)
def submit_for_street(
    street_ref: str,
    body: StreetOrderRequest,
    request: Request,
    response: Response,
    user=Depends(allow("admin", "operator")),
):
    return _submit(body, request, response, user, path_street_ref=street_ref)


@router.post("/street-orders/preview", status_code=200)
@router.post("/street-orders/plan", status_code=200)
def preview_street_order(
    body: StreetOrderRequest,
    request: Request,
    user=Depends(allow("admin", "operator")),
):
    order = normalize_order(body, header_key=_idempotency_key(request))
    with transaction() as conn:
        return street_book.preview_order(conn, order)


@router.get("/street-orders")
def list_street_orders(offset: Offset = 0, limit: Limit = 30, _=Depends(allow())):
    with transaction() as conn:
        return street_book.list_orders(conn, offset, limit)


@router.get("/street-orders/{order_ref}")
def get_street_order(order_ref: str, _=Depends(allow())):
    with transaction() as conn:
        return street_book.get_order(conn, order_ref)


@router.get("/streets")
def list_streets(_=Depends(allow())):
    with transaction() as conn:
        rows = street_book.list_streets(conn)
    return {"items": rows, "streets": rows}


@router.post("/streets", status_code=201)
def create_street(form: StreetCreate, _=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        result = street_book.create_street(conn, form)
    street = result["street"]
    street["links"] = result["links"]
    street["span_ids"] = [link["span_id"] for link in result["links"]]
    return street


@router.get("/streets/{street_ref}")
def get_street(street_ref: str, _=Depends(allow())):
    with transaction() as conn:
        return street_book.get_street(conn, street_ref)


@router.get("/tile-stock")
@router.get("/tile-inventory")
@router.get("/inventory")
def list_tile_stock(_=Depends(allow())):
    with transaction() as conn:
        rows = street_book.list_stock(conn)
    return {"items": rows, "stock": rows, "inventory": rows}


@router.get("/tiles/{tile_id}/stock")
def get_tile_stock(tile_id: int, _=Depends(allow())):
    with transaction() as conn:
        return street_book.get_stock(conn, tile_id)


@router.put("/tiles/{tile_id}/stock")
@router.post("/tiles/{tile_id}/stock")
def update_tile_stock(
    tile_id: int,
    form: TileStockUpdate,
    _=Depends(allow("admin", "operator")),
):
    with transaction() as conn:
        return street_book.update_stock(conn, tile_id, form)
