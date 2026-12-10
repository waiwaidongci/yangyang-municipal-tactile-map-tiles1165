# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 检尺回读与备片箱

新增动作（均有多个同义动词别名，完整列表见 `GET /v1/actions`）：

| 动作 | 用途 |
| --- | --- |
| `scale-readback` | 按流（可带 `tile`）回读每块片全部检尺单的最大比例偏差与 `review`/`qualified` 判定 |
| `publish-release-ranges` | 发布版本化的批次放行概率上下限与联合全放行范围 |
| `inspect-release-ranges` / `list-release-range-versions` | 查看当前范围单与版本史 |
| `plan-spare-box` | 按地图准则、载重上限与司机/导览目标枚举箱并计算保底成数与见证分布 |
| `issue-spare-box-order` | 持久化并签发备片箱单（返回箱号、装法、保底、欠账与帕累托前沿） |
| `inspect-spare-box-order` / `inspect-box-guarantee` / `list-spare-box-orders` | 回读箱单、保底情形占比与箱单列表 |
| `seal-box-tile` / `read-seal-tag` | 铅封箱内一片 / 按封签号回读当时片号、重量与整箱保底成数 |
| `reconfigure-spare-box` | 凭原箱号续配：铅封片照占重量，余位按最新范围更换 |

矛盾范围使规划返回 HTTP 200 的 `status:"suspended"`（`hold_reason` 为
`warehouse_ranges_conflict`），不签发箱单。详细业务契约与数值样例见
[SPARE_BOX.md](SPARE_BOX.md)，可重放流程见
`fixtures/box-demo.json`（`python3 -m service demo --scenario fixtures/box-demo.json`）。

