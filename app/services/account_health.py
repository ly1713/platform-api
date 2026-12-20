"""账号体检与按需刷新：API 手动体检和定时巡检共用同一套逻辑。"""

from datetime import datetime

from app.core.crypto import decrypt_credential, encrypt_credential
from app.models import PlatformAccount
from app.modules import get_adapter


async def check_account(account: PlatformAccount) -> None:
    """体检一个账号，必要时按需刷新凭证。"""
    adapter = get_adapter(account.platform)
    if account.credential is None:
        account.status, account.status_message = "error", "未录入凭证"
        account.last_checked_at = datetime.utcnow()
        return

    plain = decrypt_credential(account.credential.ciphertext)
    try:
        result = await adapter.check(plain)
    except Exception as exc:  # noqa: BLE001 网络异常等不应把账号判死
        account.status, account.status_message = "error", f"体检失败: {exc}"
        account.last_checked_at = datetime.utcnow()
        return

    from app.modules.base import CHECK_FAILURE_AUTH

    if result.ok:
        account.status = "active"
    elif result.failure_kind == CHECK_FAILURE_AUTH:
        # 只有平台明确判定登录态失效才标 expired；网络/风控/未知一律 error，
        # 否则一次超时或 5xx 就会把账号误判成掉线，拦截后续所有同步。
        account.status = "expired"
    else:
        account.status = "error"
    account.status_message = result.message or ("在线" if result.ok else "体检失败（未判定登录态）")
    if result.ok and result.need_refresh:
        refresh = getattr(adapter, "refresh", None)
        if refresh is not None:
            try:
                refreshed = await refresh(plain)
                account.credential.ciphertext = encrypt_credential(refreshed)
                account.status_message = "在线（已自动刷新 Cookie）"
            except Exception as exc:  # noqa: BLE001 刷新失败不判死，留待人工重登
                account.status_message = f"在线，但 Cookie 自动刷新失败: {exc}"
    if result.ok and not (result.external_id or "").strip():
        # 体检通过但适配器没回身份：统一从凭证解析（抖音手动 Cookie 会走 self profile
        # 并回填 sec_user_id/my_user_id），让同一份凭证重复录入时能按身份去重。
        from app.services.account_identity import resolve_external_id

        try:
            resolved = await resolve_external_id(account.platform, plain)
        except Exception:  # noqa: BLE001 身份解析失败不打断体检
            resolved = ""
        if resolved:
            result.external_id = resolved
            if account.credential is not None:
                account.credential.ciphertext = encrypt_credential(plain)
    if result.external_id:
        account.external_id = result.external_id
    if result.display_name and not account.display_name:
        account.display_name = result.display_name
    account.last_checked_at = datetime.utcnow()
