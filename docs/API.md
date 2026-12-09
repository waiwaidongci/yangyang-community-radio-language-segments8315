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

## 收带公报动作

| 动作 | 关键字段 | 说明 |
| --- | --- | --- |
| `register-tape-intake` | `batch`、`issue`、`tapes[]` | 登记单语母带（每盘含 `station`、`language`、`tape`），同盘重复登记不重复计数；可带 Idempotency-Key |
| `publish-intake-gazette` | `batch`、`issue`、`stations[]` | 圈选台站出刊，返回每站 `total`、`language_counts`、`suppressed_languages`、`total_suppressed`；可带 Idempotency-Key |
| `read-tape-intake-totals` | `batch`、`issue`、`stations[]` | 馆内回读实收盘数，不抑制，不使用 Idempotency-Key |
| `read-intake-gazette` | `batch`、`issue`、`stations[]` | 读取已刊出公报；任一台站未出刊返回 404 `gazette_unknown` |
| `compare-intake-batch-issues` | `batch`，可选 `stations`、`limit` | 同批各期内部对照，并排实收盘数与刊出数 |

小单元抑制：实收盘数不足 3 的语种从 `language_counts` 中隐去；某站只有一个被抑制
语种时，该站 `total` 返回 `null` 且 `total_suppressed=true`，避免唯一缺失值被
总数减去已刊登值反推。被抑制语种不少于两种时总数照常刊出。
