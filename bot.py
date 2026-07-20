import logging
import sqlite3
import io
import json
import urllib.request
from datetime import datetime
from tefas import Crawler

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.dates as mdates

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton, InputFile
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pytz import timezone

BOT_TOKEN = "8003912716:AAGiljYUpL0_R_yD7nkfkSz5pfheXcLou2E"

logging.basicConfig(level=logging.INFO)

HIDE_TOTAL_MAP = {}

def parse_number(val_str: str) -> float:
    val_str = val_str.strip()
    if "." in val_str and "," in val_str:
        val_str = val_str.replace(".", "").replace(",", ".")
    elif "." in val_str and "," not in val_str:
        parts = val_str.split(".")
        if len(parts[-1]) == 3:
            val_str = val_str.replace(".", "")
        else:
            val_str = val_str
    elif "," in val_str and "." not in val_str:
        val_str = val_str.replace(",", ".")
    return float(val_str)

def init_db():
    conn = sqlite3.connect("portfolio.db")
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS portfolio (
            user_id INTEGER,
            fund_code TEXT,
            quantity REAL,
            avg_cost REAL DEFAULT 0.0,
            PRIMARY KEY (user_id, fund_code)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_cash (
            user_id INTEGER PRIMARY KEY,
            cash_amount REAL DEFAULT 0.0
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_settings (
            user_id INTEGER PRIMARY KEY,
            notifications_enabled INTEGER DEFAULT 1,
            daily_report_enabled INTEGER DEFAULT 1
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS portfolio_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            total_value REAL,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS last_prices (
            fund_code TEXT PRIMARY KEY,
            last_price REAL,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    conn.close()

def get_tefas_data(fund_code):
    try:
        crawler = Crawler()
        today = datetime.now().strftime("%Y-%m-%d")
        df = crawler.fetch(start=today, name=fund_code.upper())
        if not df.empty:
            latest = df.iloc[-1]
            return float(latest["price"]), float(latest.get("rate", 0.0))
    except Exception as e:
        logging.error(f"TEFAS hatası ({fund_code}): {e}")
    return None, None

def get_usd_rate():
    try:
        url = "https://open.er-api.com/v6/latest/USD"
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=5) as response:
            data = json.loads(response.read().decode())
            return float(data['rates']['TRY'])
    except Exception as e:
        return None

def get_user_cash(user_id):
    conn = sqlite3.connect("portfolio.db")
    cursor = conn.cursor()
    cursor.execute("SELECT cash_amount FROM user_cash WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()
    conn.close()
    return row[0] if row else 0.0

def set_user_cash(user_id, amount):
    conn = sqlite3.connect("portfolio.db")
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO user_cash (user_id, cash_amount) VALUES (?, ?)
        ON CONFLICT(user_id) DO UPDATE SET cash_amount = excluded.cash_amount
    """, (user_id, amount))
    conn.commit()
    conn.close()

def get_user_settings(user_id):
    conn = sqlite3.connect("portfolio.db")
    cursor = conn.cursor()
    cursor.execute("SELECT notifications_enabled, daily_report_enabled FROM user_settings WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()
    conn.close()
    if row:
        return bool(row[0]), bool(row[1])
    return True, True

def set_notification_setting(user_id, notif_enabled: bool = None, daily_enabled: bool = None):
    conn = sqlite3.connect("portfolio.db")
    cursor = conn.cursor()
    curr_notif, curr_daily = get_user_settings(user_id)
    new_notif = (1 if notif_enabled else 0) if notif_enabled is not None else (1 if curr_notif else 0)
    new_daily = (1 if daily_enabled else 0) if daily_enabled is not None else (1 if curr_daily else 0)
    cursor.execute("""
        INSERT INTO user_settings (user_id, notifications_enabled, daily_report_enabled) VALUES (?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET 
            notifications_enabled = excluded.notifications_enabled,
            daily_report_enabled = excluded.daily_report_enabled
    """, (user_id, new_notif, new_daily))
    conn.commit()
    conn.close()

def record_portfolio_history(user_id, total_value):
    if total_value <= 0: return
    conn = sqlite3.connect("portfolio.db")
    cursor = conn.cursor()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cursor.execute("INSERT INTO portfolio_history (user_id, total_value, timestamp) VALUES (?, ?, ?)", (user_id, total_value, now_str))
    conn.commit()
    conn.close()

def persistent_bottom_keyboard(hide_total=False):
    toggle_label = "👁️ Tutarları Göster" if hide_total else "🙈 Tutarları Gizle"
    keyboard = [
        [KeyboardButton("📊 Portföyüm"), KeyboardButton("📈 Performans Grafiği")],
        [KeyboardButton(toggle_label), KeyboardButton("💵 Nakit Durumu")],
        [KeyboardButton("🔔 Bildirim Ayarları"), KeyboardButton("⚙️ Nasıl Kullanılır?")]
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)

def inline_portfolio_actions(hide_total=False):
    toggle_text = "👁️ Göster" if hide_total else "🙈 Gizle"
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🔄 Yenile", callback_data="btn_portfoy"),
        InlineKeyboardButton(f"🔒 {toggle_text}", callback_data="btn_toggle_hide"),
        InlineKeyboardButton("📈 Grafik", callback_data="btn_export_img")
    ]])

def inline_notification_actions(notif_enabled: bool, daily_enabled: bool):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔴 Fiyat Alarmları: Kapalı" if notif_enabled else "🟢 Fiyat Alarmları: Açık", callback_data="toggle_notif")],
        [InlineKeyboardButton("🔴 Günlük Özet Raporu: Kapalı" if daily_enabled else "🟢 Günlük Özet Raporu: Açık", callback_data="toggle_daily")]
    ])

async def render_portfolio(user_id):
    conn = sqlite3.connect("portfolio.db")
    cursor = conn.cursor()
    cursor.execute("SELECT fund_code, quantity, avg_cost FROM portfolio WHERE user_id = ?", (user_id,))
    user_funds = cursor.fetchall()
    conn.close()
    cash_amount = get_user_cash(user_id)
    hide_total = HIDE_TOTAL_MAP.get(user_id, False)
    usd_rate = get_usd_rate()
    
    total_value = cash_amount
    total_fund_cost = 0.0
    total_fund_val = 0.0
    report_lines = []

    if cash_amount > 0:
        cash_disp = "`**** TL`" if hide_total else f"`₺{cash_amount:,.2f}`"
        report_lines.append(f"💵 *NAKİT BAKIYE*\n└ *Tutar:* {cash_disp}")

    for fund_code, qty, avg_cost in user_funds:
        price, rate = get_tefas_data(fund_code)
        if price:
            val = price * qty
            total_value += val
            total_fund_val += val
            total_fund_cost += (avg_cost if avg_cost > 0 else price) * qty
            qty_disp = "`**** Adet`" if hide_total else f"`{qty:,.2f} Adet`"
            val_display = "`**** TL`" if hide_total else f"`₺{val:,.2f}`"
            
            pnl_line = ""
            if avg_cost > 0:
                pnl = val - (avg_cost * qty)
                pnl_pct = ((price - avg_cost) / avg_cost) * 100
                pnl_tl_disp = "`**** TL`" if hide_total else f"₺{pnl:,.2f}"
                pnl_line = f"├ Kar/Zarar: *{pnl_tl_disp}* (%{pnl_pct:.2f} {'🟢' if pnl>=0 else '🔴'})\n"

            report_lines.append(f"📌 *{fund_code}* — {qty_disp}\n├ Fiyat: `₺{price:.6f}` ({'+%' if rate>=0 else '-%'}{abs(rate):.2f} {'🟢' if rate>=0 else '🔴'})\n" + pnl_line + f"└ *Toplam:* {val_display}")

    if total_value > 0: record_portfolio_history(user_id, total_value)
    
    tot_pnl_str = ""
    if total_fund_cost > 0:
        tot_pnl = total_fund_val - total_fund_cost
        tot_pnl_pct = ((total_fund_val - total_fund_cost) / total_fund_cost) * 100
        tot_pnl_tl_disp = "`**** TL`" if hide_total else f"`{'+' if tot_pnl>=0 else ''}₺{tot_pnl:,.2f}`"
        tot_pnl_str = f"\n📈 *Net Kar/Zarar:* {tot_pnl_tl_disp} (*%{tot_pnl_pct:.2f}* {'🟢' if tot_pnl>=0 else '🔴'})"

    header = f"💼 *PORTFÖY DEĞERİ:* `[GİZLENDİ]`" if hide_total else f"💼 *PORTFÖY DEĞERİ:* `₺{total_value:,.2f}`"
    return f"📊 *PORTFÖY PERFORMANS RAPORU*\n🕒 _{datetime.now().strftime('%H:%M | %d.%m.%Y')}_\n───────────────────────────\n\n" + "\n\n".join(report_lines) + f"\n\n───────────────────────────\n{header}{tot_pnl_str}", inline_portfolio_actions(hide_total)

async def generate_portfolio_chart(user_id):
    conn = sqlite3.connect("portfolio.db")
    cursor = conn.cursor()
    cursor.execute("SELECT fund_code, quantity FROM portfolio WHERE user_id = ?", (user_id,))
    user_funds = cursor.fetchall()
    cursor.execute("SELECT total_value, timestamp FROM portfolio_history WHERE user_id = ? ORDER BY timestamp ASC", (user_id,))
    history_data = cursor.fetchall()
    conn.close()
    cash_amount = get_user_cash(user_id)
    if not user_funds and cash_amount <= 0: return None
    labels, values = [], []
    if cash_amount > 0: labels.append("NAKİT"); values.append(cash_amount)
    for fund_code, qty in user_funds:
        price, _ = get_tefas_data(fund_code)
        if price: labels.append(fund_code); values.append(price * qty)
    if not values: return None
    
    plt.style.use('dark_background')
    fig = plt.figure(figsize=(10, 11), facecolor='#0d1117')
    grid = fig.add_gridspec(2, 1, height_ratios=[1.2, 1], hspace=0.35)
    ax1, ax2 = fig.add_subplot(grid[0]), fig.add_subplot(grid[1])
    ax1.set_facecolor('#161b22'); ax2.set_facecolor('#161b22')
    
    if history_data and len(history_data) > 1:
        dates = [datetime.strptime(row[1], "%Y-%m-%d %H:%M:%S") for row in history_data]
        history_vals = [row[0] for row in history_data]
        ax1.plot(dates, history_vals, color='#58a6ff', linewidth=2.8); ax1.fill_between(dates, history_vals, min(history_vals)*0.995, color='#1f6feb', alpha=0.25)
        ax1.xaxis.set_major_formatter(mdates.DateFormatter('%d/%m %H:%M'))
    
    ax2.pie(values, labels=labels, autopct='%1.1f%%', startangle=140, wedgeprops=dict(width=0.42, edgecolor='#161b22', linewidth=3))
    buf = io.BytesIO()
    plt.savefig(buf, format='png', bbox_inches='tight', facecolor=fig.get_facecolor(), dpi=180)
    buf.seek(0); plt.close()
    return buf

async def send_daily_summary(app):
    conn = sqlite3.connect("portfolio.db")
    cursor = conn.cursor()
    cursor.execute("SELECT DISTINCT user_id FROM portfolio UNION SELECT user_id FROM user_cash WHERE cash_amount > 0")
    users = [row[0] for row in cursor.fetchall()]
    conn.close()
    for user_id in users:
        if get_user_settings(user_id)[1]:
            text, inline_kb = await render_portfolio(user_id)
            await app.bot.send_message(chat_id=user_id, text="🌅 *GÜN SONU PORTFÖY ÖZETİ*\n" + text, parse_mode="Markdown", reply_markup=inline_kb)

async def check_price_surges_and_alerts(app):
    conn = sqlite3.connect("portfolio.db")
    cursor = conn.cursor()
    cursor.execute("SELECT DISTINCT fund_code FROM portfolio")
    funds = [row[0] for row in cursor.fetchall()]
    for fund_code in funds:
        price, rate = get_tefas_data(fund_code)
        if not price: continue
        cursor.execute("SELECT last_price FROM last_prices WHERE fund_code = ?", (fund_code,))
        row = cursor.fetchone()
        if row and row[0] > 0 and price != row[0]:
            change_pct = ((price - row[0]) / row[0]) * 100
            for user_id, qty in cursor.execute("SELECT user_id, quantity FROM portfolio WHERE fund_code = ?", (fund_code,)).fetchall():
                if get_user_settings(user_id)[0]:
                    diff_tl = (price - row[0]) * qty
                    await app.bot.send_message(chat_id=user_id, text=f"{'🚀' if change_pct>0 else '🔻'} *{fund_code}* fiyatı *%{change_pct:.2f}* değişti!\n├ Değişim: `{'+' if diff_tl>=0 else ''}₺{diff_tl:,.2f}`", parse_mode="Markdown")
        cursor.execute("INSERT OR REPLACE INTO last_prices (fund_code, last_price, updated_at) VALUES (?, ?, ?)", (fund_code, price, datetime.now()))
    conn.commit(); conn.close()

async def start(update, context):
    user_id = update.effective_user.id
    await (update.message.reply_text if update.message else update.callback_query.edit_message_text)("👋 *HOŞ GELDİNİZ!*\n\nTEFAS Fon Portföyünüzü ve nakit akışınızı gerçek zamanlı takip edebilir, finansal grafikler üretebilirsiniz.", parse_mode="Markdown", reply_markup=persistent_bottom_keyboard(HIDE_TOTAL_MAP.get(user_id, False)))

async def portfoy_handler(update, context):
    user_id = update.effective_user.id
    text, reply_markup = await render_portfolio(user_id)
    if update.message: await update.message.reply_text(text, parse_mode="Markdown", reply_markup=reply_markup)
    else: await update.callback_query.edit_message_text(text, parse_mode="Markdown", reply_markup=reply_markup)

async def grafik_handler(update, context):
    user_id = update.effective_user.id
    msg = await (update.message.reply_text if update.message else update.callback_query.message.reply_text)("🎨 Grafik hazırlanıyor...")
    chart_buf = await generate_portfolio_chart(user_id)
    if chart_buf: await context.bot.send_photo(chat_id=user_id, photo=InputFile(chart_buf, filename="chart.png"), caption="📈 *Varlık Analizi*", parse_mode="Markdown"); await msg.delete()
    else: await msg.edit_text("📂 Grafiğin çizilmesi için portföyünüzde en az bir varlık bulunmalıdır.")

async def toggle_hide_handler(update, context):
    user_id = update.effective_user.id
    HIDE_TOTAL_MAP[user_id] = not HIDE_TOTAL_MAP.get(user_id, False)
    text, reply_markup = await render_portfolio(user_id)
    if update.callback_query: await update.callback_query.edit_message_text(text, parse_mode="Markdown", reply_markup=reply_markup)
    else: await update.message.reply_text("✅ Görünürlük ayarı değiştirildi.", reply_markup=persistent_bottom_keyboard(HIDE_TOTAL_MAP[user_id]))

async def bildirim_ayarlari_handler(update, context):
    user_id = update.effective_user.id
    notif, daily = get_user_settings(user_id)
    text = f"🔔 *BİLDİRİM AYARLARI*\n├ Alarmlar: {'🟢 AÇIK' if notif else '🔴 KAPALI'}\n└ Günlük Özet: {'🟢 AÇIK' if daily else '🔴 KAPALI'}"
    if update.callback_query: await update.callback_query.edit_message_text(text, parse_mode="Markdown", reply_markup=inline_notification_actions(notif, daily))
    else: await update.message.reply_text(text, parse_mode="Markdown", reply_markup=inline_notification_actions(notif, daily))

async def nakit_handler(update, context):
    user_id = update.effective_user.id
    if context.args:
        set_user_cash(user_id, parse_number(context.args[0]))
        await update.message.reply_text("✅ Nakit güncellendi.")
    else: await update.message.reply_text(f"💵 Mevcut Nakit: `₺{get_user_cash(user_id):,.2f}`", parse_mode="Markdown")

async def help_handler(update, context):
    await update.message.reply_text("📖 *KOMUTLAR*\n/ekle <KOD> <ADET> [MALİYET]\n/nakit <TUTAR>\n/sil <KOD>", parse_mode="Markdown")

async def ekle_komut(update, context):
    user_id = update.effective_user.id
    fund_code, qty = context.args[0].upper(), parse_number(context.args[1])
    cost = parse_number(context.args[2]) if len(context.args) > 2 else 0.0
    conn = sqlite3.connect("portfolio.db")
    cursor = conn.cursor()
    cursor.execute("INSERT OR REPLACE INTO portfolio (user_id, fund_code, quantity, avg_cost) VALUES (?, ?, ?, ?)", (user_id, fund_code, qty, cost))
    conn.commit(); conn.close()
    await update.message.reply_text(f"✅ *{fund_code}* kaydedildi.", parse_mode="Markdown")

async def sil_komut(update, context):
    conn = sqlite3.connect("portfolio.db")
    cursor = conn.cursor()
    cursor.execute("DELETE FROM portfolio WHERE user_id = ? AND fund_code = ?", (update.effective_user.id, context.args[0].upper()))
    conn.commit(); conn.close()
    await update.message.reply_text("🗑️ Fon silindi.")

async def text_button_router(update, context):
    text = update.message.text
    if text == "📊 Portföyüm": await portfoy_handler(update, context)
    elif text == "📈 Performans Grafiği": await grafik_handler(update, context)
    elif text in ["🙈 Tutarları Gizle", "👁️ Tutarları Göster"]: await toggle_hide_handler(update, context)
    elif text == "💵 Nakit Durumu": await nakit_handler(update, context)
    elif text == "🔔 Bildirim Ayarları": await bildirim_ayarlari_handler(update, context)
    elif text == "⚙️ Nasıl Kullanılır?": await help_handler(update, context)

async def button_callback(update, context):
    query = update.callback_query
    await query.answer()
    data = query.data
    if data == "btn_portfoy": await portfoy_handler(update, context)
    elif data == "btn_export_img": await grafik_handler(update, context)
    elif data == "btn_toggle_hide": await toggle_hide_handler(update, context)
    elif data == "toggle_notif": notif, daily = get_user_settings(query.from_user.id); set_notification_setting(query.from_user.id, notif_enabled=not notif); await bildirim_ayarlari_handler(update, context)
    elif data == "toggle_daily": notif, daily = get_user_settings(query.from_user.id); set_notification_setting(query.from_user.id, daily_enabled=not daily); await bildirim_ayarlari_handler(update, context)

if __name__ == "__main__":
    init_db()
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handlers([CommandHandler("start", start), CommandHandler("portfoy", portfoy_handler), CommandHandler("ekle", ekle_komut), CommandHandler("nakit", nakit_handler), CommandHandler("sil", sil_komut), CommandHandler("grafik", grafik_handler), MessageHandler(filters.TEXT & ~filters.COMMAND, text_button_router), CallbackQueryHandler(button_callback)])
    
    scheduler = AsyncIOScheduler(timezone=timezone('Europe/Istanbul'))
    scheduler.add_job(check_price_surges_and_alerts, 'interval', minutes=5, args=[app])
    scheduler.add_job(send_daily_summary, 'cron', day_of_week='mon-fri', hour=18, minute=30, args=[app])
    scheduler.start()
    app.run_polling()
