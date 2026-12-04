# 音箱延时单调音服务

同一座区能听到两路音箱的重音时，给各路音箱加非负整数延时（毫秒），
让每个座区**调整后的整个实测时差区间**都落在允许误差内，并使
**单路所加的最大延时尽可能小**。

- 框架：FastAPI + SQLite（标准库 `sqlite3`，无 ORM）
- 音箱路数：至多 8 路，每路有独立的非负整数加时上限
- 测量按**整版快照**版本化：每次成批更正生成递增新版号，旧版不可变
- 容器：Docker Compose 一键启动，访问 `http://localhost:8000/docs` 试开调音单

## 计算模型

座区 z 实测“前一路 a 减后一路 b”的到达时差区间为 `[lo, hi]`，
允许误差 `tol`（毫秒，对称容差）。各路加延时 `d_i`，令
`Δ = d_a − d_b`，调整后区间为 `[lo−Δ, hi−Δ]`，要求整体落入
`[−tol, tol]`，等价于两条差约束：

```
lo − Δ ≥ −tol  ->  d_a − d_b ≤ lo + tol
hi − Δ ≤  tol  ->  d_b − d_a ≤ tol − hi
```

连同每路边界 `0 ≤ d_i ≤ cap_i`，全部是整数差约束。求解器
（`app/solver.py`）把差约束建成带权有向图，用 Bellman-Ford 判
负环定可行性，并对各路统一上界 C 二分，得到最小化单路最大延时的
最优整数解。无解时贪心定位尽量小的冲突座区子集返回。

> 必要条件：区间宽度 `hi−lo` 不能超过 `2·tol`，否则任何延时都
> 无法把整个区间压进容差带，求解器会直接判无解并列出该座区。

## 启动

```bash
docker compose up --build
# 打开交互文档
open http://localhost:8000/docs   # Linux: xdg-open ...
```

数据保存在命名卷 `delay-data` 内的 SQLite 文件
（`/data/delay_tuning.db`）。首次启动自动建表并写入一版
3 路音箱、2 个座区（B 为共用音箱）的示例测量。

本地不使用 Docker 时：

```bash
pip install -r requirements.txt
DELAY_DB_PATH=./data/delay_tuning.db uvicorn app.main:app --reload
```

## 主要接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/corrections` | 成批更正（upsert 音箱/座区、删除），返回新版整版快照 |
| GET | `/api/v1/versions/latest` | 最新整版测量 |
| GET | `/api/v1/versions/{version}` | 按版号查阅（旧版不可变） |
| POST | `/api/v1/sheets/issue` | 算单并签发，返回各路延时与所用版号 |
| GET | `/api/v1/sheets/{sheet_id}` | 按调音单号查阅 |
| GET | `/api/v1/sheets/by-version/{version}` | 按测量版号查该版下的调音单 |
| GET | `/api/v1/sheets?status=issued` | 列表，可按状态过滤 |

### 算单期间换版的处理

`POST /api/v1/sheets/issue` 请求体：

```json
{ "expected_version": 3, "accept_newer_version": false }
```

- 省略 `expected_version`：直接按最新版算并签发。
- 给出版号且期间测量已换版：
  - `accept_newer_version=false`（默认）：不签发，返回 `409`，
    响应体 `status="stale"` 并带 `latest_version` 供重试，同时落库
    一条 stale 记录可追溯。
  - `accept_newer_version=true`：按最新版重新计算并签发，
    响应中的 `measured_version` 即实际使用的新版号。
- 无解时返回 `200`，`status="infeasible"`，`infeasible_areas`
  列出无法同时达标的座区；此前已签发的调音单不受影响，仍按原版号查阅。

### 快速试用（curl）

```bash
# 按最新版签发
curl -s -X POST localhost:8000/api/v1/sheets/issue \
  -H 'Content-Type: application/json' -d '{}' | python -m json.tool

# 成批更正：把 zone-1 的容差改成 3ms，其余沿用旧版，拿到新版号
curl -s -X POST localhost:8000/api/v1/corrections \
  -H 'Content-Type: application/json' \
  -d '{"areas":[{"area_id":"zone-1","front_channel":"A","rear_channel":"B",
       "diff_low_ms":-2,"diff_high_ms":3,"tolerance_ms":3}],"note":"现场复测"}'
```

## 测试

```bash
pip install -r requirements.txt
pip install pytest httpx
pytest -q
```

- `tests/test_solver.py`：差约束正确性、60 组随机小实例与全枚举
  对照（可行性 + 最小最大延时）、无解定位、输入校验。
- `tests/test_api.py`：共用音箱全流程、算单时更正换版与 stale 重试、
  无解保留旧单、8 路上限与请求校验。
