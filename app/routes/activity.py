from typing import List, Literal, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import ActivityLog, ProcessInventory
from ..auth.dependencies import get_current_device
from ..auth.models import Device
from ..utils.rate_limit import rate_limiter
from ..utils.time import now_local_iso
from ..utils.classification import normalize_unknown, guard_productivity_result
from ..vision import classify_subject
from logger import setup_logger

router = APIRouter()
logger = setup_logger('activity_route')


class ActivityCheckRequest(BaseModel):
    """统一活动状态模型：study / entertainment / idle / unknown。
    不在枚举内的输入由 Pydantic 直接返回 422（不再伪装成 200 + error）。"""
    activity: Literal['study', 'entertainment', 'idle', 'unknown']
    confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    decision_source: Optional[str] = None  # process/title/text_llm/ocr/vlm/none
    reason: Optional[str] = None           # 原因码
    process: Optional[str] = None          # 前台进程名（unknown 诊断用）
    title: Optional[str] = None            # 窗口标题（unknown 诊断用）
    subject: Optional[str] = Field(default=None, max_length=32)  # 学科细分（仅 study）
    observed_processes: List[str] = Field(default_factory=list, max_length=1000)


class ActivityCheckResponse(BaseModel):
    message: str
    status: str


_ACTIVITY_RESULT = {
    'study': ("继续保持学习状态！", "good"),
    'entertainment': ("你正在娱乐，请切换到学习！", "warning"),
    'idle': ("当前空闲，无活动", "neutral"),
    'unknown': ("无法判定当前活动，已记录", "unknown"),
}


@router.post("/check_activity", response_model=ActivityCheckResponse,
             dependencies=[Depends(rate_limiter(limit=60, window_seconds=60))])
def check_activity(
    request: ActivityCheckRequest,
    db: Session = Depends(get_db),
    device: Device = Depends(get_current_device)
):
    activity, guarded_source, guarded_reason = guard_productivity_result(
        request.activity, request.process)
    activity, normalized_source, normalized_reason = normalize_unknown(
        activity, request.process, request.title)
    normalized_source = normalized_source or guarded_source
    normalized_reason = normalized_reason or guarded_reason
    confidence = request.confidence
    if normalized_source and (confidence is None or confidence < 0.85):
        confidence = 0.85
    message, status = _ACTIVITY_RESULT[activity]

    if normalized_source:
        original_source = request.decision_source
        decision_source = (
            normalized_source
            if not original_source or original_source == 'none'
            else f"{original_source}+{normalized_source}"
        )
    else:
        decision_source = request.decision_source
    reason = normalized_reason or request.reason

    # 学科细分：客户端带了就用客户端的；没带且判为学习时，服务端用标题兜底推一次
    subject = request.subject
    if activity == 'study' and not subject:
        subject, _ = classify_subject(request.title or '')
    elif activity != 'study':
        subject = None

    logger.info(f"收到活动检查请求: activity={activity}, device={device.device_name}, "
                f"conf={confidence}, source={decision_source}, reason={reason}, "
                f"process={request.process!r}, title={request.title!r}, subject={subject!r}")

    new_log = ActivityLog(
        timestamp=now_local_iso(),
        activity=activity,
        message=message,
        source='client',
        device_id=device.device_token,
        confidence=confidence,
        decision_source=decision_source,
        reason=reason,
        process=request.process,
        title=request.title,
        subject=subject,
    )
    try:
        db.add(new_log)
        observed_names = sorted({
            name.strip().lower()[:255]
            for name in request.observed_processes
            if isinstance(name, str) and name.strip()
        })
        if observed_names:
            observed_at = now_local_iso()
            values = [
                {
                    "device_id": device.device_token,
                    "process_name": name,
                    "first_seen": observed_at,
                    "last_seen": observed_at,
                    "sample_count": 1,
                }
                for name in observed_names
            ]
            dialect = db.get_bind().dialect.name
            if dialect == "sqlite":
                from sqlalchemy.dialects.sqlite import insert as dialect_insert
            elif dialect == "postgresql":
                from sqlalchemy.dialects.postgresql import insert as dialect_insert
            else:
                dialect_insert = None

            if dialect_insert:
                statement = dialect_insert(ProcessInventory).values(values)
                db.execute(statement.on_conflict_do_update(
                    index_elements=["device_id", "process_name"],
                    set_={
                        "last_seen": statement.excluded.last_seen,
                        "sample_count": ProcessInventory.sample_count + 1,
                    },
                ))
            else:
                for item in values:
                    existing = db.query(ProcessInventory).filter_by(
                        device_id=item["device_id"], process_name=item["process_name"]
                    ).first()
                    if existing:
                        existing.last_seen = observed_at
                        existing.sample_count += 1
                    else:
                        db.add(ProcessInventory(**item))
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"活动日志入库失败: {e}")
        raise

    if activity == 'entertainment':
        logger.warning(f"检测到娱乐活动: {message}")
    else:
        logger.info(f"检测到活动 {activity}: {message}")
    return {"message": message, "status": status}

