# 固定企微回调：买域名 + Cloudflare Tunnel（最短清单）

> 目标：回调地址一次配好，以后重启本机服务**不用再改企微后台**。  
> 适用：本机跑 `gateway`（`127.0.0.1:8000`）+ Cloudflare Named Tunnel 对外。

---

## 0. 你要准备什么

- 一张能付款的卡 / 支付宝（买域名）
- 一个邮箱（收域名、Cloudflare 注册信）
- 本机已装 `cloudflared`（你这台已有）
- 项目已能本地启动：`.venv/bin/python -m gateway.webhook.main`

---

## 1. 买域名（约 10 分钟）

任选一家注册商即可，例如：

- 国外：Namecheap / Cloudflare Registrar（贵一点但省事，可直接在 CF 买）
- 国内：阿里云 / 腾讯云（若域名要解析到**中国大陆服务器**才必须备案；仅给 Cloudflare Tunnel 用、源站在你家电脑，一般**不必备案**）

建议：买一个便宜的，如 `xxx.xyz` / `xxx.shop` 等一年几块到几十块的即可。  
记下域名，下文用 `你的域名.com` 代替。

---

## 2. 域名接到 Cloudflare（约 5 分钟）

1. 打开 [https://dash.cloudflare.com](https://dash.cloudflare.com) 注册/登录  
2. **Add a site** → 输入 `你的域名.com` → 选 **Free** 套餐  
3. Cloudflare 给出两个 NS，例如 `xxx.ns.cloudflare.com`  
4. 回到域名注册商，把域名的 **DNS 服务器 / NS** 改成 Cloudflare 给的那两个  
5. 等状态变绿（Active），通常几分钟到几小时  

---

## 3. 本机登录 Cloudflare（一次性）

在终端执行（会打开浏览器授权）：

```bash
cloudflared tunnel login
```

授权成功后应出现：`~/.cloudflared/cert.pem`

---

## 4. 创建固定隧道并绑主机名

把 `ai-kf`、`kf.你的域名.com` 换成你喜欢的名字（子域随意，建议短一点）：

```bash
cloudflared tunnel create ai-kf
cloudflared tunnel route dns ai-kf kf.你的域名.com
```

第一条会打印 **Tunnel ID**，并在 `~/.cloudflared/` 下生成 `<TunnelID>.json`。

---

## 5. 写配置文件

创建 `~/.cloudflared/config.yml`（路径和 ID 按你机器上实际文件改）：

```yaml
tunnel: ai-kf
credentials-file: /Users/blair/.cloudflared/<TunnelID>.json

ingress:
  - hostname: kf.你的域名.com
    service: http://127.0.0.1:8000
  - service: http_status:404
```

---

## 6. 启动（以后每次两步）

终端 1 — 业务：

```bash
cd "/Users/blair/AI微信客服项目"
.venv/bin/python -m gateway.webhook.main
```

终端 2 — 隧道：

```bash
cloudflared tunnel run ai-kf
```

自检：

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://kf.你的域名.com/docs
# 期望 200
```

---

## 7. 改项目与企微（只做一次）

### 项目 `.env`

```env
PUBLIC_BASE_URL=https://kf.你的域名.com
APP_PORT=8000
```

改完后**重启** `gateway.webhook.main`。

### 企微后台（微信客服 / 回调）

回调 URL 固定为：

```text
https://kf.你的域名.com/wecom/kf/callback
```

Token、EncodingAESKey 与 `.env` 里一致。保存并通过「验证 URL」。

---

## 8. 验收

微信里对客服发：`空腹血糖 7.8`  
应在约 10 秒内收到回执。  

之后即使重启电脑：只要再执行第 6 步两个命令，**企微回调不用改**。

---

## 常见坑

| 现象 | 处理 |
|---|---|
| `tunnel login` 失败 | 浏览器换网络/关代理再试；确认写出了 `cert.pem` |
| DNS 一直 Pending | NS 没改对，或还在生效中，等一等再 `route dns` |
| 隧道通但企微验证失败 | Token/AESKey/CorpId 不一致；或本机 8000 没起来 |
| H5 链接还是旧 trycloudflare 地址 | `.env` 的 `PUBLIC_BASE_URL` 没改或没重启网关 |
| 想开机自启 | 以后再加 `launchd`/`brew services`；验收期手动开即可 |

---

## 和现在「临时隧道」的对比

| | Quick Tunnel（现在） | Named Tunnel（本清单） |
|---|---|---|
| 地址 | 每次变 | 固定 `kf.你的域名.com` |
| 要不要域名 | 不要 | 要（便宜一个就行） |
| 要不要 Cloudflare 账号 | 不要 | 要（免费） |
| 企微回调 | 每次可能要改 | 配一次 |

域名买好、NS 切到 Cloudflare 之后，把域名和你定的子域（如 `kf.xxx.com`）发我，我可以按你的 Tunnel ID 帮你核对 `config.yml` 和 `.env` 是否写对。
