# 运维 · 阿里云 ECS 部署（微信客服网关）

> 目标：买域名 + 轻量 ECS，把 `gateway` 固定跑起来，企微回调只配一次，不用每次改。
> 适用：MVP 试点（单实例）。RDS / Redis / Milvus / OSS / 负载均衡 **暂不上**，等客户多了再加。

---

## 0. 分工

| 谁 | 做什么 |
|---|---|
| **你** | 买域名 + 轻量 ECS；提交 ICP 备案；把 **域名** 和 **ECS 公网 IP** 发我 |
| **我** | 在 ECS 上部署网关、配 Nginx/HTTPS、改企微回调 + 可信 IP，一次定死 |

---

## 1. 你侧：采购 + 备案（可并行）

### 1.1 买域名（约 10 分钟）
阿里云买一个 `.com/.cn`，一年几十~一百多。记下域名，下文用 `kf.你的域名.com`。

### 1.2 买轻量应用服务器
- 地域与域名一致
- 规格：2 核 4G（试点够用）
- 镜像：**Ubuntu 22.04**
- 记下：**公网 IP** + **SSH 登录方式**（口令或密钥）

### 1.3 备案（时间成本，提前做）
域名解析到**中国大陆 ECS 必须 ICP 备案**。在阿里云备案系统提交，约 1–2 周。
备案期间可用 IP / 临时域名调试，**正式上线前必须完成**。

---

## 2. 部署（拿到域名 + IP 后执行）

### 2.1 基础环境（SSH 登录后）
```bash
# Python 3.11（项目 .venv 是 3.11，需对齐）
sudo apt update
sudo apt install -y python3.11 python3.11-venv python3.11-dev
# 反向代理 + 免费 HTTPS
sudo apt install -y nginx certbot python3-certbot-nginx
# 防火墙
sudo ufw allow 22,80,443/tcp
```
> **不装 Redis。** 防抖当前用 `InMemoryBackend`（见 `gateway/pipeline.py`），空 `REDIS_URL` 也能跑；Redis 是预留生产后端，MVP 单实例不需要。

### 2.2 传代码（不含本地环境）
```bash
# 方式 A：git clone（推荐，.env 不入库）
git clone <你的仓库地址> /opt/ai-kf
cd /opt/ai-kf
# 方式 B：rsync（排除本地产物）
rsync -avz --exclude '.venv' --exclude '.dev_run' --exclude '.git' \
  --exclude '.env' --exclude 'data/' --exclude '*.db' \
  --exclude '.kf_cursor.json' --exclude '__pycache__' --exclude '.workbuddy' \
  /本地项目/ 用户@ECS_IP:/opt/ai-kf/
# 注意：切勿同步本机 `.kf_cursor.json`，否则会把线上 sync 游标打回旧位点，
# 历史消息整批重放，客服会「卡住」很久才回（或回一堆旧冒烟话术）。
```

### 2.3 装依赖
```bash
cd /opt/ai-kf
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```
> `requirements.txt` 已 freeze（24 个包，无 redis/PG/向量库客户端）。`pytest` 仅开发期，可忽略。

### 2.4 配 `.env`
复制本机 `.env` 到 `/opt/ai-kf/.env`，改以下几项：
```env
PUBLIC_BASE_URL=https://kf.你的域名.com
APP_PORT=8000
WORKBENCH_TOKEN=<固定一个值，别留 change-me>   # 否则工作台地址每次重启变
ADVISOR_USERIDS=DaXiong|jin                    # 营养师企微 userid；工作台隔离 + Bot 推送
DATABASE_URL=sqlite:///./data/ai_kf.db           # 上线用干净库，别拷 dev.db
# DASHSCOPE_API_KEY / WEWORK_* 与企微后台一致
```
> 其余变量见 `.env.example`。`REDIS_URL` 留空即可（不装 Redis）。

### 2.5 起服务（systemd + uvicorn 单进程）
`/etc/systemd/system/ai-kf.service`：
```ini
[Unit]
Description=AI 微信客服网关
After=network.target

[Service]
WorkingDirectory=/opt/ai-kf
ExecStart=/opt/ai-kf/.venv/bin/python -m gateway.webhook.main
Environment=APP_PORT=8000
Restart=always
User=root
# 停机和启动都给 90 秒。补拉和关停冲刷要在这之前结束，
# 已经在飞的模型调用会等完，不会被提前取消。
TimeoutStopSec=90
TimeoutStartSec=90
# 探活：curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/health
# 启动补拉期间是 503，宽限同样 90 秒；补拉结束才是 200。

[Install]
WantedBy=multi-user.target
```
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ai-kf
sudo systemctl status ai-kf   # 期望 active(running)
journalctl -u ai-kf -f        # 看日志
```
> 当前启动方式就是 `python -m gateway.webhook.main`（内部 `uvicorn.run`，单进程）。**不是 gunicorn 骨架**，MVP 先单进程；后续要更高并发再换 `gunicorn -k uvicorn.workers.UvicornWorker`。

### 2.6 Nginx 反代 + HTTPS
`/etc/nginx/sites-available/ai-kf`：
```nginx
server {
    listen 80;
    server_name kf.你的域名.com;
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```
```bash
sudo ln -s /etc/nginx/sites-available/ai-kf /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
# 免费证书（自动改 80→443 并重写）
sudo certbot --nginx -d kf.你的域名.com
```
证书 90 天，`certbot renew --dry-run` 验证自动续期。

### 2.7 企微后台（微信客服 / 回调）
- 回调 URL：`https://kf.你的域名.com/wecom/kf/callback`
- Token / EncodingAESKey / CorpId 与 `.env` 的 `WEWORK_*` 一致
- **可信 IP：填 ECS 公网 IP**
- 点「验证 URL」→ 通过即固定，以后重启服务不用再改

### 2.8 验收
```bash
curl -s -o /dev/null -w '%{http_code}\n' https://kf.你的域名.com/docs
# 期望 200
```
微信里对客服发：`空腹血糖 7.8` → 约 10 秒内收到回执即成功。

---

## 3. 三处常见误区（已核实，避免踩坑）

| 误区 | 实情 |
|---|---|
| 防抖必须装 Redis | **错。** 管道写死 `InMemoryBackend()`，空 `REDIS_URL` 能跑；Redis 是预留生产后端，MVP 不装 |
| VL 模型还停在 `qwen-vl-max` 或 `qwen3-vl-plus` | 代码默认已是 `qwen3.8-max`（失败降 `qwen3.7-plus`）。ECS `.env` 若写了 `DASHSCOPE_VL_MODEL=qwen3-vl-plus` 会盖住默认，改成 `qwen3.8-max` 或删掉该行 |
| 用 gunicorn 跑 | **不是现成骨架。** 当前 `python -m gateway.webhook.main` 单进程 uvicorn；上线先 systemd+uvicorn，gunicorn 后续再考虑 |

---

## 4. 已知技术债 / 注意

- **游标 `.kf_cursor.json`**：sync_msg 消费位点文件持久化，重启不丢；但**多实例不适用**（文件态）。
- **重复打卡 pending / 产品入库 wait**：内存态，重启丢失；最坏客户重发一次，可接受。
- **语音转写**：`voice` → `qwen3-asr-flash`（Base64，**无需自建 OSS**）；ECS 建议装 `ffmpeg`（amr/silk→wav）。失败回「没听清」类话术。
- **数据库**：默认 SQLite 单文件，试点够用；客户多了换 PostgreSQL（代码支持，`DATABASE_URL` 切 PG 即可），但 `record_type_config` 的 PG 实现按 `settings.py` 注释仍是内存版，上线前需补。
- **监控**：建议加进程存活 + 企微回调可用性的最简探活（curl `/docs`）。

---

## 5. 和「本机 + Cloudflare 隧道」对比

| | 本机 + CF 隧道（现方案） | 域名 + ECS（本清单） |
|---|---|---|
| 地址 | 每次变（quick）或固定（named） | 固定 `kf.你的域名.com` |
| 机器 | 本机常开 | ECS 7×24 |
| 可信 IP | 隧道 IP 不稳 | ECS 公网 IP 稳定 |
| 备案 | 源站在家一般不需 | 域名→大陆 ECS **必须** |
| 适合 | 继续开发 | 真上线 |

域名和 ECS 公网 IP 发我后，我按第 2 节把部署 + 企微回调配到不用再改为止。
