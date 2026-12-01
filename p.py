import asyncio
import random
import json
import os
import time
import logging
import requests
from collections import Counter
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    MessageHandler,
    ChatMemberHandler,
    CommandHandler,
    CallbackQueryHandler,
    ChatJoinRequestHandler,
    filters,
    ContextTypes,
)

# ================== YOUR BOT TOKEN ==================
BOT_TOKEN = "8824688876:AAHjgUURMKRoQqtK2IaUuuEbVDHRLpJPihk"
# ====================================================

# ================== JSONBIN SETUP ==================
JSONBIN_BIN_ID = "6b0ed2fe9ae09061bb8f0da9"
JSONBIN_MASTER_KEY = "$2a$10$yIxfm93o3vzJmXcBnMYHSeMnPz1YXCYm/93XgefKWXZ3xZOfALJz2"
# ====================================================

CLEANUP_AFTER = 3600
CLEANUP_INTERVAL = 60
RATE_LIMIT = 25
RATE_WINDOW = 1.0

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)


# ---------- Manual Rate Limiter ----------
class ManualRateLimiter:
    def __init__(self, max_calls=RATE_LIMIT, period=RATE_WINDOW):
        self.max_calls = max_calls
        self.period = period
        self.calls = []
        self.lock = asyncio.Lock()

    async def acquire(self):
        async with self.lock:
            now = time.time()
            self.calls = [t for t in self.calls if now - t < self.period]
            if len(self.calls) >= self.max_calls:
                wait = self.period - (now - self.calls[0]) + 0.01
                if wait > 0:
                    await asyncio.sleep(wait)
                now = time.time()
                self.calls = [t for t in self.calls if now - t < self.period]
            self.calls.append(time.time())


rate_limiter = ManualRateLimiter()


# ---------- CLOUD STORAGE ----------
def cloud_get_all():
    url = f"https://api.jsonbin.io/v3/b/{JSONBIN_BIN_ID}/latest"
    headers = {"X-Master-Key": JSONBIN_MASTER_KEY}
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code == 200:
            data = resp.json()
            record = data.get("record", {})
            if not isinstance(record, dict):
                return {}
            return record
        logger.error(f"Cloud fetch fail: {resp.status_code} {resp.text}")
        return {}
    except Exception as e:
        logger.error(f"Cloud fetch error: {e}")
        return {}


def cloud_save_all(data: dict):
    url = f"https://api.jsonbin.io/v3/b/{JSONBIN_BIN_ID}"
    headers = {"Content-Type": "application/json", "X-Master-Key": JSONBIN_MASTER_KEY}
    try:
        resp = requests.put(url, json=data, headers=headers, timeout=15)
        if resp.status_code == 200:
            logger.info("☁️ Cloud save OK")
        else:
            logger.error(f"Cloud save fail: {resp.status_code} {resp.text}")
    except Exception as e:
        logger.error(f"Cloud save error: {e}")


# ---------- Data Load ----------
cloud_data = cloud_get_all()

known_channels = {}
for k, v in cloud_data.get("channels", {}).items():
    try:
        known_channels[int(k)] = v
    except Exception:
        pass

OWNER_ID = cloud_data.get("owner_id")
pending_requests = cloud_data.get("requests", [])
tracked_messages = cloud_data.get("tracked", [])
sent_map = cloud_data.get("sent_map", {})
sent_info = cloud_data.get("sent_info", {})

sent_order = []
for key in sent_map.keys():
    try:
        sent_order.append(int(key))
    except Exception:
        pass
sent_order.sort()

MAX_SENT_HISTORY = 10
SENDING_LOCK = False
APPROVE_LOCK = False


# ---------- SAVE ----------
def save_all_to_cloud():
    data = {
        "channels": {str(k): v for k, v in known_channels.items()},
        "owner_id": OWNER_ID,
        "requests": pending_requests,
        "tracked": tracked_messages,
        "sent_map": sent_map,
        "sent_info": sent_info,
    }
    cloud_save_all(data)


def save_channels():
    save_all_to_cloud()


def save_owner(oid):
    global OWNER_ID
    OWNER_ID = oid
    save_all_to_cloud()


def save_requests():
    save_all_to_cloud()


def save_tracked():
    save_all_to_cloud()


def save_sent_map():
    save_all_to_cloud()


def save_sent_info():
    save_all_to_cloud()


def track(chat_id, msg_id):
    for item in tracked_messages:
        if item[0] == chat_id and item[1] == msg_id:
            return
    tracked_messages.append([chat_id, msg_id, time.time()])
    save_tracked()


def remember_sent(dm_msg_id, channel_id, channel_msg_id):
    key = str(dm_msg_id)
    if key not in sent_map:
        sent_map[key] = []
        sent_order.append(dm_msg_id)
        while len(sent_order) > MAX_SENT_HISTORY:
            old = sent_order.pop(0)
            sent_map.pop(str(old), None)
            sent_info.pop(str(old), None)
    sent_map[key].append([channel_id, channel_msg_id])
    save_sent_map()


def forget_sent(dm_msg_id):
    key = str(dm_msg_id)
    sent_map.pop(key, None)
    sent_info.pop(key, None)
    save_sent_map()
    save_sent_info()
    if dm_msg_id in sent_order:
        sent_order.remove(dm_msg_id)


# ---------- Keyboard ----------
def build_channel_requests_keyboard():
    counts = Counter(cid for cid, _ in pending_requests)
    buttons = []
    for cid, cnt in counts.most_common():
        title = known_channels.get(cid, str(cid))
        short = title if len(title) <= 30 else title[:28] + "…"
        label = f"📢 {short} — {cnt} request"
        buttons.append([InlineKeyboardButton(label, callback_data=f"approve_ch_{cid}")])
    if counts:
        buttons.append([InlineKeyboardButton(
            f"✅ Accept All (Total {len(pending_requests)})",
            callback_data="accept_all",
        )])
    return InlineKeyboardMarkup(buttons) if buttons else None


def make_accept_keyboard():
    if not pending_requests:
        return None
    return build_channel_requests_keyboard()


# ---------- Sync ----------
async def sync_pending_requests(context: ContextTypes.DEFAULT_TYPE):
    global pending_requests
    if not pending_requests:
        return 0, 0

    actual_pending = set()
    channel_ids = set(cid for cid, _ in pending_requests)
    fetch_failed_channels = set()

    for cid in channel_ids:
        try:
            await rate_limiter.acquire()
            async for req in context.bot.get_chat_join_requests(chat_id=cid, limit=100):
                actual_pending.add((req.chat.id, req.user.id))
        except Exception as e:
            logger.warning(f"⚠️ {cid} fetch fail: {e}")
            fetch_failed_channels.add(cid)

    still_real = []
    stale_count = 0
    for item in pending_requests:
        cid, uid = item
        if cid in fetch_failed_channels:
            still_real.append(item)
        elif (cid, uid) in actual_pending:
            still_real.append(item)
        else:
            stale_count += 1
            logger.info(f"🧹 Stale: chat={cid} user={uid}")

    pending_requests = still_real
    save_requests()
    return stale_count, len(pending_requests)


# ---------- Tracker ----------
async def track_incoming(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_message:
        return
    if update.effective_chat.type != "private":
        return
    if OWNER_ID and update.effective_user.id != OWNER_ID:
        return
    track(update.effective_message.chat_id, update.effective_message.message_id)


# ---------- Cleanup ----------
async def cleanup_loop(app: Application):
    await asyncio.sleep(30)
    while True:
        try:
            await cleanup_once(app)
        except Exception as e:
            logger.error(f"cleanup error: {e}")
        await asyncio.sleep(CLEANUP_INTERVAL)


async def cleanup_once(app: Application):
    global tracked_messages
    if not OWNER_ID:
        return

    now = time.time()
    still_valid = []
    deleted_count = 0

    for item in tracked_messages:
        chat_id, msg_id, ts = item
        if now - ts >= CLEANUP_AFTER:
            try:
                await rate_limiter.acquire()
                await app.bot.delete_message(chat_id=chat_id, message_id=msg_id)
                deleted_count += 1
            except Exception:
                pass
        else:
            still_valid.append(item)

    if deleted_count > 0:
        tracked_messages = still_valid
        save_tracked()
        logger.info(f"🧹 Cleanup: {deleted_count} deleted")


# ---------- Commands ----------
async def on_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global OWNER_ID
    user = update.effective_user
    if update.effective_chat.type != "private":
        return

    if OWNER_ID is None:
        OWNER_ID = user.id
        save_owner(OWNER_ID)
        sent = await update.message.reply_text(
            f"✅ Now an owner! ID: `{user.id}`\n\n"
            f"📌 Commands:\n"
            f"/channels — Joined channels\n"
            f"/requests — Join requests\n"
            f"/myid — Your ID\n"
            f"/manage — View/Delete sent messages\n"
            f"/help — Help",
            parse_mode="Markdown",
        )
        track(sent.chat_id, sent.message_id)
    elif OWNER_ID == user.id:
        sent = await update.message.reply_text(
    f"🤖 Bot is active.\n\n"
    f"Send any content → It will be posted to all channels.\n\n"
    f"📌 Commands:\n"
    f"/channels — Joined channels\n"
    f"/requests — Join requests (channel-wise)\n"
    f"/myid — Your ID\n"
    f"/manage — View/Delete sent messages\n"
    f"/help — Help\n\n"
    f"✏️ If you edit a message, it will edit on channels too.\n"
    f"🧹 (Chat cleans up automatically after 1 hour)"
)
        track(sent.chat_id, sent.message_id)
    else:
        sent = await update.message.reply_text(
            f"⛔ You are not the owner.\nYour ID: `{user.id}`",
            parse_mode="Markdown",
        )
        track(sent.chat_id, sent.message_id)


async def on_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sent = await update.message.reply_text(
        "📖 How to use:\n\n"
        "1️⃣ Make the bot Admin in every channel (Post Messages ON)\n"
        "2️⃣ Send any content to the bot in DM → It posts to all channels\n"
        "3️⃣ /requests → See requests per channel\n"
        "4️⃣ Click the channel button → Accept only that channel's requests\n"
        "5️⃣ /manage → View last 10 sent messages, delete button next to each\n\n"
        "✏️ Edit any sent message → It edits on all channels\n"
        "🧹 Messages older than 1 hour are auto-deleted"
    )
    track(sent.chat_id, sent.message_id)


async def on_myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sent = await update.message.reply_text(f"Your ID: `{update.effective_user.id}`", parse_mode="Markdown")
    track(sent.chat_id, sent.message_id)


async def on_channels(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    if not known_channels:
        sent = await update.message.reply_text("No channels joined yet.")
    else:
        lines = [f"📋 Joined Channels ({len(known_channels)}):"]
        for cid, title in known_channels.items():
            lines.append(f"• {title} `{cid}`")
        sent = await update.message.reply_text("\n".join(lines), parse_mode="Markdown")
    track(sent.chat_id, sent.message_id)


async def on_requests(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return

    if pending_requests:
        try:
            stale, real = await sync_pending_requests(context)
            if stale:
                logger.info(f"Sync: {stale} stale removed")
        except Exception as e:
            logger.error(f"sync error: {e}")

    if not pending_requests:
        sent = await update.message.reply_text("✅ No pending join requests.")
        track(sent.chat_id, sent.message_id)
        return

    counts = Counter(cid for cid, _ in pending_requests)
    total = len(pending_requests)
    lines = [f"📨 *Pending: {total}*", ""]
    for cid, cnt in counts.most_common():
        title = known_channels.get(cid, str(cid))
        lines.append(f"• *{title}* — {cnt}")
    lines.append("\n👇 Click a channel button → Accepts only that channel.")

    sent = await update.message.reply_text(
        "\n".join(lines),
        parse_mode="Markdown",
        reply_markup=build_channel_requests_keyboard(),
    )
    track(sent.chat_id, sent.message_id)


# ---------- Approve one channel ----------
async def on_approve_channel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global pending_requests, APPROVE_LOCK
    query = update.callback_query
    await query.answer()

    if query.from_user.id != OWNER_ID:
        await query.edit_message_text("⛔ Not the owner.")
        return
    if APPROVE_LOCK:
        await query.answer("⏳ Previous processing is running...", show_alert=True)
        return

    try:
        cid = int(query.data.split("_", 2)[2])
    except Exception:
        await query.edit_message_text("❌ Invalid request.")
        return

    title = known_channels.get(cid, str(cid))
    channel_items = [item for item in pending_requests if item[0] == cid]
    if not channel_items:
        await query.edit_message_text(f"✅ No pending requests for *{title}*.", parse_mode="Markdown")
        return

    APPROVE_LOCK = True
    try:
        try:
            await rate_limiter.acquire()
            actual = set()
            async for req in context.bot.get_chat_join_requests(chat_id=cid, limit=100):
                actual.add(req.user.id)
        except Exception:
            actual = None

        real_items = []
        stale_here = 0
        for item in channel_items:
            uid = item[1]
            if actual is None or uid in actual:
                real_items.append(item)
            else:
                stale_here += 1

        if stale_here:
            for item in channel_items:
                if item not in real_items and item in pending_requests:
                    pending_requests.remove(item)
            save_requests()

        if not real_items:
            await query.edit_message_text(
                f"🧹 Removed {stale_here} old requests for *{title}*. No pending left.",
                parse_mode="Markdown",
                reply_markup=build_channel_requests_keyboard() if pending_requests else None,
            )
            return

        total = len(real_items)
        success = 0
        failed = 0
        already = 0

        await query.edit_message_text(f"⏳ *{title}*: Accepting {total} requests...", parse_mode="Markdown")

        for i, item in enumerate(list(real_items), 1):
            _, uid = item
            try:
                await rate_limiter.acquire()
                await context.bot.approve_chat_join_request(chat_id=cid, user_id=uid)
                success += 1
            except Exception as e:
                err = str(e)
                if "429" in err:
                    await asyncio.sleep(3)
                    try:
                        await rate_limiter.acquire()
                        await context.bot.approve_chat_join_request(chat_id=cid, user_id=uid)
                        success += 1
                    except Exception:
                        failed += 1
                elif "already" in err.lower() or "not found" in err.lower():
                    already += 1
                else:
                    failed += 1

            if item in pending_requests:
                pending_requests.remove(item)
                save_requests()

            if i % 20 == 0 or i == total:
                try:
                    await query.edit_message_text(
                        f"⏳ *{title}*: {i}/{total} | ✅{success} ❌{failed} ℹ️{already}",
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass

        kb = build_channel_requests_keyboard() if pending_requests else None
        final = f"✅ *{title}* done!\n✅{success} ❌{failed} ℹ️{already} 🧹{stale_here}"
        if pending_requests:
            final += f"\n📨 Remaining: {len(pending_requests)}"
        await query.edit_message_text(final, parse_mode="Markdown", reply_markup=kb)
    finally:
        APPROVE_LOCK = False


# ---------- Accept all ----------
async def on_accept_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global pending_requests, APPROVE_LOCK
    query = update.callback_query
    await query.answer()

    if query.from_user.id != OWNER_ID:
        await query.edit_message_text("⛔ Not the owner.")
        return
    if APPROVE_LOCK:
        await query.edit_message_text("⏳ Previous processing is running...")
        return
    if not pending_requests:
        await query.edit_message_text("✅ No pending requests.")
        return

    APPROVE_LOCK = True
    try:
        stale_count, _ = await sync_pending_requests(context)
        if not pending_requests:
            await query.edit_message_text(f"🧹 Removed {stale_count} stale requests. No pending left.")
            return

        total = len(pending_requests)
        success = 0
        failed = 0
        already = 0

        await query.edit_message_text(f"⏳ Accepting {total} requests (stale: {stale_count})...")

        for i, item in enumerate(list(pending_requests), 1):
            cid, uid = item
            try:
                await rate_limiter.acquire()
                await context.bot.approve_chat_join_request(chat_id=cid, user_id=uid)
                success += 1
            except Exception as e:
                err = str(e)
                if "429" in err:
                    await asyncio.sleep(3)
                    try:
                        await rate_limiter.acquire()
                        await context.bot.approve_chat_join_request(chat_id=cid, user_id=uid)
                        success += 1
                    except Exception:
                        failed += 1
                elif "already" in err.lower() or "not found" in err.lower():
                    already += 1
                else:
                    failed += 1

            if item in pending_requests:
                pending_requests.remove(item)
                save_requests()

            if i % 20 == 0 or i == total:
                try:
                    await query.edit_message_text(
                        f"⏳ {i}/{total} | ✅{success} ❌{failed} ℹ️{already}"
                    )
                except Exception:
                    pass

        await query.edit_message_text(
            f"✅ Done!\n📊 Total: {total}\n✅{success} ❌{failed} ℹ️{already}\n🧹 Stale: {stale_count}"
        )
    finally:
        APPROVE_LOCK = False


# ---------- Manage ----------
async def on_manage(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    if not sent_order:
        sent = await update.message.reply_text("📭 No messages sent yet.")
        track(sent.chat_id, sent.message_id)
        return

    lines = [f"📋 Last {len(sent_order)} sent messages:"]
    buttons = []
    for idx, dm_msg_id in enumerate(reversed(sent_order), 1):
        copies = sent_map.get(str(dm_msg_id), [])
        if not copies:
            continue
        info = sent_info.get(str(dm_msg_id), {})
        preview = info.get("preview", "")[:50]
        lines.append(f"{idx}. {preview} ({len(copies)} ch)")
        buttons.append([InlineKeyboardButton(f"🗑️ Delete #{idx}", callback_data=f"del_{dm_msg_id}")])
    buttons.append([InlineKeyboardButton("❌ Close", callback_data="manage_close")])

    sent = await update.message.reply_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(buttons),
    )
    track(sent.chat_id, sent.message_id)


async def on_delete_one(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.from_user.id != OWNER_ID:
        return
    try:
        dm_msg_id = int(query.data.split("_", 1)[1])
    except Exception:
        return

    copies = sent_map.get(str(dm_msg_id), [])
    if not copies:
        await query.edit_message_text("❌ Already deleted.")
        return

    ok = 0
    for cid, ch_msg_id in copies:
        try:
            await rate_limiter.acquire()
            await context.bot.delete_message(chat_id=cid, message_id=ch_msg_id)
            ok += 1
        except Exception:
            pass
    forget_sent(dm_msg_id)
    await query.edit_message_text(f"🗑️ {ok}/{len(copies)} deleted.")


async def on_manage_close(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.from_user.id != OWNER_ID:
        return
    try:
        await query.message.delete()
    except Exception:
        pass


# ---------- Edit sync ----------
async def on_owner_edit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private" or update.effective_user.id != OWNER_ID:
        return
    edited = update.edited_message
    if not edited:
        return
    key = str(edited.message_id)
    copies = sent_map.get(key)
    if not copies:
        return

    if edited.text is not None:
        for cid, ch_msg_id in copies:
            try:
                await rate_limiter.acquire()
                await context.bot.edit_message_text(
                    chat_id=cid, message_id=ch_msg_id,
                    text=edited.text, entities=edited.entities,
                )
            except Exception:
                pass
    elif edited.caption is not None:
        for cid, ch_msg_id in copies:
            try:
                await rate_limiter.acquire()
                await context.bot.edit_message_caption(
                    chat_id=cid, message_id=ch_msg_id,
                    caption=edited.caption, caption_entities=edited.caption_entities,
                )
            except Exception:
                pass

    info = sent_info.get(key)
    if info:
        if edited.text:
            info["preview"] = edited.text[:80]
        elif edited.caption:
            info["preview"] = edited.caption[:80]
        save_sent_info()


# ---------- Channel admin ----------
async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cmu = update.my_chat_member
    if not cmu:
        return
    chat = cmu.chat
    if chat.type != "channel":
        return
    status = cmu.new_chat_member.status
    if status in ("administrator", "creator"):
        known_channels[chat.id] = chat.title or str(chat.id)
        save_channels()
        if OWNER_ID:
            try:
                await rate_limiter.acquire()
                sent = await context.bot.send_message(OWNER_ID, f"✅ Channel added: {chat.title}")
                track(sent.chat_id, sent.message_id)
            except Exception:
                pass
    elif status in ("left", "kicked"):
        if chat.id in known_channels:
            known_channels.pop(chat.id, None)
            save_channels()


async def on_channel_post_register(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.channel_post
    if msg and msg.chat_id not in known_channels:
        known_channels[msg.chat_id] = msg.chat.title or str(msg.chat_id)
        save_channels()


# ---------- Join Request ----------
async def on_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    req = update.chat_join_request
    if not req:
        return
    cid = req.chat.id
    uid = req.from_user.id
    entry = [cid, uid]
    if cid not in known_channels:
        known_channels[cid] = req.chat.title or str(cid)
        save_channels()
    if entry not in pending_requests:
        pending_requests.append(entry)
        save_requests()


# ---------- Content → all channels ----------
async def on_owner_content(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global SENDING_LOCK
    msg = update.message
    if not msg or update.effective_chat.type != "private" or update.effective_user.id != OWNER_ID:
        return
    if SENDING_LOCK:
        sent = await msg.reply_text("⏳ Previous posting is running...")
        track(sent.chat_id, sent.message_id)
        return
    if not known_channels:
        sent = await msg.reply_text("⛔ No channels connected!")
        track(sent.chat_id, sent.message_id)
        return

    info = {"type": "text", "preview": ""}
    if msg.text:
        info["preview"] = msg.text[:80]
    elif msg.caption:
        info["preview"] = msg.caption[:80]
    if msg.video:
        info["type"] = "video"
    elif msg.photo:
        info["type"] = "photo"
    elif msg.document:
        info["type"] = "document"
    sent_info[str(msg.message_id)] = info
    save_sent_info()

    SENDING_LOCK = True
    try:
        channels_list = list(known_channels.items())
        random.shuffle(channels_list)
        total = len(channels_list)
        success = 0
        failed = []

        status_msg = await msg.reply_text(f"📤 Sending... 0/{total}")
        track(status_msg.chat_id, status_msg.message_id)

        for i, (cid, title) in enumerate(channels_list, 1):
            try:
                await rate_limiter.acquire()
                new_msg = await context.bot.copy_message(
                    chat_id=cid, from_chat_id=msg.chat_id, message_id=msg.message_id,
                )
                success += 1
                remember_sent(msg.message_id, cid, new_msg.message_id)
            except Exception as e:
                failed.append(title)
                logger.error(f"❌ {title}: {e}")

            if i % 3 == 0 or i == total:
                try:
                    await status_msg.edit_text(f"📤 {i}/{total} | ✅{success} ❌{len(failed)}")
                except Exception:
                    pass

        final = f"✅ Done! {success}/{total}"
        if failed:
            final += "\n❌ " + ", ".join(failed[:5])
        await status_msg.edit_text(final)
    finally:
        SENDING_LOCK = False


# ---------- Startup ----------
async def post_init(app: Application):
    asyncio.create_task(cleanup_loop(app))
    logger.info("🧹 Cleanup loop started")


# ---------- Main ----------
def main():
    if "YOUR_BOT_TOKEN" in BOT_TOKEN or not BOT_TOKEN.strip():
        logger.error("❌ Enter BOT_TOKEN!")
        return

    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(MessageHandler(filters.ChatType.PRIVATE, track_incoming), group=1)
    app.add_handler(CommandHandler("start", on_start))
    app.add_handler(CommandHandler("help", on_help))
    app.add_handler(CommandHandler("myid", on_myid))
    app.add_handler(CommandHandler("channels", on_channels))
    app.add_handler(CommandHandler("requests", on_requests))
    app.add_handler(CommandHandler("manage", on_manage))

    app.add_handler(CallbackQueryHandler(on_accept_all, pattern="^accept_all$"))
    app.add_handler(CallbackQueryHandler(on_approve_channel, pattern="^approve_ch_"))
    app.add_handler(CallbackQueryHandler(on_delete_one, pattern="^del_"))
    app.add_handler(CallbackQueryHandler(on_manage_close, pattern="^manage_close$"))

    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, on_channel_post_register))
    app.add_handler(ChatJoinRequestHandler(on_join_request))

    app.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & filters.UpdateType.EDITED_MESSAGE, on_owner_edit,
    ))
    app.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & ~filters.COMMAND, on_owner_content,
    ))

    logger.info("🚀 Bot is starting...")
    app.run_polling(
        allowed_updates=["message", "edited_message", "channel_post", "my_chat_member", "chat_join_request", "callback_query"],
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()