import os
import re
import sys
from datetime import datetime

import psycopg
from psycopg.types.json import Jsonb

from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

# ===================== 你要填：管理员ID（只填ID） =====================
ADMIN_IDS = {8007220803, 5627412170, 6682993271, 1868773653,7261403269,8024018596,7919718358,7508822501,8024018596}
# ====================================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DB_URL = os.getenv("DATABASE_URL", "")

# ===== ENV 自检（不打印真实密钥）=====
print("=====================================================")
print("Bot starting...")
print("ENV CHECK -> BOT_TOKEN len:", len(BOT_TOKEN))
print("ENV CHECK -> DATABASE_URL exists:", bool(DB_URL))
print("Python:", sys.version)
print("=====================================================")

if not BOT_TOKEN or ":" not in BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN 未设置或不正确：请在 Railway Variables 里设置 BOT_TOKEN")
if not DB_URL or not DB_URL.startswith("postgres"):
    raise RuntimeError("DATABASE_URL 未设置或不正确：请在 Railway Variables 里设置 DATABASE_URL")

# ===== 地址识别 =====
TRC20_RE = re.compile(r"\bT[1-9A-HJ-NP-Za-km-z]{33}\b")
EVM_RE = re.compile(r"\b0x[a-fA-F0-9]{40}\b")


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def normalize_text(s: str) -> str:
    if not s:
        return ""
    s = s.replace("\u200b", "").replace("\u200c", "").replace("\u200d", "").replace("\ufeff", "")
    s = s.replace("\u3000", " ")
    return s


def canon_addr(a: str) -> str:
    a = normalize_text(a).strip()
    if a.startswith(("0x", "0X")) and len(a) >= 42:
        return a[:42].lower()
    if a.startswith(("T", "t")) and len(a) >= 34:
        return a[:34]  # TRC20 不 lower
    return a


def extract_addresses(text: str):
    text = normalize_text(text)
    if not text:
        return []
    found = set()
    for m in TRC20_RE.findall(text):
        found.add(canon_addr(m))
    for m in EVM_RE.findall(text):
        found.add(canon_addr(m))
    return list(found)


# ------------------ 权限 ------------------
def is_admin(update: Update) -> bool:
    u = update.effective_user
    return bool(u and u.id in ADMIN_IDS)


async def deny(update: Update):
    msg = update.effective_message
    if msg:
        await msg.reply_text("❌ 你没有权限操作此机器人")


# ------------------ 数据库 ------------------
DEFAULT_STATE = {
    "alert_chat_id": None,
    "bound_chat_ids": [],
    "alert_every_time": True,    # True=每次都报；False=去重
    "dedupe_scope": "per_group", # per_group / global
}


def db_conn():
    # autocommit=True 省心
    return psycopg.connect(DB_URL, autocommit=True)


def init_db():
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
            create table if not exists bot_kv (
              k text primary key,
              v jsonb not null,
              updated_at timestamptz not null default now()
            );
            """)
            cur.execute("""
            create table if not exists allowlist (
              addr text primary key,
              added_by bigint,
              added_at timestamptz default now()
            );
            """)
            cur.execute("""
            create table if not exists seen_addr (
              scope text not null,   -- 'global' 或 'chat:<id>'
              addr  text not null,
              first_seen_at timestamptz default now(),
              primary key (scope, addr)
            );
            """)

            cur.execute("select v from bot_kv where k='state'")
            row = cur.fetchone()
            if not row:
                cur.execute(
                    "insert into bot_kv(k, v) values('state', %s)",
                    (Jsonb(DEFAULT_STATE),)
                )


def db_get_state():
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("select v from bot_kv where k='state'")
            row = cur.fetchone()
            return row[0] if row else DEFAULT_STATE.copy()


def db_save_state(state_obj: dict):
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "insert into bot_kv(k, v) values('state', %s) "
                "on conflict (k) do update set v=excluded.v, updated_at=now()",
                (Jsonb(state_obj),)
            )


def db_get_allowlist() -> set:
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("select addr from allowlist")
            return set(r[0] for r in cur.fetchall())


def db_allow_add(addr: str, uid: int):
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "insert into allowlist(addr, added_by) values(%s, %s) on conflict do nothing",
                (addr, uid)
            )


def db_allow_del(addr: str):
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("delete from allowlist where addr=%s", (addr,))


def db_seen_check(scope: str, addr: str) -> bool:
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("select 1 from seen_addr where scope=%s and addr=%s", (scope, addr))
            return cur.fetchone() is not None


def db_seen_mark(scope: str, addr: str):
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "insert into seen_addr(scope, addr) values(%s, %s) on conflict do nothing",
                (scope, addr)
            )


def db_seen_reset(scope: str | None = None):
    with db_conn() as conn:
        with conn.cursor() as cur:
            if scope:
                cur.execute("delete from seen_addr where scope=%s", (scope,))
            else:
                cur.execute("delete from seen_addr")


# ------------------ 运行态 state ------------------
state = {}


def persist():
    db_save_state(state)


def is_bound(chat_id: int) -> bool:
    return chat_id in set(state.get("bound_chat_ids", []))


def get_allowlist() -> set:
    return db_get_allowlist()


def seen_scope(chat_id: int) -> str:
    if state.get("dedupe_scope", "per_group") == "global":
        return "global"
    return f"chat:{chat_id}"


def should_skip_by_seen(chat_id: int, addr: str) -> bool:
    if state.get("alert_every_time", True):
        return False
    return db_seen_check(seen_scope(chat_id), addr)


def mark_seen(chat_id: int, addr: str):
    db_seen_mark(seen_scope(chat_id), addr)


# ------------------ 命令 ------------------
async def cmd_w_setalert(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    chat = update.effective_chat
    state["alert_chat_id"] = chat.id
    persist()
    await update.effective_message.reply_text(f"✅ 已设置本群为报警群\nID: {chat.id}")


async def cmd_w_bind(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    chat = update.effective_chat
    if chat.id not in state["bound_chat_ids"]:
        state["bound_chat_ids"].append(chat.id)
        persist()
    await update.effective_message.reply_text(f"✅ 本群已绑定监控\nID: {chat.id}")


async def cmd_w_unbind(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    chat = update.effective_chat
    if chat.id in state["bound_chat_ids"]:
        state["bound_chat_ids"].remove(chat.id)
        persist()
        await update.effective_message.reply_text("✅ 已解绑，本群不再监控")
    else:
        await update.effective_message.reply_text("ℹ️ 本群未绑定")


async def cmd_w_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    al = get_allowlist()
    msg = (
        "📌 状态\n"
        f"- 报警群ID: {state.get('alert_chat_id')}\n"
        f"- 监控群数量: {len(state.get('bound_chat_ids', []))}\n"
        f"- 每次都报警: {state.get('alert_every_time')}\n"
        f"- 去重范围: {state.get('dedupe_scope')}\n"
        f"- 白名单数量: {len(al)}\n"
    )
    await update.effective_message.reply_text(msg)


async def cmd_w_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    if not context.args:
        return await update.effective_message.reply_text(
            "用法：\n"
            "/w_mode every        (每次都报警)\n"
            "/w_mode dedupe       (开启去重)\n"
            "/w_mode scope global\n"
            "/w_mode scope per_group"
        )

    if context.args[0] == "every":
        state["alert_every_time"] = True
        persist()
        return await update.effective_message.reply_text("✅ 模式：每次出现都报警（不去重）")

    if context.args[0] == "dedupe":
        state["alert_every_time"] = False
        persist()
        return await update.effective_message.reply_text("✅ 模式：开启去重（同地址不重复报警）")

    if context.args[0] == "scope" and len(context.args) >= 2 and context.args[1] in ("global", "per_group"):
        state["dedupe_scope"] = context.args[1]
        persist()
        return await update.effective_message.reply_text(f"✅ 去重范围：{state['dedupe_scope']}")

    await update.effective_message.reply_text("参数不对，发 /w_mode 看用法")


async def cmd_w_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    if not context.args:
        return await update.effective_message.reply_text("用法：/w_check <地址或包含地址的文本>")

    text = " ".join(context.args)
    addrs = extract_addresses(text)
    if not addrs:
        return await update.effective_message.reply_text("❌ 没识别到地址")

    al = get_allowlist()
    lines = [f"{a}  |  白名单={'是' if a in al else '否'}" for a in addrs]
    await update.effective_message.reply_text("识别结果：\n" + "\n".join(lines))


async def cmd_w_allow_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    if not context.args:
        return await update.effective_message.reply_text("用法：/w_allow_add <地址>")
    addr = canon_addr(" ".join(context.args))
    db_allow_add(addr, update.effective_user.id)
    await update.effective_message.reply_text(f"✅ 已加白：{addr}")


async def cmd_w_allow_del(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    if not context.args:
        return await update.effective_message.reply_text("用法：/w_allow_del <地址>")
    addr = canon_addr(" ".join(context.args))
    db_allow_del(addr)
    await update.effective_message.reply_text(f"🗑 已删白：{addr}")


async def cmd_w_allow_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    al = sorted(get_allowlist())
    if not al:
        return await update.effective_message.reply_text("白名单为空")
    await update.effective_message.reply_text("白名单：\n" + "\n".join(al[:200]))


async def cmd_w_seen_reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    if not context.args:
        return await update.effective_message.reply_text("用法：/w_seen_reset all 或 /w_seen_reset this")

    if context.args[0] == "all":
        db_seen_reset(None)
        return await update.effective_message.reply_text("✅ 已清空全部去重记录")

    if context.args[0] == "this":
        chat = update.effective_chat
        scope = seen_scope(chat.id)
        db_seen_reset(scope)
        return await update.effective_message.reply_text(f"✅ 已清空本范围去重记录：{scope}")

    await update.effective_message.reply_text("参数不对：/w_seen_reset all 或 /w_seen_reset this")


# ------------------ 监听 ------------------
async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg or not getattr(msg, "text", None):
        return
    chat = update.effective_chat
    if not chat:
        return

    if not is_bound(chat.id):
        return

    addrs = extract_addresses(msg.text)
    if not addrs:
        return

    al = get_allowlist()
    hits = []
    for a in addrs:
        if a in al:
            continue
        if should_skip_by_seen(chat.id, a):
            continue
        hits.append(a)
        if not state.get("alert_every_time", True):
            mark_seen(chat.id, a)

    if not hits:
        return

    alert_id = state.get("alert_chat_id")
    if not alert_id:
        return

    user = getattr(msg, "from_user", None)
    sender = f"@{user.username}" if user and user.username else (user.full_name if user else "Unknown")
    title = chat.title or str(chat.id)

    alert_text = (
        f"🚨【地址报警】\n"
        f"时间：{now_str()}\n"
        f"来源群：{title}\n"
        f"群ID：{chat.id}\n"
        f"发送人：{sender}\n"
        f"命中地址：\n" + "\n".join(hits) +
        f"\n\n原文(截断)：\n{msg.text[:1200]}"
    )
    await context.bot.send_message(chat_id=alert_id, text=alert_text)


# ------------------ 启动 ------------------
def main():
    init_db()

    global state
    state = db_get_state()

    # 补齐字段
    for k, v in DEFAULT_STATE.items():
        state.setdefault(k, v)
    persist()

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("w_setalert", cmd_w_setalert))
    app.add_handler(CommandHandler("w_bind", cmd_w_bind))
    app.add_handler(CommandHandler("w_unbind", cmd_w_unbind))
    app.add_handler(CommandHandler("w_status", cmd_w_status))
    app.add_handler(CommandHandler("w_mode", cmd_w_mode))
    app.add_handler(CommandHandler("w_check", cmd_w_check))

    app.add_handler(CommandHandler("w_allow_add", cmd_w_allow_add))
    app.add_handler(CommandHandler("w_allow_del", cmd_w_allow_del))
    app.add_handler(CommandHandler("w_allow_list", cmd_w_allow_list))
    app.add_handler(CommandHandler("w_seen_reset", cmd_w_seen_reset))

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))

    print("Bot running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()



