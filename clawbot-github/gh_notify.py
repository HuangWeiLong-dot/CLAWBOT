#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub 通知轮询器：把 GitHub 通知流（自己账号 + 参与/关注的仓库）推送到微信。

两个数据源：
  1. Notifications API（GET /notifications）：网页右上角铃铛的完整内容——别人对你
     仓库的评论/PR/CI、被 @、review 请求、关注仓库的活动。GitHub 不会把自己的操作
     发给自己，所以这里永远不含你自己的动作。
  2. Events API（GET /users/<login>/events）：你自己的最近公开/私有活动事件流，
     用来补上「我自己刚做了什么」（评论、开/关 issue、push、PR 等）。

调度：systemd timer 每 5 分钟跑一轮。一轮内的新条目合并成一条消息推送，
避免烧微信 ClawBot「每 10 条下发需一次主动对话」的配额。

用法：
  python3 gh_notify.py               # 正常一轮：拉通知 + 我的事件并推送
  python3 gh_notify.py --test        # 不拉 GitHub，发一条测试消息验证推送链路
  python3 gh_notify.py --dry-run     # 拉取并打印到 stdout，不推送、不写状态

环境变量：
  GITHUB_TOKEN                 必需，PAT 或 gh oauth token，需要 notifications scope
  CLAWBOT_SEND_MODE            auto | openclaw | wecom-webhook | print（默认 auto）
  CLAWBOT_OPENCLAW_CHANNEL     openclaw message send 的 --channel（默认 openclaw-weixin）
  CLAWBOT_OPENCLAW_TARGET      openclaw message send 的 --target（微信用户 openId）
  CLAWBOT_WECOM_WEBHOOK_URL    企微群机器人 webhook（wecom-webhook 模式必需）
  CLAWBOT_INCLUDE_SELF_EVENTS  1|0，是否推送「我自己的操作」事件流（默认 1）
  CLAWBOT_AI_SUMMARY           1|0，总结消息里是否附 AI 摘要（默认 1）
  CLAWBOT_SUMMARY_MODEL        摘要模型（默认 glm-4-flash-250414）
  ZHIPU_API_KEY                智谱 Key（AI 摘要用；缺省时自动退回纯统计）
  CLAWBOT_STATE_FILE           状态文件路径（默认 <脚本目录>/data/gh_notify_state.json）
"""

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

API_ROOT = "https://api.github.com"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# GitHub 通知 reason → 中文
REASON_ZH = {
    "subscribed": "订阅仓库有新活动",
    "mention": "有人 @ 你",
    "author": "你创建的条目有更新",
    "comment": "有新评论",
    "review_requested": "请你 Review",
    "state_change": "状态变化",
    "assign": "指派给你",
    "ci_activity": "CI 活动",
    "invitation": "协作邀请",
    "security_alert": "安全告警",
    "manual": "手动订阅",
}
# 通知主体类型 → 中文
TYPE_ZH = {
    "Issue": "Issue",
    "PullRequest": "PR",
    "Release": "Release",
    "Discussion": "讨论",
    "Commit": "提交",
    "CheckSuite": "CI",
    "RepositoryInvitation": "仓库邀请",
    "RepositoryVulnerabilityAlert": "安全告警",
}

SINCE_FIRST_RUN = timedelta(hours=1)   # 首轮只推最近 1 小时，防止刷屏
MAX_BODY_CHARS = 80                    # 评论摘要截断长度
MAX_MESSAGE_BYTES = 1600               # 单条消息安全上限（字节，UTF-8，留出截断提示余量）
STATE_PRUNE_DAYS = 30                  # 超过 30 天没动的线程/事件记录清理掉

# 个人事件流：事件类型 → 中文
EVENT_ZH = {
    "IssueCommentEvent": "评论",
    "IssuesEvent": "Issue",
    "PullRequestEvent": "PR",
    "PullRequestReviewEvent": "Review",
    "PullRequestReviewCommentEvent": "Review评论",
    "PushEvent": "推送",
    "CreateEvent": "新建",
    "DeleteEvent": "删除",
    "WatchEvent": "Star",
    "ForkEvent": "Fork",
    "ReleaseEvent": "Release",
    "CommitCommentEvent": "提交评论",
    "DiscussionEvent": "讨论",
    "DiscussionCommentEvent": "讨论评论",
    "GollumEvent": "Wiki",
    "MemberEvent": "协作者变更",
}
# 事件 action → 中文动词
ACTION_ZH = {
    "opened": "打开", "closed": "关闭", "reopened": "重开", "edited": "编辑",
    "deleted": "删除", "created": "创建", "published": "发布", "unpublished": "取消发布",
    "merged": "合并", "synchronize": "更新", "submitted": "提交", "dismissed": "驳回",
    "started": "标星", "added": "添加", "removed": "移除", "labeled": "加标签",
    "unlabeled": "去标签", "assigned": "指派", "unassigned": "取消指派",
    "transferred": "转移", "pinned": "置顶", "unpinned": "取消置顶",
    "released": "发布", "prereleased": "预发布",
}


# ---------- GitHub ----------

def gh_get(path, token, params=None):
    url = API_ROOT + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "clawbot-github-notify",
    })
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def fetch_notifications(token):
    """拉全量通知（覆盖所有参与/订阅/自建仓库），调用方按状态过滤新活动。"""
    items = []
    for page in range(1, 4):  # 最多 300 条，够用且不超 API 限额
        batch = gh_get("/notifications", token, {
            "all": "true", "participating": "false", "per_page": "100", "page": page,
        })
        items.extend(batch)
        if len(batch) < 100:
            break
    return items


def enrich(thread, token):
    """取最新评论的作者和摘要，让推送带「谁说了什么」。失败不致命。"""
    url = thread.get("subject", {}).get("latest_comment_url")
    if not url:
        return None
    path = urllib.parse.urlparse(url).path
    try:
        c = gh_get(path, token)
    except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError):
        return None
    body = " ".join((c.get("body") or "").split())
    if len(body) > MAX_BODY_CHARS:
        body = body[:MAX_BODY_CHARS] + "…"
    return {"author": (c.get("user") or {}).get("login", "?"), "body": body,
            "url": c.get("html_url") or url}


def get_login(token):
    return gh_get("/user", token).get("login", "")


def fetch_self_events(token, login):
    """个人事件流（最近 50 条，含私有仓库活动，因为是以本人身份查询）。"""
    return gh_get(f"/users/{login}/events", token, {"per_page": "50"})


def summarize_event(ev):
    """把事件压成 (一句话摘要, 补充正文, 链接)，缺字段时降级。"""
    p = ev.get("payload") or {}
    etype = ev.get("type") or ""
    action = p.get("action")
    verb = ACTION_ZH.get(action, action or "")

    if etype == "IssueCommentEvent":
        issue = p.get("issue") or {}
        body = " ".join(((p.get("comment") or {}).get("body") or "").split())
        if len(body) > MAX_BODY_CHARS:
            body = body[:MAX_BODY_CHARS] + "…"
        head = f"评论 #{issue.get('number', '?')} {issue.get('title', '')}".strip()
        return head, body, (p.get("comment") or {}).get("html_url") or issue.get("html_url")
    if etype == "IssuesEvent":
        issue = p.get("issue") or {}
        return (f"{verb} issue #{issue.get('number', '?')} {issue.get('title', '')}".strip(),
                "", issue.get("html_url"))
    if etype == "PullRequestEvent":
        pr = p.get("pull_request") or {}
        return (f"{verb} PR #{pr.get('number', '?')} {pr.get('title', '')}".strip(),
                "", pr.get("html_url"))
    if etype == "PushEvent":
        ref = p.get("ref") or ""
        commits = p.get("commits") or []
        heads = [c for c in commits if c.get("distinct", True)]
        msg = ""
        if heads:
            msg = (heads[0].get("message") or "").split("\n")[0][:MAX_BODY_CHARS]
        return f"push {ref.split('/')[-1]}（{len(commits)} 个提交）", msg, None
    if etype == "CreateEvent":
        return f"创建 {p.get('ref_type', '')} {p.get('ref') or ''}".strip(), "", None
    if etype == "DeleteEvent":
        return f"删除 {p.get('ref_type', '')} {p.get('ref') or ''}".strip(), "", None
    if etype == "WatchEvent":
        return "Star 了仓库", "", None
    if etype == "ForkEvent":
        return f"Fork 到 {(p.get('forkee') or {}).get('full_name', '')}".strip(), "", None
    if etype == "ReleaseEvent":
        rel = p.get("release") or {}
        return (f"{ACTION_ZH.get(action, action or '发布')} Release "
                f"{rel.get('tag_name') or rel.get('name') or ''}".strip(),
                "", rel.get("html_url"))
    if etype in ("PullRequestReviewEvent", "PullRequestReviewCommentEvent"):
        pr = p.get("pull_request") or {}
        return f"{verb} review（PR #{pr.get('number', '?')}）".strip(), "", pr.get("html_url")
    if etype in ("DiscussionEvent", "DiscussionCommentEvent"):
        d = p.get("discussion") or {}
        return (f"{verb} 讨论 #{d.get('number', '?')} {d.get('title', '')}".strip(),
                "", d.get("html_url"))
    if etype == "MemberEvent":
        return f"{verb} 协作者 {(p.get('member') or {}).get('login', '')}".strip(), "", None
    return (verb or etype or "活动").strip(), "", None


def format_self_item(idx, ev):
    repo = (ev.get("repo") or {}).get("name", "?")
    type_zh = EVENT_ZH.get(ev.get("type"), ev.get("type") or "活动")
    summary, body, url = summarize_event(ev)
    lines = [f"{idx}) 【我·{type_zh}】{repo}", f"   {summary}"]
    if body:
        lines.append(f"   {body}")
    if url:
        lines.append(f"   {url}")
    return "\n".join(lines)


# ---------- 格式化 ----------

def format_item(idx, thread, detail):
    subj = thread.get("subject") or {}
    repo = (thread.get("repository") or {}).get("full_name", "?")
    stype = subj.get("type") or "?"
    title = subj.get("title") or "(无标题)"
    reason = REASON_ZH.get(thread.get("reason"), thread.get("reason") or "有新动态")
    type_zh = TYPE_ZH.get(stype, stype)
    lines = [f"{idx}) 【{type_zh}·{reason}】{repo}",
             f"   {title}"]
    if detail:
        lines.append(f"   {detail['author']}: {detail['body']}" if detail["body"]
                     else f"   {detail['author']} 留下了新内容")
        lines.append(f"   {detail['url']}")
    else:
        # 没有评论详情时给通知线程对应的网页链接
        lines.append(f"   https://github.com/{repo}")
    return "\n".join(lines)


def _fit_items(items):
    """按字节预算裁剪条目，超出部分给截断提示（微信单条长度限制）。"""
    body, used = [], 0
    for i, item in enumerate(items):
        size = len((item + "\n").encode("utf-8"))
        if used + size > MAX_MESSAGE_BYTES and body:
            body.append(f"…另有 {len(items) - i} 条未展示，详见 GitHub")
            break
        body.append(item)
        used += size
    return body


def format_stream(emoji, name, items):
    """一个信息流一条消息：标题（含数量与时间）+ 分隔线 + 逐条列表。"""
    now = datetime.now(timezone(timedelta(hours=8)))
    head = f"{emoji} {name} · {len(items)} 条（{now:%m-%d %H:%M} UTC+8）"
    body = _fit_items(items)
    return head + "\n────────────────\n" + "\n────────────────\n".join(body)


def format_summary(notif_threads, self_events, ai_text=None):
    """本轮总结：数量、仓库、类型分布；有 AI 摘要时追加在尾部。最后一条推送。"""
    now = datetime.now(timezone(timedelta(hours=8)))
    repos = []
    for t in notif_threads:
        repos.append((t.get("repository") or {}).get("full_name", "?"))
    for e in self_events:
        repos.append((e.get("repo") or {}).get("name", "?"))
    uniq = sorted({r for r in repos if r and r != "?"})

    lines = [f"📊 GitHub 动态总结（{now:%m-%d %H:%M} UTC+8）",
             "────────────────",
             f"本轮：通知 {len(notif_threads)} 条 · 我的操作 {len(self_events)} 条"]
    if uniq:
        shown = "、".join(uniq[:5]) + ("…" if len(uniq) > 5 else "")
        lines.append(f"涉及仓库：{shown}")
    if notif_threads:
        cnt = {}
        for t in notif_threads:
            z = TYPE_ZH.get((t.get("subject") or {}).get("type"), "其他")
            cnt[z] = cnt.get(z, 0) + 1
        lines.append("通知类型：" + "、".join(f"{k} ×{v}" for k, v in cnt.items()))
    if self_events:
        cnt = {}
        for e in self_events:
            z = EVENT_ZH.get(e.get("type"), "其他")
            cnt[z] = cnt.get(z, 0) + 1
        lines.append("我的操作：" + "、".join(f"{k} ×{v}" for k, v in cnt.items()))
    if ai_text:
        lines.append("────────────────")
        lines.append("🧠 AI 摘要")
        lines.append(ai_text.strip())
    lines.append("数据源：GitHub Notifications / Events API")
    lines.append("下次轮询：约 5 分钟后")
    return "\n".join(lines)


# ---------- AI 摘要（智谱 GLM，OpenAI 兼容接口） ----------

SUMMARY_SYSTEM_PROMPT = (
    "你是用户的 GitHub 动态助理。根据本轮 JSON 行数据，用简体中文写 2–4 行摘要："
    "①先列需要用户关注/动手的事项，每行以「- 需处理：」开头（被 @、Review 请求、CI 失败、"
    "新 issue/PR、安全告警、有人回复了你）；"
    "②再用一行以「- 我的操作：」概括用户自己的动作；"
    "③若没有任何需处理事项，只写一行「- 无需要处理的事项」，不要另外罗列其他内容。"
    "规则：以「[我]」开头的行是用户已经完成的操作，绝不是需处理事项；只有「[他人]」行才可能产生"
    "需处理事项；输入里没有「[他人]」行时不要输出需处理项。"
    "只依据给定内容，仓库、编号、标题照抄原文，不推断、不编造；不用客套；总长不超过 200 字。"
)


def _event_line(t, detail):
    repo = (t.get("repository") or {}).get("full_name", "?")
    subj = t.get("subject") or {}
    stype = TYPE_ZH.get(subj.get("type"), subj.get("type") or "?")
    reason = REASON_ZH.get(t.get("reason"), t.get("reason") or "")
    title = (subj.get("title") or "").strip()[:80]
    extra = ""
    if detail:
        extra = f"；最新 {detail['author']}: {detail['body'][:60]}"
    return f"[他人] {repo} | {stype} | {reason} | {title}{extra}"


def _self_line(e):
    repo = (e.get("repo") or {}).get("name", "?")
    type_zh = EVENT_ZH.get(e.get("type"), e.get("type") or "?")
    summary, body, _ = summarize_event(e)
    tail = f"；{body[:50]}" if body else ""
    return f"[我] {repo} | {type_zh} | {summary}{tail}"


def ai_summary(notif_pairs, self_events, cfg):
    """调智谱 GLM 生成摘要；任何失败返回 None（调用方退回纯统计）。"""
    key = cfg.get("zhipu_key") or ""
    if not key:
        return None
    lines = [_event_line(t, d) for t, d in notif_pairs]
    lines += [_self_line(e) for e in self_events]
    if not lines:
        return None
    payload = {
        "model": cfg["summary_model"],
        "messages": [
            {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
            {"role": "user", "content": "\n".join(lines[:20])},
        ],
        "temperature": 0.3,
        "max_tokens": 400,
    }
    req = urllib.request.Request(
        "https://open.bigmodel.cn/api/paas/v4/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.load(resp)
        text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        return text.strip() or None
    except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError,
            TimeoutError, KeyError, IndexError) as e:
        print(f"[warn] AI 摘要失败，退回纯统计: {e}", file=sys.stderr)
        return None


# ---------- 推送 ----------

def push_openclaw(text, channel, target):
    cmd = ["openclaw", "message", "send",
           "--channel", channel, "--target", target, "--message", text]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"openclaw message send 失败(rc={r.returncode}): "
                           f"{(r.stderr or r.stdout).strip()[:300]}")


def push_wecom_webhook(text, url):
    # 企微群机器人 text 消息上限 2048 字节，超长分段发
    encoded = text.encode("utf-8")
    chunks, cur = [], b""
    for seg in encoded.split(b"\n"):
        if len(cur) + len(seg) + 1 > 1900 and cur:
            chunks.append(cur)
            cur = seg
        else:
            cur = seg if not cur else cur + b"\n" + seg
    if cur:
        chunks.append(cur)
    for chunk in chunks:
        payload = json.dumps({"msgtype": "text",
                              "text": {"content": chunk.decode("utf-8", "ignore")}}).encode()
        req = urllib.request.Request(url, data=payload,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.load(resp)
        if data.get("errcode") != 0:
            raise RuntimeError(f"企微 webhook 返回错误: {data}")


def push(text, mode, openclaw_channel, openclaw_target, wecom_url):
    if mode == "print":
        print(text)
        return "print"
    if mode == "openclaw":
        push_openclaw(text, openclaw_channel, openclaw_target)
        return "openclaw"
    if mode == "wecom-webhook":
        push_wecom_webhook(text, wecom_url)
        return "wecom-webhook"
    # auto：优先 openclaw（微信 ClawBot 主链路），不行退企微 webhook，再退 print
    if openclaw_target:
        try:
            push_openclaw(text, openclaw_channel, openclaw_target)
            return "openclaw"
        except (RuntimeError, FileNotFoundError, subprocess.TimeoutExpired) as e:
            print(f"[warn] openclaw 通道失败，尝试企微 webhook: {e}", file=sys.stderr)
    if wecom_url:
        push_wecom_webhook(text, wecom_url)
        return "wecom-webhook"
    print("[warn] 未配置任何推送通道，消息改为 stdout 输出", file=sys.stderr)
    print(text)
    return "print"


# ---------- 状态 ----------

def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"threads": {}}


def save_state(path, state):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def prune_threads(threads):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=STATE_PRUNE_DAYS)).isoformat()
    return {k: v for k, v in threads.items() if v.get("updated_at", "") >= cutoff}


def prune_events(events):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=STATE_PRUNE_DAYS)).isoformat()
    return {k: v for k, v in events.items() if v.get("created_at", "") >= cutoff}


# ---------- 主流程 ----------

def run_once(args, cfg):
    token = cfg["token"]
    state = load_state(cfg["state_file"])
    threads_seen = state.get("threads", {})
    first_run = not threads_seen

    raw = fetch_notifications(token)
    fresh = []
    for t in raw:
        tid = str(t.get("id"))
        updated = t.get("updated_at") or ""
        if threads_seen.get(tid, {}).get("updated_at") == updated:
            continue
        if first_run:
            # 首轮：只推最近 SINCE_FIRST_RUN 内的，其余仅登记水位，防止把
            # 积压的老通知一次性刷屏
            try:
                ts = datetime.fromisoformat(updated.replace("Z", "+00:00"))
            except ValueError:
                continue
            if datetime.now(timezone.utc) - ts > SINCE_FIRST_RUN:
                threads_seen[tid] = {"updated_at": updated}
                continue
        fresh.append(t)

    # 个人事件流：补齐「我自己刚做了什么」（Notifications 永远不含本人操作）
    fresh_self = []
    events_seen = state.get("events")
    if cfg["include_self"]:
        try:
            login = state.get("self_login") or get_login(token)
            state["self_login"] = login
            events = fetch_self_events(token, login)
        except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError) as e:
            print(f"[warn] 拉取个人事件流失败: {e}", file=sys.stderr)
            events = []
        if events_seen is None:
            # 首轮只登记、不推送，避免把最近的历史操作一次性刷给你
            events_seen = {str(e.get("id")): {"created_at": e.get("created_at") or ""}
                           for e in events}
        else:
            fresh_self = [e for e in events if str(e.get("id")) not in events_seen]
    else:
        events_seen = events_seen or {}

    if not fresh and not fresh_self:
        if not args.dry_run:
            state["threads"] = prune_threads(threads_seen)
            state["events"] = prune_events(events_seen)
            state["last_run"] = datetime.now(timezone.utc).isoformat()
            save_state(cfg["state_file"], state)
        print(f"[{datetime.now():%F %T}] 无新动态（已跟踪线程 {len(threads_seen)} 个、"
              f"事件 {len(events_seen)} 条）")
        return

    notif_items = []
    notif_pairs = []
    for t in fresh:
        detail = enrich(t, token)
        notif_items.append(format_item(len(notif_items) + 1, t, detail))
        notif_pairs.append((t, detail))
        threads_seen[str(t.get("id"))] = {"updated_at": t.get("updated_at") or ""}

    self_items = []
    self_events_ordered = list(reversed(fresh_self))  # 事件流按时间倒序，翻转成先旧后新
    for e in self_events_ordered:
        self_items.append(format_self_item(len(self_items) + 1, e))
        events_seen[str(e.get("id"))] = {"created_at": e.get("created_at") or ""}

    # 每个信息流单独一条消息，最后一条为本轮总结（统计 + AI 摘要）；整轮最多 3 条
    msgs = []
    if notif_items:
        msgs.append(format_stream("📌", "GitHub 通知", notif_items))
    if self_items:
        msgs.append(format_stream("🪞", "我的 GitHub 操作", self_items))
    ai_text = None
    if cfg["ai_summary"] and (fresh or self_events_ordered):
        ai_text = ai_summary(notif_pairs, self_events_ordered, cfg)
    msgs.append(format_summary(fresh, self_events_ordered, ai_text))

    if args.dry_run:
        print("\n\n".join(msgs))
        return

    via = None
    for m in msgs[:-1]:
        via = push(m, cfg["mode"], cfg["openclaw_channel"],
                   cfg["openclaw_target"], cfg["wecom_url"])
    try:
        via = push(msgs[-1], cfg["mode"], cfg["openclaw_channel"],
                   cfg["openclaw_target"], cfg["wecom_url"])
    except (RuntimeError, FileNotFoundError, subprocess.TimeoutExpired) as e:
        print(f"[warn] 总结消息推送失败（不影响主数据）: {e}", file=sys.stderr)
    state["threads"] = prune_threads(threads_seen)
    state["events"] = prune_events(events_seen)
    state["last_run"] = datetime.now(timezone.utc).isoformat()
    state["last_push_via"] = via
    save_state(cfg["state_file"], state)
    print(f"[{datetime.now():%F %T}] 已推送 {len(notif_items)} 通知 + "
          f"{len(self_items)} 我的操作，共 {len(msgs)} 条消息（通道: {via}）")


def main():
    if hasattr(sys.stdout, "reconfigure"):  # Windows GBK 控制台打不出 emoji
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="GitHub 通知 → 微信推送")
    ap.add_argument("--test", action="store_true", help="只发一条测试消息验证推送链路")
    ap.add_argument("--dry-run", action="store_true", help="只打印不推送，不写状态")
    args = ap.parse_args()

    token = os.environ.get("GITHUB_TOKEN", "")
    cfg = {
        "token": token,
        "mode": os.environ.get("CLAWBOT_SEND_MODE", "auto"),
        "openclaw_channel": os.environ.get("CLAWBOT_OPENCLAW_CHANNEL", "openclaw-weixin"),
        "openclaw_target": os.environ.get("CLAWBOT_OPENCLAW_TARGET", ""),
        "wecom_url": os.environ.get("CLAWBOT_WECOM_WEBHOOK_URL", ""),
        "include_self": os.environ.get("CLAWBOT_INCLUDE_SELF_EVENTS", "1").lower()
        not in ("0", "false", "no", "off"),
        "ai_summary": os.environ.get("CLAWBOT_AI_SUMMARY", "1").lower()
        not in ("0", "false", "no", "off"),
        "summary_model": os.environ.get("CLAWBOT_SUMMARY_MODEL", "glm-4-flash-250414"),
        "zhipu_key": os.environ.get("ZHIPU_API_KEY", ""),
        "state_file": os.environ.get("CLAWBOT_STATE_FILE",
                                     os.path.join(SCRIPT_DIR, "data", "gh_notify_state.json")),
    }

    if args.test:
        text = (f"✅ ClawBot 推送链路测试成功\n"
                f"时间：{datetime.now(timezone(timedelta(hours=8))):%Y-%m-%d %H:%M:%S}\n"
                f"通道：{cfg['mode']}")
        via = push(text, cfg["mode"], cfg["openclaw_channel"],
                   cfg["openclaw_target"], cfg["wecom_url"])
        print(f"测试消息已发送（通道: {via}）")
        return

    if not token:
        print("错误：未设置 GITHUB_TOKEN（需要 notifications scope）", file=sys.stderr)
        sys.exit(1)

    run_once(args, cfg)


if __name__ == "__main__":
    main()
