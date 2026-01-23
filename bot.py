import json
import os
import re
import sys
from datetime import datetime
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

# ===================== 你要填 =====================
BOT_TOKEN = "8526105349:AAECZ57A2_Lps2J99qPyZE1FhmWy_TGl4pw"

# 允许操作机器人的人（Telegram 数字ID）
ADMIN_IDS = {8007220803,5627412170,6682993271,1868773653}  # 你可以加多个：{8007220803, 7736035882}
# =================================================

# ===== 路径：永远以脚本所在目录为准 =====
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ALLOWLIST_FILE = os.path.join(BASE_DIR, "allowlist.txt")
STATE_FILE     = os.path.join(BASE_DIR, "bot_state.json")
SEEN_FILE      = os.path.join(BASE_DIR, "bot_seen.json")
LOG_FILE       = os.path.join(BASE_DIR, "bot.log")

# ===== 地址识别：允许后面跟字符，后面会统一截断成标准长度 =====
TRC20_RE = re.compile(r"T[1-9A-HJ-NP-Za-km-z]{33,120}")
EVM_RE   = re.compile(r"0x[a-fA-F0-9]{40}")

def log(msg: str):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except:
        pass

def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def normalize_text(s: str) -> str:
    if not s:
        return ""
    # 去掉常见零宽字符/全角空格
    s = s.replace("\u200b", "").replace("\u200c", "").replace("\u200d", "").replace("\ufeff", "")
    s = s.replace("\u3000", " ")
    return s

def normalize_addr(a: str) -> str:
    if not a:
        return ""
    a = normalize_text(a)
    return a.strip().lower()

def canon_addr(a: str) -> str:
    """
    统一成标准地址，解决“加白不生效”
    - TRC20：34位（T + 33）
    - EVM：42位（0x + 40）
    """
    a = normalize_addr(a)
    if a.startswith("t") and len(a) >= 34:
        return a[:34]
    if a.startswith("0x") and len(a) >= 42:
        return a[:42]
    return a

def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"load_json failed: {path} err={e}")
        return default

def save_json(path, data):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log(f"save_json failed: {path} err={e}")

# allowlist 自动热加载（文件一保存就生效）
_allowlist_cache = set()
_allowlist_mtime = None

def load_allowlist():
    s = set()
    if not os.path.exists(ALLOWLIST_FILE):
        return s
    with open(ALLOWLIST_FILE, "r", encoding="utf-8") as f:
        for line in f:
            x = canon_addr(line)
            if x and not x.startswith("#"):
                s.add(x)
    return s

def get_allowlist():
    global _allowlist_cache, _allowlist_mtime
    if not os.path.exists(ALLOWLIST_FILE):
        _allowlist_cache = set()
        _allowlist_mtime = None
        return _allowlist_cache
    mtime = os.path.getmtime(ALLOWLIST_FILE)
    if _allowlist_mtime != mtime:
        _allowlist_cache = load_allowlist()
        _allowlist_mtime = mtime
        log(f"ALLOWLIST auto-reloaded count={len(_allowlist_cache)} path={ALLOWLIST_FILE}")
    return _allowlist_cache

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
    await update.message.reply_text("❌ 你没有权限操作此机器人")

# ------------------ 状态 ------------------

# state:
# {
#   "alert_chat_id": -100xxx,
#   "bound_chat_ids": [-100a, -100b],
#   "alert_every_time": true/false,   # true=每次都报；false=去重
#   "dedupe_scope": "per_group"/"global"
# }
state = load_json(STATE_FILE, {
    "alert_chat_id": None,
    "bound_chat_ids": [],
    "alert_every_time": True,
    "dedupe_scope": "per_group",
})

seen = load_json(SEEN_FILE, {})  # global:{addr:true}  per_group:{chatid:{addr:true}}

def persist():
    save_json(STATE_FILE, state)
    save_json(SEEN_FILE, seen)

def is_bound(chat_id: int) -> bool:
    return chat_id in set(state.get("bound_chat_ids", []))

def seen_check(chat_id: int, addr: str) -> bool:
    if state.get("alert_every_time", True):
        return False
    scope = state.get("dedupe_scope", "per_group")
    if scope == "global":
        return bool(seen.get(addr))
    return bool(seen.get(str(chat_id), {}).get(addr))

def seen_mark(chat_id: int, addr: str):
    scope = state.get("dedupe_scope", "per_group")
    if scope == "global":
        seen[addr] = True
        return
    key = str(chat_id)
    if key not in seen:
        seen[key] = {}
    seen[key][addr] = True

# ------------------ 命令（加前缀避免冲突）------------------

async def cmd_w_setalert(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    chat = update.effective_chat
    state["alert_chat_id"] = chat.id
    persist()
    await update.message.reply_text(f"✅ 已设置本群为报警群\nID: {chat.id}")

async def cmd_w_bind(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    chat = update.effective_chat
    if chat.id not in state["bound_chat_ids"]:
        state["bound_chat_ids"].append(chat.id)
        persist()
    await update.message.reply_text(f"✅ 本群已绑定监控\nID: {chat.id}")

async def cmd_w_unbind(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    chat = update.effective_chat
    if chat.id in state["bound_chat_ids"]:
        state["bound_chat_ids"].remove(chat.id)
        persist()
        await update.message.reply_text("✅ 已解绑，本群不再监控")
    else:
        await update.message.reply_text("ℹ️ 本群未绑定")

async def cmd_w_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    allowlist = get_allowlist()
    msg = (
        "📌 状态\n"
        f"- BASE_DIR: {BASE_DIR}\n"
        f"- allowlist路径: {ALLOWLIST_FILE}\n"
        f"- allowlist存在: {os.path.exists(ALLOWLIST_FILE)}\n"
        f"- allowlist数量: {len(allowlist)}\n"
        f"- 报警群ID: {state.get('alert_chat_id')}\n"
        f"- 监控群数量: {len(state.get('bound_chat_ids', []))}\n"
        f"- 每次都报警: {state.get('alert_every_time')}\n"
        f"- 去重范围: {state.get('dedupe_scope')}\n"
    )
    await update.message.reply_text(msg)

async def cmd_w_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    if not context.args:
        return await update.message.reply_text(
            "用法：\n"
            "/w_mode every        (每次都报警)\n"
            "/w_mode dedupe       (开启去重)\n"
            "/w_mode scope global\n"
            "/w_mode scope per_group"
        )
    if context.args[0] == "every":
        state["alert_every_time"] = True
        persist()
        return await update.message.reply_text("✅ 模式：每次出现都报警（不去重）")
    if context.args[0] == "dedupe":
        state["alert_every_time"] = False
        persist()
        return await update.message.reply_text("✅ 模式：开启去重（同地址不重复报警）")
    if context.args[0] == "scope" and len(context.args) >= 2 and context.args[1] in ("global", "per_group"):
        state["dedupe_scope"] = context.args[1]
        persist()
        return await update.message.reply_text(f"✅ 去重范围：{state['dedupe_scope']}")
    await update.message.reply_text("参数不对，发 /w_mode 看用法")

async def cmd_w_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /w_check <地址或包含地址的文本>
    返回：机器人识别到的标准地址、是否在白名单
    """
    if not is_admin(update):
        return await deny(update)
    if not context.args:
        return await update.message.reply_text("用法：/w_check <地址或包含地址的文本>")

    text = " ".join(context.args)
    addrs = extract_addresses(text)
    if not addrs:
        return await update.message.reply_text("❌ 没识别到地址")

    allowlist = get_allowlist()
    lines = []
    for a in addrs:
        lines.append(f"{a}  |  白名单={'是' if a in allowlist else '否'}")
    await update.message.reply_text("识别结果：\n" + "\n".join(lines))

# ------------------ 监听 ------------------

async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not msg.text:
        return
    chat = update.effective_chat
    if not chat:
        return

    # 只监控绑定的群
    if not is_bound(chat.id):
        return

    addrs = extract_addresses(msg.text)
    if not addrs:
        return

    allowlist = get_allowlist()

    hits = []
    for a in addrs:
        if a in allowlist:
            continue
        if seen_check(chat.id, a):
            continue
        hits.append(a)
        if not state.get("alert_every_time", True):
            seen_mark(chat.id, a)

    if not hits:
        return

    alert_id = state.get("alert_chat_id")
    if not alert_id:
        return  # 没设报警群就不报（避免在监控群刷屏）

    if not state.get("alert_every_time", True):
        persist()

    user = msg.from_user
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
    log("=====================================================")
    log("Bot starting...")
    log(f"Python: {sys.version}")
    log(f"BASE_DIR: {BASE_DIR}")
    log(f"ALLOWLIST_FILE: {ALLOWLIST_FILE}")
    log("=====================================================")

    if not BOT_TOKEN or ":" not in BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN 不正确：必须形如 123456:AA...")

    app = Application.builder().token(BOT_TOKEN).build()

    # 命令都加 w_ 前缀，避免和别的机器人冲突
    app.add_handler(CommandHandler("w_setalert", cmd_w_setalert))
    app.add_handler(CommandHandler("w_bind", cmd_w_bind))
    app.add_handler(CommandHandler("w_unbind", cmd_w_unbind))
    app.add_handler(CommandHandler("w_status", cmd_w_status))
    app.add_handler(CommandHandler("w_mode", cmd_w_mode))
    app.add_handler(CommandHandler("w_check", cmd_w_check))

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))

    log("Bot running... Ctrl+C stop")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()

