# 物流承运商招标调度服务

货主发布运输需求，承运商参与竞标报价，系统根据报价时效和运力评分自动匹配中标方并生成调度指令，衔接电子运单和签收对账。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 到货补证回执（缺少到站凭证时的签收优化）

当司机离线、缺少终点凭证时，不再把整票运单直接置为已签收。新增独立上下文 `app/services/arrival_proof.py` + `app/arrival_router.py`，数据持久化在 `backend/runtime/arrival_proof.sqlite3`（可用 `ARRIVAL_DB` 覆盖；与通用库 `WORKBENCH_DB` 一样跨重启保留），并把部分/全部签收投影到既有 `waybill` / `receipt` 模块。

业务规则（由服务层强制）：

- 凭证效力：**终点上报**、**终点仓核实的纸单** 可作为最终到货凭证；**中转站上报**、**仅有预约时间** 无效。
- 件级交付：只有「已实际卸货 + 具备有效终证」的件计入补证回执的 `可入库数量` 与财务核账；未交件不算入库、不生成核账记录。
- 仓库归属：只有归属最终仓的收货员能确认该笔交付；其他仓的相同纸单编号返回 403（成都仓 A19 不能确认武汉仓 A19）。
- 资格去重：同一纸单（按 `纸单编号@终点仓`）与司机多次补报只形成**一次到货资格**，重复上报幂等。
- 货位排他：最终货台 12 个货位（`CW-01..CW-12`）三态 `空闲/预留/占用`，预留与占用都是有效占用，同一货位同一时刻至多一个有效占用；已受理未核完的货可预留货位，凭证齐备的已验货也可直接分配空位；争用方进入 `slot_requests` 续办队列，货位释放后沿**原申请号** FIFO 续办。
- 编号复用：收货员取得的**原受理号**（如 `SL-A19-001`）贯穿更正、确认、补收重试；首次确认生成的**原签收编号**（如 `QS-A19`）在补证后继续累计，不新开编号；历史已签收运单仍可按原回执编号读取（`GET /api/arrival-proof/signoffs/RECE-0001` 回退到通用 receipt 模块）。

主要接口（前缀 `/api/arrival-proof`，请求体使用中文字段）：

| 动作 | 方法与路径 |
| --- | --- |
| 规则常量/看板 | `GET /meta`、`GET /overview` |
| 纸单登记（形成唯一资格） | `POST /papers`、`GET /papers` |
| 件级卸货登记（可自动分货位） | `POST /unloads` |
| 凭纸单受理，取原受理号 | `POST /acceptances`、`GET /acceptances/{no}` |
| 核验员更正卸货并出具补证回执 | `POST /corrections` |
| 司机补报中转/终点（去重、判效力） | `POST /reports`、`GET /qualifications` |
| 货位预留/释放/申请/移库/队列泵 | `POST /slots/reserve`、`/slots/release`、`/slots/apply`、`/slots/move-internal`、`/slots/queue/pump`；`GET /slots`、`GET /queue` |
| 用原受理号确认已交付件 | `POST /acceptances/{no}/confirm` |
| 库管沿原受理补收重试（含队列续办） | `POST /acceptances/{no}/supplement-retry` |
| 按原签收编号追溯货位与核账 | `GET /signoffs/{sign_no}`、`GET /reconciliations`、`GET /receipts` |

同一回执也注册为通用资源模块 `arrival_proof`，可走 `GET/POST /api/arrival_proof` 与 `POST /api/arrival_proof/{id}/actions`（动作 `确认补证`）。

### A19 端到端场景（含真实重启）

`backend/tests/test_arrival_proof.py` 用临时库逐拍复现 A19/B20 全流程并断言全部不变量（随 `make test` 运行，共 42 个测试）。

对运行中的服务可执行 HTTP 走查脚本（标准库，无需额外依赖）：

```sh
# 1) 启动干净服务（首次会自动建库播种）
cd backend && .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
# 2) 另一个终端：阶段一（受理12→更正11→补证回执11→预留CW-12→B20排队→确认前11件/核账11）
PYTHONIOENCODING=utf-8 .venv/bin/python scripts/run_arrival_scenario.py phase1
# 3) 重启 uvicorn（Ctrl-C 后重新启动，验证持久化）
# 4) 阶段二（中转补报无效/终点补报有效且去重→P01移入仓内腾出CW-01→P12卸入→
#    沿原受理补收，QS-A19增至12件核账→B20沿原申请续办CW-12入库→终态核对）
PYTHONIOENCODING=utf-8 .venv/bin/python scripts/run_arrival_scenario.py phase2
```

脚本内置 27 + 50 条断言，输出三问结论：B20 在争用时刻不能入库、排队续办；A19 在第 12 件卸货前可核账 11 件；重启补报与补收后 A19 核账 12 件、B20 核账 1 件，12 个货位唯一占用，迟到报站未增加任何到货资格。
