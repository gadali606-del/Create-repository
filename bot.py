import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
FREEMODEL_API_KEY = os.getenv("FREEMODEL_API_KEY", "")
FREEMODEL_MODEL = os.getenv("FREEMODEL_MODEL", "")
FREEMODEL_API_URL = os.getenv(
    "FREEMODEL_API_URL", "https://freemodel.in/v1/chat/completions"
)
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "")
ADMIN_IDS = {
    item.strip()
    for item in os.getenv("ADMIN_IDS", "").split(",")
    if item.strip()
}
DB_PATH = Path(os.getenv("BOT_DB_PATH", "data/bot.sqlite3"))
TELEGRAM_API = "https://api.telegram.org"
TELEGRAM_TEXT_LIMIT = 4000
MAX_PROMPT_LENGTH = 6000
POLL_TIMEOUT = 30


class BotError(Exception):
    pass


def json_request(url, payload=None, headers=None, timeout=45):
    request_headers = {"Content-Type": "application/json", **(headers or {})}
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        url, data=data, headers=request_headers, method="POST" if data else "GET"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        raise BotError(f"Remote service returned HTTP {error.code}") from None
    except (urllib.error.URLError, TimeoutError) as error:
        raise BotError("Could not reach a remote service") from error
    except json.JSONDecodeError as error:
        raise BotError("Remote service returned invalid JSON") from error


def telegram(method, payload=None, timeout=45):
    url = f"{TELEGRAM_API}/bot{TELEGRAM_TOKEN}/{method}"
    if method == "getUpdates":
        query = urllib.parse.urlencode(payload or {})
        url = f"{url}?{query}"
        result = json_request(url, timeout=timeout)
    else:
        result = json_request(url, payload or {}, timeout=timeout)
    if not result.get("ok"):
        raise BotError(f"Telegram API call failed: {method}")
    return result["result"]


def connect_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id TEXT PRIMARY KEY,
            username TEXT,
            referred_by TEXT,
            joined_at INTEGER NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS required_channels (
            channel TEXT PRIMARY KEY
        )
        """
    )
    for channel in os.getenv("REQUIRED_CHANNELS", "").split(","):
        channel = channel.strip()
        if channel:
            connection.execute(
                "INSERT OR IGNORE INTO required_channels(channel) VALUES (?)",
                (channel,),
            )
    connection.commit()
    return connection


def record_user(connection, user, start_parameter=""):
    user_id = str(user["id"])
    existing = connection.execute(
        "SELECT user_id FROM users WHERE user_id = ?", (user_id,)
    ).fetchone()
    if existing:
        connection.execute(
            "UPDATE users SET username = ? WHERE user_id = ?",
            (user.get("username"), user_id),
        )
        connection.commit()
        return False

    referrer_id = None
    if start_parameter.startswith("ref_"):
        candidate = start_parameter[4:]
        if candidate.isdigit() and candidate != user_id:
            referrer = connection.execute(
                "SELECT user_id FROM users WHERE user_id = ?", (candidate,)
            ).fetchone()
            if referrer:
                referrer_id = candidate
    connection.execute(
        "INSERT INTO users(user_id, username, referred_by, joined_at) "
        "VALUES (?, ?, ?, ?)",
        (user_id, user.get("username"), referrer_id, int(time.time())),
    )
    connection.commit()
    return True


def get_channels(connection):
    return [
        row["channel"]
        for row in connection.execute(
            "SELECT channel FROM required_channels ORDER BY channel"
        )
    ]


def is_subscribed(user_id, channels):
    for channel in channels:
        try:
            member = telegram(
                "getChatMember",
                {"chat_id": channel, "user_id": int(user_id)},
            )
        except (BotError, ValueError):
            return False
        status = member.get("status")
        if status in ("left", "kicked"):
            return False
        if status == "restricted" and not member.get("is_member", False):
            return False
    return True


def subscription_keyboard(channels):
    rows = []
    for channel in channels:
        if channel.startswith("@"):
            username = channel[1:]
            rows.append(
                [{"text": f"الاشتراك في {channel}", "url": f"https://t.me/{username}"}]
            )
    rows.append([{"text": "تحققت من الاشتراك", "callback_data": "check_subscription"}])
    return {"inline_keyboard": rows}


def send_message(chat_id, text, reply_markup=None):
    text = str(text).strip() or "لا يوجد رد نصي."
    for index in range(0, len(text), TELEGRAM_TEXT_LIMIT):
        payload = {"chat_id": chat_id, "text": text[index : index + TELEGRAM_TEXT_LIMIT]}
        if reply_markup and index == 0:
            payload["reply_markup"] = reply_markup
        telegram("sendMessage", payload)


def main_keyboard():
    return {
        "inline_keyboard": [
            [
                {"text": "قارن Claude وFreeModel", "callback_data": "compare"},
                {"text": "رابط الإحالة", "callback_data": "referral"},
            ],
            [
                {"text": "الصور والفيديو", "callback_data": "media"},
                {"text": "المساعدة", "callback_data": "help"},
            ],
        ]
    }


def answer_callback(callback_id, text=""):
    telegram("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})


def chat_completion(prompt):
    if not FREEMODEL_API_KEY or not FREEMODEL_MODEL:
        raise BotError("FreeModel API key/model is not configured")
    result = json_request(
        FREEMODEL_API_URL,
        {
            "model": FREEMODEL_MODEL,
            "messages": [{"role": "user", "content": prompt}],
        },
        {"Authorization": f"Bearer {FREEMODEL_API_KEY}"},
    )
    try:
        content = result["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise BotError("FreeModel returned an unexpected response") from None
    if isinstance(content, list):
        content = "\n".join(
            item.get("text", "") for item in content if isinstance(item, dict)
        )
    if not isinstance(content, str) or not content.strip():
        raise BotError("FreeModel returned no text")
    return content.strip()


def ask_claude(prompt):
    if not ANTHROPIC_API_KEY or not ANTHROPIC_MODEL:
        raise BotError("Claude API key/model is not configured")
    result = json_request(
        "https://api.anthropic.com/v1/messages",
        {
            "model": ANTHROPIC_MODEL,
            "max_tokens": 1500,
            "messages": [{"role": "user", "content": prompt}],
        },
        {
            "x-api-key": ANTHROPIC_API_KEY,
            "anthropic-version": "2023-06-01",
        },
    )
    try:
        content = "\n".join(
            block["text"] for block in result["content"] if block.get("type") == "text"
        )
    except (KeyError, TypeError):
        raise BotError("Claude returned an unexpected response") from None
    if not content.strip():
        raise BotError("Claude returned no text")
    return content.strip()


def compare_answers(prompt):
    with ThreadPoolExecutor(max_workers=2) as executor:
        free_future = executor.submit(chat_completion, prompt)
        claude_future = executor.submit(ask_claude, prompt)
        responses = []
        for title, future in (("FreeModel", free_future), ("Claude", claude_future)):
            try:
                text = future.result()
            except BotError as error:
                text = f"تعذّر الحصول على الرد: {error}"
            responses.append(f"【{title}】\n{text}")
    return "\n\n".join(responses)


def referral_message(connection, user_id, bot_username):
    referrals = connection.execute(
        "SELECT COUNT(*) AS total FROM users WHERE referred_by = ?", (user_id,)
    ).fetchone()["total"]
    link = f"https://t.me/{bot_username}?start=ref_{user_id}"
    return f"رابط إحالتك:\n{link}\n\nعدد المسجلين عبر رابطك: {referrals}"


def admin_command(connection, user_id, text):
    if user_id not in ADMIN_IDS:
        return "هذا الأمر للمشرف فقط."
    parts = text.split(maxsplit=1)
    command = parts[0].lower()
    value = parts[1].strip() if len(parts) == 2 else ""
    if command == "/addchannel":
        if not value or not (value.startswith("@") or value.lstrip("-").isdigit()):
            return "استخدم: /addchannel @channel أو /addchannel -100..."
        connection.execute(
            "INSERT OR IGNORE INTO required_channels(channel) VALUES (?)", (value,)
        )
        connection.commit()
        return f"تمت إضافة القناة: {value}"
    if command == "/removechannel":
        if not value:
            return "استخدم: /removechannel @channel"
        connection.execute(
            "DELETE FROM required_channels WHERE channel = ?", (value,)
        )
        connection.commit()
        return f"تمت إزالة القناة إن كانت موجودة: {value}"
    return "أمر مشرف غير معروف."


def help_text():
    return (
        "الأوامر:\n"
        "/start - بدء الاستخدام\n"
        "/compare سؤالك - مقارنة إجابة Claude وFreeModel\n"
        "/referral - رابط الإحالة وعدد الإحالات\n"
        "/media - معلومات ميزات الصور والفيديو\n\n"
        "إدارة القنوات للمشرف:\n"
        "/addchannel @channel\n"
        "/removechannel @channel"
    )


def process_prompt(chat_id, prompt):
    if not prompt.strip():
        send_message(chat_id, "أرسل سؤالك بعد الأمر /compare.")
    elif len(prompt) > MAX_PROMPT_LENGTH:
        send_message(chat_id, f"السؤال طويل جدًا؛ الحد {MAX_PROMPT_LENGTH} حرف.")
    else:
        telegram("sendChatAction", {"chat_id": chat_id, "action": "typing"})
        send_message(chat_id, compare_answers(prompt))


def handle_callback(connection, callback, bot_username):
    callback_id = callback["id"]
    user_id = str(callback.get("from", {}).get("id", ""))
    message = callback.get("message", {})
    chat_id = message.get("chat", {}).get("id")
    data = callback.get("data", "")

    channels = get_channels(connection)
    if channels and not is_subscribed(user_id, channels):
        answer_callback(callback_id, "اشترك في القنوات أولًا.")
        if chat_id:
            send_message(
                chat_id,
                "يلزم الاشتراك في القنوات التالية لاستخدام البوت:",
                subscription_keyboard(channels),
            )
        return

    answer_callback(callback_id)
    if data == "check_subscription":
        send_message(chat_id, "تم التحقق من الاشتراك.", main_keyboard())
    elif data == "compare":
        send_message(chat_id, "أرسل سؤالك بهذا الشكل:\n/compare اكتب سؤالك هنا")
    elif data == "referral":
        send_message(
            chat_id,
            referral_message(connection, user_id, bot_username),
        )
    elif data == "media":
        send_message(
            chat_id,
            "قائمة الصور والفيديو جاهزة كواجهة أولية، لكن التوليد أو التعديل يحتاج "
            "مزود وسائط ومفتاح API منفصلًا. لم يتم تفعيل المعالجة بعد.",
        )
    elif data == "help":
        send_message(chat_id, help_text(), main_keyboard())


def handle_message(connection, message, bot_username):
    user = message.get("from", {})
    user_id = str(user.get("id", ""))
    chat = message.get("chat", {})
    chat_id = chat.get("id")
    text = message.get("text", "").strip()
    if chat.get("type") != "private" or not text:
        return

    start_parameter = ""
    if text.startswith("/start"):
        parts = text.split(maxsplit=1)
        if len(parts) == 2:
            start_parameter = parts[1]
    record_user(connection, user, start_parameter)

    if text.startswith("/start"):
        channels = get_channels(connection)
        if channels and not is_subscribed(user_id, channels):
            send_message(
                chat_id,
                "مرحبًا! اشترك في القنوات التالية ثم اضغط على زر التحقق:",
                subscription_keyboard(channels),
            )
        else:
            send_message(chat_id, "أهلًا بك! اختر خدمة من القائمة:", main_keyboard())
        return

    channels = get_channels(connection)
    if channels and not is_subscribed(user_id, channels):
        send_message(
            chat_id,
            "لاستخدام البوت، اشترك في القنوات المطلوبة أولًا:",
            subscription_keyboard(channels),
        )
        return

    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower()
    argument = text[len(text.split(maxsplit=1)[0]) :].strip()
    if command in ("/help",):
        send_message(chat_id, help_text(), main_keyboard())
    elif command == "/compare":
        process_prompt(chat_id, argument)
    elif command == "/referral":
        send_message(
            chat_id,
            referral_message(connection, user_id, bot_username),
        )
    elif command == "/media":
        send_message(
            chat_id,
            "ميزات الصور والفيديو غير مفعّلة بعد؛ يلزم اختيار مزود وسائط وتهيئة API.",
        )
    elif command in ("/addchannel", "/removechannel"):
        send_message(chat_id, admin_command(connection, user_id, text))
    else:
        process_prompt(chat_id, text)


def run():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN in your hosting Secrets.")
    connection = connect_db()
    me = telegram("getMe")
    bot_username = me.get("username")
    if not bot_username:
        raise RuntimeError("Telegram did not return this bot's username.")
    print(f"Bot @{bot_username} is running.", flush=True)

    offset = None
    while True:
        payload = {"timeout": POLL_TIMEOUT, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        try:
            updates = telegram("getUpdates", payload, timeout=POLL_TIMEOUT + 10)
            for update in updates:
                offset = update["update_id"] + 1
                if "callback_query" in update:
                    handle_callback(connection, update["callback_query"], bot_username)
                elif "message" in update:
                    handle_message(connection, update["message"], bot_username)
        except (BotError, urllib.error.URLError, TimeoutError, sqlite3.Error) as error:
            print(f"Polling or update handling failed: {error}", file=sys.stderr, flush=True)
            time.sleep(3)


if __name__ == "__main__":
    run()
