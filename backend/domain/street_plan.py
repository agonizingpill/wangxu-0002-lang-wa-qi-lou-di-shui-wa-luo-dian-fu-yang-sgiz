"""Whole-street trial planning.

Each bay reports its tile count, operating conditions (rain/wind) and a list of
alternative placements (tile version + laying angle).  Every alternative is
scored with the calibrated landing upper bound (wall lip projection plus the
ridge prediction plus the holdout P90 error, exactly as in ``fitting.evaluate``)
against the span's protection line (pedestrian line minus clearance).

A street plan is one safe alternative per bay.  The plan is chosen by the
maximin rule: maximise the margin of the bay that sits closest to its
protection line, then the sum of margins, with request order as the final
deterministic tie-break.  When inventory is short the same ranking is rerun
over stock-feasible plans.
"""
import itertools
import math
from dataclasses import dataclass

from core.errors import DomainError
from domain import arcade_book, calibrations, rig_book
from domain.drip_curve import predict_mm
from domain.fitting import limit_mm

NUMERIC_ALIASES = {
    "span_id": ("span_id", "spanId", "span"),
    "tile_count": (
        "tile_count", "tileCount", "tiles_needed", "tiles_required", "tile_qty",
        "tile_quantity", "tile_usage", "quantity", "count", "tiles", "usage",
        "用瓦数",
    ),
    "rain_mm_h": (
        "rain_mm_h", "rainMmH", "rain", "rainfall", "rain_mm", "rain_rate",
        "rainfall_mm_h", "rainfall_mm", "雨强",
    ),
    "crosswind_m_s": (
        "crosswind_m_s", "crosswindMs", "crosswind", "crosswind_mps", "wind",
        "wind_m_s", "crosswind_speed", "横风",
    ),
    "tile_id": ("tile_id", "tileId", "tile"),
    "calibration_id": ("calibration_id", "calibrationId", "calibration", "fit_id", "fitId"),
    "tile_code": ("tile_code", "tileCode", "code"),
    "tile_revision": ("tile_revision", "tileRevision", "revision", "rev", "version"),
    "slope_deg": (
        "slope_deg", "slopeDeg", "slope", "angle", "angle_deg", "slope_angle",
        "slopeAngle", "摆角",
    ),
}

BAY_LIST_KEYS = ("spans", "bays", "items", "span_reports", "bay_reports", "reports", "groups", "跨段")
OPTION_LIST_KEYS = (
    "candidates", "options", "placements", "alternatives", "candidate_placements",
    "layouts", "摆法", "备选摆法",
)
STREET_CODE_KEYS = ("street_code", "streetCode", "street")
STREET_NAME_KEYS = ("street_name", "streetName", "name")
STREET_ID_KEYS = ("street_id", "streetId")
ORDER_CODE_KEYS = ("order_code", "orderCode", "order_no", "orderNo", "request_no", "batch_code", "batchCode", "ticket")
IDEMPOTENCY_KEYS = (
    "idempotency_key", "idempotencyKey", "request_key", "requestKey",
    "client_token", "clientToken", "idem_key", "idempotency-key",
)


def pick(data: dict, names: tuple[str, ...]):
    for name in names:
        if name in data and data[name] is not None and data[name] != "":
            return data[name]
    return None


def as_int(value, label: str, *, minimum: int | None = None, maximum: int | None = None):
    if value is None:
        return None
    if isinstance(value, bool):
        raise DomainError(422, f"{label} must be an integer")
    if isinstance(value, str):
        value = value.strip()
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise DomainError(422, f"{label} must be an integer") from None
    if minimum is not None and number < minimum:
        raise DomainError(422, f"{label} must be at least {minimum}")
    if maximum is not None and number > maximum:
        raise DomainError(422, f"{label} must be at most {maximum}")
    return number


def as_float(value, label: str, *, minimum: float | None = None, maximum: float | None = None):
    if value is None:
        return None
    if isinstance(value, bool):
        raise DomainError(422, f"{label} must be a number")
    if isinstance(value, str):
        value = value.strip()
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise DomainError(422, f"{label} must be a number") from None
    if math.isnan(number) or math.isinf(number):
        raise DomainError(422, f"{label} must be a finite number")
    if minimum is not None and number < minimum:
        raise DomainError(422, f"{label} must be at least {minimum}")
    if maximum is not None and number > maximum:
        raise DomainError(422, f"{label} must be at most {maximum}")
    return number


def as_text(value, label: str, *, max_length: int = 120):
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    value = value.strip()
    if not value:
        return None
    if len(value) > max_length:
        raise DomainError(422, f"{label} is too long (max {max_length} characters)")
    return value


@dataclass(frozen=True)
class OptionSpec:
    option_index: int
    tile_id: int | None
    calibration_id: int | None
    tile_code: str | None
    tile_revision: int | None
    slope_deg: float


@dataclass(frozen=True)
class BaySpec:
    index: int
    span_id: int | None
    span_code: str | None
    tile_count: int
    rain_mm_h: float
    crosswind_m_s: float
    options: tuple[OptionSpec, ...]


@dataclass(frozen=True)
class NormalizedOrder:
    street_code: str | None
    street_name: str | None
    street_id: int | None
    order_code: str | None
    idempotency_key: str | None
    bays: tuple[BaySpec, ...]


def _span_ref(value, label: str) -> tuple[int | None, str | None]:
    if value is None:
        return None, None
    if isinstance(value, dict):
        value = pick(value, ("span_id", "spanId", "id", "span_code", "spanCode", "code"))
    if isinstance(value, int) and not isinstance(value, bool):
        return value, None
    text = as_text(value, label, max_length=40)
    if text is None:
        return None, None
    if text.isdigit():
        return int(text), None
    return None, text


def _tile_ref(option: dict) -> tuple[int | None, str | None, int | None]:
    tile_value = pick(option, NUMERIC_ALIASES["tile_id"])
    tile_code = as_text(pick(option, NUMERIC_ALIASES["tile_code"]), "tile code", max_length=40)
    tile_revision = as_int(
        pick(option, NUMERIC_ALIASES["tile_revision"]), "tile revision", minimum=1, maximum=99,
    )
    if isinstance(tile_value, dict):
        tile_id = as_int(pick(tile_value, ("id", "tile_id", "tileId")), "tile id", minimum=1)
        tile_code = tile_code or as_text(pick(tile_value, ("code", "tile_code")), "tile code", max_length=40)
        tile_revision = tile_revision or as_int(
            pick(tile_value, ("revision", "rev")), "tile revision", minimum=1, maximum=99,
        )
    elif isinstance(tile_value, str) and not tile_value.strip().isdigit():
        # A bare tile string is the tile version code (e.g. {"tile": "WK-25"}).
        tile_code = tile_code or as_text(tile_value, "tile code", max_length=40)
        tile_id = None
    else:
        tile_id = as_int(tile_value, "tile id", minimum=1)
    return tile_id, tile_code, tile_revision


def normalize_order(body, header_key: str | None = None, path_street_ref: str | None = None) -> NormalizedOrder:
    data = body.model_dump() if hasattr(body, "model_dump") else dict(body)
    key = as_text(header_key, "Idempotency-Key", max_length=120) or as_text(
        pick(data, IDEMPOTENCY_KEYS), "idempotency key", max_length=120,
    )
    street_code = as_text(pick(data, STREET_CODE_KEYS), "street code", max_length=64)
    street_name = as_text(pick(data, STREET_NAME_KEYS), "street name", max_length=90)
    street_id = as_int(pick(data, STREET_ID_KEYS), "street id", minimum=1)
    order_code = as_text(pick(data, ORDER_CODE_KEYS), "order code", max_length=64)

    raw_bays = pick(data, BAY_LIST_KEYS)
    if isinstance(raw_bays, (list, tuple)) and not raw_bays:
        raw_bays = None
    if raw_bays is None:
        raise DomainError(422, "Street order requires at least one bay report (spans/bays)")
    if not isinstance(raw_bays, (list, tuple)):
        raise DomainError(422, "Bay reports must be a list")

    bays: list[BaySpec] = []
    for bay_index, raw_bay in enumerate(raw_bays):
        if not isinstance(raw_bay, dict):
            raise DomainError(422, f"Bay {bay_index + 1} must be an object")
        span_id, span_code = _span_ref(
            pick(raw_bay, ("span_id", "spanId", "span_code", "spanCode", "span", "code")),
            f"bay {bay_index + 1} span",
        )
        tile_count = as_int(
            pick(raw_bay, NUMERIC_ALIASES["tile_count"]), f"bay {bay_index + 1} tile_count",
            minimum=1, maximum=1_000_000,
        )
        if tile_count is None:
            raise DomainError(422, f"Bay {bay_index + 1} requires tile_count (tiles needed)")
        rain = as_float(
            pick(raw_bay, NUMERIC_ALIASES["rain_mm_h"]), f"bay {bay_index + 1} rain_mm_h",
            minimum=3, maximum=180,
        )
        if rain is None:
            raise DomainError(422, f"Bay {bay_index + 1} requires rain_mm_h operating condition")
        wind = as_float(
            pick(raw_bay, NUMERIC_ALIASES["crosswind_m_s"]), f"bay {bay_index + 1} crosswind_m_s",
            minimum=-12, maximum=12,
        )
        if wind is None:
            raise DomainError(422, f"Bay {bay_index + 1} requires crosswind_m_s operating condition")

        raw_options = pick(raw_bay, OPTION_LIST_KEYS)
        if not isinstance(raw_options, (list, tuple)) or not raw_options:
            raise DomainError(422, f"Bay {bay_index + 1} requires at least one alternative placement")

        bay_angle_fallback = as_float(
            pick(raw_bay, NUMERIC_ALIASES["slope_deg"]), f"bay {bay_index + 1} slope_deg",
            minimum=3, maximum=40,
        )
        options: list[OptionSpec] = []
        for option_index, raw_option in enumerate(raw_options):
            if not isinstance(raw_option, dict):
                raise DomainError(422, f"Bay {bay_index + 1} option {option_index + 1} must be an object")
            tile_id, tile_code, tile_revision = _tile_ref(raw_option)
            calibration_id = as_int(
                pick(raw_option, NUMERIC_ALIASES["calibration_id"]),
                f"bay {bay_index + 1} option {option_index + 1} calibration_id", minimum=1,
            )
            slope = as_float(
                pick(raw_option, NUMERIC_ALIASES["slope_deg"]),
                f"bay {bay_index + 1} option {option_index + 1} slope_deg", minimum=3, maximum=40,
            )
            if slope is None:
                slope = bay_angle_fallback
            if slope is None:
                raise DomainError(422, f"Bay {bay_index + 1} option {option_index + 1} requires a laying angle")
            if tile_id is None and tile_code is None and calibration_id is None:
                raise DomainError(422, f"Bay {bay_index + 1} option {option_index + 1} must name a tile version or calibration")
            options.append(OptionSpec(
                option_index=option_index, tile_id=tile_id, calibration_id=calibration_id,
                tile_code=tile_code, tile_revision=tile_revision, slope_deg=slope,
            ))
        bays.append(BaySpec(
            index=bay_index, span_id=span_id, span_code=span_code, tile_count=tile_count,
            rain_mm_h=rain, crosswind_m_s=wind, options=tuple(options),
        ))

    if path_street_ref and street_code is None and street_id is None:
        ref = path_street_ref.strip()
        if ref.isdigit():
            street_id = int(ref)
        else:
            street_code = as_text(ref, "street code", max_length=64)

    return NormalizedOrder(
        street_code=street_code or f"STREET-{len(bays)}-SPANS",
        street_name=street_name, street_id=street_id, order_code=order_code,
        idempotency_key=key, bays=tuple(bays),
    )


@dataclass
class CandidateResult:
    bay_index: int
    option_index: int
    span_id: int
    span_code: str
    tile_count: int
    slope_deg: float
    rain_mm_h: float
    crosswind_m_s: float
    lip_projection_mm: int
    protection_line_mm: int
    tile_id: int | None = None
    tile_code: str | None = None
    tile_revision: int | None = None
    calibration_id: int | None = None
    predicted_from_wall_mm: float | None = None
    estimated_upper_mm: float | None = None
    margin_mm: float | None = None
    margin_cents: int | None = None
    eligible: bool = False
    safe: bool = False
    reason: str | None = None

    def dict(self) -> dict:
        return {
            "bay_index": self.bay_index,
            "option_index": self.option_index,
            "span_id": self.span_id,
            "span_code": self.span_code,
            "tile_count": self.tile_count,
            "tile_id": self.tile_id,
            "tile_code": self.tile_code,
            "tile_revision": self.tile_revision,
            "calibration_id": self.calibration_id,
            "slope_deg": self.slope_deg,
            "rain_mm_h": self.rain_mm_h,
            "crosswind_m_s": self.crosswind_m_s,
            "lip_projection_mm": self.lip_projection_mm,
            "protection_line_mm": self.protection_line_mm,
            "predicted_from_wall_mm": self.predicted_from_wall_mm,
            "estimated_upper_mm": self.estimated_upper_mm,
            "margin_mm": self.margin_mm,
            "safe": self.safe,
            "eligible": self.eligible,
            "reason": self.reason,
        }


def resolve_span_ref(conn, bay: BaySpec) -> dict:
    if bay.span_id is not None:
        return arcade_book.span(conn, bay.span_id)
    if bay.span_code:
        row = conn.execute(
            "SELECT * FROM arcade_spans WHERE span_code=%s", (bay.span_code,),
        ).fetchone()
        if row is None:
            raise DomainError(404, f"Arcade span {bay.span_code} not found")
        return row
    raise DomainError(422, "Each bay must reference span_id or span_code")


def _resolve_tile(conn, option: OptionSpec) -> dict:
    if option.tile_id is not None:
        return rig_book.tile(conn, option.tile_id)
    if option.tile_code:
        if option.tile_revision is not None:
            row = conn.execute(
                "SELECT * FROM tile_profiles WHERE code=%s AND revision=%s",
                (option.tile_code, option.tile_revision),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM tile_profiles WHERE code=%s ORDER BY revision DESC LIMIT 1",
                (option.tile_code,),
            ).fetchone()
        if row is None:
            raise DomainError(404, f"Tile version {option.tile_code} not found")
        return row
    raise DomainError(422, "Placement must name a tile version")


def _latest_ready_calibration(conn, tile_id: int) -> dict | None:
    return conn.execute(
        """
        SELECT c.id, c.tile_id, c.model, j.status AS job_status,
               t.code AS tile_code, t.revision AS tile_revision
        FROM tile_calibrations c
        JOIN jobs j ON j.id = c.job_id
        JOIN tile_profiles t ON t.id = c.tile_id
        WHERE c.tile_id=%s AND j.status='succeeded' AND c.model IS NOT NULL
        ORDER BY c.id DESC LIMIT 1
        """,
        (tile_id,),
    ).fetchone()


def _resolve_model(conn, option: OptionSpec):
    """Return (calibration_id, tile_id, tile_code, tile_revision, model|None)."""
    if option.calibration_id is not None:
        cal = calibrations.calibration(conn, option.calibration_id)
        model = cal["model"] if cal["job_status"] == "succeeded" else None
        return cal["id"], cal["tile_id"], cal["tile_code"], cal["tile_revision"], model
    tile = _resolve_tile(conn, option)
    cal = _latest_ready_calibration(conn, tile["id"])
    if cal is None:
        return None, tile["id"], tile["code"], tile["revision"], None
    return cal["id"], tile["id"], tile["code"], tile["revision"], cal["model"]


def evaluate_option(conn, bay: BaySpec, option: OptionSpec, span: dict) -> CandidateResult:
    line = limit_mm(span)
    result = CandidateResult(
        bay_index=bay.index, option_index=option.option_index, span_id=span["id"],
        span_code=span["span_code"], tile_count=bay.tile_count, slope_deg=option.slope_deg,
        rain_mm_h=bay.rain_mm_h, crosswind_m_s=bay.crosswind_m_s,
        lip_projection_mm=span["lip_projection_mm"], protection_line_mm=line,
        tile_id=option.tile_id, calibration_id=option.calibration_id,
        tile_code=option.tile_code, tile_revision=option.tile_revision,
    )
    calibration_id, tile_id, tile_code, tile_revision, model = _resolve_model(conn, option)
    result.calibration_id = calibration_id
    result.tile_id = tile_id
    result.tile_code = tile_code
    result.tile_revision = tile_revision
    if model is None:
        result.reason = "Tile version has no completed calibration fit"
        return result
    try:
        distance = predict_mm(model, {
            "slope_deg": option.slope_deg,
            "rain_mm_h": bay.rain_mm_h,
            "crosswind_m_s": bay.crosswind_m_s,
        })
    except DomainError as exc:
        result.reason = exc.detail
        return result
    predicted = round(span["lip_projection_mm"] + distance, 2)
    upper = round(predicted + model["holdout_p90_absolute_error_mm"], 2)
    margin = round(line - upper, 2)
    result.predicted_from_wall_mm = predicted
    result.estimated_upper_mm = upper
    result.margin_mm = margin
    result.margin_cents = int(round(margin * 100))
    result.eligible = True
    result.safe = upper <= line
    if not result.safe:
        result.reason = "Estimated upper bound enters the protected strip"
    return result


def evaluate_bay(conn, bay: BaySpec, span: dict) -> list[CandidateResult]:
    return [evaluate_option(conn, bay, option, span) for option in bay.options]


@dataclass
class PlanChoice:
    combo: tuple[CandidateResult, ...]
    min_margin_cents: int
    min_margin_mm: float
    total_margin_mm: float
    demand: dict[int, int]
    order_tuple: tuple[int, ...]


def _demand(combo: tuple[CandidateResult, ...]) -> dict[int, int]:
    demand: dict[int, int] = {}
    for candidate in combo:
        demand[candidate.tile_id] = demand.get(candidate.tile_id, 0) + candidate.tile_count  # type: ignore[arg-type]
    return demand


def choose_plan(evaluated: list[list[CandidateResult]], available: dict[int, int] | None = None) -> PlanChoice | None:
    """Exhaustive maximin choice over one safe alternative per bay."""
    groups = [[c for c in bay if c.eligible and c.safe] for bay in evaluated]
    if any(not group for group in groups):
        return None
    best: PlanChoice | None = None
    best_rank: tuple[int, int] | None = None
    for combo in itertools.product(*groups):
        demand = _demand(combo)
        if available is not None and any(quantity > int(available.get(tile_id, 0)) for tile_id, quantity in demand.items()):
            continue
        min_cents = min(c.margin_cents for c in combo)  # type: ignore[type-var]
        sum_cents = sum(c.margin_cents for c in combo)  # type: ignore[arg-type]
        order_tuple = tuple(c.option_index for c in combo)
        rank = (min_cents, sum_cents)
        if best is None or best_rank is None or rank > best_rank or (
            rank == best_rank and order_tuple < best.order_tuple
        ):
            best = PlanChoice(
                combo=combo,
                min_margin_cents=min_cents,
                min_margin_mm=round(min(c.margin_mm for c in combo), 2),  # type: ignore[arg-type]
                total_margin_mm=round(sum(c.margin_mm for c in combo), 2),  # type: ignore[arg-type]
                demand=demand,
                order_tuple=order_tuple,
            )
            best_rank = rank
    return best


def plan_fits_stock(choice: PlanChoice, available: dict[int, int]) -> bool:
    return all(quantity <= int(available.get(tile_id, 0)) for tile_id, quantity in choice.demand.items())


def diagnostics(evaluated: list[list[CandidateResult]]) -> list[dict]:
    rows = []
    for bay in evaluated:
        for candidate in bay:
            if not candidate.eligible or not candidate.safe:
                rows.append(candidate.dict())
    return rows


def plan_snapshot(choice: PlanChoice, *, reselected: bool, preferred: PlanChoice | None = None) -> dict:
    return {
        "objective": "maximize the minimum protection-line margin across bays",
        "rule": "margin_mm = protection_line_mm - estimated_upper_mm; protection_line = pedestrian_line_mm - clearance_mm",
        "reselected_after_stock": reselected,
        "min_margin_mm": choice.min_margin_mm,
        "total_margin_mm": choice.total_margin_mm,
        "preferred_min_margin_mm": preferred.min_margin_mm if preferred is not None else choice.min_margin_mm,
        "demand": {str(tile_id): quantity for tile_id, quantity in sorted(choice.demand.items())},
        "selection_order": list(choice.order_tuple),
        "selections": [candidate.dict() for candidate in choice.combo],
    }
