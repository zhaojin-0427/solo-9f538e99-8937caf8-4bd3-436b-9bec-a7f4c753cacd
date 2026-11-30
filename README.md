# 公益配捐单场 API

一笔公益捐款可由多家赞助方共同配捐。FastAPI + SQLite，金额全部按**整数分**记。
Swagger UI：启动后访问 `http://localhost:8000/docs`。

## 启动

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000/docs
```

SQLite 落在命名卷 `matching_data`（容器内 `/data/matching.db`），重启/重建容器后数据仍在。
本地非容器运行：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
```

## 流程

1. `POST /sponsors` 登记赞助方：名称、额度（分）、可配项目列表。
2. `POST /donations` 登记捐款：捐赠人、项目、金额（分）。
3. `POST /trials` 全场试算，返回逐笔捐款的各家出资与赞助方余额。
   每次提交都得到新试算号；同一 `state_version` 下的多次试算共用一份快照
   （捐款与出资明细只落一份库），旧试算号查找与开单结果一致。
4. `POST /vouchers` 凭试算给**单笔**捐款开汇款单，锁定该单上各家金额。
   开单按 `(snapshot_id, donation_id)` 直取该笔明细，不扫描其他捐款。
5. `POST /donations/{id}/refund` 登记退捐（原单保留可查）。
6. `POST /vouchers/{id}/releases` 登记某家已全数收回该单款项，释放该家额度。

## 规则与不变量

- **试算范围**：只纳入未开单且未退捐的捐款；每笔配捐不超过原捐款额。
- **最优性**：先最大化配捐总额；总额相同时按捐款入账顺序逐笔配到最多。
  实现为二分网络最小费用最大流（见 `app/allocator.py`）。
- **开单**：只从试算快照复制金额，不重算全场。试算带 `state_version`；
  待配捐款集合或赞助方可用额度一旦变动（新增捐款/赞助方、退捐、开单、释放额度），
  旧试算即失效，开新单返回 `409`。已完成开单的旧试算号仍可查询当时的全场结果。
- **同笔重报**：同一捐款已有单据时直接返回原单（HTTP `200`，
  响应头 `X-Idempotent-Replay: true`），不重复占额度。
- **退捐**：已开单捐款退捐后单据仍可查询，`donation_refunded=true`；
  退捐本身不自动释放赞助方额度。
- **额度释放**：按「汇款单 × 赞助方」逐笔登记，仅释放该家在该单上的额度；
  重复登记返回 `already_released=true`，不重复释放。单据/释放记录落库，
  重启后可继续登记退回。

## 测试

```bash
pip install -r requirements-dev.txt
pytest -q
```

- `tests/test_allocator.py` 用穷举对照随机实例校验最优性。
- `tests/test_trial.py` 试算规模、并列次序、项目资格。
- `tests/test_voucher.py` 开单锁定、试算失效、幂等重报。
- `tests/test_lifecycle.py` 退捐、额度释放、重启续办。
- `tests/test_scenario.py` 配额交叉与各方先后退回的端到端场景。
- `tests/test_snapshot_dedup.py` 同版本试算共用快照、单笔开单读量、写入失败回滚。
- `tests/test_legacy_volume.py` 旧版 `trials.payload` 卷迁移后照查、照开单。

## 数据与升级

- 试算快照按 `state_version + 内容摘要` 去重：同版本多次试算只存一份明细；
  写入在同一事务内完成，失败则整次回滚，不留残缺试算。
- 旧版卷（`trials` 表带 `payload` 列）在启动时自动迁移，原试算号与已开单据
  保持不变；迁移在单个事务内完成，失败则回滚、旧表原样保留。

## 说明

- 单进程单连接 + 进程内锁保证读改写串行；多副本横向扩展不在本次范围。
- 金额只接受正整数分，接口不做元/分换算。
