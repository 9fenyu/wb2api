"""wb2api 命令行入口：serve / login / import-login / doctor / models / chat。

用法（Python 3.10+，只用标准库）：
  python main.py serve           起本地桥（127.0.0.1:8795）
  python main.py login           走授权链接登录，成功后写 credentials.json
  python main.py import-login <login_token.json>   把已拿到的令牌变成正式凭证
  python main.py doctor          自检（凭证、服务、模型数）
  python main.py models          打印 /v1/models
  python main.py chat <模型> [提示词]   测一次非流式对话
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import creds

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass


def load_config():
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as fh:
        return json.load(fh)


def cred_path(cfg):
    return cfg.get("credentials") or os.path.join(
        os.path.expanduser("~"), ".wb2api", "credentials.json")


def _auth_headers(cfg):
    origin = cfg.get("origin") or "https://www.codebuddy.cn"
    return {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": cfg.get("user_agent") or "WorkBuddy/5.11.3",
        "Origin": origin,
        "Referer": origin + "/",
    }


def _is_ide_profile(cfg, cred=None):
    return (str((cred or {}).get("platform") or "").lower() == "ide"
            or str(cfg.get("auth_profile") or "").lower() == "ide")


def _ide_headers(cfg, poll=False):
    """Match CodeBuddy IDE's plugin login flow (the grant used by our-free-model)."""
    headers = {
        "User-Agent": cfg.get("ide_user_agent") or "CodeBuddyIDE/1.106.1",
        "Content-Type": "application/json",
    }
    if poll:
        headers["X-No-Authorization"] = "true"
    else:
        headers.update({
            "X-Domain": cfg.get("domain") or "copilot.tencent.com",
            "X-No-Authorization": "true",
            "X-No-User-Id": "true",
            "X-No-Enterprise-Id": "true",
            "X-No-Department-Info": "true",
        })
    return headers


def _json_call(url, method="GET", headers=None, data=None, timeout=30):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def build_cred(cfg, access, refresh, expires, uid="", nickname="", domain=None, platform=None):
    if not uid:
        claims = creds._jwt_claims(access)
        uid = str(claims.get("uid") or claims.get("sub") or claims.get("user_id") or "")
    exp = creds.normalize_epoch(expires)
    if not exp:
        exp = int(creds._jwt_claims(access).get("exp") or 0)
    if not platform:
        platform = "ide" if _is_ide_profile(cfg) else "CLI"
    return {
        "realm": cfg.get("realm") or "cn",
        "uid": uid,
        "nickname": nickname,
        "domain": domain or cfg.get("domain") or "copilot.tencent.com",
        "accessToken": access,
        "refreshToken": refresh or "",
        "expiresAt": exp,
        "platform": platform,
    }


def _fetch_profile(access, timeout=15):
    """网页控制台账号资料 -> (uid, nickname)（hub: wb_accounts.fetch_account_profile）。"""
    url = "https://www.workbuddy.cn/console/account"
    headers = {
        "Authorization": "Bearer " + access,
        "Accept": "application/json, text/plain, */*",
        "x-client-platform": "web",
        "Origin": "https://www.workbuddy.cn",
        "Referer": "https://www.workbuddy.cn/profile/account-settings",
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36 Edg/140.0.0.0"),
    }
    try:
        data = _json_call(url, "GET", headers, timeout=timeout)
    except Exception as exc:
        print("取账号信息失败（不影响使用）：%s" % exc)
        return "", ""
    payload = data.get("data") if isinstance(data.get("data"), dict) else data
    uid = str(payload.get("uid") or "")
    nickname = payload.get("nickname")
    return uid, nickname.strip() if isinstance(nickname, str) else ""


def cmd_login(cfg):
    base = cfg["base_url"].rstrip("/")
    ide = _is_ide_profile(cfg)
    platform = "ide" if ide else "CLI"
    h = _ide_headers(cfg) if ide else _auth_headers(cfg)
    h_poll = _ide_headers(cfg, poll=True) if ide else h
    try:
        state_payload = _json_call(
            base + "/v2/plugin/auth/state?platform=" + urllib.parse.quote(platform), "POST", h, b"{}")
    except urllib.error.HTTPError as exc:
        print("发起登录失败 HTTP %s: %s" % (exc.code, exc.read().decode("utf-8", "replace")[:400]))
        return 1
    data = state_payload.get("data") or {}
    state = data.get("state")
    auth_url = data.get("authUrl")
    if not state or not auth_url:
        print("发起登录的响应不对：%s" % json.dumps(state_payload, ensure_ascii=False)[:400])
        return 1
    print("在浏览器打开下面这个链接，用 WorkBuddy 账号确认（10 分钟内有效）：")
    print(auth_url)
    print("等待授权……（Ctrl+C 可退出）")
    deadline = time.time() + 600
    while time.time() < deadline:
        try:
            payload = _json_call(
                base + "/v2/plugin/auth/token?state=" + urllib.parse.quote(state), "GET", h_poll)
        except Exception as exc:
            print("轮询出错（继续等）：%s" % exc)
            time.sleep(3)
            continue
        code = payload.get("code")
        if code == 11217:
            time.sleep(2)
            continue
        if code != 0:
            print("授权返回 code=%s msg=%s（继续等）" % (code, payload.get("msg")))
            time.sleep(3)
            continue
        d = payload.get("data") or {}
        access = d.get("accessToken")
        if not access:
            time.sleep(2)
            continue
        uid, nickname = _fetch_profile(access)
        cred = build_cred(cfg, access, d.get("refreshToken") or "", d.get("expiresAt"),
                          uid=uid, nickname=nickname, domain=d.get("domain"))
        if not cred["nickname"]:
            try:
                old = creds.load(cred_path(cfg))
                if old.get("uid") == cred["uid"] and old.get("nickname"):
                    cred["nickname"] = old["nickname"]
            except Exception:
                pass
        creds.save(cred_path(cfg), cred)
        print("登录成功：uid=%s 昵称=%s 平台=%s 令牌到期=%s" % (
            cred["uid"], cred["nickname"], cred.get("platform"),
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cred["expiresAt"]))))
        print("凭证已写入 %s（权限已收紧）" % cred_path(cfg))
        return 0
    print("等了 10 分钟还没确认，重新运行 python main.py login")
    return 1


def cmd_import(cfg, src):
    with open(src, encoding="utf-8") as fh:
        obj = json.load(fh)
    data = obj.get("data") or obj
    access = data.get("accessToken")
    if not access:
        print("文件里没有 accessToken：%s" % src)
        return 1
    uid, nickname = _fetch_profile(access)
    cred = build_cred(cfg, access, data.get("refreshToken") or "", data.get("expiresAt"),
                      uid=uid or str(data.get("uid") or ""), nickname=nickname)
    creds.save(cred_path(cfg), cred)
    print("已写入正式凭证：uid=%s 昵称=%s 到期=%s" % (
        cred["uid"], cred["nickname"],
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cred["expiresAt"]))))
    return 0


def cmd_doctor(cfg):
    path = cred_path(cfg)
    print("凭证文件：%s（%s）" % (path, "存在" if os.path.exists(path) else "不存在"))
    if os.path.exists(path):
        try:
            cred = creds.load(path)
            exp = int(cred.get("expiresAt") or 0)
            print("账号：uid=%s 昵称=%s" % (cred.get("uid"), cred.get("nickname")))
            print("登录方式：%s" % cred.get("platform"))
            print("令牌到期：%s（还剩 %.1f 天）" % (
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(exp)),
                (exp - time.time()) / 86400.0))
            print("有 refreshToken：%s" % bool(cred.get("refreshToken")))
        except Exception as exc:
            print("凭证读取失败：%s" % exc)
    url = "http://%s:%d/healthz" % (cfg.get("host") or "127.0.0.1", int(cfg.get("port") or 8795))
    try:
        print("服务健康：%s" % json.dumps(_json_call(url, timeout=5), ensure_ascii=False))
        models = _json_call("http://%s:%d/v1/models" % (cfg.get("host") or "127.0.0.1", int(cfg.get("port") or 8795)),
                            headers={"Authorization": "Bearer " + str(cfg.get("client_key") or "")}, timeout=30)
        print("模型数：%d" % len(models.get("data") or []))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:200]
        print("模型列表暂不可用：HTTP %s %s" % (exc.code, detail))
    except Exception as exc:
        print("服务未起或异常：%s" % exc)
    return 0


def cmd_models(cfg):
    base = "http://%s:%d" % (cfg.get("host") or "127.0.0.1", int(cfg.get("port") or 8795))
    try:
        models = _json_call(base + "/v1/models",
                            headers={"Authorization": "Bearer " + str(cfg.get("client_key") or "")}, timeout=60)
    except urllib.error.HTTPError as exc:
        print("HTTP %s: %s" % (exc.code, exc.read().decode("utf-8", "replace")[:400]))
        return 1
    for item in models.get("data") or []:
        print(item.get("id"))
    return 0


def cmd_chat(cfg, model, prompt):
    base = "http://%s:%d" % (cfg.get("host") or "127.0.0.1", int(cfg.get("port") or 8795))
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
    }, ensure_ascii=False).encode("utf-8")
    try:
        result = _json_call(base + "/v1/chat/completions", "POST",
                            {"Authorization": "Bearer " + str(cfg.get("client_key") or ""),
                             "Content-Type": "application/json"},
                            body, timeout=120)
    except urllib.error.HTTPError as exc:
        print("HTTP %s: %s" % (exc.code, exc.read().decode("utf-8", "replace")[:600]))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2)[:3000])
    return 0


def cmd_init(cfg):
    """初始化 ~/.wb2api 目录并收紧权限。"""
    path = cred_path(cfg)
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    creds._tighten(directory, is_dir=True)
    print("已准备 %s（权限仅当前用户）" % directory)
    return 0


def main(argv):
    cfg = load_config()
    cmd = argv[1] if len(argv) > 1 else "serve"
    if cmd == "serve":
        import server
        server.main()
        return 0
    if cmd == "login":
        return cmd_login(cfg)
    if cmd == "import-login":
        if len(argv) < 3:
            print("用法：python main.py import-login <login_token.json>")
            return 1
        return cmd_import(cfg, argv[2])
    if cmd == "init":
        return cmd_init(cfg)
    if cmd == "doctor":
        return cmd_doctor(cfg)
    if cmd == "models":
        return cmd_models(cfg)
    if cmd == "chat":
        if len(argv) < 3:
            print("用法：python main.py chat <模型> [提示词]")
            return 1
        prompt = argv[3] if len(argv) > 3 else "你好，用一句话介绍你自己。"
        return cmd_chat(cfg, argv[2], prompt)
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
