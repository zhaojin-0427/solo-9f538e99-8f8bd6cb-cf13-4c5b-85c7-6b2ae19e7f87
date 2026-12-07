"""请求与响应模型（字段描述会显示在 /docs，便于现场演示）。"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


# ---------------- 请求 ----------------


class SessionCreate(BaseModel):
    title: str = Field(..., description="听证会场次名称", examples=["社区听证会-2026-12-07"])
    names: list[str] = Field(
        ...,
        min_length=1,
        description="会前给定的姓名表：出现这些全名时逐字遮盖",
        examples=[["张伟", "李娜", "王建国"]],
    )


class TurnCreate(BaseModel):
    speaker: Optional[str] = Field(
        None, description="发言人备注（可不填；姓名遮盖以姓名表为准，不依赖此字段）"
    )


class EntryCreate(BaseModel):
    text: str = Field(
        ..., min_length=1, description="速记员录入的一条字幕原稿", examples=["张伟说，大家好"]
    )
    hold: bool = Field(
        False,
        description="True=先只入库不发布；False（默认）=录入后立即把能判定的字发出去",
    )


class EntryEdit(BaseModel):
    text: str = Field(
        ..., min_length=1, description="候播稿新文本", examples=["张伟说，各位居民好"]
    )
    hold: bool = Field(
        False, description="True=改完先不发布；False（默认）=改完后立即补发能判定的字"
    )


# ---------------- 响应 ----------------


class NameOut(BaseModel):
    name: str


class SessionOut(BaseModel):
    id: int
    title: str
    names: list[str]
    created_at: str


class TurnOut(BaseModel):
    id: int
    turn_no: int
    speaker: Optional[str]
    status: Literal["open", "closed"]


class EntryOut(BaseModel):
    id: int
    turn_id: int
    entry_no: int
    text: str
    state: Literal["draft", "partial", "released", "final"] = Field(
        description="draft=全在候播区；partial=已有部分发布；released=整条已发布；final=所在轮已结束"
    )
    updated_at: str


class ChunkOut(BaseModel):
    seq: int
    turn_id: int
    text: str
    final: bool
    created_at: str


class PublishedSummary(BaseModel):
    released_text: str = Field(description="本轮到目前为止已发布文字的拼接（供核对）")
    covered_pos: int = Field(description="已覆盖到整轮原稿拼接文本的位置")
    pending_text: str = Field(description="尚在候播、未发布的原稿文字")
    new_chunks: list[ChunkOut] = Field(default_factory=list)


class EntryResult(BaseModel):
    entry: EntryOut
    turn: TurnOut
    published: PublishedSummary


class EditResult(BaseModel):
    accepted: bool
    reason: Optional[str]
    original_text: str = Field(description="退回时保留的原稿；接受时为改前文字")
    entry: Optional[EntryOut]
    turn: Optional[TurnOut]
    published: Optional[PublishedSummary]
    audit_id: int


class TurnEndResult(BaseModel):
    turn: TurnOut
    published: PublishedSummary


class SessionState(BaseModel):
    session: SessionOut
    open_turn: Optional[TurnOut]
    last_seq: int


# ==================== 散场后的居民追问 ====================


class FollowupSubmit(BaseModel):
    turn_no: int = Field(
        ..., ge=1,
        description="本场已结束的发言轮次号（turn_no，不是 turn_id）",
        examples=[1],
    )
    text: str = Field(
        ..., min_length=1, description="居民追问内容", examples=["第三位发言人提到的改造时间具体是哪一年？"]
    )


class FollowupReceipt(BaseModel):
    id: int = Field(description="居民持有的可查答复编号")
    session_id: int
    turn_id: int
    turn_no: int
    group_id: int = Field(description="提交时所在的组（此后不再改变；当前组看 current_group_id）")
    text: str
    created_at: str


class FollowupAnswer(BaseModel):
    id: int
    group_id: int
    text: str
    receipt_ids: list[int] = Field(description="写稿时看到的组内编号清单快照")
    created_at: str


class FollowupQueryOut(BaseModel):
    receipt: FollowupReceipt
    current_group_id: int = Field(
        description="当前所在组：若原组已并入别组，这里是并到的根组"
    )
    group_receipt_ids: list[int] = Field(description="当前组内的全部原追问编号")
    answer_status: Literal["open", "answered"]
    answer: Optional[FollowupAnswer]


class FollowupSubmitOut(FollowupQueryOut):
    """提交追问的响应：编号 + 当前组视图（与之后查询同一份数据）。"""


class MergeRequest(BaseModel):
    target_group_id: int = Field(..., description="并到这里（目标组）", examples=[1])
    source_group_ids: list[int] = Field(
        ..., min_length=1,
        description="要并入目标组的组号（同场、均未答复、未并入别组）",
        examples=[[2, 3]],
    )


class GroupOut(BaseModel):
    id: int
    session_id: int
    status: Literal["open", "answered", "merged"]
    merged_into: Optional[int] = Field(description="已并入的目标组；未并入为 null")
    current_group_id: int = Field(description="沿并入链得到的根组")
    receipt_ids: list[int] = Field(description="组内全部原追问编号")
    merged_group_ids: list[int] = Field(description="直接并入本组的组号")
    answer: Optional[FollowupAnswer]
    created_at: str


class MergeOut(BaseModel):
    group: GroupOut
    source_group_ids: list[int]
    merged_group_ids: list[int]
    receipt_ids: list[int]
    op_id: int = Field(description="此次合并的入账序号")


class GroupListOut(BaseModel):
    session_id: int
    groups: list[GroupOut]


class AnswerRequest(BaseModel):
    text: str = Field(
        ..., min_length=1, description="答复正文",
        examples=["改造预计下一年启动，安置方案见公告。"],
    )
    receipt_ids: list[int] = Field(
        ...,
        description="写稿时看到的组内编号清单；与当前组不一致会被退回",
        examples=[[1, 2, 3]],
    )


class AnswerOut(BaseModel):
    group_id: int
    receipt_ids: list[int]
    answer: FollowupAnswer
    op_id: int = Field(description="此次发布的入账序号")


class OpOut(BaseModel):
    id: int
    kind: Literal["submit", "merge", "answer"]
    group_id: Optional[int]
    payload: Optional[dict] = None
    created_at: str


class OpListOut(BaseModel):
    session_id: int
    ops: list[OpOut]
