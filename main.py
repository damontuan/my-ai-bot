import os
import json
import time
import re
import datetime
import random
import hashlib
import hmac
import base64

import uvicorn
from fastapi import FastAPI, Request, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from groq import Groq
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    Configuration,
    ApiClient,
    MessagingApi,
    ReplyMessageRequest,
    TextMessage,
    ImageMessage,
)
from linebot.v3.webhooks import MessageEvent, TextMessageContent

app = FastAPI()

# 官網聊天視窗會從 novaai-tw.pages.dev 呼叫這台伺服器，所以要開放跨網域（只限官網）
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        item.strip()
        for item in (os.getenv("WEB_CHAT_ORIGINS") or "http://127.0.0.1:5173,http://localhost:5173").split(",")
        if item.strip()
    ],
    allow_origin_regex=r"https://([a-z0-9-]+\.)?novaai-tw\.pages\.dev",
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GOOGLE_CREDENTIALS_JSON = os.getenv("GOOGLE_CREDENTIALS_JSON")
STORE_CACHE_SECONDS = int(os.getenv("STORE_CACHE_SECONDS", "60"))

_groq = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None
_handlers = {}
_kb_cache = {}
_store_cache = {"at": 0, "stores": {}}
_sessions = {}
SESSION_TURNS = 8
SESSION_SECONDS = 30 * 60
PAUSE_SECONDS = 60 * 60
_pause_until = {}
_pause_loaded = {}
PAUSE_REFRESH_SECONDS = 15

MODELS = [
    "qwen/qwen3.8-27b",
    "llama-3.3-70b-versatile",
    "openai/gpt-oss-120b",
    "llama-3.1-8b-instant",
]


@app.api_route("/", methods=["GET", "HEAD"])
def home():
    stores = list_stores()
    return {
        "status": "online",
        "message": "NOVA.AI 智慧客服系統運行中",
        "stores": [{"id": s["id"], "name": s["name"]} for s in stores],
    }


def get_gspread_client():
    scope = [
        "https://spreadsheets.google.com/feeds",
        "https://www.googleapis.com/auth/drive",
    ]
    creds_dict = json.loads(GOOGLE_CREDENTIALS_JSON)
    creds = ServiceAccountCredentials.from_json_keyfile_dict(creds_dict, scope)
    return gspread.authorize(creds)


def _clean_store(item):
    store_id = str(item.get("id") or item.get("店家代號") or "").strip()
    name = str(item.get("name") or item.get("店名") or store_id).strip()
    sheet = str(item.get("spreadsheet_key") or item.get("試算表代號") or "").strip()
    token = str(item.get("line_token") or item.get("LINE_ACCESS_TOKEN") or "").strip()
    secret = str(item.get("line_secret") or item.get("LINE_CHANNEL_SECRET") or "").strip()
    if not store_id or not sheet or not token or not secret:
        return None
    return {
        "id": store_id,
        "name": name,
        "spreadsheet_key": sheet,
        "line_token": token,
        "line_secret": secret,
    }


def disabled_store_ids():
    raw = (os.getenv("DISABLED_STORE_IDS") or "default,meijia,kma").strip()
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def store_enabled(store):
    if not store:
        return False
    return str(store.get("id") or "").strip().lower() not in disabled_store_ids()


def legacy_store():
    token = (os.getenv("LINE_CHANNEL_ACCESS_TOKEN") or "").strip()
    secret = (os.getenv("LINE_CHANNEL_SECRET") or "").strip()
    sheet = (os.getenv("SPREADSHEET_KEY") or "").strip()
    if not (token and secret and sheet):
        return None
    store = {
        "id": "default",
        "name": (os.getenv("STORE_NAME") or "極上居酒屋").strip(),
        "spreadsheet_key": sheet,
        "line_token": token,
        "line_secret": secret,
    }
    if not store_enabled(store):
        return None
    return store


def stores_from_json():
    raw = (os.getenv("STORES_JSON") or "").strip()
    if not raw:
        return []
    data = json.loads(raw)
    if isinstance(data, dict):
        data = data.get("stores", [])
    found = []
    for item in data:
        store = _clean_store(item)
        if store:
            found.append(store)
    return found


def stores_from_sheet():
    sheet_key = (os.getenv("STORES_SHEET_KEY") or "").strip()
    if not sheet_key:
        return []
    gc = get_gspread_client()
    sh = gc.open_by_key(sheet_key)
    try:
        ws = sh.worksheet("店家清單")
    except Exception:
        ws = sh.get_worksheet(0)
    rows = ws.get_all_values()
    found = []
    for row in rows:
        if not row or not str(row[0]).strip():
            continue
        if str(row[0]).strip() in ("店家代號", "id"):
            continue
        store = _clean_store({
            "id": row[0] if len(row) > 0 else "",
            "name": row[1] if len(row) > 1 else "",
            "spreadsheet_key": row[2] if len(row) > 2 else "",
            "line_token": row[3] if len(row) > 3 else "",
            "line_secret": row[4] if len(row) > 4 else "",
        })
        if store:
            found.append(store)
    return found


def load_registry(force=False):
    now = time.time()
    if not force and _store_cache["stores"] and now - _store_cache["at"] < STORE_CACHE_SECONDS:
        return _store_cache["stores"]
    stores = {}
    try:
        for store in stores_from_json():
            stores[store["id"]] = store
    except Exception as exc:
        print("讀取 STORES_JSON 失敗:", repr(exc))
    try:
        for store in stores_from_sheet():
            stores[store["id"]] = store
    except Exception as exc:
        print("讀取店家清單失敗:", repr(exc))
    _store_cache["stores"] = stores
    _store_cache["at"] = now
    return stores


def list_stores():
    stores = []
    current = legacy_store()
    if current:
        stores.append(current)
    for store in load_registry().values():
        stores.append(store)
    return stores


def resolve_store(store_id):
    if not store_id:
        store = legacy_store()
        if not store:
            raise HTTPException(status_code=404, detail="尚未設定預設店家")
        return store
    registry = load_registry()
    store = registry.get(store_id)
    if not store:
        registry = load_registry(force=True)
        store = registry.get(store_id)
    if not store:
        raise HTTPException(status_code=404, detail="找不到店家")
    return store


def get_handler(store):
    secret = store["line_secret"]
    if secret in _handlers:
        return _handlers[secret]
    handler = WebhookHandler(secret)
    store_id = store["id"]

    @handler.add(MessageEvent, message=TextMessageContent)
    def on_message(event):
        current = legacy_store() if store_id == "default" else load_registry().get(store_id)
        if current and store_enabled(current):
            handle_message(event, current)
        else:
            print("店家已停用，略過回覆:", store_id)

    _handlers[secret] = handler
    return handler


POLICY_MARKERS = (
    "預約", "訂金", "定金", "取消", "改時間", "更改", "改期", "遲到",
    "退定", "退訂", "保留", "三天", "四天", "逾時", "訂位",
)


def get_dynamic_knowledge_base(spreadsheet_key):
    cached = _kb_cache.get(spreadsheet_key)
    if cached and time.time() - cached["at"] < 30:
        return cached["kb"], cached["images"], cached.get("faqs", [])
    try:
        gc = get_gspread_client()
        sh = gc.open_by_key(spreadsheet_key)
        try:
            worksheet = sh.worksheet("常見問答 (QA)")
        except Exception:
            try:
                worksheet = sh.worksheet("AI 知識庫")
            except Exception:
                worksheet = sh.get_worksheet(0)

        faq_list = []
        faq_pairs = []
        image_map = {}
        try:
            info_sheet = sh.worksheet("店家資訊")
            info_values = info_sheet.get_all_values()
            if len(info_values) > 1:
                for row in info_values[1:]:
                    label = str(row[0]).strip() if row else ""
                    value = str(row[1]).strip() if len(row) > 1 else ""
                    if label and value:
                        faq_list.append(f"{label}：{value}")
                        for cell in row:
                            cell_text = str(cell).strip()
                            if cell_text.startswith("http") and (
                                "i.ibb.co" in cell_text
                                or "imgur" in cell_text
                                or cell_text.lower().endswith((".jpg", ".png", ".jpeg", ".webp"))
                            ):
                                image_map[label] = cell_text
        except Exception as exc:
            print("無店家資訊頁面或讀取跳過:", exc)

        all_values = worksheet.get_all_values()
        if len(all_values) > 1:
            for row in all_values[1:]:
                if not row or len(row) < 2:
                    continue
                question = str(row[0]).strip()
                answer = str(row[1]).strip()
                note = str(row[3]).strip() if len(row) > 3 else ""
                image_url = ""
                for cell in row:
                    cell_text = str(cell).strip()
                    if cell_text.startswith("http") and (
                        "i.ibb.co" in cell_text
                        or "imgur" in cell_text
                        or cell_text.lower().endswith((".jpg", ".png", ".jpeg", ".webp"))
                    ):
                        image_url = cell_text
                        break
                if answer.startswith("http") and (
                    "i.ibb.co" in answer
                    or "imgur" in answer
                    or answer.lower().endswith((".jpg", ".png", ".jpeg", ".webp"))
                ):
                    image_url = answer
                    answer = "這是我們最新的價目表，請你參考。"
                if question and answer:
                    suffix = f"（備註：{note}）" if note else ""
                    faq_list.append(f"{question}：{answer} {suffix}")
                    faq_pairs.append((question, answer))
                    if image_url:
                        image_map[question] = image_url

        try:
            supp_sheet = sh.worksheet("待補充問題")
            supp_values = supp_sheet.get_all_values()
            if len(supp_values) > 1:
                for row in supp_values[1:]:
                    question = str(row[1]).strip() if len(row) > 1 else ""
                    answer = str(row[4]).strip() if len(row) > 4 else ""
                    if not answer and len(row) > 3:
                        maybe = str(row[3]).strip()
                        if maybe and maybe not in ("待補充", "已補充"):
                            answer = maybe
                    if question and answer:
                        faq_list.append(f"【補充解答】{question}：{answer}")
                        faq_pairs.append((question, answer))
        except Exception as exc:
            print("無待補充問題頁面或讀取跳過:", exc)

        kb = "\n".join(faq_list)
        _kb_cache[spreadsheet_key] = {
            "at": time.time(),
            "kb": kb,
            "images": image_map,
            "faqs": faq_pairs,
        }
        print("已載入知識庫:", spreadsheet_key, "圖片數", len(image_map))
        return kb, image_map, faq_pairs
    except Exception as exc:
        print("讀取 Google Sheet 失敗:", repr(exc))
        if cached:
            return cached["kb"], cached["images"], cached.get("faqs", [])
        return "目前讀取不到店家資料，請稍後再問。", {}, []


def match_policy_faq(user_msg, faq_pairs):
    """預約／訂金／取消等規定直接用知識庫原文，避免模型改寫。"""
    if not faq_pairs or not any(marker in user_msg for marker in POLICY_MARKERS):
        return None

    scored = []
    for question, answer in faq_pairs:
        if not any(marker in question for marker in POLICY_MARKERS):
            continue
        score = 0
        if "怎麼預約" in question and "預約" in user_msg:
            score += 12
        if ("訂金" in user_msg or "定金" in user_msg) and ("訂金" in question or "定金" in question):
            score += 12
        if any(word in user_msg for word in ("取消", "改時間", "改期", "更改")) and any(
            word in question for word in ("取消", "更改", "改時間", "改期")
        ):
            score += 12
        if "遲到" in user_msg and "遲到" in question:
            score += 12
        for marker in POLICY_MARKERS:
            if marker in user_msg and marker in question:
                score += 2
        clean_q = (
            question.replace("請問", "")
            .replace("嗎", "")
            .replace("？", "")
            .replace("?", "")
            .strip()
        )
        if clean_q and clean_q in user_msg:
            score += 8
        if score > 0:
            scored.append((score, answer, question))

    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    top_score = scored[0][0]
    if top_score < 6:
        return None

    answers = []
    seen = set()
    for score, answer, _question in scored:
        if score < max(6, top_score - 4):
            continue
        if answer in seen:
            continue
        seen.add(answer)
        answers.append(answer.strip())
        if len(answers) >= 2:
            break
    return "\n".join(answers) if answers else None

def log_unanswered_question(spreadsheet_key, question_text):
    try:
        gc = get_gspread_client()
        sh = gc.open_by_key(spreadsheet_key)
        try:
            ws = sh.worksheet("待補充問題")
        except Exception:
            ws = sh.add_worksheet(title="待補充問題", rows="100", cols="5")
            ws.append_row(["最後詢問時間", "顧客未命中問題", "被詢問次數", "狀態", "老闆補充答案"])
        now_str = (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
        records = ws.get_all_records()
        found_row_idx = None
        current_count = 2
        for idx, row in enumerate(records, start=2):
            existing_q = str(row.get("顧客未命中問題", ""))
            if question_text and existing_q and (question_text in existing_q or existing_q in question_text):
                found_row_idx = idx
                digits = re.findall(r"\d+", str(row.get("被詢問次數", "")))
                current_count = int(digits[0]) + 1 if digits else 2
                break
        if found_row_idx:
            ws.update_cell(found_row_idx, 1, now_str)
            ws.update_cell(found_row_idx, 3, current_count)
        else:
            ws.append_row([now_str, question_text, 1, "待補充", ""])
    except Exception as exc:
        print("記錄未命中問題失敗:", repr(exc))


def session_key(store, user_id):
    return f"{store['spreadsheet_key']}:{user_id or 'unknown'}"


def recent_turns(key):
    now = time.time()
    turns = [item for item in _sessions.get(key, []) if now - item["at"] < SESSION_SECONDS]
    _sessions[key] = turns
    return turns


def remember_turn(key, role, content):
    turns = recent_turns(key)
    turns.append({"role": role, "content": content[:500], "at": time.time()})
    _sessions[key] = turns[-SESSION_TURNS:]


def ask_model(store_name, knowledge, user_msg, history):
    if _groq is None:
        return None
    system_prompt = f"""
你是{store_name}的 AI 智能店長。對客人要像值班店長：聽得懂同一段對話的前後文。語氣親切、具體，150 字以內。

【店家知識庫，含店長後來補充的答案】
{knowledge}

怎麼回答：
1. 客人問介紹、位置、營業、推薦、怎麼來時，用知識庫裡的店名、地址、時間、招牌、注意事項組合成完整介紹。題目文字不必一模一樣。
2. 「這個、那個、剛剛那個」要接上一句在問什麼。
3. 有相關圖片時，回答後加一句「請參考下方圖片」。
4. 價格、地址、時間只能引用知識庫，不能猜想。
5. 預約、訂金／定金、取消、改期、遲到、保留時間等規定：必須嚴格依照知識庫原文回覆，可稍作文句通順，但不得改寫含義、不得合併成另一套規則、不得省略手續費或證明文件等條件、不得自行發明「逾時不退」這類原句沒有的說法。
6. 知識庫沒有明確寫到的題目，不要推測、不要用常識補規定、不要回答能不能來、身體狀況、取消或改期。只回覆 [UNANSWERED]，不要再寫其他內容。
7. 標成「【補充解答】」的內容是店長確認過的，優先採用。
8. 在句子裡自然放 1 到 2 個小表情。不要每則都用同一個，也不要一直堆在最後。
"""
    messages = [{"role": "system", "content": system_prompt}]
    messages.extend({"role": item["role"], "content": item["content"]} for item in history)
    messages.append({"role": "user", "content": user_msg})
    for model in MODELS:
        try:
            response = _groq.chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=300,
                temperature=0.2,
            )
            print(f"已使用模型 {model}，店家 {store_name}")
            return response.choices[0].message.content
        except Exception as exc:
            print(f"模型 {model} 失敗:", repr(exc))
    return None


def pick_emoji(user_msg):
    text = user_msg.lower()
    if any(word in text for word in ("hi", "hello", "嗨", "你好", "哈囉", "在嗎", "介紹", "歡迎")):
        choices = ["😊", "🙂", "✨"]
    elif any(word in text for word in ("謝謝", "感謝", "掰", "再見")):
        choices = ["🙏", "😊", "💛"]
    elif any(word in text for word in ("價目", "價格", "菜單", "招牌", "推薦")):
        choices = ["😋", "👍", "✨"]
    else:
        choices = ["😊", "🙂", "👍"]
    return random.choice(choices)


def match_image(user_msg, image_map):
    if not image_map:
        return None
    for question, link in image_map.items():
        clean = question.replace("請問", "").replace("圖片", "").replace("嗎", "").replace("？", "").strip()
        if clean and (clean in user_msg or user_msg in clean):
            return link
    if any(word in user_msg for word in ("價目", "價格", "菜單", "款式")):
        return next(iter(image_map.values()))
    return None


HANDOFF_REPLY = "這個問題我先請店長回覆你，請稍候 🙏"
BUSY_REPLY = "系統剛好忙碌中，請稍後再傳一次訊息 🙏"
FAQ_STOPWORDS = {
    "可以", "怎麼", "什麼", "請問", "你們", "我們", "是否", "一下", "還是", "如果",
    "因為", "這個", "那個", "好嗎", "店裡", "現在", "今天", "謝謝", "需要", "直接",
    "請問", "多少", "怎樣", "如何", "會不", "有沒", "還有",
}


def faq_content_tokens(question):
    tokens = []
    for size in (4, 3, 2):
        for index in range(0, max(0, len(question) - size + 1)):
            token = question[index:index + size]
            if not re.fullmatch(r"[\u4e00-\u9fff]+", token):
                continue
            if token in FAQ_STOPWORDS:
                continue
            tokens.append(token)
    return tokens


def normalize_faq_text(text):
    return re.sub(r"[\s，。！？、,.!?~～…「」\"'()（）:：]", "", text or "")


def strict_faq_answer(user_msg, faq_pairs):
    """只有客人的話涵蓋某題設定問法，才回該題原文。多題同分視為不確定。"""
    message = normalize_faq_text(user_msg)
    if len(message) < 2:
        return None
    scored = []
    for question, answer in faq_pairs:
        cleaned = normalize_faq_text(question)
        if len(cleaned) < 2 or not str(answer).strip():
            continue
        if cleaned in message or (len(message) >= 4 and message in cleaned):
            scored.append((1000 + len(cleaned), str(answer).strip(), question))
            continue
        best_len = 0
        for size in range(min(len(cleaned), 12), 3, -1):
            for index in range(0, len(cleaned) - size + 1):
                token = cleaned[index:index + size]
                if token in FAQ_STOPWORDS:
                    continue
                if token in message:
                    best_len = size
                    break
            if best_len:
                break
        if best_len >= 4:
            scored.append((best_len, str(answer).strip(), question))
    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    if len(scored) > 1 and scored[1][0] == scored[0][0]:
        return None
    return scored[0][1], scored[0][2]


def faq_coverage_score(user_msg, faq_pairs):
    if not faq_pairs:
        return 0
    best = 0
    msg = user_msg.strip()
    for question, _answer in faq_pairs:
        score = 0
        clean_q = (
            question.replace("請問", "")
            .replace("嗎", "")
            .replace("？", "")
            .replace("?", "")
            .strip()
        )
        if clean_q and (clean_q in msg or msg in clean_q):
            score += 10
        for token in re.findall(r"[\u4e00-\u9fff]{2,}", clean_q):
            if token in msg:
                score += 2
        if best < score:
            best = score
    return best


def should_collect_miss(user_msg, faq_pairs, tagged_unanswered):
    text = (user_msg or "").strip()
    if len(text) < 2:
        return False
    low = text.lower()
    skip = ("hi", "hello", "hey")
    skip_zh = ("你好", "哈囉", "嗨", "在嗎", "謝謝", "感謝", "掰", "再見", "早安", "午安", "晚安")
    if any(word in low for word in skip) or any(word in text for word in skip_zh):
        return False
    if tagged_unanswered:
        return True
    return faq_coverage_score(text, faq_pairs) < 6


def load_pauses(spreadsheet_key, force=False):
    """定時從「暫停名單」同步。店家在試算表刪掉某列，就會立刻恢復 AI 回覆。"""
    now = time.time()
    if not force and now - _pause_loaded.get(spreadsheet_key, 0) < PAUSE_REFRESH_SECONDS:
        return
    gc = get_gspread_client()
    sh = gc.open_by_key(spreadsheet_key)
    try:
        ws = sh.worksheet("暫停名單")
    except Exception:
        ws = sh.add_worksheet(title="暫停名單", rows="200", cols="2")
        ws.append_row(["user_id", "paused_until"])
    fresh = {}
    for row in ws.get_all_values()[1:]:
        if len(row) < 2 or not row[0]:
            continue
        try:
            until = float(row[1])
        except ValueError:
            continue
        if until > now:
            fresh[f"{spreadsheet_key}:{row[0]}"] = until
    prefix = f"{spreadsheet_key}:"
    for key in [k for k in _pause_until if k.startswith(prefix)]:
        del _pause_until[key]
    _pause_until.update(fresh)
    _pause_loaded[spreadsheet_key] = now


def pause_deadline(store, user_id):
    if not user_id:
        return 0
    try:
        load_pauses(store["spreadsheet_key"])
    except Exception as exc:
        print("讀取暫停名單失敗:", repr(exc))
    return _pause_until.get(f"{store['spreadsheet_key']}:{user_id}", 0)


def mark_paused(store, user_id):
    if not user_id:
        return
    until = time.time() + PAUSE_SECONDS
    spreadsheet_key = store["spreadsheet_key"]
    try:
        load_pauses(spreadsheet_key, force=True)
        ws = get_gspread_client().open_by_key(spreadsheet_key).worksheet("暫停名單")
        values = ws.get_all_values()
        found = None
        for index, row in enumerate(values[1:], start=2):
            if row and row[0] == user_id:
                found = index
                break
        if found:
            ws.update_cell(found, 2, str(int(until)))
        else:
            ws.append_row([user_id, str(int(until))])
    except Exception as exc:
        print("寫入暫停名單失敗:", repr(exc))
    _pause_until[f"{spreadsheet_key}:{user_id}"] = until


def handle_message(event, store):
    user_msg = event.message.text
    user_id = getattr(event.source, "user_id", None)
    key = session_key(store, user_id)
    if user_id and time.time() < pause_deadline(store, user_id):
        mark_paused(store, user_id)
        print("店家接手中，順延 60 分鐘且不回覆:", user_id[:8])
        return
    _knowledge, image_map, faq_pairs = get_dynamic_knowledge_base(store["spreadsheet_key"])
    if not faq_pairs:
        # 知識庫暫時讀不到時，不能當成「不確定」而暫停客人
        print("知識庫暫時讀不到，回忙碌訊息，不暫停")
        config = Configuration(access_token=store["line_token"])
        with ApiClient(config) as api_client:
            MessagingApi(api_client).reply_message(
                ReplyMessageRequest(reply_token=event.reply_token, messages=[TextMessage(text=BUSY_REPLY)])
            )
        return
    hit = strict_faq_answer(user_msg, faq_pairs)
    image_url = None
    if hit:
        reply_text, matched_question = hit
        image_url = image_map.get(matched_question)
        print("只回設定題目:", matched_question[:40])
    else:
        mark_paused(store, user_id)
        reply_text = HANDOFF_REPLY
        log_unanswered_question(store["spreadsheet_key"], user_msg)
        print("未在設定題目中，交店長並暫停 60 分鐘:", user_msg[:80])
    remember_turn(key, "user", user_msg)
    remember_turn(key, "assistant", reply_text)
    messages = [TextMessage(text=reply_text)]
    if image_url:
        messages.append(ImageMessage(original_content_url=image_url, preview_image_url=image_url))
    config = Configuration(access_token=store["line_token"])
    with ApiClient(config) as api_client:
        MessagingApi(api_client).reply_message(
            ReplyMessageRequest(reply_token=event.reply_token, messages=messages)
        )


async def dispatch(store_id, request, signature):
    body = (await request.body()).decode("utf-8")
    if not store_id and "default" in disabled_store_ids():
        print("預設店家已停用，收訊但不回覆")
        return "OK"
    if store_id and store_id.strip().lower() in disabled_store_ids():
        print("店家已停用，收訊但不回覆:", store_id)
        return "OK"
    store = resolve_store(store_id)
    if not store_enabled(store):
        print("店家已停用，收訊但不回覆:", store.get("id"))
        return "OK"
    handler = get_handler(store)
    try:
        handler.handle(body, signature or "")
    except InvalidSignatureError:
        raise HTTPException(status_code=400, detail="Invalid signature")
    return "OK"


@app.post("/callback")
async def callback_default(request: Request, x_line_signature: str = Header(None)):
    return await dispatch(None, request, x_line_signature)


@app.post("/callback/{store_id}")
async def callback_store(store_id: str, request: Request, x_line_signature: str = Header(None)):
    return await dispatch(store_id, request, x_line_signature)


# ---------------------------------------------------------------------------
# NOVA.AI 官網聊天視窗：只回答下面設定好的內容，沒設定的一律請專人回覆
# ---------------------------------------------------------------------------
WEB_CONTACT_EMAIL = "mysoulkiki@gmail.com"
WEB_HANDOFF_REPLY = (
    "這個問題我先請專人回覆你 🙏\n"
    f"歡迎留下聯絡方式，或寄信到 {WEB_CONTACT_EMAIL}，我們會盡快回覆。"
)
WEB_GREETING_REPLY = "你好，我是 NOVA.AI 的官網小助理。可以問我價格、功能、加購項目，或怎麼開始。"

# (關鍵字, 回覆, 優先加分)。關鍵字越長越精準；同分且答案不同就請專人。
WEB_FAQ = [
    (
        ("多少錢", "價格", "月費", "收費", "費用", "定價", "怎麼算", "報價"),
        "LINE AI 客服月費 NT$2,500，免建置費，按月計費。\nLINE 官方帳號本身的方案與訊息費用另計，不包含在月費裡。",
        0,
    ),
    (
        ("建置費", "建置", "開辦費", "初始費", "設定費"),
        "免建置費。上線協助與基本設定已包含在月費裡。",
        0.5,
    ),
    (
        ("官方帳號費", "訊息費", "訊息則數", "line官方", "line費用", "另計"),
        "LINE 官方帳號本身的方案與訊息費用由 LINE 收取，另計，不包含在 NOVA.AI 月費裡。",
        1,
    ),
    (
        ("有什麼功能", "功能", "能做什麼", "可以做什麼", "做什麼", "提供什麼", "服務內容", "怎麼運作", "包含哪些"),
        "月費包含：\n・24 小時先回常見問題\n・依你提供的資料回答\n・不確定的問題自動轉給店家，不亂回答\n・可搭配你現有的預約／下單方式\n・我們協助上線與基本設定",
        0,
    ),
    (
        ("不確定", "答不了", "答不出", "回答不出", "不會回答", "亂回答", "亂答", "搶話", "暫停", "冷門", "轉給", "真人", "人工", "專人"),
        "遇到不確定的問題，AI 不會亂回答，會請客人稍候，並自動轉給店家。\n轉給店家後，AI 會先暫停一段時間，避免跟老闆搶著回。這些問題也會統一整理，不會一直打擾老闆。",
        0,
    ),
    (
        ("加購", "額外", "其他服務"),
        "目前官網標價的加購項目：\n・第二家分店／據點：2,000 元／月\n其他加值服務（內容維護、圖文選單、社群私訊等）請洽客服評估。",
        0.5,
    ),
    (
        ("instagram", "facebook", "臉書", "私訊", "社群", "多平台", "ig", "fb"),
        "可以。LINE 穩定後再擴充，同一套答案也能回 IG 與 FB 私訊，加購 ＋1,200 元／月。",
        0,
    ),
    (
        ("分店", "多店", "第二家", "連鎖", "據點"),
        "有多家分店可以共用大部分規定，只改各店的地址與營業資訊。第二家分店／據點 2,000 元／月。",
        0.5,
    ),
    (
        ("怎麼開始", "如何開始", "開始使用", "怎麼申請", "如何申請", "怎麼合作", "怎麼用", "導入", "試用", "諮詢", "上線"),
        f"到網站的「開始諮詢」頁面留下聯絡方式，或寄信到 {WEB_CONTACT_EMAIL}，我們會協助你上線與基本設定。",
        0,
    ),
    (
        ("產業", "行業", "適合", "適用", "哪些店", "什麼店", "美容", "美甲", "餐廳", "零售", "電商", "補習班", "診所"),
        "只要 LINE 官方帳號常被問重複問題，都適合使用，例如零售／電商、餐飲／門市、服務／預約業。",
        0,
    ),
    (
        ("預約", "訂位", "夯客", "下單", "訂單"),
        "可搭配你現有的預約／下單方式。AI 負責先回覆常見問題，不會取代你原本的流程。",
        0,
    ),
    (
        ("代操", "發文", "貼文", "粉專", "發文代操"),
        "不包含。本方案是客服回覆，不是粉專貼文經營。",
        0.5,
    ),
    (
        ("串接官網", "接官網", "官網", "放網站", "網站上", "網站串接", "串接網站"),
        "可以。NOVA.AI 可以把 AI 小助理放在你的官網右下角，依你提供的內容回答，不確定的問題再轉給你。",
        0,
    ),
    (
        ("你是誰", "你們是誰", "什麼是nova", "novaai是什麼", "做什麼的"),
        "NOVA.AI 是給 LINE 官方帳號用的 AI 客服，幫你 24 小時先回覆常見問題，不確定的再轉給你。",
        1,
    ),
    (
        ("聯絡", "email", "信箱", "電話", "怎麼找"),
        f"可以寄信到 {WEB_CONTACT_EMAIL}，或到「開始諮詢」頁面留言。",
        0,
    ),
]
WEB_GREETING_KEYWORDS = ("你好", "您好", "哈囉", "hello")
WEB_CHAT_LIMIT = 30
WEB_CHAT_WINDOW = 10 * 60
_web_chat_hits = {}


def web_chat_answer(message):
    """回傳 (回覆, 是否命中)。只回設定好的內容，沒命中就請專人。"""
    text = normalize_faq_text(message).lower()
    if len(text) < 2:
        return WEB_HANDOFF_REPLY, False
    scored = []
    for keywords, answer, bonus in WEB_FAQ:
        best = 0
        for keyword in keywords:
            if keyword in text:
                best = max(best, len(keyword))
        if best:
            scored.append((best + bonus, answer))
    if scored:
        scored.sort(key=lambda item: item[0], reverse=True)
        if len(scored) > 1 and scored[1][0] == scored[0][0] and scored[1][1] != scored[0][1]:
            return WEB_HANDOFF_REPLY, False
        return scored[0][1], True
    if text in ("hi", "hey", "hello", "哈囉") or any(word in text for word in WEB_GREETING_KEYWORDS):
        return WEB_GREETING_REPLY, True
    return WEB_HANDOFF_REPLY, False


def web_chat_allowed(client_id):
    now = time.time()
    hits = [t for t in _web_chat_hits.get(client_id, []) if now - t < WEB_CHAT_WINDOW]
    if len(hits) >= WEB_CHAT_LIMIT:
        _web_chat_hits[client_id] = hits
        return False
    hits.append(now)
    _web_chat_hits[client_id] = hits
    return True


@app.post("/api/web-chat")
async def web_chat(request: Request):
    forwarded = request.headers.get("x-forwarded-for", "")
    client_id = forwarded.split(",")[0].strip() or (request.client.host if request.client else "unknown")
    if not web_chat_allowed(client_id):
        return {"reply": "訊息有點多，請稍後再試，或寄信到 " + WEB_CONTACT_EMAIL, "handoff": True}
    try:
        data = await request.json()
    except Exception:
        data = {}
    message = str((data or {}).get("message") or "").strip()[:200]
    if not message:
        return {"reply": WEB_GREETING_REPLY, "handoff": False}
    reply, matched = web_chat_answer(message)
    if not matched:
        print("官網聊天未命中:", message)
    return {"reply": reply, "handoff": not matched}


# ---------------------------------------------------------------------------
# 會員專區：購買後由我們開通帳號。資料在「店家清單」試算表的「會員清單」分頁。
# ---------------------------------------------------------------------------
MEMBER_SHEET_KEY = (os.getenv("MEMBER_SHEET_KEY") or os.getenv("STORES_SHEET_KEY") or "").strip()
MEMBER_TOKEN_DAYS = 14
_member_cache = {"at": 0, "rows": []}
_member_login_hits = {}


def member_token_secret():
    custom = (os.getenv("MEMBER_TOKEN_SECRET") or "").strip()
    if custom:
        return custom
    return hashlib.sha256((GOOGLE_CREDENTIALS_JSON or "nova-member").encode("utf-8")).hexdigest()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def issue_member_token(username: str) -> str:
    payload = {"u": username, "exp": int(time.time()) + MEMBER_TOKEN_DAYS * 24 * 3600}
    body = _b64url(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    sig = _b64url(hmac.new(member_token_secret().encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{sig}"


def verify_member_token(token: str):
    try:
        body, sig = (token or "").split(".", 1)
    except ValueError:
        return None
    expect = _b64url(hmac.new(member_token_secret().encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expect):
        return None
    try:
        payload = json.loads(_b64url_decode(body).decode("utf-8"))
    except Exception:
        return None
    if int(payload.get("exp") or 0) < int(time.time()):
        return None
    username = str(payload.get("u") or "").strip()
    return username or None


def parse_member_date(value):
    text = str(value or "").strip().replace("/", "-")
    if not text:
        return None
    for candidate in (text[:10], text[:19]):
        for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.datetime.strptime(candidate, fmt).date()
            except ValueError:
                continue
    return None


def load_members(force=False):
    now = time.time()
    if not force and _member_cache["rows"] and now - _member_cache["at"] < 30:
        return _member_cache["rows"]
    if not MEMBER_SHEET_KEY:
        return []
    gc = get_gspread_client()
    sh = gc.open_by_key(MEMBER_SHEET_KEY)
    try:
        ws = sh.worksheet("會員清單")
    except Exception:
        return []
    rows = ws.get_all_values()
    if not rows:
        return []

    def cell(row, index):
        return str(row[index]).strip() if len(row) > index else ""

    members = []
    for raw in rows[1:]:
        if not raw or not cell(raw, 0) or cell(raw, 0) in ("登入帳號", "帳號"):
            continue
        username = cell(raw, 0)
        members.append(
            {
                "username": username,
                "password": cell(raw, 1),
                "store_name": cell(raw, 2),
                "store_id": cell(raw, 3),
                "plan": cell(raw, 4) or "LINE AI 客服",
                "start_date": cell(raw, 5),
                "end_date": cell(raw, 6),
                "status": cell(raw, 7) or "使用中",
                "note": cell(raw, 8),
            }
        )
    _member_cache["rows"] = members
    _member_cache["at"] = now
    return members


def find_member(username: str):
    needle = (username or "").strip().lower()
    if not needle:
        return None
    for member in load_members():
        if member["username"].lower() == needle:
            return member
    return None


def member_usage_payload(member):
    today = datetime.date.today()
    start = parse_member_date(member.get("start_date"))
    end = parse_member_date(member.get("end_date"))
    used_days = (today - start).days if start else None
    if used_days is not None and used_days < 0:
        used_days = 0
    remain_days = (end - today).days if end else None
    return {
        "store_name": member.get("store_name") or "",
        "store_id": member.get("store_id") or "",
        "plan": member.get("plan") or "",
        "status": member.get("status") or "",
        "start_date": member.get("start_date") or "",
        "end_date": member.get("end_date") or "",
        "used_days": used_days,
        "remain_days": remain_days,
        "note": member.get("note") or "",
        "username": member.get("username") or "",
        "knowledge_hint": "知識庫與 LINE 設定由 NOVA.AI 協助維護；若要改內容請聯絡我們。",
        "contact_email": WEB_CONTACT_EMAIL,
    }


def member_login_allowed(client_id):
    now = time.time()
    hits = [t for t in _member_login_hits.get(client_id, []) if now - t < 10 * 60]
    if len(hits) >= 20:
        _member_login_hits[client_id] = hits
        return False
    hits.append(now)
    _member_login_hits[client_id] = hits
    return True


@app.post("/api/member/login")
async def member_login(request: Request):
    forwarded = request.headers.get("x-forwarded-for", "")
    client_id = forwarded.split(",")[0].strip() or (request.client.host if request.client else "unknown")
    if not member_login_allowed(client_id):
        raise HTTPException(status_code=429, detail="嘗試次數過多，請稍後再試")
    try:
        data = await request.json()
    except Exception:
        data = {}
    username = str((data or {}).get("username") or "").strip()
    password = str((data or {}).get("password") or "")
    member = find_member(username)
    if not member or not hmac.compare_digest(str(member.get("password") or ""), password):
        raise HTTPException(status_code=401, detail="帳號或密碼不正確")
    status = str(member.get("status") or "")
    if status and status not in ("使用中", "試用中"):
        raise HTTPException(status_code=403, detail=f"此帳號目前狀態為「{status}」，請聯絡 NOVA.AI")
    token = issue_member_token(member["username"])
    return {"token": token, "member": member_usage_payload(member)}


@app.get("/api/member/me")
async def member_me(authorization: str = Header(None)):
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    username = verify_member_token(token)
    if not username:
        raise HTTPException(status_code=401, detail="請重新登入")
    member = find_member(username)
    if not member:
        raise HTTPException(status_code=401, detail="帳號不存在，請聯絡 NOVA.AI")
    return {"member": member_usage_payload(member)}


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    uvicorn.run(app, host="0.0.0.0", port=port)
