"""
账号管理 API 路由（重构版）
基于原项目逻辑，使用手机号登录
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
    status,
)

from backend.api.routes.accounts_helpers import (
    build_status_check_error_item,
    clamp_status_check_timeout,
    find_account_by_name,
    normalize_unique_account_names,
    qr_uri_to_data_url,
    resolve_account_rename_target,
)
from backend.api.routes.accounts_schemas import (
    AccountDeviceItem,
    AccountDevicesResponse,
    AccountInfo,
    AccountListResponse,
    AccountStatusCheckRequest,
    AccountStatusCheckResponse,
    AccountStatusItem,
    AccountStatusJobStartRequest,
    AccountUpdateRequest,
    AccountUpdateResponse,
    DeleteAccountResponse,
    LoginBackupExportRequest,
    LoginCancelRequest,
    LoginCancelResponse,
    LoginResendRequest,
    LoginStartRequest,
    LoginStartResponse,
    LoginVerifyRequest,
    LoginVerifyResponse,
    OfficialMessageItem,
    OfficialMessagesResponse,
    QrLoginCancelRequest,
    QrLoginCancelResponse,
    QrLoginPasswordRequest,
    QrLoginPasswordResponse,
    QrLoginStartRequest,
    QrLoginStartResponse,
    QrLoginStatusResponse,
    TerminateDeviceResponse,
)
from backend.core.auth import get_current_user
from backend.core.rate_limit import compose_rate_limit_key, get_rate_limiter
from backend.models.user import User
from backend.services.account_check_gate import AccountCheckBusy, account_check_gate
from backend.services.account_login_backup import (
    MAX_BACKUP_BYTES,
    LoginBackupError,
    export_login_backup,
    import_login_backup,
)
from backend.services.telegram import get_telegram_service
from backend.services.telegram.credentials import resolve_login_api_credentials
from backend.utils.names import validate_storage_name

router = APIRouter()
logger = logging.getLogger("backend.accounts_api")
rate_limiter = get_rate_limiter()


@router.post("/login-backup/export")
def export_account_login_backup(
    payload: LoginBackupExportRequest,
    http_request: Request,
    current_user: User = Depends(get_current_user),
):
    _apply_rate_limit(
        "accounts.login_backup.export", http_request,
        "Too many backup exports. Please try again later.",
        max_attempts=8, window_seconds=600, block_seconds=900,
    )
    try:
        blob, count = export_login_backup(payload.password, service=get_telegram_service())
    except LoginBackupError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return Response(
        content=blob,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": 'attachment; filename="telegram-login-backup.tglogin"',
            "Cache-Control": "no-store",
            "X-Accounts-Exported": str(count),
        },
    )


@router.post("/login-backup/import")
async def import_account_login_backup(
    http_request: Request,
    password: str = Form(...),
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    _apply_rate_limit(
        "accounts.login_backup.import", http_request,
        "Too many backup import attempts. Please try again later.",
        max_attempts=8, window_seconds=600, block_seconds=900,
    )
    try:
        blob = await file.read(MAX_BACKUP_BYTES + 1)
        return await asyncio.to_thread(
            import_login_backup, blob, password, service=get_telegram_service()
        )
    except LoginBackupError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    finally:
        await file.close()


def _login_api_credentials(api_id: int | None, api_hash: str | None) -> tuple[int, str]:
    return resolve_login_api_credentials(api_id, api_hash)


def _apply_rate_limit(
    scope: str,
    request: Request,
    detail: str,
    *parts: str,
    max_attempts: int,
    window_seconds: int,
    block_seconds: int,
) -> str:
    key = compose_rate_limit_key(request, *parts)
    rate_limiter.hit(
        scope=scope,
        key=key,
        max_attempts=max_attempts,
        window_seconds=window_seconds,
        block_seconds=block_seconds,
        detail=detail,
    )
    return key

@router.post("/login/start", response_model=LoginStartResponse)
async def start_account_login(
    request: LoginStartRequest,
    http_request: Request,
    current_user: User = Depends(get_current_user),
):
    """
    开始账号登录流程（发送验证码）

    1. 用户输入账号名和手机号
    2. 系统发送验证码到手机
    3. 返回 phone_code_hash 用于后续验证
    """
    try:
        _apply_rate_limit(
            "accounts.login.start",
            http_request,
            "Too many account login code requests. Please try again later.",
            request.account_name,
            max_attempts=6,
            window_seconds=600,
            block_seconds=900,
        )
        _apply_rate_limit(
            "accounts.login.start.cooldown", http_request,
            "Please wait before requesting another Telegram code.",
            request.account_name,
            max_attempts=1, window_seconds=60, block_seconds=60,
        )
        api_id, api_hash = _login_api_credentials(request.api_id, request.api_hash)
        result = await asyncio.wait_for(get_telegram_service().start_login(
            account_name=request.account_name,
            phone_number=request.phone_number,
            api_id=api_id,
            api_hash=api_hash,
        ), timeout=45)
        return LoginStartResponse(**result)

    except HTTPException:
        raise
    except asyncio.TimeoutError:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail="Telegram 登录请求超时，请稍后重试") from None
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error("发送验证码失败 account=%s error=%s", request.account_name, type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="发送验证码失败，请稍后重试",
        )


@router.post("/login/resend", response_model=LoginStartResponse)
async def resend_account_login(
    request: LoginResendRequest,
    http_request: Request,
    current_user: User = Depends(get_current_user),
):
    """Resend through Telegram's next_type after its timeout."""
    _apply_rate_limit(
        "accounts.login.start", http_request,
        "Too many account login code requests. Please try again later.",
        request.account_name,
        max_attempts=6, window_seconds=600, block_seconds=900,
    )
    _apply_rate_limit(
        "accounts.login.start.cooldown", http_request,
        "Please wait before requesting another Telegram code.",
        request.account_name,
        max_attempts=1, window_seconds=60, block_seconds=60,
    )
    try:
        result = await asyncio.wait_for(get_telegram_service().resend_login(
            request.account_name, request.phone_number, request.phone_code_hash,
        ), timeout=25)
        return LoginStartResponse(**result)
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Telegram 重发请求超时，请稍后重试",
        ) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.post("/login/cancel", response_model=LoginCancelResponse)
async def cancel_account_login(
    request: LoginCancelRequest,
    current_user: User = Depends(get_current_user),
):
    """Release a pending code-login client without changing an authorized account."""
    canceled = await get_telegram_service().cancel_login(
        request.account_name, request.phone_number, request.phone_code_hash,
    )
    return LoginCancelResponse(canceled=canceled)


@router.post("/login/verify", response_model=LoginVerifyResponse)
async def verify_account_login(
    request: LoginVerifyRequest,
    http_request: Request,
    current_user: User = Depends(get_current_user),
):
    """
    验证账号登录（输入验证码和可选的2FA密码）

    1. 用户输入验证码
    2. 如果启用了2FA，还需要输入2FA密码
    3. 验证成功后，生成 session 文件
    """
    try:
        limit_key = _apply_rate_limit(
            "accounts.login.verify",
            http_request,
            "Too many account login verification attempts. Please try again later.",
            request.account_name,
            request.phone_number,
            max_attempts=8,
            window_seconds=600,
            block_seconds=900,
        )
        result = await get_telegram_service().verify_login(
            account_name=request.account_name,
            phone_number=request.phone_number,
            phone_code=request.phone_code,
            phone_code_hash=request.phone_code_hash,
            password=request.password,
        )
        rate_limiter.reset("accounts.login.verify", limit_key)

        return LoginVerifyResponse(
            success=True,
            user_id=result.get("user_id"),
            first_name=result.get("first_name"),
            username=result.get("username"),
            message="登录成功",
        )

    except HTTPException:
        raise
    except ValueError as e:
        message = str(e)
        lowered = message.lower()
        # 稳定错误码替代中文文案透传：前端按码分支，不随文案/语言漂移
        if "两步验证" in message or "session_password_needed" in lowered:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="SESSION_PASSWORD_NEEDED",
            ) from e
        if "2fa 密码错误" in lowered or "passwordhashinvalid" in lowered:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="PASSWORD_HASH_INVALID",
            ) from e
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=message
        ) from e
    except Exception as e:
        logger.error("登录验证失败 account=%s error=%s", request.account_name, type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="登录验证失败，请稍后重试",
        )


@router.post("/qr/start", response_model=QrLoginStartResponse)
async def start_qr_login(
    request: QrLoginStartRequest,
    http_request: Request,
    current_user: User = Depends(get_current_user),
):
    """开始扫码登录流程"""
    try:
        _apply_rate_limit(
            "accounts.qr.start",
            http_request,
            "Too many QR login requests. Please try again later.",
            request.account_name,
            max_attempts=8,
            window_seconds=600,
            block_seconds=900,
        )
        _apply_rate_limit(
            "accounts.qr.start.cooldown", http_request,
            "Please wait before requesting another Telegram QR code.",
            request.account_name,
            max_attempts=1, window_seconds=30, block_seconds=30,
        )
        api_id, api_hash = _login_api_credentials(request.api_id, request.api_hash)
        result = await asyncio.wait_for(get_telegram_service().start_qr_login(
            account_name=request.account_name,
            api_id=api_id, api_hash=api_hash,
        ), timeout=45)
        return QrLoginStartResponse(
            login_id=result["login_id"],
            qr_uri=result["qr_uri"],
            qr_image=qr_uri_to_data_url(result.get("qr_uri") or ""),
            expires_at=result["expires_at"],
        )
    except HTTPException:
        raise
    except asyncio.TimeoutError:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail="Telegram 二维码请求超时，请检查账户代理或网络") from None
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error("开始扫码登录失败 account=%s error=%s", request.account_name, type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="开始扫码登录失败，请稍后重试",
        )


@router.get("/qr/status", response_model=QrLoginStatusResponse)
async def get_qr_login_status(
    login_id: str, current_user: User = Depends(get_current_user)
):
    """获取扫码登录状态"""
    try:
        result = await get_telegram_service().get_qr_login_status(login_id)
        account = result.get("account")
        if account:
            account = AccountInfo(**account)
        return QrLoginStatusResponse(
            status=result.get("status"),
            expires_at=result.get("expires_at"),
            message=result.get("message"),
            account=account,
            user_id=result.get("user_id"),
            first_name=result.get("first_name"),
            username=result.get("username"),
        )
    except Exception as e:
        logger.error("获取扫码状态失败 login_id=%s error=%s", login_id, type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="获取扫码状态失败，请稍后重试",
        )


@router.post("/qr/password", response_model=QrLoginPasswordResponse)
async def submit_qr_login_password(
    request: QrLoginPasswordRequest,
    http_request: Request,
    current_user: User = Depends(get_current_user),
):
    """提交扫码登录 2FA 密码"""
    try:
        limit_key = _apply_rate_limit(
            "accounts.qr.password",
            http_request,
            "Too many QR password attempts. Please try again later.",
            request.login_id,
            max_attempts=5,
            window_seconds=600,
            block_seconds=900,
        )
        result = await get_telegram_service().submit_qr_password(
            request.login_id, request.password
        )
        rate_limiter.reset("accounts.qr.password", limit_key)
        account = result.get("account")
        if account:
            account = AccountInfo(**account)
        return QrLoginPasswordResponse(
            success=True,
            message=result.get("message", "登录成功"),
            account=account,
            user_id=result.get("user_id"),
            first_name=result.get("first_name"),
            username=result.get("username"),
        )
    except HTTPException:
        raise
    except ValueError as e:
        logger.warning("QR 密码校验失败 login_id=%s error=%s", request.login_id, type(e).__name__)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error("提交 2FA 密码失败 login_id=%s error=%s", request.login_id, type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="提交 2FA 密码失败，请稍后重试",
        )


@router.post("/qr/cancel", response_model=QrLoginCancelResponse)
async def cancel_qr_login(
    request: QrLoginCancelRequest, current_user: User = Depends(get_current_user)
):
    """取消扫码登录"""
    try:
        success = await get_telegram_service().cancel_qr_login(request.login_id)
        return QrLoginCancelResponse(
            success=success,
            message="已取消" if success else "登录已失效",
        )
    except Exception as e:
        logger.error("取消扫码登录失败 login_id=%s: %s", request.login_id, e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="取消扫码登录失败，请稍后重试",
        )


@router.get("", response_model=AccountListResponse)
def list_accounts(current_user: User = Depends(get_current_user)):
    """
    获取所有账号列表

    返回所有 session 文件对应的账号
    """
    try:
        accounts = get_telegram_service().list_accounts()

        return AccountListResponse(
            accounts=[AccountInfo(**acc) for acc in accounts], total=len(accounts)
        )

    except Exception as e:
        logger.error("获取账号列表失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="ACCOUNTS_LOAD_FAILED",
        )


@router.post("/status/check", response_model=AccountStatusCheckResponse)
async def check_accounts_status(
    request: AccountStatusCheckRequest, current_user: User = Depends(get_current_user)
):
    """
    批量检测账号状态（同步，兼容旧客户端）。

    账号较多时建议改用 POST /accounts/status/check-jobs 异步 Job。
    说明：
    - 默认按当前账号列表检测；
    - 顺序检测并做轻微节流，避免刷新页面时触发请求洪峰。
    - 超过 8 个账号时仍同步执行，但前端批量入口已切到 Job API。
    """
    service = get_telegram_service()
    try:
        fallback = [item.get("name", "") for item in service.list_accounts()]
        raw_names = normalize_unique_account_names(
            request.account_names,
            fallback_names=fallback,
        )
        if len(raw_names) > 200:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="单次最多检测 200 个账号",
            )
        try:
            names = [
                validate_storage_name(name, field_name="account_name")
                for name in raw_names
            ]
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from None
        if request.refresh_avatar and len(names) != 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="头像刷新只允许单个账号检测",
            )
        timeout_seconds = clamp_status_check_timeout(request.timeout_seconds)
        results: list[AccountStatusItem] = []
        reservation = account_check_gate.reserve(names)
        try:
            for idx, name in enumerate(names):
                try:
                    item = await service.check_account_status(
                        name, timeout_seconds=timeout_seconds
                    )
                    if item.get("ok") and request.refresh_avatar:
                        from backend.services.avatar_cache import refresh_account_avatar
                        try:
                            await refresh_account_avatar(
                                name, lambda account=name: service.download_account_avatar(account)
                            )
                            item["avatar_refreshed"] = True
                        except Exception:
                            logger.warning("刷新账号头像失败 account=%s", name)
                            item["avatar_refresh_error"] = True
                except Exception as exc:
                    item = build_status_check_error_item(name, exc)
                if request.inspect_resources:
                    from backend.services.account_manual_checks import (
                        inspect_account_resources,
                    )

                    item = {**item, **(await inspect_account_resources(name))}
                else:
                    from backend.services.account_routes import account_route_status

                    item = {**item, **account_route_status(name)}
                result = AccountStatusItem(**item)
                reservation.finish(name, success=bool(result.ok))
                results.append(result)
                if idx < len(names) - 1:
                    await asyncio.sleep(0.15)
        finally:
            reservation.release()

        return AccountStatusCheckResponse(results=results)
    except AccountCheckBusy as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
            headers={"Retry-After": str(exc.remaining_seconds)},
        ) from exc
    except HTTPException:
        raise
    except Exception as e:
        logger.error("账号状态检测失败（%s）", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="ACCOUNT_CHECK_FAILED",
        )


@router.post("/status/check-jobs", status_code=status.HTTP_201_CREATED)
async def start_account_status_check_job(
    request: AccountStatusJobStartRequest,
    current_user: User = Depends(get_current_user),
):
    """启动账号会话状态批量检测 Job（可取消、可查询进度）。"""
    from backend.services.account_status_jobs import start_account_status_check_job

    try:
        return start_account_status_check_job(
            account_names=request.account_names,
            timeout_seconds=request.timeout_seconds,
            inspect_resources=request.inspect_resources,
            reconcile_orphans=request.reconcile_orphans,
        )
    except AccountCheckBusy as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
            headers={"Retry-After": str(exc.remaining_seconds)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception:
        logger.exception("启动账号状态检测任务失败")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="ACCOUNT_CHECK_START_FAILED",
        )


@router.get("/status/check-jobs")
def list_account_status_check_jobs(
    limit: int = 20,
    current_user: User = Depends(get_current_user),
):
    from backend.services.account_status_jobs import list_account_status_jobs
    from tg_manage.utils import clamp

    return {"jobs": list_account_status_jobs(limit=clamp(limit, 1, 50))}


@router.get("/status/check-jobs/{job_id}")
def get_account_status_check_job(
    job_id: str,
    current_user: User = Depends(get_current_user),
):
    from backend.services.account_status_jobs import get_account_status_job

    job = get_account_status_job(job_id)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="JOB_NOT_FOUND")
    return job


@router.post("/status/check-jobs/{job_id}/cancel")
def cancel_account_status_check_job(
    job_id: str,
    current_user: User = Depends(get_current_user),
):
    from backend.services.account_status_jobs import cancel_account_status_job

    if not cancel_account_status_job(job_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="JOB_NOT_CANCELABLE",
        )
    return {"ok": True, "job_id": job_id}


@router.delete("/{account_name}", response_model=DeleteAccountResponse)
async def delete_account(
    account_name: str, current_user: User = Depends(get_current_user)
):
    """
    删除账号（删除 session 文件）

    注意：删除后无法恢复，需要重新登录
    """
    try:
        account_name = validate_storage_name(account_name, field_name="account_name")
        from backend.services.telebox import get_telebox_service

        telebox = get_telebox_service()
        # Stop the independent worker before revoking the account session.
        if get_telegram_service().account_exists(account_name):
            await telebox.stop(account_name)
        success = await get_telegram_service().delete_account(account_name)

        if success:
            from backend.core.config import get_settings
            from backend.services.device_keepalive import get_device_keepalive_service

            cleanup_errors = []
            try:
                await telebox.purge_account_data(account_name)
            except Exception as exc:
                cleanup_errors.append("TeleBox")
                logger.error("删除账号后清理 TeleBox 失败（%s）", type(exc).__name__)
            try:
                get_device_keepalive_service().remove_account_state(account_name)
            except Exception as exc:
                cleanup_errors.append("保活状态")
                logger.error("删除账号后清理保活状态失败（%s）", type(exc).__name__)

            avatar_dir = get_settings().resolve_workdir() / "avatars"
            for suffix in (".jpg", ".no_avatar"):
                try:
                    (avatar_dir / f"{account_name}{suffix}").unlink(missing_ok=True)
                except OSError as exc:
                    cleanup_errors.append("头像缓存")
                    logger.error("删除账号后清理头像缓存失败（%s）", type(exc).__name__)
            return DeleteAccountResponse(
                success=True,
                message=(
                    f"账号 {account_name} 已删除"
                    if not cleanup_errors else
                    f"账号 {account_name} 已删除，但部分数据清理失败：{', '.join(sorted(set(cleanup_errors)))}"
                ),
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="ACCOUNT_NOT_FOUND",
            )

    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
    except Exception as e:
        logger.error("删除账号失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="ACCOUNT_DELETE_FAILED",
        )


@router.get("/{account_name}/exists")
def check_account_exists(
    account_name: str, current_user: User = Depends(get_current_user)
):
    """检查账号是否存在"""
    try:
        account_name = validate_storage_name(account_name, field_name="account_name")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    exists = get_telegram_service().account_exists(account_name)
    return {"exists": exists, "account_name": account_name}


@router.get("/{account_name}/devices", response_model=AccountDevicesResponse)
async def list_account_devices(
    account_name: str, current_user: User = Depends(get_current_user)
):
    """获取账号已登录设备/授权会话列表。"""
    try:
        account_name = validate_storage_name(account_name, field_name="account_name")
        devices = await get_telegram_service().list_account_devices(account_name)
        return AccountDevicesResponse(
            devices=[AccountDeviceItem(**item) for item in devices],
            total=len(devices),
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error("获取设备列表失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="获取设备列表失败，请稍后重试",
        )


@router.delete("/{account_name}/devices/{auth_hash}", response_model=TerminateDeviceResponse)
async def terminate_account_device(
    account_name: str,
    auth_hash: str,
    current_user: User = Depends(get_current_user),
):
    """踢下线指定已登录设备。"""
    try:
        account_name = validate_storage_name(account_name, field_name="account_name")
        success = await get_telegram_service().terminate_account_device(
            account_name, int(auth_hash)
        )
        return TerminateDeviceResponse(
            success=success,
            message="设备已下线" if success else "设备下线失败",
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error("设备下线失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="设备下线失败，请稍后重试",
        )


@router.get("/{account_name}/official-messages", response_model=OfficialMessagesResponse)
async def list_account_official_messages(
    account_name: str,
    limit: int = 20,
    current_user: User = Depends(get_current_user),
):
    """读取账号和 Telegram 官方服务号 777000 的最近消息。"""
    try:
        account_name = validate_storage_name(account_name, field_name="account_name")
        messages = await get_telegram_service().list_official_messages(
            account_name, limit=limit
        )
        return OfficialMessagesResponse(
            messages=[OfficialMessageItem(**item) for item in messages],
            total=len(messages),
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error("获取官方消息失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="获取官方消息失败，请稍后重试",
        )


@router.get("/{account_name}/avatar")
async def get_account_avatar(
    account_name: str, current_user: User = Depends(get_current_user)
):
    """获取账号 Telegram 头像（带本地缓存）"""
    from backend.core.config import get_settings
    from backend.services import avatar_cache

    try:
        account_name = validate_storage_name(account_name, field_name="account_name")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    settings = get_settings()
    avatar_cache_dir = settings.resolve_workdir() / "avatars"
    avatar_cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = avatar_cache_dir / f"{account_name}.jpg"
    no_avatar_marker = avatar_cache_dir / f"{account_name}.no_avatar"

    # 普通页面访问只读取磁盘缓存，绝不连接 Telegram。
    if avatar_cache.marker_hits_no_avatar(no_avatar_marker):
        raise HTTPException(status_code=404, detail="No avatar available")

    cached = avatar_cache.read_avatar_file(cache_file)
    if cached is not None:
        return Response(content=cached, media_type="image/jpeg")
    raise HTTPException(status_code=404, detail="No avatar available")


@router.patch("/{account_name}", response_model=AccountUpdateResponse)
async def update_account(
    account_name: str,
    request: AccountUpdateRequest,
    current_user: User = Depends(get_current_user),
):
    """
    更新账号备注/标签（不影响登录状态）
    """
    try:
        account_name = validate_storage_name(account_name, field_name="account_name")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    service = get_telegram_service()
    accounts = service.list_accounts(force_refresh=True)
    current_account = find_account_by_name(accounts, account_name)
    if not current_account:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Account {account_name} not found",
        )

    try:
        from backend.utils.tg_session import set_account_profile

        actual_account_name = str(current_account.get("name") or account_name).strip()
        fields_set = getattr(request, "model_fields_set", None) or getattr(request, "__fields_set__", set())
        has_route_override = "route_override_mode" in fields_set or "custom_proxy" in fields_set
        override_mode: str | None = None
        if has_route_override:
            from backend.services.account_routes import get_route_service
            from backend.services.subscription_import import (
                SubscriptionError,
                parse_single_proxy_entry,
            )

            override_mode = request.route_override_mode
            if override_mode is None:
                override_mode = "proxy" if (request.custom_proxy or "").strip() else "auto"
            if override_mode == "proxy":
                cleaned_proxy = str(request.custom_proxy or "").strip() if "custom_proxy" in fields_set else ""
                if cleaned_proxy:
                    parse_single_proxy_entry(cleaned_proxy)
                else:
                    existing_status = get_route_service().account_route_status(actual_account_name)
                    if not existing_status.get("custom_proxy_configured"):
                        raise SubscriptionError("INVALID_ACCOUNT_PROXY")

        target_account_name, renamed = resolve_account_rename_target(
            actual_account_name,
            request.new_account_name,
        )
        if renamed:
            from backend.core.config import get_settings
            from backend.services.telebox import get_telebox_service

            target_account_name = validate_storage_name(
                target_account_name, field_name="new_account_name"
            )
            if any(
                str(item.get("name") or "").strip().casefold()
                == target_account_name.casefold()
                and str(item.get("name") or "").strip() != actual_account_name
                for item in accounts
            ):
                raise ValueError(f"账号 {target_account_name} 已存在")

            telebox_svc = get_telebox_service()
            if telebox_svc.directory(target_account_name).exists():
                raise ValueError("目标账号已有 TeleBox 数据，请先处理冲突")
            if service.account_exists(actual_account_name):
                await telebox_svc.stop(actual_account_name)
            target_account_name = await service.rename_account(
                actual_account_name,
                target_account_name,
            )
            get_telebox_service().rename_account_data(
                actual_account_name, target_account_name
            )
            avatar_dir = get_settings().resolve_workdir() / "avatars"
            for suffix in (".jpg", ".no_avatar"):
                old_avatar = avatar_dir / f"{actual_account_name}{suffix}"
                new_avatar = avatar_dir / f"{target_account_name}{suffix}"
                if old_avatar.exists() and not new_avatar.exists():
                    try:
                        old_avatar.replace(new_avatar)
                    except OSError:
                        pass

        set_account_profile(
            target_account_name,
            remark=request.remark,
            tags=request.tags,
        )

        if has_route_override and override_mode is not None:
            from backend.services.account_routes import get_route_service

            await get_route_service().set_account_override(
                target_account_name,
                mode=override_mode,
                proxy=request.custom_proxy if "custom_proxy" in fields_set else None,
            )

        updated = find_account_by_name(
            service.list_accounts(force_refresh=True),
            target_account_name,
        )
        if not updated:
            raise ValueError("账号信息更新后未找到对应账号")

        return AccountUpdateResponse(
            success=True,
            message="Account updated",
            account=AccountInfo(**updated),
        )
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
    except Exception as e:
        logger.error("更新账号信息失败（%s）", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="ACCOUNT_UPDATE_FAILED",
        )
