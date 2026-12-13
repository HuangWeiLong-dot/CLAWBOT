# ClawBot GitHub 通知助手

微信 ClawBot（OpenClaw）+ GitHub 通知推送：把自己账号下以及参与/关注仓库的
issue、PR、评论等动态，每 5 分钟合并推送到微信。

## 架构

```
GitHub Notifications API ─┐
                          ├─► clawbot-github/gh_notify.py（5 分钟一轮，systemd timer）
GitHub Events API（我的）─┘          │  合并本轮新条目成一条消息
                                    ▼
                          openclaw message send ──► 微信 ClawBot（个人微信）
                                    │  失败退化
                                    ▼
                            企微群机器人 webhook（备用通道）
OpenClaw Gateway（:18789，模型对话 + 微信通道）
```

- 数据源 1：**Notifications API**（网页右上角铃铛的完整内容）：自建仓库、
  参与的讨论、关注仓库的活动、@提及、review 请求全覆盖。
- 数据源 2：**Events API**（`/users/<login>/events`）：补上「我自己刚做了什么」——
  GitHub 不会把自己的操作通知给自己，所以自己的评论/issue 变更/push 只能从事件流取。
- 推送布局：**每个信息流各一条消息**（`📌 GitHub 通知` / `🪞 我的 GitHub 操作`），
  最后补一条 **`📊 GitHub 动态总结`**（数量、涉及仓库、类型分布、数据源、下次轮询），
  并在末尾附 **🧠 AI 摘要**：把本轮内容交给智谱 GLM-4-Flash，提炼「需处理 / 我的操作」。
  AI 调用失败时自动退回纯统计，不影响推送。
  整轮最多 **3 条**，单条 ≤1600 字节，符合微信 ClawBot 的下发限制。
- 推送不经过 LLM，不花 token；模型只用于微信里聊天对话。
- 环境变量 `CLAWBOT_INCLUDE_SELF_EVENTS=0` 可关闭个人事件流（默认开启）；
  首次启用只登记不推送，不会把历史操作刷屏。

## 目录

| 路径 | 内容 |
|---|---|
| `clawbot-github/gh_notify.py` | 轮询器（零第三方依赖，Python 3 标准库） |
| `deploy/deploy.sh` | 一键部署（装 OpenClaw、拷代码、注册 timer） |
| `deploy/clawbot-github-notify.{service,timer}` | systemd 单元 |
| `env/clawbot.env.example` | 环境变量模板（真实 env 在服务器，不进仓库） |

## 部署

```bash
bash deploy/deploy.sh
```

之后按脚本输出的 a)~d) 完成密钥、OpenClaw 初始化和微信绑定。

## 微信 ClawBot 的协议限制（重要）

腾讯 iLink 协议对个人微信下发有硬限制（[pushplus 官方文档](https://www.pushplus.plus/doc/channel/clawbot.html)）：

1. 一个微信号只能绑定一个 ClawBot；
2. 绑定后**需要主动发起一次对话**，才能下发消息；
3. **每下发 10 条消息后**，需要主动发起一次对话；
4. **每隔 24 小时**，也需要有一次主动对话。

也就是说纯推送场景要偶尔在微信里跟机器人说句话，否则消息会静默丢弃。
本项目把每轮推送控制在 **最多 3 条**（通知流 1 条 + 操作流 1 条 + 总结 1 条），
并只在有新增内容时才推送，从源头规避第 2~4 条限制。

## 运维

```bash
ssh aliyun
systemctl status clawbot-github-notify.timer      # 定时器状态
journalctl -u clawbot-github-notify.service -n 50 # 轮询日志
systemctl start clawbot-github-notify.service     # 手动补跑一轮

# 验证推送链路（发一条测试消息）
source /srv/stacks/clawbot/env/clawbot.env
python3 /srv/stacks/clawbot/app/gh_notify.py --test

# 预览将推送的内容（不推送不写状态）
python3 /srv/stacks/clawbot/app/gh_notify.py --dry-run
```

## GitHub Token

需要带 `notifications` scope 的 token。本机 gh CLI 已补 scope 后可直接取：

```bash
gh auth token   # 输出即 GITHUB_TOKEN
```
