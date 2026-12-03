import asyncio
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import re
import time

from market import Portals, describe_market_error, market_page, now_cursor
from storage import Storage
from transport import ApiError, Telegram


LOG = logging.getLogger("portals")
TERMS = (
    "Оплата даёт разовый доступ к обеим лентам на весь срок работы бота. "
    "Пробный доступ даётся один раз на Telegram ID на 24 часа и заканчивается автоматически. "
    "Автопродления и повторных списаний нет. Лот может быть куплен или снят с продажи "
    "до открытия карточки. По оплате и возвратам обращайтесь через /paysupport."
)
MODES = {"general": "🎁 Флор коллекции", "black": "⬛ Чёрный фон"}


def configuration():
    env_path = Path(__file__).with_name(".env")
    if env_path.is_file():
        for line in env_path.read_text(encoding="utf-8-sig").splitlines():
            key, separator, value = line.partition("=")
            if separator and not key.lstrip().startswith("#"):
                os.environ.setdefault(key.strip(), value.strip())

    def positive_int(key, default, minimum, maximum):
        value = int(os.environ.get(key, default))
        if not minimum <= value <= maximum:
            raise ValueError(f"{key} должен быть от {minimum} до {maximum}")
        return value

    token = os.environ.get("BOT_TOKEN", "")
    key = os.environ.get("PORTALS_API_KEY", "")
    admins = {int(value) for value in re.split(r"[,\s]+", os.environ.get("ADMIN_IDS", "")) if value}
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ValueError("Укажите BOT_TOKEN от @BotFather")
    if not key:
        raise ValueError("Укажите PORTALS_API_KEY")
    if not admins or any(not 0 < user_id < 2**52 for user_id in admins):
        raise ValueError("Укажите числовые Telegram ID в ADMIN_IDS")

    support = os.environ.get("SUPPORT_USERNAME", "").lstrip("@")
    if support and not re.fullmatch(r"[A-Za-z0-9_]{5,32}", support):
        raise ValueError("Проверьте SUPPORT_USERNAME")
    backdrops = {value.strip().casefold() for value
                 in os.environ.get("BLACK_BACKDROPS", "Black,Onyx Black").split(",") if value.strip()}
    if not backdrops:
        raise ValueError("Укажите минимум один фон в BLACK_BACKDROPS")

    path = os.environ.get("DB_PATH", "")
    database_url = os.environ.get("DATABASE_URL", "")
    if not database_url and not path:
        raise ValueError("Укажите DATABASE_URL. Для локального запуска можно задать DB_PATH.")
    if database_url and not database_url.startswith(("postgresql://", "postgres://")):
        raise ValueError("DATABASE_URL должен быть строкой подключения PostgreSQL.")
    if "-pooler." in database_url.split("@")[-1].split("/")[0]:
        raise ValueError("Для Neon отключите Connection pooling и скопируйте прямую строку подключения.")

    return (token, key, admins, support, backdrops,
            positive_int("PRICE_STARS", 250, 200, 300),
            positive_int("POLL_SECONDS", 5, 1, 120),
            positive_int("PORTALS_RPS", 1, 1, 20),
            path, database_url)


class Bot:
    def __init__(self, telegram, db, price, support, portals):
        self.tg = telegram
        self.db = db
        self.price = price
        self.support = support
        self.portals = portals
        self.portals_check_task = None

    def current_price(self):
        return int(self.db.get("price") or self.price)

    def menu(self, user_id):
        row = self.db.user(user_id)
        buttons = []
        if self.db.allow(user_id):
            buttons.extend([{"text": f"{label} · {'вкл' if row[mode] else 'выкл'}",
                             "callback_data": mode}] for mode, label in MODES.items())
        if row["access_override"] is None and not self.db.allow(user_id, permanent=True):
            if row["trial_until"] == 0:
                buttons.append([{"text": "Попробовать бесплатно · 24 часа", "callback_data": "trial"}])
            buttons.append([{"text": f"Купить доступ · {self.current_price()} ⭐", "callback_data": "buy"}])
        return {"inline_keyboard": buttons}

    async def show(self, user_id):
        row = self.db.user(user_id)
        if self.db.allow(user_id, permanent=True):
            text = "Доступ активен. Выберите, какие уведомления получать."
        elif row["access_override"] == 0:
            text = "Доступ ограничен. Обратитесь через /paysupport."
        elif row["trial_until"] > time.time():
            moscow = timezone(timedelta(hours=3))
            until = datetime.fromtimestamp(row["trial_until"], moscow)
            text = f"Пробный доступ до {until:%d.%m.%Y %H:%M} МСК. Выберите ленты."
        else:
            trial = "Пробный период закончился." if row["trial_until"] else "Первые 24 часа бесплатно."
            text = (
                f"Подарки на Portals со скидкой от 10% к флору.\n"
                f"Две ленты: по коллекции и по чёрному фону.\n"
                f"{trial} Разовый доступ: {self.current_price()} ⭐.\n\n"
                f"Условия /terms · Поддержка /paysupport"
            )
        await self.tg.send(user_id, text, reply_markup=self.menu(user_id))

    async def buy(self, user_id):
        if self.db.allow(user_id, permanent=True):
            await self.show(user_id)
            return
        if self.db.user(user_id)["access_override"] == 0:
            await self.tg.send(user_id, "Доступ ограничен. Обратитесь через /paysupport.")
            return
        price = self.current_price()
        payload = self.db.invoice(user_id, price)
        await self.tg.call(
            "sendInvoice", chat_id=user_id, title="Уведомления Portals",
            description="Разовый доступ к двум лентам на срок работы бота. Условия: /terms",
            payload=payload, currency="XTR", prices=[{"label": "Доступ", "amount": price}],
            start_parameter="portals_access",
        )

    async def contact(self, user_id, text):
        if self.support:
            await self.tg.send(user_id, f"Поддержка по оплате: @{self.support}")
            return
        if not text:
            await self.tg.send(user_id, "Отправьте /paysupport и ваш вопрос в одном сообщении.")
            return
        sent = False
        for admin_id in self.db.admins:
            try:
                await self.tg.send(admin_id, f"Вопрос по оплате от {user_id}\n{text[:3500]}\n\nОтвет: /reply {user_id} текст")
                sent = True
            except ApiError as error:
                LOG.warning("Поддержка, доставка администратору: %s", error)
        await self.tg.send(user_id, "Вопрос отправлен." if sent else "Поддержка пока недоступна. Попробуйте позже.")

    async def refund(self, admin_id, charge):
        payment = self.db.payment(charge)
        if not payment:
            await self.tg.send(admin_id, "Платёж с таким ID не найден.")
            return
        if payment["refunded"]:
            await self.tg.send(admin_id, "Возврат уже учтён.")
            return
        try:
            await self.tg.call("refundStarPayment", user_id=payment["user_id"],
                               telegram_payment_charge_id=charge)
        except ApiError as error:
            if "CHARGE_ALREADY_REFUNDED" not in error.code.upper():
                await self.tg.send(admin_id, f"Telegram не подтвердил возврат ({error}). Повторите /refund с тем же ID.")
                return
        self.db.refunded(payment["user_id"], charge)
        await self.tg.send(admin_id, "Возврат учтён.")

    async def send_portals_check(self, user_id):
        try:
            await self.tg.send(user_id, await self.portals.diagnostics())
        except ApiError as error:
            LOG.warning("Telegram, результат проверки Portals: %s", error)

    async def admin(self, user_id, command, argument):
        if user_id not in self.db.admins:
            await self.tg.send(user_id, "Команда доступна администратору.")
            return
        if command == "/admin":
            users, active, payments, stars = self.db.stat()
            market = self.db.get("market_status") or "ожидает запуска"
            storage = "PostgreSQL" if self.db.db.cloud else "SQLite"
            await self.tg.send(
                user_id,
                f"Админка\nПользователи: {users} · С доступом: {active}\n"
                f"Платежи без возврата: {payments} · {stars} ⭐\n"
                f"Цена доступа: {self.current_price()} ⭐\nБаза: {storage}\nPortals: {market}\n\n"
                "/price 250 — цена от 200 до 300 ⭐\n"
                "/grant ID — выдать доступ\n"
                "/revoke ID — заблокировать доступ\n"
                "/restore ID — вернуть обычный доступ по оплате\n"
                "/refund ID_ПЛАТЕЖА — вернуть Stars\n"
                "/portalscheck — проверить подключение к Portals\n"
                "/reply ID текст — ответить на обращение",
            )
        elif command == "/portalscheck":
            if self.portals_check_task and not self.portals_check_task.done():
                await self.tg.send(user_id, "Проверка уже выполняется.")
                return
            self.portals_check_task = asyncio.create_task(self.send_portals_check(user_id))
        elif command == "/price":
            if not re.fullmatch(r"[0-9]{3}", argument) or not 200 <= int(argument) <= 300:
                await self.tg.send(user_id, "Формат: /price 250. Диапазон 200–300 ⭐.")
                return
            self.db.set("price", argument)
            await self.tg.send(user_id, f"Цена новых счетов: {argument} ⭐.")
        elif command == "/refund":
            await self.refund(user_id, argument)
        else:
            target, _, text = argument.partition(" ")
            if not re.fullmatch(r"[0-9]{1,16}", target) or not 0 < int(target) < 2**52:
                await self.tg.send(user_id, f"Укажите числовой Telegram ID после {command}.")
                return
            target_id = int(target)
            if command == "/reply":
                if not text.strip() or not self.db.user(target_id):
                    await self.tg.send(user_id, "Формат: /reply ID текст. Пользователь должен запустить бота.")
                    return
                try:
                    await self.tg.send(target_id, f"Поддержка\n{text[:3500]}")
                except ApiError as error:
                    await self.tg.send(user_id, f"Ответ не доставлен ({error}).")
                    return
                await self.tg.send(user_id, "Ответ отправлен.")
                return
            if target_id in self.db.admins:
                await self.tg.send(user_id, "Доступ администратора задаётся в ADMIN_IDS.")
                return
            self.db.set_access(target_id, {"/grant": 1, "/revoke": 0, "/restore": None}[command])
            await self.tg.send(user_id, f"Доступ пользователя {target_id} обновлён.")

    async def callback(self, query):
        user_id = query["from"]["id"]
        message = query.get("message") or {}
        if message.get("chat", {}).get("id") != user_id:
            await self.tg.call("answerCallbackQuery", callback_query_id=query["id"])
            return
        mode = query.get("data")
        if mode in MODES and self.db.allow(user_id):
            enabled = self.db.toggle(user_id, mode)
            await self.tg.call("answerCallbackQuery", callback_query_id=query["id"],
                               text="Включено" if enabled else "Выключено")
            await self.tg.call("editMessageReplyMarkup", chat_id=user_id, message_id=message["message_id"],
                               reply_markup=self.menu(user_id))
        else:
            await self.tg.call("answerCallbackQuery", callback_query_id=query["id"])
            if mode == "buy":
                await self.buy(user_id)
            elif mode == "trial":
                self.db.start_trial(user_id)
                await self.show(user_id)

    async def update(self, update):
        if query := update.get("pre_checkout_query"):
            accepted = self.db.checkout(query["from"]["id"], query)
            result = {} if accepted else {"error_message": "Счёт недоступен. Проверьте /start или запросите новый счёт через /buy."}
            await self.tg.call("answerPreCheckoutQuery", pre_checkout_query_id=query["id"],
                               ok=accepted, **result)
            return
        if query := update.get("callback_query"):
            await self.callback(query)
            return
        message = update.get("message") or {}
        if message.get("chat", {}).get("type") != "private" or "from" not in message:
            return
        user_id = message["from"]["id"]
        if payment := message.get("successful_payment"):
            self.db.start(user_id)
            paid = self.db.pay(user_id, payment)
            if paid is None:
                LOG.error("Получен платёж без совпадающего счёта для Telegram ID %s", user_id)
                await self.tg.send(user_id, "Оплата получена. Для проверки доступа напишите в /paysupport.")
            elif paid:
                await self.tg.send(user_id, f"Оплата принята.\nID платежа: {payment['telegram_payment_charge_id']}")
                await self.show(user_id)
            return
        if refund := message.get("refunded_payment"):
            self.db.refunded(user_id, refund["telegram_payment_charge_id"])
            return
        text = message.get("text", "").strip()
        if not text.startswith("/"):
            return
        self.db.start(user_id)
        command, _, argument = text.partition(" ")
        command = command.split("@", 1)[0].lower()
        argument = argument.strip()
        if command in ("/start", "/menu"):
            await self.show(user_id)
        elif command == "/id":
            await self.tg.send(user_id, f"Ваш Telegram ID: {user_id}")
        elif command == "/buy":
            await self.buy(user_id)
        elif command == "/trial":
            self.db.start_trial(user_id)
            await self.show(user_id)
        elif command == "/terms":
            await self.tg.send(user_id, TERMS)
        elif command == "/paysupport":
            await self.contact(user_id, argument)
        elif command in ("/admin", "/price", "/grant", "/revoke", "/restore", "/refund",
                         "/reply", "/portalscheck"):
            await self.admin(user_id, command, argument)

    async def run(self):
        offset = 0
        while True:
            try:
                updates = await self.tg.call(
                    "getUpdates", offset=offset, timeout=25,
                    allowed_updates=["message", "callback_query", "pre_checkout_query"],
                )
            except ApiError as error:
                if error.status in (401, 404, 409):
                    raise RuntimeError("Проверьте BOT_TOKEN, отключите вебхук и оставьте один экземпляр бота.") from None
                LOG.warning("Telegram, получение сообщений: %s", error)
                await asyncio.sleep(max(3, error.retry_after))
                continue

            for update in updates:
                try:
                    await self.update(update)
                except ApiError as error:
                    if "pre_checkout_query" in update and (error.status == 0 or error.status >= 500):
                        LOG.warning("Повтор подтверждения оплаты: %s", error)
                        await asyncio.sleep(0.5)
                        break
                    LOG.warning("Telegram, обработка обновления: %s", error)
                offset = update["update_id"] + 1


async def watch(portals, db, poll, backdrops):
    after = db.get("cursor") or now_cursor()
    db.set("cursor", after)
    while True:
        try:
            next_cursor, deals, more, reset = await market_page(portals, after, backdrops)
        except (ApiError, KeyError, TypeError, ValueError) as error:
            status = describe_market_error(error)
            LOG.warning("Portals: %s", status)
            db.set("market_status", f"ошибка ({status}), повтор запроса")
            delay = error.retry_after if isinstance(error, ApiError) else 0
            await asyncio.sleep(max(poll, 5, delay))
            continue
        if reset:
            LOG.warning("Курсор Portals устарел, мониторинг возобновлён с текущего времени")
        db.save_page(next_cursor, deals)
        db.set("market_status", ("курсор обновлён · " if reset else "работает · ") + now_cursor())
        after = next_cursor
        if not more:
            await asyncio.sleep(poll)


async def deliver(tg, db):
    while True:
        if not (item := db.pending()):
            await asyncio.sleep(0.5)
            continue
        user_id = item["user_id"]
        row = db.user(user_id)
        if row and row[item["mode"]] and db.allow(user_id):
            try:
                await tg.send(
                    user_id, item["message"],
                    reply_markup={"inline_keyboard": [[{"text": "Открыть на Portals", "url": item["url"]}]]},
                )
            except ApiError as error:
                if error.status in (0, 429) or error.status >= 500:
                    await asyncio.sleep(max(2, error.retry_after))
                    continue
                LOG.warning("Telegram, уведомление пользователю %s: %s", user_id, error)
        db.done(item["id"], user_id)
        await asyncio.sleep(0.05)


async def main():
    token, key, admins, support, backdrops, price, poll, rate, path, database_url = configuration()
    tg = Telegram(token)
    portals = Portals(key, rate)
    db = Storage(path, admins, database_url)
    try:
        try:
            await tg.call("getMe")
        except ApiError as error:
            if error.status in (401, 404):
                raise RuntimeError("Telegram отклонил BOT_TOKEN.") from None
            raise
        LOG.info("Бот запущен")
        async with asyncio.TaskGroup() as group:
            group.create_task(Bot(tg, db, price, support, portals).run())
            group.create_task(watch(portals, db, poll, backdrops))
            group.create_task(deliver(tg, db))
    finally:
        db.db.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except (ValueError, ApiError, RuntimeError) as error:
        raise SystemExit(str(error)) from None
