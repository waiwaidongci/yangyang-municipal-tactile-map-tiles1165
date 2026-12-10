# 备片箱单、放行概率保底与铅封续配

本文件描述在既有触觉地图拼片服务上新增的「检尺判定 + 备片箱单」能力。
所有动作仍通过同一个 JSON 动作分发入口（CLI 子命令或
`POST /v1/actions/{action}`），状态保存在同一 SQLite 库中。

## 1. 检尺判定（修复）

同一块物理拼片可以有两张（或多张）检尺单，每张单有自己的票号（记录的
`event` / `ticket`）。判定按**拼片编号**聚合全部读数：

- `tile_layout.scale_summary(catalog, rows)` 返回每块片的
  `declared`、`readings[{event,ticket,measured_scale,deviation}]`、
  `max_deviation` 与 `status`（`qualified` / `review` / `unknown_tile`）。
- 最大比例偏差 = 该块片所有读数相对目录声明比例的最大绝对差；票号只作为
  证据字段，绝不参与分组或取最大值。因此只改后一张单的票号，`max_deviation`
  不变（示例：声明 250，读数 250 与 270 → 最大偏差恒为 20，状态 `review`）。
- `tile_layout.analyze` 对每块片只产出一条 `scale_reconciliation` 不变量，
  其 `residual` 即最大偏差，`evidence.readings` 保留每张单。
- 回读动作 `scale-readback`（别名 `inspect-scale-readback`、
  `read-scale-inspections`、`query-scale-deviation`、`list-scale-slips`、
  `tile-scale-readback` 等）读取指定流最新帧；带 `tile` 时返回单片结论，
  不带时返回整帧汇总。该路径只走主键/索引读取，20 次回读（两名检修员各
  十次）的第十九快响应远低于 100 ms。

读数有出入的片进入 `review_tiles` 留库复核，箱规划与拼片枚举都会把它
排除；同一地图的其他合格片仍可入选。

## 2. 库房放行范围

用 `publish-release-ranges`（别名 `record-batch-release-ranges`、
`stage-release-ranges`、`update-release-ranges` 等）按 `scope` 发布版本化
范围单：

```json
{
  "scope": "plaza",
  "revision": 1,
  "at": 1796846500,
  "batches": [
    {"lot": "lot-walk", "low": 1, "high": 1},
    {"lot": "lot-la", "low": 0.5, "high": 0.5, "embargo": false}
  ],
  "joint_ranges": [
    {"id": "light-pair", "lots": ["lot-la", "lot-lb"], "low": 0.5, "high": 0.5}
  ]
}
```

- 每个批次（lot）给出放行概率的上下限 `[low, high]`（小数或 0–100 的
  百分数都接受；`embargo:true` 或 `high:0` 视同封存，不能新装入箱）。
- `joint_ranges` 给出一组批次「合在一起全放行」的概率范围；库房没有把握
  的相依关系不做任何假设。
- 版本按 `(scope, revision)` 连续不可变；同版本同摘要幂等，同版本不同
  内容返回 `range_revision_conflict`；不传 `revision` 时自动递增。
- 箱规划请求也可以直接带顶层 `batches` / `joint_ranges`（或嵌套
  `release_ranges`）作为一次性内联资料。
- 若全部范围约束在任何分布下都无法同时成立（例如 A≥0.9、B≥0.9 而
  A∧B≤0.1），规划返回 `status:"suspended"`、
  `hold_reason:"warehouse_ranges_conflict"` 与 `conflicts`，不签箱单。

## 3. 箱单与保底成数

箱规划复用既有规矩：比例、材料、种类、封存批次、固定边旋转、相邻边接口
相容、同一实体片不占两个单元格；每块片的重量来自目录行的 `weight`
（公斤整数，缺省 1；也可用请求的 `weights` 覆盖），箱单行随单报重量。

`plan-spare-box`（只读；别名 `recall-spare-box`、`prepare-spare-box`、
`plan-tile-box` 等）与 `issue-spare-box-order`（持久化箱单；别名
`open-spare-box-order`、`create-spare-box-order`、`sign-spare-box`、
`pack-spare-tile-box` 等）接受与 `recall-tactile-map-layout` 相同的地图
准则，并用 `recommendation_id`（或 `request_id`）挂到已有的拼片推荐证据
版本；也可直接给 `stream` + `cells/scale/material`。在推荐入口
`recall-tactile-map-layout` 的请求里附带 `weight_limit` /
`driver_weight` / `target_cheng` / `release_ranges` / `scope` 等参数时，
响应会额外带 `spare_box` 规划。

对每个候选箱（一个箱可在同一单元格放多块备选片）：

1. 枚举箱内所有完整接缝布局；
2. 把批次放行状态建成原子情形（每批一位），箱成功事件是「存在一个布局，
   其用到的批次全部放行」；
3. 在满足全部边际区间与联合区间的**所有**情形分布上，求箱成功概率的
   最小值。求解器是标准库 `fractions` 实现的两阶段 Bland 单纯形
   （`service/domain/release_model.py`），结果精确、保底可碰到；
4. 箱单写明 `packing`（入选片、重量、基准布局）、`total_weight`、
   `guarantee.floor_exact`（如 `"1/2"`）、`guaranteed_probability`
   （0.5）、`guaranteed_cheng`（5 成）以及 `scenarios` 见证分布：每个
   非零原子情形的 `weight_exact`/`weight`/`percent`/各批 `releases`/
   `success`。`inspect-box-guarantee`（别名 `query-box-distribution`）
   可按箱号随时查到这套占比。

示例（入口+步道两格；步道片 1 kg 必放；两块轻入口片各 1 kg、各 50%，
联合全放行范围 0.5；重入口片 4 kg 必放，接缝都合适）：

- 司机上限 2 kg、导览组目标 10 成时，默认以司机载重为锚选定
  `walk-main + entry-light-a`：整箱 2 kg，保底 1/2（5 成），
  `extra_weight=0`、`owed_cheng=5`。见证分布恰为「两片同放同停」：
  轻批与步道全放行占 1/2，仅步道放行（轻入口停）占 1/2。
- 帕累托前沿同时给出 `walk-main + entry-heavy`：5 kg、保底 1、
  `extra_weight=3`、`owed_cheng=0`；以及对称的另一块轻片方案。
  多带一块轻片（3 kg、保底仍 1/2）被 dominates，不会被签。
- 若存在同时满足两目标的箱（如 D=5、C=10 时的重片方案），直接签
  `selection_rule:"both_targets_met"`。
- 条件合不到一处时仍签一箱，并写清 `decision.extra_weight`（多背公斤）与
  `decision.owed_cheng`（欠下的成数）；已达标一项记 0。选择是
  `(超重, 欠成)` 字典序最优且帕累托最优；`prefer:"probability"` 可改为
  先保成数的锚点（示例会选 4 kg 重片：多背 3 kg、欠 0 成）。
  `decision.pareto_frontier` 列出全部非支配箱及其两项欠账。

## 4. 铅封、更正并发与原箱号续配

- `seal-box-tile`（别名 `lead-seal-box-tile`、`apply-lead-seal`）在出车
  前把箱内一块片铅封：给 `seal_id`（封签号）、`box_id`、`tile`。
  封签记录当时的片号、批次、重量，以及整箱在「提交该事务时已提交的最新
  范围」下重算的保底成数与范围版本（不可变快照）。同一封签号重试、或对
  同一箱同一块片换封签号重试，都返回原记录，不新增封签、不重复占重
  （箱行重量只算一次）；传输层 `Idempotency-Key` 对写动作同样生效。
- `read-seal-tag`（别名 `seal-tag-readback`、`inspect-seal-tag`）按封签
  号回读 `tile_snapshot` 与 `box_snapshot`（当时片号、重量、整箱保底成数）。
- 晚到的复检通过新版本 `publish-release-ranges` 改动范围。
  `reconfigure-spare-box`（别名 `renew-spare-box`、`continue-spare-box`）
  凭原箱号续配：铅封片保留在箱行中、照占重量且不可被替换；其余位按最新
  范围与载重上限重新选片。若铅封片所在批次被更正为封存（范围 0 或
  embargo），它仍在车上、仍占重量，但枚举布局时不会被使用，响应带
  `sealed_tile_batch_quarantined` 警告。每次续配递增 `order_revision`
  并写入 `spare_box_versions`；同一 `request_id`/`mutation_id` 重试返回
  同一版本。
- 铅封与更正都走 SQLite `BEGIN IMMEDIATE` 写事务串行化：先提交者生效。
  若更正先提交，铅封快照记录新范围下的保底；若铅封先提交，封签回读永远
  保留旧快照，而后续续配使用新范围。

## 5. 主要持久化表

`release_range_sheets` / `release_range_history`（范围单当前版与历史）、
`spare_box_orders`（箱单与决策快照）、`spare_box_lines`（箱内片与铅封
标记）、`spare_box_versions`（续配版本）、`box_seals`（封签与当时快照）、
`box_mutations`（续配幂等台账）。旧有的 `measurement_frames`、
`dispatch_proposals`、`release_register` 等表与全部既有动作语义不变。

可运行的端到端样例：

```sh
python3 -m service --db /tmp/box.sqlite3 demo --scenario fixtures/box-demo.json
python3 -m unittest tests.test_spare_box tests.test_scale_slips
```
