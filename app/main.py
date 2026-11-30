"""FastAPI 入口。Swagger UI 见 /docs。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from .db import Database
from .schemas import (
    DonationCreate,
    DonationOut,
    IssueVoucherRequest,
    RefundRequest,
    ReleaseOut,
    ReleaseRequest,
    SponsorCreate,
    SponsorOut,
    TrialOut,
    VoucherOut,
)
from .service import ApiError, MatchingService

DB_PATH = os.environ.get("MATCHING_DB_PATH", "data/matching.db")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db = Database(os.environ.get("MATCHING_DB_PATH", DB_PATH))
    app.state.db = db
    app.state.service = MatchingService(db)
    try:
        yield
    finally:
        db.close()


app = FastAPI(
    title="公益配捐单场 API",
    version="1.0.0",
    description=(
        "一笔公益捐款由多家赞助方共同配捐。金额一律以整数分记。\n\n"
        "流程：登记赞助额度/可配项目 -> 登记捐款 -> 试算 -> 凭试算开汇款单 "
        "-> 退捐 / 登记赞助方收回款项并释放额度。"
    ),
    lifespan=lifespan,
)


@app.exception_handler(ApiError)
async def _api_error_handler(request: Request, exc: ApiError):
    return JSONResponse(
        status_code=exc.status_code, content={"detail": exc.detail}
    )


def service(request: Request) -> MatchingService:
    return request.app.state.service


@app.get("/health", tags=["运维"])
def health():
    return {"status": "ok"}


@app.post(
    "/sponsors",
    response_model=SponsorOut,
    status_code=status.HTTP_201_CREATED,
    tags=["赞助方"],
    summary="登记赞助额度与可配项目",
)
def create_sponsor(body: SponsorCreate, request: Request):
    return service(request).create_sponsor(
        body.name, body.quota_cents, body.projects
    )


@app.get(
    "/sponsors",
    response_model=list[SponsorOut],
    tags=["赞助方"],
    summary="列出赞助方及可用额度",
)
def list_sponsors(request: Request):
    return service(request).list_sponsors()


@app.get(
    "/sponsors/{sponsor_id}",
    response_model=SponsorOut,
    tags=["赞助方"],
    summary="查看单个赞助方",
)
def get_sponsor(sponsor_id: int, request: Request):
    return service(request).get_sponsor(sponsor_id)


@app.post(
    "/donations",
    response_model=DonationOut,
    status_code=status.HTTP_201_CREATED,
    tags=["捐款"],
    summary="登记一笔捐款（金额按分）",
)
def create_donation(body: DonationCreate, request: Request):
    return service(request).create_donation(
        body.donor_name, body.project, body.amount_cents
    )


@app.get(
    "/donations",
    response_model=list[DonationOut],
    tags=["捐款"],
    summary="列出捐款",
)
def list_donations(request: Request):
    return service(request).list_donations()


@app.get(
    "/donations/{donation_id}",
    response_model=DonationOut,
    tags=["捐款"],
    summary="查看单笔捐款",
)
def get_donation(donation_id: int, request: Request):
    return service(request).get_donation(donation_id)


@app.post(
    "/donations/{donation_id}/refund",
    response_model=DonationOut,
    tags=["捐款"],
    summary="登记退捐",
)
def refund_donation(
    donation_id: int, request: Request, body: RefundRequest | None = None
):
    reason = body.reason if body else None
    return service(request).refund_donation(donation_id, reason)


@app.post(
    "/trials",
    response_model=TrialOut,
    status_code=status.HTTP_201_CREATED,
    tags=["试算"],
    summary="全场试算",
    description=(
        "只纳入尚未开单且未退捐的捐款。总配捐额最大；总额相同时按捐款入账顺序"
        "逐笔配到最多。逐笔列出各家出资，每笔最多配到原捐款额。"
    ),
)
def create_trial(request: Request):
    return service(request).create_trial()


@app.get(
    "/trials/{trial_id}",
    response_model=TrialOut,
    tags=["试算"],
    summary="查看试算快照",
)
def get_trial(trial_id: str, request: Request):
    return service(request).get_trial(trial_id)


@app.post(
    "/vouchers",
    response_model=VoucherOut,
    status_code=status.HTTP_201_CREATED,
    tags=["汇款单"],
    summary="凭试算为单笔捐款开汇款单",
    description=(
        "锁定单上各家金额，不重算全场。试算失效返回 409。"
        "同笔捐款重复开单返回原单（HTTP 200，响应头 X-Idempotent-Replay: true）。"
    ),
)
def issue_voucher(body: IssueVoucherRequest, request: Request):
    voucher, created = service(request).issue_voucher(
        body.trial_id, body.donation_id
    )
    if created:
        return voucher
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=voucher,
        headers={"X-Idempotent-Replay": "true"},
    )


@app.get(
    "/vouchers",
    response_model=list[VoucherOut],
    tags=["汇款单"],
    summary="列出汇款单",
)
def list_vouchers(request: Request):
    return service(request).list_vouchers()


@app.get(
    "/vouchers/{voucher_id}",
    response_model=VoucherOut,
    tags=["汇款单"],
    summary="查看汇款单（退捐后仍可查）",
)
def get_voucher(voucher_id: int, request: Request):
    return service(request).get_voucher(voucher_id)


@app.post(
    "/vouchers/{voucher_id}/releases",
    response_model=ReleaseOut,
    tags=["额度释放"],
    summary="登记某家已全数收回该单款项",
    description="仅释放该家在本单上的额度；重复登记不重复释放。",
)
def release_sponsor(
    voucher_id: int, body: ReleaseRequest, request: Request
):
    return service(request).release_sponsor_line(voucher_id, body.sponsor_id)
