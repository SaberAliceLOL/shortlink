"""url_stat：按短码聚合的访问统计（Week 6）。

为什么是"聚合表"而不是"明细流水表"：
  跳转是读多写多的热点路径。如果每个请求落一行明细，十万 QPS 就是十万行/秒，
  MySQL 的随机写会被打爆，而且 99% 的明细没人看。
  **先把计数在内存里合并，只把"短码 → 次数"落库**，N 次随机写变 1 次批量写。

hit_count 是累计值，靠 `ON DUPLICATE KEY UPDATE hit_count = hit_count + n`
原子累加——两个 worker 并发聚合同一个短码也不会丢计数。
"""

from datetime import datetime

from sqlalchemy import BIGINT, CHAR, DateTime, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class UrlStat(Base):
    __tablename__ = "url_stat"

    code: Mapped[str] = mapped_column(CHAR(7), primary_key=True)
    hit_count: Mapped[int] = mapped_column(BIGINT, nullable=False, default=0)
    last_hit_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )
