"""Atomic whole-street order opening: span gates, margin selection, stock
re-selection, per-bay trial orders and tile deductions all commit together.
"""
from uuid import uuid4

from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain import arcade_book, street_plan
from domain.contracts import SpanCandidate
from domain.street_plan import NormalizedOrder, pick


def _request_snapshot(order: NormalizedOrder) -> dict:
    return {
        "street_code": order.street_code,
        "street_name": order.street_name,
        "street_id": order.street_id,
        "order_code": order.order_code,
        "idempotency_key": order.idempotency_key,
        "bays": [
            {
                "index": bay.index,
                "span_id": bay.span_id,
                "span_code": bay.span_code,
                "tile_count": bay.tile_count,
                "rain_mm_h": bay.rain_mm_h,
                "crosswind_m_s": bay.crosswind_m_s,
                "options": [
                    {
                        "option_index": option.option_index,
                        "tile_id": option.tile_id,
                        "calibration_id": option.calibration_id,
                        "tile_code": option.tile_code,
                        "tile_revision": option.tile_revision,
                        "slope_deg": option.slope_deg,
                    }
                    for option in bay.options
                ],
            }
            for bay in order.bays
        ],
    }


def resolve_street_id(conn, order: NormalizedOrder) -> int | None:
    if order.street_id is not None:
        row = conn.execute("SELECT id FROM streets WHERE id=%s", (order.street_id,)).fetchone()
        if row is None:
            raise DomainError(404, "Street not found")
        return row["id"]
    if order.street_code:
        row = conn.execute("SELECT id FROM streets WHERE street_code=%s", (order.street_code,)).fetchone()
        if row is not None:
            return row["id"]
    return None


def serialize_order(conn, order: dict, *, replayed: bool) -> dict:
    items = conn.execute(
        """
        SELECT i.id, i.order_id, i.span_id, i.span_trial_id, i.tile_id, i.calibration_id,
               i.tile_count, i.option_index, i.slope_deg, i.rain_mm_h, i.crosswind_m_s,
               i.predicted_from_wall_mm, i.estimated_upper_mm, i.protection_line_mm, i.margin_mm,
               s.span_code, s.site_name, s.lip_projection_mm, s.pedestrian_line_mm, s.clearance_mm,
               t.code AS tile_code, t.revision AS tile_revision, t.lip_style, t.width_mm, t.supplier,
               tr.revision AS trial_revision, tr.status AS trial_status
        FROM street_order_items i
        JOIN arcade_spans s ON s.id = i.span_id
        JOIN tile_profiles t ON t.id = i.tile_id
        LEFT JOIN span_trials tr ON tr.id = i.span_trial_id
        WHERE i.order_id = %s
        ORDER BY i.id
        """,
        (order["id"],),
    ).fetchall()
    deductions = conn.execute(
        """
        SELECT d.tile_id, d.quantity, t.code AS tile_code, t.revision AS tile_revision
        FROM tile_deductions d JOIN tile_profiles t ON t.id = d.tile_id
        WHERE d.order_id = %s ORDER BY d.tile_id
        """,
        (order["id"],),
    ).fetchall()
    stock_after = conn.execute(
        """
        SELECT st.tile_id, st.quantity, t.code AS tile_code, t.revision AS tile_revision
        FROM tile_stock st JOIN tile_profiles t ON t.id = st.tile_id
        WHERE st.tile_id = ANY(%s) ORDER BY st.tile_id
        """,
        ([item["tile_id"] for item in items],),
    ).fetchall()
    # Expose the aggregate both as the canonical nested document and flattened
    # onto the order row so callers can read either ``data["id"]`` or
    # ``data["order"]["id"]`` / ``data["order"]["items"]``.
    order["items"] = items
    order["deductions"] = deductions
    order["stock_after"] = stock_after
    return {
        **order,
        "order": order,
        "items": items,
        "deductions": deductions,
        "stock_after": stock_after,
        "replayed": replayed,
    }


def find_order(conn, *, key: str | None = None, code: str | None = None) -> dict | None:
    if key:
        row = conn.execute("SELECT * FROM street_orders WHERE idempotency_key=%s", (key,)).fetchone()
        if row is not None:
            return row
    if code:
        return conn.execute("SELECT * FROM street_orders WHERE order_code=%s", (code,)).fetchone()
    return None


def get_order(conn, ref: str) -> dict:
    row = None
    if str(ref).isdigit():
        row = conn.execute("SELECT * FROM street_orders WHERE id=%s", (int(ref),)).fetchone()
    if row is None:
        row = find_order(conn, key=ref, code=ref)
    if row is None:
        raise DomainError(404, "Street order not found")
    return serialize_order(conn, row, replayed=False)


def list_orders(conn, offset: int, limit: int) -> dict:
    rows = conn.execute(
        """
        SELECT o.id, o.order_code, o.street_code, o.street_name, o.status,
               o.idempotency_key IS NOT NULL AS has_idempotency_key,
               o.created_at, o.requested_by,
               (SELECT count(*) FROM street_order_items i WHERE i.order_id = o.id) AS bay_count,
               o.plan->>'min_margin_mm' AS min_margin_mm,
               o.plan->>'reselected_after_stock' AS reselected_after_stock
        FROM street_orders o
        ORDER BY o.id DESC LIMIT %s OFFSET %s
        """,
        (limit, offset),
    ).fetchall()
    return {"items": rows, "orders": rows}


def open_street_order(conn, order: NormalizedOrder, user_id: int) -> dict:
    # Retry after a dropped connection: the committed original order is returned
    # verbatim (by idempotency key or client order code) and no tile is deducted
    # twice.
    existing = find_order(conn, key=order.idempotency_key, code=order.order_code)
    if existing is not None:
        return serialize_order(conn, existing, replayed=True)

    # Resolve every bay to a registered span first (404 on unknown references).
    bay_spans = [(bay, street_plan.resolve_span_ref(conn, bay)) for bay in order.bays]
    span_ids = [span["id"] for _bay, span in bay_spans]
    if len(set(span_ids)) != len(span_ids):
        raise DomainError(422, "A street order cannot contain the same span more than once")

    # Lock all participating spans in a global order and enforce the street-level
    # gate: any bay still being trialled or already signed blocks the whole street.
    locked_spans = {
        row["id"]: row
        for row in conn.execute(
            "SELECT * FROM arcade_spans WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
            (span_ids,),
        ).fetchall()
    }
    previous_revisions: dict[int, int] = {}
    for bay, span in bay_spans:
        latest = arcade_book.latest_trial(conn, span["id"])
        previous_revisions[span["id"]] = latest["revision"] if latest else 0
        if latest is not None and latest["status"] == "signed":
            raise DomainError(
                409,
                f"Span {span['span_code']} is signed and its fitting ledger is closed; the whole street order is withheld",
                extra={"code": "span_signed", "span_code": span["span_code"]},
            )
        if latest is not None and latest["status"] == "awaiting_field":
            raise DomainError(
                409,
                f"Span {span['span_code']} already has a trial in progress; finish or retest it before opening the street order",
                extra={"code": "span_in_trial", "span_code": span["span_code"]},
            )

    # Score every alternative with the fitted upper bound.
    evaluated = [street_plan.evaluate_bay(conn, bay, span) for bay, span in bay_spans]

    preferred = street_plan.choose_plan(evaluated, available=None)
    if preferred is None:
        raise DomainError(
            409,
            "No complete safe placement exists for the whole street; the order was not opened",
            extra={"code": "no_safe_plan", "candidate_diagnostics": street_plan.diagnostics(evaluated)},
        )

    # Lock stock accounts for every referenced tile version in tile_id order so
    # concurrent street submissions serialize on inventory.
    all_tile_ids = sorted({
        candidate.tile_id
        for bay_results in evaluated
        for candidate in bay_results
        if candidate.tile_id is not None
    })
    stock_rows = conn.execute(
        "SELECT tile_id, quantity FROM tile_stock WHERE tile_id = ANY(%s) ORDER BY tile_id FOR UPDATE",
        (all_tile_ids,),
    ).fetchall()
    available = {row["tile_id"]: row["quantity"] for row in stock_rows}

    chosen = preferred
    reselected = False
    if not street_plan.plan_fits_stock(preferred, available):
        # Inventory was occupied by a concurrent street: re-run the same margin
        # ranking over stock-feasible plans.
        chosen = street_plan.choose_plan(evaluated, available=available)
        reselected = True
        if chosen is None:
            raise DomainError(
                409,
                "Inventory cannot cover any safe allocation for the whole street; the order was not opened",
                extra={
                    "code": "insufficient_stock",
                    "preferred_demand": {str(k): v for k, v in sorted(preferred.demand.items())},
                    "stock": {str(tile_id): available.get(tile_id, 0) for tile_id in all_tile_ids},
                    "candidate_diagnostics": street_plan.diagnostics(evaluated),
                },
            )

    street_id = resolve_street_id(conn, order)
    order_code = order.order_code or f"SO-{uuid4().hex[:12].upper()}"
    snapshot = street_plan.plan_snapshot(chosen, reselected=reselected, preferred=preferred)

    # Header is the first write.  ON CONFLICT DO NOTHING backstops a concurrent
    # retry carrying the same key or order code; the winner is then replayed.
    order_row = conn.execute(
        """
        INSERT INTO street_orders
            (order_code, street_code, street_name, street_id, idempotency_key, status,
             requested_by, request_payload, plan)
        VALUES (%s,%s,%s,%s,%s,'opened',%s,%s,%s)
        ON CONFLICT DO NOTHING
        RETURNING *
        """,
        (
            order_code, order.street_code, order.street_name, street_id,
            order.idempotency_key, user_id, Jsonb(_request_snapshot(order)), Jsonb(snapshot),
        ),
    ).fetchone()
    if order_row is None:
        winner = find_order(conn, key=order.idempotency_key, code=order.order_code)
        if winner is not None:
            return serialize_order(conn, winner, replayed=True)
        raise DomainError(409, "Street order could not be recorded")

    # Each bay's trial order and the tile deduction take effect in this same
    # transaction: create the span trial revision first-class.
    for candidate in chosen.combo:
        span = locked_spans[candidate.span_id]
        revision = previous_revisions[candidate.span_id] + 1
        form = SpanCandidate(
            calibration_id=candidate.calibration_id,  # type: ignore[arg-type]
            slope_deg=candidate.slope_deg,
            rain_mm_h=candidate.rain_mm_h,
            crosswind_m_s=candidate.crosswind_m_s,
        )
        trial = arcade_book.insert_trial(
            conn, candidate.span_id, revision, form,
            candidate.predicted_from_wall_mm, candidate.estimated_upper_mm, None,
        )
        conn.execute(
            """
            INSERT INTO street_order_items
                (order_id, span_id, span_trial_id, tile_id, calibration_id, tile_count,
                 option_index, slope_deg, rain_mm_h, crosswind_m_s,
                 predicted_from_wall_mm, estimated_upper_mm, protection_line_mm, margin_mm)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (
                order_row["id"], candidate.span_id, trial["id"], candidate.tile_id,
                candidate.calibration_id, candidate.tile_count, candidate.option_index,
                candidate.slope_deg, candidate.rain_mm_h, candidate.crosswind_m_s,
                candidate.predicted_from_wall_mm, candidate.estimated_upper_mm,
                candidate.protection_line_mm, candidate.margin_mm,
            ),
        )

    # Atomic deduction against the locked stock accounts.
    for tile_id, quantity in sorted(chosen.demand.items()):
        updated = conn.execute(
            """
            UPDATE tile_stock SET quantity = quantity - %s, updated_at = now()
            WHERE tile_id = %s AND quantity >= %s
            RETURNING tile_id, quantity
            """,
            (quantity, tile_id, quantity),
        ).fetchone()
        if updated is None:  # defensive: locks and stock-aware choice prevent this
            raise DomainError(409, f"Tile {tile_id} stock changed while opening the street order")
        conn.execute(
            """
            INSERT INTO tile_deductions(order_id, tile_id, quantity) VALUES (%s,%s,%s)
            ON CONFLICT (order_id, tile_id) DO NOTHING
            """,
            (order_row["id"], tile_id, quantity),
        )

    return serialize_order(conn, order_row, replayed=False)


# ---------------------------------------------------------------------------
# Read-only planning preview (no locks, no writes)
# ---------------------------------------------------------------------------

def preview_order(conn, order: NormalizedOrder) -> dict:
    bay_spans = [(bay, street_plan.resolve_span_ref(conn, bay)) for bay in order.bays]
    span_ids = [span["id"] for _bay, span in bay_spans]
    if len(set(span_ids)) != len(span_ids):
        raise DomainError(422, "A street order cannot contain the same span more than once")

    gate = []
    for bay, span in bay_spans:
        latest = arcade_book.latest_trial(conn, span["id"])
        last_status = latest["status"] if latest else None
        blocked_reason = None
        if last_status == "signed":
            blocked_reason = "span_signed"
        elif last_status == "awaiting_field":
            blocked_reason = "span_in_trial"
        gate.append({
            "span_id": span["id"], "span_code": span["span_code"],
            "last_revision": latest["revision"] if latest else None,
            "last_status": last_status, "blocked": blocked_reason is not None,
            "block_reason": blocked_reason,
        })

    evaluated = [street_plan.evaluate_bay(conn, bay, span) for bay, span in bay_spans]
    preferred = street_plan.choose_plan(evaluated, available=None)

    all_tile_ids = sorted({
        candidate.tile_id
        for bay_results in evaluated
        for candidate in bay_results
        if candidate.tile_id is not None
    })
    stock_rows = conn.execute(
        "SELECT tile_id, quantity FROM tile_stock WHERE tile_id = ANY(%s)",
        (all_tile_ids,),
    ).fetchall()
    available = {row["tile_id"]: row["quantity"] for row in stock_rows}
    stock_choice = street_plan.choose_plan(evaluated, available=available)

    plan = None
    reselected = False
    if stock_choice is not None:
        reselected = preferred is not None and not street_plan.plan_fits_stock(preferred, available)
        plan = street_plan.plan_snapshot(stock_choice, reselected=reselected, preferred=preferred)
    preferred_plan = street_plan.plan_snapshot(preferred, reselected=False) if preferred is not None else None
    return {
        "can_open": preferred is not None and not any(item["blocked"] for item in gate),
        "stock_feasible": stock_choice is not None,
        "gate": gate,
        "plan": plan,
        "preferred_plan": preferred_plan,
        "reselected_after_stock": reselected,
        "stock": {str(tile_id): available.get(tile_id, 0) for tile_id in all_tile_ids},
        "candidate_diagnostics": street_plan.diagnostics(evaluated),
    }


# ---------------------------------------------------------------------------
# Streets registry and inventory ledger
# ---------------------------------------------------------------------------

def create_street(conn, form) -> dict:
    row = conn.execute(
        "INSERT INTO streets(street_code, street_name) VALUES (%s,%s) RETURNING *",
        (form.street_code, form.street_name),
    ).fetchone()
    links = []
    for position, span_id in enumerate(form.span_ids):
        arcade_book.span(conn, span_id)
        link = conn.execute(
            """
            INSERT INTO street_spans(street_id, span_id, position) VALUES (%s,%s,%s)
            ON CONFLICT (street_id, span_id) DO UPDATE SET position = EXCLUDED.position
            RETURNING *
            """,
            (row["id"], span_id, position),
        ).fetchone()
        links.append(link)
    return {"street": row, "links": links}


def list_streets(conn) -> list[dict]:
    return conn.execute(
        """
        SELECT st.*, count(ss.span_id) AS span_count
        FROM streets st LEFT JOIN street_spans ss ON ss.street_id = st.id
        GROUP BY st.id ORDER BY st.street_code
        """,
    ).fetchall()


def get_street(conn, ref: str) -> dict:
    row = None
    if str(ref).isdigit():
        row = conn.execute("SELECT * FROM streets WHERE id=%s", (int(ref),)).fetchone()
    if row is None:
        row = conn.execute("SELECT * FROM streets WHERE street_code=%s", (ref,)).fetchone()
    if row is None:
        raise DomainError(404, "Street not found")
    spans = conn.execute(
        """
        SELECT s.*, ss.position, t.revision AS last_revision, t.status AS last_status
        FROM street_spans ss
        JOIN arcade_spans s ON s.id = ss.span_id
        LEFT JOIN LATERAL (
            SELECT revision, status FROM span_trials
            WHERE span_id = s.id ORDER BY revision DESC LIMIT 1
        ) t ON true
        WHERE ss.street_id = %s
        ORDER BY ss.position, s.span_code
        """,
        (row["id"],),
    ).fetchall()
    return {"street": row, "spans": spans}


def list_stock(conn) -> list[dict]:
    return conn.execute(
        """
        SELECT st.tile_id, st.quantity, st.updated_at,
               t.code AS tile_code, t.revision AS tile_revision, t.lip_style, t.width_mm, t.supplier
        FROM tile_stock st JOIN tile_profiles t ON t.id = st.tile_id
        ORDER BY t.code, t.revision DESC
        """,
    ).fetchall()


def get_stock(conn, tile_id: int) -> dict:
    from domain import rig_book

    tile = rig_book.tile(conn, tile_id)
    stock = conn.execute("SELECT * FROM tile_stock WHERE tile_id=%s", (tile_id,)).fetchone()
    return {"tile": tile, "stock": stock}


def update_stock(conn, tile_id: int, form) -> dict:
    from domain import rig_book
    from domain.street_plan import as_int

    rig_book.tile(conn, tile_id, lock=True)
    data = form.model_dump()
    quantity = data.get("quantity")
    if quantity is None:
        quantity = as_int(pick(data, ("quantity", "stock", "amount", "on_hand", "stock_quantity")),
                          "quantity", minimum=0, maximum=1_000_000)
    adjustment = data.get("adjustment")
    if adjustment is None:
        adjustment = as_int(pick(data, ("adjustment", "delta", "change", "adjust")),
                            "adjustment", minimum=-1_000_000, maximum=1_000_000)
    if quantity is None and adjustment is None:
        raise DomainError(422, "Provide quantity (absolute stock) or adjustment (signed delta)")
    if quantity is not None:
        return conn.execute(
            """
            INSERT INTO tile_stock(tile_id, quantity) VALUES (%s,%s)
            ON CONFLICT (tile_id) DO UPDATE SET quantity = EXCLUDED.quantity, updated_at = now()
            RETURNING *
            """,
            (tile_id, quantity),
        ).fetchone()
    conn.execute(
        "INSERT INTO tile_stock(tile_id, quantity) VALUES (%s,0) ON CONFLICT (tile_id) DO NOTHING",
        (tile_id,),
    )
    row = conn.execute(
        """
        UPDATE tile_stock SET quantity = quantity + %s, updated_at = now()
        WHERE tile_id = %s AND quantity + %s >= 0
        RETURNING *
        """,
        (adjustment, tile_id, adjustment),
    ).fetchone()
    if row is None:
        raise DomainError(409, "Stock adjustment would make the quantity negative")
    return row


# ---------------------------------------------------------------------------
# Deterministic demo seed helpers (never overwrite stock deducted at runtime)
# ---------------------------------------------------------------------------

def seed_stock(conn, code: str, revision: int, quantity: int) -> None:
    tile = conn.execute(
        "SELECT id FROM tile_profiles WHERE code=%s AND revision=%s", (code, revision),
    ).fetchone()
    if tile is None:
        return
    conn.execute(
        "INSERT INTO tile_stock(tile_id, quantity) VALUES (%s,%s) ON CONFLICT (tile_id) DO NOTHING",
        (tile["id"], quantity),
    )


def seed_street(conn, code: str, name: str, span_codes: tuple[str, ...]) -> None:
    row = conn.execute(
        "INSERT INTO streets(street_code, street_name) VALUES (%s,%s) "
        "ON CONFLICT (street_code) DO NOTHING RETURNING id",
        (code, name),
    ).fetchone()
    street_id = row["id"] if row else conn.execute(
        "SELECT id FROM streets WHERE street_code=%s", (code,),
    ).fetchone()["id"]
    for position, span_code in enumerate(span_codes):
        span = conn.execute(
            "SELECT id FROM arcade_spans WHERE span_code=%s", (span_code,),
        ).fetchone()
        if span is not None:
            conn.execute(
                """
                INSERT INTO street_spans(street_id, span_id, position) VALUES (%s,%s,%s)
                ON CONFLICT (street_id, span_id) DO NOTHING
                """,
                (street_id, span["id"], position),
            )
