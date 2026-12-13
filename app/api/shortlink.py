"""短链核心路由：生成 + 跳转（设计文档 D3/D4）。

路由只负责 HTTP 形状：校验输入、翻成状态码与 Location 头。
"要不要回源、回源是否被缓存挡住"这些决策在 services/shortlink_service.py，
因为跳转路径现在有好几个可能提前返回的分支（前置过滤 → 负缓存 → 回源），
塞进路由会长成嵌套 if。
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from pydantic import HttpUrl, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.deps import get_db, get_idgen, get_shortlink_service
from app.core.metrics import REDIRECTS, SHORTEN_CREATED
from app.schemas.shortlink import ShortenRequest, ShortenResponse
from app.services.base62 import is_valid_code
from app.services.client_ip import client_ip_from_xff
from app.services.idgen import SegmentIDGen
from app.services.shortlink_service import ShortlinkService

router = APIRouter(tags=["shortlink"])
logger = logging.getLogger(__name__)


def _validate_url(raw: str) -> str:
    """http/https 之外的协议（ftp/javascript/file…）一律拒绝。"""
    try:
        url = HttpUrl(raw)
    except ValidationError as e:
        raise HTTPException(
            status_code=422,
            detail=f"非法 URL: {e.errors()[0]['msg']}",
        ) from e
    if url.scheme not in ("http", "https"):
        raise HTTPException(status_code=422, detail="只接受 http/https 协议")
    return str(url)


# 发号器通过依赖注入获取：单例由 deps 持有，测试可 overrides 成绑定测试库的实例
@router.post("/api/shorten", response_model=ShortenResponse, status_code=status.HTTP_201_CREATED)
async def shorten(
    payload: ShortenRequest,
    db: AsyncSession = Depends(get_db),
    idgen: SegmentIDGen = Depends(get_idgen),
    service: ShortlinkService = Depends(get_shortlink_service),
) -> ShortenResponse:
    url = _validate_url(payload.url)
    try:
        code = await service.create(url, db=db, idgen=idgen)
    except Exception as e:  # noqa: BLE001
        # 主键冲突等写失败：发号器丢号无妨（非连续不破坏唯一性），但必须打日志。
        # 曾经这里是静默 except，并发下大量 IntegrityError 只表现为 500、日志无痕，
        # 排查时只能靠猜——异常被吞掉是运维事故的常见起点。
        await db.rollback()
        logger.exception("写入短链失败 url=%s", url[:200])
        raise HTTPException(status_code=500, detail="写入失败") from e

    settings = get_settings()
    short_url = f"http://{settings.public_host}/{code}"
    SHORTEN_CREATED.inc()
    return ShortenResponse(code=code, short_url=short_url, long_url=url)


@router.get("/api/stats/{code}")
async def get_stats(
    code: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """单个短链的访问统计（Week 6）。

    读的是聚合表 url_stat，不是明细流水。
    命中次数可能比"真实的访问数"略少——进程内缓冲每 5 秒才落一次库，
    最近几秒的计数还在内存里。这是异步统计的固有延迟，不是 bug。

    注意注册顺序：本路由必须放在 /{code} 兜底之前。FastAPI 按注册顺序匹配，
    "/api/stats/xxx" 若排在 "/{code}" 后面，会被当成 7 字符以内不成立…
    实际是 "/api/stats/xxx" 有两段，单段路由匹配不到——但 "/api/stats" 这种
    单段路径（如果有人误请求）会落到 /{code}。保持"具体在前、兜底在后"的习惯，
    比赌路由匹配规则可靠。
    """
    if not is_valid_code(code):
        raise HTTPException(status_code=404, detail="not found")
    from app.models.url_stat import UrlStat

    row = await db.get(UrlStat, code)
    if row is None:
        return {"code": code, "hit_count": 0, "exists": False}
    return {
        "code": code,
        "hit_count": row.hit_count,
        "last_hit_at": row.last_hit_at.isoformat() if row.last_hit_at else None,
        "exists": True,
    }


@router.get("/{code}", response_class=RedirectResponse, status_code=status.HTTP_302_FOUND)
async def redirect(
    code: str,
    request: Request,
    service: ShortlinkService = Depends(get_shortlink_service),
) -> RedirectResponse:
    # 廉价防御：格式非法的 code 连存储都不碰（设计文档 D4）。
    # 用 404 而非 422：对外部访问者来说"这个短链不存在"比"你参数格式错"更准确。
    #
    # 用 is_valid_code 而不是 code.isalnum()：后者对 Unicode 数字/字母也返回 True
    # （"１２３"、"café"），这些字符进不了 Base62，白跑一趟存储。
    if not is_valid_code(code):
        REDIRECTS.labels(result="invalid").inc()
        raise HTTPException(status_code=404, detail="not found")

    # 不注入 db 依赖：py-spy 火焰图显示 Session.__init__ + IdentityMap.__init__
    # 占热路径 ~7%，而 >96% 的请求被 L1/L2 挡住根本用不到 session。
    # resolve(db=None) 内部在真正回源时才惰性开 session——
    # 典型的"依赖注入惯用法"给"热路径"让路的取舍。
    url = await service.resolve(code)
    if url is None:
        REDIRECTS.labels(result="not_found").inc()
        raise HTTPException(status_code=404, detail="not found")

    # 埋点：Week 6 起不再 1:1 写 Redis（那是序列化 + 网络往返），
    # 改成进程内计数（纳秒级）→ 后台批量落库。
    # 真实 IP 从 XFF 取：request.client.host 永远是 Nginx 的内网地址。
    ip = client_ip_from_xff(
        request.headers.get("x-forwarded-for"),
        request.client.host if request.client else None,
    )
    service.record_hit(code, client_ip=ip)
    REDIRECTS.labels(result="ok").inc()
    return RedirectResponse(url=url, status_code=status.HTTP_302_FOUND)
