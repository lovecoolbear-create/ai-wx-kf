# 固定企微回调：两种做法

> **目标：** 回调地址一次配好，服务重启也不用改企微后台。  
> **现网结论（2026-10-01）：** 生产已用 **阿里云 ECS + Nginx + Let’s Encrypt + `landmill.com`** 达成，**不必再装 Cloudflare Named Tunnel**。  
> CF Tunnel 仅作：**本机调试**，或 **备案主体与企微主体暂未对齐** 时的过渡。

---

## A. 现网（推荐，已落地）

| 项 | 值 |
|---|---|
| 源站 | ECS `/opt/ai-wx-kf`，uvicorn `127.0.0.1:8000` |
| 反代 | Nginx `ai-wx-kf` → 8000 |
| HTTPS | Certbot（`landmill.com` / `www.landmill.com`） |
| 对外 | `PUBLIC_BASE_URL=https://landmill.com` |
| 企微回调 | `https://landmill.com/wecom/kf/callback` |
| 存档回调（骨架） | `https://landmill.com/wecom/archive/callback` |
| 对外说明 | `https://landmill.com/about` |
| 侧边栏 | `https://landmill.com/sidebar?t=…&u=…` |

维护见 [`阿里云ECS部署.md`](./阿里云ECS部署.md)。

**注意：** `kf.landmill.com` 曾写在 Nginx `server_name`，但 DNS 未解析；现网统一用 apex / www 即可，勿再配成回调。

**Phase 0 提醒：** 正式「客户联系 + 会话存档」要求备案域名主体与企微企业主体一致/关联。若 `landmill.com` 主体对不上，再考虑换同主体域名，或临时走下方 B。

---

## B. Cloudflare Named Tunnel（可选）

适用：

- 网关暂时跑在**家用电脑 / 无公网 IP**；或  
- 需要临时固定 HTTPS，又不便改 DNS 到 ECS。

### 准备

- Cloudflare 账号 + 已接入 CF 的域名（Free 即可）  
- 本机已装 `cloudflared`  
- 项目可本地启动：`.venv/bin/python -m gateway.webhook.main`

### 步骤摘要

```bash
cloudflared tunnel login
cloudflared tunnel create ai-kf
cloudflared tunnel route dns ai-kf kf.你的域名.com
```

`~/.cloudflared/config.yml` 示例：

```yaml
tunnel: ai-kf
credentials-file: /Users/你/.cloudflared/<TunnelID>.json

ingress:
  - hostname: kf.你的域名.com
    service: http://127.0.0.1:8000
  - service: http_status:404
```

```bash
cloudflared tunnel run ai-kf
```

`.env`：

```env
PUBLIC_BASE_URL=https://kf.你的域名.com
APP_PORT=8000
```

企微回调：`https://kf.你的域名.com/wecom/kf/callback`

自检：`curl -s -o /dev/null -w '%{http_code}\n' https://kf.你的域名.com/about` → 期望 200。

域名 NS 切到 Cloudflare、子域定好后，把域名发我，可帮你核对 `config.yml` / `.env`。

---

## 和「临时 Quick Tunnel」对比

| | Quick Tunnel | Named Tunnel (B) | ECS + Nginx (A，现网) |
|---|---|---|---|
| 地址 | 每次变 | 固定子域 | 固定 `landmill.com` |
| 要域名 / CF | 否 | 要 | 域名要；CF 不要 |
| 企微回调 | 常改 | 配一次 | 配一次（已配） |
| 适合 | 临时演示 | 本机 / 过渡 | **生产试点** |

---

## 验收（现网）

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://landmill.com/about
# 200
```

微信客服发：`空腹血糖 7.8` → 约 10 秒内有回执。
