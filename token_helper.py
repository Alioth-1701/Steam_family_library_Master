#!/usr/bin/env python3
"""Windows 本地 Steam access token 获取、家庭库接口验证与 GitHub Secret 更新工具。"""

import argparse
import base64
import json
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PROFILE_DIR = BASE_DIR / "steam_profile"
TOKEN_PATH = BASE_DIR / "token.txt"
CONFIG_PATH = BASE_DIR / "local_config.json"

FAMILY_MANAGEMENT_URL = "https://store.steampowered.com/account/familymanagement"
STEAM_LOGIN_URL = "https://store.steampowered.com/login/"
ASYNC_CONFIG_URL = "https://store.steampowered.com/pointssummary/ajaxgetasyncconfig"
API_BASE = "https://api.steampowered.com"
FAMILY_GROUP_ENDPOINT = "IFamilyGroupsService/GetFamilyGroupForUser/v1"
SHARED_LIBRARY_ENDPOINT = "IFamilyGroupsService/GetSharedLibraryApps/v1"
SECRET_NAME = "STEAM_WEBAPI_TOKEN"
DEFAULT_CONFIG = {
    "auto_upload": True,
    "trigger_workflow_after_upload": True,
    "workflow_name": "update.yml",
}

BROWSER_TIMEOUT_MS = 60_000
API_TIMEOUT_SECONDS = 30
GH_TIMEOUT_SECONDS = 45
MIN_REMAINING_SECONDS = 600


class HelperError(Exception):
    """可直接展示给用户的错误。"""


class NetworkError(HelperError):
    pass


class SteamNotLoggedIn(HelperError):
    pass


class CookieMissingError(HelperError):
    pass


class CookieTokenError(HelperError):
    pass


class PageStructureError(HelperError):
    pass


class TokenValidationError(HelperError):
    pass


class TokenExpiredError(TokenValidationError):
    pass


class ApiVerificationError(HelperError):
    pass


class ApiAuthError(ApiVerificationError):
    pass


class ApiNetworkError(NetworkError, ApiVerificationError):
    pass


class ApiResponseError(ApiVerificationError):
    pass


class ApiEmptyDataError(ApiVerificationError):
    pass


def log(message):
    print(message, flush=True)


def mask_secret(value):
    """日志最多显示前后各 4 位。"""
    if not value:
        return "<空>"
    text = str(value)
    if len(text) <= 8:
        return "*" * len(text)
    return f"{text[:4]}…{text[-4:]}"


def mask_token(token):
    return mask_secret(token)


def hide_token(text, token):
    return (text or "").replace(token, "<token 已隐藏>") if token else (text or "")


def load_config():
    config = dict(DEFAULT_CONFIG)
    if not CONFIG_PATH.exists():
        return config
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            user_config = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise HelperError(f"读取 local_config.json 失败：{e}。请检查 JSON 格式。")
    if not isinstance(user_config, dict):
        raise HelperError("local_config.json 顶层必须是 JSON 对象。")
    for key in DEFAULT_CONFIG:
        if key in user_config:
            config[key] = user_config[key]
    if not isinstance(config["auto_upload"], bool) or not isinstance(
        config["trigger_workflow_after_upload"], bool
    ):
        raise HelperError("auto_upload 和 trigger_workflow_after_upload 必须是 true 或 false。")
    if not isinstance(config["workflow_name"], str) or not config["workflow_name"].strip():
        raise HelperError("workflow_name 必须是非空字符串，例如 update.yml。")
    return config


def parse_jwt(token):
    """返回 (steamid, exp, payload, error)。格式不支持时 error 以「格式不支持」开头。"""
    parts = (token or "").split(".")
    if len(parts) != 3:
        return None, None, None, "格式不支持：不是三段 JWT。"
    try:
        encoded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(encoded))
    except Exception as e:
        return None, None, None, f"格式不支持：JWT payload 无法解析（{type(e).__name__}）。"
    if not isinstance(payload, dict):
        return None, None, None, "格式不支持：JWT payload 不是 JSON 对象。"
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool):
        return None, None, payload, "Token 校验失败：payload 中没有有效的 exp 过期时间。"
    steamid = payload.get("sub")
    if steamid is None or not str(steamid).strip():
        return None, exp, payload, "Token 校验失败：payload 中没有 sub（SteamID）。"
    return str(steamid).strip(), exp, payload, None


def validate_token(token):
    """校验三段 JWT、payload、SteamID、exp，并保留至少 10 分钟有效期。"""
    token = (token or "").strip()
    if not token:
        raise TokenValidationError("Cookie 中未找到有效 Token：提取结果为空。")
    steamid, exp, payload, error = parse_jwt(token)
    if error:
        if error.startswith("格式不支持"):
            raise TokenValidationError(f"{error} 不继续上传。")
        raise TokenValidationError(error)

    now = time.time()
    expires_at = datetime.fromtimestamp(exp, tz=timezone.utc)
    if exp <= now:
        raise TokenExpiredError(
            f"Token 已过期（过期时间 {expires_at:%Y-%m-%d %H:%M:%S} UTC），判定不可用。"
        )
    remaining = exp - now
    if remaining < MIN_REMAINING_SECONDS:
        raise TokenExpiredError(
            f"Token 距过期不足 10 分钟（剩余约 {int(remaining // 60)} 分钟，"
            f"有效期至 {expires_at:%Y-%m-%d %H:%M:%S} UTC），判定不可用。"
        )
    log(
        f"Token 校验通过：{mask_token(token)}，"
        f"SteamID {mask_secret(steamid)}，有效期至 {expires_at:%Y-%m-%d %H:%M:%S} UTC。"
    )
    return {"steamid": steamid, "exp": exp, "payload": payload}


def save_token(token):
    temp_path = TOKEN_PATH.with_name("token.txt.tmp")
    try:
        temp_path.write_text(token, encoding="utf-8")
        temp_path.replace(TOKEN_PATH)
    except OSError as e:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise HelperError(f"保存 token.txt 失败：{e}")
    log(f"Token 已保存到 {TOKEN_PATH}（内容不会打印到日志）。")


def copy_to_clipboard(token):
    """优先使用 Windows 剪贴板 API；tkinter 不可用时尝试 PowerShell。"""
    errors = []
    try:
        import tkinter

        root = tkinter.Tk()
        root.withdraw()
        root.clipboard_clear()
        root.clipboard_append(token)
        root.update()
        root.destroy()
        return True
    except Exception as e:
        errors.append(f"tkinter: {type(e).__name__}")
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", "$input | Set-Clipboard"],
            input=token,
            text=True,
            capture_output=True,
            timeout=15,
            check=True,
        )
        return True
    except Exception as e:
        errors.append(f"PowerShell: {type(e).__name__}")
    log(f"复制到剪贴板失败（{'；'.join(errors)}），请从 token.txt 手动复制。")
    return False


def show_manual_upload(token):
    if copy_to_clipboard(token):
        log("Token 已复制到 Windows 剪贴板。")
    log("请打开 GitHub 仓库 → Settings → Secrets and variables → Actions，")
    log(f"找到并更新 {SECRET_NAME}，粘贴剪贴板内容后保存。")
    log("自动上传未完成或已跳过；本地 token.txt 已保留，旧 Secret 未被清空，旧网站数据不受影响。")


def extract_access_token_from_cookie(cookie_value):
    """从 steamLoginSecure 的「steamid||access_token」格式中取第一个 || 之后的部分。"""
    value = (cookie_value or "").strip()
    if not value:
        raise CookieTokenError("Cookie 中未找到有效 Token：steamLoginSecure 值为空。")
    separator = "||"
    if separator not in value:
        decoded = urllib.parse.unquote(value)
        if separator not in decoded and "%7c%7c" in decoded.lower():
            decoded = urllib.parse.unquote(decoded)
        value = decoded
    if separator not in value:
        raise CookieTokenError(
            "Cookie 中未找到有效 Token：steamLoginSecure 缺少 '||' 分隔符"
            "（也检查了 URL 编码形式 %7C%7C），不会把整个 Cookie 当作 Token。"
        )
    token = value.split(separator, 1)[1].strip()
    if not token:
        raise CookieTokenError("Cookie 中未找到有效 Token：'||' 之后的部分为空。")
    return token


def read_access_token_from_context(context):
    cookies = context.cookies("https://store.steampowered.com")
    matches = [
        c
        for c in cookies
        if c.get("name") == "steamLoginSecure"
        and (c.get("domain") or "").lstrip(".") == "store.steampowered.com"
    ]
    if not matches:
        raise CookieMissingError("找不到 store.steampowered.com 域的 steamLoginSecure Cookie。")
    for cookie in matches:
        if (cookie.get("value") or "").strip():
            token = extract_access_token_from_cookie(cookie["value"])
            log(f"已从 steamLoginSecure Cookie 提取 access token：{mask_token(token)}。")
            return token
    raise CookieTokenError("Cookie 中未找到有效 Token：steamLoginSecure 值为空。")


def looks_like_login_page(page, body=""):
    url = (getattr(page, "url", "") or "").lower()
    path = urllib.parse.urlparse(url).path.lower()
    if "login.steampowered.com" in url or path.startswith("/login"):
        return True
    text = (body or "").lower()
    if "<title>sign in" in text or "login.steampowered.com" in text:
        return True
    try:
        title = (page.title() or "").strip().lower()
    except Exception:
        title = ""
    return title in ("sign in", "登录")


def _import_playwright():
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise HelperError(
            "未安装 Playwright。请先执行：py -m pip install -r requirements.txt，"
            "再执行：py -m playwright install chromium"
        )
    return sync_playwright, PlaywrightError


def _launch_profile(p, headless, PlaywrightError):
    try:
        return p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=headless,
            viewport={"width": 1100, "height": 800},
        )
    except PlaywrightError as e:
        message = str(e)
        if "Executable doesn't exist" in message or "playwright install" in message.lower():
            raise HelperError("Chromium 尚未安装。请执行：py -m playwright install chromium")
        raise HelperError(
            f"启动或操作 Chromium 失败（{type(e).__name__}）。"
            "请关闭残留的自动化浏览器窗口后重试，并检查网络。"
        )


def _goto_page(page, url, error_cls=NetworkError):
    try:
        return page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=BROWSER_TIMEOUT_MS,
        )
    except Exception as e:
        raise error_cls(
            f"访问 Steam 页面失败（{type(e).__name__}）。请检查网络，稍后或明天再运行。"
        )


def wait_for_manual_login(page):
    log("当前是助手的独立浏览器，请在这里登录 Steam（不会读取你平时 Chrome 的登录状态）。")
    log("请在该 Chromium 窗口中完成登录（含必要的验证码/手机确认）。")
    while True:
        try:
            input("登录完成后回到这里按回车，程序将继续读取 Cookie：")
        except EOFError:
            raise SteamNotLoggedIn(
                "助手独立浏览器需要登录，但当前运行方式没有可输入的控制台。"
                "请在终端手动运行一次 token_helper.py 完成登录。"
            )
        _goto_page(page, FAMILY_MANAGEMENT_URL)
        if not looks_like_login_page(page):
            log("已检测到 Steam 登录完成。")
            return
        log("尚未检测到登录完成，请确认已在打开的 Chromium 窗口中登录 Steam。")


def fetch_cookie_token_from_browser(headless, manual_login):
    """在项目独立持久化浏览器中访问家庭管理页，读取 steamLoginSecure Cookie。"""
    sync_playwright, PlaywrightError = _import_playwright()
    try:
        with sync_playwright() as p:
            context = _launch_profile(p, headless, PlaywrightError)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                response = _goto_page(page, FAMILY_MANAGEMENT_URL)
                if response is None:
                    raise PageStructureError("访问 Steam 家庭管理页面失败：请求没有返回响应。")
                if looks_like_login_page(page):
                    if not manual_login:
                        raise SteamNotLoggedIn(
                            "助手独立浏览器未登录 Steam，或登录状态已失效。"
                        )
                    wait_for_manual_login(page)
                    _goto_page(page, FAMILY_MANAGEMENT_URL)
                    if looks_like_login_page(page):
                        raise SteamNotLoggedIn("仍未检测到 Steam 登录完成。")
                return read_access_token_from_context(context)
            finally:
                context.close()
    except HelperError:
        raise
    except PlaywrightError as e:
        raise HelperError(
            f"Chromium 操作失败（{type(e).__name__}）。"
            "请关闭残留的自动化浏览器窗口后重试，并检查网络。"
        )


def request_webapi_token(page):
    """可选回退：访问 Steam 的 ajax 配置接口并提取 webapi_token。"""
    try:
        response = page.goto(
            ASYNC_CONFIG_URL,
            wait_until="domcontentloaded",
            timeout=BROWSER_TIMEOUT_MS,
        )
        if response is None:
            raise PageStructureError("页面结构变化或访问失败：Steam 请求没有返回响应。")
        body = response.text()
    except PageStructureError:
        raise
    except Exception as e:
        raise NetworkError(
            f"访问 Steam 配置页面失败（{type(e).__name__}）。请检查网络，稍后或明天再运行。"
        )

    if response.status in (401, 403) or looks_like_login_page(page, body):
        raise SteamNotLoggedIn("Steam 未登录或登录状态已失效，需要重新登录。")
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        if looks_like_login_page(page, body):
            raise SteamNotLoggedIn("Steam 未登录或登录状态已失效，需要重新登录。")
        raise PageStructureError(
            f"页面结构变化：Steam 返回的不是 JSON（HTTP {response.status}），"
            "未找到可用的 webapi_token。"
        )
    if not isinstance(data, dict):
        raise PageStructureError("页面结构变化：Steam 返回的 JSON 顶层不是对象。")
    if data.get("success") is False:
        raise SteamNotLoggedIn("Steam 未登录或登录状态已失效，需要重新登录。")
    token = data.get("webapi_token")
    if not isinstance(token, str) or not token.strip():
        nested_data = data.get("data")
        if isinstance(nested_data, dict):
            token = nested_data.get("webapi_token")
    if not isinstance(token, str) or not token.strip():
        raise PageStructureError(
            "页面结构变化：JSON 中找不到非空的 webapi_token 字段，请检查 Steam 接口是否调整。"
        )
    token = token.strip()
    log(f"已从旧入口 ajaxgetasyncconfig 提取 webapi_token：{mask_token(token)}。")
    return token


def fetch_legacy_token_from_browser(headless, manual_login):
    sync_playwright, PlaywrightError = _import_playwright()
    try:
        with sync_playwright() as p:
            context = _launch_profile(p, headless, PlaywrightError)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                if manual_login:
                    _goto_page(page, STEAM_LOGIN_URL)
                    wait_for_manual_login(page)
                return request_webapi_token(page)
            finally:
                context.close()
    except HelperError:
        raise
    except PlaywrightError as e:
        raise HelperError(
            f"Chromium 操作失败（{type(e).__name__}）。"
            "请关闭残留的自动化浏览器窗口后重试，并检查网络。"
        )


def get_cookie_token_from_steam():
    """默认路线：优先无界面读取 Cookie；首次或登录失效时打开有界面浏览器。"""
    first_run = not PROFILE_DIR.exists()
    if first_run:
        log("首次运行：将打开项目独立 Chromium，登录状态只保存在 steam_profile/。")
        return fetch_cookie_token_from_browser(headless=False, manual_login=True)
    try:
        return fetch_cookie_token_from_browser(headless=True, manual_login=False)
    except SteamNotLoggedIn:
        log("检测到助手独立浏览器中的 Steam 登录失效，将打开有界面 Chromium 供你重新登录。")
        return fetch_cookie_token_from_browser(headless=False, manual_login=True)


def get_legacy_token_from_steam():
    """旧入口可选回退：同样只使用项目独立 steam_profile/。"""
    first_run = not PROFILE_DIR.exists()
    if first_run:
        log("首次运行：将打开项目独立 Chromium，登录状态只保存在 steam_profile/。")
        return fetch_legacy_token_from_browser(headless=False, manual_login=True)
    try:
        return fetch_legacy_token_from_browser(headless=True, manual_login=False)
    except SteamNotLoggedIn:
        log("检测到 Steam 登录失效，将打开有界面 Chromium 供你重新登录。")
        return fetch_legacy_token_from_browser(headless=False, manual_login=True)


def api_get(endpoint, params, token):
    """调用 Steam Web API GET 接口并返回 response 对象。"""
    url = f"{API_BASE}/{endpoint}/?" + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(
        url, headers={"User-Agent": "steam-family-dashboard/1.0"}
    )
    try:
        with urllib.request.urlopen(req, timeout=API_TIMEOUT_SECONDS) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise ApiAuthError(
                f"{endpoint} 返回 HTTP {e.code}：Cookie Token 不受家庭库接口支持（鉴权失败）。"
            )
        raise ApiResponseError(f"{endpoint} 返回 HTTP {e.code}（非鉴权错误）。")
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        raise ApiNetworkError(f"无法连接 Steam API（{endpoint}）：{reason}")
    except (TimeoutError, OSError) as e:
        raise ApiNetworkError(
            f"请求 Steam API 超时或网络异常（{endpoint}）：{type(e).__name__}"
        )
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        raise ApiResponseError(f"{endpoint} 响应不是 JSON，接口响应结构可能已变化。")
    if not isinstance(payload, dict) or not isinstance(payload.get("response"), dict):
        raise ApiResponseError(
            f"{endpoint} 响应缺少 response 对象，接口响应结构可能已变化。"
        )
    return payload["response"]


def verify_family_api(token, steamid):
    """按 cloud_update 当前参数与字段映射实测两个家庭库接口。"""
    log("开始实测家庭库接口（GetFamilyGroupForUser + GetSharedLibraryApps）……")
    family = api_get(
        FAMILY_GROUP_ENDPOINT,
        {
            "access_token": token,
            "steamid": steamid,
            "include_family_group_response": "true",
        },
        token,
    )
    if "family_groupid" not in family and "is_not_member_of_any_group" not in family:
        raise ApiResponseError(
            "GetFamilyGroupForUser 响应结构发生变化："
            "缺少 family_groupid 和 is_not_member_of_any_group 字段。"
        )
    group_id = family.get("family_groupid")
    if family.get("is_not_member_of_any_group") or not group_id or str(group_id) in ("0", "None"):
        raise ApiEmptyDataError(
            "接口返回成功，但账号确实没有 Steam 家庭组"
            "（is_not_member_of_any_group 为真或 family_groupid 为空）。"
        )
    group = family.get("family_group")
    if group is None:
        group = {}
    if not isinstance(group, dict):
        raise ApiResponseError(
            "GetFamilyGroupForUser 响应结构发生变化：family_group 不是对象。"
        )
    members = group.get("members", [])
    if not isinstance(members, list):
        raise ApiResponseError(
            "GetFamilyGroupForUser 响应结构发生变化：members 不是数组。"
        )
    log(f"家庭组接口验证通过：{len(members)} 名成员。")

    library = api_get(
        SHARED_LIBRARY_ENDPOINT,
        {
            "access_token": token,
            "family_groupid": group_id,
            "include_own": "true",
            "include_excluded": "true",
            "include_free": "false",
            "include_non_games": "false",
            "language": "english",
        },
        token,
    )
    if "apps" not in library:
        raise ApiResponseError(
            "GetSharedLibraryApps 响应结构发生变化：缺少 apps 字段。"
        )
    apps = library.get("apps")
    if not isinstance(apps, list):
        raise ApiResponseError(
            "GetSharedLibraryApps 响应结构发生变化：apps 不是数组。"
        )
    if not apps:
        raise ApiEmptyDataError(
            "接口返回成功，但共享库返回 0 款应用"
            "（可能是该家庭组确实没有可共享游戏，或响应筛选条件变化）。"
        )

    playable_count = 0
    own_count = 0
    for app in apps:
        if not isinstance(app, dict) or "appid" not in app:
            raise ApiResponseError(
                "GetSharedLibraryApps 响应结构发生变化：apps 条目缺少 appid。"
            )
        reason = app.get("exclude_reason", 0)
        if reason == 0:
            playable_count += 1
        owners = app.get("owner_steamids") or []
        if isinstance(owners, list) and str(steamid) in {str(o) for o in owners}:
            own_count += 1
    if playable_count > len(apps) or own_count > len(apps):
        raise ApiResponseError("GetSharedLibraryApps 字段映射异常。")
    log(
        f"共享库接口验证通过：共 {len(apps)} 款应用"
        f"（可玩 {playable_count} 款，账号拥有 {own_count} 款）。"
    )
    log("家庭库接口实测通过：Cookie Token 可继续用于现有 Web API。")
    return {"members": len(members), "games": len(apps)}


class GhError(Exception):
    def __init__(self, kind, detail=""):
        super().__init__(detail)
        self.kind = kind
        self.detail = detail


def classify_gh_output(output):
    text = output.lower()
    if any(x in text for x in (
        "not logged", "authentication", "unauthorized", "forbidden", "401", "403",
    )):
        return "auth"
    if any(x in text for x in (
        "could not resolve", "no such host", "dial tcp", "timeout", "timed out",
        "connection refused", "connection reset", "tls handshake", "i/o timeout",
        "network", "connect", "proxy", "eof",
    )):
        return "network"
    return "unknown"


def run_gh(gh_path, args, token):
    try:
        result = subprocess.run(
            [gh_path, *args],
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GH_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise GhError("network", "命令执行超时")
    except OSError as e:
        raise GhError("missing", str(e))
    if result.returncode != 0:
        output = hide_token(f"{result.stdout}\n{result.stderr}".strip(), token)
        raise GhError(classify_gh_output(output), output[:500])
    return result


def show_gh_failure(error):
    if error.kind == "network":
        log("GitHub 网络不可用或请求超时，未确认 Secret 是否更新；不会反复重试。")
    elif error.kind == "auth":
        log("gh 未登录或没有当前仓库的 Secret 权限。可执行 gh auth login 后重试。")
    elif error.kind == "missing":
        log("gh 无法启动。可安装后执行 gh auth login。")
    else:
        log("gh 更新 Secret 失败，原因无法自动分类。")
    if error.detail:
        log(f"gh 返回信息（已脱敏）：{error.detail}")


def upload_secret_and_trigger(token, config):
    gh_path = shutil.which("gh")
    if not gh_path:
        log("未检测到 GitHub CLI（gh）。可用 winget install GitHub.cli 安装，并执行 gh auth login。")
        show_manual_upload(token)
        return

    try:
        run_gh(gh_path, ["auth", "status"], token)
    except GhError as e:
        show_gh_failure(e)
        show_manual_upload(token)
        return

    try:
        run_gh(gh_path, ["secret", "set", SECRET_NAME, "--body", token], token)
    except GhError as e:
        show_gh_failure(e)
        show_manual_upload(token)
        return

    log(f"GitHub Secret {SECRET_NAME} 更新成功。")
    if not config["trigger_workflow_after_upload"]:
        log("按 local_config.json 配置，不立即触发 Workflow；将等待下一次定时运行。")
        return

    workflow_name = config["workflow_name"].strip()
    try:
        run_gh(gh_path, ["workflow", "run", workflow_name], token)
    except GhError as e:
        show_gh_failure(e)
        log(f"Secret 已成功更新，仅立即触发失败。可在 Actions 页面手动 Run workflow：{workflow_name}。")
        log("不触发也不会影响现有网站；本地 token.txt 已保留。")
        return
    log(f"已请求触发 Workflow：{workflow_name}。请稍后到 GitHub Actions 查看结果。")


def classify_failure(error):
    if isinstance(error, SteamNotLoggedIn):
        return "助手独立浏览器未登录"
    if isinstance(error, CookieMissingError):
        return "找不到 steamLoginSecure"
    if isinstance(error, CookieTokenError):
        return "Cookie 中未找到有效 Token"
    if isinstance(error, TokenValidationError):
        return "Token 格式或有效期不通过"
    if isinstance(error, ApiAuthError):
        return "Token 有效但家庭库接口返回 401/403"
    if isinstance(error, NetworkError):
        return "其他网络错误"
    if isinstance(error, ApiEmptyDataError):
        return "账号确实没有家庭组，或共享库为 0（接口结构正常）"
    if isinstance(error, ApiResponseError):
        return "接口响应结构发生变化"
    if isinstance(error, PageStructureError):
        return "页面或接口响应结构发生变化"
    return "其他错误"


def print_failure_summary(error, token, cookie_route):
    detail = hide_token(str(error), token)
    log(f"错误：{detail}")
    if not cookie_route:
        log("旧入口回退失败；未上传 GitHub Secret，未修改 update.yml，未删除旧数据。")
        return
    log("")
    log("【Cookie Token 路线验证失败】")
    log(f"原因分类：{classify_failure(error)}")
    log(f"详细原因：{detail}")
    log("未上传 GitHub Secret，未修改 update.yml，未删除旧数据。")
    log("Cookie Token 路线未通过，需要评估 /um/ 接口迁移")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="获取 Steam access token，实测家庭库接口后更新 GitHub Secret。"
    )
    parser.add_argument(
        "--legacy-ajax",
        action="store_true",
        help="可选回退：改用旧版 pointssummary/ajaxgetasyncconfig 入口获取 webapi_token。",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    token = ""
    cookie_route = not args.legacy_ajax
    try:
        config = load_config()
        if args.legacy_ajax:
            log("使用旧入口回退：pointssummary/ajaxgetasyncconfig（默认路线为 Cookie 提取）。")
            token = get_legacy_token_from_steam()
        else:
            token = get_cookie_token_from_steam()
        identity = validate_token(token)
        verify_family_api(token, identity["steamid"])
        save_token(token)
        if config["auto_upload"]:
            upload_secret_and_trigger(token, config)
        else:
            log("auto_upload=false，按配置跳过 gh 上传。")
            show_manual_upload(token)
        return 0
    except HelperError as e:
        print_failure_summary(e, token, cookie_route)
        return 1
    except KeyboardInterrupt:
        log("用户中止操作；已有 token.txt、GitHub Secret 和网站均不受影响。")
        return 1
    except Exception as e:
        error = HelperError(
            hide_token(f"发生未预期错误（{type(e).__name__}）：{e}", token)
        )
        print_failure_summary(error, token, cookie_route)
        return 1


if __name__ == "__main__":
    sys.exit(main())
