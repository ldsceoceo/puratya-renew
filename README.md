## Puratya 自动续期
使用 Github Actions 自动给 [Puratya](https://cloud.puratya.com)（MWS）免费 Discord Bot / 网站续期（7 天免费计时器）。

原理：注入登录 Cookie 进入 dashboard → 真实点击卡片「续期」按钮 → 站点自身弹出 Cloudflare Turnstile（`確認しています…`）→ 用 patchright/playwright 过盾（`page.frames` 穿透框架点复选框，失败退化坐标点击）→ 等待计时器重置。

温馨提示：Puratya 只支持 Discord OAuth 登录，没有账号密码，只能用 Cookie；不要手动调续期 API，官方已加 Cloudflare 验证，纯 HTTP 请求会封号。

## 配置

在仓库 `Settings → Secrets and variables → Actions` 中添加以下 Secrets：

| Secret 名称 | 是否必填 | 说明 |
|---|---|---|
| `PURATYA_TOKEN` | ✅必填 | 登录 Cookie 值（兼容 `COOKIE_VALUE`） |
| `DISCORD_NAME`  | ❌可选 | 账号备注，用于 TG 通知展示 |
| `NODE_LINK`     | ❌可选 | 代理节点地址,例如:vless:// vmess:// trojan:// hysteria2:// anytls:// |
| `TG_BOT_TOKEN`  | ❌可选 | Telegram Bot Token |
| `TG_CHAT_ID`    | ❌可选 | Telegram Chat ID |

`PURATYA_TOKEN` 的获取：登录 [cloud.puratya.com/dash](https://cloud.puratya.com/dash) 后 F12（或右键检查）→ 应用程序/Storage → Cookie → `cloud.puratya.com` 下名为 `__Host-mrtcloud_token` 的值。

### 代理格式（确认在v2rayN里使用正常的节点）

`NODE_LINK` 支持以下任意一种代理协议的完整分享链接（不配置则直连）：

- **VLESS**：`vless://uuid@server:port?security=reality&sni=...&type=ws&...`
- **VMess**：`vmess://base64encoded...`
- **Trojan**：`trojan://password@server:port?sni=...&type=ws&...`
- **tuic**：`tuic://uuid:password@server:port...`
- **anytls**：`anytls://uuid@server:port...`
- **hysteria2**：`hysteria2://base64@server:port...`
- **SOCKS5**：`socks5://user:pass@server:port` 或 `socks://user:pass@server:port`

## 使用

### GitHub Actions 运行步骤

1. Fork 本仓库
2. 在仓库 Secrets 中配置必填的 `PURATYA_TOKEN`，（可选）配置 `TG_BOT_TOKEN`、`TG_CHAT_ID`、`NODE_LINK`、`DISCORD_NAME`
3. Actions 菜单里手动触发 `workflow_dispatch` 验证
4. Bot/网站 7 天到期，cron 默认每周五运行一次（`.github/workflows/renew.yml` 里的 `30 22 * * 5`），可按需调整

### 本地运行

```bash
pip install patchright requests
python -m patchright install chrome
PURATYA_TOKEN="cookie值" python app.py   # 会弹出真实 Chrome 窗口
```

---

**⚠️ 免责声明**：本脚本仅供学习交流使用，使用者需遵守 [Puratya](https://cloud.puratya.com) 的服务条款。因使用本脚本造成的任何问题，作者不承担任何责任。
