# 社区听证会字幕匿名发布服务

社区听证会直播场景下的字幕发布接口。速记员逐条录入字幕，系统按**会前给定的姓名表**
自动遮住全名，支持姓名被拆在同一轮的多条字幕里、流式发布能判定的字、候播稿修改，
以及观众凭最后收到的序号续取。

另含**散场后的居民追问**：居民凭本场已结束的发言轮次号提交追问，拿到可查答复的
编号；工作人员可合并未答复的组并发布答复；居民凭原编号查询当前组与答复。

## 一、启动

### Docker Compose（交付方式）

```bash
docker compose up --build
# 服务在 http://localhost:8000
# 交互式文档：http://localhost:8000/docs   （可直接在页面上演示全部接口）
# ReDoc：      http://localhost:8000/redoc
```

SQLite 数据文件落在命名卷 `subtitle-data` 的 `/data/subtitles.db`（WAL 模式），
容器重建不丢数据；追问数据与字幕数据在同一库内，重启后编号、分组、答复均可照查。

### 本地直接运行

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
SUBTITLE_DB_PATH=./subtitles.db .venv/bin/uvicorn app.main:app --reload
```

## 二、核心规则

| 规则 | 实现方式 |
| --- | --- |
| 按姓名表遮全名 | 姓名每个字符替换为一个 `█`，遮盖后长度不变，位置与原稿严格对应 |
| 姓名拆在同一轮几条字幕里也要遮全 | 按**整轮拼接文本**匹配，不按单条字幕匹配 |
| 换人后重新匹配 | 一轮发言结束后开新轮，匹配状态归零，轮间互不影响 |
| 先发能判定的字 | 文本末尾"恰好是某个姓名前缀"的部分先行扣留，其余普通字立即发布；完整姓名命中整体遮盖后即可发布 |
| 也可等整条能判定再发 | 录入/改稿时传 `hold=true` 只入库不发布，之后调 `/turns/{id}/release` 手动补发 |
| 发言结束发完余下 | `POST /turns/{id}/end` 冲刷全部候播文字：完整姓名遮盖，残缺前缀原样发出 |
| 改稿危害已发内容则退回 | 三重校验（见下），退回时原稿不动，尝试过程写入 `edit_attempts` 审计表 |
| 观众按序号续取 | `GET /sessions/{id}/stream?after_seq=N`，支持长轮询 |

### 追问规则

| 规则 | 实现方式 |
| --- | --- |
| 凭已结束轮次号提交 | `POST /sessions/{id}/followups` 校验 `turns(session_id, turn_no)` 存在且 `status='closed'`，否则 404/409 |
| 每条追问起初单独成组 | 提交时新建 `followup_groups`，追问的 `group_id` 此后不再改变 |
| 同场未答复的组可合并 | 合并接口校验所有组同属该场、均未并入别组、均无答复 |
| 合过的组还能再并 | 目标组吸收过别的组后仍是未并入的组，可继续作为来源并入更大的组 |
| 查组列出组内原编号 | 从根组向下递归所有并入组，按编号升序返回 `receipt_ids` |
| 发布答复带三要素 | 组号 + 正文 + 写稿时看到的 `receipt_ids`；清单与当前组不一致即退回 |
| 已并入/清单变/已答复则退回刷新 | 均返回 409，detail 含"请刷新后重试"；事务回滚，原分组与答复不变 |
| 合并与发布同时办理按入账顺序 | 追问读写共用一把锁 + `BEGIN IMMEDIATE`；先入账方生效，后到方按新状态退回，`followup_ops` 自增 `id` 即顺序 |
| 查询取自同一份已入账数据 | 居民查询在单个读事务快照内取当前组、编号清单与答复状态 |
| 同组各编号同一答复 / 重启照查 | 答复存在根组上，查询沿并入链取根组答复；全部落盘 SQLite WAL |

### 改稿三重校验

1. **条目已有部分发布（partial）→ 退回**：改动必然触及已发文字。
2. **已发前缀的遮盖结果变化 → 退回**：对重建前后的整轮原文分别渲染
   `full[:covered]`，逐字比对，不一样就退回。
3. **尚待确认的姓名开头反向吞进已发文字 → 退回**：重建后若扣留区起点
   `tent_start < covered`，说明已发文字会落入新的姓名开头，退回。

> 说明：在流式状态机下，能发出去的姓名首字后面必然跟着断档字符（否则当时就会被
> 扣留），而改稿只能动候播区、删不掉已发的断档字符，因此规则 2、3 在真实流程中
> 属于防御性兜底，高频命中的是规则 1。两条兜底分支均有测试覆盖。

## 三、/docs 演示脚本（按顺序调用）

### 3.1 字幕：录入与遮盖

1. `POST /sessions`，body：
   ```json
   {"title": "社区听证会-2026-12-07", "names": ["张伟", "李娜", "王建国"]}
   ```
   记下返回的 `id`（下面记作 `{sid}`）。
2. 录入第一条（姓名被拆开）：`POST /sessions/{sid}/entries`
   ```json
   {"text": "下面请张"}
   ```
   → 返回 `released_text="下面请"`、`pending_text="张"`，末尾"张"作为姓名前缀扣留。
3. 录入第二条补齐姓名：
   ```json
   {"text": "伟发言"}
   ```
   → `released_text="下面请██发言"`，全名整体遮盖，之前扣留的"张"在遮盖块中发出。
4. 暂存一条不发布：`POST /sessions/{sid}/entries`
   ```json
   {"text": "王建国你好", "hold": true}
   ```
   → `new_chunks=[]`、`state="draft"`；再调 `POST /turns/{turnId}/release` 手动补发，
   得到 `███你好`。
5. 改稿：先录一条 partial 的 `"大家好我是张"`，再 `PATCH /entries/{id}`
   改成 `"大家好我是李"` → `accepted=false`，`reason` 说明退回原因，`original_text`
   保留原稿。
6. 结束本轮：`POST /turns/{turnId}/end` → 候播清零，最后一块 `final=true`，
   残缺前缀原样发出（单字"张"不是全名，不遮盖）。
7. 观众续取：`GET /sessions/{sid}/stream?after_seq=0` 取全部；之后把 `after_seq`
   设为上一批最大序号即可增量续取，断线重连不重复、不遗漏。`wait=true` 时长轮询。

### 3.2 追问：提交 → 合并 → 答复 → 查询

承接上面的场次（已结束的轮次号记作 `{turn_no}`，通常是 1）：

1. **居民提交追问**：`POST /sessions/{sid}/followups`
   ```json
   {"turn_no": 1, "text": "改造时间具体是哪一年？"}
   ```
   → 返回 `receipt.id`（可查答复的**编号**，记作 `{rid1}`）与 `current_group_id`
   （记作 `{g1}`）。再提交两条，得到 `{rid2}`/`{g2}`、`{rid3}`/`{g3}`——
   **每条追问起初单独成组**。
2. **查组**：`GET /followup-groups/{g1}` → `receipt_ids` 只含 `{rid1}`，`status="open"`。
   也可 `GET /sessions/{sid}/followup-groups?unanswered=true` 列出所有未答复组。
3. **合并**：`POST /sessions/{sid}/followup-groups/merge`
   ```json
   {"target_group_id": {g1}, "source_group_ids": [{g2}, {g3}]}
   ```
   → `group.receipt_ids` 变成三个编号，`merged_group_ids=[{g2},{g3}]`，`op_id` 为入账序号。
   `GET /followup-groups/{g2}` → `status="merged"`、`merged_into={g1}`、`current_group_id={g1}`。
   **合过的组还能再并**：把 `{g1}` 整个并入新组后，三个原编号的 `current_group_id` 都指向新根组。
4. **发布答复**：`POST /followup-groups/{g1}/answer`
   ```json
   {"text": "答复正文", "receipt_ids": [{rid1}, {rid2}, {rid3}]}
   ```
   - 先用**旧清单**（只含 `{rid1}`）提交一次 → `409`，detail 提示"清单已变化…请刷新"；
   - 用 `GET /followup-groups/{g1}` 返回的最新 `receipt_ids` 再提交 → `200`。
   - 对已并入的 `{g2}` 发答复、对已答复的 `{g1}` 重复发 → 均 `409` 且提示刷新。
5. **居民凭原编号查询**：`GET /followups/{rid1}`、`{rid2}`、`{rid3}` → 同一
   `current_group_id`、同一 `group_receipt_ids`、同一份 `answer`（`answer_status="answered"`）。
6. **入账顺序**：`GET /sessions/{sid}/followup-ops` → 按自增 `id` 列出
   `submit / merge / answer`。合并与答复同时办理时，先入账的一方生效，另一方按
   新状态退回并提示刷新。

## 四、接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/sessions` | 建场次、登记姓名表 |
| GET | `/sessions/{id}` | 场次状态（姓名表、当前轮、最后序号） |
| POST | `/sessions/{id}/turns` | 显式开始新一轮（换人） |
| POST | `/sessions/{id}/entries` | 录入一条字幕（`hold` 控制是否暂存） |
| PATCH | `/entries/{id}` | 改候播稿（危害已发内容则退回） |
| GET | `/turns/{id}/entries` | 本轮原稿与每条状态 |
| POST | `/turns/{id}/release` | 手动补发当前能判定的字 |
| POST | `/turns/{id}/end` | 结束本轮，发完余下字幕 |
| GET | `/sessions/{id}/stream` | 观众按 `after_seq` 续取（长轮询） |
| POST | `/sessions/{id}/followups` | 居民凭已结束轮次号提交追问，返回编号 |
| GET | `/followups/{receipt_id}` | 居民凭原编号查询当前组、编号清单与答复 |
| GET | `/sessions/{id}/followup-groups` | 列出本场追问组（`unanswered=true` 只看可合并组） |
| GET | `/followup-groups/{id}` | 查组，列出组内原追问编号（含并入的下级组） |
| POST | `/sessions/{id}/followup-groups/merge` | 把同场未答复的组并入目标组（可再次合并） |
| POST | `/followup-groups/{id}/answer` | 发布答复（组号 + 正文 + 写稿时的编号清单） |
| GET | `/sessions/{id}/followup-ops` | 按入账顺序查看提交/合并/答复记录 |
| GET | `/healthz` | 健康检查 |

## 五、数据模型（SQLite）

字幕部分：

- `sessions` / `names`：场次与姓名表
- `turns`：一轮发言（`open` / `closed`）
- `entries`：速记原稿，改稿直接更新并在审计表留痕
- `chunks`：已发布字幕块，`(session_id, seq)` 联合主键，序号场内连续
- `edit_attempts`：全部改稿尝试（接受/退回、原稿、拟稿、原因）

追问部分：

- `followup_receipts`：每条追问一行，`id` 就是居民持有的编号，`group_id`
  固定为提交时新建的组
- `followup_groups`：追问组；`merged_into` 指向并入的目标组，形成单向无环链
- `followup_answers`：每个根组至多一份答复，`receipt_ids` 保存写稿时的编号清单快照
- `followup_ops`：提交/合并/答复的入账账本，自增 `id` 即办理顺序

"当前组"由 `merged_into` 链走到根组；"组内编号"由根组向下递归所有并入它的组，
再取这些组里的追问编号。合并/答复的校验与写入都在 `BEGIN IMMEDIATE` 事务里完成，
失败整体回滚；居民查询在同一个读事务快照里取当前组、清单与答复，三者不会错位。

## 六、自测

```bash
.venv/bin/python -m pytest -q
```

覆盖：

- 算法层：前缀扣留 / 跨条姓名 / 包含关系 / 轮末放行
- 字幕接口层：流式遮盖、hold 补发、三种改稿退回、轮次结束与切换、观众序号续取、
  长轮询唤醒
- 追问接口层：开放轮次拒绝提交、每条独立成组、合并与链式再合并、跨场/已并入/
  已答复的合并退回、旧清单/已并入/重复答复的发布退回、三个原编号查到同一份答复、
  入账账本顺序、并发合并与答复仅一方生效、重启后照查

共 **41** 个用例。
