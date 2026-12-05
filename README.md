# 有声胶片返扫单服务

给一卷有声胶片补扫，按班次余量开返扫单、领装片、回报两路读成的格，并标出可交片的镜头。

## 启动

```bash
docker compose up --build
```

- 服务地址 <http://localhost:8000>，交互文档 <http://localhost:8000/docs>
- SQLite 账本落在命名卷 `scan-data` 的 `/data/scan.db`
- 本地不起 Docker 时：`pip install -r requirements.txt && python run.py`，
  可用 `SCAN_DB_PATH` 指定库文件位置

## 业务约定

| 概念 | 约定 |
| --- | --- |
| 班次 | 开班时填 `max_loads`（装片次数上限）和 `max_frames`（扫描格数上限） |
| 返扫单 | 一张单对应一卷胶片，带固定偏移 `offset`；声带格号 = 画格号 + `offset` |
| 镜头 | 画格一段 `[pic_start, pic_end]`，声带段由偏移推出；可带已读成的画格/声带格 |
| 一趟（装片） | 只扫一段连续画格，同一段里同时读画面与声带；扫过的空档也计格 |
| 领单扣账 | 立刻扣该段全部格数 + 一次装片；回报失败也照扣，不退还 |
| 顺序 | 每张单同时只能有一趟未回报；上一趟回报后才能领下一趟 |
| 回报 | `pic_read` / `sound_read` 分别填本趟两路读成的格号 |
| 幂等 | 同一回报重传返回原回执（`duplicate: true`），不重复入账 |
| 改报 | 同一趟提交不同内容返回 409 |
| 重排 | 计划按实际读成的格和班次余量重算；补不齐时 `feasible=false` 并列出缺格 |
| 可交片 | 单个镜头画面与对应声带都读齐即 `deliverable`，其余镜头继续待扫 |
| 校样单 | 同一返扫单内填校样单号与调光前/后两组趟号（各 1～8 趟、两组不重叠），只配两组都实报读成的同号画格；每镜头、每趟至多一对，精确求入样镜头数最大的配对 |
| 校样单冻结 | 开单即成样落库；同单号同两组重领只回原表，新回报与重启都不换样；同号改组 409 退回；凑不成对不落库、单号可再用 |
| 待报趟 | 所选趟仍未回报时，`pending_mode=open`（默认）按已报结果先开单并回 `pending_passes`；`pending_mode=wait` 只列待报趟、不开单 |

## 演示（在 /docs）

1. `POST /api/shifts` 开班：
   `{"max_loads": 3, "max_frames": 40}`
2. `POST /api/orders?shift_id=1` 建单：一卷胶片、一个偏移、若干镜头。
   例：`{"reel_code": "R-001", "offset": 5, "shots": [{"code": "A", "pic_start": 100, "pic_end": 104, "pre_read_pic": [100], "pre_read_sound": [105]}]}`
3. `GET /api/orders/1/plan` 看各趟扫幅与两项用量。
4. `POST /api/orders/1/claims` 领一趟（无 body 也可）。
5. `POST /api/scans/{scan_id}/report` 回报两路读成的格，例如
   `{"pic_read": [101, 102, 103, 104], "sound_read": [106, 107, 108, 109]}`
6. 回到第 3 步确认该镜头变为 `deliverable`、或继续领下一趟。

`scripts/demo.py` 用 httpx 把上述流程跑一遍并打印关键回执，可作命令行演示：

```bash
python scripts/demo.py --base-url http://localhost:8000
```

## 校样单（调光前后同格对照）

修复师拿调光前后的同格样片对照：在 /docs 的「校样单」分组里开单，填
**返扫单**、**校样单号** 和 **前/后两组趟号**（趟号即返扫单内的 `seq`，
也兼容全局 scan `id`）。

### 接口

| 方法与路径 | 说明 |
| --- | --- |
| `POST /api/orders/{order_id}/proof-sheets` | 开校样单；同号同组重领返回冻结原表 |
| `POST /api/proof-sheets` | 等价顶层入口，body 内带 `order_id` |
| `GET /api/proof-sheets/{sheet_no}` | 按单号取原表（重启/工位取片） |
| `GET /api/orders/{order_id}/proof-sheets/{sheet_no}` | 按返扫单 + 单号取原表 |
| `GET /api/orders/{order_id}/proof-sheets` | 列该单已开校样单 |

开单请求：

```json
{
  "sheet_no": "JY-20261205-01",
  "before_passes": [1, 2],
  "after_passes": [3, 4],
  "pending_mode": "open"
}
```

- `before_passes` / `after_passes`：各 1～8 个趟号，组内不重复，两组不重叠。
  也接受别名 `before_pass_seqs` / `before_pass_ids` / `before_group` / `before`
  与 `after_*`、`proof_sheet_no`、`mode` 等。
- `pending_mode`：`open`（默认）有趟未回报也按已报结果先开单；`wait` 不开单，
  只回 `status="pending_reports"` 与 `pending_passes` 待报清单。

### 配样规则与返回

1. 只取**画格号相同**且在前后两组中都被某趟**实报读成**的格；每趟回报的画格
   逐趟记入 `scan_pic_frames`，所以同一格在后续趟重读（旧账本 `reads` 按
   单/路/格去重、只留首笔）仍算该趟读成；旧库 `reads.scan_id` 归属也会并入证据。
2. 候选格必须落在某个镜头的画格幅内。每个镜头最多取一对、每趟最多被一对使用；
   目标是**入样镜头数最多**。两组各 ≤8 趟，服务用趟位掩码做精确最大配对
   （非贪心），并保证“先抓明显一对反而少一个镜头”的情形被最优解避开。
3. 回包 `pairs` 逐项给 `index`、`shot_code`（镜头）、`frame_no`（画格号）、
   `before_pass_seq` / `after_pass_seq`（前后趟号）及 `scan_id` 与
   `workstation_pick`（工位取片文案），按胶片镜头顺序排列。

```json
{
  "sheet_no": "JY-20261205-01",
  "status": "issued",
  "pair_count": 2,
  "pairs": [
    {"index": 1, "shot_code": "YI", "frame_no": 200,
     "before_pass_seq": 1, "after_pass_seq": 4,
     "before_scan_id": 1, "after_scan_id": 4,
     "workstation_pick": {"shot_code": "YI", "frame_no": 200,
                          "before_pass": "第 1 趟", "after_pass": "第 4 趟"}}
  ],
  "pending_passes": []
}
```

### 单号生命周期

- 新成单返回 **201** 并把整表写入 `proof_sheets` / `proof_pairs` 冻结；
  同单号 + 相同两组再调一次返回 **200** 且 `recollect=true`，内容与首单逐字一致。
- 同单号但两组趟号不同：**409 `PROOF_SHEET_GROUP_MISMATCH`**（同号改组退回），
  回包 `details` 带原组与请求组。
- 凑不出一对：返回 **200** `status="no_pairs"`，带 `reason_code`
  （`NO_COMMON_REPORTED_FRAME` / `NO_PASS_REPORTED` /
  `COMMON_FRAME_OUTSIDE_SHOT`）与诊断；**不落库**，同一单号可在补报/改组后再用。
- 成单之后的新回报、服务重启（SQLite 卷 `scan-data`）都不改变已发样表。

命令行全流程演示（纯标准库，会自行开班/建单/领趟/回报并跑通三种情形）：

```bash
python scripts/demo_proof_sheet.py --base-url http://localhost:8000
```

校样单自测：

```bash
python -m pytest tests/test_proof_sheets.py -v
```
