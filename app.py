#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os, re, sys, time, json, random, datetime, requests
try:
    from patchright.sync_api import sync_playwright
    USING_PATCHRIGHT = True
except ImportError:
    from playwright.sync_api import sync_playwright
    USING_PATCHRIGHT = False

# --- 环境变量 (可在Settings里设置secrets或者私库直接填写在双引号里)---
PURATYA_TOKEN = os.environ.get('PURATYA_TOKEN') or os.environ.get('COOKIE_VALUE') or ""  # 登录 cookie 值，必填
DISCORD_NAME  = os.environ.get('DISCORD_NAME') or ""   # 账号备注，可选
DISCORD_TOKEN = os.environ.get('DISCORD_TOKEN') or ""   # Discord Token（cookie 失效时 OAuth 换新，可选）
REPO_TOKEN    = os.environ.get('REPO_TOKEN') or os.environ.get('GH_TOKEN') or ""  # 写回 Secret 用，可选
TG_CHAT_ID    = os.environ.get('TG_CHAT_ID') or ""     # Telegram Chat ID,可选，通知
TG_BOT_TOKEN  = os.environ.get('TG_BOT_TOKEN') or ""   # Telegram Bot Token,可选

BASE_URL = "https://cloud.puratya.com"
COOKIE_DOMAIN = os.environ.get('PURATYA_COOKIE_DOMAIN') or "cloud.puratya.com"
COOKIE_NAME = "__Host-mrtcloud_token"
DASH_URL = f"{BASE_URL}/dash"

# --- 代理配置（由工作流 shell 脚本写入 $GITHUB_ENV）---
IS_PROXY      = os.environ.get('IS_PROXY', 'false').lower() == 'true'
PROXY_SERVER  = os.environ.get('PROXY_SERVER') or "http://127.0.0.1:1080"
REQUESTS_PROXIES = {"http": PROXY_SERVER, "https": PROXY_SERVER} if IS_PROXY else None

# Cloudflare 整页挑战 / Turnstile 组件共用的 iframe 选择器
RENEW_THRESHOLD_H = 48  # API 巡检阈值：剩余不足 48h 才走浏览器续期

OAUTH_CLIENT_ID = '1508034084377464903'
OAUTH_REDIRECT_URI = 'https://cloud-api.puratya.com/auth/callback'
OAUTH_SCOPE = 'identify'
DISCORD_AUTHORIZE = 'https://discord.com/api/v9/oauth2/authorize'

CF_IFRAME_SELECTOR = 'iframe[src*="challenges.cloudflare.com"]'

# 续期按钮文案（zh/ja/en）
RENEW_WORDS = ["续期", "延長", "Renew", "Extend"]
# dashboard 的 tab：bot 卡片在 bots tab，网站卡片在 web tab
RENEW_TABS = ["bots", "web"]

# 按运行平台选择 UA
if sys.platform == 'win32':
    DEFAULT_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
else:
    DEFAULT_UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36'

# 日志
def log(message):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

STEALTH_JS = """
// 注意：使用真实 Chrome（channel="chrome"）时不要覆盖 window.chrome，
// 否则会丢失 app/csi/loadTimes 等真实特征，反而更容易被 Cloudflare 识别。
try {
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
} catch (e) {}
"""

def get_current_ip(proxy_server=None):
    """获取当前出口IP"""
    proxies = {"http": proxy_server, "https": proxy_server} if (proxy_server and IS_PROXY) else None
    try:
        resp = requests.get("https://api.ip.sb/ip", proxies=proxies, timeout=15)
        if resp.status_code == 200:
            return resp.text.strip()
        return "获取失败"
    except Exception as e:
        log(f"❌ 获取出口IP失败: {e}")
        return "获取失败"

def api_preflight():
    """纯 HTTP API 巡检：返回 (ok, pending_names)。
    ok=True 时 pending 为剩余 < RENEW_THRESHOLD_H 的目标名列表；
    ok=False 表示 HTTP 巡检失败（被 CF 拦/超时等），调用方应回退浏览器。"""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json",
        "Referer": DASH_URL,
    }
    cookies = {COOKIE_NAME: PURATYA_TOKEN}
    try:
        resp = requests.get(f"{BASE_URL}/api/dashboard", headers=headers,
                            cookies=cookies, timeout=20, proxies=REQUESTS_PROXIES)
        if resp.status_code != 200:
            log(f"⚠️ API 巡检失败: HTTP {resp.status_code}，回退浏览器巡检")
            return False, []
        data = resp.json()
        pending = []
        for group in ("bots", "sites"):
            bucket = data.get(group) or {}
            items = bucket.get(group) or []
            for it in items:
                timer = it.get("timer") or {}
                if timer.get("exempt"):
                    continue
                try:
                    rem = float(timer.get("remaining_hours") or 0)
                except (TypeError, ValueError):
                    rem = 0
                name = it.get("name") or it.get("display_name") or "?"
                if rem < RENEW_THRESHOLD_H:
                    pending.append(name)
                    log(f"🟡 API 巡检: {name} 剩余 {rem:.0f}h < {RENEW_THRESHOLD_H}h，需要续期")
                else:
                    log(f"⏭ API 巡检: {name} 剩余 {rem:.0f}h ≥ {RENEW_THRESHOLD_H}h，跳过")
        return True, pending
    except Exception as e:
        log(f"⚠️ API 巡检异常: {e}，回退浏览器巡检")
        return False, []

def api_preflight():
    """纯 HTTP 巡检 /api/dashboard，不启动浏览器。
    返回 (precheck_ok, pending)：
    - precheck_ok=False：HTTP 被 CF 拦或接口异常，需回退浏览器流程
    - pending：剩余 < RENEW_THRESHOLD_H 且非 exempt 的目标数
    """
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "application/json",
        "Referer": DASH_URL,
    }
    cookies = {COOKIE_NAME: PURATYA_TOKEN}
    try:
        resp = requests.get(f"{BASE_URL}/api/dashboard", headers=headers,
                            cookies=cookies, timeout=20, proxies=REQUESTS_PROXIES)
        if resp.status_code != 200:
            log(f"⚠️ API 巡检 HTTP {resp.status_code}，回退浏览器流程")
            return False, 0
        data = resp.json()
    except Exception as e:
        log(f"⚠️ API 巡检失败: {e}，回退浏览器流程")
        return False, 0

    items = []
    bots = (data.get("bots") or {}).get("bots") or []
    items.extend(bots)
    items.extend(data.get("sites") or [])
    pending = 0
    for it in items:
        timer = it.get("timer") or {}
        if timer.get("exempt"):
            continue
        try:
            rem = float(timer.get("remaining_hours") or 0)
        except (TypeError, ValueError):
            rem = 0
        name = it.get("name") or it.get("display_name") or "?"
        if rem >= RENEW_THRESHOLD_H:
            log(f"⏭ API 预检: {name} 剩余 {rem:.0f}h ≥ {RENEW_THRESHOLD_H}h")
        else:
            log(f"⏳ API 预检: {name} 剩余 {rem:.0f}h < {RENEW_THRESHOLD_H}h，需续期")
            pending += 1
    log(f"📋 API 预检: 共 {len(items)} 个目标，{pending} 个需要续期")
    return True, pending

def send_telegram_notification(status, old_due, new_due, current_ip="未知"):
    """发送 Telegram 通知"""
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        log("⚠️ Telegram 未配置，跳过通知")
        return False

    local_time = time.gmtime(time.time() + 8 * 3600)
    now = time.strftime("%Y-%m-%d %H:%M:%S", local_time)
    who = DISCORD_NAME or "cookie登录"
    text = (
        f"🎰 Puratya 续期报告\n\n"
        f"{status}\n"
        f"📧 账号: {who}\n"
        f"⏱ 续期前到期：{old_due}\n"
        f"⏱ 续期后到期：{new_due}\n"
        f"🌐 续期使用IP: {current_ip}\n"
        f"🕒 续期时间：{now}"
    )
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TG_CHAT_ID, "text": text, "parse_mode": "HTML"}
    try:
        resp = requests.post(url, json=payload, timeout=10, proxies=REQUESTS_PROXIES)
        if resp.status_code == 200:
            log("✅ Telegram 通知发送成功")
            return True
        else:
            log(f"❌ Telegram 通知失败: {resp.text}")
            return False
    except Exception as e:
        log(f"❌ Telegram 通知异常: {e}")
        return False

def _get_turnstile_token(page):
    """读取 Turnstile 验证通过后生成的响应 token，未通过时返回 None"""
    try:
        return page.evaluate(
            """
            () => {
                try {
                    if (window.turnstile && typeof window.turnstile.getResponse === 'function') {
                        let t = null;
                        try { t = window.turnstile.getResponse(); } catch (e) {}
                        if (t && t.length > 30) return t;
                        for (let i = 0; i < 5; i++) {
                            try { t = window.turnstile.getResponse(String(i)); } catch (e) { t = null; }
                            if (t && t.length > 30) return t;
                        }
                    }
                } catch (e) {}
                const inputs = document.querySelectorAll(
                    'input[name="cf-turnstile-response"], input[id$="_response"]'
                );
                for (const el of inputs) {
                    if (el.value && el.value.length > 30) return el.value;
                }
                return null;
            }
            """
        )
    except Exception:
        return None

def _find_visible_cf_frames(page):
    """返回当前可见且有实际尺寸的 Cloudflare 挑战/Turnstile iframe（后出现的排最后，弹窗内的通常在最后）"""
    result = []
    try:
        for handle in page.query_selector_all(CF_IFRAME_SELECTOR):
            try:
                box = handle.bounding_box()
                if box and box['width'] > 10 and box['height'] > 10:
                    result.append(handle)
            except Exception:
                continue
    except Exception:
        pass
    return result

def _cf_checkbox_visible(page):
    """任意 Cloudflare 框架内（含嵌套 iframe）当前是否可见复选框"""
    for frame in page.frames:
        if 'challenges.cloudflare.com' not in (frame.url or ''):
            continue
        try:
            if frame.locator('input[type="checkbox"]:visible').count() > 0:
                return True
        except Exception:
            continue
    return False

def _click_cf_checkbox(page, frame_el=None):
    """点击 Cloudflare/Turnstile 复选框：先试框架内元素（含嵌套 iframe），失败退化为坐标点击"""
    for frame in page.frames:
        if 'challenges.cloudflare.com' not in (frame.url or ''):
            continue
        try:
            frame.locator('input[type="checkbox"]').first.click(timeout=2500)
            return True
        except Exception:
            continue
    # 退化方案：复选框通常位于 iframe 左侧（x≈20~35，垂直居中），用真实鼠标事件点击
    if frame_el is None:
        return False
    try:
        try:
            frame_el.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        box = frame_el.bounding_box()
        if not box:
            return False
        x = box['x'] + random.uniform(18, 34)
        y = box['y'] + box['height'] / 2 + random.uniform(-4, 4)
        page.mouse.move(x - random.uniform(30, 60), y + random.uniform(-8, 8))
        time.sleep(random.uniform(0.15, 0.4))
        page.mouse.move(x, y)
        time.sleep(random.uniform(0.05, 0.2))
        page.mouse.down()
        time.sleep(random.uniform(0.04, 0.1))
        page.mouse.up()
        return True
    except Exception:
        return False

SECURITY_TITLE_HINTS = ('security verification', 'just a moment', 'attention required', 'checking your browser', '请稍候', 'please wait', 'one more step')

def _is_security_check_page(page):
    try:
        title = (page.title() or '').lower()
        if any(h in title for h in SECURITY_TITLE_HINTS):
            return True
    except Exception:
        return True
    try:
        return page.evaluate(
            """
            () => {
                const t = document.body ? document.body.innerText.slice(0, 5000).toLowerCase() : '';
                return t.includes('verify you are human') || t.includes('checking your browser')
                    || t.includes('security verification');
            }
            """
        )
    except Exception:
        return True

def _has_interstitial_iframe(page):
    """是否存在整页挑战 iframe（排除弹窗内 /turnstile/ 组件 iframe，那由 solve_modal_turnstile 处理）"""
    try:
        for handle in page.query_selector_all(CF_IFRAME_SELECTOR):
            if '/turnstile/' not in (handle.get_attribute('src') or ''):
                return True
    except Exception:
        pass
    return False

def _click_security_submit(page):
    """安全验证页 token 已生成但仍停在验证页时，尝试点击确认/继续按钮"""
    for text in ('Verify', 'Continue', 'Submit', 'Proceed', '验证'):
        try:
            btn = page.locator(f'button:has-text("{text}"):visible, input[type="submit"]:visible').first
            if btn.count() > 0:
                btn.click(timeout=3000)
                log(f"🖱️ 已点击安全验证页的确认按钮（{text}）...")
                return True
        except Exception:
            continue
    return False

def handle_cloudflare(page, timeout=240):
    def challenge_active():
        return _has_interstitial_iframe(page) or _is_security_check_page(page)

    if not challenge_active():
        for _ in range(3):
            time.sleep(1)
            if challenge_active():
                break
        else:
            return True

    log("🔒 检测到 Cloudflare 安全验证...")
    time.sleep(5)

    effective_timeout = timeout + (180 if timeout > 60 else 0)
    start_time = time.time()
    last_click = 0
    clear_rounds = 0
    while time.time() - start_time < effective_timeout:
        if not challenge_active():
            clear_rounds += 1
            if clear_rounds >= 2:
                return True
            time.sleep(1)
            continue
        clear_rounds = 0
        if time.time() - last_click > 6:
            frames = _find_visible_cf_frames(page)
            if frames:
                log("🖱️ 点击 Turnstile 验证......")
                if _click_cf_checkbox(page, frames[-1]):
                    last_click = time.time()
                    time.sleep(random.uniform(3, 5))
                    continue
            elif _get_turnstile_token(page) and _is_security_check_page(page):
                if _click_security_submit(page):
                    last_click = time.time()
                    time.sleep(random.uniform(2, 4))
                    continue
        time.sleep(1)
    log("❌ 验证超时。")
    try:
        page.screenshot(path="security_timeout.png")
    except Exception:
        pass
    return False

def solve_modal_turnstile(page, timeout=150):
    """处理续期弹窗「確認しています…」里的 Turnstile 验证"""
    log("🛡️ 开始处理 Turnstile 验证...")
    start = time.time()
    last_click = 0
    clicks = 0
    no_frame_seconds = 0
    while time.time() - start < timeout:
        # 1) token 已生成 → 验证通过
        try:
            token = _get_turnstile_token(page)
        except Exception as e:
            log(f"⚠️ token 检测异常: {e}")
            token = None
        if token:
            log("✅ Turnstile 验证通过！")
            return True
        try:
            frames = _find_visible_cf_frames(page)
        except Exception as e:
            log(f"⚠️ frame 枚举异常: {e}")
            frames = []
        if not frames:
            # 弹窗里还没有 Turnstile（可能没加载出来），等 20 秒后视为无需验证
            no_frame_seconds += 1
            if no_frame_seconds >= 20 and clicks == 0:
                log("ℹ️ 未检测到 Turnstile 验证框，无需验证。")
                return True
            time.sleep(1)
            continue
        no_frame_seconds = 0
        # 2) 已点击过且框内复选框消失（变成对勾）→ 视为通过
        try:
            cb_vis = _cf_checkbox_visible(page)
        except Exception as e:
            log(f"⚠️ 复选框状态检测异常: {e}")
            cb_vis = False
        if clicks > 0 and time.time() - last_click > 4 and not cb_vis:
            time.sleep(2)
            try:
                cb_vis = _cf_checkbox_visible(page)
            except Exception:
                cb_vis = False
            if not cb_vis:
                log("✅ Turnstile 复选框已消失，视为验证通过！")
                return True
        # 心跳诊断：每 15 秒输出一次状态
        if int(time.time() - start) // 15 > (clicks * 0) and int(time.time() - start) % 15 < 2:
            log(f"⏱ Turnstile 状态: frames={len(frames)} checkbox={'可见' if cb_vis else '不可见'} clicks={clicks} 已等{int(time.time()-start)}s")
        # 3) 存在可见验证框时，每隔几秒重试点击
        if time.time() - last_click > 6 and cb_vis:
            log(f"🖱️ 点击 Turnstile 复选框（第 {clicks + 1} 次）...")
            if _click_cf_checkbox(page, frames[-1]):
                clicks += 1
                last_click = time.time()
                time.sleep(random.uniform(3, 5))
                continue
        # 4) 长时间检测不到可点击的复选框时，直接坐标点击兜底
        if clicks == 0 and time.time() - start > 20 and time.time() - last_click > 6 and frames:
            if _click_cf_checkbox(page, frames[-1]):
                clicks += 1
                last_click = time.time()
                time.sleep(random.uniform(3, 5))
                continue
        time.sleep(1)
    if _get_turnstile_token(page):
        log("✅ Turnstile 验证通过！")
        return True
    log("❌ Turnstile 验证超时。")
    return False

def modal_open(page):
    """续期确认弹窗（「確認しています…」+「キャンセル」）是否打开"""
    try:
        return page.evaluate(
            "() => (document.body ? document.body.innerText : '').includes('確認しています')")
    except Exception:
        return False

def cancel_modal(page):
    try:
        for text in ("キャンセル", "取消", "Cancel"):
            btn = page.locator(f'button:has-text("{text}")').first
            if btn.count() > 0:
                btn.click(timeout=2000)
                return True
    except Exception:
        pass
    return False

def open_browser(p):
    """启动浏览器，返回 (browser, page)。优先 patchright（反检测内核），未安装则退回原生 playwright。"""
    proxy_arg = {"server": PROXY_SERVER} if IS_PROXY else None
    if USING_PATCHRIGHT:
        browser = p.chromium.launch(
            channel="chrome",
            headless=False,
            args=['--disable-infobars'],
            proxy=proxy_arg,
        )
        ctx = browser.new_context(viewport=None, proxy=proxy_arg)
        page = ctx.new_page()
        return browser, page
    log("⚠️ 未安装 patchright（建议 pip install patchright），退回原生 playwright，过 Cloudflare 能力较弱")
    browser = p.chromium.launch(
        channel="chrome",
        headless=False,
        args=['--no-sandbox', '--disable-blink-features=AutomationControlled', '--disable-infobars'],
        proxy=proxy_arg,
    )
    ctx = browser.new_context(
        viewport={'width': 1920, 'height': 1080},
        user_agent=DEFAULT_UA,
        proxy=proxy_arg,
    )
    page = ctx.new_page()
    page.add_init_script(STEALTH_JS)
    return browser, page

DISCORD_OAUTH_ENTRY = f"{BASE_URL}/api/auth/login"  # 302 到 discord.com 授权页

DISCORD_AUTHORIZE_JS = """
async (cfg) => {
    const resp = await fetch('https://discord.com/api/v9/oauth2/authorize?' + cfg.query, {
        method: 'POST',
        headers: {
            'content-type': 'application/json',
            'authorization': cfg.token,
            'x-discord-locale': 'zh-CN'
        },
        body: JSON.stringify({
            permissions: '0',
            authorize: true,
            integration_type: 0,
            location_context: { guild_id: '10000', channel_id: '10000', channel_type: 10000 }
        })
    });
    let data = {};
    try { data = await resp.json(); } catch (e) {}
    return { status: resp.status, location: (data && data.location) || '' };
}
"""

def _extract_authorize_query(url):
    """从 discord.com 授权 URL 提取 OAuth2 query（含 client_id/redirect_uri/scope/state）"""
    if not url:
        return ""
    if '/oauth2/authorize' in url and '?' in url:
        return url.split('?', 1)[1]
    m = re.search(r'[?&]redirect_to=([^&]+)', url)
    if m:
        try:
            target = urllib.parse.unquote(m.group(1))
        except Exception:
            return ""
        if 'oauth2/authorize?' in target:
            return target.split('oauth2/authorize?', 1)[1]
    return ""

def discord_login(page):
    """Cookie 失效后的备用登录（参考 eooce/Auto-Renew-HidenCloud-2）：
    1) 打开站点 /api/auth/login，浏览器被 302 到 discord.com 授权页（state 已绑定站点会话）
    2) 在 discord.com 页面上下文用 DISCORD_TOKEN 调授权 API（真实浏览器 TLS，等效点“授权”按钮）
    3) 浏览器访问带 code 的回调 → 站点建立会话
    成功后返回 True，并把新 cookie 值写到全局 PURATYA_TOKEN
    """
    global PURATYA_TOKEN
    if not DISCORD_TOKEN:
        log("ℹ️ 未配置 DISCORD_TOKEN，跳过 Discord OAuth 备用登录")
        return False
    log("🔑 尝试 Discord OAuth 备用登录...")
    try:
        page.goto(DISCORD_OAUTH_ENTRY, wait_until="domcontentloaded", timeout=60000)
        query = ""
        nav_start = time.time()
        while time.time() - nav_start < 90:
            url = page.url or ""
            if 'discord.com' in url:
                query = _extract_authorize_query(url)
                if query:
                    break
            elif COOKIE_DOMAIN in url:
                if '/auth/success' in url or '/auth/callback' in url:
                    handle_cloudflare(page, timeout=60)
                elif _is_security_check_page(page) or _has_interstitial_iframe(page):
                    handle_cloudflare(page, timeout=60)
                elif _is_logged_in(page):
                    log("✅ Discord 会话已授权，OAuth 自动回调完成")
                    PURATYA_TOKEN = _read_session_cookie(page) or PURATYA_TOKEN
                    return True
            elif 'discord.com' not in url:
                handle_cloudflare(page, timeout=60)
            time.sleep(1)
        if not query:
            log(f"❌ 未能获取 Discord OAuth 授权参数，当前URL: {page.url}")
            page.screenshot(path="discord_oauth_fail.png")
            return False
        log("🔗 已获取 Discord 授权参数")
        result = page.evaluate(DISCORD_AUTHORIZE_JS, {"query": query, "token": DISCORD_TOKEN}) or {}
        location = result.get("location", "")
        status = result.get("status", 0)
        if status != 200 or not location:
            log(f"❌ Discord 授权失败 (HTTP {status})，DISCORD_TOKEN 可能已失效")
            page.screenshot(path="discord_auth_fail.png")
            return False
        page.goto(location, wait_until="domcontentloaded", timeout=60000)
        handle_cloudflare(page, timeout=120)
        time.sleep(3)
        handle_cloudflare(page, timeout=60)
        if _is_logged_in(page):
            fresh = _read_session_cookie(page)
            if fresh:
                PURATYA_TOKEN = fresh
            log("✅ Discord OAuth 登录成功！已进入 dashboard")
            return True
        log(f"❌ Discord OAuth 回调后未进入 dashboard，当前URL: {page.url}")
        page.screenshot(path="discord_login_fail.png")
        return False
    except Exception as e:
        log(f"❌ Discord OAuth 登录异常: {e}")
        page.screenshot(path="discord_login_error.png")
        return False

def _read_session_cookie(page):
    """从浏览器上下文读取当前登录会话 cookie 值"""
    try:
        for c in page.context.cookies():
            if c.get('name') == COOKIE_NAME and c.get('value'):
                return c['value']
    except Exception:
        pass
    return ""

def _is_logged_in(page, verbose=False):
    """通过 /api/dashboard 判断 cookie 登录态是否有效"""
    try:
        res = page.evaluate(
            """
            async () => {
                const r = await fetch('/api/dashboard', {credentials: 'include', cache: 'no-store'});
                return {ok: r.ok, status: r.status};
            }
            """
        )
        if verbose:
            log(f"🔍 登录检测: /dashboard={res.get('status') if res else 'no-result'}, url={page.url}")
        return bool(res and res.get("ok"))
    except Exception as e:
        if verbose:
            log(f"🔍 登录检测异常: {e}, url={page.url}")
        return False

def refresh_token_via_discord():
    """Cookie 失效时，用 DISCORD_TOKEN 走 Discord OAuth 换新登录 cookie（纯 HTTP，仅用于登录）"""
    if not DISCORD_TOKEN:
        log("🔑 未配置 DISCORD_TOKEN，无法自动换新")
        return None
    dc = DISCORD_TOKEN.split(",")[-1].strip()
    log("🔑 通过 Discord OAuth 换新登录 cookie...")
    sess = requests.Session()
    proxies_d = {"http": PROXY_SERVER, "https": PROXY_SERVER} if IS_PROXY else None
    ua = {"User-Agent": DEFAULT_UA}
    try:
        r1 = sess.get(f"{BASE_URL}/api/auth/login", headers=ua, allow_redirects=False, timeout=30)
        loc1 = r1.headers.get("Location") or ""
        if not loc1:
            log(f"🔑 /api/auth/login 未跳转 (status={r1.status})")
            return None
        r2 = sess.get(loc1 if loc1.startswith("http") else BASE_URL + loc1,
                      headers=ua, allow_redirects=False, timeout=30)
        loc2 = r2.headers.get("Location") or ""
        if "discord.com/oauth2/authorize" not in loc2:
            log(f"🔑 未跳转到 Discord 授权页: {loc2[:120]}")
            return None
        state = re.findall(r"[?&]state=([^&]+)", loc2)
        state = state[0] if state else ""
        if not state:
            log("🔑 未能解析 OAuth state")
            return None
        log("🔑 已获取 OAuth state")
        auth_query = {
            "client_id": OAUTH_CLIENT_ID,
            "response_type": "code",
            "redirect_uri": OAUTH_REDIRECT_URI,
            "scope": OAUTH_SCOPE,
            "state": state,
        }
        auth_url = DISCORD_AUTHORIZE + "?" + "&".join(f"{k}={requests.utils.quote(str(v), safe='')}" for k, v in auth_query.items())
        dresp = requests.post(
            auth_url,
            headers={
                "Authorization": dc,
                "Content-Type": "application/json",
                "Origin": "https://discord.com",
                "Referer": auth_url,
                "User-Agent": DEFAULT_UA,
                "x-discord-locale": "zh-CN",
            },
            json={
                "permissions": "0",
                "authorize": True,
                "integration_type": 0,
                "location_context": {"guild_id": "10000", "channel_id": "10000", "channel_type": 10000},
            },
            proxies=proxies_d, timeout=20)
        if dresp.status_code != 200:
            log(f"🔑 Discord 授权失败: HTTP {dresp.status_code} - {dresp.text[:200]}")
            return None
        callback = (dresp.json() or {}).get("location") or ""
        if not callback:
            log(f"🔑 Discord 授权响应中未找到 location: {dresp.text[:200]}")
            return None
        log("🔑 已拿到回调 URL")
        cb = sess.get(callback, headers=ua, allow_redirects=True, timeout=30)
        code = ""
        for u in [cb.url] + [r.url for r in cb.history]:
            m = re.findall(r"[?&]code=([^&]+)", u or "")
            if m:
                code = m[0]
                break
        if not code:
            log(f"🔑 回调未返回授权码 (status={cb.status_code}, final={cb.url[:120]})")
            return None
        ex = sess.post(f"{BASE_URL}/api/auth/exchange", headers={**ua, "Content-Type": "application/json"},
                       json={"code": code}, timeout=30)
        new_token = ""
        try:
            new_token = (ex.json() or {}).get("token") or ""
        except Exception:
            pass
        if not new_token:
            for c in sess.cookies:
                if c.name == COOKIE_NAME:
                    new_token = c.value or ""
        if not new_token:
            log(f"🔑 /api/auth/exchange 未返回 token (status={ex.status_code}): {ex.text[:200]}")
            return None
        log(f"🔑 已获取新登录 cookie (len={len(new_token)})")
        return new_token
    except Exception as e:
        log(f"🔑 Discord OAuth 换新异常: {e}")
        return None

def write_token_to_secret(new_token):
    """把新 cookie 写回 GitHub Secret PURATYA_TOKEN（需 REPO_TOKEN，且 GITHUB_REPOSITORY 存在）"""
    if not new_token or not REPO_TOKEN:
        log("🔑 未配置 REPO_TOKEN，跳过写回，请手动更新 Secret PURATYA_TOKEN")
        return False
    repo = os.environ.get("GITHUB_REPOSITORY") or ""
    if not repo:
        log("🔑 非 GitHub Actions 环境，跳过写回")
        return False
    try:
        import subprocess
        r = subprocess.run(
            ["gh", "secret", "set", "PURATYA_TOKEN", "--body", new_token, "--repo", repo],
            env={**os.environ, "GH_TOKEN": REPO_TOKEN},
            capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            log(f"🔑 新 cookie 已写回 GitHub Secret PURATYA_TOKEN (len={len(new_token)})")
            return True
        log(f"🔑 写回失败: {(r.stderr or r.stdout or '')[:200]}")
        return False
    except Exception as e:
        log(f"🔑 写回异常: {e}")
        return False

def fetch_dashboard(page):
    """读取 dashboard 数据（bots + sites）"""
    try:
        res = page.evaluate(
            """
            async () => {
                const r = await fetch('/api/dashboard', {credentials: 'include', cache: 'no-store'});
                const text = await r.text();
                let data = null;
                try { data = JSON.parse(text); } catch (e) { data = null; }
                return {ok: r.ok, status: r.status, data: data};
            }
            """
        )
    except Exception as e:
        log(f"❌ 读取 dashboard 失败: {e}")
        return None
    if not res or not res.get("ok"):
        log(f"❌ dashboard 接口异常: {res.get('status') if res else 'no result'}")
        return None
    return res.get("data") if isinstance(res.get("data"), dict) else None

def get_targets(page):
    """返回待续期目标列表 [{kind, id, key, name, tab, remaining, last, exempt}]"""
    dash = fetch_dashboard(page)
    if not dash:
        return []
    targets = []
    bots = []
    block = dash.get("bots")
    if isinstance(block, dict) and isinstance(block.get("bots"), list):
        bots = block["bots"]
    elif isinstance(block, list):
        bots = block
    sites = dash.get("sites") if isinstance(dash.get("sites"), list) else []
    for it in bots:
        if not isinstance(it, dict) or it.get("id") is None:
            continue
        timer = it.get("timer") if isinstance(it.get("timer"), dict) else {}
        targets.append({
            "kind": "bot", "id": it["id"], "key": f"bot-{it['id']}",
            "name": str(it.get("name") or it["id"]),
            "tab": "bots",
            "remaining": timer.get("remaining_hours"),
            "stop_at": timer.get("stop_at"),
            "last": timer.get("last_renewed_at"),
            "exempt": bool(timer.get("exempt")),
        })
    for it in sites:
        if not isinstance(it, dict) or it.get("id") is None:
            continue
        timer = it.get("timer") if isinstance(it.get("timer"), dict) else {}
        targets.append({
            "kind": "site", "id": it["id"], "key": f"site-{it['id']}",
            "name": str(it.get("display_name") or it.get("name") or it["id"]),
            "tab": "web",
            "remaining": timer.get("remaining_hours"),
            "stop_at": timer.get("stop_at"),
            "last": timer.get("last_renewed_at"),
            "exempt": bool(timer.get("exempt")),
        })
    return targets

def _fmt_stop_utc8(stop_at):
    if not stop_at:
        return "未知"
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})", str(stop_at))
    if not m:
        return str(stop_at)
    try:
        dt = datetime.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                               int(m.group(4)), int(m.group(5)), tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(stop_at)

def _switch_tab(page, tab):
    """切换 dashboard tab（bot / web）"""
    try:
        page.evaluate(
            "(t) => { localStorage.setItem('dashboardTab', t);"
            " localStorage.setItem('lang', 'zh');"
            " localStorage.setItem('i18nextLng', 'zh'); }", tab)
        page.reload(wait_until="domcontentloaded", timeout=60000)
        handle_cloudflare(page, timeout=60)
        time.sleep(3)
    except Exception as e:
        log(f"⚠️ 切换 tab {tab} 异常: {e}")

def _prepare_next_renew_button(page, done_keys):
    """找到当前 tab 上下一个未处理的续期按钮，标记 data-puratya-target 并返回 {key, title}"""
    return page.evaluate(
        """
        (args) => {
            const words = args.words, done = args.done;
            const btns = document.querySelectorAll('button');
            for (const b of btns) {
                const txt = (b.innerText || '').replace(/\\s+/g, '');
                if (!txt) continue;
                if (!words.some(w => txt.includes(w))) continue;
                if (b.disabled) continue;
                const card = b.closest('[data-zoom-id]');
                const key = card ? card.getAttribute('data-zoom-id') : ('text:' + txt);
                if (done.includes(key)) continue;
                b.scrollIntoView({block: 'center', inline: 'center'});
                b.setAttribute('data-puratya-target', '1');
                const titleEl = card ? card.querySelector('[class*="__title"]') : null;
                return {key: key, title: titleEl ? (titleEl.innerText || '').trim() : key};
            }
            return null;
        }
        """,
        {"words": RENEW_WORDS, "done": sorted(done_keys)},
    )

def _verify_renewed(page, key, old_last, old_remaining, timeout=30):
    """轮询 /api/dashboard 确认续期生效（last_renewed_at 变化或 remaining_hours 上升）"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(3)
        for t in get_targets(page):
            if t["key"] != key:
                continue
            if t["last"] != old_last:
                return True, t
            try:
                if float(t["remaining"]) > float(old_remaining):
                    return True, t
            except (TypeError, ValueError):
                pass
    return False, None

def renew_target(page, target):
    """点击单个卡片的续期按钮 → 弹窗 Turnstile → 确认续期生效"""
    log(f"➡ 续期 {target['name']} [{target['key']}]...")
    try:
        page.locator('button[data-puratya-target="1"]').first.click(timeout=10000)
    except Exception as e:
        log(f"❌ 点击续期按钮失败: {e}")
        page.evaluate(
            "() => { const b = document.querySelector('button[data-puratya-target=\"1\"]');"
            " if (b) b.removeAttribute('data-puratya-target'); }")
        return False

    handle_cloudflare(page, timeout=60)
    if not solve_modal_turnstile(page, timeout=150):
        log("⚠️ Turnstile 未确认通过，尝试取消弹窗后判定失败...")
        page.screenshot(path="turnstile_timeout.png")
        if modal_open(page):
            cancel_modal(page)
        return False

    # token 已生成，站点前端会自动提交续期请求；等待其生效
    ok, updated = _verify_renewed(page, target["key"], target["last"], target["remaining"], timeout=30)
    if not ok and modal_open(page):
        # 弹窗仍未关闭 → 可能提交失败，取消后重试判定
        cancel_modal(page)
        time.sleep(2)
        ok, updated = _verify_renewed(page, target["key"], target["last"], target["remaining"], timeout=15)
    if ok:
        log(f"✅ {target['name']}: {target['remaining']}h → {updated['remaining']}h")
        return True
    log(f"❌ {target['name']}: 计时器未变化，续期未生效")
    return False

def renew_all(page):
    """遍历 bots / web 两个 tab，逐个续期。返回 (成功数, 总数, 明细行)"""
    targets = get_targets(page)
    if not targets:
        log("❌ 未读取到任何 Bot/网站（cookie 可能已失效）")
        return 0, 0, []
    pending = []
    for t in targets:
        if t["exempt"]:
            continue
        try:
            rem = float(t["remaining"] or 0)
        except (TypeError, ValueError):
            rem = 0
        if rem >= RENEW_THRESHOLD_H:
            log(f"⏭ API 巡检: {t['name']} 剩余 {rem:.0f}h ≥ {RENEW_THRESHOLD_H}h，跳过浏览器续期")
            continue
        pending.append(t)
    log(f"📋 API 巡检: 共 {len(targets)} 个目标，{len(pending)} 个剩余 < {RENEW_THRESHOLD_H}h 需要续期")

    success = 0
    total = 0
    lines = []
    done_keys = set()
    for tab in RENEW_TABS:
        tab_targets = [t for t in pending if t["tab"] == tab]
        if not tab_targets:
            continue
        _switch_tab(page, tab)
        for target in tab_targets:
            total += 1
            prep = _prepare_next_renew_button(page, done_keys)
            if not prep or prep.get("key") != target["key"]:
                # 卡片顺序可能与列表不一致，找不到就按当前顺序兜底
                prep = _prepare_next_renew_button(page, set())
            if not prep:
                lines.append(f"❌ {target['name']}: 未找到续期按钮")
                continue
            done_keys.add(prep.get("key") or target["key"])
            if renew_target(page, target):
                success += 1
                lines.append(f"✅ {target['name']}: {target['remaining']}h → 续期成功")
            else:
                lines.append(f"❌ {target['name']}: 续期失败")
        for t in targets:
            if t["exempt"]:
                lines.append(f"⏭ {t['name']}: always-on 免续期")
    return success, total, lines

def login(page):
    """Puratya 只支持 Discord OAuth，无法账号密码登录，只能注入 cookie"""
    global PURATYA_TOKEN
    if not PURATYA_TOKEN:
        log("❌ 缺少登录凭证（PURATYA_TOKEN / COOKIE_VALUE）")
        return False
    log("📇 注入 Cookie 登录...")
    try:
        page.context.add_cookies([{
            'name': COOKIE_NAME,
            'value': PURATYA_TOKEN,
            'domain': COOKIE_DOMAIN,
            'path': '/',
            'expires': int(time.time()) + 3600 * 24 * 30,
            'httpOnly': True,
            'secure': True,
            'sameSite': 'Lax'
        }])
        page.goto(DASH_URL, wait_until="domcontentloaded", timeout=60000)
        handle_cloudflare(page, timeout=240)
        time.sleep(3)
        handle_cloudflare(page, timeout=60)
        try:
            page.evaluate("() => { localStorage.setItem('lang', 'zh');"
                          " localStorage.setItem('i18nextLng', 'zh'); }")
        except Exception:
            pass
        if _is_logged_in(page, verbose=True):
            log("✅ Cookie 登录成功！当前已到达 dashboard 页面")
            return True
        log("❌ Cookie 失效，尝试 Discord OAuth 备用登录...")
        if discord_login(page):
            write_token_to_secret(PURATYA_TOKEN)
            return True
        fresh = refresh_token_via_discord()
        if fresh:
            PURATYA_TOKEN = fresh
            write_token_to_secret(fresh)
            page.context.add_cookies([{
                'name': COOKIE_NAME,
                'value': fresh,
                'domain': COOKIE_DOMAIN,
                'path': '/',
                'expires': int(time.time()) + 3600 * 24 * 30,
                'httpOnly': True,
                'secure': True,
                'sameSite': 'Lax'
            }])
            page.goto(DASH_URL, wait_until="domcontentloaded", timeout=60000)
            handle_cloudflare(page, timeout=120)
            time.sleep(3)
            if _is_logged_in(page, verbose=True):
                log("✅ Discord OAuth 换新登录成功！")
                return True
        log("❌ 登录失败（Cookie 失效且换新未成功）")
        page.screenshot(path="login_fail.png")
        return False
    except Exception as e:
        log(f"❌ Cookie 登录异常: {e}")
        page.screenshot(path="login_fail.png")
        return False

def main():
    log(f"🔍 凭证检测: PURATYA_TOKEN={'已配置' if PURATYA_TOKEN else '未配置'}")
    if not PURATYA_TOKEN:
        log("❌ 缺少登录凭证")
        sys.exit(1)

    with sync_playwright() as p:
        browser = None
        try:
            if IS_PROXY:
                log(f"⚙️ 代理已启用: {PROXY_SERVER}")
            else:
                log("🌐 直连模式（未使用代理）")

            current_ip = get_current_ip(PROXY_SERVER)
            log(f"🎯 当前出口IP: {current_ip}")

            pre_ok, pending = api_preflight()
            if pre_ok and not pending:
                log(f"✅ API 巡检完成：所有目标剩余 ≥ {RENEW_THRESHOLD_H}h，无需续期，不启动浏览器、不通知")
                sys.exit(0)

            log("🚀 启动反检测内核浏览器...")
            browser, page = open_browser(p)

            if not login(page):
                send_telegram_notification("❌ 登录失败", "-", "-", current_ip)
                sys.exit(1)

            targets = get_targets(page)
            if not targets:
                log("❌ 未读取到 dashboard 数据，退出。")
                send_telegram_notification("❌ 未读取到数据", "-", "-", current_ip)
                sys.exit(1)
            old_due = "、".join(f"{t['name']} 到期 {_fmt_stop_utc8(t['stop_at'])}" for t in targets)

            log("🚀 开始续期...")
            success, total, lines = renew_all(page)

            new_targets = get_targets(page)
            new_due = "、".join(
                f"{t['name']} 到期 {_fmt_stop_utc8(t['stop_at'])}" for t in new_targets) or old_due

            if total == 0:
                status = "ℹ️ 没有需要续期的 Bot/网站"
            elif success == total:
                status = f"✅ 续期成功（{success}/{total}）"
            elif success > 0:
                status = f"⚠️ 部分成功（{success}/{total}）"
            else:
                status = "❌ 续期失败"

            for line in lines:
                log(line)
            send_telegram_notification(status, old_due, new_due, current_ip)

            if success == total:
                sys.exit(0)
            else:
                sys.exit(1)
        except Exception as e:
            log(f"❌ 浏览器启动出错: {e}")
            sys.exit(1)
        finally:
            if browser:
                try:
                    browser.close()
                except Exception:
                    pass

if __name__ == "__main__":
    main()
