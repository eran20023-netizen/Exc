import os
import re
import json
import sqlite3
import base64
import zipfile
import logging
from io import BytesIO
from datetime import datetime, timezone
from html import escape as html_escape
from clarifai_grpc.channel.clarifai_channel import ClarifaiChannel
from clarifai_grpc.grpc.api import resources_pb2, service_pb2, service_pb2_grpc
from clarifai_grpc.grpc.api.status import status_code_pb2
from telegram import Update, InputFile, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)
from telegram.request import HTTPXRequest
from telegram.error import TimedOut
from openai import OpenAI
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("invoice-bot")
TELEGRAM_BOT_TOKEN = "8409479274:AAGOkJU-poRWttRKXscUJlWP0CwHuntqep8"
CLARIFAI_PAT = "395126a706f6434680ec794d42866e7a"
CLARIFAI_BASE_URL = "https://api.clarifai.com/v2/ext/openai/v1"
VISION_MODEL = "https://clarifai.com/openai/chat-completion/models/gpt-4o"
OCR_MODEL = "https://clarifai.com/deepseek-ai/deepseek-ocr/models/DeepSeek-OCR/versions/86b122666c2548f88d04dd998ccfbd70"
STRUCT_MODEL = "https://clarifai.com/openai/chat-completion/models/gpt-4o"
MAX_TOKENS = 2000
RETRIES = 2
SESSION_KEY = "invoice_session"
DB_NAME = "invoices.db"
def init_db():
    with sqlite3.connect(DB_NAME) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS invoices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                created_at TEXT,
                items TEXT,
                payment TEXT
            )
        """)
def save_invoices(user_id: int, invoices: list[dict]):
    with sqlite3.connect(DB_NAME) as conn:
        now = now_utc_iso()
        data = []
        for inv in invoices:
            items_json = json.dumps(inv.get("items", []), ensure_ascii=False)
            payment_json = json.dumps(inv.get("payment", {}), ensure_ascii=False)
            data.append((user_id, now, items_json, payment_json))
        conn.executemany("""
            INSERT INTO invoices (user_id, created_at, items, payment)
            VALUES (?, ?, ?, ?)
        """, data)
def get_user_invoices(user_id: int) -> list[dict]:
    with sqlite3.connect(DB_NAME) as conn:
        cursor = conn.execute("""
            SELECT id, created_at, items, payment
            FROM invoices
            WHERE user_id = ?
            ORDER BY created_at DESC
        """, (user_id,))
        results = []
        for row in cursor:
            try:
                items = json.loads(row[2])
                payment = json.loads(row[3])
                results.append({
                    "id": row[0],
                    "created_at": row[1],
                    "items": items,
                    "payment": payment
                })
            except Exception as e:
                log.error(f"Error parsing invoice row {row[0]}: {e}")
        return results
def make_client() -> OpenAI:
    if not CLARIFAI_PAT:
        raise RuntimeError("CLARIFAI_PAT را در ENV تنظیم کن.")
    return OpenAI(api_key=CLARIFAI_PAT, base_url=CLARIFAI_BASE_URL)
try:
    ai_client = make_client()
except RuntimeError:
    ai_client = None
PERSIAN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")
ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
def now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
def normalize_digits(s: str) -> str:
    return (s or "").translate(PERSIAN_DIGITS).translate(ARABIC_DIGITS)
def extract_amount(text: str) -> int | None:
    if not text:
        return None
    s = normalize_digits(text)
    s = s.replace("،", ",")
    s = re.sub(r"(تومان|ریال|ت|ر|تومن)", "", s, flags=re.IGNORECASE)
    nums = re.findall(r"\d[\d\s,\.]*\d|\d+", s)
    if not nums:
        return None
    cand = max(nums, key=len)
    cand = re.sub(r"[\s,\.]", "", cand)
    if cand.isdigit():
        try:
            return int(cand)
        except Exception:
            return None
    return None
def strip_code_fences(text: str) -> str:
    t = (text or "").strip()
    if "```" not in t:
        return t
    parts = t.split("```")
    if len(parts) >= 3:
        mid = parts[1].strip()
        if mid.lower().startswith("json"):
            mid = mid[4:].strip()
        return mid
    return t
def extract_first_json_object(text: str) -> str:
    t = strip_code_fences(text)
    if t.startswith("{") and t.endswith("}"):
        return t
    start = t.find("{")
    if start == -1:
        return t
    depth = 0
    for i in range(start, len(t)):
        ch = t[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return t[start:i+1]
    return t
def safe_json_load(text: str) -> dict:
    cleaned = extract_first_json_object(text)
    try:
        data = json.loads(cleaned)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}
def format_int(n: int) -> str:
    return f"{n:,}"
def parse_model_url(url: str) -> dict | None:
    if not url:
        return None
    m = re.search(r"clarifai\.com/([^/]+)/([^/]+)/models/([^/]+)/versions/([^/]+)", url)
    if m:
        return {
            "user_id": m.group(1),
            "app_id": m.group(2),
            "model_id": m.group(3),
            "version_id": m.group(4)
        }
    return None
def get_session(context: ContextTypes.DEFAULT_TYPE) -> dict:
    if SESSION_KEY not in context.user_data:
        context.user_data[SESSION_KEY] = {"photos": [], "created_at": now_utc_iso()}
    return context.user_data[SESSION_KEY]
def reset_session(context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop(SESSION_KEY, None)
def shorten(s: str, n: int = 300) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[:n] + "..."
async def send_document_with_retry(message, file_obj: BytesIO, caption: str, tries: int = 3):
    last = None
    for _ in range(tries):
        try:
            file_obj.seek(0)
            return await message.reply_document(InputFile(file_obj), caption=caption)
        except TimedOut as e:
            last = e
    raise last
def extract_invoice_with_vision(img_bytes: bytes) -> tuple[dict, str]:
    """
    استخراج مستقیم اطلاعات فاکتور از تصویر با GPT-4 Vision
    """
    if not ai_client:
        return {}, "AI client not available"
    b64_image = base64.b64encode(img_bytes).decode("utf-8")
    prompt = """
این تصویر یک فاکتور/رسید خرید آنلاین است.
لطفاً اطلاعات را به صورت JSON استخراج کن:
{
  "items": [
    {
      "name": "نام کامل محصول",
      "qty": عدد تعداد,
      "price_text": "قیمت به همان شکل نوشته شده"
    }
  ],
  "payment": {
    "items_total_text": "قیمت کالاها",
    "shipping_text": "هزینه ارسال", 
    "packing_text": "هزینه آماده سازی",
    "discount_text": "تخفیف کالاها",
    "payable_text": "مبلغ قابل پرداخت"
  }
}
⚠️ نکات بسیار مهم:
1. **تعداد (qty)**: در این فاکتورها، تعداد هر کالا با علامت ضربدر نمایش داده می‌شود:
   - به صورت "x4" یا "×۴" یا "X2" کنار تصویر کالا یا زیر آن
   - این عدد را دقیق بخوان! اگر x4 نوشته، یعنی qty=4
2. **قیمت**: قیمت نوشته شده، قیمت کل آن ردیف است (نه قیمت واحد)
3. در تصویر به دنبال:
   - تصویر کوچک محصول
   - عدد با x یا × کنارش (این تعداد است!)
   - قیمت روبروی آن
مثال: اگر می‌بینی "x4" کنار "سفید کننده دامستوس" و "۳۲۰,۴۰۰ تومان"، یعنی:
- qty = 4
- price_text = "۳۲۰,۴۰۰ تومان"
فقط JSON خروجی بده.
"""
    for attempt in range(RETRIES):
        try:
            response = ai_client.chat.completions.create(
                model=VISION_MODEL,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:image/jpeg;base64,{b64_image}"
                                }
                            }
                        ]
                    }
                ],
                max_tokens=MAX_TOKENS,
                temperature=0
            )
            raw = (response.choices[0].message.content or "").strip()
            log.info(f"Vision Response (attempt {attempt+1}):\n{raw[:800]}")
            if not raw:
                continue
            data = safe_json_load(raw)
            if data and data.get("items"):
                return data, ""
        except Exception as e:
            log.error(f"Vision attempt {attempt+1} failed: {e}")
            continue
    return {}, "Vision extraction failed"
def ocr_image_bytes(img_bytes: bytes) -> tuple[str, str]:
    try:
        channel = ClarifaiChannel.get_grpc_channel()
        stub = service_pb2_grpc.V2Stub(channel)
        metadata = (("authorization", "Key " + CLARIFAI_PAT),)
        parsed = parse_model_url(OCR_MODEL)
        if not parsed:
            return "", f"Invalid OCR_MODEL URL"
        userDataObject = resources_pb2.UserAppIDSet(
            user_id=parsed["user_id"],
            app_id=parsed["app_id"]
        )
        post_model_outputs_response = stub.PostModelOutputs(
            service_pb2.PostModelOutputsRequest(
                user_app_id=userDataObject,
                model_id=parsed["model_id"],
                version_id=parsed["version_id"],
                inputs=[
                    resources_pb2.Input(
                        data=resources_pb2.Data(
                            image=resources_pb2.Image(base64=img_bytes),
                            text=resources_pb2.Text(raw="Extract all text including quantities like x4, x2 and prices")
                        )
                    )
                ]
            ),
            metadata=metadata
        )
        if post_model_outputs_response.status.code != status_code_pb2.SUCCESS:
            return "", f"Clarifai error"
        output = post_model_outputs_response.outputs[0]
        texts = []
        for region in output.data.regions:
            if region.data.text.raw:
                texts.append(region.data.text.raw)
        if output.data.text.raw:
            texts.append(output.data.text.raw)
        return "\n".join(texts).strip(), ""
    except Exception as e:
        return "", f"OCR Exception: {e}"
def structure_invoice_from_text(ocr_text: str) -> tuple[dict, str]:
    if not ai_client:
        return {}, "AI client unavailable"
    prompt = f"""
از متن OCR زیر، JSON فاکتور بساز:
{{
  "items": [{{"name": "نام", "qty": تعداد, "price_text": "قیمت"}}],
  "payment": {{
    "items_total_text": "", "shipping_text": "", "packing_text": "",
    "discount_text": "", "payable_text": ""
  }}
}}
مهم: تعداد از الگوی x4, ×2, X3 بخوان. اگر x4 دیدی، qty=4 است!
متن OCR:
{ocr_text}
"""
    try:
        resp = ai_client.chat.completions.create(
            model=STRUCT_MODEL,
            messages=[{"role": "user", "content": prompt}],
            temperature=0,
            max_tokens=MAX_TOKENS,
        )
        raw = (resp.choices[0].message.content or "").strip()
        return safe_json_load(raw), ""
    except Exception as e:
        return {}, str(e)
def postprocess_invoice_dict(data: dict) -> dict:
    items_in = data.get("items", []) if isinstance(data, dict) else []
    pay_in = data.get("payment", {}) if isinstance(data, dict) else {}
    items_out = []
    for it in (items_in or []):
        if not isinstance(it, dict):
            continue
        name = str(it.get("name", "")).strip()
        if not name:
            continue
        qty_raw = it.get("qty", 1)
        qty = 1
        if isinstance(qty_raw, int):
            qty = qty_raw
        elif isinstance(qty_raw, (str, float)):
            try:
                s = normalize_digits(str(qty_raw))
                nums = re.findall(r'\d+', s)
                if nums:
                    qty = int(nums[0])
            except:
                qty = 1
        qty = max(1, min(qty, 100))  
        price_text = str(it.get("price_text", "")).strip()
        price_amount = extract_amount(price_text)
        items_out.append({
            "name": name,
            "qty": qty,
            "price_text": price_text,
            "price_amount": price_amount,
        })
    payment = {
        "items_total_text": str(pay_in.get("items_total_text", "")).strip() if isinstance(pay_in, dict) else "",
        "shipping_text": str(pay_in.get("shipping_text", "")).strip() if isinstance(pay_in, dict) else "",
        "packing_text": str(pay_in.get("packing_text", "")).strip() if isinstance(pay_in, dict) else "",
        "discount_text": str(pay_in.get("discount_text", "")).strip() if isinstance(pay_in, dict) else "",
        "payable_text": str(pay_in.get("payable_text", "")).strip() if isinstance(pay_in, dict) else "",
    }
    payment["payable_amount"] = extract_amount(payment["payable_text"])
    return {"items": items_out, "payment": payment}
def process_invoice_image(img_bytes: bytes) -> tuple[dict, str]:
    """
    پردازش تصویر فاکتور با روش ترکیبی:
    1. اول Vision مستقیم
    2. اگر نشد، OCR + Structure
    """
    log.info("Trying Vision extraction...")
    data, err = extract_invoice_with_vision(img_bytes)
    if data and data.get("items"):
        log.info(f"Vision succeeded: {len(data.get('items', []))} items")
        return postprocess_invoice_dict(data), ""
    log.info(f"Vision failed: {err}, trying OCR fallback...")
    ocr_text, ocr_err = ocr_image_bytes(img_bytes)
    if not ocr_text:
        return {}, f"OCR failed: {ocr_err}"
    log.info(f"OCR text:\n{ocr_text[:500]}")
    data, struct_err = structure_invoice_from_text(ocr_text)
    if not data:
        return {}, f"Structure failed: {struct_err}"
    return postprocess_invoice_dict(data), ""
def build_reports(all_results: list[dict]) -> tuple[str, str, int]:
    payable_sum = sum((r["payment"].get("payable_amount") or 0) for r in all_results)
    distinct_products = set()
    total_lines = 0
    total_qty = 0
    product_counts = {}
    product_price_text = {}
    for r in all_results:
        for it in r["items"]:
            nm = (it.get("name") or "").strip()
            if not nm:
                continue
            distinct_products.add(nm)
            total_lines += 1
            q = it.get("qty") or 1
            total_qty += q
            product_counts[nm] = product_counts.get(nm, 0) + q
            pt = (it.get("price_text") or "").strip()
            if pt:
                product_price_text[nm] = pt
    lines = []
    lines.append("گزارش خرید")
    lines.append("=" * 70)
    lines.append(f"تعداد تصاویر: {len(all_results)}")
    lines.append(f"تعداد محصولات (یونیک): {len(distinct_products)}")
    lines.append(f"تعداد ردیف کالا: {total_lines}")
    lines.append(f"تعداد کل اقلام (با احتساب qty): {total_qty}")
    lines.append("")
    if product_counts:
        lines.append("لیست محصولات:")
        for nm, cnt in sorted(product_counts.items(), key=lambda x: -x[1]):
            pr = product_price_text.get(nm, "-")
            lines.append(f"- {nm} | تعداد: {cnt} | قیمت: {pr}")
        lines.append("")
    for r in all_results:
        p = r["payment"]
        pay_amt = p.get("payable_amount")
        pay_txt = (p.get("payable_text") or "").strip()
        lines.append("-" * 70)
        lines.append(f"تصویر #{r['index']}")
        if r.get("error"):
            lines.append(f"هشدار: {shorten(r['error'], 300)}")
        lines.append(f"مبلغ قابل پرداخت: {pay_txt or '-'} ({format_int(pay_amt) if isinstance(pay_amt, int) else 'نامشخص'})")
        lines.append("")
        lines.append("جزئیات پرداخت:")
        lines.append(f"  قیمت کالاها: {p.get('items_total_text') or '-'}")
        lines.append(f"  هزینه ارسال: {p.get('shipping_text') or '-'}")
        lines.append(f"  هزینه آماده‌سازی: {p.get('packing_text') or '-'}")
        lines.append(f"  تخفیف کالاها: {p.get('discount_text') or '-'}")
        lines.append("")
        if r["items"]:
            lines.append("کالاها:")
            for it in r["items"]:
                nm = it.get("name", "نامشخص")
                qty = it.get("qty", 1)
                pr = it.get("price_text", "-")
                lines.append(f"  ✓ {nm}")
                lines.append(f"    تعداد: {qty} | قیمت: {pr}")
    lines.append("\n" + "=" * 70)
    lines.append(f"جمع کل: {format_int(payable_sum)} تومان")
    txt = "\n".join(lines)
    html_parts = []
    html_parts.append("""<!doctype html><html lang='fa' dir='rtl'><head><meta charset='utf-8'>
<meta name='viewport' content='width=device-width, initial-scale=1'>
<title>گزارش خرید</title>
<style>
body{font-family:Tahoma,sans-serif;margin:20px;color:#111;background:#f5f5f5;}
.container{max-width:800px;margin:0 auto;}
h1{font-size:22px;margin-bottom:15px;}
.summary{background:#fff;padding:15px;border-radius:10px;margin-bottom:20px;box-shadow:0 1px 3px rgba(0,0,0,0.1);}
.stat{display:inline-block;margin-left:20px;padding:8px 15px;background:#f0f0f0;border-radius:8px;}
.stat-label{font-size:12px;color:#666;}
.stat-value{font-size:18px;font-weight:bold;}
.card{background:#fff;border-radius:10px;padding:15px;margin-bottom:15px;box-shadow:0 1px 3px rgba(0,0,0,0.1);}
.card-title{font-weight:bold;margin-bottom:10px;padding-bottom:10px;border-bottom:1px solid #eee;}
table{width:100%;border-collapse:collapse;}
th,td{padding:10px;text-align:right;border-bottom:1px solid #f0f0f0;}
th{background:#fafafa;font-weight:normal;color:#666;}
.qty{background:#fef3c7;padding:3px 10px;border-radius:15px;font-weight:bold;}
.total{background:#111;color:#fff;padding:15px;border-radius:10px;text-align:center;font-size:18px;margin-top:20px;}
.payment-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin:10px 0;}
.payment-item{background:#f9f9f9;padding:10px;border-radius:8px;}
.payment-label{font-size:12px;color:#666;}
.payment-value{font-weight:bold;}
.error{color:#dc2626;font-size:13px;margin-top:5px;}
</style></head><body><div class='container'>""")
    html_parts.append("<h1>🧾 گزارش خرید</h1>")
    html_parts.append("<div class='summary'>")
    html_parts.append(f"<div class='stat'><div class='stat-label'>تصاویر</div><div class='stat-value'>{len(all_results)}</div></div>")
    html_parts.append(f"<div class='stat'><div class='stat-label'>محصولات</div><div class='stat-value'>{len(distinct_products)}</div></div>")
    html_parts.append(f"<div class='stat'><div class='stat-label'>تعداد کل</div><div class='stat-value'>{total_qty}</div></div>")
    html_parts.append("</div>")
    if product_counts:
        html_parts.append("<div class='card'><div class='card-title'>📦 لیست محصولات</div>")
        html_parts.append("<table><thead><tr><th>محصول</th><th>تعداد</th><th>قیمت</th></tr></thead><tbody>")
        for nm, cnt in sorted(product_counts.items(), key=lambda x: -x[1]):
            pr = html_escape(product_price_text.get(nm, "-"))
            html_parts.append(f"<tr><td>{html_escape(nm)}</td><td><span class='qty'>{cnt}</span></td><td>{pr}</td></tr>")
        html_parts.append("</tbody></table></div>")
    for r in all_results:
        p = r["payment"]
        pay_amt = p.get("payable_amount")
        html_parts.append(f"<div class='card'><div class='card-title'>تصویر #{r['index']}</div>")
        if r.get("error"):
            html_parts.append(f"<div class='error'>⚠️ {html_escape(shorten(r['error'], 200))}</div>")
        html_parts.append("<div class='payment-grid'>")
        html_parts.append(f"<div class='payment-item'><div class='payment-label'>قیمت کالاها</div><div class='payment-value'>{html_escape(p.get('items_total_text') or '-')}</div></div>")
        html_parts.append(f"<div class='payment-item'><div class='payment-label'>هزینه ارسال</div><div class='payment-value'>{html_escape(p.get('shipping_text') or '-')}</div></div>")
        html_parts.append(f"<div class='payment-item'><div class='payment-label'>آماده‌سازی</div><div class='payment-value'>{html_escape(p.get('packing_text') or '-')}</div></div>")
        html_parts.append(f"<div class='payment-item'><div class='payment-label'>تخفیف</div><div class='payment-value'>{html_escape(p.get('discount_text') or '-')}</div></div>")
        html_parts.append("</div>")
        html_parts.append(f"<div style='margin-top:10px;font-weight:bold;'>💰 قابل پرداخت: {html_escape(p.get('payable_text') or '-')}</div>")
        if r["items"]:
            html_parts.append("<table style='margin-top:15px;'><thead><tr><th>محصول</th><th>تعداد</th><th>قیمت</th></tr></thead><tbody>")
            for it in r["items"]:
                nm = html_escape(it.get("name", ""))
                qty = it.get("qty", 1)
                pr = html_escape(it.get("price_text", "-"))
                html_parts.append(f"<tr><td>{nm}</td><td><span class='qty'>{qty}</span></td><td>{pr}</td></tr>")
            html_parts.append("</tbody></table>")
        html_parts.append("</div>")
    html_parts.append(f"<div class='total'>جمع کل: {format_int(payable_sum)} تومان</div>")
    html_parts.append("</div></body></html>")
    return "".join(html_parts), txt, payable_sum
def zip_html(html_report: str) -> BytesIO:
    html_bytes = html_report.encode("utf-8")
    zip_buf = BytesIO()
    with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        z.writestr("report.html", html_bytes)
    zip_buf.seek(0)
    zip_buf.name = "report_html.zip"
    return zip_buf
def generate_history_report(user_id: int) -> tuple[str, int]:
    invoices = get_user_invoices(user_id)
    if not invoices:
        return "", 0
    total_payable_sum = 0
    total_items_count = 0
    product_stats = {}
    for inv in invoices:
        p = inv.get("payment", {})
        amt = p.get("payable_amount")
        if isinstance(amt, int):
            total_payable_sum += amt
        for it in inv.get("items", []):
            nm = (it.get("name") or "").strip()
            qty = it.get("qty") or 1
            total_items_count += qty
            if nm not in product_stats:
                product_stats[nm] = {"qty": 0, "count": 0}
            product_stats[nm]["qty"] += qty
            product_stats[nm]["count"] += 1
    html = f"""<!doctype html><html lang='fa' dir='rtl'><head><meta charset='utf-8'>
<title>تاریخچه</title>
<style>body{{font-family:Tahoma;margin:20px;}}table{{width:100%;border-collapse:collapse;}}th,td{{padding:10px;border:1px solid #ddd;text-align:right;}}</style>
</head><body>
<h1>تاریخچه خرید</h1>
<p>تعداد فاکتورها: {len(invoices)} | مجموع: {format_int(total_payable_sum)} تومان | تعداد اقلام: {total_items_count}</p>
<table><tr><th>محصول</th><th>تعداد کل</th><th>دفعات</th></tr>"""
    for nm, stats in sorted(product_stats.items(), key=lambda x: -x[1]["qty"]):
        html += f"<tr><td>{html_escape(nm)}</td><td>{stats['qty']}</td><td>{stats['count']}</td></tr>"
    html += "</table></body></html>"
    return html, total_payable_sum
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    reset_session(context)
    await update.message.reply_text(
        "سلام 👋\n\n"
        "عکس فاکتور بفرست، من اطلاعات رو استخراج می‌کنم.\n\n"
        "📸 چند عکس بفرست\n"
        "✅ بعد /done بزن\n"
        "📊 تاریخچه: /history\n"
        "🔄 شروع مجدد: /reset"
    )
async def reset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    reset_session(context)
    await update.message.reply_text("✓ پاک شد. عکس جدید بفرست.")
async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    session = get_session(context)
    n = len(session.get("photos", []))
    await update.message.reply_text(f"📌 عکس‌ها: {n}\n\nبرای پردازش: /done")
async def history_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    html, total_pay = generate_history_report(user_id)
    if not html:
        await update.message.reply_text("تاریخچه خالی است.")
        return
    zip_buf = zip_html(html)
    await update.message.reply_document(
        document=InputFile(zip_buf),
        caption=f"📊 تاریخچه - مجموع: {format_int(total_pay)} تومان"
    )
async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    session = get_session(context)
    msg = update.effective_message
    session["photos"].append({"file_id": msg.photo[-1].file_id, "ts": now_utc_iso()})
    await msg.reply_text(f"✅ عکس {len(session['photos'])} ذخیره شد\n\nپایان: /done")
async def done_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    session = get_session(context)
    photos = session.get("photos", [])
    if not photos:
        await update.message.reply_text("عکسی نیست! اول عکس بفرست.")
        return
    status_msg = await update.message.reply_text(f"⏳ در حال پردازش {len(photos)} عکس...")
    all_results = []
    for idx, p in enumerate(photos, start=1):
        try:
            await status_msg.edit_text(f"⏳ پردازش عکس {idx} از {len(photos)}...")
            tg_file = await context.bot.get_file(p["file_id"])
            file_bytes = await tg_file.download_as_bytearray()
            img_bytes = bytes(file_bytes)
            out, err = process_invoice_image(img_bytes)
            if not out or not out.get("items"):
                all_results.append({
                    "index": idx,
                    "items": [],
                    "payment": {"payable_text": "", "payable_amount": 0},
                    "error": err or "استخراج ناموفق"
                })
            else:
                final = {"index": idx, "items": out["items"], "payment": out["payment"]}
                if not out["payment"].get("payable_text"):
                    final["error"] = "مبلغ پرداخت پیدا نشد"
                all_results.append(final)
        except Exception as e:
            log.exception(f"Error processing image {idx}")
            all_results.append({
                "index": idx,
                "items": [],
                "payment": {"payable_text": "", "payable_amount": 0},
                "error": str(e)
            })
    await status_msg.delete()
    html_report, txt_report, payable_sum = build_reports(all_results)
    summary_lines = ["📋 **نتیجه پردازش:**\n"]
    for r in all_results:
        items_count = len(r["items"])
        total_qty = sum(it.get("qty", 1) for it in r["items"])
        pay = r["payment"].get("payable_amount")
        pay_str = format_int(pay) if pay else "؟"
        if items_count > 0:
            summary_lines.append(f"✅ تصویر {r['index']}: {items_count} محصول، {total_qty} عدد، {pay_str} تومان")
        else:
            summary_lines.append(f"❌ تصویر {r['index']}: استخراج ناموفق")
    summary_lines.append(f"\n💰 **جمع کل: {format_int(payable_sum)} تومان**")
    await update.message.reply_text("\n".join(summary_lines), parse_mode=ParseMode.MARKDOWN)
    zip_buf = zip_html(html_report)
    txt_buf = BytesIO(txt_report.encode("utf-8"))
    txt_buf.name = "report.txt"
    await send_document_with_retry(update.message, zip_buf, "گزارش HTML")
    await send_document_with_retry(update.message, txt_buf, "گزارش TXT")
    context.user_data["pending_save"] = all_results
    keyboard = [[InlineKeyboardButton("💾 ذخیره در تاریخچه", callback_data="save_report")]]
    await update.message.reply_text("ذخیره در تاریخچه؟", reply_markup=InlineKeyboardMarkup(keyboard))
    context.user_data[SESSION_KEY]["photos"] = []
async def save_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "save_report":
        pending = context.user_data.get("pending_save")
        if not pending:
            await query.edit_message_text("⚠️ منقضی شده")
            return
        try:
            save_invoices(query.from_user.id, pending)
            context.user_data.pop("pending_save", None)
            await query.edit_message_text("✅ ذخیره شد!")
        except Exception as e:
            log.error(f"Save error: {e}")
            await query.edit_message_text("❌ خطا")
async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("عکس فاکتور بفرست، بعد /done بزن.")
async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.exception("Error: %s", context.error)
def main():
    init_db()
    request = HTTPXRequest(
        connect_timeout=30,
        read_timeout=300,
        write_timeout=300,
        pool_timeout=30,
    )
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).request(request).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("reset", reset_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("history", history_cmd))
    app.add_handler(CommandHandler("done", done_cmd))
    app.add_handler(CallbackQueryHandler(save_callback))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_error_handler(on_error)
    log.info("Bot starting...")
    app.run_polling()
if __name__ == "__main__":
    main()