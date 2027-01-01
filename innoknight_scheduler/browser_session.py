from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

from .automation import AutomationConfig, run_daily_workflow
from .client import InnoKnightClient, InnoKnightSession

LOGIN_URL = "https://iot.innoknight.com/#/"
DEFAULT_CDP_PORT = 9224
DEFAULT_PROFILE_DIR = "/tmp/chrome-innoknight-cron"


def default_chrome_path(platform_name: str | None = None) -> str:
    """Return the native Chrome path for Linux or macOS."""

    platform_name = platform_name or sys.platform
    if platform_name.startswith("darwin"):
        return "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    # GitHub Actions Ubuntu runner 預裝 Google Chrome；正式路徑也可由
    # INNOKNIGHT_CHROME_PATH 覆寫（workflow 內用 setup-chrome 的輸出）。
    return "/usr/bin/google-chrome"


DEFAULT_CHROME_PATH = default_chrome_path()

# 設定錯誤（永遠不會自己好）→ 非 0，讓 GitHub Actions 失敗通知信變成告警管道。
# device_not_ready 等「今天本來就不用做事」的情況維持 0。
CONFIG_ERROR_REASONS = {"device_not_found", "device_missing_schedule_target"}


def write_device_list(devices: list[dict[str, Any]], output_path: str | Path) -> None:
    """Write a numbered device-name list without exporting device IDs or serial numbers."""

    names = [str(device["name"]) for device in devices if device.get("name")]
    content = "".join(f"{index}\t{name}\n" for index, name in enumerate(names, start=1))
    Path(output_path).write_text(content, encoding="utf-8")


@dataclass(frozen=True)
class BrowserLoginConfig:
    """瀏覽器登入流程需要的帳密、CDP port 與 Chromium 啟動設定。"""

    username: str
    password: str
    cdp_port: int = DEFAULT_CDP_PORT
    login_url: str = LOGIN_URL
    timeout_seconds: int = 90
    # 每次登入嘗試等回應的秒數，與最多嘗試次數（reCAPTCHA 間歇性 → 重載重試）。
    # 上限設 5：2026-08-30 首夜自動執行曾連續 3 次全被拒導致失敗（見 PDCA.md），
    # 機率上 5 次把成功率從 ~78% 拉到 ~95%+（單次 p≈0.4 估）。不再往上加是為了避免
    # 過多連續失敗登入加重 InnoKnight 對此帳號/IP 的風控。
    attempt_timeout_seconds: int = 25
    max_login_attempts: int = 5
    chrome_path: str = DEFAULT_CHROME_PATH
    profile_dir: str = DEFAULT_PROFILE_DIR
    # 預設 headful（headless=False）：headful 的瀏覽器指紋比 headless 真實得多，
    # 是通過 InnoKnight reCAPTCHA 的關鍵（見 docs/PDCA.md）。headful 在 Linux 的
    # GH Actions 無頭環境需要 Xvfb，macOS 則使用原生視窗；兩者都用 --disable-gpu
    #（runner/本機 GPU 狀態不穩，2026-08 實測加上後 CDP 啟動穩定）。這些旗標由
    # build_chrome_command 自動帶入。
    headless: bool = False


def parse_user_cookie(cookie: str) -> InnoKnightSession:
    """從瀏覽器的 `user` cookie 解析 InnoKnight session。

    只接受登入後頁面實際寫入的 cookie，避免排程流程依賴人工複製
    bearer token。若 cookie 缺少 `uuid` 或 `token`，會直接丟出錯誤，讓
    排程安全停止而不是送出不完整的遠端請求。
    """

    parts = dict(item.split("=", 1) for item in cookie.split("; ") if "=" in item)
    encoded_user = parts.get("user")
    if not encoded_user:
        raise RuntimeError("Browser session does not contain InnoKnight user cookie")
    user = json.loads(urllib.parse.unquote(encoded_user))
    if not isinstance(user, dict):
        raise RuntimeError("InnoKnight user cookie is not a JSON object")
    user_id = user.get("uuid") or user.get("user_id") or user.get("id")
    token = user.get("token")
    if not user_id or not token:
        raise RuntimeError("InnoKnight user cookie does not include uuid/token")
    return InnoKnightSession(user_id=str(user_id), token=str(token), raw_user=user)


def build_focus_script(field: str) -> str:
    """產生「找到並 focus 登入欄位」的 JavaScript。

    腳本刻意不接收帳號密碼——憑證一律由 CDP `Input.insertText` 直接送進
    已 focus 的欄位，不以字面出現在任何會被執行或印出的字串裡。GitHub
    secret masking 是字面比對，跳脫後的內嵌字串無法被遮罩，公開 repo 的
    Actions log 又全世界可讀，這條規則是硬性要求（docs/design.md §4）。
    """

    if field not in ("username", "password"):
        raise ValueError(f"unknown login field: {field}")
    selector_js = (
        "document.querySelector('input[type=\"password\"]')"
        " || inputs.filter(visible).find(el => el.type === 'password')"
        if field == "password"
        else "document.querySelector("
        "'input[type=\"email\"], input[name*=\"user\" i], input[placeholder*=\"帳\"], '"
        " + 'input[placeholder*=\"手機\"], input[placeholder*=\"email\" i]'"
        ") || inputs.filter(visible).find(el => el.type !== 'password')"
    )
    return f"""
(() => {{
  const inputs = Array.from(document.querySelectorAll('input'));
  function visible(el) {{
    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
  }}
  const target = {selector_js};
  if (!target) {{
    return {{ ok: false, reason: 'login_input_not_found', field: '{field}', inputCount: inputs.length }};
  }}
  target.focus();
  target.value = '';
  return {{ ok: true, field: '{field}' }};
}})()
""".strip()


NOTIFY_ACTIVE_ELEMENT_SCRIPT = """
(() => {
  const el = document.activeElement;
  if (!el) return { ok: false, reason: 'no_active_element' };
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return { ok: true };
})()
""".strip()


def build_click_login_script() -> str:
    """產生尋找並點擊登入按鈕的 JavaScript（同樣不含任何憑證）。"""

    return """
(() => {
  function visible(el) {
    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
  }
  const buttons = Array.from(document.querySelectorAll('button, input[type="button"], input[type="submit"], a'));
  const loginButton = buttons.find(el => /會員登入充電|登入|login/i.test((el.innerText || el.value || '').trim()))
    || buttons.filter(visible).find(el => /submit|button/i.test(el.type || ''));
  if (!loginButton) {
    const passwordInput = document.querySelector('input[type="password"]');
    passwordInput?.form?.submit();
    return { ok: true, submitted: 'form' };
  }
  loginButton.click();
  return { ok: true, clicked: (loginButton.innerText || loginButton.value || '').trim() };
})()
""".strip()


class CdpClient:
    """最小化 Chrome DevTools Protocol client。

    只包裝本專案需要的 CDP 呼叫：等待 port、開頁、執行 JavaScript、送出
    文字輸入與關閉 websocket。保持小而明確，讓無人值守登入流程容易除錯。
    """

    def __init__(self, *, port: int, timeout: int = 10) -> None:
        self.port = port
        self.timeout = timeout
        self._next_id = 1
        self._ws: Any | None = None
        # call() 等回應時順手收集的 CDP 事件（如 Network.responseReceived），
        # 供登入失敗診斷回查 API 回應。
        self._events: list[dict[str, Any]] = []

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def wait_until_ready(self, *, timeout_seconds: int = 30) -> None:
        deadline = time.monotonic() + timeout_seconds
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                response = requests.get(f"{self.base_url}/json/version", timeout=2)
                if response.ok:
                    return
            except requests.RequestException as exc:
                last_error = exc
            time.sleep(0.5)
        raise RuntimeError(f"CDP port {self.port} did not become ready: {last_error}")

    def open(self, url: str, *, user_agent: str | None = None) -> None:
        self.wait_until_ready(timeout_seconds=self.timeout)
        quoted_url = urllib.parse.quote(url, safe=":/#?&=")
        response = requests.put(f"{self.base_url}/json/new?{quoted_url}", timeout=self.timeout)
        if not response.ok:
            response = requests.get(f"{self.base_url}/json", timeout=self.timeout)
            response.raise_for_status()
            tabs = response.json()
            target = tabs[0] if isinstance(tabs, list) and tabs else None
        else:
            target = response.json()
        if not isinstance(target, dict) or not target.get("webSocketDebuggerUrl"):
            raise RuntimeError("Could not create or find a CDP page target")
        try:
            import websocket
        except ImportError as exc:  # pragma: no cover - dependency guard
            raise RuntimeError("Install websocket-client to use browser login automation") from exc
        self._ws = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=self.timeout)
        self.call("Page.enable")
        self.call("Runtime.enable")
        if user_agent:
            self.call("Network.enable")
            self.call("Network.setUserAgentOverride", {"userAgent": user_agent})
        self.call("Page.navigate", {"url": url})

    def browser_user_agent(self) -> str:
        """回傳瀏覽器的原生 User-Agent（來自 /json/version）。"""

        response = requests.get(f"{self.base_url}/json/version", timeout=self.timeout)
        response.raise_for_status()
        value = response.json().get("User-Agent", "")
        return value if isinstance(value, str) else ""

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._ws is None:
            raise RuntimeError("CDP websocket is not connected")
        request_id = self._next_id
        self._next_id += 1
        self._ws.send(json.dumps({"id": request_id, "method": method, "params": params or {}}))
        while True:
            message = json.loads(self._ws.recv())
            if message.get("id") == request_id:
                if "error" in message:
                    # 錯誤訊息只帶 CDP 回傳的 error 物件（code/message），
                    # 不回印我們送出的 params——insertText 的 params 內含密碼。
                    raise RuntimeError(f"CDP {method} failed: {message['error']}")
                result = message.get("result", {})
                return result if isinstance(result, dict) else {}
            if message.get("method"):
                self._events.append(message)
                if len(self._events) > 500:
                    self._events.pop(0)

    def evaluate(self, expression: str) -> Any:
        result = self.call(
            "Runtime.evaluate",
            {"expression": expression, "awaitPromise": True, "returnByValue": True},
        )
        remote = result.get("result", {})
        if isinstance(remote, dict):
            return remote.get("value")
        return None

    def insert_text(self, text: str) -> None:
        """把文字送進目前 focus 的欄位（等同使用者輸入/貼上）。"""

        self.call("Input.insertText", {"text": text})

    def navigate(self, url: str) -> None:
        """重新導向目前分頁到指定 URL（重試登入前重載頁面用）。"""

        self.call("Page.navigate", {"url": url})

    def clear_events(self) -> None:
        """清掉收集到的 CDP 事件（重試前避免讀到上一輪的登入回應）。"""

        self._events.clear()

    def find_response(self, url_substring: str) -> tuple[int | None, str | None]:
        """從收集到的 Network 事件找出指定 API 的回應（status, body）。

        僅供失敗診斷使用；呼叫端負責過濾 body 中的敏感欄位再輸出。
        """

        for event in reversed(self._events):
            if event.get("method") != "Network.responseReceived":
                continue
            params = event.get("params", {})
            response = params.get("response", {})
            if url_substring not in str(response.get("url", "")):
                continue
            status = response.get("status")
            body: str | None = None
            try:
                result = self.call("Network.getResponseBody", {"requestId": params.get("requestId")})
                raw = result.get("body")
                body = raw if isinstance(raw, str) else None
            except RuntimeError:
                body = None
            return (status if isinstance(status, int) else None, body)
        return (None, None)

    def close(self) -> None:
        if self._ws is not None:
            self._ws.close()
            self._ws = None


def build_chrome_command(config: BrowserLoginConfig) -> list[str]:
    """組出啟動 Chrome 的完整指令。

    Linux 的 headful（預設）以 xvfb-run 包裝提供虛擬顯示；macOS 的 headful
    直接使用原生視窗；headless 在兩個平台都直接啟動。
    --disable-gpu 對兩種模式都加：runner 無 GPU，headful 少了它會卡在
    GPU 初始化直到 CDP 逾時（2026-08 GH Actions 實測，見 docs/PDCA.md）。
    """

    command = [
        config.chrome_path,
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        f"--remote-debugging-port={config.cdp_port}",
        "--remote-allow-origins=*",
        f"--user-data-dir={config.profile_dir}",
        # 抹掉 navigator.webdriver=true 的自動化標記——reCAPTCHA 風控最基本的
        # 機器人判定信號之一。
        "--disable-blink-features=AutomationControlled",
    ]
    if config.headless:
        command.append("--headless=new")
    elif sys.platform.startswith("linux"):
        command = ["xvfb-run", "-a", *command]
    command.append("about:blank")
    return command


def start_chromium(config: BrowserLoginConfig) -> subprocess.Popen[str]:
    """啟動 Chrome/Chromium 並開啟遠端除錯 CDP port。"""

    profile = Path(config.profile_dir)
    profile.mkdir(parents=True, exist_ok=True)
    command = build_chrome_command(config)
    # xvfb-run only kills its Xvfb child once the wrapped chromium process
    # exits on its own; terminating xvfb-run directly (as cleanup below
    # does) skips that step and leaks an orphaned Xvfb process. Running it
    # in its own process group lets cleanup signal the whole tree at once.
    return subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )


PAGE_STATE_SCRIPT = """
(() => {
  const pw = document.querySelector('input[type="password"]');
  const inputs = Array.from(document.querySelectorAll('input'));
  return {
    url: location.href,
    title: document.title,
    inputCount: inputs.length,
    // 只回報欄位值的「長度」，不回報內容——診斷是否成功填入而不洩漏憑證。
    inputValueLengths: inputs.map(el => (el.value || '').length),
    passwordFilledLength: pw ? (pw.value || '').length : null,
    hasCaptcha: !!document.querySelector(
      'iframe[src*="recaptcha"], .g-recaptcha, iframe[src*="hcaptcha"], iframe[src*="turnstile"]'
    ),
    // 只印 key 名與 value 長度，不印 value——診斷登入成功後 token 存哪。
    cookieKeys: document.cookie.split('; ').map(c => c.split('=')[0]).filter(Boolean),
    localStorage: Object.fromEntries(
      Object.keys(localStorage).map(k => [k, (localStorage.getItem(k) || '').length])
    ),
    sessionStorage: Object.fromEntries(
      Object.keys(sessionStorage).map(k => [k, (sessionStorage.getItem(k) || '').length])
    ),
    // 每個 iframe 的來源與是否可見——recaptcha 的 bframe 可見 = 跳出了人機驗證挑戰。
    iframes: Array.from(document.querySelectorAll('iframe')).slice(0, 10).map(f => {
      const r = f.getBoundingClientRect();
      return { src: (f.src || '').slice(0, 90), visible: r.width > 50 && r.height > 50 };
    }),
    // 頁面上所有可點目標的文字，確認登入送出鈕長什麼樣。
    buttons: Array.from(document.querySelectorAll('button, input[type="submit"], a'))
      .slice(0, 20).map(el => (el.innerText || el.value || '').trim().slice(0, 20)).filter(Boolean),
    // 是否真的對後端發出過請求（只取路徑，不含參數）。
    backendRequests: performance.getEntriesByType('resource')
      .map(e => e.name).filter(n => n.includes('/backend/'))
      .map(n => n.split('?')[0].slice(-60)).slice(-10),
    bodyText: (document.body?.innerText || '').replace(/\\s+/g, ' ').slice(0, 600),
  };
})()
""".strip()


# 登入 API 回應中可以安全印出的欄位——絕不印 token/uuid 等會話憑證。
SAFE_LOGIN_RESPONSE_KEYS = ("success", "message", "msg", "error", "error_message", "code", "status")


def _login_response_summary(cdp: CdpClient) -> str:
    status, body = cdp.find_response("get_end_user_token")
    if status is None:
        return "login API response: not captured"
    summary: Any
    try:
        data = json.loads(body or "")
        summary = {key: data[key] for key in SAFE_LOGIN_RESPONSE_KEYS if key in data}
    except (ValueError, TypeError):
        summary = (body or "")[:200]
    return f"login API response: http={status} {json.dumps(summary, ensure_ascii=False)}"


def _page_state(cdp: CdpClient) -> str:
    """登入逾時的診斷：回傳頁面目前狀態（不含任何憑證內容）。"""

    try:
        state = cdp.evaluate(PAGE_STATE_SCRIPT)
        return f"page state: {json.dumps(state, ensure_ascii=False)}\n{_login_response_summary(cdp)}"
    except Exception as exc:  # noqa: BLE001 - 診斷路徑，任何失敗都不該蓋掉原始錯誤
        return f"page state unavailable: {type(exc).__name__}"


def _chrome_failure_details(process: subprocess.Popen[str]) -> str:
    """收殮死掉/起不來的 Chrome，回傳 exit code 與輸出尾段供除錯。

    Chrome 的 argv/env 不含任何憑證，輸出可以安全印進 log。
    """

    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        output, _ = process.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        output, _ = process.communicate()
    lines = (output or "").splitlines()
    # 「DevTools listening on …」等關鍵訊息出現在輸出開頭，尾段常是 dbus 噪音，
    # 頭尾都要印。
    head = "\n".join(lines[:20])
    tail = "\n".join(lines[-20:]) if len(lines) > 20 else ""
    return (
        f"chrome exit_code={process.returncode}\n"
        f"--- chrome output (head) ---\n{head}\n--- chrome output (tail) ---\n{tail}"
    )


def _fill_login_form(cdp: CdpClient, config: BrowserLoginConfig) -> None:
    """自動填入帳密並送出登入表單。

    憑證只經由 CDP `Input.insertText` 傳遞；focus/點擊腳本本身不含憑證，
    就算腳本或其錯誤訊息整段被印進 log 也不會洩漏任何機密。
    """

    for field, value in (("username", config.username), ("password", config.password)):
        focused = cdp.evaluate(build_focus_script(field))
        if not (isinstance(focused, dict) and focused.get("ok", False)):
            reason = focused.get("reason") if isinstance(focused, dict) else "unexpected_result"
            raise RuntimeError(f"Browser login form automation failed: {reason} ({field})")
        cdp.insert_text(value)
        # insertText 觸發的事件在部分前端框架（v-model 等）不足以更新綁定，
        # 補發一次 input/change 事件確保表單狀態同步。
        cdp.evaluate(NOTIFY_ACTIVE_ELEMENT_SCRIPT)

    clicked = cdp.evaluate(build_click_login_script())
    if not (isinstance(clicked, dict) and clicked.get("ok", False)):
        reason = clicked.get("reason") if isinstance(clicked, dict) else "unexpected_result"
        raise RuntimeError(f"Browser login submit failed: {reason}")
    # 印出實際點擊的目標（按鈕文字，不含憑證），供逾時診斷比對。
    print(f"login submit target: {clicked.get('clicked') or clicked.get('submitted')}")


def _session_from_login_response(cdp: CdpClient) -> tuple[InnoKnightSession | None, str]:
    """從 get_end_user_token 的回應直接組出 session，不依賴前端寫 cookie 的時機。

    回傳 (session 或 None, verdict)：
    - ("ok")   成功且拿到 uuid/token
    - ("rejected") success=false（reCAPTCHA/風控未通過，或憑證錯誤）
    - ("pending")  尚未收到回應，或回應成功但欄位不齊，應繼續等
    """

    status, body = cdp.find_response("get_end_user_token")
    if status is None or not body:
        return (None, "pending")
    try:
        data = json.loads(body)
    except ValueError:
        return (None, "pending")
    if not data.get("success"):
        return (None, "rejected")
    user_id = data.get("uuid") or data.get("user_id") or data.get("id")
    token = data.get("token")
    if not user_id or not token:
        return (None, "pending")
    return (InnoKnightSession(user_id=str(user_id), token=str(token), raw_user=data), "ok")


def _attempt_login(
    cdp: CdpClient, config: BrowserLoginConfig, *, timeout: float
) -> tuple[InnoKnightSession | None, str]:
    """填表送出一次，等這一輪的登入結果。回傳 (session 或 None, verdict)。"""

    _fill_login_form(cdp, config)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        session, verdict = _session_from_login_response(cdp)
        if verdict == "ok" and session is not None:
            return (session, "ok")
        if verdict == "rejected":
            return (None, "rejected")
        # 後備：前端若已把 session 寫進 user cookie，也接受。
        cookie = cdp.evaluate("document.cookie")
        if isinstance(cookie, str) and "user=" in cookie:
            return (parse_user_cookie(cookie), "ok")
        time.sleep(2)
    return (None, "timeout")


def login_with_browser(config: BrowserLoginConfig) -> InnoKnightSession:
    """透過 Chrome/CDP 登入 InnoKnight 並回傳瀏覽器 session。

    此函式是無人值守入口：以 headful Chrome（真實指紋）登入、直接從登入 API
    回應取得 session，並在 reCAPTCHA 間歇性拒絕時重載頁面重試數次（見
    docs/PDCA.md）。任何階段失敗都會丟出例外，避免後續預約流程使用錯誤狀態。
    """

    process: subprocess.Popen[str] | None = None
    cdp = CdpClient(port=config.cdp_port)
    try:
        process = start_chromium(config)
        try:
            cdp.wait_until_ready(timeout_seconds=30)
        except RuntimeError as exc:
            raise RuntimeError(f"{exc}\n{_chrome_failure_details(process)}") from exc
        # headless 的原生 UA 帶「HeadlessChrome」，是風控/reCAPTCHA 的顯性機器人
        # 標記；headful 沒有這個字樣，replace 為 no-op，仍統一改寫以防萬一。
        user_agent = cdp.browser_user_agent().replace("HeadlessChrome", "Chrome") or None
        cdp.open(config.login_url, user_agent=user_agent)
        time.sleep(3)
        # reCAPTCHA 對 GH Actions datacenter IP 是間歇性放行（實測見 PDCA.md），
        # 因此重載頁面重試——每次重載都會取得新的 reCAPTCHA 挑戰與評分。
        for attempt in range(1, config.max_login_attempts + 1):
            session, verdict = _attempt_login(cdp, config, timeout=config.attempt_timeout_seconds)
            if verdict == "ok" and session is not None:
                if attempt > 1:
                    print(f"login succeeded on attempt {attempt}/{config.max_login_attempts}")
                return session
            if attempt < config.max_login_attempts:
                # 遞增等待（5、7、9…秒）：給 reCAPTCHA 評分一點恢復時間，
                # 也讓「快速連續登入」的機器人特徵不那麼明顯。
                backoff = 3 + attempt * 2
                print(
                    f"login attempt {attempt}/{config.max_login_attempts} {verdict}; "
                    f"reloading and retrying in {backoff}s"
                )
                cdp.clear_events()
                cdp.navigate(config.login_url)
                time.sleep(backoff)
        raise RuntimeError(
            f"Login failed after {config.max_login_attempts} attempts "
            f"(last verdict: {verdict})\n{_page_state(cdp)}"
        )
    finally:
        cdp.close()
        if process is not None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
        subprocess.run(["pkill", "-f", f"remote-debugging-port={config.cdp_port}"], check=False)


def main() -> int:
    # 本機開發仍可用 .env；GitHub Actions 上沒有 .env 檔，全部環境變數
    # 來自 workflow 的 Secrets/Variables 注入。
    load_dotenv(override=True)
    parser = argparse.ArgumentParser(description="Cron-safe InnoKnight browser-session charging scheduler")
    parser.add_argument("--weekly", action="store_true", help="Check and fill Saturday through Friday reservations.")
    parser.add_argument("--execute", action="store_true", help="Perform remote mutations. Default is dry-run.")
    parser.add_argument(
        "--list-devices",
        action="store_true",
        help="List all device names to a file; read-only and does not require INNOKNIGHT_DEVICE_NAME.",
    )
    parser.add_argument(
        "--devices-output",
        default="innoknight-devices.txt",
        help="Output path used with --list-devices.",
    )
    parser.add_argument("--device-name", default=os.getenv("INNOKNIGHT_DEVICE_NAME"))
    parser.add_argument("--start-time", default=os.getenv("INNOKNIGHT_START_TIME", "00:15"))
    parser.add_argument("--end-time", default=os.getenv("INNOKNIGHT_END_TIME", "06:00"))
    parser.add_argument(
        "--target-offset-days",
        type=int,
        default=int(os.getenv("INNOKNIGHT_TARGET_OFFSET_DAYS", "1")),
        help="預約目標日 = 今天 + N 天。預設 1（明天）：雲端版在前一晚觸發，避開排程延遲。",
    )
    parser.add_argument("--cdp-port", type=int, default=int(os.getenv("INNOKNIGHT_CDP_PORT", str(DEFAULT_CDP_PORT))))
    parser.add_argument("--chrome-path", default=os.getenv("INNOKNIGHT_CHROME_PATH", DEFAULT_CHROME_PATH))
    parser.add_argument("--profile-dir", default=os.getenv("INNOKNIGHT_CHROME_PROFILE", DEFAULT_PROFILE_DIR))
    parser.add_argument("--login-timeout", type=int, default=int(os.getenv("INNOKNIGHT_LOGIN_TIMEOUT", "90")))
    args = parser.parse_args()

    username = os.getenv("INNOKNIGHT_USERNAME")
    password = os.getenv("INNOKNIGHT_PASSWORD")
    if not username or not password:
        raise SystemExit("Set INNOKNIGHT_USERNAME and INNOKNIGHT_PASSWORD (GitHub Secrets or .env)")
    if not args.device_name and not args.list_devices:
        raise SystemExit("Set INNOKNIGHT_DEVICE_NAME (GitHub Secrets or .env); there is no default device")

    print("Starting browser-session login flow")
    session = login_with_browser(
        BrowserLoginConfig(
            username=username,
            password=password,
            cdp_port=args.cdp_port,
            timeout_seconds=args.login_timeout,
            chrome_path=args.chrome_path,
            profile_dir=args.profile_dir,
        )
    )
    print(f"Browser login OK: user_id={session.user_id[:4]}***")

    client = InnoKnightClient()
    client.session = session
    if args.list_devices:
        devices = client.list_devices()
        write_device_list(devices, args.devices_output)
        print(f"設備清單完成: count={len(devices)} output={args.devices_output}")
        return 0

    config = AutomationConfig(
        device_name=args.device_name,
        start_time=args.start_time,
        end_time=args.end_time,
    )
    today = datetime.now(ZoneInfo("Asia/Taipei")).date()
    target_date = today + timedelta(days=args.target_offset_days)
    if args.weekly:
        from .weekly import run_weekly_workflow

        result = run_weekly_workflow(client, config, today=today, execute=args.execute)
    else:
        result = run_daily_workflow(client, config, today=today, execute=args.execute, target_date=target_date)
    for line in result.log_lines:
        print(line)
    if not args.execute:
        print("Dry-run only; no schedule was changed. Add --execute to mutate remote state.")
    if result.skipped_reason in {
        "schedule_set_failed", "schedule_remove_failed", "schedule_conflict", "schedule_window_started"
    }:
        return 1
    if result.skipped_reason in CONFIG_ERROR_REASONS:
        print(f"Configuration error ({result.skipped_reason}); failing the job so the alert email fires.")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
