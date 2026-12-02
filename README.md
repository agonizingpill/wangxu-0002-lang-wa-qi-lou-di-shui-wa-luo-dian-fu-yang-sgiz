# wangxu-0002 廊瓦 · 骑楼滴水瓦落点复样

西关街廊维护所的 7 人养护班在修补骑楼檐段前，要选新瓦形和铺设角度。以往师傅拍下雨槽标尺，把试验值转抄到纸卡，再拿卷尺去现场。不同瓦版的试验页容易混用，旧值难以追溯，现场雨量不一致的读数也可能漏进签字单。

雨槽人员录入瓦版、CSV 来源和台架滴点。服务按瓦版拟合落点并记录试验范围和留出误差。街面人员带着保护线要求复测，养护班长签发到施工队的安装记录。

## 启动

```sh
cp .env.example .env
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
curl -fsS http://127.0.0.1:18421/health
curl -fsS http://127.0.0.1:18421/openapi.json
```

网关在 `127.0.0.1:18421`，FastAPI 在 `127.0.0.1:19421`，数据库映射于 `127.0.0.1:17921`。Nginx 转发 HTTP，FastAPI 处理动作，worker 执行拟合，PostgreSQL 保存样本、任务和签单，Redis 保存 worker 心跳。数据库与 Redis 各有持久卷。

`.env.example` 中的 `GATEWAY_PORT`、`BACKEND_PORT`、`DB_PORT` 可改宿主机端口。`DB_PASSWORD` 和 `JWT_SECRET` 用于本地演示，`SEED_DEMO` 控制启动 seed。`DEMO_ADMIN_PASSWORD`、`DEMO_OPERATOR_PASSWORD`、`DEMO_VIEWER_PASSWORD` 可覆盖首次建号密码。停止服务可运行 `docker compose down`。

修改源码后可运行 `docker compose up -d --build --wait backend worker gateway` 重建三个应用服务。Python 3.11 依赖见 `backend/requirements.txt`，DDL 位于 `backend/migrations/`，领域路由、存储规则及模型在 `backend/domain/`，JWT、审计和任务队列在 `backend/core/`。项目采用 MIT 许可。

## 演示账号

| 账号 | 本地密码 | 角色动作 |
|---|---|---|
| `operator` | `operator-wangxu-demo` | 登瓦、记台架数据、提交拟合、录街测 |
| `admin` | `admin-wangxu-demo` | 操作员动作、独立签发、查看审计 |
| `viewer` | `viewer-wangxu-demo` | 查瓦版、拟合、安装单和任务 |

```sh
curl -fsS -X POST http://127.0.0.1:18421/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"operator","password":"operator-wangxu-demo"}'
```

业务请求携带 `Authorization: Bearer <access_token>`。角色枚举由 `001_core.sql`、`core/access.py` 和领域路由共同约束。唇形枚举见 `contracts.py` 与 `010_rain_rig.sql`，试样状态见 `030_arcade_fitting.sql`、`fitting.py` 与 `field_checks.py`。

## 一班六步

1. 08:20 在 `GET /tiles` 核对 `WK-21` 一版与 `WK-25` 二版，共 60 条雨槽读数。
2. 08:50 查 `GET /tiles/{id}/rain-trials`，确认 `wk-1-tray-feb05.csv` 为 `WK-21` 留出日记录。
3. 09:10 向 `POST /tiles/{id}/calibrations` 提交拟合，在 `GET /jobs/{id}` 查结果。
4. 10:20 给恩宁路 29 号南跨 `ENNING-29B` 提交 26°、90 mm/h、2 m/s 的试摆。保护边界距墙 930 mm，超线结果留档并转复样。
5. 14:15 录入低雨强候选的现场票。雨强与风速需落在复测容差内。试摆第二版落点 951 mm 时仍要复样，第三版可录 802 mm 与 825 mm 两张现场票。
6. 16:00 由班长调用 `POST /fittings/{id}/sign` 认证第三版。施工队在 `GET /fittings/{id}` 查看摆角、模型估计、现场票和签名。

## 拟合口径

Worker 用坡度、雨强、横风、坡度与雨强的乘积拟合滴水距瓦唇的水平距离。模型为标准化岭回归，正则系数 0.75。最后一个台架自然日整组留出，训练样本只来自更早的台架日。模型保留标准化参数、系数、截距、输入范围和留出绝对误差。

现场估计将瓦唇投影和预测距离相加，再加留出绝对误差的经验 P90 作为选样裕度。瓦版数据太少、留出日工况超出训练范围或者候选角度需外推时，服务会拒绝计算。超保护边界的候选留档为复样。签发须有两组符合计划雨强和横风容差的现场票，且测量录入人和签发人不同。模拟数据用固定公式和确定性偏差生成，模型和现场票用于演练业务顺序。

## 整街一起试摆（040 街单）

一条街的几跨檐段一次提交联试。请求体按跨报告 `tile_count`（用瓦数）、`rain_mm_h`/`crosswind_m_s`（工况）和 `candidates`（备选摆法）；每个摆法给 `tile_id` 或 `calibration_id`（也接受 `tile_code`+`tile_revision`）与 `slope_deg`（摆角）。服务对每个摆法复用同一口径计算 `estimated_upper_mm = 瓦唇投影 + 模型预测 + 留出 P90`，保护线为 `pedestrian_line_mm - clearance_mm`，余量 `margin_mm = 保护线 - 上界`。

配瓦方案在“每跨选一个安全摆法”的全部组合中按**最大最小余量**挑选：先最大化离保护线最近一跨的余量，再最大化全街余量之和，请求中的备选顺序作确定性兜底。任一跨没有安全摆法、任一跨最新试摆为 `awaiting_field`（正在试摆）或 `signed`（已签字），整街返回 409 且不开单、不建试摆单、不扣瓦，并在 `candidate_diagnostics` 里给出每个落选摆法的原因。

库存按瓦版记在 `tile_stock`。开单事务先按 `span_id` 顺序锁跨、再按 `tile_id` 顺序锁库存行；两街并发提交时库存行锁串行化，若首选方案的瓦量已被他街占用，就在同一余量排序下用**当前剩余库存**重选可行方案（响应 `plan.reselected_after_stock=true`）；仍无可行方案则整街 409 `insufficient_stock`。开单时每跨生成一条正式 `span_trials` 修订（可继续录现场票、签发），`street_order_items` 记录配瓦与余量，`tile_deductions` 记录扣瓦流水，扣瓦与试摆单在同一事务提交。

断线重试带同一 `Idempotency-Key` 头（或请求体 `idempotency_key`/`order_code`）即可：重试返回原单（HTTP 200、`replayed=true`），不重复扣瓦、不重复建试摆单；`GET /street-orders/{id 或 order_code 或幂等键}` 可随时查原配瓦结果。

主要接口（`operator`/`admin` 可写，任意登录角色可读）：

```sh
# 预览：只算不开，返回最大最小方案、全候选诊断与当前库存可行性
curl -fsS -X POST http://127.0.0.1:18421/street-orders/preview \
  -H "Authorization: Bearer $TOK" -H 'Content-Type: application/json' -d @street.json

# 开单（幂等键也可放在请求体 idempotency_key；兼容 /streets/orders、/street-batches、/street-trials）
curl -fsS -X POST http://127.0.0.1:18421/street-orders \
  -H "Authorization: Bearer $TOK" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: enning-batch-20260205-01' -d @street.json

curl -fsS http://127.0.0.1:18421/street-orders          -H "Authorization: Bearer $TOK"
curl -fsS http://127.0.0.1:18421/street-orders/1        -H "Authorization: Bearer $TOK"
curl -fsS http://127.0.0.1:18421/streets/ENNING          -H "Authorization: Bearer $TOK"
curl -fsS http://127.0.0.1:18421/tile-stock              -H "Authorization: Bearer $TOK"
curl -fsS -X PUT http://127.0.0.1:18421/tiles/1/stock   -H "Authorization: Bearer $TOK" \
  -H 'Content-Type: application/json' -d '{"quantity":2400}'
```

`street.json` 示例（恩宁路两跨，瓦版用已拟合的标定 id；演示库种子为 `WK-21` 一版库存 2400、`WK-25` 二版库存 1800，街 `ENNING` 含 `ENNING-27A`、`ENNING-29B`）：

```json
{
  "street_code": "ENNING",
  "spans": [
    {
      "span_code": "ENNING-27A", "tile_count": 120,
      "rain_mm_h": 90, "crosswind_m_s": 2,
      "candidates": [
        {"calibration_id": 1, "slope_deg": 26},
        {"calibration_id": 2, "slope_deg": 18},
        {"calibration_id": 2, "slope_deg": 10}
      ]
    },
    {
      "span_code": "ENNING-29B", "tile_count": 80,
      "rain_mm_h": 30, "crosswind_m_s": -2,
      "candidates": [
        {"calibration_id": 1, "slope_deg": 26},
        {"calibration_id": 2, "slope_deg": 26},
        {"calibration_id": 2, "slope_deg": 18}
      ]
    }
  ]
}
```

上例在演示拟合下的最大最小解为 `ENNING-27A` 选 `WK-25` 二版 10°（上界 904.72 mm、余量 125.28 mm）、`ENNING-29B` 选 `WK-25` 二版 18°（上界 838.85 mm、余量 91.15 mm），瓶颈跨余量 91.15 mm，共扣 `WK-25` 二版 200 瓦。
