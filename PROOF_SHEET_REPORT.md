# 校样单（调光前后同格对照）—— 交付说明与自测报告

任务：修复师要拿调光前后的同格样片做对照。在原有「有声胶片返扫单服务」上
新增**开校样单**接口：填返扫单、校样单号、调光前/后两组趟号（同一返扫单内
各 1～8 趟、两组不重叠），只配两组都**实报读成**的**同号画格**（旧库未另记
一笔的重读也算）；每个镜头和每趟最多取一对，**入样镜头数最多**；回包给出
镜头、画格号、前后趟号供工位取片；有趟未回报可先按已报结果开单或只列待报
趟；凑不成对说明原因且单号可再用；同号同组重领给原表，新回报与重启不换样；
同号改组退回。

## 一、做成的功能

### 1. 接口（均在 FastAPI 应用内，/docs 的「校样单」分组可见）

| 方法与路径 | 行为 |
| --- | --- |
| `POST /api/orders/{order_id}/proof-sheets` | 开校样单（主入口，订单路径风格与 claims/plan 一致） |
| `POST /api/proof-sheets` | 等价顶层入口，body 内带 `order_id`（兼容另一种常见写法） |
| `GET /api/proof-sheets/{sheet_no}` | 按校样单号取冻结原表（重启/工位取片） |
| `GET /api/orders/{order_id}/proof-sheets/{sheet_no}` | 按返扫单 + 单号取原表 |
| `GET /api/orders/{order_id}/proof-sheets` | 列该返扫单下已开校样单 |

请求体规范字段：`sheet_no`、`before_passes`、`after_passes`（各 1～8 个正整数、
组内不重复）、`pending_mode`（`open` 默认 / `wait`）、顶层入口的 `order_id`。
为兼容不同调用习惯，另接受别名 `proof_sheet_no/proof_no/sheet_code`、
`before_pass_seqs/before_pass_ids/before_group/before`、`after_*`、`mode`、
`order`（在 Pydantic before-validator 中归一）。趟号按返扫单内 `seq`（第 N 趟）
解析，seq 未命中再回退全局 scan `id`；不属于本单的趟返回 422
`PASS_NOT_IN_ORDER` 并附可用趟号。

### 2. 配样算法（精确最优，非贪心）

- 证据：新增 `scan_pic_frames(scan_id, frame_no)` 逐趟记录每次回报的画格，
  报告接口 `report_scan` 现在对每个 `pic_read` 都写该表（含重读）；同时把旧
  账本 `reads` 中 `path='pic'` 且带 `scan_id` 的首笔归属并入证据，兼容旧库。
- 候选：画格号 `f` 同时被前组某趟、后组某趟实报，且 `f` 落在某个镜头
  `[pic_start, pic_end]` 内，才成为候选；同一 `(镜头, 前趟, 后趟)` 取最小
  公共画格号作为确定性样格。
- 约束：每个镜头至多 1 对、每趟（前后两组共 16 个以内）至多 1 对；目标最大化
  配对数（= 入样镜头数）。实现为**按镜头分层的双趟位掩码 DP**
  （`app/service.py: maximize_proof_pairs`），状态 `(used_before_mask,
  used_after_mask)`，精确求解并回溯出确定性方案；另有 300 组随机小例与暴力
  枚举对拍验证最优性。

### 3. 单号生命周期与冻结语义

- 成单：新单落库 `proof_sheets`（含完整 `result_json` 冻结回包）+
  `proof_pairs` 明细，HTTP **201**。
- 重领：同 `sheet_no` 且两组趟号（排序后）相同 → 返回冻结原表，HTTP **200**、
  `recollect=true`，**不重算**；新回报、进程重启均不换样（已用真实 uvicorn
  重启进程验证）。
- 同号改组：HTTP **409 `PROOF_SHEET_GROUP_MISMATCH`**，`details` 带原组与
  请求组，原表不动；单号跨返扫单使用 → 409 `SHEET_NO_TAKEN`。
- 凑不成对：HTTP **200** `status="no_pairs"`，给 `reason_code`
  （`NO_COMMON_REPORTED_FRAME` / `NO_PASS_REPORTED` /
  `COMMON_FRAME_OUTSIDE_SHOT`）与诊断（两组公共画格、镜头内公共格、候选镜头、
  各侧已报趟数、待报趟），**不写库**，单号可立即再用（测试覆盖换组重开成功）。
- 待报趟：所选趟 `status='open'` 即列入 `pending_passes`。
  `pending_mode="open"`（默认）按当前已报证据开单（哪怕只配出部分镜头），
  回包 `note` 提示仍有 N 趟未回报，样表照常冻结；`pending_mode="wait"` 不建单，
  返回 `status="pending_reports"` 与待报清单，修复师稍后用同单号同两组再来。

### 4. 改动文件

| 文件 | 改动 |
| --- | --- |
| `app/db.py` | SCHEMA 新增 `scan_pic_frames`、`proof_sheets`、`proof_pairs` 及索引（`CREATE TABLE IF NOT EXISTS`，旧库启动自动升级） |
| `app/service.py` | 回报时逐趟写画格证据；新增校样单领域逻辑：趟号解析、证据合并、掩码 DP 最优配样、开单/重领/冲突/无对原因、按单号与按单查询、列表 |
| `app/main.py` | 新增 `ProofSheetIn`（别名归一 + 校验）、「校样单」OpenAPI 分组与 5 个路由；新单 201 / 重领与业务结果 200 |
| `tests/test_proof_sheets.py` | 新增 10 个测试（含题目点名的两个自测情形与随机最优性对拍、重读、并发、文档） |
| `scripts/demo_proof_sheet.py` | 新增纯标准库 HTTP 演示：用真实领趟/回报流程（含紧余量过桥合并制造同格重读）跑通 A/B/C 三场景 |
| `README.md` | 业务约定表加校样单条目，新增「校样单」章节（接口、规则、回包、单号生命周期、演示与测试命令） |

未改 `requirements.txt` / `Dockerfile` / `docker-compose.yml`：新功能只用
FastAPI/Pydantic 与标准库，镜像构建方式不变。

## 二、实测结果（均在本环境实际执行）

环境：Python 3.11.2，用户态安装 `fastapi==0.115.6`、`pydantic 2.14.4`、
`httpx 0.29.0`、`pytest 9.2.0`（沙箱内无 Docker 守护进程/CLI、`CapEff=0`、
无 `/var/run/docker.sock`，故 Compose 未能在本沙箱实跑，见待补项）。

### 1. 全量 pytest

```
$ python3 -m pytest tests/ -v
...
tests/test_api.py .....................  13 passed（原有全部回归通过）
tests/test_concurrency.py ..           2 passed
tests/test_proof_sheets.py ..........  10 passed（新增）
======================== 25 passed, 1 warning in 1.61s =========================
```

唯一 warning 是既有 Starlette TestClient 的 `anyio.abc.BlockingPortal`
DeprecationWarning，与本次改动无关。`python3 -m compileall app run.py scripts tests`
通过。

### 2. 题目指定自测一：先配一对会少取一个镜头的情形

测试 `test_greedy_first_pair_loses_shot_optimizer_maximizes`（API 级，经
TestClient 真实路由与回报落库）构造：

- 镜头 `JIA@100`、`YI@200`、`BING@300`；
- 前组 `[1,2]`：第 1 趟扫幅 100–200 实报 `{100,200}`，第 2 趟 300 实报 `{300}`；
- 后组 `[3,4]`：第 3 趟扫幅 100–300 实报 `{100,300}`，第 4 趟 200 实报 `{200}`。

贪心先抓 `JIA@100` 的明显一对（前 1 + 后 3）会占掉 `YI` 唯一可用的前 1 趟和
`BING` 唯一可用的后 3 趟，只得 **1** 个镜头。实际接口返回 **201、2 对**：

```
("YI", 200, before_seq=1, after_seq=4)
("BING", 300, before_seq=2, after_seq=3)
```

`JIA` 未入样；4 个趟各用一次。另一个
`test_matcher_is_exact_against_bruteforce_random` 用 300 组随机实例把 DP 结果
与暴力枚举最大配对数对拍，全部一致且选择可行。

### 3. 题目指定自测二：有趟未回报时开单与重领

`test_partial_open_freezes_table_against_new_reports_and_restart`：

- 两镜头 `A@100-102`、`B@200-202`；前组 `[1,2]` 中第 2 趟保持 `open`，
  后组 `[3,4]` 均已回报。
- 首次开单（默认 `open`）→ **201**，只配出 `A@100（前第1趟→后第3趟）` 一对，
  `pending_passes=[{seq:2}]`，`note` 含「仍有 1 趟未回报」。
- 随后第 2 趟回报 `[200,201,202]`（B 已可配）；同单号同两组再 POST →
  **200 `recollect=true`**，回包 `pairs` 与首单逐字相等，仍只有 A，**B 未换入**。
- `GET /api/proof-sheets/PS-PEND-1` 与订单作用域 GET 均取到原表；
  用**新建 TestClient（模拟重启）**连同一 SQLite 文件 GET，原表不变。

`test_wait_mode_lists_pending_and_does_not_issue` 验证 `pending_mode=wait`
返回 `pending_reports`、列出待报趟、不写库（GET 404），随后默认模式同号开单
成功并仍列出待报趟。

### 4. 真实 uvicorn（容器同款入口 `python run.py`）HTTP 实测

用 `SCAN_DB_PATH=/tmp/proof-live/scan.db PORT=8123 python3 run.py` 启动
（与 Dockerfile `CMD ["python","run.py"]` 同一入口）：`GET /docs` → 200，
`/openapi.json` 含全部校样单路径与「校样单」tag。

- `/tmp/verify_proof_live.py`（种子数据直接写同一 SQLite，所有回报/开单走真实
  HTTP 打到 server 进程）：**ALL LIVE CHECKS PASSED**——场景一精确得到
  `YI@200(1→4)`、`BING@300(2→3)`；场景二部分开单 201/1 对/待报 `[2]`，
  补报后重领 200 原表，GET 原表，wait 模式列出 `[5]` 且不落库（404），
  同号改组 409 `PROOF_SHEET_GROUP_MISMATCH`。
- **重启进程**（kill 后用同一 DB 文件重新 `python run.py`）后
  `GET /api/proof-sheets/LIVE-PEND-01` 仍返回冻结的 1 对 A，且
  `pending_passes` 仍冻结为 `[2]`（尽管该趟事后已回报）；wait 单仍 404。

### 5. 命令行演示脚本实测

```
$ python3 scripts/demo_proof_sheet.py --base-url http://127.0.0.1:8123
[OK] 配出一对：镜头 A 画格 105 前第 1 趟 / 后第 2 趟
[ALL DEMO CHECKS PASSED] 校样单接口流程演示完成。   # 退出码 0
```

该脚本全程只走 HTTP：场景 A 用紧余量过桥合并让第 2 趟重读到第 1 趟的 105 格
并配成对照；场景 B 两组格号不相交返回 `no_pairs`；场景 C 用
「单趟读三个孤立格 → 4 个 runs、4 装片余量下合并首个 1 格间隙」的真实计划，
造出 `C@402（前1→后2）` 已成对而第 3 趟 `[406,407]` 未回报的局面，验证先开单、
wait 列待报、补报后重领原表不变。脚本首次运行曾因我对计划合并的余量推算错误
（3 次领趟却假设只剩 1 次装片）在脚本断言处失败——服务行为正确，修正脚本拓扑
（改用 max_loads=4 的 4-runs 合并）后全绿；这也侧面验证了计划器与配样器的
边界行为。

### 6. 其他核对

- `docker-compose.yml` 经 PyYAML 解析合法（服务 `scan-service`、端口 `8000:8000`、
  卷 `scan-data:/data`、`SCAN_DB_PATH=/data/scan.db` 均未改动）。
- 边界手工核对：POST 不存在的返扫单 → 404 `ORDER_NOT_FOUND`；GET 不存在单号 →
  404 `PROOF_SHEET_NOT_FOUND`；顶层入口缺 `order_id` → 422 `ORDER_ID_REQUIRED`；
  `/docs` 200 且 OpenAPI 含「校样单」分组。
- 并发：`test_concurrent_open_same_sheet_no_persists_once` 两线程同号同组并发
  开单，`proof_sheets` 仅 1 行、配对明细一致（`BEGIN IMMEDIATE` 串行化 +
  唯一约束 + 重放原表）。
- 原有 15 个测试（记账、幂等、改报 409、并发扣账等）全部仍通过，无回归。

## 三、怎么用 Docker Compose 启动并从 /docs 开单

在装有 Docker 的机器上（本交付沙箱没有 Docker 守护进程，未能代跑这一步）：

```bash
cd /workspace
docker compose up --build
# 浏览器打开 http://localhost:8000/docs ，找到「校样单」分组：
#   POST /api/orders/{order_id}/proof-sheets
# 可先按 README「演示（在 /docs）」流程建班次/返扫单/领趟/回报，
# 再用各趟 seq 填前后两组；或直接跑：
python scripts/demo_proof_sheet.py --base-url http://localhost:8000
python -m pytest tests/test_proof_sheets.py -v   # 需先 pip install pytest httpx
```

本地不起 Docker 时（本次自测方式）：

```bash
pip install -r requirements.txt pytest httpx
SCAN_DB_PATH=/tmp/proof.db python run.py         # 容器同款入口
python -m pytest tests/ -q
```

## 四、待补项 / 已知限制

1. **未在本沙箱实跑 Docker Compose**：环境无 docker CLI/守护进程、无 socket、
   进程 `CapEff=0`。已用 Dockerfile 的同一启动命令 `python run.py` 做真实
   uvicorn + HTTP 全链路验证，compose 文件与 Dockerfile 无需改动、无新增依赖；
   请在评测/交付环境执行 `docker compose up --build` 做一次冒烟（预期
   `/docs` 可见「校样单」分组，`scripts/demo_proof_sheet.py` 退出码 0）。
2. **旧库逐趟证据不可完全回溯**：特性上线前的回报只在 `scans` 存计数与
   `report_hash`（不可逆），画格明细进了按 `(order,path,frame)` 去重的
   `reads`（首笔 `scan_id` 归属）。新回报起 `scan_pic_frames` 逐趟全量记录，
   「重读也算」对新数据完整成立；对历史旧数据只能并上 `reads` 的首笔归属，
   若某格在旧第二趟重读且该趟报告内容未另存，无法精确还原该趟证据。如需，可
   加一个一次性补录/导入接口或从原始回报单迁移。
3. **单号唯一性范围**：当前 `proof_sheets.sheet_no` 为全局 `UNIQUE`，即校样
   单号跨返扫单也不能重复（跨单同号 409）。若业务希望「单号仅在同一返扫单内
   唯一」，需把约束改为 `UNIQUE(order_id, sheet_no)` 并调整重放/冲突判断。
4. **最优解不唯一时的取舍**：算法保证镜头数最大；当多个最优方案并存时，对同一
   `(镜头,前趟,后趟)` 取最小公共画格号，方案按镜头胶片顺序、趟号确定性选择并
   冻结。若工位另有偏好（例如优先镜头中段格、优先较早趟），可在
   `_proof_options_for_shots` 的排序键中调整。
5. 服务与原系统一致，无鉴权/多租户，面向内网工位；如需对外应加网关/认证。
6. 可后续增强：校样单导出工位取片单（CSV/PDF/打印页）、在 `/docs` 补请求
   示例（`openapi_extra`）、把 `tests/test_proof_sheets.py` 与演示脚本纳入
   CI；本次未提交 git commit（按约定等明确指示）。
