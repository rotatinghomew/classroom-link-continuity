# 教材配套资源服务

接收编辑提交的书版、印刷批次、页内用途、资源版本和依据材料，接收审核员对具体
用途的发布或停用决定，并把这些决定落到在线入口与教室网关的实际交付/撤回上。

只用 Python 3.11 标准库（`sqlite3`、`http.server`、`urllib`、`zoneinfo`）。

## 快速开始

```bash
# 1. 启动本地演练伙伴（下发/撤回的受理端）
python3 partner/server.py --port 8087

# 2. 装载 data/ 合成资料（只登记，不发布）
python3 -m app.seed --db var/demo.sqlite3

# 3. 启动服务
python3 -m app.http --port 8080 --db var/demo.sqlite3 \
    --partner http://127.0.0.1:8087/packages

# 4. 运行测试
python3 -m unittest discover -s tests -v
```

`app.seed --publish` 会代替审核员发布全部送审用途，仅用于本地演示。

## 领域模型

| 概念 | 含义 | 身份 |
| --- | --- | --- |
| 书版 | ISBN + 版次 | — |
| 印刷码 | 实际印在纸上的码 | ISBN + 版次 + 印次 + 页内码 |
| 页内用途 | 该码在书页上要提供的教学用途 | 页内码记录上的 `page` + `purpose` |
| 资源版本 | 具体内容 | `locator` + `digest`，同名地址可有新版本 |
| 用途（citation） | 某印刷码在某学校范围使用某资源版本 | 印刷码 + 学校范围 + 资源版本 |
| 审核决定 | 对某条用途发布或停用，或按资源版本停用 | `decisions` |

几条不变式：

- 资源升级或重新送审**不会**改变已印码的身份，换不掉它对应的书版与页内用途。
- 一条用途只有在其最新审核决定为发布、且该资源版本未被整体停用时才公开。
- 按用途停用只影响该条；按资源版本停用影响所有引用该版本的用途。历史决定与
  依据始终保留，停用的用途不能靠再签一条发布决定“复活”。
- 替代必须是**同一印刷码**（同版次、同页码、同页内用途）下的另一条用途，并且
  有自己的发布决定。同一资源地址在别处获准，不构成这里已获准。

## 停用之后

停用受理后：

- **在线校点**（`mode=online`）：当前公开结果立即变为不可用；没有离线包。
- **网关校点**（`mode=gateway`）：为已发出的包生成撤回交接；请求已发出但结果
  未知的包记为“撤回中”，**不能**说成已收回。网关重新联网、合作方撤回完成或
  离线窗口结束，三者任一成立才确认停止。
- 从未发出下发单的交付在本地直接取消，不虚构外部撤回。
- 停用记录时若有网关校点尚无交付记录、却有未结束的课时，生成处置项
  （`open_sweeps`），待核实后再关闭。

老师的校点视图（`GET /v1/codes/{code}?school=...`）给出：

- `state`：`switched` / `switching` / `available` / `retiring` / `blocked`
- `reason`：固定枚举，便于前端分支
- `next_steps`：校方可以采取的下一步
- `confirm_by`：最迟何时可确认旧包停止
- `deliveries[].availability`：`usable_now` / `usable_later` / `retiring` /
  `stopped` / `expired` / `not_delivered`

网关包的可离线使用截止取三者最早：

1. 该课时结束；
2. 合作方受理时给出的授权截止（`lease_until`，服务下发时不超过课时结束）；
3. 课时起点 + 学校最长离线许可分钟数。

## 与合作方的交接

`partner/exchange.json` 定义 `stage` / `retire` 两种动作。服务：

- 先落库再发送；重试沿用同一 `operation_id`（由交付与动作确定）。
- 网络错误不视为“未受理”：保留待查，并立即尝试查询回执。
- 重复下发、换包与停用相遇时，后到的旧回执会写进 `handoff_events`
  （`late_stage_after_retire`），只解释该校点曾经领过哪一包，不恢复可用性。
- 服务重启后，`handoffs` 中的 `pending` / `accepted` / `unknown` 会在下次
  同步时继续查询推进；`POST /v1/sync` 可手动触发一轮。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/v1/books` | 登记书版/印刷码 |
| POST | `/v1/resources` | 登记资源版本 |
| POST | `/v1/schools` | 登记校点 |
| POST | `/v1/lessons` | 登记课时 |
| POST | `/v1/citations` | 送审用途（带依据材料） |
| POST | `/v1/decisions` | 审核发布/停用（支持 `Idempotency-Key`） |
| GET | `/v1/codes/{code}` | 按印刷码查公开、审核、替代、交付进展 |
| GET | `/v1/books/{id}/current?school=` | 某书版在某校点的当前公开结果 |
| GET | `/v1/schools/{id}` | 校点视图（含所有相关印刷码） |
| GET | `/v1/schools`、`/v1/lessons`、`/v1/books` | 清单 |
| POST | `/v1/schools/{id}/presence` | 网关联网/离线 |
| GET | `/v1/operations` | 交接、回执与未完成处置 |
| POST | `/v1/sync` | 主动推进一轮下发/对账 |

请求体均为 UTF-8 JSON；错误统一为
`{"error": 代码, "message": 说明, "field": 可选字段}`。

### 送审示例

```json
POST /v1/citations
{
  "book": "bk_...",
  "school": "*",
  "resource": {"locator": "https://...", "digest": "sha256:v2"},
  "evidence": ["编辑复听记录A", {"kind": "页码核对", "ref": "B"}]
}
```

`school` 为 `*` 表示全部校点，跨校点的特定用途用具体校点号。书版和资源可以传
已登记记录的 `id`，也可以传完整对象。

### 审核示例

```json
POST /v1/decisions
Idempotency-Key: review-2026-1207-01

{"citation": "ct_...", "action": "retire", "scope": "resource_version",
 "evidence": ["版权方撤回通知"]}
```

- `scope=use`：只动这一条用途。
- `scope=resource_version`：按资源版本停用所有引用该版本的用途，只能停用。

相同幂等号与相同输入返回原决定；相同幂等号对应不同输入回 409。

## 模块

| 文件 | 职责 |
| --- | --- |
| `app/schema.py` | 输入规范、时间与摘要工具 |
| `app/store.py` | SQLite 表结构与事务（写操作串行化、可重入） |
| `app/domain.py` | 当前公开、停用范围、离线可用性等只读判定 |
| `app/service.py` | 审核、交付计划、合作方对账、查询 |
| `app/http.py` | 标准库 HTTP 服务 |
| `app/seed.py` | 装载 `data/` 合成资料 |

## 边界与取舍

- 本服务不直接推送内容；真正下发/撤回由合作方完成，本服务只负责受理单、
  回执与处置状态的一致性。
- 网关“离线中”时无法主动确认停止；系统只会如实报告“仍可能使用”，并给出
  最晚确认时间，不会把离网的包标记为已收回。
- 停用不可“补签”：被停用的用途不能重新发布，替代必须走新的送审与审核。
- 演练伙伴进程重启会清空回执；此时查询未知操作号返回 404，本服务保留待查，
  不推断成功或失败。
