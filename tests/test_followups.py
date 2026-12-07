"""散场后居民追问：编号、分组、合并、答复、并发入账顺序、重启持久化。"""

import os
import tempfile

import pytest

_tmp = tempfile.mkdtemp(prefix="followup-test-")
os.environ["SUBTITLE_DB_PATH"] = os.path.join(_tmp, "test.db")
os.environ["LONG_POLL_SECONDS"] = "1"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def session(client):
    r = client.post("/sessions", json={
        "title": "追问测试听证会",
        "names": ["张伟", "李娜"],
    })
    assert r.status_code == 200
    return r.json()


def _closed_turn(client, sid, text="发言人发言完毕。"):
    """录入一条并结束本轮，返回结束后的轮次（含 turn_no）。"""
    r = client.post(f"/sessions/{sid}/entries", json={"text": text})
    turn = r.json()["turn"]
    client.post(f"/turns/{turn['id']}/end")
    return turn


def _submit(client, sid, turn_no, text):
    return client.post(
        f"/sessions/{sid}/followups", json={"turn_no": turn_no, "text": text}
    )


# ---------------- 提交与编号 ----------------------------


def test_submit_requires_closed_turn(client, session):
    sid = session["id"]
    # 没有轮次
    assert _submit(client, sid, 1, "问点什么").status_code == 404

    # 开放中的轮次不能提交
    r = client.post(f"/sessions/{sid}/entries", json={"text": "正在说"})
    turn = r.json()["turn"]
    resp = _submit(client, sid, turn["turn_no"], "散场前问")
    assert resp.status_code == 409
    assert "尚未结束" in resp.json()["detail"]

    # 结束之后即可提交
    client.post(f"/turns/{turn['id']}/end")
    resp = _submit(client, sid, turn["turn_no"], "散场后问")
    assert resp.status_code == 200

    # 空白正文被拒
    r = client.post(f"/sessions/{sid}/followups",
                    json={"turn_no": turn["turn_no"], "text": "   "})
    assert r.status_code == 422
    # 场次不存在
    assert _submit(client, 999999, turn["turn_no"], "x").status_code == 404


def test_each_followup_starts_in_its_own_group(client, session):
    sid = session["id"]
    turn = _closed_turn(client, sid)
    r1 = _submit(client, sid, turn["turn_no"], "追问一").json()
    r2 = _submit(client, sid, turn["turn_no"], "追问二").json()
    assert r1["receipt"]["id"] != r2["receipt"]["id"]
    assert r1["current_group_id"] != r2["current_group_id"]
    # 提交时组里只有自己
    assert r1["group_receipt_ids"] == [r1["receipt"]["id"]]
    assert r1["answer_status"] == "open"


def test_query_by_receipt(client, session):
    sid = session["id"]
    turn = _closed_turn(client, sid)
    receipt = _submit(client, sid, turn["turn_no"], "凭编号查询").json()["receipt"]
    q = client.get(f"/followups/{receipt['id']}").json()
    assert q["receipt"]["id"] == receipt["id"]
    assert q["answer_status"] == "open"
    assert q["answer"] is None
    assert q["group_receipt_ids"] == [receipt["id"]]
    assert client.get("/followups/999999").status_code == 404


# ---------------- 合并 ----------------------------


def test_merge_and_group_listing(client, session):
    sid = session["id"]
    turn = _closed_turn(client, sid)
    a = _submit(client, sid, turn["turn_no"], "A").json()
    b = _submit(client, sid, turn["turn_no"], "B").json()
    c = _submit(client, sid, turn["turn_no"], "C").json()
    ga, gb, gc = (x["current_group_id"] for x in (a, b, c))

    r = client.post(
        f"/sessions/{sid}/followup-groups/merge",
        json={"target_group_id": ga, "source_group_ids": [gb, gc]},
    )
    assert r.status_code == 200
    data = r.json()
    merged = data["group"]
    assert merged["id"] == ga
    assert set(merged["receipt_ids"]) == {
        a["receipt"]["id"], b["receipt"]["id"], c["receipt"]["id"]
    }
    assert set(merged["merged_group_ids"]) == {gb, gc}

    # 查组：列出组内的原追问编号
    group = client.get(f"/followup-groups/{ga}").json()
    assert group["receipt_ids"] == merged["receipt_ids"]

    # 查已并入的组：给出根组与完整编号清单
    old = client.get(f"/followup-groups/{gb}").json()
    assert old["status"] == "merged"
    assert old["merged_into"] == ga
    assert old["current_group_id"] == ga
    assert "B" not in old["receipt_ids"]  # 是编号列表，不是文本
    assert len(old["receipt_ids"]) == 3

    # 未答复过滤：只剩根组
    lst = client.get(
        f"/sessions/{sid}/followup-groups", params={"unanswered": True}
    ).json()
    ids = {g["id"] for g in lst["groups"]}
    assert ga in ids and gb not in ids and gc not in ids


def test_merged_group_cannot_be_merged_again(client, session):
    sid = session["id"]
    turn = _closed_turn(client, sid)
    a = _submit(client, sid, turn["turn_no"], "A").json()
    b = _submit(client, sid, turn["turn_no"], "B").json()
    ga, gb = a["current_group_id"], b["current_group_id"]

    client.post(
        f"/sessions/{sid}/followup-groups/merge",
        json={"target_group_id": ga, "source_group_ids": [gb]},
    )
    # gb 已并入 ga，再拿 gb 当来源 -> 409 提示刷新
    r = client.post(
        f"/sessions/{sid}/followup-groups/merge",
        json={"target_group_id": ga, "source_group_ids": [gb]},
    )
    assert r.status_code == 409
    assert "刷新" in r.json()["detail"]


def test_merge_chain_target_can_be_merged_again(client, session):
    """合过的组还能再并：先把 A、B 并到 G，再把 G 整个并入更大的组 H。"""
    sid = session["id"]
    turn = _closed_turn(client, sid)
    a = _submit(client, sid, turn["turn_no"], "A").json()
    b = _submit(client, sid, turn["turn_no"], "B").json()
    c = _submit(client, sid, turn["turn_no"], "C").json()
    ga, gb, gc = (x["current_group_id"] for x in (a, b, c))

    client.post(
        f"/sessions/{sid}/followup-groups/merge",
        json={"target_group_id": ga, "source_group_ids": [gb]},
    )
    # 把已经合过 b 的 ga 并入 gc
    r = client.post(
        f"/sessions/{sid}/followup-groups/merge",
        json={"target_group_id": gc, "source_group_ids": [ga]},
    )
    assert r.status_code == 200
    group = r.json()["group"]
    assert set(group["receipt_ids"]) == {
        a["receipt"]["id"], b["receipt"]["id"], c["receipt"]["id"]
    }
    # 原编号查询都指向当前根组 gc
    for receipt in (a, b, c):
        q = client.get(f"/followups/{receipt['receipt']['id']}").json()
        assert q["current_group_id"] == gc
        assert q["group_receipt_ids"] == group["receipt_ids"]


def test_merge_validation(client, session):
    sid = session["id"]
    turn = _closed_turn(client, sid)
    a = _submit(client, sid, turn["turn_no"], "A").json()
    b = _submit(client, sid, turn["turn_no"], "B").json()
    ga, gb = a["current_group_id"], b["current_group_id"]

    # 目标组同时出现在来源里
    r = client.post(
        f"/sessions/{sid}/followup-groups/merge",
        json={"target_group_id": ga, "source_group_ids": [ga, gb]},
    )
    assert r.status_code == 422
    # 组号不存在
    r = client.post(
        f"/sessions/{sid}/followup-groups/merge",
        json={"target_group_id": ga, "source_group_ids": [999999]},
    )
    assert r.status_code == 404
    # 空来源被 pydantic 挡住
    r = client.post(
        f"/sessions/{sid}/followup-groups/merge",
        json={"target_group_id": ga, "source_group_ids": []},
    )
    assert r.status_code == 422


def test_merge_across_sessions_rejected(client, session):
    """只能合并同场的组。"""
    sid = session["id"]
    turn = _closed_turn(client, sid)
    a = _submit(client, sid, turn["turn_no"], "A").json()
    ga = a["current_group_id"]

    other = client.post("/sessions", json={
        "title": "另一场", "names": ["李娜"],
    }).json()
    other_turn = _closed_turn(client, other["id"])
    b = _submit(client, other["id"], other_turn["turn_no"], "B").json()
    gb = b["current_group_id"]

    r = client.post(
        f"/sessions/{sid}/followup-groups/merge",
        json={"target_group_id": ga, "source_group_ids": [gb]},
    )
    assert r.status_code == 409
    assert "不属于本场次" in r.json()["detail"]
    assert "刷新" in r.json()["detail"]
    # 两组都保持原样
    assert client.get(f"/followup-groups/{ga}").json()["receipt_ids"] == [
        a["receipt"]["id"]
    ]
    assert client.get(f"/followup-groups/{gb}").json()["merged_into"] is None


# ---------------- 答复 ----------------------------


def test_answer_and_all_receipts_see_same_answer(client, session):
    sid = session["id"]
    turn = _closed_turn(client, sid)
    a = _submit(client, sid, turn["turn_no"], "A").json()
    b = _submit(client, sid, turn["turn_no"], "B").json()
    ga, gb = a["current_group_id"], b["current_group_id"]
    client.post(
        f"/sessions/{sid}/followup-groups/merge",
        json={"target_group_id": ga, "source_group_ids": [gb]},
    )
    group = client.get(f"/followup-groups/{ga}").json()
    ids = group["receipt_ids"]

    r = client.post(
        f"/followup-groups/{ga}/answer",
        json={"text": "官方答复正文", "receipt_ids": ids},
    )
    assert r.status_code == 200
    answer = r.json()["answer"]
    assert answer["text"] == "官方答复正文"
    assert answer["receipt_ids"] == ids

    for receipt in (a, b):
        q = client.get(f"/followups/{receipt['receipt']['id']}").json()
        assert q["answer_status"] == "answered"
        assert q["answer"]["id"] == answer["id"]
        assert q["answer"]["text"] == "官方答复正文"
        assert q["current_group_id"] == ga
        assert q["group_receipt_ids"] == ids


def test_answer_rejected_when_group_already_merged(client, session):
    sid = session["id"]
    turn = _closed_turn(client, sid)
    a = _submit(client, sid, turn["turn_no"], "A").json()
    b = _submit(client, sid, turn["turn_no"], "B").json()
    ga, gb = a["current_group_id"], b["current_group_id"]
    client.post(
        f"/sessions/{sid}/followup-groups/merge",
        json={"target_group_id": ga, "source_group_ids": [gb]},
    )
    # 组已并入 ga，向 gb 发答复 -> 409 提示刷新
    r = client.post(
        f"/followup-groups/{gb}/answer",
        json={"text": "答复", "receipt_ids": [b["receipt"]["id"]]},
    )
    assert r.status_code == 409
    assert "刷新" in r.json()["detail"]
    # 原分组与答复保持不变：ga 仍未有答复
    assert client.get(f"/followup-groups/{ga}").json()["answer"] is None


def test_answer_rejected_when_receipt_list_changed(client, session):
    sid = session["id"]
    turn = _closed_turn(client, sid)
    a = _submit(client, sid, turn["turn_no"], "A").json()
    b = _submit(client, sid, turn["turn_no"], "B").json()
    ga, gb = a["current_group_id"], b["current_group_id"]

    # 工作人员写稿时只看到 ga 一个编号
    stale_ids = [a["receipt"]["id"]]
    # 之后发生合并，清单变成 2 个
    client.post(
        f"/sessions/{sid}/followup-groups/merge",
        json={"target_group_id": ga, "source_group_ids": [gb]},
    )
    r = client.post(
        f"/followup-groups/{ga}/answer",
        json={"text": "答复", "receipt_ids": stale_ids},
    )
    assert r.status_code == 409
    assert "清单已变化" in r.json()["detail"]
    assert client.get(f"/followup-groups/{ga}").json()["answer"] is None


def test_answer_rejected_when_already_answered(client, session):
    sid = session["id"]
    turn = _closed_turn(client, sid)
    a = _submit(client, sid, turn["turn_no"], "A").json()
    ga = a["current_group_id"]
    ids = [a["receipt"]["id"]]

    assert client.post(
        f"/followup-groups/{ga}/answer",
        json={"text": "第一版", "receipt_ids": ids},
    ).status_code == 200
    r = client.post(
        f"/followup-groups/{ga}/answer",
        json={"text": "第二版", "receipt_ids": ids},
    )
    assert r.status_code == 409
    assert "已有答复" in r.json()["detail"]
    # 已入账的答复不变
    q = client.get(f"/followups/{ids[0]}").json()
    assert q["answer"]["text"] == "第一版"


def test_answered_group_cannot_be_merged(client, session):
    sid = session["id"]
    turn = _closed_turn(client, sid)
    a = _submit(client, sid, turn["turn_no"], "A").json()
    b = _submit(client, sid, turn["turn_no"], "B").json()
    ga, gb = a["current_group_id"], b["current_group_id"]
    client.post(
        f"/followup-groups/{ga}/answer",
        json={"text": "答复 A", "receipt_ids": [a["receipt"]["id"]]},
    )
    r = client.post(
        f"/sessions/{sid}/followup-groups/merge",
        json={"target_group_id": gb, "source_group_ids": [ga]},
    )
    assert r.status_code == 409
    assert "已有答复" in r.json()["detail"]


# ---------------- 入账顺序 ----------------------------


def test_merge_then_answer_checks_ledger(client, session):
    """合并与答复同时办理：按入账顺序处理，账本按自增 id 排列。"""
    sid = session["id"]
    turn = _closed_turn(client, sid)
    a = _submit(client, sid, turn["turn_no"], "A").json()
    b = _submit(client, sid, turn["turn_no"], "B").json()
    ga, gb = a["current_group_id"], b["current_group_id"]
    client.post(
        f"/sessions/{sid}/followup-groups/merge",
        json={"target_group_id": ga, "source_group_ids": [gb]},
    )
    client.post(
        f"/followup-groups/{ga}/answer",
        json={"text": "答复", "receipt_ids": client.get(
            f"/followup-groups/{ga}").json()["receipt_ids"]},
    )
    ops = client.get(f"/sessions/{sid}/followup-ops").json()["ops"]
    kinds = [o["kind"] for o in ops]
    assert kinds == ["submit", "submit", "merge", "answer"]
    assert [o["id"] for o in ops] == sorted(o["id"] for o in ops)
    assert ops[2]["payload"]["source_group_ids"] == [gb]
    assert ops[2]["id"] < ops[3]["id"]


def test_concurrent_merge_and_answer_stay_consistent(client, session):
    """并发发起合并与答复，任意一方先入账都可，另一方必须退回，数据不半写。"""
    import concurrent.futures

    sid = session["id"]
    turn = _closed_turn(client, sid)
    a = _submit(client, sid, turn["turn_no"], "A").json()
    b = _submit(client, sid, turn["turn_no"], "B").json()
    ga, gb = a["current_group_id"], b["current_group_id"]

    def do_merge():
        return ("merge", client.post(
            f"/sessions/{sid}/followup-groups/merge",
            json={"target_group_id": ga, "source_group_ids": [gb]},
        ))

    def do_answer():
        return ("answer", client.post(
            f"/followup-groups/{gb}/answer",
            json={"text": "答复 B", "receipt_ids": [b["receipt"]["id"]]},
        ))

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda f: f(), [do_merge, do_answer]))

    codes = {name: resp.status_code for name, resp in results}
    # 无论谁先，至少一方成功；若答复先入账，合并应因已有答复退回；
    # 若合并先入账，答复应因已并入退回。不允许两边都成功。
    assert not (codes["merge"] == 200 and codes["answer"] == 200)

    if codes["merge"] == 200:
        # 合并先入账：gb 的答复被退回，gb 所在根组仍未答复
        assert codes["answer"] == 409
        assert client.get(f"/followup-groups/{ga}").json()["answer"] is None
    else:
        # 答复先入账：gb 有答复，合并因 gb 已有答复退回
        assert codes["merge"] == 409
        assert client.get(f"/followup-groups/{gb}").json()["answer"] is not None
        assert client.get(f"/followup-groups/{gb}").json()["merged_into"] is None


# ---------------- 重启持久化 ----------------------------


def test_data_survives_app_restart(client, session, monkeypatch):
    """关闭并重新打开应用：编号、分组、答复仍按原样可查。"""
    sid = session["id"]
    turn = _closed_turn(client, sid)
    a = _submit(client, sid, turn["turn_no"], "重启前 A").json()
    b = _submit(client, sid, turn["turn_no"], "重启前 B").json()
    ga, gb = a["current_group_id"], b["current_group_id"]
    client.post(
        f"/sessions/{sid}/followup-groups/merge",
        json={"target_group_id": ga, "source_group_ids": [gb]},
    )
    ids = client.get(f"/followup-groups/{ga}").json()["receipt_ids"]
    client.post(
        f"/followup-groups/{ga}/answer",
        json={"text": "重启前的答复", "receipt_ids": ids},
    )

    with TestClient(app) as fresh:  # 新的 lifespan：重开连接
        # 对外表现：编号、分组、答复都还在，查询结果与重启前一致
        q = fresh.get(f"/followups/{a['receipt']['id']}").json()
        assert q["answer"]["text"] == "重启前的答复"
        assert q["current_group_id"] == ga
        assert q["group_receipt_ids"] == ids
        q2 = fresh.get(f"/followups/{b['receipt']['id']}").json()
        assert q2["answer"]["text"] == "重启前的答复"
        assert q2["group_receipt_ids"] == ids
        g = fresh.get(f"/followup-groups/{ga}").json()
        assert g["answer"]["text"] == "重启前的答复"
        assert fresh.get(f"/sessions/{sid}/followup-ops").json()["ops"][-1][
            "kind"
        ] == "answer"
