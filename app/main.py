from __future__ import annotations

from typing import Any, ClassVar, Literal

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import db, service
from .service import ApiError


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    lifespan=lifespan,
    title="有声胶片返扫单服务",
    version="1.0.0",
    description=(
        "给一卷有声胶片补扫，按班次余量生成返扫单并跟踪可交片的镜头。\n\n"
        "**演示路径**：`POST /api/shifts` 开班 → `POST /api/orders` 建单 → "
        "`POST /api/orders/{order_id}/plan` 看计划 → "
        "`POST /api/orders/{order_id}/claims` 领一趟 → "
        "`POST /api/scans/{scan_id}/report` 回报，再领下一趟。\n\n"
        "记账规则：领单即扣全段格数与一次装片，失败不退还；上一趟回报后才能领下一趟；"
        "同一回报重传只入账一次，同趟改报退回。"
    ),
    openapi_tags=[
        {"name": "班次", "description": "开班时填装片次数和扫描格数的上限"},
        {"name": "返扫单", "description": "录入胶片、镜头格号范围、已读格与固定声画偏移"},
        {"name": "领单", "description": "按实际读成与余量重排，列扫幅与两项用量"},
        {"name": "回报", "description": "分别填两路读成的格，同一回报幂等"},
        {
            "name": "校样单",
            "description": (
                "开调光前后同号画格对照单：填返扫单、校样单号与前后两组趟号"
                "（各 1~8 趟、两组不重叠）；每镜头、每趟至多取一对，入样镜头数最多。"
                "同单号同两组重领返回冻结原表；同号改组退回；凑不成对说明原因且单号可再用；"
                "有趟未回报可按已报结果先开单或只列待报趟。"
            ),
        },
    ],
)


@app.exception_handler(ApiError)
async def _api_error_handler(_: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"error": exc.payload()})


# ---------------------------------------------------------------------------
# request models
# ---------------------------------------------------------------------------


class ShiftIn(BaseModel):
    label: str | None = Field(None, description="班次标签，例如 2026-12-04 早班")
    max_loads: int = Field(..., ge=0, description="本班次最多装片次数")
    max_frames: int = Field(..., ge=0, description="本班次最多扫描格数（按画格计）")


class ShotIn(BaseModel):
    code: str = Field(..., description="镜头编号")
    pic_start: int = Field(..., ge=0, description="画格起始号")
    pic_end: int = Field(..., ge=0, description="画格结束号（含）")
    pre_read_pic: list[int] = Field(default_factory=list, description="已读成的画格号")
    pre_read_sound: list[int] = Field(default_factory=list, description="已读成的声带格号")


class OrderIn(BaseModel):
    reel_code: str = Field(..., min_length=1, description="胶片编号")
    offset: int = Field(..., description="声带相对画面的固定偏移：声带格号 = 画格号 + offset")
    shots: list[ShotIn] = Field(..., min_length=1, description="镜头清单")


class ClaimIn(BaseModel):
    note: str | None = Field(None, description="装片备注")


class ReportIn(BaseModel):
    pic_read: list[int] = Field(default_factory=list, description="本趟画格读成的格号")
    sound_read: list[int] = Field(default_factory=list, description="本趟声带读成的格号")
    failed: bool = Field(False, description="本趟是否判为失败；失败照扣且不退还")
    note: str | None = Field(None, description="回报备注")


class ProofSheetIn(BaseModel):
    """开校样单请求。

    趟号默认按返扫单内的 ``seq``（第 N 趟）解析，也接受全局 scan ``id``
    （seq 命中时优先 seq）。字段名同时兼容几组常见别名（在
    ``_normalize_aliases`` 中归一到规范字段）。
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    sheet_no: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="校样单号（工位用单号；同号同组重领给原表，同号改组 409，凑不成对不占号）",
    )
    before_passes: list[int] = Field(
        ...,
        min_length=1,
        max_length=8,
        description="调光前一组趟号，1~8 个正整数，组内不重复",
    )
    after_passes: list[int] = Field(
        ...,
        min_length=1,
        max_length=8,
        description="调光后一组趟号，1~8 个正整数，组内不重复且与前组不重叠",
    )
    pending_mode: Literal["open", "wait"] = Field(
        "open",
        description=(
            "有趟未回报时的处理：open=按已报结果先开单（默认，回包仍列 pending_passes）；"
            "wait=不开单，只返回待报趟清单请修复师稍后再领"
        ),
    )
    order_id: int | None = Field(
        None,
        description="仅顶层入口 POST /api/proof-sheets 需要；订单路径入口由 path 提供",
    )

    _ALIASES: ClassVar[dict[str, tuple[str, ...]]] = {
        "sheet_no": ("proof_sheet_no", "proof_no", "sheet_code", "proof_sheet"),
        "before_passes": (
            "before_pass_seqs",
            "before_pass_ids",
            "before_group",
            "before",
        ),
        "after_passes": (
            "after_pass_seqs",
            "after_pass_ids",
            "after_group",
            "after",
        ),
        "pending_mode": ("mode", "on_pending"),
        "order_id": ("order",),
    }

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        for canonical, alias_names in cls._ALIASES.items():
            current = normalized.get(canonical)
            if current is not None and current != []:
                continue
            for name in alias_names:
                if name in normalized and normalized[name] is not None and normalized[name] != []:
                    normalized[canonical] = normalized[name]
                    break
        return normalized

    @field_validator("sheet_no")
    @classmethod
    def _strip_sheet_no(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("校样单号不能为空")
        return value

    @field_validator("before_passes", "after_passes")
    @classmethod
    def _validate_pass_refs(cls, value: list[int]) -> list[int]:
        if any(ref < 1 for ref in value):
            raise ValueError("趟号必须是正整数")
        if len(set(value)) != len(value):
            raise ValueError("同一组内趟号不能重复")
        return value


# ---------------------------------------------------------------------------
# endpoints
# ---------------------------------------------------------------------------


@app.post("/api/shifts", tags=["班次"], status_code=201, summary="开班")
def create_shift(body: ShiftIn) -> dict[str, Any]:
    return service.create_shift(body.label, body.max_loads, body.max_frames)


@app.get("/api/shifts/{shift_id}", tags=["班次"], summary="查班次余额")
def get_shift(shift_id: int) -> dict[str, Any]:
    return service.get_shift(shift_id)


@app.post("/api/orders", tags=["返扫单"], status_code=201, summary="录入胶片与镜头")
def create_order(body: OrderIn, shift_id: int) -> dict[str, Any]:
    """`shift_id` 走 query 参数；已读格按镜头范围校验，声带格由偏移推出。"""
    return service.create_order(
        shift_id,
        body.reel_code,
        body.offset,
        [s.model_dump() for s in body.shots],
    )


@app.get("/api/orders/{order_id}", tags=["返扫单"], summary="查返扫单、可交片镜头与缺格")
def get_order(order_id: int) -> dict[str, Any]:
    return service.get_order(order_id)


@app.get("/api/orders/{order_id}/plan", tags=["领单"], summary="重排并列出各趟扫幅与两项用量")
def get_plan(order_id: int) -> dict[str, Any]:
    return service.get_plan(order_id)


@app.post("/api/orders/{order_id}/claims", tags=["领单"], status_code=201, summary="领一趟")
def claim(order_id: int, body: ClaimIn | None = None) -> dict[str, Any]:
    """按计划取最早一趟；立即扣全段格数与一次装片。上一趟未回报则 409。"""
    return service.claim(order_id, body.note if body else None)


@app.get("/api/scans/{scan_id}", tags=["回报"], summary="查一趟")
def get_scan(scan_id: int) -> dict[str, Any]:
    return service.get_scan(scan_id)


@app.post("/api/scans/{scan_id}/report", tags=["回报"], summary="回报两路读成的格")
def report(scan_id: int, body: ReportIn) -> dict[str, Any]:
    """同一回报重传返回原回执且不重复入账；改报返回 409。"""
    return service.report_scan(
        scan_id, body.pic_read, body.sound_read, body.failed, body.note
    )


# ---------------------------------------------------------------------------
# 校样单（调光前后同格对照）
# ---------------------------------------------------------------------------


def _open_proof(order_id: int, body: ProofSheetIn, response: Response) -> dict[str, Any]:
    result = service.open_proof_sheet(
        order_id,
        body.sheet_no,
        body.before_passes,
        body.after_passes,
        body.pending_mode,
    )
    response.status_code = int(result.pop("_http_status", 200))
    return result


@app.post(
    "/api/orders/{order_id}/proof-sheets",
    tags=["校样单"],
    summary="开校样单（同号同组重领返回冻结原表）",
    status_code=200,
)
def create_order_proof_sheet(
    order_id: int, body: ProofSheetIn, response: Response
) -> dict[str, Any]:
    """填校样单号与前后两组趟号开对照单。

    - 只配两组都实报读成的同号画格；每镜头、每趟最多一对，入样镜头数最多
      （两组各 1~8 趟，精确最大配对）。
    - 新单成样返回 **201**；同单号同两组重领返回原表（**200**，`recollect=true`）；
      同号改组返回 **409**；参数/趟号问题返回 **422**。
    - 有趟未回报：`pending_mode="open"`（默认）按已报结果先开单并在
      `pending_passes` 列出待报趟；`pending_mode="wait"` 只回待报清单、不开单。
    - 凑不出一对返回 **200** 且 `status="no_pairs"`、给出原因，不占用单号。
    """
    return _open_proof(order_id, body, response)


@app.post(
    "/api/proof-sheets",
    tags=["校样单"],
    summary="开校样单（顶层入口，body 内带 order_id）",
    status_code=200,
)
def create_proof_sheet_top(body: ProofSheetIn, response: Response) -> dict[str, Any]:
    """与 `POST /api/orders/{order_id}/proof-sheets` 等价，返扫单 id 放在 body。"""
    if body.order_id is None:
        raise ApiError(
            422,
            "ORDER_ID_REQUIRED",
            "顶层入口需要在请求体中提供 order_id（返扫单 id），或改用 /api/orders/{order_id}/proof-sheets",
        )
    return _open_proof(body.order_id, body, response)


@app.get(
    "/api/proof-sheets/{sheet_no}",
    tags=["校样单"],
    summary="按校样单号取冻结原表",
)
def get_proof_sheet(sheet_no: str) -> dict[str, Any]:
    """重启后或工位取片时按单号取回原表；不成单的单号返回 404。"""
    return service.get_proof_sheet(sheet_no)


@app.get(
    "/api/orders/{order_id}/proof-sheets/{sheet_no}",
    tags=["校样单"],
    summary="按返扫单与校样单号取冻结原表",
)
def get_order_proof_sheet(order_id: int, sheet_no: str) -> dict[str, Any]:
    return service.get_order_proof_sheet(order_id, sheet_no)


@app.get(
    "/api/orders/{order_id}/proof-sheets",
    tags=["校样单"],
    summary="列返扫单下已开的校样单",
)
def list_order_proof_sheets(order_id: int) -> dict[str, Any]:
    return service.list_proof_sheets(order_id)
