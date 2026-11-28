from sqlalchemy import Column, Integer, String, DateTime, Text, Float, LargeBinary, Index, UniqueConstraint
from .database import Base
from datetime import datetime

class ActivityLog(Base):
    """活动判定日志。

    activity 取值：study / entertainment / idle / unknown（统一状态模型）。
    decision_source：process / title / text_llm / ocr / vlm / none（判定依据）。
    reason：原因码（no_foreground / desktop_shell / browser_blank / rules_uncovered /
            low_confidence / margin_tie / signal 等），供看板解释“为什么判成这个结果”。
    """
    __tablename__ = "activity_logs"

    id = Column(Integer, primary_key=True, index=True)
    timestamp = Column(String, nullable=False)
    activity = Column(String, nullable=False)
    message = Column(String, nullable=True)
    source = Column(String, nullable=True)
    device_id = Column(String, nullable=True)          # 设备令牌（设备隔离/溯源）
    confidence = Column(Float, nullable=True)          # 判定置信度 0~1
    decision_source = Column(String, nullable=True)    # 判定依据来源
    reason = Column(String, nullable=True)             # 原因码
    process = Column(String, nullable=True)            # 前台进程名（诊断 unknown 用）
    title = Column(String, nullable=True)              # 窗口标题（诊断 unknown 用）
    subject = Column(String(32), nullable=True)        # 学科细分（仅 study：math/programming/...）
    created_at = Column(DateTime, default=datetime.utcnow)


class ProcessInventory(Base):
    """按设备汇总客户端观察到的进程名，不把后台进程当作当前活动。"""
    __tablename__ = "process_inventory"

    id = Column(Integer, primary_key=True, index=True)
    device_id = Column(String(128), nullable=False, index=True)
    process_name = Column(String(255), nullable=False)
    first_seen = Column(String(32), nullable=False)
    last_seen = Column(String(32), nullable=False)
    sample_count = Column(Integer, nullable=False, default=1)

    __table_args__ = (
        UniqueConstraint("device_id", "process_name", name="uq_process_inventory_device_name"),
        Index("ix_process_inventory_device_last_seen", "device_id", "last_seen"),
    )


class Feedback(Base):
    __tablename__ = "feedback"

    id = Column(Integer, primary_key=True, index=True)
    timestamp = Column(String, nullable=False)
    device_id = Column(String, nullable=False)
    detected_activity = Column(String, nullable=False)
    actual_activity = Column(String, nullable=False)
    feedback_type = Column(String, nullable=False)
    screenshot_hash = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class DataRetentionPolicy(Base):
    __tablename__ = "data_retention_policy"

    id = Column(Integer, primary_key=True, index=True)
    policy_name = Column(String, nullable=False, unique=True)
    retention_days = Column(Integer, nullable=False, default=30)
    description = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ImageAnalysis(Base):
    """服务端视觉分析（OCR）记录。

    隐私默认：只保存截图 SHA-256 哈希与 OCR 提取文本，不保存原始截图；
    仅当环境变量 STORE_IMAGE_RAW=1 时才把 384px base64 截图入库。
    """
    __tablename__ = "image_analyses"

    id = Column(Integer, primary_key=True, index=True)
    device_id = Column(String, nullable=False)
    image_base64 = Column(Text, nullable=True)          # 仅 STORE_IMAGE_RAW=1 时存原始截图
    image_hash = Column(String, nullable=True)          # SHA-256，默认只存哈希
    ocr_text = Column(Text, nullable=True)               # OCR 提取的界面文字
    activity = Column(String, nullable=False)            # 判定结果 study/entertainment/idle/unknown
    confidence = Column(Float, nullable=True)
    window_title = Column(String, nullable=True)
    process = Column(String, nullable=True)
    subject = Column(String(32), nullable=True)          # 学科细分（仅 study）
    vlm_label = Column(String(32), nullable=True)        # VLM 兜底判级结果（study/entertainment/...）
    vlm_raw = Column(Text, nullable=True)                # VLM 原始输出（JSON：confidence/reason）
    created_at = Column(DateTime, default=datetime.utcnow)


class Screenshot(Base):
    """按固定频率采样的前台窗口截图。

    JPEG 二进制直接保存在 PostgreSQL BYTEA（SQLAlchemy LargeBinary），避免 Base64
    造成约三分之一额外存储开销。SQLite 开发环境同样兼容。
    """
    __tablename__ = "screenshots"

    id = Column(Integer, primary_key=True, index=True)
    device_id = Column(String(128), nullable=False, index=True)
    image_bytes = Column(LargeBinary, nullable=False)
    image_hash = Column(String(64), nullable=False, index=True)
    mime_type = Column(String(32), nullable=False, default="image/jpeg")
    width = Column(Integer, nullable=True)
    height = Column(Integer, nullable=True)
    activity = Column(String(32), nullable=True)
    confidence = Column(Float, nullable=True)
    process = Column(String(128), nullable=True)
    window_title = Column(String(512), nullable=True)
    subject = Column(String(32), nullable=True)       # 学科细分（仅 study）
    vision_label = Column(String(32), nullable=True)  # 后续 VLM / 人工标注的数据沉淀
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)

    __table_args__ = (
        Index("ix_screenshots_device_created", "device_id", "created_at"),
    )


class ClassificationRule(Base):
    """可由家长看板维护的全局分类规则。"""
    __tablename__ = "classification_rules"

    id = Column(Integer, primary_key=True, index=True)
    activity = Column(String(32), nullable=False)  # study / entertainment / idle
    signal_type = Column(String(32), nullable=False)  # process / title / ocr / domain
    match_type = Column(String(16), nullable=False, default="contains")  # exact / contains / domain
    pattern = Column(String(512), nullable=False)
    priority = Column(Integer, nullable=False, default=100)
    enabled = Column(Integer, nullable=False, default=1)
    origin = Column(String(32), nullable=True)  # 规则来源：manual(默认) / seed / vlm（VLM 兜底沉淀）
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ClassificationOverride(Base):
    """家长标注覆盖规则（标注飞轮）：家长在看板上对 unknown 样本一键标注后，
    生成「进程/标题 → 学习/娱乐」的个性化覆盖规则，客户端拉取并权威覆盖规则判定。

    这是规则系统永远追不上的长尾（孩子自己装的游戏/应用不在全局表里）的兜底：
    同一 (device_id, process, title) 被多次标注 → hit_count 递增，规则越用越准。
    """
    __tablename__ = "classification_overrides"

    id = Column(Integer, primary_key=True, index=True)
    device_id = Column(String, nullable=False, index=True)
    process = Column(String, nullable=True)              # 前台进程名（精确匹配，小写）
    title = Column(String, nullable=True)                # 窗口标题子串（模糊匹配，可空=仅进程）
    activity = Column(String, nullable=False)            # study / entertainment / idle
    hit_count = Column(Integer, nullable=False, default=1)  # 标注次数，越高越可信
    active = Column(Integer, nullable=False, default=1)     # 0=停用（家长撤回）
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

