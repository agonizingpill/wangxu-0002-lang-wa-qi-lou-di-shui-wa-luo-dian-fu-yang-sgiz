-- 整街一起试摆：瓦版库存、街分组、整街开单与各跨配瓦明细。

-- 每个瓦版（tile_profiles 的 code+revision）一行在库数量；扣瓦在开单事务内原子完成。
CREATE TABLE tile_stock (
    tile_id bigint PRIMARY KEY REFERENCES tile_profiles(id),
    quantity integer NOT NULL CHECK (quantity >= 0),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- 街：若干骑楼檐段（arcade_spans）的物理分组。
CREATE TABLE streets (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    street_code text NOT NULL UNIQUE,
    street_name text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE street_spans (
    street_id bigint NOT NULL REFERENCES streets(id) ON DELETE CASCADE,
    span_id bigint NOT NULL REFERENCES arcade_spans(id) ON DELETE CASCADE,
    position integer NOT NULL DEFAULT 0 CHECK (position >= 0),
    PRIMARY KEY (street_id, span_id)
);
CREATE INDEX street_spans_span ON street_spans(span_id);

-- 整街试摆单（开单头）。幂等键保证断线重试不重复开单、不重复扣瓦。
CREATE TABLE street_orders (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_code text NOT NULL UNIQUE,
    street_code text NOT NULL,
    street_name text,
    street_id bigint REFERENCES streets(id),
    idempotency_key text UNIQUE,
    status text NOT NULL DEFAULT 'opened' CHECK (status IN ('opened', 'void')),
    requested_by bigint NOT NULL REFERENCES users(id),
    request_payload jsonb NOT NULL,
    plan jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX street_orders_created ON street_orders(created_at DESC, id DESC);
CREATE INDEX street_orders_street ON street_orders(street_code);

-- 每跨选中的配瓦摆法，以及随单一起生效的 span_trials 试摆单。
CREATE TABLE street_order_items (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id bigint NOT NULL REFERENCES street_orders(id) ON DELETE CASCADE,
    span_id bigint NOT NULL REFERENCES arcade_spans(id),
    span_trial_id bigint NOT NULL REFERENCES span_trials(id),
    tile_id bigint NOT NULL REFERENCES tile_profiles(id),
    calibration_id bigint NOT NULL REFERENCES tile_calibrations(id),
    tile_count integer NOT NULL CHECK (tile_count BETWEEN 1 AND 1000000),
    option_index integer NOT NULL DEFAULT 0 CHECK (option_index >= 0),
    slope_deg double precision NOT NULL CHECK (slope_deg BETWEEN 3 AND 40),
    rain_mm_h double precision NOT NULL CHECK (rain_mm_h BETWEEN 3 AND 180),
    crosswind_m_s double precision NOT NULL CHECK (crosswind_m_s BETWEEN -12 AND 12),
    predicted_from_wall_mm double precision NOT NULL,
    estimated_upper_mm double precision NOT NULL CHECK (estimated_upper_mm >= predicted_from_wall_mm),
    protection_line_mm integer NOT NULL,
    margin_mm double precision NOT NULL,
    UNIQUE (order_id, span_id)
);
CREATE INDEX street_order_items_span ON street_order_items(span_id);
CREATE INDEX street_order_items_trial ON street_order_items(span_trial_id);

-- 扣瓦流水：与各跨试摆单同事务生效，便于追溯每单扣了哪些瓦版。
CREATE TABLE tile_deductions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id bigint NOT NULL REFERENCES street_orders(id) ON DELETE CASCADE,
    tile_id bigint NOT NULL REFERENCES tile_profiles(id),
    quantity integer NOT NULL CHECK (quantity > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (order_id, tile_id)
);
