"""人工审核接口（Phase D D2）。

- POST /api/projects/{project_id}/assets/{asset_id}/review
- POST /api/projects/{project_id}/reviews/batch
- GET  /api/projects/{project_id}/reviews/queue?stage=assets|keyframes

所有写操作都经 app/services/asset_review.py，接口层只负责提交事务。
"""
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.services import asset_review

router = APIRouter(prefix="/api/projects", tags=["reviews"])


class ReviewAction(BaseModel):
    """单条审核的请求体：asset_id 来自路径，不在 body 中重复。"""

    action: str
    comment: str | None = Field(default=None, max_length=2000)
    expected_version: int | None = None


class ReviewItem(ReviewAction):
    asset_id: str


class BatchReviewRequest(BaseModel):
    items: list[ReviewItem] = Field(min_length=1)


def _out(asset) -> dict:
    return {
        "asset_id": asset.id,
        "project_id": asset.project_id,
        "asset_type": asset.asset_type,
        "version": asset.version,
        "validity": asset.validity,
        "review_status": asset.review_status,
        "reviewed_at": asset.reviewed_at.isoformat() if asset.reviewed_at else None,
        "reviewer": asset.reviewer,
        "review_comment": asset.review_comment,
        "review_round": asset.review_round,
    }


@router.post("/{project_id}/assets/{asset_id}/review")
def review_project_asset(
    project_id: str,
    asset_id: str,
    payload: ReviewAction,
    db: Session = Depends(get_db),
) -> dict:
    asset = asset_review.review_asset(
        db,
        project_id=project_id,
        asset_id=asset_id,
        action=payload.action,
        comment=payload.comment,
        expected_version=payload.expected_version,
    )
    db.commit()
    return _out(asset)


@router.post("/{project_id}/reviews/batch")
def review_project_assets_batch(
    project_id: str,
    payload: BatchReviewRequest,
    db: Session = Depends(get_db),
) -> dict:
    assets = asset_review.review_assets(
        db,
        project_id=project_id,
        items=[item.model_dump() for item in payload.items],
    )
    db.commit()
    return {"items": [_out(a) for a in assets]}


@router.get("/{project_id}/reviews/queue")
def get_project_review_queue(
    project_id: str,
    stage: str = "assets",
    db: Session = Depends(get_db),
) -> dict:
    return asset_review.list_review_queue(db, project_id, stage)
