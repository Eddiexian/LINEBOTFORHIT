from fastapi import FastAPI, Request, HTTPException
from linebot import LineBotApi, WebhookHandler
from linebot.exceptions import InvalidSignatureError
from linebot.models import MessageEvent, TextMessage, TextSendMessage, FlexSendMessage
from supabase import create_client, Client
from pywebpush import WebPushException, webpush
from py_vapid import Vapid
import hashlib
import hmac
import json
import os
import random
import re
import requests
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlparse
import pytz
import math
from opencc import OpenCC

app = FastAPI(redirect_slashes=False)

# 載入環境變數
LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET")
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
VAPID_PUBLIC_KEY = os.getenv("VAPID_PUBLIC_KEY")
VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY")
VAPID_SUBJECT = os.getenv("VAPID_SUBJECT")
PUSH_CRON_SECRET = os.getenv("PUSH_CRON_SECRET")
PUBLIC_APP_URL = os.getenv("PUBLIC_APP_URL", "https://linebotforhit.vercel.app").rstrip("/")

line_bot_api = LineBotApi(LINE_CHANNEL_ACCESS_TOKEN)
handler = WebhookHandler(LINE_CHANNEL_SECRET)
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

WEEK_DAYS = ["一", "二", "三", "四", "五", "六", "日"]
BOSSES_PER_CARD = 20
TZ_TAIWAN = pytz.timezone("Asia/Taipei")
cc = OpenCC("s2twp")
ZODIAC_MAP = {
    "aries": "牡羊座",
    "taurus": "金牛座",
    "gemini": "雙子座",
    "cancer": "巨蟹座",
    "leo": "獅子座",
    "virgo": "處女座",
    "libra": "天秤座",
    "scorpio": "天蠍座",
    "sagittarius": "射手座",
    "capricorn": "摩羯座",
    "aquarius": "水瓶座",
    "pisces": "雙魚座",
}


def get_horoscope_message(sign="aquarius", time_range="today"):
    sign_input = sign.strip()
    sign_key = sign_input.lower()
    if sign_key not in ZODIAC_MAP:
        sign_key = next(
            (english for english, chinese in ZODIAC_MAP.items() if sign_input == chinese),
            None,
        )
    if sign_key is None:
        return "星座名稱無效，請輸入十二星座的中文或英文名稱。"

    try:
        response = requests.get(
            "https://v2.xxapi.cn/api/horoscope",
            params={"type": sign_key, "time": time_range},
            timeout=10,
        )
        response.raise_for_status()
        res_json = response.json()

        if not isinstance(res_json, dict):
            return "取得運勢失敗：API 回傳格式錯誤。"
        if res_json.get("code") != 200:
            return f"取得運勢失敗：{res_json.get('msg', '未知錯誤')}"

        data = res_json.get("data") or {}
        if not isinstance(data, dict):
            return "取得運勢失敗：API 回傳格式錯誤。"

        fortunetext = data.get("fortunetext") or {}
        if not isinstance(fortunetext, dict):
            fortunetext = {}

        short_comment = cc.convert(str(data.get("shortcomment") or ""))
        lucky_color = cc.convert(str(data.get("luckycolor") or "無"))
        lucky_number = str(data.get("luckynumber") or "無")
        all_text = str(fortunetext.get("all") or "")
        all_text = re.sub(r"星[A-Za-z]座[A-Za-z]屋\s*$", "", all_text, flags=re.IGNORECASE).strip()
        all_text = cc.convert(all_text)

        return (
            f"💡 今日短評：{short_comment}\n"
            f"🎨 幸運色：{lucky_color}\n"
            f"🔢 幸運數字：{lucky_number}\n"
            f"🌟 綜合運勢：{all_text}"
        )
    except (requests.exceptions.RequestException, ValueError) as error:
        return f"查詢星座運勢失敗：{error}"


def get_group_respawn_interval(chat_id, boss_name, default_interval):
    """取得群組專屬重生間隔；沒有設定時回退至全域預設值。"""
    response = (
        supabase.table("group_boss_settings")
        .select("respawn_interval")
        .eq("chat_id", chat_id)
        .eq("boss_name", boss_name)
        .limit(1)
        .execute()
    )

    if response.data:
        return int(response.data[0]["respawn_interval"])

    return int(default_interval)


def find_boss_config(configs, boss_name):
    """依正式名稱或別名尋找 BOSS 設定。boss_name 預期為大寫字串。"""
    for cfg in configs:
        official = cfg.get("boss_name")
        if official and official.upper() == boss_name:
            return cfg

        aliases = cfg.get("aliases") or cfg.get("alias")
        if isinstance(aliases, str):
            alias_list = [a.strip().upper() for a in aliases.split(",") if a.strip()]
        elif isinstance(aliases, (list, tuple)):
            alias_list = [str(a).strip().upper() for a in aliases]
        else:
            alias_list = []

        if boss_name in alias_list:
            return cfg

    return None


def split_reply_text(text, max_length=4500, max_messages=5):
    """將長文字切成 LINE 可回覆的多則訊息。"""
    chunks = []
    current = ""

    for line in text.splitlines():
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > max_length and current:
            chunks.append(current)
            current = line
        else:
            current = candidate

    if current:
        chunks.append(current)

    if len(chunks) > max_messages:
        chunks = chunks[:max_messages]
        chunks[-1] = chunks[-1][:max_length - 30] + "\n…清單過長，僅顯示部分內容。"

    return [TextSendMessage(text=chunk) for chunk in chunks]


@app.get("/api")
def read_root():
    return {"status": "Database API is running"}


def validate_push_chat_id(chat_id):
    if not isinstance(chat_id, str) or not chat_id.strip() or len(chat_id) > 128:
        raise HTTPException(status_code=400, detail="Invalid chat_id")
    return chat_id.strip()


def validate_push_endpoint(endpoint):
    if not isinstance(endpoint, str) or len(endpoint) > 4096:
        raise HTTPException(status_code=400, detail="Invalid push endpoint")

    try:
        parsed = urlparse(endpoint)
        host = (parsed.hostname or "").lower()
        valid_port = parsed.port in (None, 443)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid push endpoint")

    allowed_suffixes = (
        ".fcm.googleapis.com",
        ".push.services.mozilla.com",
        ".push.apple.com",
        ".notify.windows.com",
    )

    if (
        parsed.scheme != "https"
        or not host
        or parsed.username
        or parsed.password
        or not valid_port
        or not (
            host == "fcm.googleapis.com"
            or host == "push.services.mozilla.com"
            or any(host.endswith(suffix) for suffix in allowed_suffixes)
        )
    ):
        raise HTTPException(status_code=400, detail="Unsupported push endpoint")

    return endpoint


def push_endpoint_hash(endpoint):
    return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()


async def parse_push_request(request):
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid request body")
    return payload


def require_push_configuration():
    if not VAPID_PUBLIC_KEY or not VAPID_PRIVATE_KEY or not VAPID_SUBJECT:
        raise HTTPException(status_code=503, detail="Web Push is not configured")


def get_vapid_private_key():
    private_key = VAPID_PRIVATE_KEY.strip()
    if private_key.startswith("-----BEGIN"):
        return Vapid.from_pem(private_key.encode("utf-8"))
    return private_key


@app.get("/api/push/config")
def push_config():
    require_push_configuration()
    return {"publicKey": VAPID_PUBLIC_KEY}


@app.get("/api/push/manifest")
def push_manifest(chat_id: str):
    chat_id = validate_push_chat_id(chat_id)
    tracker_path = f"/boss.html?chat_id={quote(chat_id, safe='')}"
    return {
        "id": tracker_path,
        "name": "BOSS 重生監控",
        "short_name": "BOSS 監控",
        "start_url": tracker_path,
        "scope": "/",
        "display": "standalone",
        "background_color": "#070b12",
        "theme_color": "#070b12",
        "icons": [
            {
                "src": "/icons/boss.svg",
                "sizes": "any",
                "type": "image/svg+xml",
                "purpose": "any maskable",
            }
        ],
    }


@app.post("/api/push/status")
async def push_subscription_status(request: Request):
    payload = await parse_push_request(request)
    chat_id = validate_push_chat_id(payload.get("chat_id"))
    endpoint = validate_push_endpoint(payload.get("endpoint"))
    endpoint_hash = push_endpoint_hash(endpoint)

    result = (
        supabase.table("boss_push_subscriptions")
        .select("endpoint_hash")
        .eq("chat_id", chat_id)
        .eq("endpoint_hash", endpoint_hash)
        .limit(1)
        .execute()
    )
    return {"subscribed": bool(result.data)}


@app.post("/api/push/subscribe")
async def push_subscribe(request: Request):
    payload = await parse_push_request(request)
    chat_id = validate_push_chat_id(payload.get("chat_id"))
    subscription = payload.get("subscription")
    if not isinstance(subscription, dict):
        raise HTTPException(status_code=400, detail="Invalid push subscription")

    endpoint = validate_push_endpoint(subscription.get("endpoint"))
    keys = subscription.get("keys")
    if (
        not isinstance(keys, dict)
        or not isinstance(keys.get("p256dh"), str)
        or not isinstance(keys.get("auth"), str)
    ):
        raise HTTPException(status_code=400, detail="Push subscription keys are missing")
    if len(json.dumps(subscription)) > 8192:
        raise HTTPException(status_code=413, detail="Push subscription is too large")

    supabase.table("boss_push_subscriptions").upsert(
        {
            "chat_id": chat_id,
            "endpoint_hash": push_endpoint_hash(endpoint),
            "endpoint": endpoint,
            "subscription": subscription,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
        on_conflict="chat_id,endpoint_hash",
    ).execute()
    return {"subscribed": True}


@app.post("/api/push/unsubscribe")
async def push_unsubscribe(request: Request):
    payload = await parse_push_request(request)
    chat_id = validate_push_chat_id(payload.get("chat_id"))
    endpoint = validate_push_endpoint(payload.get("endpoint"))

    supabase.table("boss_push_subscriptions").delete().eq(
        "chat_id", chat_id
    ).eq(
        "endpoint_hash", push_endpoint_hash(endpoint)
    ).execute()
    return {"subscribed": False}


@app.post("/api/push/dispatch")
async def dispatch_due_push_notifications(request: Request):
    if not PUSH_CRON_SECRET:
        raise HTTPException(status_code=503, detail="Push cron is not configured")
    authorization = request.headers.get("Authorization", "")
    if not hmac.compare_digest(authorization, f"Bearer {PUSH_CRON_SECRET}"):
        raise HTTPException(status_code=401, detail="Unauthorized")
    require_push_configuration()
    vapid_private_key = get_vapid_private_key()

    now = datetime.now(timezone.utc)
    spawn_window_end = (now + timedelta(minutes=2)).isoformat()
    records_result = (
        supabase.table("boss_records")
        .select("chat_id,boss_name,next_spawn_time")
        .gte("next_spawn_time", now.isoformat())
        .lte("next_spawn_time", spawn_window_end)
        .limit(500)
        .execute()
    )

    subscriptions_by_chat = {}
    sent_count = 0
    expired_count = 0
    failures = []

    for record in records_result.data or []:
        chat_id = record["chat_id"]
        if chat_id not in subscriptions_by_chat:
            subscription_result = (
                supabase.table("boss_push_subscriptions")
                .select("endpoint_hash,subscription")
                .eq("chat_id", chat_id)
                .execute()
            )
            subscriptions_by_chat[chat_id] = subscription_result.data or []

        for saved_subscription in subscriptions_by_chat[chat_id]:
            endpoint_hash = saved_subscription["endpoint_hash"]
            delivery_query = (
                supabase.table("boss_push_deliveries")
                .select("endpoint_hash")
                .eq("chat_id", chat_id)
                .eq("boss_name", record["boss_name"])
                .eq("next_spawn_time", record["next_spawn_time"])
                .eq("endpoint_hash", endpoint_hash)
                .limit(1)
                .execute()
            )
            if delivery_query.data:
                continue

            payload = {
                "title": "BOSS 重生提醒",
                "body": f"{record['boss_name']} 預計在 2 分鐘內重生，請準備挑戰。",
                "tag": f"boss-{endpoint_hash[:16]}-{push_endpoint_hash(record['boss_name'])[:8]}",
                "url": f"{PUBLIC_APP_URL}/boss.html?chat_id={quote(chat_id, safe='')}",
            }
            try:
                webpush(
                    subscription_info=saved_subscription["subscription"],
                    data=json.dumps(payload, ensure_ascii=False),
                    vapid_private_key=vapid_private_key,
                    vapid_claims={"sub": VAPID_SUBJECT},
                )
            except WebPushException as error:
                response = getattr(error, "response", None)
                status_code = getattr(response, "status_code", None)
                if status_code in (404, 410):
                    supabase.table("boss_push_subscriptions").delete().eq(
                        "chat_id", chat_id
                    ).eq(
                        "endpoint_hash", endpoint_hash
                    ).execute()
                    expired_count += 1
                else:
                    failures.append({
                        "boss_name": record["boss_name"],
                        "status": status_code,
                        "message": str(error)[:200],
                    })
                continue

            supabase.table("boss_push_deliveries").insert(
                {
                    "chat_id": chat_id,
                    "boss_name": record["boss_name"],
                    "next_spawn_time": record["next_spawn_time"],
                    "endpoint_hash": endpoint_hash,
                }
            ).execute()
            sent_count += 1

    return {
        "checked": len(records_result.data or []),
        "sent": sent_count,
        "expired_subscriptions": expired_count,
        "failures": failures,
    }


@app.post("/api")
async def callback(request: Request):
    signature = request.headers.get("X-Line-Signature")
    body = await request.body()
    try:
        handler.handle(body.decode("utf-8"), signature)
    except InvalidSignatureError:
        raise HTTPException(status_code=400, detail="Invalid signature")
    return "OK"


def build_boss_carousel(combined_list):
    """生成 LINE Flex Carousel"""
    if not combined_list:
        return FlexSendMessage(
            alt_text="📊 BOSS追蹤",
            contents={
                "type": "bubble",
                "body": {
                    "type": "box",
                    "layout": "vertical",
                    "contents": [
                        {"type": "text", "text": "📊 系統內目前沒有任何BOSS設定", "align": "center"}
                    ]
                }
            }
        )

    total_cards = math.ceil(len(combined_list) / BOSSES_PER_CARD)
    bubbles = []

    for card_idx in range(total_cards):
        start_idx = card_idx * BOSSES_PER_CARD
        end_idx = start_idx + BOSSES_PER_CARD
        card_bosses = combined_list[start_idx:end_idx]

        table_contents = []
        table_contents.append({
            "type": "box",
            "layout": "horizontal",
            "backgroundColor": "#1a1d20",
            "paddingAll": "6px",
            "spacing": "xs",
            "contents": [
                {"type": "text", "text": "狀態", "color": "#ffffff", "size": "xs", "weight": "bold", "flex": 1, "align": "center"},
                {"type": "text", "text": "BOSS", "color": "#ffffff", "size": "xs", "weight": "bold", "flex": 2, "align": "center"},
                {"type": "text", "text": "預計時間", "color": "#ffffff", "size": "xs", "weight": "bold", "flex": 3, "align": "center"}
            ]
        })

        for row_idx, item in enumerate(card_bosses):
            boss_name = item["boss_name"]
            next_time = item["next_time"]

            if item["status"] == "unknown":
                status_icon = "⚪"
                time_display = "尚未回報"
            else:
                now = datetime.now(TZ_TAIWAN)
                countdown = next_time - now
                minutes_left = int(countdown.total_seconds() / 60)
                date_str = next_time.strftime("%m/%d")
                time_str = next_time.strftime("%H:%M:%S")
                weekday_str = WEEK_DAYS[next_time.weekday()]
                status_icon = "🟢" if minutes_left > 0 else "🔴"
                time_display = f"{date_str}({weekday_str}) {time_str}"

            row_bg = "#f8f9fa" if row_idx % 2 == 0 else "#ffffff"
            table_contents.append({
                "type": "box",
                "layout": "horizontal",
                "backgroundColor": row_bg,
                "paddingAll": "4px",
                "spacing": "xs",
                "contents": [
                    {"type": "text", "text": status_icon, "size": "sm", "flex": 1, "align": "center"},
                    {"type": "text", "text": boss_name, "size": "xs", "weight": "bold", "color": "#212529", "flex": 2, "align": "center"},
                    {"type": "text", "text": time_display, "size": "xs", "color": "#495057", "flex": 3, "align": "center", "wrap": True}
                ]
            })

        bubbles.append({
            "type": "bubble",
            "size": "kilo",
            "body": {
                "type": "box",
                "layout": "vertical",
                "paddingAll": "0px",
                "spacing": "none",
                "contents": table_contents
            }
        })

    if len(bubbles) == 1:
        return FlexSendMessage(alt_text="📊 BOSS追蹤", contents=bubbles[0])

    return FlexSendMessage(
        alt_text="📊 BOSS追蹤（左右滑動查看）",
        contents={"type": "carousel", "contents": bubbles}
    )


@handler.add(MessageEvent, message=TextMessage)
def handle_message(event):
    try:
        source_type = event.source.type
        if source_type == "group":
            chat_id = event.source.group_id
        elif source_type == "room":
            chat_id = event.source.room_id
        else:
            chat_id = event.source.user_id

        user_id = event.source.user_id
        raw_msg = event.message.text.strip().upper()

        if "誰有空" in raw_msg or "有空嗎" in raw_msg:
            reply_text = random.choice(("BON有空", "趙則閎有空"))
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_text))
            return

        if raw_msg == "星座運勢" or raw_msg.startswith("星座運勢 "):
            command_parts = raw_msg.split()
            if len(command_parts) > 2:
                reply_text = "格式：星座運勢 [星座]，例如：星座運勢 水瓶座"
            else:
                sign = command_parts[1] if len(command_parts) == 2 else "aquarius"
                reply_text = get_horoscope_message(sign)
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_text))
            return

        # K 開頭的回報指令保留舊式解析；SET / CHECK 新指令直接依完整訊息判斷。
        user_msg = raw_msg
        if "K" in raw_msg:
            k_index = raw_msg.rfind("K")
            user_msg = raw_msg[k_index:].strip()

        # HELP / K HELP：顯示可用指令
        if raw_msg == "HELP" or user_msg in ("K HELP", "KHELP"):
            help_text = (
                "📖 BOSS追蹤指令\n"
                "• 群組ID：顯示目前LINE群組的ID（供網頁追蹤頁使用）\n"
                "• 星座運勢 [星座]：查詢今日星座運勢（預設水瓶座）\n"
                "• K 王怪名稱：回報剛擊殺\n"
                "• K 王怪名稱 HH:MM 或 HH:MM:SS：指定擊殺時間\n"
                "• K LIST：查看BOSS重生追蹤清單\n"
                "• CHECK BOSS RESPAWN：查看本群組每隻王的重生間隔\n"
                "• SET 王怪名稱 分鐘：設定單隻王的群組間隔\n"
                "• SET 王怪名稱 HALF：設定為該王全域間隔的一半\n"
                "• SET ALL 分鐘：全部王設定為相同間隔\n"
                "• SET ALL HALF：全部王依各自全域間隔減半\n"
                "• SET ALL DEFAULT：全部恢復使用全域間隔\n"
                "• K CLEAR：清除本群組的擊殺追蹤紀錄"
            )
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=help_text))
            return

        if raw_msg in ("群組ID", "GROUP ID"):
            if source_type not in ("group", "room"):
                reply_text = "請在 LINE 群組或多人聊天室中使用此指令。"
            else:
                tracker_url = f"https://linebotforhit.vercel.app/boss.html?chat_id={quote(chat_id, safe='')}"
                reply_text = f"目前聊天室 ID：\n{chat_id}\n\n開啟王怪回報頁：\n{tracker_url}"
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_text))
            return

        # CHECK BOSS RESPAWN：查看本群組每隻王目前生效的間隔
        if raw_msg in (
            "CHECK BOSS RESPAWN",
            "K CHECK BOSS RESPAWN",
            "KCHECK BOSS RESPAWN",
        ):
            configs_resp = (
                supabase.table("boss_config")
                .select("boss_name,respawn_interval")
                .order("boss_name", desc=False)
                .execute()
            )
            configs = configs_resp.data or []

            if not configs:
                line_bot_api.reply_message(
                    event.reply_token,
                    TextSendMessage(text="目前沒有任何BOSS全域設定。")
                )
                return

            group_settings_resp = (
                supabase.table("group_boss_settings")
                .select("boss_name,respawn_interval")
                .eq("chat_id", chat_id)
                .execute()
            )
            group_settings = {
                row["boss_name"]: int(row["respawn_interval"])
                for row in (group_settings_resp.data or [])
            }

            lines = ["📋 本群組目前生效的BOSS重生間隔："]
            for cfg in configs:
                boss_name = cfg["boss_name"]
                global_interval = int(cfg["respawn_interval"])
                if boss_name in group_settings:
                    interval = group_settings[boss_name]
                    source = "群組自訂"
                else:
                    interval = global_interval
                    source = "全域預設"
                lines.append(f"• {boss_name}：{interval} 分鐘（{source}）")

            line_bot_api.reply_message(
                event.reply_token,
                split_reply_text("\n".join(lines))
            )
            return

        # SET [BOSS名稱|ALL] [分鐘|HALF|DEFAULT]
        if raw_msg.startswith("SET "):
            setting_text = raw_msg[len("SET "):].strip()
        elif raw_msg.startswith("K SET "):
            setting_text = raw_msg[len("K SET "):].strip()
        elif raw_msg.startswith("KSET "):
            setting_text = raw_msg[len("KSET "):].strip()
        else:
            setting_text = None

        if setting_text is not None:
            setting_parts = setting_text.rsplit(" ", 1)
            if len(setting_parts) != 2 or not setting_parts[0].strip():
                line_bot_api.reply_message(
                    event.reply_token,
                    TextSendMessage(text="格式錯誤，請使用：\nSET 王怪名稱 分鐘或 HALF\nSET ALL 分鐘、HALF 或 DEFAULT\n例如：SET ALL DEFAULT")
                )
                return

            setting_boss_name = setting_parts[0].strip()
            interval_value = setting_parts[1].strip()

            configs_resp = supabase.table("boss_config").select("*").execute()
            configs = configs_resp.data or []

            if not configs:
                line_bot_api.reply_message(
                    event.reply_token,
                    TextSendMessage(text="系統內目前沒有任何BOSS設定。")
                )
                return

            # DEFAULT 的意義是刪除本群組的覆寫，讓所有王回退至 boss_config 全域設定。
            if setting_boss_name == "ALL" and interval_value == "DEFAULT":
                supabase.table("group_boss_settings").delete().eq("chat_id", chat_id).execute()
                line_bot_api.reply_message(
                    event.reply_token,
                    TextSendMessage(
                        text=(
                            f"✅ 已清除本群組全部 {len(configs)} 隻BOSS的專屬間隔設定，"
                            "之後回報擊殺時將使用全域預設間隔。\n"
                            "已經在倒數中的重生時間不會自動變更。"
                        )
                    )
                )
                return

            if setting_boss_name == "ALL":
                target_configs = configs
            else:
                found_setting_cfg = find_boss_config(configs, setting_boss_name)
                if not found_setting_cfg:
                    line_bot_api.reply_message(
                        event.reply_token,
                        TextSendMessage(text=f"找不到王怪：{setting_boss_name}\n請先至後台新增。")
                    )
                    return
                target_configs = [found_setting_cfg]

            settings_to_save = []
            for cfg in target_configs:
                real_name = cfg.get("boss_name")
                global_interval = int(cfg.get("respawn_interval"))

                if interval_value == "HALF":
                    custom_interval = max(1, global_interval // 2)
                else:
                    try:
                        custom_interval = int(interval_value)
                        if custom_interval <= 0:
                            raise ValueError
                    except ValueError:
                        line_bot_api.reply_message(
                            event.reply_token,
                            TextSendMessage(text="間隔請輸入大於 0 的整數分鐘，或輸入 HALF。")
                        )
                        return

                settings_to_save.append({
                    "chat_id": chat_id,
                    "boss_name": real_name,
                    "respawn_interval": custom_interval,
                    "updated_by": user_id,
                    "updated_at": datetime.now(TZ_TAIWAN).isoformat(),
                })

            supabase.table("group_boss_settings").upsert(
                settings_to_save,
                on_conflict="chat_id,boss_name"
            ).execute()

            if setting_boss_name == "ALL":
                reply_text = (
                    f"✅ 已設定本群組全部 {len(settings_to_save)} 隻BOSS的重生間隔\n"
                    + (
                        "模式：全域間隔的一半"
                        if interval_value == "HALF"
                        else f"模式：統一 {interval_value} 分鐘"
                    )
                )
            else:
                saved = settings_to_save[0]
                reply_text = (
                    f"✅ 已設定本群組的重生間隔\n"
                    f"王怪：{saved['boss_name']}\n"
                    f"間隔：{saved['respawn_interval']} 分鐘"
                    + ("（全域間隔的一半）" if interval_value == "HALF" else "")
                )

            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_text))
            return

        # K CLEAR
        if user_msg in ("K CLEAR", "KCLEAR"):
            supabase.table("boss_records").delete().eq("chat_id", chat_id).execute()
            line_bot_api.reply_message(
                event.reply_token,
                TextSendMessage(text="🗑️ 已成功清空本群組的所有BOSS重生追蹤紀錄！")
            )
            return

        # K LIST
        if user_msg in ("K LIST", "KLIST"):
            config_resp = supabase.table("boss_config").select("*").order("boss_name", desc=False).execute()
            configs = config_resp.data or []

            if not configs:
                line_bot_api.reply_message(
                    event.reply_token,
                    TextSendMessage(text="📊 系統內目前沒有任何BOSS設定，請先至網頁後台新增。")
                )
                return

            records_resp = supabase.table("boss_records").select("*").eq("chat_id", chat_id).execute()
            records_map = {rec["boss_name"]: rec for rec in (records_resp.data or [])}

            combined_list = []
            for cfg in configs:
                name = cfg["boss_name"]
                if name in records_map:
                    rec = records_map[name]
                    next_time = datetime.fromisoformat(rec["next_spawn_time"].replace("Z", "+00:00"))
                    next_time = next_time.astimezone(TZ_TAIWAN)
                    sort_timestamp = next_time.timestamp()
                    status = "tracked"
                else:
                    next_time = None
                    sort_timestamp = float("inf")
                    status = "unknown"

                combined_list.append({
                    "boss_name": name,
                    "next_time": next_time,
                    "sort_key": sort_timestamp,
                    "status": status
                })

            combined_list.sort(key=lambda x: x["sort_key"])
            line_bot_api.reply_message(event.reply_token, build_boss_carousel(combined_list))
            return

        # K [BOSS名稱] 或 K [BOSS名稱] HH:MM:SS
        if user_msg.startswith("K"):
            remaining = user_msg[1:].strip()
            if not remaining or remaining in ("LIST", "CLEAR") or remaining.startswith("LIST"):
                return

            boss_name = remaining
            custom_time = None
            parts = remaining.split()
            if len(parts) >= 2:
                last_part = parts[-1]
                if ":" in last_part and len(last_part) in (5, 8):
                    try:
                        time_parts = last_part.split(":")
                        hour = int(time_parts[0])
                        minute = int(time_parts[1])
                        second = int(time_parts[2]) if len(time_parts) == 3 else 0

                        if 0 <= hour < 24 and 0 <= minute < 60 and 0 <= second < 60:
                            custom_time = (hour, minute, second)
                            boss_name = " ".join(parts[:-1])
                    except (ValueError, IndexError):
                        pass

            configs_resp = supabase.table("boss_config").select("*").execute()
            found_cfg = find_boss_config(configs_resp.data or [], boss_name)

            if found_cfg:
                real_name = found_cfg.get("boss_name")
                default_interval = found_cfg.get("respawn_interval")
                interval = get_group_respawn_interval(chat_id, real_name, default_interval)

                if custom_time:
                    now_tw = datetime.now(TZ_TAIWAN)
                    kill_time = now_tw.replace(
                        hour=custom_time[0],
                        minute=custom_time[1],
                        second=custom_time[2],
                        microsecond=0
                    )
                else:
                    kill_time = datetime.now(TZ_TAIWAN).replace(microsecond=0)

                next_spawn_time = kill_time + timedelta(minutes=interval)
                data_to_save = {
                    "chat_id": chat_id,
                    "boss_name": real_name,
                    "kill_time": kill_time.isoformat(),
                    "next_spawn_time": next_spawn_time.isoformat(),
                    "updated_by": user_id,
                }
                supabase.table("boss_records").upsert(
                    data_to_save,
                    on_conflict="chat_id,boss_name"
                ).execute()

                reply_text = (
                    f"擊殺：{real_name}\n"
                    f"擊殺時間：{kill_time.strftime('%m/%d %H:%M:%S')}\n"
                    f"下一次：{next_spawn_time.strftime('%m/%d %H:%M:%S')}\n"
                    f"間隔：{interval} 分鐘"
                )
            else:
                reply_text = f"找不到王怪：{boss_name}，請至後台新增。"

            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_text))

    except Exception as e:
        print(f"Error: {str(e)}")
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=f"❌ 發生錯誤：{str(e)}"))
