"""听证会散场后的居民追问：编号、分组、合并、答复。

数据模型（见 ``db.py``）
------------------------
- ``followup_receipts``：居民提交追问时拿到的一个全局唯一编号（``id``），
  每条追问**永远**只挂在提交时新建的组（``group_id`` 不再改动）。
- ``followup_groups.merged_into``：组被并入哪一组。组可以一级一级并过去，
  因此"当前组"由 ``merged_into`` 链走到根组得出；"组内全部编号"则由根组
  向下递归所有并入它的组得出。
- ``followup_answers``：每个根组至多一份答复，并保存写稿时看到的编号清单快照。
- ``followup_ops``：提交 / 合并 / 答复的入账账本，自增 ``id`` 即办理顺序。

并发与一致性
------------
- 所有追问读写共用一把模块级 ``asyncio.Lock``，并各自开显式事务：
  写操作用 ``BEGIN IMMEDIATE``，读操作（居民/工作人员查询）用 ``BEGIN``
  后在同一快照里取"当前组 + 编号清单 + 答复状态"。
- 合并与发答复同时到达时，谁先拿到锁并提交，谁就先写入 ``followup_ops``；
  后到的操作会看到前一笔已入账的状态，按版本/清单校验退回并提示刷新。
- 任何校验失败都发生在写库之前或由事务回滚覆盖，原分组与已有答复保持不变。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import aiosqlite

from .db import fetch_all, fetch_one
from .service import ServiceError

# 追问数据的全部读写串行化，保证单连接上的事务互不穿插，
# 也保证"合并 / 答复同时办理"有确定的入账顺序。
_followup_lock = asyncio.Lock()

REFRESH_HINT = "请刷新后重试"


# ---------------- 事务辅助 ----------------


async def _rollback_quietly(conn: aiosqlite.Connection) -> None:
    try:
        await conn.rollback()
    except BaseException:  # pragma: no cover - 防御性
        pass


async def _begin_write(conn: aiosqlite.Connection) -> None:
    """开启写事务；若连接因上一次请求被取消而残留事务，先回滚掉。"""
    if conn.in_transaction:
        await conn.rollback()
    await conn.execute("BEGIN IMMEDIATE")


async def _begin_read(conn: aiosqlite.Connection) -> None:
    """开启读事务；同上，先清理残留事务，保证本次读到的是已提交流水。"""
    if conn.in_transaction:
        await conn.rollback()
    await conn.execute("BEGIN")


# ---------------- 数据读取（必须在调用方已开启的同一事务内） ----------------


async def _session_exists(conn: aiosqlite.Connection, session_id: int) -> bool:
    row = await fetch_one(conn, "SELECT id FROM sessions WHERE id = ?", (session_id,))
    return row is not None


async def _group_row(
    conn: aiosqlite.Connection, group_id: int
) -> aiosqlite.Row | None:
    return await fetch_one(conn, "SELECT * FROM followup_groups WHERE id = ?", (group_id,))


async def _root_id(conn: aiosqlite.Connection, group_id: int) -> int:
    """沿 ``merged_into`` 链走到根组（未并入别组的组）。"""
    row = await fetch_one(
        conn,
        """
        WITH RECURSIVE up(id, merged_into) AS (
            SELECT id, merged_into FROM followup_groups WHERE id = ?
            UNION ALL
            SELECT g.id, g.merged_into
              FROM followup_groups g JOIN up u ON g.id = u.merged_into
        )
        SELECT id FROM up WHERE merged_into IS NULL
        """,
        (group_id,),
    )
    if row is None:  # pragma: no cover - 外键 + 无环保证
        raise ServiceError(404, "追问组不存在")
    return int(row["id"])


async def _receipt_ids_in_group(
    conn: aiosqlite.Connection, group_id: int
) -> list[int]:
    """组内全部原追问编号：本组 + 所有并入本组的下级组，按编号升序。"""
    rows = await fetch_all(
        conn,
        """
        WITH RECURSIVE down(id) AS (
            SELECT ?
            UNION ALL
            SELECT g.id FROM followup_groups g JOIN down d ON g.merged_into = d.id
        )
        SELECT r.id FROM followup_receipts r
          JOIN down d ON r.group_id = d.id
        ORDER BY r.id
        """,
        (group_id,),
    )
    return [int(r["id"]) for r in rows]


async def _answer_row(
    conn: aiosqlite.Connection, group_id: int
) -> aiosqlite.Row | None:
    return await fetch_one(
        conn, "SELECT * FROM followup_answers WHERE group_id = ?", (group_id,)
    )


def _answer_dict(row: aiosqlite.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": row["id"],
        "group_id": row["group_id"],
        "text": row["text"],
        "receipt_ids": json.loads(row["receipt_ids"]),
        "created_at": row["created_at"],
    }


async def _child_group_ids(
    conn: aiosqlite.Connection, group_id: int
) -> list[int]:
    rows = await fetch_all(
        conn,
        "SELECT id FROM followup_groups WHERE merged_into = ? ORDER BY id",
        (group_id,),
    )
    return [int(r["id"]) for r in rows]


async def _group_payload(conn: aiosqlite.Connection, group_id: int) -> dict[str, Any]:
    """组装单个组的完整视图（调用方必须处于读事务内）。"""
    row = await _group_row(conn, group_id)
    if row is None:
        raise ServiceError(404, "追问组不存在")
    root = await _root_id(conn, group_id)
    answer = await _answer_row(conn, root)
    if row["merged_into"] is not None:
        status = "merged"
    elif answer is not None:
        status = "answered"
    else:
        status = "open"
    return {
        "id": int(row["id"]),
        "session_id": int(row["session_id"]),
        "status": status,
        "merged_into": int(row["merged_into"]) if row["merged_into"] is not None else None,
        "current_group_id": root,
        # 查已并入的组时，编号清单同样给出它当前所属（根）组的全部编号，
        # 便于工作人员在原组页面上直接看到并到了哪里、现在包含哪些追问。
        "receipt_ids": await _receipt_ids_in_group(conn, root),
        "merged_group_ids": await _child_group_ids(conn, group_id),
        "answer": _answer_dict(answer),
        "created_at": row["created_at"],
    }


# ---------------- 提交追问 ----------------


async def submit_followup(
    conn: aiosqlite.Connection,
    session_id: int,
    turn_no: int,
    text: str,
) -> dict[str, Any]:
    """居民凭本场已结束轮次号提交追问，返回可查询的编号。"""
    text = (text or "").strip()
    if not text:
        raise ServiceError(422, "追问内容不能为空")

    async with _followup_lock:
        await _begin_write(conn)
        try:
            if not await _session_exists(conn, session_id):
                raise ServiceError(404, "场次不存在")
            turn = await fetch_one(
                conn,
                "SELECT id, status FROM turns WHERE session_id = ? AND turn_no = ?",
                (session_id, turn_no),
            )
            if turn is None:
                raise ServiceError(404, "本场没有该轮次")
            if turn["status"] != "closed":
                raise ServiceError(409, "该轮次尚未结束，暂不能提交追问")

            group_cur = await conn.execute(
                "INSERT INTO followup_groups(session_id) VALUES (?)", (session_id,)
            )
            group_id = group_cur.lastrowid
            receipt_cur = await conn.execute(
                "INSERT INTO followup_receipts"
                "(session_id, turn_id, turn_no, group_id, text) "
                "VALUES (?, ?, ?, ?, ?)",
                (session_id, turn["id"], turn_no, group_id, text),
            )
            receipt_id = receipt_cur.lastrowid
            await conn.execute(
                "INSERT INTO followup_ops(session_id, kind, group_id, payload) "
                "VALUES (?, 'submit', ?, ?)",
                (session_id, group_id,
                 json.dumps({"receipt_id": receipt_id, "text": text
                             }, ensure_ascii=False)),
            )
            await conn.commit()
        except BaseException:  # 业务错误/取消都要回滚，不留残事务
            await _rollback_quietly(conn)
            raise

    return await query_receipt(conn, receipt_id)


# ---------------- 居民查询（同一份已入账数据） ----------------


async def query_receipt(
    conn: aiosqlite.Connection, receipt_id: int
) -> dict[str, Any]:
    """凭原编号查询：当前组、组内编号清单、答复状态都取自同一读事务快照。"""
    async with _followup_lock:
        await _begin_read(conn)
        try:
            receipt = await fetch_one(
                conn, "SELECT * FROM followup_receipts WHERE id = ?", (receipt_id,)
            )
            if receipt is None:
                raise ServiceError(404, "追问编号不存在")
            root = await _root_id(conn, int(receipt["group_id"]))
            receipt_ids = await _receipt_ids_in_group(conn, root)
            answer = _answer_dict(await _answer_row(conn, root))
            result = {
                "receipt": {
                    "id": int(receipt["id"]),
                    "session_id": int(receipt["session_id"]),
                    "turn_id": int(receipt["turn_id"]),
                    "turn_no": int(receipt["turn_no"]),
                    "group_id": int(receipt["group_id"]),
                    "text": receipt["text"],
                    "created_at": receipt["created_at"],
                },
                "current_group_id": root,
                "group_receipt_ids": receipt_ids,
                "answer_status": "answered" if answer else "open",
                "answer": answer,
            }
            await conn.commit()
            return result
        except BaseException:  # 业务错误/取消都要回滚，不留残事务
            await _rollback_quietly(conn)
            raise


async def get_group(conn: aiosqlite.Connection, group_id: int) -> dict[str, Any]:
    """工作人员查组：列出组内的原追问编号（含并入的下级组）。"""
    async with _followup_lock:
        await _begin_read(conn)
        try:
            result = await _group_payload(conn, group_id)
            await conn.commit()
            return result
        except BaseException:  # 业务错误/取消都要回滚，不留残事务
            await _rollback_quietly(conn)
            raise


async def list_groups(
    conn: aiosqlite.Connection, session_id: int, unanswered: bool = False
) -> dict[str, Any]:
    """列出本场追问组，便于工作人员挑出未答复的组做合并。"""
    async with _followup_lock:
        await _begin_read(conn)
        try:
            if not await _session_exists(conn, session_id):
                raise ServiceError(404, "场次不存在")
            rows = await fetch_all(
                conn,
                "SELECT id FROM followup_groups WHERE session_id = ? ORDER BY id",
                (session_id,),
            )
            groups = [await _group_payload(conn, int(r["id"])) for r in rows]
            if unanswered:
                groups = [g for g in groups if g["status"] == "open"]
            await conn.commit()
            return {"session_id": session_id, "groups": groups}
        except BaseException:  # 业务错误/取消都要回滚，不留残事务
            await _rollback_quietly(conn)
            raise


# ---------------- 合并 ----------------


async def merge_groups(
    conn: aiosqlite.Connection,
    session_id: int,
    target_group_id: int,
    source_group_ids: list[int],
) -> dict[str, Any]:
    """把同场未答复的若干组并入 ``target_group_id``。

    已并入别组的组（``merged_into`` 非空）不能再次作为来源，否则返回 409
    提示刷新；已有答复的组同样不能参与合并。目标组自身若已并入别组或已有
    答复，也一并退回。目标组此前吸收过别的组时仍可继续被合并（"合过的组
    也能再并"）。
    """
    sources = sorted({int(g) for g in source_group_ids})
    target = int(target_group_id)
    if target in sources:
        raise ServiceError(422, "目标组不能同时出现在来源组列表中")
    if not sources:
        raise ServiceError(422, "至少要把一个组并入目标组")

    async with _followup_lock:
        await _begin_write(conn)
        try:
            if not await _session_exists(conn, session_id):
                raise ServiceError(404, "场次不存在")

            all_ids = [target, *sources]
            rows = await fetch_all(
                conn,
                "SELECT * FROM followup_groups WHERE id IN (%s)"
                % ",".join("?" * len(all_ids)),
                tuple(all_ids),
            )
            found = {int(r["id"]): r for r in rows}
            missing = [g for g in all_ids if g not in found]
            if missing:
                raise ServiceError(404, f"追问组不存在：{missing}")

            for gid in all_ids:
                row = found[gid]
                if int(row["session_id"]) != session_id:
                    raise ServiceError(409, f"追问组 {gid} 不属于本场次，{REFRESH_HINT}")
                if row["merged_into"] is not None:
                    raise ServiceError(
                        409, f"追问组 {gid} 已并入组 {row['merged_into']}，{REFRESH_HINT}"
                    )
                if await _answer_row(conn, gid) is not None:
                    raise ServiceError(
                        409, f"追问组 {gid} 已有答复，不能再合并，{REFRESH_HINT}"
                    )

            for gid in sources:
                await conn.execute(
                    "UPDATE followup_groups SET merged_into = ? WHERE id = ?",
                    (target, gid),
                )
            op_cur = await conn.execute(
                "INSERT INTO followup_ops(session_id, kind, group_id, payload) "
                "VALUES (?, 'merge', ?, ?)",
                (session_id, target,
                 json.dumps({"target_group_id": target,
                             "source_group_ids": sources}, ensure_ascii=False)),
            )
            op_id = op_cur.lastrowid
            group = await _group_payload(conn, target)
            await conn.commit()
            return {
                "group": group,
                "source_group_ids": sources,
                "merged_group_ids": group["merged_group_ids"],
                "receipt_ids": group["receipt_ids"],
                "op_id": op_id,
            }
        except BaseException:  # 业务错误/取消都要回滚，不留残事务
            await _rollback_quietly(conn)
            raise


# ---------------- 发布答复 ----------------


async def publish_answer(
    conn: aiosqlite.Connection,
    group_id: int,
    text: str,
    receipt_ids: list[int],
) -> dict[str, Any]:
    """发布答复：组号 + 正文 + 写稿时看到的编号清单。

    以下情况一律退回且不改动任何数据：
    组已并入别组、清单与当前组不一致、组已有答复。
    """
    text = (text or "").strip()
    if not text:
        raise ServiceError(422, "答复正文不能为空")
    supplied = [int(r) for r in receipt_ids]
    if len(set(supplied)) != len(supplied):
        raise ServiceError(409, f"编号清单有重复项，{REFRESH_HINT}")

    async with _followup_lock:
        await _begin_write(conn)
        try:
            row = await _group_row(conn, group_id)
            if row is None:
                raise ServiceError(404, "追问组不存在")
            if row["merged_into"] is not None:
                raise ServiceError(
                    409,
                    f"该组已并入组 {row['merged_into']}，请到当前组发布答复，{REFRESH_HINT}",
                )
            if await _answer_row(conn, group_id) is not None:
                raise ServiceError(409, f"该组已有答复，{REFRESH_HINT}")

            current_ids = await _receipt_ids_in_group(conn, group_id)
            if sorted(supplied) != current_ids:
                raise ServiceError(
                    409,
                    "组内编号清单已变化（可能刚发生合并），请刷新后按新清单重新发布",
                )

            snapshot = json.dumps(current_ids)
            cur = await conn.execute(
                "INSERT INTO followup_answers(group_id, text, receipt_ids) "
                "VALUES (?, ?, ?)",
                (group_id, text, snapshot),
            )
            answer_id = cur.lastrowid
            op_cur = await conn.execute(
                "INSERT INTO followup_ops(session_id, kind, group_id, payload) "
                "VALUES (?, 'answer', ?, ?)",
                (int(row["session_id"]), group_id,
                 json.dumps({"answer_id": answer_id, "text": text,
                             "receipt_ids": current_ids}, ensure_ascii=False)),
            )
            op_id = op_cur.lastrowid
            answer_row = await _answer_row(conn, group_id)
            await conn.commit()
            return {
                "group_id": group_id,
                "receipt_ids": current_ids,
                "answer": _answer_dict(answer_row),
                "op_id": op_id,
            }
        except BaseException:  # 业务错误/取消都要回滚，不留残事务
            await _rollback_quietly(conn)
            raise


# ---------------- 入账账本 ----------------


async def list_ops(conn: aiosqlite.Connection, session_id: int) -> dict[str, Any]:
    async with _followup_lock:
        await _begin_read(conn)
        try:
            if not await _session_exists(conn, session_id):
                raise ServiceError(404, "场次不存在")
            rows = await fetch_all(
                conn,
                "SELECT * FROM followup_ops WHERE session_id = ? ORDER BY id",
                (session_id,),
            )
            ops = [
                {
                    "id": int(r["id"]),
                    "kind": r["kind"],
                    "group_id": int(r["group_id"]) if r["group_id"] is not None else None,
                    "payload": json.loads(r["payload"]) if r["payload"] else None,
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
            await conn.commit()
            return {"session_id": session_id, "ops": ops}
        except BaseException:  # 业务错误/取消都要回滚，不留残事务
            await _rollback_quietly(conn)
            raise
