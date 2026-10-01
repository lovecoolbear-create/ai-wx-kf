"""对外一页说明：普通人怎么用 / 顾问怎么挂 / 边界是什么

GET /about — 公开页，无需令牌。
"""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter(tags=["public"])

_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>私域动态健康助理 · 怎么用</title>
<style>
:root {
  --bg:#f3efe8; --ink:#1c1916; --muted:#6a635c; --line:#ddd4c8;
  --card:#fffcf7; --accent:#2c5f4a; --accent-soft:#e5f0ea;
  --warn:#7a2e2e; --pad:max(20px, env(safe-area-inset-left));
  --padr:max(20px, env(safe-area-inset-right));
}
* { box-sizing:border-box; }
html { -webkit-text-size-adjust:100%; }
body {
  margin:0; color:var(--ink); font-family:"PingFang SC","Noto Sans SC",sans-serif;
  font-size:16px; line-height:1.55;
  background:
    radial-gradient(1200px 600px at 10% -10%, #dfece4 0%, transparent 55%),
    radial-gradient(900px 500px at 100% 0%, #efe6d8 0%, transparent 50%),
    var(--bg);
}
.wrap { max-width:720px; margin:0 auto; padding:28px var(--padr) 64px var(--pad); }
.brand {
  font-size:13px; letter-spacing:.14em; text-transform:uppercase;
  color:var(--accent); font-weight:600; margin:0 0 10px;
}
h1 {
  margin:0 0 12px; font-size:clamp(28px, 6vw, 40px); line-height:1.2;
  font-weight:650; letter-spacing:-.02em;
}
.lead { margin:0 0 28px; color:var(--muted); font-size:17px; max-width:34em; }
.grid { display:grid; gap:14px; }
@media (min-width:640px) { .grid.two { grid-template-columns:1fr 1fr; } }
.card {
  background:var(--card); border:1px solid var(--line); border-radius:14px;
  padding:18px 18px 16px; box-shadow:0 1px 0 rgba(28,25,22,.03);
}
.card h2 { margin:0 0 8px; font-size:18px; font-weight:650; }
.card p { margin:0 0 8px; color:var(--muted); font-size:15px; }
.card ul { margin:8px 0 0; padding-left:1.15em; color:var(--ink); }
.card li { margin:6px 0; }
.tag {
  display:inline-block; font-size:12px; font-weight:600; letter-spacing:.04em;
  color:var(--accent); background:var(--accent-soft); padding:3px 8px;
  border-radius:4px; margin-bottom:10px;
}
.bound {
  margin-top:18px; padding:16px 18px; border-radius:14px;
  background:#f7ecec; border:1px solid #e5c8c8; color:var(--warn);
}
.bound h2 { margin:0 0 8px; font-size:16px; color:var(--warn); }
.bound ul { margin:0; padding-left:1.15em; }
.bound li { margin:6px 0; font-size:15px; }
.foot {
  margin-top:28px; color:var(--muted); font-size:13px;
  border-top:1px solid var(--line); padding-top:16px;
}
.foot a { color:var(--accent); }
</style>
</head><body>
<main class="wrap">
  <p class="brand">私域动态健康助理</p>
  <h1>先自己记清楚，需要时再找顾问</h1>
  <p class="lead">助手帮你懒记录、看趋势；挂上顾问后，重要建议仍由顾问本人发送——不是机器人冒充真人。</p>

  <div class="grid two">
    <section class="card">
      <div class="tag">普通人 · 自用</div>
      <h2>怎么记</h2>
      <p>加企微<strong>健康助手号</strong>，发文字、语音或照片即可。</p>
      <ul>
        <li>血糖 / 血压 / 体重</li>
        <li>吃了什么、运动了多久</li>
        <li>随时打开「健康本」看曲线与摘要</li>
      </ul>
    </section>
    <section class="card">
      <div class="tag">顾问 · 副驾驶</div>
      <h2>怎么挂</h2>
      <p>客户确认挂到你名下后，你在企微会话旁打开侧边栏看档、改草稿。</p>
      <ul>
        <li>日常记账仍可找助手，不必两头跑</li>
        <li>方案 / 异常 / 要你判断 → 找你企微</li>
        <li>发给客户的话，永远是你本人发出</li>
      </ul>
    </section>
  </div>

  <section class="card" style="margin-top:14px">
    <div class="tag">关系怎么走</div>
    <h2>挂顾问 ≠ 丢掉助手</h2>
    <p>助手负责好记、好查；顾问负责真人判断。尽量加顾问<strong>企业微信</strong>（少用个微当主服务），方便以后会话进档案。</p>
  </section>

  <aside class="bound">
    <h2>我们明确不做什么</h2>
    <ul>
      <li>不诊断、不开方、不指导停药或调药</li>
      <li>不荐品、不做商城带货</li>
      <li>不群发催打卡，不冒充顾问闲聊代发</li>
    </ul>
  </aside>

  <p class="foot">
    产品定位见仓库文档 · 种子顾问迁客口径可向团队索取<br>
    演示侧边栏需顾问令牌；个人健康本经助手对话内链接打开。
  </p>
</main>
</body></html>
"""


@router.get("/about", response_class=HTMLResponse)
def about_page() -> HTMLResponse:
    return HTMLResponse(_PAGE)
