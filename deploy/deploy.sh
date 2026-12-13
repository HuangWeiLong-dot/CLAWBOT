#!/usr/bin/env bash
# ClawBot 一键部署脚本（在笔记本 Git Bash 里跑）
# 做四件事：装 OpenClaw（若缺）→ 拷代码 → 注册 systemd timer → 输出后续手动步骤
set -euo pipefail

REMOTE=aliyun
APP_DIR=/srv/stacks/clawbot/app
ENV_DIR=/srv/stacks/clawbot/env
LOCAL_DIR="$(cd "$(dirname "$0")/.." && pwd)"

echo "==> 1/4 检查远端 OpenClaw 与 Node"
ssh $REMOTE 'bash -s' <<'EOF'
set -e
export PATH=/root/.nvm/versions/node/v24.21.0/bin:$PATH 2>/dev/null || true
if ! command -v openclaw >/dev/null 2>&1; then
  echo "  未安装 openclaw，开始安装（npmmirror）"
  npm install -g openclaw@latest --registry=https://registry.npmmirror.com
fi
node --version
openclaw --version
EOF

echo "==> 2/4 拷贝代码到 $REMOTE:$APP_DIR"
ssh $REMOTE "mkdir -p $APP_DIR $ENV_DIR/data"
rsync -av --exclude data --exclude '__pycache__' \
  "$LOCAL_DIR/clawbot-github/" "$REMOTE:$APP_DIR/"
rsync -av "$LOCAL_DIR/deploy/clawbot-github-notify.service" \
  "$LOCAL_DIR/deploy/clawbot-github-notify.timer" "$REMOTE:/etc/systemd/system/"

echo "==> 3/4 注册 systemd timer"
ssh $REMOTE 'systemctl daemon-reload && \
  systemctl enable --now clawbot-github-notify.timer && \
  systemctl list-timers clawbot-github-notify.timer --no-pager'

echo "==> 4/4 完成。剩余手动步骤（需要人工交互）："
cat <<'STEPS'
  a) 环境变量：编辑服务器 /srv/stacks/clawbot/env/clawbot.env，填入：
       GITHUB_TOKEN=gho_xxx          # 需要 notifications scope
       CLAWBOT_SEND_MODE=auto
       CLAWBOT_OPENCLAW_TARGET=      # 微信绑定后填 openId（或留空走企微）
       CLAWBOT_WECOM_WEBHOOK_URL=    # 备用：企微群机器人 webhook
  b) OpenClaw 初始化（服务器上执行）：
       openclaw onboard --non-interactive --mode local \
         --auth-choice deepseek-api-key \
         --deepseek-api-key "$DEEPSEEK_API_KEY" \
         --skip-health --accept-risk
       openclaw gateway install && openclaw gateway start
  c) 微信绑定（若微信里有 ClawBot 插件）：
       npx -y @tencent-weixin/openclaw-weixin-cli@latest install   # 扫二维码
       openclaw pairing list openclaw-weixin                       # 拿配对码
       openclaw pairing approve openclaw-weixin <CODE>
     若微信还没灰度到 ClawBot：走企业微信智能机器人（长连接）备用通道。
  d) 验证：
       source /srv/stacks/clawbot/env/clawbot.env && \
         python3 /srv/stacks/clawbot/app/gh_notify.py --test
STEPS
