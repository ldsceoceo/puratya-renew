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

def solve_modal_turnstile(page, timeout=90):
    """处理续期弹窗「確認しています…」里的 Turnstile 验证"""
    log("🛡️ 开始处理 Turnstile 验证...")
    start = time.time()
    last_click = 0
    clicks = 0
    no_frame_seconds = 0
    while time.time() - start < timeout:
        # 1) token 已生成 → 验证通过
        if _get_turnstile_token(page):
            log("✅ Turnstile 验证通过！")
            return True
        frames = _find_visible_cf_frames(page)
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
        if clicks > 0 and time.time() - last_click > 4 and not _cf_checkbox_visible(page):
            time.sleep(2)
            if not _cf_checkbox_visible(page):
                log("✅ Turnstile 复选框已消失，视为验证通过！")
                return True
        # 3) 存在可见验证框时，每隔几秒重试点击
        if time.time() - last_click > 6 and _cf_checkbox_visible(page):
            log(f"🖱️ 点击 Turnstile 复选框（第 {clicks + 1} 次）...")
            if _click_cf_checkbox(page, frames[-1]):
                clicks += 1
                last_click = time.time()
                time.sleep(random.uniform(3, 5))
                continue
        # 4) 长时间检测不到可点击的复选框时，直接坐标点击兜底
        if clicks == 0 and time.time() - start > 20 and time.time() - last_click > 6:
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

def _is_logged_in(page):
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
        return bool(res and res.get("ok"))
    except Exception:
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
    if not solve_modal_turnstile(page, timeout=90):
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
    pending = [t for t in targets if not t["exempt"]]
    log(f"📋 共 {len(targets)} 个目标，其中 {len(pending)} 个需要续期")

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
        if _is_logged_in(page):
            log("✅ Cookie 登录成功！当前已到达 dashboard 页面")
            return True
        log("❌ Cookie 失效，请更换（F12 → 应用程序 → Cookie 复制最新值）")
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
