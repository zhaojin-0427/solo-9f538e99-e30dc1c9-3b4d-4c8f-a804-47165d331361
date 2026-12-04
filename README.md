# 音箱延时单调音服务

同一座区能听到两路音箱的重音时，给各路音箱加非负整数延时（毫秒），
让每个座区**调整后的整个实测时差区间**都落在允许误差内，并使
**单路所加的最大延时尽可能小**。

- 框架：FastAPI + SQLite（标准库 `sqlite3`，无 ORM）
- 音箱路数：至多 8 路，每路有独立的非负整数加时上限
- 测量按**整版快照**版本化：每次成批更正生成递增新版号，旧版不可变
- 试听：交叠座区可单听一路（另一路按签发时的测量静音），由本地
  模拟机架执行开关切换，支持延后回执、拒绝与占用恢复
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
| PUT | `/api/v1/rack/channels` | 设置模拟机架各路初始开关与开关请求行为 |
| GET | `/api/v1/rack/channels` | 查看机架实际开关与线路占用 |
| POST | `/api/v1/rack/channels/{channel_id}/receipt` | 模拟机架延后回执送达 |
| POST | `/api/v1/auditions` | 开测试听（已签发单号 + 座区 + 要听的一路） |
| GET | `/api/v1/auditions` | 试听列表，可按状态过滤 |
| GET | `/api/v1/auditions/{audition_id}` | 试听状态与每路回执 |
| POST | `/api/v1/auditions/{audition_id}/end` | 结束试听，释放本次占用 |

## 试听与模拟机架

场务在交叠座区可以单听一路，确认重音从哪边来：开测时填**已签发**
调音单号、座区和要听的一路，服务按**签发时的测量**（该单所用版号
的快照）找到该静音的另一路——要听的一路开、另一路静音，两路都经
机架确认后才算开测。

**模拟机架**（`app/rack.py`）按路配置开关请求的处置行为：

| behavior | 含义 |
| --- | --- |
| `ack` | 立即切换并回执 |
| `delay` | 先切换、回执延后（由 `POST .../receipt` 模拟送达） |
| `reject` | 拒绝本次开关请求（开关不动） |

规则：

- 等待回执与已开测的试听**都占用线路**；等回执时不共用音箱的试听
  仍可开测。
- 共用一路时，开关要求**相同可并行**（引用计数），**相反则整笔
  退回**（`409`，不产生任何记录）。
- 机架拒绝某路则开测失败：响应 `200`、`status="failed"`，
  `failed_channels` 报出错线路；失败只释放本次占用，已切换的开关
  随释放恢复。
- 失败或结束都只释放本次占用；一路的**最后一场释放后**，恢复该路
  首次占用前的开关（机架配置接口在占用期间也不允许改动该路开关）。
- `GET /api/v1/rack/channels` 可见机架实际开关、占用数与恢复基线；
  `GET /api/v1/auditions/{id}` 可见试听状态与每路回执。

### 试听快速试用（curl）

```bash
# 设置各路初始开关与行为（B 先切换再延后回执）
curl -s -X PUT localhost:8000/api/v1/rack/channels \
  -H 'Content-Type: application/json' \
  -d '{"channels":[{"channel_id":"A","switch_on":true,"behavior":"ack"},
       {"channel_id":"B","switch_on":true,"behavior":"delay"}]}'

# 开测：zone-1 单听 A（B 自动静音）-> B 已切关但回执未到，status=waiting
curl -s -X POST localhost:8000/api/v1/auditions \
  -H 'Content-Type: application/json' \
  -d '{"sheet_id":"<已签发单号>","area_id":"zone-1","listen_channel":"A"}'

# 模拟机架延后回执送达 -> 两路确认，status=started
curl -s -X POST localhost:8000/api/v1/rack/channels/B/receipt

# 结束试听 -> 释放占用，B 恢复占用前的开关
curl -s -X POST localhost:8000/api/v1/auditions/<试听编号>/end
```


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
- `tests/test_audition.py`：试听占用/共用并行、相反要求整笔退回、
  延后回执、机架拒绝报出错线路、末位释放恢复占用前开关。
