"""凭证读写、权限收紧与令牌刷新（只用标准库）。"""
import base64
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request

_REFRESH_LOCK = threading.Lock()
_DESKTOP_CACHE = {"path": None, "mtime_ns": None, "cred": None}


class CredError(RuntimeError):
    pass


class CredExpired(CredError):
    """刷新被吊销（invalid_grant）或没有 refresh token，只能重新登录。"""


def _jwt_claims(token):
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part).decode("utf-8", "replace"))
    except Exception:
        return {}


def normalize_epoch(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    if number > 1e11:
        number /= 1000.0
    return int(number)


def _tighten(path, is_dir=False):
    """Windows: icacls 去继承，只留当前用户。非 Windows 用 chmod 600/700。"""
    try:
        if os.name == "nt":
            user = os.environ.get("USERNAME") or "Administrator"
            if is_dir:
                grant = "%s:(OI)(CI)F" % user
            else:
                grant = "%s:F" % user
            subprocess.run(
                ["icacls", path, "/inheritance:r", "/grant:r", grant],
                check=False, capture_output=True, text=True, errors="replace")
        else:
            os.chmod(path, 0o700 if is_dir else 0o600)
    except Exception:
        pass


def load(path):
    if not os.path.exists(path):
        raise CredError("凭证文件不存在：%s" % path)
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def save(path, cred):
    directory = os.path.dirname(path)
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
        _tighten(directory, is_dir=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cred, fh, ensure_ascii=False, indent=2)
    _tighten(tmp)
    os.replace(tmp, path)
    _tighten(path)


def _auth_headers(cfg, cred):
    if cred.get("platform") == "ide":
        # Same identity as Channel Pack's BuddyAuth.refreshToken():
        # IDE-issued grant, IDE UA/domain and ide-main as the refresh source.
        return {
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "User-Agent": cfg.get("ide_user_agent") or "CodeBuddyIDE/1.106.1",
            "X-Domain": cfg.get("domain") or "copilot.tencent.com",
            "Authorization": "Bearer " + str(cred.get("accessToken") or ""),
            "X-Refresh-Token": cred.get("refreshToken") or "",
            "X-Auth-Refresh-Source": "ide-main",
        }
    domain = cred.get("domain") or cfg.get("domain") or "copilot.tencent.com"
    origin = cfg.get("origin") or "https://www.codebuddy.cn"
    return {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": cfg.get("user_agent") or "WorkBuddy/5.11.3",
        "Origin": origin,
        "Referer": origin + "/",
        "X-Refresh-Token": cred.get("refreshToken") or "",
        "X-Auth-Refresh-Source": "workbuddy" if cfg.get("realm") == "cn" else "plugin",
        "X-User-Id": cred.get("uid") or "",
        "X-Domain": domain,
        "X-CodeBuddy-Request": "1",
        "Accept-Language": "zh-CN" if cfg.get("realm") == "cn" else "en-US",
    }


def refresh(cfg, path, cred):
    """刷新令牌并写回；失败抛 CredExpired / CredError。调用方需持锁或经 ensure_token。"""
    if not cred.get("refreshToken"):
        raise CredExpired("没有 refresh token，需要重新登录")
    url = cfg["base_url"].rstrip("/") + "/v2/plugin/auth/token/refresh"
    req = urllib.request.Request(url, data=b"{}", method="POST",
                                 headers=_auth_headers(cfg, cred))
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        if "invalid_grant" in detail:
            raise CredExpired("refresh token 已被吊销（invalid_grant），请重新登录") from exc
        if exc.code in (401, 403):
            raise CredExpired("登录已过期（HTTP %s），请重新登录" % exc.code) from exc
        raise CredError("刷新失败 HTTP %s: %s" % (exc.code, detail)) from exc
    except Exception as exc:
        raise CredError("刷新请求失败：%s" % exc) from exc

    if payload.get("code") not in (0, None):
        msg = "%s %s" % (payload.get("code"), payload.get("msg"))
        if "invalid_grant" in json.dumps(payload, ensure_ascii=False):
            raise CredExpired("refresh token 已被吊销（invalid_grant），请重新登录")
        raise CredError("刷新失败：%s" % msg)

    data = payload.get("data") or {}
    data = data.get("data") or data
    token = data.get("accessToken")
    if not token:
        raise CredError("刷新响应里没有 accessToken")

    cred = dict(cred)
    cred["accessToken"] = token
    if data.get("refreshToken"):
        cred["refreshToken"] = data["refreshToken"]
    exp = int(_jwt_claims(token).get("exp") or 0) or normalize_epoch(data.get("expiresAt"))
    cred["expiresAt"] = exp
    save(path, cred)
    return cred


def desktop_sync(cfg):
    """只读镜像正在运行的 WorkBuddy 桌面端登录态。

    桌面端把 token 加密存成 .info 信封；wb_atrest 从桌面端进程内存里取回
    解密密钥（只留在本进程内存）。返回 None 表示桌面端没有登录凭据或暂时
    读不到，调用方继续走原来的 credentials.json 逻辑。

    开关：config.json 里 "desktop_sync": false 可完全关闭镜像。桌面端与桥接
    共用同一条一次性轮换 refresh token 链时，桥接请求会把桌面会话挤下线，
    因此默认仅在显式开启（缺省为 true）时才镜像；关闭后桥接只认
    credentials.json 里自己的独立登录态。
    """
    if not cfg.get("desktop_sync", True):
        _DESKTOP_CACHE.update(path=None, mtime_ns=None, cred=None)
        return None
    dpath = cfg.get("desktop_credentials") or os.path.join(
        os.path.expanduser("~"), ".workbuddy", "auth", "workbuddy-desktop.info")
    try:
        st = os.stat(dpath)
    except OSError:
        return None
    if (_DESKTOP_CACHE.get("path") == dpath
            and _DESKTOP_CACHE.get("mtime_ns") == st.st_mtime_ns
            and _DESKTOP_CACHE.get("cred")):
        return dict(_DESKTOP_CACHE["cred"])
    try:
        import wb_atrest
        key = wb_atrest.recover_key()
        with open(dpath, encoding="utf-8") as fh:
            blob = json.load(fh)
        auth = blob.get("auth") or {}
        account = blob.get("account") or {}
        access = wb_atrest.decrypt_field(key, auth.get("accessToken")) or ""
        if not access:
            raise CredError("桌面端凭据里没有 accessToken")
        refresh_token = wb_atrest.decrypt_field(key, auth.get("refreshToken")) or ""
        nickname = wb_atrest.decrypt_field(key, account.get("nickname")) or ""
        exp = int(_jwt_claims(access).get("exp") or 0) or normalize_epoch(auth.get("expiresAt"))
        cred = {
            "realm": cfg.get("realm") or "cn",
            "uid": str(account.get("uid") or _jwt_claims(access).get("uid") or ""),
            "nickname": nickname if isinstance(nickname, str) else "",
            "domain": auth.get("domain") or cfg.get("domain") or "www.workbuddy.cn",
            "accessToken": access,
            "refreshToken": refresh_token,
            "expiresAt": exp,
            "platform": "CLI",
            "source": "workbuddy-desktop",
        }
        _DESKTOP_CACHE.update(path=dpath, mtime_ns=st.st_mtime_ns, cred=dict(cred))
        return cred
    except Exception:
        _DESKTOP_CACHE.update(path=dpath, mtime_ns=None, cred=None)
        return None


def _adopt_desktop(cfg, path, dcred):
    """把桌面端当前 token 同步进本地 credentials.json，返回合并后的 cred。"""
    cred = {}
    if os.path.exists(path):
        try:
            cred = load(path)
        except Exception:
            cred = {}
    if (cred.get("accessToken") != dcred["accessToken"]
            or cred.get("refreshToken") != dcred.get("refreshToken", "")
            or int(cred.get("expiresAt") or 0) != int(dcred.get("expiresAt") or 0)):
        merged = dict(cred)
        merged.update(dcred)
        save(path, merged)
        cred = merged
    return cred


def ensure_token(cfg, path, force=False, margin=300):
    """返回有效 accessToken。

    2026-12-21 修复：只读镜像模式下，桥与桌面端共用同一条登录链。
    令牌只能由 WorkBuddy 桌面端轮换；桥若调用 refresh，会让桌面端下一次
    刷新收到 401 并被登出。因此镜像凭据在此绝不刷新，即使读取桌面凭据
    临时失败或旧版 credentials.json 带着 refresh token。
    """
    with _REFRESH_LOCK:
        dcred = desktop_sync(cfg)
        if dcred:
            cred = _adopt_desktop(cfg, path, dcred)
            if not dcred.get("expiresAt") or int(dcred["expiresAt"]) <= time.time() + margin:
                raise CredExpired("WorkBuddy 桌面端凭据已过期，请在桌面端刷新登录后再试")
            return dcred["accessToken"], cred
        if cfg.get("desktop_sync", True):
            # 绝不能在这里回落去刷新 credentials.json：那是同一账号的旧链。
            raise CredExpired("暂时读不到 WorkBuddy 桌面端登录态；只读镜像模式不会自行刷新令牌")
        cred = load(path)
        if cred.get("source") == "workbuddy-desktop":
            raise CredExpired(
                "镜像凭据只读：不能用于独立刷新。请开启桌面只读镜像，"
                "或用 python main.py login 另行取得独立授权")
        now = time.time()
        expired = not cred.get("expiresAt") or int(cred["expiresAt"]) <= now + margin
        interval = float(cfg.get("refresh_interval_sec") or 0)
        lead = float(cfg.get("refresh_lead_sec") or 0)
        try:
            age = now - os.path.getmtime(path)
        except OSError:
            age = 0
        exp = int(cred.get("expiresAt") or 0)
        near_expiry = lead > 0 and exp > 0 and exp - now <= lead
        # Match the official plugin: do not rotate on every request or at a
        # short fixed interval. Keep the long-lived access token and refresh
        # only when it is actually near expiry (or when forced after a 401).
        if force or expired or near_expiry or (interval > 0 and age >= interval):
            cred = refresh(cfg, path, cred)
        return cred["accessToken"], cred


def refresh_if_needed_token(cfg, path, bad_token=None):
    """收到 401 后调用。

    只读镜像模式：只等 WorkBuddy 桌面端自己换好 .info 后重新读取。
    桥永远不 refresh 桌面端的令牌；独立授权模式才沿用刷新逻辑。
    """
    with _REFRESH_LOCK:
        dcred = desktop_sync(cfg)
        if dcred:
            cred = _adopt_desktop(cfg, path, dcred)
            if bad_token and dcred["accessToken"] != bad_token:
                return dcred["accessToken"], cred
            raise CredExpired("WorkBuddy 桌面端凭据未被接受，请在桌面端确认登录状态后再试")
        if cfg.get("desktop_sync", True):
            raise CredExpired("暂时读不到 WorkBuddy 桌面端登录态；只读镜像模式不会自行刷新令牌")
        cred = load(path)
        if cred.get("source") == "workbuddy-desktop":
            raise CredExpired(
                "镜像凭据只读：不能用于独立刷新。请开启桌面只读镜像，"
                "或用 python main.py login 另行取得独立授权")
        if bad_token and cred.get("accessToken") and cred["accessToken"] != bad_token:
            return cred["accessToken"], cred
        cred = refresh(cfg, path, cred)
        return cred["accessToken"], cred
