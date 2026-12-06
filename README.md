# ClimbGym — 室内攀岩馆共用岩点改装协调后端

用 **Python 3.11 标准库 + SQLite** 实现的本地 HTTP 后端，用数据模拟现场，
**不连接任何真实设备**。除岩点改装协调与团课/课包外，还把管理员可见的
“需现场协助”训练单扩展为完整的**救援派工**闭环：登记救援队与按件装备及其
「落脚台→出口」覆盖范围、逐备选派工与资源独占、救援队接管核实、晚到旧回报
留存、撤回与两种交回、装备归还与人员去向审计（见 5.12）。面向以下角色：

- **路线员**：登记墙面、落脚台、孔位，定义线路（单向过渡 + 必须孔位 + 入口/出口）。
- **训练员**：查询某张体验单当前可走的过渡、请领一步、查看单状态。
- **改装员**：提交多孔位拆装批次；服务在所有未结单仍有离场路径时才整批确认。
- **现场**：接收稳定指令、回报 `arrived/stayed`、直接上报岩点缺陷、修理后复检。
- **管理员**：只读评估“一次计划改装现在能不能做”，并查看故障后哪些人需要现场协助。
- **值班员**：把 `/api/assistance` 里的需协助单办成**救援派工**（指定救援队、
  为每个可能落脚台配置出口与按件装备备选、查进度与资源占用、接管前撤回）。
- **救援队**：登记为队伍与按件装备的使用方；只有被派出的队能**确认接管**
  （确认看到人的台、核实未决步走成/没走成）和**现场交回**（送到方案出口或
  在接管台原地交还）。
- **前台**：登记家庭课包批次、为付费班按名单签到（成功即扣一课时）、申请退费。
- **财务**：查询每批最多还可退多少，主动同步退款并与模拟付款服务台账对账。

所有状态落在 SQLite，**重启进程后可继续办理**；并发写经
`BEGIN IMMEDIATE` 串行化，`op_log.seq` 给出所有状态变更的完整先后顺序。

---

## 1. 快速开始

要求：Python ≥ 3.11（只用标准库，无需 `pip install`）。

```bash
# 启动 HTTP 服务（默认 127.0.0.1:8000，数据库 ./climbgym.db）
python3 -m climbgym.server --db ./climbgym.db --host 127.0.0.1 --port 8000

# 或用环境变量
CLIMBGYM_DB=/tmp/gym.db CLIMBGYM_PORT=8000 python3 -m climbgym.server

# 运行可运行样例（自动建库、起服务、走完剧情、重启验证）
python3 sample.py                 # 默认数据库 /workspace/data/sample.db，每次重建
python3 sample.py --db /tmp/demo.db

# 救援派工样例：登记救援队/装备覆盖 → 派工 → 接管核实 → 晚到旧回报留存 →
# 释放的备选装备派给另一张单 → 交回结单 → 重启延续（默认 data/sample_rescue.db）
python3 sample_rescue.py
python3 sample_rescue.py --db /tmp/rescue.db

# 团体课样例：满班互换 + 联组换班单生命周期 + 按名单签到（默认临时库，跑完即删）
python3 sample_booking.py
python3 sample_booking.py --db /tmp/booking.db   # 保留库以便复查

# 家庭课包样例：付费班签到扣课 + 退费 + 应答丢失后对账（同时启动模拟付款服务）
python3 sample_coursepack.py
python3 sample_coursepack.py --db /tmp/gym.db --pay-db /tmp/pay.db   # 保留两个库

# 独立模拟付款服务（不接真实支付；馆方服务用 --pay-url 指向它）
python3 -m climbgym.paysim --db ./paysim.db --port 8100 --settle-ms 600
python3 -m climbgym.server --db ./climbgym.db --port 8000 --pay-url http://127.0.0.1:8100

# 运行自动化测试（86 个用例，含并发请领/并发回报/重启/满班互换/并发答复/
# 课包扣课/退款重分配/应答丢失/并发同步，以及 26 个救援派工用例）
python3 -m unittest discover -s tests -v
# 只跑救援派工：
python3 -m unittest tests.test_rescue -v
```

启动后：

```bash
curl http://127.0.0.1:8000/api/health
# {"status":"ok","db_path":"./climbgym.db","operation_seq":0}
curl http://127.0.0.1:8000/        # 服务与路由索引
```

---

## 2. 业务规则（实现中固化的不变量）

1. **墙面 → 落脚台 / 孔位**。落脚台是等待点，不依赖岩点，选手可在台上等待。
2. **孔位**是墙上的固定位置；**岩点安装（installation）**是一次具体安装记录。
   每个孔位至多一件 `removed_at IS NULL` 的当前安装（数据库部分唯一索引强制）。
   同一件岩点拆下再装 = **新的安装编号**，检验记录必须挂在这次安装上，不继承旧结论。
3. 一条**线路版本**由入口（1 个）、出口（≥1 个）和若干**单向过渡**组成；
   每条过渡列出若干**必须可用的孔位**（可为空列表，表示不依赖岩点的台间移动）。
   线路允许分叉与环；不同过渡、不同线路可引用同一孔位（共用岩点）。
4. 一个孔位上的当前安装**可用**当且仅当：
   - 它是当前安装（未拆除）；
   - 针对它的**最新一条检验结果是 `pass`**（从未检验 / 最新 `fail` 都不可用）；
   - 它没有 `resolved_at IS NULL` 的活跃故障。
5. **训练单固定使用开单时的线路版本**（`orders.route_version_id`）；之后线路发新版
   不影响老单。开单时从入口沿“当前可用过渡”能 BFS 到任一出口才发单，否则 `409 no_exit_path`。
6. 一张单**同时至多有一步结果未明**（`orders.pending_instruction_id`）。请领时：
   - 过渡必须属于本单固定版本、从最后确认位置出发、且该单未在本单上判过“没走成”；
   - 过渡所需每个孔位都要解析到**可用的当前安装**，并把这些**具体安装编号快照**进指令；
   - **双结果安全闸门**：在当前世界下
     - 成功（到达目的台）后，从目的台仍能到任一出口；
     - 未走成（留在原台，且本过渡对该单永久禁用）后，从原台仍能到任一出口。
     任一不满足 → `409 claim_unsafe`，不能请领。
7. 请领成功即生成**稳定指令**（`INS-xxxx`，含实际安装编号列表），现场凭此施工/保护。
8. 现场回报只有两种终态：
   - `arrived`：确认到达目的台，更新确认位置；若目的台是该版本出口 → 订单 `completed`（**只有到达出口才正常结单**）；否则继续。
   - `stayed`：仍在原台；在 `order_failed_transitions` 记录该过渡对本单失败，本单以后不能再请领它（其他单不受影响）。
   - 回报后清除未决指针；未回报期间，订单的“可能位置”是 `{原台, 目的台}` 两个。
9. **回报重送与冲突**：一条指令只受理一条结果。相同结果（或相同幂等键）重送返回
   `duplicated:true` 与原报告；不同结果 → `409 conflicting_report`；
   指向已不是当前未决步骤的旧指令且无受理记录 → `409 stale_report`（防御性），
   任何旧回报都不会推进当前步骤。
10. **计划改装批次**是一个原子操作，可含多个 `remove/install` 项，按提交顺序投影：
    - `remove` 拆除孔位当前安装（可带 `installation_id` 校验）；
    - `install` 在孔位装入新安装；同一孔位换装必须同批先 `remove` 再 `install`；
    - 批次**新装的岩点在投影世界里一律不可用**（还没有针对新安装的检验）。
11. 批次确认闸门（`POST /api/modifications` 与只读 `.../evaluate` 同一套分析）：
    - 所有 `active` 未结单在**投影后世界**仍有完整离场路径：
      - 无未决步骤：从最后确认位置检查（排除本单已失败过渡）；
      - 有未决步骤：① 指令快照里的**每一个具体安装**在改装后仍存在、仍是该安装、
        仍合格无故障（被拆/被新点替换都算不保证）；② 分别从**原台**（把未决过渡按
        没走成加入禁用集）和**目的台**检查离场路径；
    - 任一不满足 → 整批 `rejected`：写入一条 `rejected` 批次记录（含完整影响分析），
      返回 `409 modification_rejected`，**现场与数据库状态不变**；响应/
      `GET /api/modifications/{id}` 可查受影响订单、候选落脚台、未决指令、受影响过渡。
12. **现场故障上报** `POST /api/faults` 与计划改装是完全不同的操作：只要是当前安装
    就必须受理，哪怕它让某些单彻底无法离场。故障不改动订单位置与在途指令。
13. 订单**需协助**是实时计算的：存在未决指令所列安装失效，或某个仍可能位置已无
    可用离场路径 → `assistance_required=true`，请领会被 `409 assistance_required` 挡住
    （`/api/assistance` 列出选手、教练、原因、可能位置）；但**原未决动作仍可如实回报**。
    回报消除不确定性、或故障登记修理完成（`/faults/{id}/resolve`）并对**当前安装**
    提交 `pass` 复检后，状态自动重算，可能恢复办理。
14. 操作可查询：`/api/installations`、`/api/orders`、`/api/instructions/{id}`
    （含原回报）、`/api/faults`、`/api/modifications`、`/api/ops`。
15. **课包承担规则**：付费班每次成功签到产生一条扣课回执；一笔扣课只能由在
    该次签到首次办成时刻**已登记**、适用该成员与线路、且该时刻落在可用时段
    `[valid_from, valid_to)` 内的批次课时承担。批次可用课时 = 购买 − 已退成功
    − 在途退款。签到扣课与退款受理都以“全部扣课仍可足额承担”（二分匹配）为
    闸门，因此该不变量始终成立；承担关系不固定，退款时可在当初适用的批次间
    重分配。
16. **退款两阶段**：申请受理（请求号幂等，在途冻结课时）→ 主动同步付款服务
    （相同退款编号幂等重发）。确认成功永久扣除、确认失败才释放；应答无从确认
    时保持待确认。终态用 `UPDATE ... WHERE status='pending'` 条件结算，并发、
    重试、重启后都只结算一次。
17. **救援派工对象**：馆方登记**救援队**（队号唯一）与**按件编号的便携装备**
    （`equip_no` 唯一，每件一行）。每件装备可登记若干「落脚台 `platform_id` →
    出口 `exit_platform_id`」覆盖组合（`rescue_equipment_covers`）；这份可用范围
    **独立于**普通线路的 `transitions/transition_holes`，不看岩点可用性。
18. **派工备选与发号闸门**：值班员只能为 `status=active` 且实时
    `assistance_required=true` 的训练单派工（否则 `409 order_not_assistance_required`），
    指定一支已登记救援队，并为**派工当时该单的每一个可能落脚台**各给一个备选：
    备选平台集合必须与 `assess_order` 的可能位置集合完全一致（`409
    dispatch_options_mismatch`）；每个备选的出口必须属于该单固定线路版本的出口；
    起点台本身就是该单出口时安排**原地确认**、`equipment_id=null`（带装备反而
    拒绝）；其余备选必须指定装备且存在对应的已登记覆盖组合。任一备选不能兑现 →
    `409 dispatch_plan_unfulfillable` 并带逐条 problems，**不发派工号**。
    同件装备允许出现在同一派工的多个备选里（占用按件去重）。
19. **资源独占**：一张训练单、一支队、一件装备同时只能参加一张**尚在使用**
    （`status IN ('dispatched','active')`）的派工；冲突分别返回
    `order_already_dispatched` / `team_already_busy` / `equipment_already_busy`
    （details 带在役派工号）。占用是派工状态的纯推导：`dispatched` 预留全部
    备选装备；**接管成功后只保留选中备选的装备**，其余备选装备在同一事务提交时
    立即释放、可派给别的单；终态（`closed/withdrawn/auto_closed`）释放队与
    全部剩余装备。
20. **派工生命周期与原训练流程的衔接**：
    - 派工后原训练指令回报**照常受理**；但普通请领与取消在派工存活期间暂停
      （`409 rescue_dispatch_active`）。
    - **接管前**派工为 `dispatched`：原回报照常更新训练位置/失败过渡；救援队
      接管时只能在订单**当前仍可能的位置**确认（`takeover_position_not_possible`）。
      若原回报确认人已到该单出口并结单，同一事务内把尚未接管的派工置
      `auto_closed` 并释放全部资源。值班员接管前可 `withdraw` 撤回
      （`withdrawn`），训练单的未决指针与原规则完全不变、继续办理。
    - **接管**只有被派出的队能办（请求体 `team_id/team_no` 必须等于派工队，
      否则 `403 rescue_team_mismatch`），且必须给 `seen_platform_id`（确认看到
      人的落脚台）与 `responder`。派工时存在未决指令（快照
      `source_instruction_id`）时还必须核实该步 `succeeded/failed`：
      已有原回报则核实结果与回报映射（arrived↔succeeded、stayed↔failed）及
      位置必须相符（`takeover_verification_conflict/seen_mismatch`）；尚无回报则
      救援核实即现场结论——`failed` 立即登记 `order_failed_transitions`（恢复
      训练后该过渡仍不可再试），并清除订单未决指针（已核实旧步骤不再算在途，
      改装闸门不再把它当未决步骤；普通岩点变化也不会取消派工）。核实结果与
      看到的台矛盾 → `takeover_verification_mismatch`，整事务回滚。
    - **接管后**派工为 `active`，人员现场去向由该派工决定。此后才到的旧训练
      回报若与接管记录相符，仍写入 `reports` 作为原指令回报留存（指令详情/订单
      报告可查），但**不改动**订单位置或当前/后续训练动作（响应带
      `rescue_report.matched_takeover=true, order_mutated=false`）；冲突结果
      `409 conflicting_report` 拒绝、不留存。
    - **交回**只有被派出的队能办，且是接管后唯一终结方式（接管后撤回 →
      `409 takeover_cannot_withdraw`；未接管交回 → `handover_before_takeover`）：
      `outcome=delivered` 表示已交到**接管方案选中备选指定的出口**（可选
      `platform_id` 校验一致），该台必为订单出口 → 订单 `completed`；
      `outcome=returned` 表示没有移动、在**接管确认台**交还（`platform_id` 若给
      必须等于 `takeover_seen_platform_id`），该台是出口同样结单，否则把订单
      位置更新到该台、保持 `active`，之后按原规则请领/回报继续。两种交回都把
      派工置 `closed` 并归还队伍与剩余（选中）装备。
21. **请求号幂等**：派工/接管/撤回/交回都接受 `request_no`（必填），统一进
    `rescue_requests` 台账（请求号全局唯一，记录 action、派工 id、规范参数
    JSON 与首次响应）。同号同参原样重送返回 `duplicated:true` 与**原办理结果**
    （建派工首次 201、重放 200；动作首次/重放均 200）；同号异参、异动作或
    异派工 → `409 rescue_request_conflict`。上一张派工的请求重放或其训练回报
    都只作用于本单/本指令，不能释放下一张派工的资源。
22. **可追溯与并发**：派工详情含逐备选状态（reserved/in_use/released_alternative/
    returned/… 及预留/释放/归还时间）、接管人与确认台/核实结果、撤回、交回
    （人在何处、谁接过手）、时间线与 `op_log` 审计行；`GET /api/rescue/resources`
    给队/单/装备三类实时占用。所有救援写操作在单个 `BEGIN IMMEDIATE` 事务内
    检查+写入，与既有并发模型一致；救援只读查询走 WAL 一致性读事务，不会读到
    半次交接；全部状态落 SQLite，重启后可继续办理（样例第 12 章与
    `tests/test_rescue.py` 覆盖重启/并发）。

---

## 3. 数据模型（SQLite）

| 表 | 作用 |
| --- | --- |
| `walls` | 墙面（唯一 code） |
| `platforms` | 落脚台，`UNIQUE(wall_id, code)` |
| `holes` | 岩点孔位，`UNIQUE(wall_id, code)` |
| `installations` | 岩点安装记录；`removed_at IS NULL` 为当前安装；部分唯一索引保证一孔一当前件；`install_batch_id` 关联装入批次 |
| `inspections` | 检验记录，每条针对一个 `installation_id`，`result=pass/fail` |
| `faults` | 现场缺陷上报；`resolved_at` 为空 = 未修复 |
| `routes` / `route_versions` | 线路 / 不可变版本（`UNIQUE(route_id, version_no)`） |
| `route_version_entries` / `route_version_exits` | 版本入口 / 出口 |
| `transitions` / `transition_holes` | 单向过渡 / 过渡必须孔位（有序） |
| `orders` | 训练单（固定 `route_version_id`、最后确认 `position_id`、`pending_instruction_id`） |
| `order_failed_transitions` | 某单上已判“没走成”的过渡（联合主键 order+transition） |
| `instructions` / `instruction_holds` | 稳定指令 / 指令快照的实际安装编号 |
| `reports` | 每条指令至多一条受理结果；`idempotency_key` 唯一支持重送 |
| `modifications` / `modification_items` | 改装批次（applied/rejected + 计划/评估 JSON）与逐项记录 |
| `sessions` | 团体班次（固定线路版本、教练、UTC 起止、容量） |
| `appointments` / `appointment_members` | 团体预约（booked/cancelled/swapped）与整组成员名单；`pending_sheet_id` 保证一预约至多挂一张待确认单 |
| `arrangements` | 正式安排（active/void）；换班生效即作废旧号、另开 `source=swap` 新号 |
| `swap_sheets` / `swap_entries` | 联组换班单（pending/effective/failed、请求/实际截止、偏好留档）与入选组条目（目标班、志愿、答复） |
| `checkins` | 按名单签到记录；成功时 `order_id` 指向已发出的训练单，`(arrangement,member)` 唯一支持重取 |
| `family_accounts` | 家庭账户（一家人共用课时的户头，唯一 code） |
| `purchase_batches` | 课包购买批次；`original_payment_no` 全馆唯一；`created_at` 即登记时刻 |
| `purchase_batch_members` / `purchase_batch_routes` | 批次适用成员 / 适用线路 |
| `session_debits` | 扣课回执：付费班每次成功签到一条；`occurred_at` 为服务端首次办成签到时刻；`checkin_id` 唯一 |
| `refunds` | 退款申请；`request_no` 唯一幂等；`status=pending/success/failed`；在途课时冻结 |
| `rescue_teams` | 救援队（`team_no` 唯一、队长/队员 JSON/联系方式） |
| `rescue_equipment` | 按件编号便携装备（`equip_no` 唯一、名称/类型） |
| `rescue_equipment_covers` | 装备可覆盖的「落脚台→出口」组合；`UNIQUE(equipment_id,platform_id,exit_platform_id)`，与线路过渡图无关 |
| `rescue_dispatches` | 救援派工单（`DSP-xxxx`、建单请求号唯一、订单/队、`status=dispatched/active/withdrawn/closed/auto_closed`、派工时未决指令快照、选中备选、接管/撤回/交回全部字段与时间戳） |
| `rescue_dispatch_options` | 派工逐可能台备选（`UNIQUE(dispatch_id,platform_id)`；`equipment_id NULL` = 出口原地确认） |
| `rescue_requests` | 派工/接管/撤回/交回请求号统一幂等台账（`request_no` 主键、action、规范参数、首次响应 JSON） |
| `op_log` | 全局操作序列，`seq INTEGER PRIMARY KEY AUTOINCREMENT` 即提交全序 |

建表脚本见 `climbgym/db.py`（服务启动时自动 `CREATE TABLE IF NOT EXISTS`）。

---

## 4. 通用约定

- 所有请求/响应均为 `application/json; charset=utf-8`；时间为 SQLite `datetime('now')`
  的 UTC 文本 `YYYY-MM-DD HH:MM:SS`。
- 成功状态：查询 `200`，创建类 `201`。
- 错误统一形态：

```json
{ "error": { "code": "claim_unsafe", "message": "…", "details": { } } }
```

常见错误码：

| HTTP | code | 含义 |
| --- | --- | --- |
| 400 | `bad_json` / `bad_body` / `missing_fields` / `bad_result` / `empty_batch` | 请求体或参数非法 |
| 404 | `wall_not_found` / `route_not_found` / `version_not_found` / `hole_not_found` / `installation_not_found` / `fault_not_found` / `order_not_found` / `instruction_not_found` / `modification_not_found` / `transition_not_in_route` | 资源不存在 |
| 409 | `wall_exists` / `platform_exists` / `hole_exists` / `route_exists` | 编号冲突 |
| 409 | `hole_occupied` | 孔位已有当前安装 |
| 409 | `installation_removed` / `installation_not_current` | 安装已拆除 / 不是当前安装 |
| 409 | `no_exit_path` | 开单时无可用离场路径 |
| 409 | `order_closed` / `step_pending` | 单已结束 / 已有未明步骤 |
| 409 | `wrong_position` / `transition_failed_for_order` | 过渡起点不符 / 本单已失败过 |
| 409 | `transition_unavailable` | 过渡所需孔位无合格可用安装 |
| 409 | `claim_unsafe` | 双结果闸门不通过 |
| 409 | `conflicting_report` / `stale_report` / `idempotency_key_used` | 回报冲突/迟到/幂等键复用 |
| 409 | `fault_already_resolved` | 故障已登记修理 |
| 409 | `modification_rejected` | 批次闸门未过（details 含完整评估与批次记录） |
| 409 | `batch_conflict` / `batch_hole_conflict` / `installation_mismatch` | 批次项自相矛盾 |
| 409 | `integrity_error` | 其他数据库约束冲突 |
| 400 | `bad_time` / `bad_capacity` / `bad_member` / `duplicate_member` / `bad_leader` / `bad_group` / `bad_preference` / `duplicate_group` / `duplicate_preference` / `too_many_groups` / `too_many_preferences` | 团体课请求体非法 |
| 404 | `session_not_found` / `appointment_not_found` / `arrangement_not_found` / `swap_sheet_not_found` / `entry_not_found` / `member_not_in_roster` | 团体课资源不存在 |
| 409 | `session_full` / `session_already_started` / `member_time_conflict` | 容量不足 / 已开课不能约退 / 成员时段重叠 |
| 409 | `appointment_closed` / `appointment_already_in_swap` / `arrangement_void` | 预约已终结 / 已在待确认单 / 安排编号已作废 |
| 409 | `deadline_passed` / `swap_deadline_passed` / `swap_sheet_closed` | 换班单建单即截止 / 答复时已截止 / 单据已终结 |
| 409 | `not_checkin_window` | 不在班次开始后、结束前的签到窗口 |
| 400 | `bad_sessions` / `bad_price` | 课时数 / 每课时金额（分）非法 |
| 404 | `family_not_found` / `payment_not_found` / `refund_not_found` / `batch_not_found` / `debit_not_found` | 家庭课包资源不存在 |
| 409 | `family_exists` / `payment_no_conflict` | 家庭编号冲突 / 原付款编号已登记且内容不一致 |
| 409 | `no_usable_sessions` | 付费班签到时没有可承担本次扣课的课时（整体失败，可再试） |
| 409 | `refund_exceeds_available` / `refund_not_coverable` | 退款超过该批可退课时 / 退后扣课无法足额承担 |
| 409 | `refund_request_conflict` | 退款请求号已对应另一笔申请 |
| 400 | `bad_team` / `bad_equipment` / `bad_cover` / `bad_dispatch_options` / `duplicate_option_platform` / `bad_step_outcome` / `bad_handover_outcome` / `bad_status` | 救援登记/派工/接管/交回请求体非法 |
| 404 | `rescue_team_not_found` / `rescue_equipment_not_found` / `rescue_dispatch_not_found` / `platform_not_found` | 救援资源或落脚台不存在 |
| 409 | `rescue_team_exists` / `rescue_equipment_exists` / `rescue_cover_exists` | 队号/装备编号/覆盖组合重复 |
| 409 | `order_not_assistance_required` | 只能为当前需协助的未结训练单派工 |
| 409 | `dispatch_options_mismatch` / `dispatch_plan_unfulfillable` | 备选未覆盖全部可能台 / 有备选的出口或装备覆盖不能兑现（details 含 problems） |
| 409 | `order_already_dispatched` / `team_already_busy` / `equipment_already_busy` | 单/队/装备已在另一张在用派工中 |
| 409 | `rescue_request_conflict` | 救援请求号同号异参/异动作/异派工 |
| 409 | `dispatch_already_taken_over` / `dispatch_closed` / `dispatch_not_takeoverable` | 派工状态不允许该操作（重复接管/终态等） |
| 409 | `takeover_position_not_possible` / `takeover_option_missing` / `takeover_verification_mismatch` / `takeover_verification_conflict` / `takeover_seen_mismatch` / `takeover_position_mismatch` | 接管台不在仍可能位置 / 核实走步与所见或原回报不符 |
| 409 | `takeover_cannot_withdraw` / `handover_before_takeover` / `handover_platform_mismatch` / `dispatch_without_chosen_option` | 接管后不能撤回 / 未接管不能交回 / 交回地点不符 |
| 409 | `rescue_dispatch_active` | 派工存活期间普通请领或取消训练暂停 |
| 403 | `rescue_team_mismatch` | 只有被派出的救援队可以接管或交回 |
| 503 | `payment_not_configured` | 馆方服务未配置模拟付款服务地址，不能同步退款 |

---

## 5. API 调用说明

> 下文用 `$B` 表示服务地址，如 `http://127.0.0.1:8000`；`$WID`、`$OID` 等为
> 前一步返回的 id。所有写操作在一个 `BEGIN IMMEDIATE` 事务内完成“检查 + 写入”。

### 5.1 路线员：墙面 / 落脚台 / 孔位

```bash
# 登记墙面
curl -s -X POST $B/api/walls -H 'Content-Type: application/json' \
  -d '{"code":"W-MAIN","name":"主馆"}'
# -> 201 {"id":1,"code":"W-MAIN","name":"主馆", ...}

# 墙面下登记落脚台（可在台上等待，不依赖岩点）
curl -s -X POST $B/api/walls/1/platforms -H 'Content-Type: application/json' \
  -d '{"code":"A","name":"入口台"}'

# 登记孔位
curl -s -X POST $B/api/walls/1/holes -H 'Content-Type: application/json' \
  -d '{"code":"H2","name":"共享孔位"}'

# 查询
curl -s $B/api/walls                 # 墙面列表（含计数）
curl -s $B/api/walls/1               # 墙面详情：platforms + holes（含当前安装/usable）
curl -s $B/api/platforms             # 全部落脚台（带墙面 code）
curl -s $B/api/holes                 # 全部孔位（带 current_installation）
```

### 5.2 路线员：线路与不可变版本

`transitions[].hole_ids` 是孔位 id 数组；同一孔位可出现在多条过渡/多条线路中。
入口不能同时是出口；过渡两端台必须属于该墙面；不允许同台自环（环由不同台之间的
回边构成，BFS 支持）。

```bash
curl -s -X POST $B/api/routes -H 'Content-Type: application/json' \
-d '{
  "code": "R1-RED", "name": "红线", "wall_id": 1,
  "entry_platform_id": 1,
  "exit_platform_ids": [4],
  "transitions": [
    {"code": "t1 A→B", "from_platform_id": 1, "to_platform_id": 2, "hole_ids": [1,2]},
    {"code": "t2 B→D", "from_platform_id": 2, "to_platform_id": 4, "hole_ids": [3]},
    {"code": "t3 A→C", "from_platform_id": 1, "to_platform_id": 3, "hole_ids": [4]},
    {"code": "t4 C→D", "from_platform_id": 3, "to_platform_id": 4, "hole_ids": [5]}
  ]
}'
# -> 201 线路详情，含 versions[0]（version_id、入口/出口、每条过渡的 required_holes）

# 以后修改线路 = 发新版本；老训练单仍固定旧版本
curl -s -X POST $B/api/routes/1/versions -H 'Content-Type: application/json' \
-d '{ "entry_platform_id": 1, "exit_platform_ids": [4],
      "transitions": [ { ... 完整新版本图 ... } ] }'

curl -s $B/api/routes                # 线路列表（含全部版本）
curl -s $B/api/routes/1              # 单条线路详情
curl -s $B/api/route-versions/1       # 某版本的完整图（过渡含 hole_ids 与台信息）
```

### 5.3 岩点安装与检验

初始布点/补点用单孔位安装原语（计划性的多孔位换装请走 5.8 批次闸门）。

```bash
# 在孔位 2 上安装岩点 HOLD-SHARED-H2（若孔位已有当前安装 -> 409 hole_occupied）
curl -s -X POST $B/api/holes/2/install -H 'Content-Type: application/json' \
  -d '{"hold_code":"HOLD-SHARED-H2"}'
# -> 201 installation 视图（id=2, usable=false, unusable_reason="not_inspected"）

# 对“这次安装”做检验（重装会得到新 installation_id，必须重新检验）
curl -s -X POST $B/api/installations/2/inspections -H 'Content-Type: application/json' \
  -d '{"result":"pass","inspector":"质检员 林检","note":"首检合格"}'
# -> 201 {"inspection":{...},"installation":{...,"usable":true}}
# result 也可为 "fail"（该安装立即不可用）

curl -s "$B/api/installations?current=1"   # 只看当前安装（带最新检验/活跃故障/usable）
curl -s $B/api/installations/2             # 安装详情 + 全部检验记录 + 活跃故障
curl -s -X POST $B/api/installations/2/remove -H 'Content-Type: application/json' -d '{}'
                                            # 单条拆除登记（紧急/初始化用途）
```

### 5.4 现场：故障上报与修理复检

故障发现与计划拆装是**不同操作、不同端点、不同日志**。

```bash
# 现场直接上报某当前安装有缺陷 —— 必须受理，即使它会导致无离场路径
curl -s -X POST $B/api/faults -H 'Content-Type: application/json' \
  -d '{"installation_id":3,"reporter":"现场保护员 阿海","note":"H3 松动"}'
# -> 201 {"fault":{...},"installation":{...},"assistance_orders":[...当前需协助的单...]}

curl -s "$B/api/faults?active=1"          # 活跃故障列表（带 hole_code/hold_code）

# 修理完成登记（故障闭环的第一步）
curl -s -X POST $B/api/faults/1/resolve -H 'Content-Type: application/json' \
  -d '{"resolver":"改装员 老吴","note":"紧固螺栓"}'

# 修理后复检必须针对“当前安装”这条记录；pass 后安装才重新 usable
curl -s -X POST $B/api/installations/3/inspections -H 'Content-Type: application/json' \
  -d '{"result":"pass","inspector":"林检","note":"修理后复检"}'
```

> 若修理方式是整件更换，则对新孔位上的**新安装**提交检验即可；旧安装保持拆除记录。

### 5.5 训练员：开训练单

```bash
# 用线路当前最新版本开单
curl -s -X POST $B/api/orders -H 'Content-Type: application/json' \
  -d '{"route_id":1,"climber_code":"CLIMBER-01 小林","trainer":"教练 周野"}'

# 或显式固定某个版本（例如复现/复盘老单）
curl -s -X POST $B/api/orders -H 'Content-Type: application/json' \
  -d '{"route_version_id":1,"climber_code":"CLIMBER-02 小夏","trainer":"教练 陈安"}'
# -> 201 order 详情；当前无可用离场路径时 409 no_exit_path
```

订单对象关键字段：

```json
{
  "order_id": 1, "order_no": "ORD-0001",
  "climber_code": "…", "trainer": "…", "status": "active|completed|cancelled",
  "route": {"route_id":1, "route_name":"红线", "version_id":1, "version_no":1, …},
  "entry_platform": {"platform_id":1,"code":"A",…},
  "exit_platforms": [{"platform_id":4,"code":"D",…}],
  "position": {"platform_id":1,"code":"A",…},          // 最后确认位置
  "possible_positions": [                                // 未回报时两个都可能
    {"platform_id":1,"code":"A","role":"original","has_exit_path":true,"exit_path":{…}},
    {"platform_id":2,"code":"B","role":"destination","has_exit_path":true,"exit_path":{…}}
  ],
  "failed_transition_ids": [1],                         // 本单已判失败的过渡
  "pending_instruction": { … } | null,
  "assistance_required": false,
  "assistance_reasons": [],
  "reports": [ … ]
}
```

查询：

```bash
curl -s "$B/api/orders?status=active"   # 默认 active；可选 completed/cancelled/all
curl -s $B/api/orders/1                 # 单张单完整详情
curl -s -X POST $B/api/orders/1/cancel -H 'Content-Type: application/json' \
  -d '{"reason":"体验结束登记取消"}'      # 操作化取消（非正常结单；有未明步骤时拒绝）
```

### 5.6 训练员：查下一步 + 请领一步

```bash
curl -s $B/api/orders/1/next
```

返回从**最后确认位置**出发的所有版本内过渡，每项含：

- `required_holes[]`：每个孔位当前解析到的 `installation_id / hold_code / usable / reason`；
- `currently_usable`、`failed_for_order`；
- `claim_safety`：`{safe_to_claim, success_outcome_path, failure_outcome_path}`
  （服务端按双结果规则预演，路径带台/过渡 code）；
- `claimable` 与 `block_reason`（`step_pending / assistance_required /
  transition_failed_for_order / transition_unavailable / claim_unsafe / order_closed`）。

请领（服务端在事务内重新做全部校验，前端的 `claimable` 只作展示）：

```bash
curl -s -X POST $B/api/orders/1/claims -H 'Content-Type: application/json' \
  -d '{"transition_id":1}'
# -> 201 {"instruction": { …稳定指令… }, "order": { …最新单状态… }}
```

指令（发给现场的稳定命令）：

```json
{
  "instruction_id": 1, "instr_no": "INS-0001", "order_id": 1,
  "transition_id": 1,
  "from_platform": {"code":"A"}, "to_platform": {"code":"B"},
  "status": "pending",
  "holds": [
    {"ord":0,"hole_id":1,"hole_code":"H1","installation_id":1,"hold_code":"HOLD-R1-T1A"},
    {"ord":1,"hole_id":2,"hole_code":"H2","installation_id":2,"hold_code":"HOLD-SHARED-H2"}
  ],
  "report": null
}
```

`holds[].installation_id` 就是这一步实际要用的岩点安装编号；改装闸门会专门保护这些编号。

### 5.7 现场：取指令 / 回报 / 重送

```bash
# 取指令（重连/重送场景取回同一条稳定指令与已受理原回报）
curl -s $B/api/instructions/1

# 现场最终确认：已到下一台
curl -s -X POST $B/api/instructions/1/reports -H 'Content-Type: application/json' \
  -d '{"result":"arrived","reporter":"阿海","note":"已到 B 台"}'

# 或：仍留在原台（该过渡对本单失败，不可再试；其他单不受影响）
curl -s -X POST $B/api/instructions/1/reports -H 'Content-Type: application/json' \
  -d '{"result":"stayed","reporter":"阿海","note":"未走成，仍在 A"}'

# 可选幂等键（同一键重复提交返回原结果）
#   "idempotency_key":"field-device-uuid-…"
```

回报响应：`{"duplicated":false,"report":{…},"instruction":{…},"order":{…}}`。
重复同结果 → `200 duplicated:true`；不同结果 → `409 conflicting_report`。

### 5.8 改装员：计划评估、整批提交、记录查询

批次项格式：

```json
{
  "requester": "改装员 老吴",
  "note": "换 H2/H3",
  "items": [
    {"action":"remove","hole_id":2,"installation_id":2},
    {"action":"install","hole_id":2,"hold_code":"HOLD-NEW-H2"},
    {"action":"remove","hole_id":3,"installation_id":3},
    {"action":"install","hole_id":3,"hold_code":"HOLD-NEW-H3"}
  ]
}
```

- `remove`：`installation_id` 可省略（拆除该孔当前安装）；给了就必须与当前安装一致。
- `install`：必须给 `hold_code`；若同批该孔没有先 remove 干净 → 校验错误。
- 项按数组顺序生效（同一孔换装请把 remove 放在 install 前）。

**只读评估（管理员判断“现在能不能做”）**：

```bash
curl -s -X POST $B/api/modifications/evaluate -H 'Content-Type: application/json' \
  -d @plan.json
```

返回：

```json
{
  "allowed": false,
  "errors": [],
  "touched_hole_ids": [2,3],
  "summary": {"open_orders_checked": 2, "pending_steps_checked": 1},
  "order_checks": [
    {"order_no":"ORD-0001","climber_code":"小林","pending_instruction_id":1,
     "positions":[{"platform_code":"A","role":"original","has_exit_path":true},
                   {"platform_code":"B","role":"destination","has_exit_path":false}],
     "blocker_count": 2}
  ],
  "affected_orders": [ { "order_no":"ORD-0001", "climber_code":"…", "trainer":"…",
                          "route":{…}, "blockers":[
        {"code":"pending_installation_not_guaranteed",
         "installation_problems":[{"installation_id":2,"hole_id":2,
                                   "would_be":"listed_installation_removed"}]},
        {"code":"no_exit_path_after_batch","platform_id":2,"position_role":"destination",…}
      ], "positions":[…] } ],
  "pending_instructions": [ {"instr_no":"INS-0001","guaranteed_installations":false,
                             "installation_problems":[…],"listed_installations":[…]} ],
  "candidate_platforms": [ {"platform_id":1,"code":"A",…}, {"platform_id":2,"code":"B",…} ],
  "impacted_transitions": [ {"transition_id":1,"transition_code":"R1-t1 A→B",
                             "route_name":"红线",…} ]
}
```

**正式提交（评估 + 原子应用）**：

```bash
curl -s -X POST $B/api/modifications -H 'Content-Type: application/json' -d @plan.json
# 通过 -> 201 批次记录（status=applied，item_records 含拆除目标与新安装 id，
#          evaluation 存当时闸门报告）
# 不通过 -> 409 modification_rejected；error.details.modification 是已留档的
#          rejected 批次（含完整 evaluation），现场状态原样
```

**查询批次**：

```bash
curl -s $B/api/modifications            # 全部批次（新→旧，含计划/评估/逐项）
curl -s $B/api/modifications/1         # 单个批次（拒绝原因可反复查阅）
```

应用后，新安装处于 `not_inspected`，必须走 5.3 的检验；检验合格前任何过渡都不会
使用它们（即使批次闸门已放行——闸门本来就把新装算作不可用）。

### 5.9 管理员：协助名单 / 总览 / 操作全序

```bash
curl -s $B/api/assistance
# {"count":1,"orders":[ {…order 详情，含 climber_code/trainer/assistance_reasons/possible_positions…} ]}
# 出故障后“有哪些人需要现场协助”直接看这里。

curl -s $B/api/overview
# 各表计数 + active_faults + pending_instructions + assistance_order_nos

curl -s "$B/api/ops?limit=200"
# {"total_seq":54,"operations":[{"seq":1,"op":"wall_created",…}, …]}
# op 取值：wall_created/platform_added/hole_add/route_created/
# route_version_created/installation_installed/installation_removed/
# inspection/fault_reported/fault_resolved/order_created/claim/report/
# order_cancelled/modification_applied/modification_rejected
# 团体课新增：session_created/appointment_booked/appointment_cancelled/
# swap_sheet_created/swap_reply/swap_sheet_effective/swap_sheet_failed/
# group_swapped/checkin
# 家庭课包新增：family_created/batch_registered/session_debited/
# refund_requested/refund_success/refund_failed
# 救援派工新增：rescue_team_registered/rescue_equipment_registered/
# rescue_cover_added/rescue_dispatch_created/rescue_takeover/
# rescue_withdrawn/rescue_handover/rescue_dispatch_auto_closed
# （晚于接管的相符旧回报仍写 op=report，detail 标注 rescue_late_matched）
```

### 5.10 团体课：班次 / 团体预约 / 联组换班 / 按名单签到

> 所有时间都是**服务端 UTC** `YYYY-MM-DD HH:MM:SS`（也接受带 `T`/`Z` 的写法）。
> 团体课复用上面的线路版本与训练单流程，散客开单、岩点改装等原接口完全不变。

#### (1) 馆方登记班次

班次指定一条**现有线路版本**、教练、UTC 起止时刻与人数上限。

```bash
curl -s -X POST $B/api/sessions -H 'Content-Type: application/json' -d '{
  "route_version_id": 1, "trainer": "周教",
  "start_at": "2026-12-13 02:00:00", "end_at": "2026-12-13 03:00:00",
  "capacity": 8, "note": "周六初级班"
}'
# -> 201 session 视图（含 state=upcoming/in_progress/ended 与 seats 占用）

curl -s "$B/api/sessions"                       # 未结束的班次（?include_ended=1 含全部）
curl -s "$B/api/sessions/1"                      # 单场详情
curl -s "$B/api/sessions/1/roster"               # 正式名单（active 安排 + 每组名单）
```

`seats` 字段说明多单并存下的容量口径：

- `firm`：当前 active 安排已确定占用的席位数；
- `pending_worst_case_add`：其他**待确认换班单**若全部生效，向本场净流入的最大席位数；
- `available_worst_case`：`capacity - firm - pending_worst_case_add`，
  即“在每种待确认单结果下都放得下”的剩余席位。

#### (2) 组长用名单整组预约 / 整组退约

名单是一组**互不相同的成员编号**；预约或退约都必须在该班次**开课前整组**办理。
同一成员可参加**互不重叠**的班次，首尾相接（一场 `end_at` = 另一场 `start_at`）允许。

```bash
# 预约（leader_code 可省，默认取名单首位）
curl -s -X POST $B/api/appointments -H 'Content-Type: application/json' -d '{
  "session_id": 1, "leader_code": "m1", "member_codes": ["m1", "m2", "m3"]
}'
# -> 201 appointment 视图，含 active_arrangement（正式安排编号 ARR-xxxx）

curl -s "$B/api/appointments"                          # 全部预约（?status=&session_id= 过滤）
curl -s "$B/api/appointments/1"                         # 预约状态 + 全部安排（含作废历史）

# 开课前整组退约；若该组正挂在待确认换班单上，整张换班单立即失效
curl -s -X POST $B/api/appointments/1/cancel -H 'Content-Type: application/json' \
  -d '{"reason": "教练临时请假"}'
```

常见拒绝：`session_full`（计入待确认单最坏情况后放不下）、
`member_time_conflict`（成员在重叠时段已有确定或可能的班次）、
`session_already_started`（开课之后不能约/退）、`duplicate_member`（名单重复）。

#### (3) 馆方发起联组换班单

给出若干**尚未开课**的正式预约，以及每组按偏好排列的备选班次。备选必须是
**同一线路**的其他未开课班次（可用不同线路版本）；每组可换到其中一场或留在原班。

```bash
curl -s -X POST $B/api/swap-sheets -H 'Content-Type: application/json' -d '{
  "deadline_at": "2026-12-12 12:00:00",
  "groups": [
    {"appointment_id": 1, "preferences": [2, 3]},
    {"appointment_id": 2, "preferences": [1]}
  ]
}'
```

服务端**穷举所有完整安排**并按规则选最优（组别已按预约登记顺序排列）：

1. 能换班的组数最多；
2. 组数相同时，按登记顺序逐组比较，优先让排在前面的组换班（移动集合字典序）；
3. 入选组相同时，仍按登记顺序逐组优先满足靠前的志愿（志愿序号字典序）。

容量在**完整安排**上判定：同一张单腾出的席位可承接该单的转入组（满班互换因此可行），
同时还要叠加其他待确认单的最坏情况净流入；共享成员的组落到重叠班次也会被排除。

- 有组可换 → `201 {"created": true, "sheet": {...}}`，生成**同一张待确认单**，
  入选组各一条 `entry`（原班、目标班、志愿序号、答复进度）；留原班的组不入单、无需答复。
- 无组可换 → `200 {"created": false, "reason": "no_swap_feasible", ...}`，
  直接返回每组每个备选不可行的原因（`different_route`/`same_as_current`/
  `candidate_already_started`/`member_time_conflict`），**不留待确认单**。

**截止时刻**取馆方给定值与所有入选组原班、目标班开课时刻的最早者；建单时若已截止
直接 `409 deadline_passed`。

```bash
curl -s "$B/api/swap-sheets"                  # 全部换班单（?status=pending/effective/failed）
curl -s "$B/api/swap-sheets/1"                # 单张：entries + progress + effective_status
```

#### (4) 各组答复

```bash
curl -s -X POST $B/api/swap-sheets/1/entries/1/reply \
  -H 'Content-Type: application/json' -d '{"decision": "accepted", "responder": "m1"}'
# decision = accepted | rejected
```

- 任一入选组**拒绝、办理退约，或到达截止时刻** → 整张单 `failed`，其他组留在原班；
- 只有**所有入选组在截止前同意**才一起改班（最后一个同意的响应 `outcome=effective`）；
- 答复一经受理不可更改：重送（含并发重送、单子已终结后的重送）返回
  `duplicated:true` 与已受理答复；旧单答复不会作用于后续换班；
- 同一预约最多参加一张待确认单（再建单 → `409 appointment_already_in_swap`）；
- 待答复期间**原预约始终有效**。换班生效时旧安排编号置 `void` 并永久作废，
  即使以后换回原班也不能复用，新安排编号 `source=swap` 承接席位。

#### (5) 前台按名单签到（复用现有训练开单检查）

班次开始后、结束前，凭**正式安排编号**为名单中的一名成员签到。服务按该班次的
线路版本与教练调用现有训练开单逻辑：**发出训练单才算签到成功**；若开单检查不过
（如 `no_exit_path`），不写签到、不发单，可稍后再试。

```bash
curl -s -X POST $B/api/checkins -H 'Content-Type: application/json' -d '{
  "arrangement_no": "ARR-0003", "member_code": "m1"
}'
# -> 201 {"duplicated": false, "checkin": {...CHK-xxxx...}, "order": {...训练单...}}

# 同一成员重复办理已成功的签到 -> 201 duplicated:true，取回同一张训练单
curl -s "$B/api/checkins?session_id=1"     # 查询；也支持 ?arrangement_id=
```

拒绝码：`not_checkin_window`（未开课/已结束）、`member_not_in_roster`（不在名单）、
`arrangement_void`（换班后作废旧号）、`appointment_closed`、以及训练开单自身的
`no_exit_path` 等。原有散客 `POST /api/orders` 与场地流程保持不变。

---

### 5.11 家庭课包：批次登记 / 付费班扣课 / 退费与对账

> 一家人共用课时。课包按**购买批次**登记：有些批次只适用于特定成员和线路。
> 付费班每次成功签到扣一课时；退费从指定购买批次原路退回，由**独立的本地
> 模拟付款服务**完成（不接真实支付）。所有时间仍是服务端 UTC。

#### (1) 家庭账户与批次登记

```bash
# 建家庭账户
curl -s -X POST $B/api/family-accounts -H 'Content-Type: application/json' \
  -d '{"code":"FAM-LIN","name":"林家"}'            # 重号 -> 409 family_exists

# 登记购买批次：原付款编号、课时数、每课时整数金额（分）、适用成员、
# 适用线路、UTC 可用时段 [valid_from, valid_to)（含起点、不含终点）
curl -s -X POST $B/api/family-accounts/FAM-LIN/batches -H 'Content-Type: application/json' \
  -d '{"original_payment_no":"PAY-2026-1201","session_count":10,
       "unit_price_cents":12000,"member_codes":["小林","小夏"],
       "route_ids":[1],"valid_from":"2026-11-01 00:00:00",
       "valid_to":"2027-05-01 00:00:00"}'
# -> 201 批次视图（PB-0001）
# 原付款编号全馆唯一：原样重送 -> 200 duplicated:true 取回原登记；
# 同编号内容冲突 -> 409 payment_no_conflict
```

#### (2) 付费班签到扣课

建班时加 `"paid": true` 即付费班（`GET /api/sessions/*` 视图含 `paid`）。
付费班签到必须指定家庭账户；**扣课、签到、发训练单在同一事务内一起办成**，
任何一步失败整体回滚、可稍后再试；重送已成功的签到取回原训练单与原扣课回执。

```bash
curl -s -X POST $B/api/checkins -H 'Content-Type: application/json' \
  -d '{"arrangement_no":"ARR-0001","member_code":"小林","family_account":"FAM-LIN"}'
# -> 201 {"duplicated":false,"checkin":{...},"order":{...},
#         "debit":{"debit_no":"DB-0001","occurred_at":"...","route_id":1,...}}
```

承担规则：一笔扣课只能由**在该次签到首次办成时刻已经登记**、适用该成员、
适用该班次线路、且该时刻落在可用时段内的批次承担。后来登记的批次即使可用
时段追溯到过去，也不能承担此前的签到。没有可承担课时 -> `409
no_usable_sessions`（在途退款课时同样不可用）。预约与换班不扣课；免费班与
散客 `POST /api/orders` 流程不变。

#### (3) 退款申请（请求号幂等）

```bash
curl -s -X POST $B/api/refunds -H 'Content-Type: application/json' \
  -d '{"request_no":"REQ-0003","original_payment_no":"PAY-2026-1201","sessions":8}'
# -> 201 {"refund_no":"RF-0001","amount_cents":96000,"status":"pending",...}
# 同请求号同内容重送 -> 200 duplicated:true；内容冲突 -> 409 refund_request_conflict
```

受理条件：扣除这些课时以及已退回和正在退款的课时后，该家庭**每笔已发生的
扣课仍能在当初适用的批次间找到足额承担**（承担关系可重分配：小林的课当时
甲、乙各可承担一课时，退甲时改由乙承担；若乙只供其他成员使用，甲这课时就
不能退）。课包到期也可退尚能退的课时。拒绝码：
`refund_exceeds_available`（超过该批可退课时）、`refund_not_coverable`
（退后扣课无法足额承担，details 含 `max_refundable_now`）。

#### (4) 同步退款与对账

受理后退款处于 `pending`（在途课时被冻结，不能承担新签到）。财务主动同步：

```bash
curl -s -X POST $B/api/refunds/1/sync
# -> 200 {"outcome":"processing|success|failed|unconfirmed|already_*","refund":{...}}
```

馆方向模拟付款服务发送**退款编号、原付款编号、退款金额**；付款服务对相同
退款编号与参数只处理一次，每次请求返回该笔当前状态
（`processing/success/failed`，终态不再变化；同号参数冲突拒绝）。
确认 `success` 则课时永久扣除；确认 `failed` 才释放冻结课时。网络超时、
请求中断或响应无从确认时 `outcome=unconfirmed`，退款保持 `pending`，
财务可再次同步——进程重启、重复请求、多个并发同步都不会多退或多放课时；
等待付款服务期间其他家庭照常签到和申请退款（HTTP 调用不持有数据库锁）。

账户查询（财务看板）：

```bash
curl -s $B/api/family-accounts/FAM-LIN
# {"totals":{...},"batches":[{"batch_no":"PB-0001","refunded_sessions":8,
#    "inflight_sessions":0,"committed_sessions":2,"max_refundable_now":0,...}],
#  "debits":[已扣课回执...],"refunds":[退款申请进度...]}
curl -s "$B/api/refunds?family_id=1&status=pending"   # 按家庭/状态过滤
curl -s $B/api/refunds/1                               # 单笔详情
```

- `refunded_sessions`：已退（确认成功，永久扣除）；`inflight_sessions`：在途冻结；
- `committed_sessions`：被已发生扣课锁定、当前不能退的课时；
- `max_refundable_now`：**在当前承诺下该批最多还可申请退的课时数**。

#### (5) 本地模拟付款服务（独立进程、独立库）

```bash
python3 -m climbgym.paysim --db ./paysim.db --port 8100 --settle-ms 600
# 馆方服务启动时指向它：
python3 -m climbgym.server --db ./climbgym.db --pay-url http://127.0.0.1:8100
```

- `POST /api/pay/refunds` `{refund_no, original_payment_no, amount_cents}`：
  相同退款编号+相同参数只处理一次并返回当前状态；参数冲突 `409
  refund_param_conflict`；新退款 `settle_ms` 毫秒内为 `processing`。
- `GET /api/pay/refunds` / `GET /api/pay/refunds/{refund_no}`：台账（对账用）。
- 演示/测试控制端点：`POST /_control/drop {"count":1}`（下次请求处理并落库
  但丢弃应答）、`POST /_control/outcome {"refund_no":"RF-0007","terminal":"failed"}`
  （脚本化终态）。

**应答丢失如何继续办理**（`python3 sample_coursepack.py` 第 6 章完整演示）：
退款已到账但首个应答丢失 -> 馆方 `unconfirmed`，退款保持 `pending`、课时
冻结；付款服务台账里该笔已是终态且只有一条记录；财务再次 `sync`（相同退款
编号重发，付款服务不会重复处理）-> 取回终态，馆方与台账逐笔对上。

### 5.12 救援派工：救援队 / 按件装备 / 派工 / 接管 / 撤回 / 交回

> 值班员已经能从 `GET /api/assistance` 看到需协助的未结训练单（响应里带
> `rescue_dispatch` 标注是否已派工）。本节把这类待办办成救援派工：派一队人、
> 留好装备，由被派出的救援队确认接管与交回，全过程落 SQLite、可重启续办、
> 可审计。仍是本地数据模拟，不连接任何现场设备。

**状态机**（`rescue_dispatches.status`）：

```
                 接管 takeover(仅被派出队, 核实起点)
   dispatched ───────────────────────────────► active
      │                                          │
      │ 撤回 withdraw（仅接管前）                  │ 交回 handover（唯一终结）
      ▼                                          ▼
  withdrawn（终态，资源全释放）                closed（终态，队与剩余装备归还）
      ▲
      │ 接管前原回报确认人已到出口（系统自动）
   auto_closed（终态，资源全释放）
```

资源占用是状态的纯推导：`dispatched` 占用派工内**全部**备选的队/单/装备；
`active` 只占用选中备选的装备与整支队；三个终态不占任何资源。

#### (1) 馆方登记救援队

```bash
curl -s -X POST $B/api/rescue/teams -H 'Content-Type: application/json' -d '{
  "team_no": "RT-01", "name": "山鹰救援队", "leader": "高峰",
  "members": ["高峰", "林溪", "阿力"], "contact": "138-0000-0001"}'
# -> 201 {"id":1,"team_no":"RT-01",...,"members":[...],"current_dispatch":null}
# 重号 -> 409 rescue_team_exists
curl -s $B/api/rescue/teams        # 队列表，每项带 current_dispatch（在役派工或 null）
```

#### (2) 登记按件编号便携装备及其「落脚台→出口」覆盖范围

```bash
# 登记一件装备时可一并给 covers（覆盖组合独立于普通线路过渡，不校验岩点）
curl -s -X POST $B/api/rescue/equipment -H 'Content-Type: application/json' -d '{
  "equip_no": "EQ-002", "name": "折叠担架", "kind": "stretcher",
  "covers": [{"platform_id": 2, "exit_platform_id": 5, "note": "B 台转运到 D 出口"}]}'
# -> 201 装备视图（含 covers[]、current_hold、assignment_history[]）
# 之后追加覆盖组合：
curl -s -X POST $B/api/rescue/equipment/2/covers -H 'Content-Type: application/json' \
  -d '{"platform_id":3,"exit_platform_id":5}'
# 同一 (装备, 台, 出口) 重复 -> 409 rescue_cover_exists；台==出口 -> 400 bad_cover

curl -s $B/api/rescue/equipment                       # 全部装备（含 covers/current_hold）
curl -s $B/api/rescue/equipment/2                    # 单件详情 + 历次派工履历
# assignment_history 每项：dispatch_no、platform/exit_platform、state、
# reserved_at / released_at / returned_at —— 装备何时被谁占用、何时归还可查
```

装备备选生命周期 `state`：`reserved`（已派未接管，全部备选预留）→
`in_use`（接管选中、现场方案保留）→ `returned`（交回归还）；未选中的备选在
接管时变 `released_alternative`（`released_at=接管时刻`，立即能派给别的单）；
派工被撤回/自动结束则为 `released_with_dispatch` /
`released_order_reached_exit`。

#### (3) 值班员派工（请求号幂等；所有备选都兑现才发 DSP 号）

先从订单详情/协助名单拿到派工当时的可能落脚台
（`GET /api/orders/{oid}` 的 `possible_positions`；有未决指令时是
`{原台, 目的台}` 两个）。然后**每个可能台给一个备选**：

```bash
# request_no 必填（幂等键）；team_id 也可换成 "team_no":"RT-01"
curl -s -X POST $B/api/rescue/dispatches -H 'Content-Type: application/json' -d '{
  "request_no": "REQ-DSP-01",
  "order_id": 1,
  "team_id": 1,
  "requested_by": "值班员 小周",
  "note": "H2 故障，B 台可能被困",
  "options": [
    {"platform_id": 1, "exit_platform_id": 5, "equipment_id": 1},
    {"platform_id": 2, "exit_platform_id": 5, "equipment_id": 2}
  ]}'
# -> 201 {"duplicated":false,"dispatch":{
#      "dispatch_id":1,"dispatch_no":"DSP-0001","status":"dispatched",
#      "order":{...订单摘要...},"team":{...},
#      "source_instruction":{"instr_no":"INS-0001",...},
#      "options":[{"option_id":1,"platform":{"code":"A"},
#                  "exit_platform":{"code":"D"},
#                  "equipment":{"equip_no":"EQ-001"},"chosen":false,
#                  "lifecycle":{"state":"reserved",...}}, ...],
#      "takeover":null,"withdraw":null,"handover":null,
#      "timeline":[{"event":"created","at":"...","by":"值班员 小周"}],
#      "audit_ops":[{"seq":61,"op":"rescue_dispatch_created",...}]}}
# 同 request_no 同参重送 -> 200 {"duplicated":true,"dispatch":<同一 DSP-0001 原结果>}
```

规则要点：

- 备选 `platform_id` 集合必须**恰好等于**当前可能位置集合，否则
  `409 dispatch_options_mismatch`（details 给两边 id 与角色）；重复台 →
  `400 duplicate_option_platform`。
- `exit_platform_id` 必须是该单固定线路版本的出口；`platform_id==exit_platform_id`
  时该候选是**原地确认**，`equipment_id` 必须为 `null`；其余备选必须带装备且
  存在 `(equipment_id, platform_id, exit_platform_id)` 覆盖登记。
  任一不满足 → `409 dispatch_plan_unfulfillable`，`details.problems[]`
  逐条给出 `exit_not_in_order_version / inplace_option_with_equipment /
  equipment_required / equipment_cover_not_registered`，**不写任何派工**。
- 资源独占：订单已有在用派工 → `order_already_dispatched`；队在役 →
  `team_already_busy`；任一装备被别的在用派工占用 → `equipment_already_busy`
  （details 带 `dispatch_no`）。同件装备在本派工多个备选重复出现合法，占用去重。
- 同 `request_no` 同参重送 → `200 {"duplicated":true,"dispatch":<原结果>}`；
  同号异参（含换队/换备选）或把同一请求号用于接管/撤回/交回 →
  `409 rescue_request_conflict`。

查询进度与占用：

```bash
curl -s "$B/api/rescue/dispatches"                      # 全部（新→旧）
curl -s "$B/api/rescue/dispatches?status=active"        # dispatched/active/withdrawn/closed/auto_closed/all
curl -s "$B/api/rescue/dispatches?order_id=1&team_id=1"
curl -s $B/api/rescue/dispatches/1                      # 单张详情（timeline + audit_ops）
curl -s $B/api/rescue/resources
# {"summary":{...计数...},"occupied_teams":[...],"occupied_orders":[...],
#  "occupied_equipment":[{"equipment_id":2,"equip_no":"EQ-002","holds":[
#     {"dispatch_no":"DSP-0001","role":"reserved_alternative",
#      "platform":{code:B},"exit_platform":{code:D}}]}]}
```

#### (4) 被派出的救援队确认接管（核实人的台与未决步）

```bash
# team_id 必须等于派工指定的队（或用 team_no），否则 403 rescue_team_mismatch；
# seen_platform_id 是接管时确认看到人的落脚台，须为订单当前仍可能的位置；
# 派工时存在未决指令时 step_outcome 必填：succeeded（走成，应在目的台）
# 或 failed（没走成，应在原台）；派工无未决指令时不传该字段。
curl -s -X POST $B/api/rescue/dispatches/1/takeover \
  -H 'Content-Type: application/json' -d '{
  "request_no": "REQ-TKO-01",
  "team_id": 1,
  "responder": "高峰",
  "seen_platform_id": 1,
  "step_outcome": "failed"}'
# -> 200 {"duplicated":false,"dispatch":{"status":"active",
#    "chosen_option_id":1,
#    "takeover":{"at":"...","responder":"高峰",
#                "seen_platform":{"code":"A"},"verified_result":"failed"},
#    "options":[... A 方案 chosen=true lifecycle=in_use;
#             B 备选 lifecycle=released_alternative released_at=接管时刻 ...]}}
```

- 派工时**没有**未决指令：不传 `step_outcome`，且 `seen_platform_id` 必须等于
  订单最后确认位置。
- 派工时**有**未决指令：
  - 接管前已有原回报：`step_outcome` 必须与回报一致
    （`arrived→succeeded`、`stayed→failed`），且 seen 台等于指令目的/原台，
    否则 `takeover_verification_conflict` / `takeover_seen_mismatch`；
  - 尚无原回报：核实结果与 seen 台必须自洽（`succeeded`↔目的台、`failed`↔原台），
    否则 `takeover_verification_mismatch`（事务回滚，派工仍 dispatched）。
    `failed` 会在同一事务登记该单的失败过渡（之后恢复普通训练也不能再试），
    并清除订单未决指针。
- 接管成功后未选中备选的装备立即释放（可立刻被新派工使用，见样例第 8 章
  EQ-002→DSP-0003）；队与选中装备继续被本派工占用。
- 接管请求号同样幂等：重送取回首次接管响应；对已 active 的派工用**新**请求号
  再接管 → `409 dispatch_already_taken_over`。

#### (5) 接管前撤回（值班员）

```bash
curl -s -X POST $B/api/rescue/dispatches/1/withdraw \
  -H 'Content-Type: application/json' \
  -d '{"request_no":"REQ-WD-01","operator":"值班员 小周","reason":"选手已自行回到 A"}'
# -> 200 {"dispatch":{status:"withdrawn", withdraw:{...}}}；队与全部装备释放
```

撤回只允许 `dispatched`：已接管 → `409 takeover_cannot_withdraw`（接管后只能
交回）；已终态 → `409 dispatch_closed`。撤回后订单的未决指令/失败记录原样保留，
原回报、请领、取消全部按第 5.5–5.7 节原规则办理。

#### (6) 现场交回（被派出的队；两种结果）

```bash
# ① 已把人交到接管方案指定的出口（选中备选的 exit_platform）
curl -s -X POST $B/api/rescue/dispatches/2/handover \
  -H 'Content-Type: application/json' -d '{
  "request_no":"REQ-HO-02","team_id":2,"responder":"沈冰",
  "outcome":"delivered","note":"担架转运到 D 出口"}'
# -> 200 {"dispatch":{status:"closed",handover:{outcome:delivered,platform:{code:D}}},
#         "order":{status:"completed",position:{code:D},...}}

# ② 没有移动，在接管时确认的落脚台交还给训练员
curl -s -X POST $B/api/rescue/dispatches/1/handover \
  -H 'Content-Type: application/json' -d '{
  "request_no":"REQ-HO-01","team_id":1,"responder":"高峰",
  "outcome":"returned","platform_id":1,"note":"在 A 台交还"}'
# -> 200 {"dispatch":{status:"closed",...},"order":{status:"active",position:{code:A}}}
```

- `delivered`：交回地点强制为选中备选的方案出口（给 `platform_id` 必须一致，
  否则 `handover_platform_mismatch`）；该台是订单版本出口 → 订单
  `completed`、写 `completed_at`。
- `returned`：交回台默认/必须等于接管确认台；该台恰为出口时同样结单，否则订单
  位置更新到该台、保持 `active`，训练从该台按原规则继续（已失败过渡仍不可重试，
  请领双结果闸门照常生效）。
- 非派出队交回 → `403 rescue_team_mismatch`；未接管先交回 →
  `409 handover_before_takeover`；终态再交回 → `409 dispatch_closed`。
- 两种交回都在同一事务内置派工 `closed`、归还队伍与选中装备，并更新订单；
  交回请求号重送取回原结果。

#### (7) 接管后迟到的旧训练回报（与救援记录的衔接）

接管时若旧指令尚无回报，救援核实已固化起点；之后原训练终端才送达回报时，
仍走 `POST /api/instructions/{iid}/reports`：

- 结果与接管核实相符（如接管核实 `failed`，迟到 `stayed`）→ `200`，响应额外带
  `"rescue_report":{"matched_takeover":true,"order_mutated":false}` 与
  `rescue_dispatch`；`reports` 行照常写入、指令变 `reported`（`GET
  /api/instructions/{iid}` 可查原回报），但订单位置/未决指针/当前动作不被改动；
- 结果不符 → `409 conflicting_report`，回报不留存；
- 若接管前回报已到，则按 5.7 既有重送/冲突规则处理，接管校验保证两者一致。
- 派工**尚未接管**时收到的回报完全走原状态机；若 `arrived` 到出口，服务在同一
  事务里把派工置 `auto_closed` 并释放资源（可在派工详情 timeline 看到
  `auto_closed` 事件）。

#### (8) 可复跑本地样例

`python3 sample_rescue.py`（默认重建 `data/sample_rescue.db`，也可
`--db /tmp/rescue.db`）在后台起真实 HTTP 服务并打印 12 章中文剧情，关键断言
全部通过才退出 0。它专门演示题目要求的一幕：

1. O1（小林，`ORD-0001`）有未决指令 INS-0001（可能台 A/B）且 H2 故障 →
   需协助；派工 **DSP-0001**（RT-01），A 备选 `EQ-001→D`、B 备选
   `EQ-002→D`；
2. RT-01 接管确认人在 **A**、核实 t1 **没走成** → 只保留 EQ-001，**EQ-002
   被释放**；
3. 旧训练回报 `stayed` **晚于接管**到达 → 与接管记录相符，作为 INS-0001 原
   回报留存（`GET /api/instructions/1` 可见），订单位置不变、冲突
   `arrived` 被拒；
4. 已释放的 **EQ-002** 连同 EQ-003 派给 O2（小夏）的 **DSP-0003**（RT-02），
   `GET /api/rescue/resources` 可核对占用先后；
5. DSP-0001 在 A 台原地交回 → O1 恢复训练，t1 被永久禁用，经 t3→t4 到 D
   结单；DSP-0003 接管 B（核实走成）选中 EQ-002，交回 `delivered` 到 D →
   O2 结单、EQ-002 归还；装备履历显示
   `DSP-0001 released_alternative → DSP-0003 returned`；
6. 另含 O3 派工 DSP-0002 接管前撤回并按原规则完成、请求号重放/同号异参、
   越权队 403、重启后三张派工与台账/履历全部延续。

自动化覆盖见 `tests/test_rescue.py`（26 个 HTTP 级用例，含 8 线程同请求号
并发派工只发一个号、8 线程不同请求号同单只有一个成功、6 线程并发同一接管
请求只一次状态转换、重启续办、改装闸门在接管前后的衔接与资源隔离）。

---

## 6. 最短完整工作流（可直接复制串联）

```bash
B=http://127.0.0.1:8000
# 1) 建墙/台/孔（省略 id 提取时可照 sample.py 的 Client 写法）
curl -s -X POST $B/api/walls -H 'Content-Type: application/json' -d '{"code":"W","name":"馆"}'
# 2) 建台、建孔 -> 安装岩点 -> 每件 pass 检验
# 3) 建两条共享孔位的线路
# 4) 开单
O1=$(curl -s -X POST $B/api/orders -H 'Content-Type: application/json' \
      -d '{"route_id":1,"climber_code":"小林","trainer":"周"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["order_id"])')
# 5) 查下一步并请领
TID=$(curl -s $B/api/orders/$O1/next | python3 -c 'import sys,json;d=json.load(sys.stdin);print(next(t["transition_id"] for t in d["transitions"] if t["claimable"]))')
INS=$(curl -s -X POST $B/api/orders/$O1/claims -H 'Content-Type: application/json' -d "{\"transition_id\":$TID}" \
      | python3 -c 'import sys,json;print(json.load(sys.stdin)["instruction"]["instruction_id"])')
# 6) 管理员评估改装（此刻若 INS 未回报且批次动了指令所列安装 -> allowed:false）
curl -s -X POST $B/api/modifications/evaluate -H 'Content-Type: application/json' -d @plan.json
# 7) 现场回报
curl -s -X POST $B/api/instructions/$INS/reports -H 'Content-Type: application/json' \
      -d '{"result":"arrived"}'
# 8) 改装提交 -> 对新安装检验 -> 继续后续步骤直到出口结单
```

`sample.py` 把上述流程（含延迟、故障、拒绝、重送冲突、重启）全部自动化并打印中文剧情。

---

## 7. 本地样例展示的两个重点

运行 `python3 sample.py` 后，输出按 11 个章节推进：

1. 1 面墙、5 台（A 入口 / B、C 中转 / D、E 出口）、10 孔、10 件已检岩点。
2. **两条线路共用岩点**：
   - 红线 R1：`A→B[H1,H2]→D[H3]`，另有备选 `A→C[H4]→D[H5]` 与回环 `C→B[H6]`；
   - 蓝线 R2：`A→C[H2,H7]→E[H5]`，另有备选 `A→B[H8]→E[H9]` 与 `C→B[H10]`；
   - **H2 上的同一安装 `I0002` 同时服务 R1-t1 与 R2-t1；H5 的 `I0005` 同时服务
     R1-t4 与 R2-t2**。
3. 为小林（ORD-0001/R1）、小夏（ORD-0002/R2）开单。
4. 管理员评估多孔位批次 M（同批换 H2、H3）：无未决步骤时 `allowed=true`
   （改装后新点未检，但 O1 走 H4/H5 备选、O2 走 H8/H9 备选）。
5. O1 请领 R1-t1，指令 `INS-0001` 列出实际安装 `I0001、I0002`。
6. **回报延迟**：现场未回报期间再评估 M → `allowed=false`，两条阻断：
   - `pending_installation_not_guaranteed`：指令所列 `I0002` 会被拆除；
   - `no_exit_path_after_batch`（目的台 B）：B 的唯一出口 t2 依赖被换的 H3。
   正式提交得到 `409 modification_rejected`（批次 `MOD-0001` 留档），H2 仍是 I0002。
7. 现场上报 H3 的 I3 缺陷 → `/api/assistance` 立即列出“小林 / 教练 周野”；
   现场如实回报 `stayed`（重送取回原结果、冲突 `arrived` 被拒）；
   修理 I3 并对当前安装复检 pass → 协助名单清零。
8. 延迟解除后 M 重新 `allowed`，提交为 `MOD-0002` 应用；新安装 I0011/I0012
   `usable=false`；O2 请领 R2-t1 被 `transition_unavailable` 挡住；两件新点复检合格。
9. O2 经 `R2-t1 → arrived(C)`、`R2-t2 → arrived(E)` 在出口结单 `completed`。
10. O1 因 t1 已判失败，剩余首步 t3 触发 `claim_unsafe`（若再失败 A 台无离场），
    教练登记 `cancelled`；其他单不受影响。
11. 关闭并重启服务（同一 SQLite 文件）：健康检查、订单状态、`INS-0001` 原回报
    `stayed`、被拒批次 `MOD-0001`、`op_log` 全序均保留。

---

## 8. 并发、事务与“完整先后顺序”

- 服务基于 `ThreadingHTTPServer`，每请求一个 SQLite 连接；数据库启用 **WAL**、
  `busy_timeout=15s`、外键约束。
- 所有“读状态 → 业务判断 → 写状态”的操作（请领、回报、故障、检验、安装/拆除、
  批次提交、开单、取消）都在单个 `BEGIN IMMEDIATE` 写事务中完成；写事务在 SQLite
  层串行，因此**检查与提交之间不会插入另一个会改变结论的操作**。
- 批次被拒时，拒绝记录在同一事务中写入并提交后才返回 409；批次应用是一个事务，
  多个孔位项要么全部生效要么全部回滚。
- 每次状态变更在同一事务内写一行 `op_log`（`AUTOINCREMENT seq`）。多个并发请求的
  提交顺序就是 `seq` 的顺序，即系统对外承诺的**线性化全序**；`GET /api/ops` 可审计。
- 测试 `tests/test_climbgym.py` 覆盖：8 线程并发请领同一步仅 1 个 201 其余
  `step_pending`；6 线程并发同一回报仅 1 条非重复受理其余取回原结果；
  10 线程并发开单编号唯一；以及重启持久化与全部闸门分支。
- 团体课的预约、退约、建换班单、答复、签到同样在单个 `BEGIN IMMEDIATE`
  事务内“检查 + 写入”，因此并发预约满班仅 1 个成功、并发答复仅 1 次触发整单生效。
  每张待确认单的选班是对**完整安排**的确定性穷举（先比换班组数，再比登记顺序，
  最后比志愿顺序），容量把本单腾出的席位与其他待确认单的最坏情况净流入一并计入。
- **到期不占位**：每个写事务开头、以及服务启动时都执行 `sweep_expired`，
  把截止时刻已过的待确认单置 `failed/expired` 并释放全部席位与预约锁定；
  只读查询用 `effective_status=expired` 实时反映，重启后有效待确认单可继续办理。
- **课包与退款**：批次登记、签到扣课、退款受理同样在单个 `BEGIN IMMEDIATE`
  事务内“检查 + 写入”；扣课承担可行性是确定性二分匹配（按扣课发生时刻、
  登记时刻、成员/线路/时段过滤）。退款同步的 HTTP 调用**不持有数据库事务**，
  应答落库用条件更新结算，因此等待付款服务期间其他请求照常办理，且并发
  同步/重试/重启不会多退或多放课时。模拟付款服务自身也是
  `BEGIN IMMEDIATE` + 退款编号唯一约束，保证同号只处理一次。
- **救援派工**：登记、派工、接管、撤回、交回与“晚到旧回报”衔接全部在单个
  `BEGIN IMMEDIATE` 事务内完成检查+写入；资源占用（单/队/装备）由派工状态与
  选中备选在同一事务内推导，因此“接管释放备选装备”和“另一张派工占用该装备”
  的并发先后就是两个写事务的提交顺序，可由 `op_log.seq` 解释（并发测试验证
  同请求号 8 线程只发一个派工号、不同请求号同单只有一个成功、同接管请求
  6 线程只一次状态转换）。四类动作的 `request_no` 台账与派工行唯一约束双重
  保证幂等；救援只读查询（派工详情/资源总览/装备履历）在显式 WAL 一致性读
  事务中组装，交接（交回同时改派工与订单）对读者只呈现提交前或提交后的完整
  状态，读不到半次交接。所有救援表随 `CREATE TABLE IF NOT EXISTS` 建在现有
  SQLite 库上，重启后派工状态机、请求台账与装备履历继续可查可办。

本地模拟不接设备：所谓“现场”由调用方（或 `sample.py` / 测试中的 HTTP 客户端）
扮演，服务只保证指令、回报、状态与审计的一致性。

---

## 9. 目录结构

```
/workspace
├── climbgym/
│   ├── __init__.py
│   ├── db.py        # SQLite schema、连接(WAL/busy_timeout)、写事务/一致性读事务、op_log
│   ├── domain.py    # 图/路径、可用性、订单状态机、请领闸门、批次投影与评估、序列化
│   ├── rescue.py    # 救援派工：队/装备/覆盖登记、派工备选与独占、接管核实、撤回、交回、
│   │                #   请求号幂等台账、资源占用推导、晚到旧回报衔接、派工/装备履历序列化
│   ├── booking.py   # 班次/团体预约/联组换班选班算法与生命周期/按名单签到（含付费班扣课入口）
│   ├── coursepack.py # 家庭课包：批次登记、扣课承担匹配、退款受理与付款服务同步
│   ├── paysim.py    # 独立本地模拟付款服务（单独进程/库，幂等退款，不接真实支付）
│   └── server.py    # stdlib http.server 路由与 JSON API、make_server/main
├── tests/
│   ├── test_climbgym.py   # 18 个 HTTP 级用例（岩点/训练单/改装，含并发与重启）
│   ├── test_booking.py    # 20 个 HTTP 级用例（预约/满班互换/截止/签到/并发答复/重启）
│   ├── test_coursepack.py # 21 个 HTTP 级用例（课包/扣课/退款规则/应答丢失/并发同步）
│   └── test_rescue.py     # 26 个 HTTP 级用例（登记/派工闸门/独占/接管核实/晚到回报/
│                          #   装备复用/撤回/交回/请求号幂等/并发/重启/改装闸门衔接/资源隔离）
├── sample.py           # 可运行中文剧情样例（两条线路共用岩点 + 延迟回报改变改装可行性）
├── sample_booking.py   # 可运行团体课样例（满班互换、整单失效、按名单签到、重启延续）
├── sample_coursepack.py # 可运行课包样例（签到扣课、退款同步、应答丢失后对账）
├── sample_rescue.py    # 可运行救援派工样例（晚到接管后旧回报留存 + 释放装备派给另一张单）
├── data/               # 样例数据库目录（sample.py / sample_rescue.py 默认写这里）
└── README.md           # 本文件
```

## 10. 约定与边界

- 这是**本地模拟后端**，没有鉴权/多用户/HTTPS；绑定 `127.0.0.1` 即可，需要局域网
  访问时自行加网关或改 `--host 0.0.0.0`（风险自负）。
- 不包含真实设备控制、摄像头、消息推送；“指令下发”体现为可查询的稳定指令记录，
  现场回报由 API 输入。
- 时间戳使用 SQLite UTC；如需本地时区展示由调用方转换。
- 无第三方依赖；如运行环境限制写 `/workspace`，用 `--db /tmp/xxx.db` 或
  `CLIMBGYM_DB` 指定可写路径。
