"""接入层服务入口：装配真实配置并启动 FastAPI。

运行：python -m gateway.webhook.main
事件流：回调解密 → KfPipeline（sync_msg 拉取 → 安全判定 → send_msg 回复）
"""
from __future__ import annotations

import logging
import os

import uvicorn
from fastapi.responses import JSONResponse

from shared.config.settings import WeComKfConfig, load_dotenv

from ..pipeline import KfPipeline
from .crypto import WXBizMsgCrypt
from .kf_client import AccessTokenManager, KfClient
from .routes import create_app

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
# 企微 corpsecret / access_token、H5 sig 等查询参数不得明文进 journald
from shared.utils.log_redact import install_log_redaction  # noqa: E402

install_log_redaction()
logger = logging.getLogger("gateway")


def _mask_token(t: str) -> str:
    """P0-5：日志只打脱敏 token（前 4 后 4，中间打码），不打明文。"""
    t = (t or "").strip()
    if len(t) <= 8:
        return "***"
    return f"{t[:4]}…{t[-4:]}"


def build_app():
    load_dotenv()
    # P0-2：H5 签名缺密钥直接抛错拒绝启动（fail-closed）
    from h5.sign import ensure_signing_secret
    ensure_signing_secret()
    cfg = WeComKfConfig.from_env()
    crypt = WXBizMsgCrypt(cfg.token, cfg.encoding_aes_key, cfg.corpid)
    pipeline = KfPipeline(KfClient(AccessTokenManager(cfg)))

    async def on_event(plain: str) -> None:
        logger.info("收到回调事件: %s", plain[:300])
        await pipeline.handle_event(plain)

    app = create_app(crypt, on_event)

    # 挂起态表每日清理过期行（读路径只懒删被读到的行，其余会堆积）
    from persistence.pending_store import install_daily_purge
    install_daily_purge(app)
    from persistence.compliance_jobs import install_compliance_jobs
    install_compliance_jobs(app)
    # 重启补拉未落盘消息，关停时立刻冲刷防抖窗口（不等下一次客户回调）
    from gateway.pipeline import install_unflushed_lifecycle
    install_unflushed_lifecycle(app, pipeline)
    from ai_platform.scheduler.engine import install_plan_reminder_scheduler
    install_plan_reminder_scheduler(app, pipeline.kf)

    # 会话存档回调骨架（与 KF 路径分离；真 SDK 拉取后续接）
    from gateway.archive import create_archive_router

    async def on_archive_event(plain: str) -> None:
        logger.info("存档回调事件: %s", plain[:300])

    app.include_router(create_archive_router(crypt, on_archive_event))

    # A-PR1：只读空配置并声明门闩。不加载 .so，不调用 GetChatData。
    # 开关默认关闭；A-PR2（真拉取写入生产库）仍阻塞。
    from gateway.archive.finance_config import ArchiveFinanceConfig
    from gateway.archive.pull import describe_gate

    logger.info(
        "会话存档 A-PR1: %s",
        describe_gate(ArchiveFinanceConfig.from_env()),
    )

    from gateway.pipeline import STARTUP_GRACE_SEC

    @app.get("/health")
    async def health():
        """探活。启动补拉没完成时 503，宽限秒数与 systemd 停机超时相同。"""
        grace = STARTUP_GRACE_SEC
        if not pipeline.startup_complete:
            return JSONResponse(
                {"status": "starting", "grace_seconds": grace},
                status_code=503,
                headers={"Retry-After": str(grace)},
            )
        return {"status": "ok", "grace_seconds": grace}

    # 营养师工作台。HTML 入口默认认企微会话。
    # WORKBENCH_TOKEN 仍用于未配置白名单、ADVISOR_AUTH=legacy，以及非页面调用。
    # 缺省随机生成（重启即失效，仅开发期）。
    from workbench.routes import create_workbench_router, new_token
    wb_token = os.environ.get("WORKBENCH_TOKEN", "") or new_token()
    logger.info("工作台地址: /workbench/alerts?t=%s", _mask_token(wb_token))
    app.include_router(create_workbench_router(wb_token, kf=pipeline.kf))

    # 主路径侧边栏副驾驶：P0-1 独立 SIDEBAR_TOKEN，不再与工作台共用；
    # 未配置时回退工作台 token（兼容旧部署）并打 WARNING 督促配置
    from sidebar import create_sidebar_router
    sb_token = os.environ.get("SIDEBAR_TOKEN", "").strip() or wb_token
    if not os.environ.get("SIDEBAR_TOKEN", "").strip():
        logger.warning("SIDEBAR_TOKEN 未配置，侧边栏暂与工作台共用 token，请尽快配置独立值")
    app.include_router(create_sidebar_router(sb_token, kf=pipeline.kf))
    logger.info("侧边栏地址: /sidebar?t=%s&u=<external_userid>",
                _mask_token(sb_token))

    # 顾问身份：企微内 snsapi_base，系统浏览器用官方扫码登录。默认不信任 ?advisor=。
    # 回调须登记为 https://landmill.com/auth/wecom/callback
    # 紧急回滚：ADVISOR_AUTH=legacy
    from gateway.auth.routes import create_wecom_auth_router
    app.include_router(create_wecom_auth_router())
    logger.info("顾问 OAuth: /auth/wecom/login  回调 /auth/wecom/callback")

    # 客户侧 H5（S9 画像自填）
    from h5.routes import router as h5_router
    app.include_router(h5_router)
    from h5.personal import router as h5_personal_router
    app.include_router(h5_personal_router)
    from h5.lab_compare import router as h5_lab_compare_router
    app.include_router(h5_lab_compare_router)
    from h5.about import router as about_router
    app.include_router(about_router)
    logger.info("对外说明: /about")
    return app


app = build_app()

if __name__ == "__main__":
    port = int(os.environ.get("APP_PORT", "8000"))
    from gateway.pipeline import SYSTEMD_STOP_TIMEOUT_SEC
    uvicorn.run(
        app, host="127.0.0.1", port=port,
        timeout_graceful_shutdown=SYSTEMD_STOP_TIMEOUT_SEC,
    )
