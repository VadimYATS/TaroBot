import os
import asyncio
import logging
import json
import requests
from aiogram import Bot, Dispatcher, types, F
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import ReplyKeyboardBuilder, InlineKeyboardBuilder
from aiogram.filters import CommandStart, Command
from aiogram.enums import ContentType, ParseMode
from aiogram.types import WebAppInfo
from yookassa import Payment, Configuration
from datetime import date, datetime, timedelta

import gspread
from oauth2client.service_account import ServiceAccountCredentials

# -------- ЛОГИ --------
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

# -------- КОНФИГ ИЗ ОКРУЖЕНИЯ --------
TOKEN = os.getenv("BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
BOT_USERNAME = os.getenv("BOT_USERNAME", "your_bot_username")  # без @

# OpenRouter
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "YOUR_OPENROUTER_API_KEY")
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "openai/gpt-4o")

# ЮKassa
YOOKASSA_ACCOUNT_ID = os.getenv("YOOKASSA_ACCOUNT_ID", "YOUR_YOOKASSA_ACCOUNT_ID")
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "YOUR_YOOKASSA_SECRET_KEY")

# Google Sheets
CREDENTIALS_FILE = os.getenv("GOOGLE_CREDS_FILE", "credentials.json")
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID", "YOUR_SPREADSHEET_ID")

# Веб-приложение для выбора карт (если используете мини-апп)
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://example.com/tarot-picker")

# Промокоды
VALID_PROMOCODE = os.getenv("VALID_PROMOCODE", "tarotaro")
PROMO_TARO = os.getenv("PROMO_TARO", "#taro")

# Поддержка
SUPPORT_TG = os.getenv("SUPPORT_TG", "@your_support")

# Цены
PRICES = {
    "3 расклада - 99₽": {"price": float(os.getenv("PRICE_3", "99.00")), "reads": 3},
    "10 раскладов - 199₽": {"price": float(os.getenv("PRICE_10", "199.00")), "reads": 10},
    "Безлимит на месяц - 299₽": {"price": float(os.getenv("PRICE_UNL", "299.00")), "reads": "unlimited"},
}

# -------- ИНИЦИАЛИЗАЦИЯ SDK --------
Configuration.account_id = YOOKASSA_ACCOUNT_ID
Configuration.secret_key = YOOKASSA_SECRET_KEY

scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
credentials = ServiceAccountCredentials.from_json_keyfile_name(CREDENTIALS_FILE, scope)
gc = gspread.authorize(credentials)
sheet = gc.open_by_key(SPREADSHEET_ID).sheet1

bot = Bot(TOKEN)
dp = Dispatcher()

# -------- FSM --------
class FeedbackStates(StatesGroup):
    waiting_for_feedback = State()
    confirm_feedback = State()

class PromoState(StatesGroup):
    waiting_for_promo = State()
    waiting_for_promo_start = State()

# -------- ПРОМПТ --------
PROMPT = """Роль - таролог дающий расклады и отвечающий на вопрос пользователя...
в ответе должны быть ТОЛЬКО РУССКИЕ символы и не используй лишние символы вида #@*
Если пользователь присла пустой вопрос, либо нескразное выражение, не похожее на вопрос - отправляй на это "Переформулируйте вопрос"
"""

# -------- ДАННЫЕ --------
user_queries = {}
user_reads = {}          # {user_id: {"total": X|"unlimited", "used": Y}}
user_free_reads = {}     # {user_id: "YYYY-MM-DD"}
reminder_tasks = {}      # {user_id: asyncio.Task}
user_payments = {}
used_promocodes = set()
used_promocodes_taro = set()

# -------- AI --------
async def get_ai_response(prompt: str) -> str:
    try:
        resp = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {OPENROUTER_API_KEY}",
                "Content-Type": "application/json",
                "HTTP-Referer": f"https://t.me/{BOT_USERNAME}",
                "X-Title": "Tarot Bot"
            },
            json={"model": OPENROUTER_MODEL, "messages": [{"role": "user", "content": prompt}]},
            timeout=30
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("choices"):
            return data["choices"][0]["message"]["content"]
        return "Не удалось получить ответ от нейросети. Пожалуйста, попробуйте позже."
    except Exception as e:
        logger.error(f"OpenRouter API error: {e}")
        return "Произошла ошибка при обработке запроса. Пожалуйста, попробуйте позже."

# -------- UI КЛАВИАТУРЫ --------
def create_start_keyboard() -> types.ReplyKeyboardMarkup:
    kb = ReplyKeyboardBuilder()
    kb.button(text="🔮 Задать вопрос")
    kb.adjust(1)
    return kb.as_markup(resize_keyboard=True)

def create_main_menu() -> types.ReplyKeyboardMarkup:
    kb = ReplyKeyboardBuilder()
    kb.button(text="🔮 Задать вопрос")
    kb.button(text="💰 Купить расклады")
    kb.adjust(1)
    return kb.as_markup(resize_keyboard=True)

def buy_only_keyboard():
    kb = ReplyKeyboardBuilder()
    kb.button(text="💰 Купить расклады")
    kb.adjust(1)
    return kb.as_markup(resize_keyboard=True)

def create_feedback_confirmation_keyboard():
    kb = ReplyKeyboardBuilder()
    kb.button(text="📤 Отправить отзыв")
    kb.button(text="❌ Отменить")
    kb.adjust(2)
    return kb.as_markup(resize_keyboard=True)

# -------- SHEETS --------
async def save_feedback_to_google_sheet(user_id: int, username: str, feedback_text: str):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sheet.append_row([str(user_id), username, feedback_text, now])

# -------- PAYMENTS --------
async def create_payment(user_id: int, amount: float, package_name: str) -> str:
    try:
        payment = Payment.create({
            "amount": {"value": f"{amount:.2f}", "currency": "RUB"},
            "confirmation": {"type": "redirect", "return_url": f"https://t.me/{BOT_USERNAME}?start=payment_{user_id}_{package_name}"},
            "capture": True,
            "description": f"Покупка пакета раскладов: {package_name}",
            "receipt": {
                "customer": {"email": "user@example.com"},  # при необходимости замените на реальный email
                "items": [{
                    "description": f"Пакет раскладов: {package_name}",
                    "quantity": 1.0,
                    "amount": {"value": f"{amount:.2f}", "currency": "RUB"},
                    "vat_code": 1, "payment_mode": "full_prepayment", "payment_subject": "service"
                }]
            },
            "metadata": {"user_id": user_id, "package": package_name}
        })
        user_payments[user_id] = {"payment_id": payment.id, "package_name": package_name}
        return payment.confirmation.confirmation_url
    except Exception as e:
        logger.error(f"Payment error: {e}")
        raise

async def grant_reads(user_id: int, package_name: str):
    package = PRICES[package_name]
    if package["reads"] == "unlimited":
        user_reads[user_id] = {"total": "unlimited", "used": 0}
    else:
        if user_id in user_reads:
            user_reads[user_id]["total"] += package["reads"]
        else:
            user_reads[user_id] = {"total": package["reads"], "used": 0}

# -------- ДОСТУПЫ/ЛИМИТЫ --------
async def check_reads_available(user_id: int) -> bool:
    if user_id in user_reads:
        if user_reads[user_id]["total"] == "unlimited":
            return True
        return user_reads[user_id]["used"] < user_reads[user_id]["total"]
    current_date = date.today().isoformat()
    return user_free_reads.get(user_id) != current_date

async def send_reminder(user_id: int):
    try:
        await bot.send_message(user_id, "🌪️ Вам открылся 1 бесплатный расклад\nЗадайте свой вопрос на сегодня ✨⤵️", reply_markup=create_main_menu())
        if user_id in reminder_tasks:
            reminder_tasks[user_id].cancel()
        reminder_tasks[user_id] = asyncio.create_task(schedule_reminder(user_id))
    except Exception as e:
        logger.error(f"Error sending reminder to {user_id}: {e}")

async def send_question_reminder(user_id: int):
    await asyncio.sleep(15)
    try:
        await bot.send_message(
            user_id,
            "👁️ Есть ли у тебя ещё вопросы к картам?\n\nПриобрети расклады и продолжи получать важные ответы 👇🏻",
            reply_markup=create_main_menu()
        )
    except Exception as e:
        logger.error(f"Ошибка отправки напоминания: {e}")

async def schedule_reminder(user_id: int):
    await asyncio.sleep(24 * 60 * 60)
    await send_reminder(user_id)

async def increment_reads_used(user_id: int):
    if user_id in user_reads and user_reads[user_id]["total"] != "unlimited":
        user_reads[user_id]["used"] += 1
    else:
        user_free_reads[user_id] = date.today().isoformat()
        if user_id in reminder_tasks:
            reminder_tasks[user_id].cancel()
        reminder_tasks[user_id] = asyncio.create_task(schedule_reminder(user_id))

async def restore_reminders():
    # простая перерегистрация напоминаний (без хранения точного времени)
    for user_id, last_date in user_free_reads.items():
        try:
            reminder_tasks[user_id] = asyncio.create_task(schedule_reminder(user_id))
        except Exception as e:
            logger.error(f"restore_reminders error for {user_id}: {e}")

# -------- FEEDBACK --------
@dp.message(Command("feedback"))
async def feedback_start(message: types.Message, state: FSMContext):
    await state.set_state(FeedbackStates.waiting_for_feedback)
    await message.answer("💭 Напишите ваш отзыв или предложение по работе бота:", reply_markup=types.ReplyKeyboardRemove())

@dp.message(FeedbackStates.waiting_for_feedback))
async def receive_feedback_text(message: types.Message, state: FSMContext):
    if message.text.startswith('/'):
        await state.clear()
        await message.answer("Создание отзыва прервано. Вы выбрали команду.", reply_markup=create_main_menu())
        return
    if not message.text.strip():
        await message.answer("⚠️ Отзыв не может быть пустым. Пожалуйста, напишите ваш отзыв.")
        return
    await state.update_data(feedback_text=message.text)
    await state.set_state(FeedbackStates.confirm_feedback)
    await message.answer(f"📝 Ваш отзыв:\n\n{message.text}\n\nПодтвердите отправку:", reply_markup=create_feedback_confirmation_keyboard())

@dp.message(FeedbackStates.confirm_feedback, F.text == "📤 Отправить отзыв")
async def confirm_feedback(message: types.Message, state: FSMContext):
    data = await state.get_data()
    feedback_text = data.get("feedback_text", "")
    if not feedback_text.strip():
        await message.answer("⚠️ Текст отзыва пустой. Пожалуйста, напишите отзыв.")
        return
    await save_feedback_to_google_sheet(message.from_user.id, message.from_user.full_name, feedback_text)
    await message.answer("Спасибо за вашу обратную связь! 🌟", reply_markup=create_main_menu())
    await state.clear()

@dp.message(FeedbackStates.confirm_feedback, F.text == "❌ Отменить")
async def cancel_feedback(message: types.Message, state: FSMContext):
    await message.answer("Отправка отзыва отменена.", reply_markup=create_main_menu())
    await state.clear()

@dp.message(FeedbackStates.confirm_feedback)
async def handle_other_messages_in_confirm(message: types.Message):
    await message.answer("Пожалуйста, используйте кнопки для подтверждения или отмены отправки отзыва.", reply_markup=create_feedback_confirmation_keyboard())

# -------- START / PROMO --------
@dp.message(CommandStart())
async def start(message: types.Message, state: FSMContext):
    if len(message.text.split()) > 1:
        args = message.text.split()[1]
        if args.startswith("payment_"):
            parts = args.split('_')
            if len(parts) == 3:
                user_id = int(parts[1])
                package_name = parts[2]
                if user_id == message.from_user.id:
                    await grant_reads(user_id, package_name)
                    await message.answer(
                        f"✅ Платеж успешно завершен! Вы получили пакет <b>{package_name}</b>!\nТеперь вы можете делать расклады!",
                        reply_markup=create_main_menu(), parse_mode="HTML"
                    )
                    return

    await message.answer("🗝️ Введи код и разблокируй 1 бесплатный расклад\n", reply_markup=create_start_keyboard(), parse_mode="HTML")
    await state.set_state(PromoState.waiting_for_promo_start)

@dp.message(PromoState.waiting_for_promo_start)
async def process_start_promo(message: types.Message, state: FSMContext):
    user_id = message.from_user.id
    promo = (message.text or "").strip()
    if promo.lower() == PROMO_TARO.lower():
        if user_id in used_promocodes_taro:
            await message.answer("⚠️ Вы уже использовали этот промокод.")
            await state.clear()
            return
        if user_id in user_reads:
            user_reads[user_id]["total"] += 1
        else:
            user_reads[user_id] = {"total": 1, "used": 0}
        used_promocodes_taro.add(user_id)
        await message.answer("💌 1 бесплатный расклад разблокирован\n\nТеперь задай вопрос боту и выбери карты ✔️", reply_markup=create_main_menu())
    else:
        await message.answer("❌ Неверный промокод. Попробуйте еще раз.")
        return
    await state.clear()

# -------- КУПИТЬ --------
@dp.message(Command("help"))
async def help_command(message: types.Message):
    help_message = (
        "📜 Как работает бот:\n"
        "1) Нажмите «🔮 Задать вопрос»\n"
        "2) Введите запрос\n"
        "3) Нажмите «🃏 Выбрать карты», чтобы открыть мини-приложение\n"
        "4) Получите толкование\n\n"
        f"Техподдержка: {SUPPORT_TG}\nС любовью ❤️"
    )
    await message.answer(help_message)

@dp.message(F.text == "💰 Купить расклады")
async def buy_tarot_readings(message: types.Message):
    kb = ReplyKeyboardBuilder()
    for price in PRICES.keys():
        kb.button(text=price)
    kb.button(text="🔙 Назад")
    kb.adjust(1)
    await message.answer("🌀 Выберите пакет раскладов:", reply_markup=kb.as_markup(resize_keyboard=True))

@dp.message(F.text.in_(PRICES.keys()))
async def handle_payment_selection(message: types.Message):
    price_text = message.text
    amount = PRICES[price_text]["price"]
    try:
        payment_url = await create_payment(message.from_user.id, amount, price_text)
        ikb = InlineKeyboardBuilder()
        ikb.button(text="💳 Оплатить", url=payment_url)
        ikb.button(text="✅ Я оплатил", callback_data=f"check_payment_{price_text}")
        ikb.button(text="🎁 Промокод", callback_data="enter_promo")
        await message.answer(
            f"🛒 Для оплаты пакета {price_text}:\n1) «💳 Оплатить»\n2) «✅ Я оплатил» после оплаты\nили введите промокод ниже\n\n💰 Сумма: {amount:.2f}₽",
            reply_markup=ikb.as_markup()
        )
    except Exception as e:
        logger.error(f"Payment error: {e}")
        await message.answer("⚠️ Ошибка при создании платежа. Попробуйте позже.")

@dp.callback_query(F.data.startswith("check_payment_"))
async def check_payment(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    payment_data = user_payments.get(user_id)
    if not payment_data:
        await callback.answer("⚠️ Платёж не найден. Начните покупку заново.")
        return
    try:
        payment = Payment.find_one(payment_data["payment_id"])
        if payment.status == "succeeded":
            await grant_reads(user_id, payment_data["package_name"])
            await callback.message.answer(
                f"✅ Платёж завершён!\nПакет <b>{payment_data['package_name']}</b> активирован.",
                reply_markup=create_main_menu(), parse_mode="HTML"
            )
        else:
            await callback.answer("⏳ Платёж ещё не завершён.")
        await callback.message.edit_reply_markup()
    except Exception as e:
        logger.error(f"Ошибка проверки платежа: {e}")
        await callback.answer("⚠️ Ошибка проверки. Попробуйте позже.")

@dp.callback_query(F.data == "enter_promo")
async def enter_promo_handler(callback: types.CallbackQuery, state: FSMContext):
    await callback.message.answer("🔑 Введите ваш промокод:")
    await state.set_state(PromoState.waiting_for_promo)
    await callback.answer()

@dp.message(PromoState.waiting_for_promo)
async def process_promo(message: types.Message, state: FSMContext):
    user_id = message.from_user.id
    promo = (message.text or "").strip().lower()
    if promo == VALID_PROMOCODE.lower():
        if user_id in used_promocodes:
            await message.answer("⚠️ Этот промокод уже был использован!")
            await state.clear()
            return
        user_reads[user_id] = {"total": "unlimited", "used": 0}
        used_promocodes.add(user_id)
        await message.answer("🎉 Промокод активирован! У вас безлимитный доступ к раскладам!", reply_markup=create_main_menu())
    else:
        await message.answer("❌ Неверный промокод. Попробуйте ещё раз или начните заново.")
    await state.clear()

# -------- ВОПРОС / ВЫБОР КАРТ --------
@dp.message(F.text == "🔮 Задать вопрос")
async def choose_tarot_cards(message: types.Message):
    if not await check_reads_available(message.from_user.id):
        if message.from_user.id in user_reads:
            await message.answer("⚠️ У вас закончились расклады. Приобрести ещё?", reply_markup=buy_only_keyboard())
        else:
            await message.answer(
                "⚠️ Бесплатные расклады на сегодня закончились.\n🕐 Следующий будет через 24 часа\n\nНужно сейчас? Оформите пакет ниже ⬇️",
                reply_markup=buy_only_keyboard()
            )
        return
    await message.answer("Напиши свой вопрос 🔮:\nНапример: «Выйду ли я замуж в следующем году?»", reply_markup=types.ReplyKeyboardRemove())

@dp.message(lambda m: m.text and m.text not in ["💰 Купить расклады", "📜 Как работает бот"] and m.text not in PRICES.keys())
async def handle_user_query(message: types.Message):
    if not await check_reads_available(message.from_user.id):
        if message.from_user.id in user_reads:
            await message.answer("⚠️ У вас закончились расклады. Приобрести ещё?", reply_markup=buy_only_keyboard())
        else:
            await message.answer("⚠️ Бесплатные расклады закончились. Следующий — через 24 часа.", reply_markup=buy_only_keyboard())
        return

    user_queries[message.from_user.id] = {"query": message.text, "cards": None}

    kb = ReplyKeyboardBuilder()
    kb.button(text="🃏 Выбрать карты", web_app=WebAppInfo(url=WEBAPP_URL))
    kb.adjust(1)
    await message.answer("А теперь выбери 3 карты, которые помогут найти ответ", reply_markup=kb.as_markup(resize_keyboard=True))

@dp.message(F.content_type == ContentType.WEB_APP_DATA)
async def handle_web_app_data(message: types.Message):
    if not await check_reads_available(message.from_user.id):
        if message.from_user.id in user_reads:
            await message.answer("⚠️ У вас закончились расклады. Приобрести ещё?", reply_markup=buy_only_keyboard())
        else:
            await message.answer("⚠️ Бесплатные расклады закончились. Следующий — через 24 часа.", reply_markup=buy_only_keyboard())
        return
    try:
        data = json.loads(message.web_app_data.data)
        cards = data.get('selectedCards')
        if not cards or len(cards) != 3:
            await message.answer("Пожалуйста, выберите ровно 3 карты.", reply_markup=create_main_menu())
            return
        user_data = user_queries.get(message.from_user.id)
        if not user_data:
            await message.answer("Не найден ваш запрос. Начните заново.", reply_markup=create_main_menu())
            return

        user_query = user_data.get("query", "Общий расклад")
        user_data["cards"] = cards

        await message.answer(
            f"📋 Твой вопрос: {user_query}\n\n🃏 Выбранные карты:\n1. {cards[0]}\n2. {cards[1]}\n3. {cards[2]}\n\n⏳ Сейчас расскажу, что это значит",
            reply_markup=types.ReplyKeyboardRemove()
        )
        await process_tarot_reading(message, user_query, cards)
    except Exception as e:
        logger.error(f"Web app data error: {e}")
        await message.answer("😔 Ошибка при обработке данных. Попробуйте снова.", reply_markup=create_main_menu())

async def process_tarot_reading(message: types.Message, user_query: str, cards: list):
    try:
        full_query = f"{PROMPT}\nВопрос: {user_query}.\nКарты: {', '.join(cards)}."
        interpretation = await get_ai_response(full_query)
        if interpretation.startswith("Переформулируйте вопрос"):
            await message.answer("🔮 Карты просят уточнить вопрос. Сформулируй его конкретнее.", reply_markup=create_main_menu())
            return
        await message.answer(f"🌪️ *Толкование карт:*\n{interpretation}", parse_mode=ParseMode.MARKDOWN, reply_markup=create_main_menu())
        await increment_reads_used(message.from_user.id)
        asyncio.create_task(send_question_reminder(message.from_user.id))
    except Exception as e:
        logger.error(f"Ошибка обработки: {e}")
        await message.answer("⚠️ Не удалось обработать запрос. Попробуйте позже.", reply_markup=create_main_menu())

@dp.message(F.text == "🔙 Главное меню")
async def back_to_main_menu(message: types.Message):
    await message.answer("Вы вернулись в главное меню:", reply_markup=create_main_menu())

# -------- MAIN --------
async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    await restore_reminders()
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
