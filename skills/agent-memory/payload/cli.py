"""agent-memory CLI：把多个 agent 的会话汇成一份可检索的库。

用法：
    python cli.py ingest [--agent dsh|codex|claude|hermes|all] [--limit N]
    python cli.py search "查询词" [--limit 10] [--trigram] [--peer 仓库名]
    python cli.py peers [--backfill] [--top 20]
    python cli.py stats

设计边界（见 docs/design.md）：
  · 只做「采集 + 索引 + 检索」；话题归并/演变时间线是第二阶段，不在这里。
  · 索引不调用任何 LLM。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 控制台编码兜底：Windows 默认控制台是 GBK(cp936)，打印 ⚠️ 之类字符会抛
# UnicodeEncodeError 把命令**直接打断**（实测 topics 因此在全新机器上失败，
# install.ps1 随之中止）。这里把 stdout/stderr 切成 utf-8 + errors='replace'，
# 不依赖调用方设置 PYTHONIOENCODING。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:                                      # noqa: BLE001
        pass

from store import QueryError, Store, ingest            # noqa: E402

DEFAULT_DB = None    # 由 paths.DB_FILE 决定（见 main()），避免出现"第二个真相源"

COLLECTORS = {}


def _load_collectors():
    from collectors import claude, codebuddy, codex, dsh, hermes, workbuddy
    COLLECTORS.update({"dsh": dsh, "codex": codex, "claude": claude, "hermes": hermes,
                       "workbuddy": workbuddy, "codebuddy": codebuddy})


def cmd_ingest(args):
    _load_collectors()
    store = Store(args.db)
    agents = list(COLLECTORS) if args.agent == "all" else [args.agent]
    grand = {"added": 0, "skipped": 0, "by_agent": {}, "sec": 0.0}
    for name in agents:
        mod = COLLECTORS[name]
        print("== 采集 %s ==" % name, flush=True)
        t0 = time.perf_counter()
        try:
            res = ingest(store, mod.collect(limit=args.limit), verbose=True)
        except Exception as e:                            # noqa: BLE001
            print("  [%s] 采集失败: %s: %s" % (name, type(e).__name__, e))
            continue
        print("  新增 %d 会话，跳过 %d，耗时 %.1fs"
              % (res["added"], res["skipped"], time.perf_counter() - t0), flush=True)
        grand["added"] += res["added"]
        grand["skipped"] += res["skipped"]
        grand["sec"] += res["sec"]
        for k, v in res["by_agent"].items():
            grand["by_agent"][k] = grand["by_agent"].get(k, 0) + v
    print("\n===== 汇总 =====")
    print("  新增会话 %d ｜ 已存在跳过 %d ｜ 耗时 %.1fs"
          % (grand["added"], grand["skipped"], grand["sec"]))
    # 已存在的会话不会重写：新能力（peer）必须显式补，否则老会话永远没有归属
    from peers import peer_for_cwd
    bf = store.backfill_peers(peer_for_cwd)
    if bf["updated"]:
        print("  补算 peer %d 个（扫描 %d 个空 peer 会话）" % (bf["updated"], bf["scanned"]))
    _print_stats(store.stats())
    store.close()


def cmd_search(args):
    # ── 升级式检索：docs（编译层）→ sessions（原始层）──
    # 2026-11-06 实测：问「是否推翻过不要向量切块的 RAG」，会话检索 0 命中 / 5 条 checkpoint 噪音，
    # 而 docs 一次命中带日期与数字的结论。所以 docs 优先，命中不足才落回 sessions。
    # 没配 docs 根时**静默跳过**（这台机器还没接这层，不是错误）。
    docs_hits, docs_source, docs_meta = [], "none", {}
    if getattr(args, "docs_first", False):
        import docs_index
        docs_hits, docs_source, docs_meta = docs_index.search_ex(
            args.query, limit=args.limit,
            max_chars=getattr(args, "max_chars", 0) or 0,
            timeout_ms=getattr(args, "timeout_ms", 0) or 0)
        if docs_meta.get("timed_out"):
            # 超时不许静默：不说清就会让人以为"docs 里没有"
            print("docs 层超时（%s ms 预算），扫了 %d 个文件后停下并回落会话"
                  % (getattr(args, "timeout_ms", 0), docs_meta.get("scanned", 0)))
        if docs_hits:
            print("docs 层命中 %d 条（根来源=%s ｜ 扫 %d 文件 ｜ %.0f ms）"
                  % (len(docs_hits), docs_source, docs_meta.get("scanned", 0),
                     docs_meta.get("elapsed_ms", 0.0)))
            for h in docs_hits:
                print("-" * 96)
                print("%s:%d" % (h["file"], h["line"]))
                if h["heading"]:
                    print("  §%s" % h["heading"])
                print("  %s" % h["snippet"])
            print()
            if not getattr(args, "with_sessions", False):
                print("（docs 层已命中；要看原始会话请加 --with-sessions）")
                return
        else:
            print("docs 层无命中（根来源=%s），回落到会话检索" % docs_source)

    store = Store(args.db)
    t0 = time.perf_counter()
    try:
        rows = store.search(args.query, limit=args.limit, use_trigram=args.trigram,
                            peer=args.peer or "",
                            cross_message=getattr(args, "cross_message", False))
    except QueryError as exc:
        store.close()
        # 语法错误 ≠ 没命中：必须让调用方看见（2026-11-04 glm-5.3 复核）
        sys.stderr.write("%s\n" % exc)
        sys.exit(2)
    dt = (time.perf_counter() - t0) * 1000
    via = store.last_search_via or ("trigram" if args.trigram else "fts5")
    print("查询: %r ｜ 命中 %d ｜ %.1f ms ｜ 索引=%s%s"
          % (args.query, len(rows), dt, via,
             (" ｜ peer=%s" % args.peer) if args.peer else ""))
    if store.last_query_relaxed:
        print("  ⚠ 查询含 FTS5 语法字符（`-`/`:`/`.`），已自动按短语处理（不是语法错误）")
    # 别名补检必须报出来：用户要知道结果里混进了别的写法（数据没丢，是查询侧不认旧名）
    if getattr(store, "last_cross_note", ""):
        print("  ↪ %s" % store.last_cross_note)
    if getattr(store, "last_cross_hint", ""):
        print("  提示：%s" % store.last_cross_hint)
    if getattr(store, "last_alias_note", ""):
        print("  ↪ %s（同义写法来自 index/entities.json）" % store.last_alias_note)
    elif getattr(store, "last_alias_error", ""):
        print("  ⚠ 别名补检有一条失败：%s" % store.last_alias_error)
    if via == "like":
        print("  ⚠ 索引未命中，已回退 LIKE 全表扫描：1~2 字中文在 trigram 上无法命中"
              "（换成 3 字以上的词才会走索引）")
    elif not rows and not args.trigram and not getattr(store, "last_cross_hint", ""):
        # 已经因为"多词不共现"给过针对性提示时，不再叠加通用提示（两条一起打只会让人困惑）
        print("  提示：中文查询请加 --trigram（unicode61 不切分中文，默认索引查不到中文）")
    for r in rows:
        print("-" * 96)
        print("[%s] %s" % (r["agent"], (r["title"] or "(无标题)")[:60]))
        print("  %s ｜ %s ｜ %s%s"
              % (r["started_at"], r["role"], r["session_key"],
                 (" ｜ peer=%s" % r["peer"]) if r.get("peer") else ""))
        print("  %s" % (r["snippet"] or "").replace("\n", " ")[:300])
    store.close()


def cmd_peers(args):
    """工作区身份（peer）列表与补算：同一仓库的 clone/worktree 共享一个 peer。"""
    store = Store(args.db)
    if args.backfill:
        from peers import peer_for_cwd
        print("== 补算 peer（只补空值；按 cwd 缓存，反复跑幂等）==")
        r = store.backfill_peers(peer_for_cwd)
        print("  扫描 %d 个会话 ｜ 写入 peer %d 个" % (r["scanned"], r["updated"]))
    st = store.stats()["peers"]
    print("\n== peer 覆盖 ==")
    print("  %d 个 peer ｜ 覆盖 %d 个会话" % (st["distinct"], st["sessions"]))
    rows = store.peer_summary(limit=args.top)
    if not rows:
        print("  （空：没有会话落在 git 仓库里，或还没跑 `peers --backfill`）")
    else:
        print("\n== peer TOP（会话数 ｜ 时间跨度 ｜ 代表 cwd）==")
        for r in rows:
            print("  %-44s %4d 会话 ｜ %s → %s"
                  % (r["peer"][:44], r["sessions"],
                     (r["first_at"] or "")[:10], (r["last_at"] or "")[:10]))
            if r["top_cwd"]:
                print("      cwd: %s" % r["top_cwd"])
    store.close()


def cmd_stats(args):
    store = Store(args.db)
    _print_stats(store.stats())
    store.close()


def cmd_doctor(args):
    """环境自检：让"装了但没跑通"一眼可见（借鉴 openviking-server doctor / npm doctor）。

    退出码：0 = 没有阻塞问题（允许 warn）；1 = 有 error（必须处理后才能用）。
    """
    import platform
    import re

    from paths import DB_FILE, HOME

    checks = []

    def add(level, name, detail):
        checks.append((level, name, detail))

    add("OK", "工程目录", HOME)
    py = platform.python_version()
    if sys.version_info >= (3, 10):
        add("OK", "Python", py)
    else:
        add("ERROR", "Python", "%s（需要 3.10+）" % py)
    for mod in ("zstandard", "yaml"):
        try:
            __import__(mod)
            add("OK", "依赖 %s" % mod, "可导入")
        except Exception as exc:                      # noqa: BLE001
            add("ERROR", "依赖 %s" % mod, "导入失败：%s: %s" % (type(exc).__name__, exc))

    db = args.db or DB_FILE
    if not os.path.exists(db):
        add("ERROR", "索引库", "不存在：%s（先跑一次 ingest，约 90 秒）" % db)
    else:
        st = Store(db)
        lib_ver, code_ver = st.schema_version()
        add("OK" if lib_ver == code_ver else "ERROR", "数据 schema",
            "库 v%d / 代码 v%d" % (lib_ver, code_ver))
        stats = st.stats()
        if stats["sessions"]:
            add("OK", "会话 / 消息", "%d / %d" % (stats["sessions"], stats["messages"]))
        else:
            add("ERROR", "会话 / 消息", "0 / 0（索引是空的，先跑 ingest）")
        peers = stats.get("peers") or {}
        add("OK" if peers.get("sessions") else "WARN", "peer 覆盖",
            "%d 个 peer / %d 会话（没有就跑一次 peers --backfill）"
            % (peers.get("distinct", 0), peers.get("sessions", 0)))
        last = st.con.execute("SELECT MAX(indexed_at) FROM sessions").fetchone()[0] or ""
        add("OK" if last else "WARN", "最近入库", last or "（无记录）")
        st.close()

    skill_md = ""
    for cand in (os.path.join(HOME, "SKILL.md"),
                 os.path.join(HOME, "skill", "agent-memory", "SKILL.md")):
        if os.path.isfile(cand):
            skill_md = cand
            break
    if skill_md:
        with open(skill_md, encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
        m = re.search(r'(?m)^version:\s*"([^"]+)"', txt)
        add("OK", "技能版本", m.group(1) if m else "未标注")
    else:
        add("WARN", "技能版本", "找不到 SKILL.md（git 工程形态下正常）")

    # 别名表自检（2026-11-07 GLM 复核发现 3）：同一写法挂到多个实体上时，
    # 反查表 `setdefault` 先到先得、**全程无提示**，会确定性地解析到错的那个实体。
    # 这里只报 WARN，不阻断检索。
    try:
        import aliases
        dups = aliases.duplicates()
        if dups:
            shown = "、".join("%s→%s" % (k, "/".join(v)) for k, v in list(dups.items())[:3])
            more = "（共 %d 条）" % len(dups) if len(dups) > 3 else ""
            add("WARN", "实体别名表", "同一写法挂到多个实体，反查取第一个：%s%s" % (shown, more))
        else:
            add("OK", "实体别名表", "无重复写法")
    except Exception as exc:  # noqa: BLE001
        add("WARN", "实体别名表", "自检失败：%s: %s" % (type(exc).__name__, exc))

    # 注入块新鲜度（2026-11-09）：refresh.ps1 每天写各项目的 .agent-memory/context.md，
    # 但它靠计划任务驱动 —— 任务没注册/被删/机器休假，文件就会悄悄过期，
    # 而 agent 仍照着"旧路径已改名"这类过期事实工作（实测代价：16 次工具调用 vs 2 次）。
    try:
        from inject import freshness, STALE_AFTER_DAYS
        _tg = _load_targets()
        if not _tg:
            add("OK", "注入块", "无注入目标（targets.json 为空）")
        else:
            stale, fresh, missing = [], [], []
            for _t in _tg:
                _f = freshness(_t.get("out", ""), STALE_AFTER_DAYS)
                if not _f["exists"]:
                    missing.append(_t.get("entity", "?"))
                elif _f["stale"]:
                    stale.append((_t.get("entity", "?"), _f))
                else:
                    fresh.append(_t.get("entity", "?"))
            if stale or missing:
                parts = ["%s 过期 %.1f 天" % (e, f["age_days"] or 0) for e, f in stale]
                parts += ["%s 未生成" % e for e in missing]
                add("WARN", "注入块", "；".join(parts) + "（跑 scripts/refresh.ps1 刷新）")
            else:
                add("OK", "注入块", "%d 个目标均新鲜（阈值 %d 天）" % (len(fresh), STALE_AFTER_DAYS))
    except Exception as exc:  # noqa: BLE001
        add("WARN", "注入块", "自检失败：%s: %s" % (type(exc).__name__, exc))

    width = max(len(n) for _l, n, _d in checks)
    print("=== agent-memory doctor ===")
    for level, name, detail in checks:
        print("  [%-5s] %-*s  %s" % (level, width, name, detail))
    errors = sum(1 for level, _n, _d in checks if level == "ERROR")
    warns = sum(1 for level, _n, _d in checks if level == "WARN")
    print("\n结果：%d error / %d warn" % (errors, warns))
    return 1 if errors else 0


def cmd_init(args):
    from init_cmd import init
    store = Store(args.db)
    r = init(store, force=args.force)
    print("=== 初始化本机数据 ===")
    print("  实体表: %s（%d 个实体）"
          % ("已生成" if r["entities_created"] else "已存在（未改）", r["entities"]))
    print("  注入目标: %s" % ("已生成" if r["targets_created"] else "已存在（未改）"))
    if r["candidates"]:
        print("  候选项目（按会话数）：")
        for d, n in r["candidates"]:
            print("    %-40s %d 会话" % (d, n))
    store.close()
    print("\n提示：历史改名（旧名→新名）脚本不猜，请手工补到 index/entities.json。")


def cmd_topic(args):
    store = Store(args.db)
    if args.build:
        from topic_build import build
        print("== 构建话题标签 ==", flush=True)
        res = build(store)
        print("  %d 会话 ｜ 有实体 %d ｜ 有意图 %d ｜ 耗时 %.1fs"
              % (res["sessions"], res["with_entity"], res["with_intent"], res["sec"]))
    cov = store.coverage()
    tot = max(1, cov["sessions"])
    print("\n== 标签覆盖 ==")
    print("  会话 %d ｜ 有实体 %d (%.0f%%) ｜ 有意图 %d (%.0f%%)"
          % (cov["sessions"], cov["with_entity"], 100.0 * cov["with_entity"] / tot,
             cov["with_intent"], 100.0 * cov["with_intent"] / tot))
    print("\n== 实体 TOP（会话数 ｜ 首末时间）==")
    tot_s = max(1, cov["sessions"])
    for r in store.topic_summary("entity")[:args.top]:
        flag = "  ⚠️粗" if r["sessions"] > tot_s * 0.5 else ""
        print("  %-26s %4d 会话 (%2.0f%%) ｜ %s → %s%s"
              % (r["label"], r["sessions"], 100.0 * r["sessions"] / tot_s,
                 (r["first_at"] or "")[:10], (r["last_at"] or "")[:10], flag))
    print("\n== 意图 TOP（覆盖率 >25% 标 ⚠️ 说明太粗，需拆分或收紧关键词）==")
    for r in store.topic_summary("intent")[:args.top]:
        pct = 100.0 * r["sessions"] / tot_s
        flag = "  ⚠️粗" if pct > 25 else ""
        print("  %-14s %4d 会话 (%2.0f%%)%s" % (r["label"], r["sessions"], pct, flag))
    print("\n== 话题组合 (实体 × 意图)，会话数 >= %d ==" % args.pairs)
    for r in store.topic_pairs(min_sessions=args.pairs)[:args.top]:
        print("  %-26s × %-14s %3d 会话 ｜ %s → %s"
              % (r["entity"], r["intent"], r["sessions"],
                 (r["first_at"] or "")[:10], (r["last_at"] or "")[:10]))

    if args.entity:
        rows = store.sessions_for(args.entity, args.intent or "")
        print("\n== 时间线：%s%s（%d 个会话，按时间）=="
              % (args.entity, (" × " + args.intent) if args.intent else "", len(rows)))
        for r in rows[:args.top]:
            print("  %s  %-8s %s"
                  % ((r["started_at"] or "")[:10], r["agent"], (r["title"] or "(无标题)")[:60]))
    store.close()


def cmd_timeline(args):
    from timeline import build_timeline, render
    tl = build_timeline(args.db, args.entity, args.intent or "")
    out = render(tl, max_concl=args.per)
    print(out)
    if args.out:
        parent = os.path.dirname(os.path.abspath(args.out))
        os.makedirs(parent, exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(out)
        print("\n已落盘 -> %s" % args.out)


def cmd_premises(args):
    from premises import check_conclusions
    r = check_conclusions(args.db, args.entity, limit=args.limit)
    s = r["stats"]
    print("=== 前提校验：%s ===" % r["entity"])
    print("  会话 %d ｜ 结论 %d ｜ check_at %s"
          % (r["sessions"], s.get("结论总数", 0), r["check_at"]))
    print("  活目录（该实体现存的）: %s" % (r["live_dirs"].get(r["entity"]) or "（无）"))
    print()
    total = max(1, s.get("结论总数", 0))
    for k, label in (("alive", "🟢 前提通过"),
                     ("dead_with_successor", "🟡 项目已迁移（带注，不劝退）"),
                     ("dead_no_successor", "🔴 真失效"),
                     ("unverified", "⚪ 无可验证前提 / 非项目资产")):
        n = s.get(k, 0)
        print("  %-32s %5d (%4.1f%%)" % (label, n, 100.0 * n / total))
    print()
    for verdict, title in (("dead_no_successor", "🔴 真失效清单"),
                           ("dead_with_successor", "🟡 迁移清单（带注，不劝退）")):
        rows = [it for it in r["items"] if it["verdict"] == verdict][:args.top]
        print("=== %s（%d 条，显示前 %d）===" % (title, s.get(verdict, 0), len(rows)))
        for it in rows:
            print("  [%s] %s" % (it["when"], ", ".join(it["paths"])))
            if it["note"]:
                print("     └ %s" % it["note"])
        print()


def cmd_inject(args):
    from inject import (STALE_AFTER_DAYS, build_cards_block, build_injection,
                        freshness, render_cards_block)
    stale_days = args.stale_days if getattr(args, "stale_days", None) else STALE_AFTER_DAYS

    # ── --check：只查"现有的注入块是否过期"，不生成 ──
    # 用途：日更任务自检、CI、以及 agent 开工前确认"我读到的环境事实还算不算数"。
    if getattr(args, "check", False):
        targets = _load_targets()
        rows = []
        if args.write:
            rows = [("(指定路径)", args.write)]
        elif targets:
            rows = [(t.get("entity", "?"), t.get("out", "")) for t in targets]
        if not rows:
            print("没有可检查的目标（既没给 --write，targets.json 也是空的）", file=sys.stderr)
            return 2
        bad = 0
        for entity, out in rows:
            f = freshness(out, stale_days)
            tag = "STALE" if f["stale"] else "OK"
            if f["stale"]:
                bad += 1
            print("[%-5s] %-10s %s" % (tag, entity, out))
            print("        %s" % f["reason"])
            if f["check_at"]:
                print("        check_at=%s ｜ age=%.1f 天 ｜ 阈值 %d 天"
                      % (f["check_at"], f["age_days"] or 0, stale_days))
        if bad:
            print("\n有 %d 个注入块过期：跑一次 scripts/refresh.ps1（或 inject --write）刷新。"
                  % bad)
            return 1
        return 0

    chunks, stats_lines = [], []

    # ── 卡片块（改进清单第 3 条）：有界注入 + 明说截断 ──
    if getattr(args, "cards", False):
        blk = build_cards_block(
            topic=getattr(args, "topic", "") or "",
            scope=getattr(args, "scope_filter", "") or "",
            max_cards=getattr(args, "max_cards", 0) or 5,
            max_chars=getattr(args, "card_chars", 0) or 900,
            include_dead=getattr(args, "include_dead", False))
        chunks.append(render_cards_block(blk))
        stats_lines.append("卡片：候选 %d ｜ 注入 %d ｜ 截断 %d ｜ %d 字符"
                           % (blk["candidates"], blk["picked"], blk["truncated"], blk["chars"]))

    # ── 环境事实块（原有能力）：给了 entity 才做 ──
    r = None
    if args.entity:
        r = build_injection(args.db, args.entity, max_chars=args.max_chars,
                            stale_days=stale_days)
        chunks.append(r["text"])
        st = r["stats"]
        stats_lines.append("迁移条目 %d → 规则 %d 条 ｜ 失效 %d ｜ %d 字符（约 %d token）"
                           % (st["migrate_items"], st["rules"], st["dead_items"],
                              st["chars"], st["est_tokens"]))

    if not chunks:
        print("什么都没生成：给 <entity>（环境事实）或加 --cards（结论卡）", file=sys.stderr)
        return 2

    text = "\n\n".join(c.rstrip("\n") for c in chunks if c.strip()) + "\n"
    print(text)
    for line in stats_lines:
        print("--- 统计: %s" % line)
    if args.write:
        parent = os.path.dirname(os.path.abspath(args.write))
        os.makedirs(parent, exist_ok=True)
        with open(args.write, "w", encoding="utf-8") as fh:
            fh.write(text)
        print("已写入 -> %s" % args.write)
        if r is not None:
            print("提示：文件头带 stale_after_days=%d；用 `inject --check` 可随时查它是否过期，"
                  "日更见 scripts/refresh.ps1。" % stale_days)
    return 0


def _load_targets() -> list[dict]:
    """读本机 targets.json（`index/targets.json`）里的注入目标。读不到返回 []。"""
    try:
        from paths import TARGETS_FILE
    except Exception:                                  # noqa: BLE001
        return []
    if not os.path.exists(TARGETS_FILE):
        return []
    try:
        with open(TARGETS_FILE, encoding="utf-8-sig") as fh:
            doc = json.load(fh)
        return list(doc.get("targets") or [])
    except Exception:                                  # noqa: BLE001
        return []


def _print_stats(st):
    print("  会话 %d ｜ 消息 %d" % (st["sessions"], st["messages"]))
    for row in st["by_agent"]:
        print("    %-8s %4d 会话 ｜ %6d 条" % (row["agent"], row["sessions"], row["msgs"] or 0))
    peers = st.get("peers") or {}
    if peers:
        print("  peer：%d 个 ｜ 覆盖 %d 个会话（其余 session 不在 git 仓库里，无 peer）"
              % (peers.get("distinct", 0), peers.get("sessions", 0)))


def cmd_docs(args):
    """docs 层自检：这台机器接了哪些 docs 根、有多少 md、最近更新。

    没有配置时明确说"未接入（这层关闭）"，而不是报错 —— 这层本来就是可选的。
    """
    import docs_index
    st = docs_index.stats()
    print("=== docs 层（编译产物）===")
    print("  根来源：%s" % st["source"])
    if not st["roots"]:
        print("  未接入：没有可用的 docs 根（这层关闭，检索自动走会话层）")
        print("  接法：在 %s 写 {\"roots\": [\"<docs 目录>\"]}" % st["config"])
        print("       或设环境变量 DOCS_MCP_ROOTS=<逗号分隔的目录>")
        return 0
    print("  根 %d 个：" % len(st["roots"]))
    for r in st["roots"]:
        print("    - %s" % r)
    print("  md 文件 %d 个 ｜ 最近更新 %s" % (st["files"], st["newest"] or "-"))
    print("  配置文件：%s" % st["config"])
    return 0


def cmd_cards(args):
    """结论卡：add / list / search / supersede / export / import / validate / stats。

    输出一律用 ASCII 标签（`[alive]` 等）而不是 emoji：本仓常在 Windows GBK 控制台里跑，
    emoji 会直接 UnicodeEncodeError（2026-11-08 实测，写 markdown 时踩过同类坑）。
    """
    import cards as C

    act = args.action
    if act == "add":
        ev = []
        for raw in args.ev or []:
            parts = [x.strip() for x in raw.split("|")]
            if len(parts) < 3:
                print("证据格式不对：%r（应为 agent|YYYY-MM-DD|原文摘录[|session]）" % raw,
                      file=sys.stderr)
                return 2
            e = {"agent": parts[0], "date": parts[1], "quote": parts[2]}
            if len(parts) >= 4 and parts[3]:
                e["session"] = parts[3]
            if len(parts) >= 5 and parts[4]:
                e["msg"] = parts[4]          # messages.id：有了它 cards open 才能回原文全文
            ev.append(e)
        card = C.build(args.claim, ev, status=args.status or "alive", topic=args.topic,
                       scope=args.scope, supersedes=args.supersedes_card or [],
                       scopes=args.scopes or None)
        state, msg = C.upsert(card)
        print("%-8s %s" % (state, msg))
        if state == "invalid":
            return 2
        if args.also_supersede:
            ok, m = C.supersede(args.also_supersede, card["id"])
            print("%-8s %s" % ("ok" if ok else "error", m))
            return 0 if ok else 2
        return 0

    if act == "list":
        rows = C.search(args.filter or "", status=args.status, topic=args.topic,
                        scope=args.scope_filter or "")
        print("卡片 %d 张（文件 %s）" % (len(rows), C.cards_file()))
        for c in rows[:args.limit]:
            print(C.render(c))
            print()
        if len(rows) > args.limit:
            print("…… 其余 %d 张，用 --limit 放大" % (len(rows) - args.limit))
        return 0

    if act == "search":
        rows = C.search(args.text, status=args.status, topic=args.topic,
                        scope=args.scope_filter or "")
        print("命中 %d 张" % len(rows))
        for c in rows[:args.limit]:
            print(C.render(c))
            print()
        return 0

    if act == "supersede":
        ok, msg = C.supersede(args.old_id, args.new_id)
        print("%-8s %s" % ("ok" if ok else "error", msg))
        return 0 if ok else 2

    if act == "open":
        # 证据锚点下钻（等价于 TencentDB Agent Memory 的 node_id 回原文）：
        # 卡片里的 quote 只有 200 字，要上下文就靠 evidence.msg 精确取回 messages 全文。
        cid = (args.text or "").strip()
        rows, _ = C.load()
        card = next((c for c in rows if c.get("id") == cid), None)
        if not card:
            print("找不到卡片 %r（用 cards list 看 id）" % cid, file=sys.stderr)
            return 2
        print("卡片 %s" % cid)
        print(C.render(card))
        anchors = [e for e in card.get("evidence") or [] if e.get("msg") not in (None, "")]
        if not anchors:
            print("\n（这张卡的证据没有 msg 锚点，只能看 quote；写入时用 --ev "
                  "agent|date|quote|session|msg 可加锚点）")
            return 0
        store = Store(args.db)
        try:
            for e in anchors:
                m = store.message_by_id(e["msg"])
                print("\n" + "-" * 96)
                if not m:
                    print("证据 #%s：本机库里没有这条消息（跨机或库被重建过）——如实说明，不当成找到"
                          % e["msg"])
                    continue
                print("证据 #%s ｜ %s ｜ %s ｜ %s ｜ %s"
                      % (m["id"], m["agent"], m["role"], m["ts"], m["session_key"]))
                if m.get("title"):
                    print("会话：%s" % m["title"][:80])
                print("")
                print(m["text"])
        finally:
            store.close()
        return 0

    if act == "export":
        if args.md:
            n, warns = C.export_md(args.dst)
            print("导出 Markdown %d 张 -> %s（可被 search --docs-first 检索）" % (n, args.dst))
        else:
            n, warns = C.export_to(args.dst)
            print("导出 %d 张 -> %s" % (n, args.dst))
        for w in warns:
            print("  warn: %s" % w)
        return 0

    if act == "backup":
        baks = C.backups()
        if not baks:
            print("还没有快照（任何一次写操作都会自动留一份）")
            return 0
        print("快照 %d 份（旧 → 新，最多留 %d 份）：" % (len(baks), C.MAX_BACKUPS))
        for b in baks:
            try:
                n = len(C.load(b)[0])
            except Exception:                          # noqa: BLE001
                n = -1
            print("  %-28s %s 张" % (os.path.basename(b), "?" if n < 0 else n))
        return 0

    if act == "restore":
        if not args.yes:
            print("restore 会覆盖当前卡片文件，需加 --yes 确认（当前文件也会先留一份快照，可反悔）",
                  file=sys.stderr)
            return 2
        ok, msg = C.restore(args.text or "")
        print("%-8s %s" % ("ok" if ok else "error", msg))
        return 0 if ok else 2

    if act == "import":
        if args.mode == "replace" and not args.yes:
            print("replace 会整表替换，需加 --yes 确认", file=sys.stderr)
            return 2
        stats, warns = C.import_from(args.src, mode=args.mode)
        print("导入（%s）：库内共 %d 张 ｜ 新增 %d ｜ 更新 %d ｜ 跳过 %d"
              % (stats["mode"], stats["total"], stats["added"], stats["updated"],
                 stats["skipped"]))
        for w in warns:
            print("  warn: %s" % w)
        return 0

    if act == "distill":
        # SOP 结晶（改进清单第 8 条）：把某 topic 的卡确定性重排成一份草稿。
        # 零 LLM；产出是**草稿**，人工审阅后才该落 docs/。
        topic = (getattr(args, "topic", "") or "").strip()
        if not topic:
            print("distill 需要 --topic（要汇总哪个话题）", file=sys.stderr)
            return 2
        dst = getattr(args, "dst", "") or ""
        r = C.distill(topic, dst=dst)
        if not r["cards"]:
            print("topic=%r 下没有卡片" % topic, file=sys.stderr)
            return 0
        if dst:
            print("已生成草稿 -> %s（%d 张卡，证据 %d 条 / 带锚点 %d）"
                  % (dst, r["cards"], r["evidence"], r["anchored"]))
            print("\n下一步：人工审阅；确认无误再提交到 docs/。草稿不是结论。")
        else:
            print(r["text"])
            print("--- 统计: 卡片 %d ｜ 证据 %d（带锚点 %d）" % (r["cards"], r["evidence"], r["anchored"]))
        if r["anchored"] < r["evidence"]:
            print("注意：有 %d 条证据无 msg 锚点，跨机不可回查。" % (r["evidence"] - r["anchored"]))
        return 0

    if act == "conflicts":
        # 矛盾检测（改进清单第 6 条）：只报告，不自动合并/改写。
        # 判据：同 topic + 都还活着 + 无既有推翻关系 + 剥掉否定与情态后 2-gram 相似度达标 + 极性不同。
        pairs = C.detect_conflicts(topic=getattr(args, "topic", "") or "",
                                   min_sim=getattr(args, "min_sim", 0) or 0.6)
        print("=== 疑似矛盾（只报告，不改任何东西）===")
        print("  阈值：剥离否定/情态后 2-gram 相似度 ≥ %.2f" % (getattr(args, "min_sim", 0) or 0.6))
        if not pairs:
            print("  未发现疑似矛盾。")
            return 0
        print("  发现 %d 对：" % len(pairs))
        for p in pairs:
            print("  --- 相似度 %.2f ｜ topic=%s" % (p["similarity"], p["topic"] or "(无)"))
            print("      A %s [%s]%s" % (p["a"]["id"], p["a"]["status"],
                                          "（含否定）" if p["a"]["neg"] else ""))
            print("        %s" % (p["a"]["claim"] or "")[:90])
            print("      B %s [%s]%s" % (p["b"]["id"], p["b"]["status"],
                                          "（含否定）" if p["b"]["neg"] else ""))
            print("        %s" % (p["b"]["claim"] or "")[:90])
        print("\n裁决方式：确认后 `cards supersede --old-id <旧> --new-id <新>`，"
              "或改一张卡的 status。系统不会自动改。")
        return 0

    if act == "log":
        # 审计日志（改进清单第 5 条）：谁在何时改了什么，改前/改后哈希。
        # 巡检会自动改状态、多个 agent 都可能写卡 —— 没有它追不到"谁改的"。
        cid = (args.text or "").strip()
        rows = C.read_audit(card_id=cid, limit=args.limit or 30)
        if not rows:
            print("没有审计记录%s（文件 %s）"
                  % (("（card_id=%s）" % cid) if cid else "", C.audit_file()), file=sys.stderr)
            return 0
        print("=== 卡片审计（新 → 旧，显示 %d 条%s）==="
              % (len(rows), ("，card_id=%s" % cid) if cid else ""))
        for r in rows:
            arrow = ""
            if r.get("before") or r.get("after"):
                arrow = "  [%s → %s]" % (r.get("before") or "—", r.get("after") or "—")
            print("  %s  %-14s %-12s %s%s"
                  % (r.get("at", ""), r.get("op", ""), r.get("by", ""),
                     r.get("card_id") or "(无)", arrow))
            if r.get("note"):
                print("      %s" % r["note"])
        print("\n文件：%s" % C.audit_file())
        return 0

    if act == "audit":
        # 前提巡检（改进清单第 4 条）：把"结论里提到的路径现在还在不在"交给 premises 判，
        # 命中失效前提的卡置 stale（不删、留痕、可回滚）。默认只报告，--apply 才写。
        import premises as P
        live = P.live_dirs_by_entity(args.db)
        d2e = P.dir_entity_map(args.db)

        def _analyze(card):
            text = " ".join([card.get(k) or "" for k in ("claim", "scope")] +
                            [(e.get("quote") or "") for e in card.get("evidence") or []])
            out = []
            for p in P.extract_paths(text):
                if not P.is_project_asset(p):
                    continue
                verdict, note = P.judge_path(p, live, d2e)
                out.append({"path": p, "verdict": verdict, "note": note})
            return out

        rep = C.audit_cards(_analyze, apply=getattr(args, "apply", False))
        print("=== 卡片前提巡检 ===")
        print("  卡片 %d 张 ｜ 扫描 %d 张 ｜ 无可验证前提 %d 张 ｜ 前提失效 %d 张%s"
              % (rep["cards"], rep["scanned"], rep["no_paths"], len(rep["candidates"]),
                 ("（**已置 stale**）" if getattr(args, "apply", False) else "（仅报告，未改动）")))
        for item in rep["candidates"]:
            print("  %s %s" % ("✗" if getattr(args, "apply", False) else "·",
                               (item["claim"] or "")[:60]))
            print("      %s" % item["reason"])
        if rep["candidates"] and not getattr(args, "apply", False):
            print("\n要写回（置 stale + 记录 status_history）请加 --apply。")
        for w in rep["warnings"]:
            print("  warn: %s" % w)
        return 0 if not rep["candidates"] else (0 if getattr(args, "apply", False) else 0)

    if act == "validate":
        all_cards, warns = C.load()
        bad = 0
        for c in all_cards:
            errs = C.validate(c)
            if errs:
                bad += 1
                print("非法 %s：%s" % (c.get("id") or "(无 id)", "；".join(errs)))
        print("校验 %d 张 ｜ 非法 %d 张 ｜ 读警告 %d 条" % (len(all_cards), bad, len(warns)))
        for w in warns:
            print("  warn: %s" % w)
        rc = 1 if bad else 0

        # --verify：把 quote 回到原文核对（格式校验之外的事实校验）。
        # 单独开关的理由：要查会话库、比格式校验慢；且跨机卡片本来就无法回查，
        # 所以默认不做，做了要如实统计（无锚点不计入分母）。
        if getattr(args, "verify", False):
            store = Store(args.db)
            try:
                def _fetch(mid):
                    m = store.message_by_id(mid)
                    return m["text"] if m else None
                vr = C.verify_cards(_fetch)
            finally:
                store.close()
            print()
            print("=== 证据核验（回到原文）===")
            print("  卡片 %d 张 ｜ 证据 %d 条：可验证 %d ／ 不符 %d ／ 消息已不在 %d ／ 无锚点 %d"
                  % (vr["cards"], vr["evidence"], vr["verified"], vr["mismatch"],
                     vr["missing_msg"], vr["no_anchor"]))
            print("  **可验证率 %.0f%%**（分母 = 可验证+不符+消息已不在；无锚点不计）"
                  % (vr["verifiable_ratio"] * 100))
            for item in vr["bad_cards"]:
                d = item["detail"]
                print("  x %s %s" % (item["id"] or "(无 id)", (item["claim"] or "")[:50]))
                for i, why in d["mismatch"]:
                    print("      evidence[%d] %s" % (i, why))
                if d["missing_msg"]:
                    print("      evidence%s 的 msg 在本机库里找不到（跨机或库被重建）"
                          % d["missing_msg"])
            if vr["mismatch"]:
                rc = 1
        return rc

    # stats
    s = C.stats()
    print("=== 结论卡 ===")
    print("  文件 %s" % s["file"])
    print("  共 %d 张 ｜ " % s["total"] +
          " ｜ ".join("%s %d" % (k, v) for k, v in s["by_status"].items()))
    if s["topics"]:
        print("  话题：" + "、".join("%s(%d)" % (k, v) for k, v in
                                  sorted(s["topics"].items(), key=lambda x: -x[1])[:8]))
    for w in s["warnings"]:
        print("  warn: %s" % w)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="agent-memory", description="多 agent 会话索引")
    ap.add_argument("--db", default=None, help="索引库路径（默认由 paths.DB_FILE 决定）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("ingest", help="采集并写入索引")
    p.add_argument("--agent", default="all",
                   choices=["all", "dsh", "codex", "claude", "hermes",
                            "workbuddy", "codebuddy"])
    p.add_argument("--limit", type=int, default=0, help="每个来源只取前 N 个会话（调试）")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("search", help="检索（可先查 docs 编译层）")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--trigram", action="store_true", help="用 trigram 索引（中文短语更准）")
    p.add_argument("--peer", default="",
                   help="只检索该工作区身份（git origin 派生，子串匹配，如 demo-base）")
    p.add_argument("--docs-first", action="store_true",
                   help="先查 docs 层（编译产物），命中就不查会话；未配置根时自动跳过")
    p.add_argument("--with-sessions", action="store_true",
                   help="配合 --docs-first：docs 命中后仍继续查原始会话")
    p.add_argument("--max-chars", type=int, default=0,
                   help="docs 层总字符预算（0=不限）；借鉴 TencentDB Agent Memory 的召回预算")
    p.add_argument("--timeout-ms", type=int, default=0,
                   help="docs 层扫描超时毫秒（0=不限）；超时如实提示并回落会话")
    p.add_argument("--cross-message", action="store_true",
                   help="会话层：多词未在同一条消息共现时，按同一会话相邻 ≤3 条消息再找一次")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("docs", help="docs 层（编译产物）：查看配置的根与命中情况")
    p.add_argument("action", nargs="?", default="stats", choices=["stats"])
    p.set_defaults(func=cmd_docs)

    p = sub.add_parser("peers", help="工作区身份（peer）列表 / 补算")
    p.add_argument("--backfill", action="store_true", help="给空 peer 的已入库会话补算（幂等）")
    p.add_argument("--top", type=int, default=20, help="显示前 N 个 peer")
    p.set_defaults(func=cmd_peers)

    p = sub.add_parser("stats", help="索引统计")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("doctor", help="环境自检（依赖 / 索引 / schema 版本 / 数据新鲜度）")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("topics", help="话题归并（实体 × 意图）")
    p.add_argument("--build", action="store_true", help="重算全部会话的标签（幂等）")
    p.add_argument("--pairs", type=int, default=2, help="组合视图的最小会话数")
    p.add_argument("--top", type=int, default=15, help="每节显示前 N 条")
    p.add_argument("--entity", default="", help="列出该实体下的会话时间线")
    p.add_argument("--intent", default="", help="配合 --entity 限定意图")
    p.set_defaults(func=cmd_topic)

    p = sub.add_parser("init", help="首次安装/换机：生成本机实体表与注入目标")
    p.add_argument("--force", action="store_true", help="覆盖重建（会丢手工加的别名）")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("timeline", help="演变时间线（某话题的结论按时间排 + 冲突）")
    p.add_argument("entity", help="实体名，如 demo-kb / PageIndex")
    p.add_argument("intent", nargs="?", default="", help="可选：意图标签")
    p.add_argument("--per", type=int, default=3, help="每会话最多显示几条结论")
    p.add_argument("--out", default="", help="落盘路径（markdown）")
    p.set_defaults(func=cmd_timeline)

    p = sub.add_parser("premises", help="前提校验（三路判定：活 / 迁移 / 真失效）")
    p.add_argument("entity", help="实体名，如 demo-kb")
    p.add_argument("--limit", type=int, default=0, help="只查前 N 个会话")
    p.add_argument("--top", type=int, default=10, help="每类显示前 N 条")
    p.set_defaults(func=cmd_premises)

    p = sub.add_parser("inject", help="生成可粘贴进会话开头的「环境事实」块（可查过期）")
    p.add_argument("entity", nargs="?", default="", help="实体名，如 demo-kb（--check 时可省）")
    p.add_argument("--max-chars", type=int, default=1400, help="字符预算（默认约 500 token）")
    p.add_argument("--write", default="", help="写入文件（如 .agent-memory/context.md）")
    p.add_argument("--cards", action="store_true",
                   help="同时注入「相关结论卡」（有界：--max-cards / --card-chars，截断会明说）")
    p.add_argument("--topic", default="", help="--cards：只取该话题的卡")
    p.add_argument("--max-cards", type=int, default=5, help="--cards：最多注入几条（默认 5）")
    p.add_argument("--card-chars", type=int, default=900, help="--cards：卡片块字符上限（默认 900）")
    p.add_argument("--include-dead", action="store_true",
                   help="--cards：连「已被推翻」的卡一起注入（默认排除；它们标为 已被推翻）")
    p.add_argument("--check", action="store_true",
                   help="只检查已有注入块是否过期（不生成）；过期退出码 1，供日更/CI/agent 自检")
    p.add_argument("--stale-days", type=int, default=0,
                   help="过期阈值天数（默认 3）")
    p.set_defaults(func=cmd_inject)

    # ── 结论卡（编译层）：把会话压成可复用断言，独立于项目目录，复制即可迁移 ──
    p = sub.add_parser("cards", help="结论卡：add/list/search/open/supersede/export/import/backup/restore/validate/stats")
    p.add_argument("action",
                   choices=["add", "list", "search", "open", "supersede", "export", "import",
                            "backup", "restore", "audit", "log", "conflicts", "distill",
                            "validate", "stats"])
    p.add_argument("text", nargs="?", default="",
                   help="search 的关键词 / open 的卡 id / restore 的快照文件名 / 省略")
    p.add_argument("--claim", default="", help="add：一句话断言")
    p.add_argument("--status", default="",
                   help="add 默认 alive；list/search 不填则不限。"
                        "取值 alive/stale/dead/unverified（也认中文：仍成立/前提已变/已被推翻/未验证）")
    p.add_argument("--topic", default="", help="add/search：话题")
    p.add_argument("--scope", default="",
                   help="add：适用范围（自由文本说明；建议必填，否则结论会被过度泛化）")
    p.add_argument("--scopes", default="",
                   help="add：结构化作用域，逗号分隔，如 \"machine,project:F:/demo-base\""
                        "（machine=全机通用；project:<路径>=仅该项目）。缺省时旧卡视为 machine")
    p.add_argument("--scope-filter", default="",
                   help="list/search：只出属于该作用域的卡（machine 或 project:<路径>，项目按路径前缀匹配）")
    p.add_argument("--ev", action="append", default=[],
                   help="add：证据，格式 agent|YYYY-MM-DD|原文摘录[|session][|msg_id]，可重复；"
                        "msg_id 是 messages.id，加了才能用 cards open 回原文全文")
    p.add_argument("--supersedes-card", action="append", default=[],
                   help="add：本卡推翻了哪张（可重复）")
    p.add_argument("--also-supersede", default="",
                   help="add：顺手把这张旧卡标成 dead（等价于随后再跑 supersede）")
    p.add_argument("--filter", default="", help="list：子串过滤")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--old-id", default="", help="supersede：被推翻的卡")
    p.add_argument("--new-id", default="", help="supersede：新的卡")
    p.add_argument("--dst", default="", help="export：目标路径（--md 时是 .md）")
    p.add_argument("--md", action="store_true",
                   help="export：导出人类可读 Markdown（按 topic 分组，可被 docs 层检索）")
    p.add_argument("--src", default="", help="import：源 JSONL 路径")
    p.add_argument("--mode", default="merge", choices=["merge", "replace"],
                   help="import：merge（按 id 取较新）/ replace（整表替换，需 --yes）")
    p.add_argument("--yes", action="store_true", help="import --mode replace 的确认")
    p.add_argument("--min-sim", type=float, default=0.6,
                   help="conflicts：相似度阈值（默认 0.6；调高更严、调低更多候选）")
    p.add_argument("--apply", action="store_true",
                   help="audit：把命中失效前提的卡置 stale 并记录 status_history（默认只报告）")
    p.add_argument("--verify", action="store_true",
                   help="validate：把证据 quote 回到原文核对（查会话库；不符则退出码 1）")
    p.set_defaults(func=cmd_cards)

    args = ap.parse_args(argv)
    # 索引库路径统一由 paths.DB_FILE 决定（env 优先），消除"两个真相源"：
    # 否则 AGENT_MEMORY_HOME 指向别处时，库写在代码目录而词典读 env 目录，实体表与库分家。
    if not getattr(args, "db", None):
        try:
            from paths import DB_FILE
            args.db = DB_FILE
        except Exception:                                  # noqa: BLE001
            args.db = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "index", "sessions.db")
    # 实体同义词表来自数据文件（每台机器不同），启动时载入；缺文件则退化为"目录名即实体"
    try:
        from topics import load_entities
        load_entities()
    except Exception:                                      # noqa: BLE001
        pass
    # doctor 等命令返回退出码；其余命令返回 None（视为 0）
    _rc = args.func(args)
    sys.exit(0 if _rc is None else _rc)


if __name__ == "__main__":
    main()
