#!/usr/bin/env python3
"""Telegram-бот для Тайного Санты. Запуск: python3 secret_santa.py."""

import getpass
import json
import os
import re
import secrets
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


COMMANDS = [
    {"command": "new", "description": "Создать игру"},
    {"command": "games", "description": "Мои игры"},
    {"command": "cancel", "description": "Отменить ввод"},
    {"command": "help", "description": "Как играть"},
]
HELP = (
    "🎅 Тайный Санта\n\n"
    "Создай игру кнопкой ниже или командой /new Название игры. Укажи бюджет "
    "на один подарок и отправь друзьям ссылку из карточки игры.\n\n"
    "Участники вступают по ссылке и могут написать пожелание. Когда все "
    "соберутся, организатор запускает жеребьёвку. Бот отправляет каждому "
    "имя его получателя, пожелание и бюджет в личку. После жеребьёвки можно "
    "один раз добавить или изменить своё пожелание.\n\n"
    "/games — открыть свои игры."
)
RESERVED_COMMANDS = {item["command"] for item in COMMANDS} | {"start", "id"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    code TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    owner INTEGER NOT NULL,
    budget TEXT NOT NULL,
    drawn INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS members (
    game TEXT NOT NULL REFERENCES games(code),
    person INTEGER NOT NULL,
    name TEXT NOT NULL,
    wish TEXT NOT NULL DEFAULT '',
    recipient INTEGER,
    delivered INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (game, person),
    UNIQUE (game, recipient),
    CHECK (person <> recipient),
    FOREIGN KEY (game, recipient) REFERENCES members(game, person)
);
CREATE TABLE IF NOT EXISTS pending_input (
    person INTEGER PRIMARY KEY,
    action TEXT NOT NULL,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS wish_updates (
    game TEXT NOT NULL,
    person INTEGER NOT NULL,
    notify_at INTEGER,
    PRIMARY KEY (game, person),
    FOREIGN KEY (game, person) REFERENCES members(game, person) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS wish_updates_notify_at ON wish_updates(notify_at) WHERE notify_at IS NOT NULL;
CREATE TABLE IF NOT EXISTS bot_users (
    person INTEGER PRIMARY KEY
);
INSERT OR IGNORE INTO bot_users SELECT owner FROM games;
INSERT OR IGNORE INTO bot_users SELECT person FROM members;
CREATE TABLE IF NOT EXISTS admin_menus (
    chat_id INTEGER PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS broadcast (
    slot INTEGER PRIMARY KEY CHECK (slot = 1),
    code TEXT NOT NULL UNIQUE,
    admin INTEGER NOT NULL,
    message TEXT NOT NULL,
    confirmed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS broadcast_targets (
    code TEXT NOT NULL REFERENCES broadcast(code) ON DELETE CASCADE,
    person INTEGER NOT NULL,
    status INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (code, person)
);
"""


class TelegramError(Exception):
    def __init__(self, method, code=0, retry_after=0):
        super().__init__(f"{method}: ошибка Telegram ({code or 'соединение'})")
        self.code = code
        self.retry_after = retry_after


class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, **params):
        request = Request(
            self.base + method,
            data=json.dumps(params).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            response = urlopen(request, timeout=40 if method == "getUpdates" else 10)
        except HTTPError as error:
            response = error
        except (URLError, OSError):
            raise TelegramError(method) from None

        with response:
            try:
                body = json.load(response)
            except (ValueError, OSError):
                raise TelegramError(method, response.status) from None
        if not body.get("ok"):
            raise TelegramError(
                method, body.get("error_code", 0), body.get("parameters", {}).get("retry_after", 0)
            )
        return body["result"]


def button(label, action, code=""):
    return {"text": label, "callback_data": f"{action}:{code}"}


def display_name(user):
    name = " ".join(
        part.strip() for part in (user["first_name"], user.get("last_name", "")) if part.strip()
    )
    username = user.get("username")
    return f"{name} (@{username})" if username else name or "Участник Telegram"


class SecretSanta:
    def __init__(self, telegram, username, db, admin_id=None, admin_command=""):
        self.telegram = telegram
        self.username = username
        self.db = db
        self.admin_id = admin_id
        self.admin_command = admin_command
        self.admin_menu_ready = False
        self.broadcast_pause_until = 0
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript(SCHEMA)

    def send(self, person, text, rows=(), *, private_result=False):
        params = {
            "chat_id": person,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }
        if rows:
            params["reply_markup"] = {"inline_keyboard": rows}
        if private_result:
            params["protect_content"] = True
        self.telegram.call("sendMessage", **params)

    def clear_input(self, person):
        self.db.execute("DELETE FROM pending_input WHERE person = ?", (person,))

    def remember_user(self, person):
        if not self.db.execute("SELECT 1 FROM bot_users WHERE person = ?", (person,)).fetchone():
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO bot_users VALUES (?)", (person,))
        if person == self.admin_id and not self.admin_menu_ready:
            self.sync_admin_menu()

    def sync_admin_menu(self):
        for row in self.db.execute("SELECT chat_id FROM admin_menus").fetchall():
            chat_id = row["chat_id"]
            if chat_id == self.admin_id:
                continue
            try:
                self.telegram.call("deleteMyCommands", scope={"type": "chat", "chat_id": chat_id})
            except TelegramError as error:
                print(error, file=sys.stderr)
            else:
                with self.db:
                    self.db.execute("DELETE FROM admin_menus WHERE chat_id = ?", (chat_id,))

        if self.admin_id is None or self.admin_menu_ready:
            return
        try:
            self.telegram.call(
                "setMyCommands",
                scope={"type": "chat", "chat_id": self.admin_id},
                commands=COMMANDS + [{"command": self.admin_command, "description": "Рассылка от имени бота"}],
            )
        except TelegramError as error:
            if error.code not in (400, 403):
                print(error, file=sys.stderr)
            return
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO admin_menus VALUES (?)", (self.admin_id,))
        self.admin_menu_ready = True

    def prompt(self, person, action, value, text):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO pending_input VALUES (?, ?, ?)", (person, action, value)
            )
        self.send(person, text + "\n\n/cancel — отменить ввод.")

    def ask_budget(self, person, action, value):
        self.prompt(person, action, value, "Напиши бюджет на один подарок, например 1500 ₽.")

    def broadcast_job(self):
        return self.db.execute("SELECT * FROM broadcast WHERE admin = ?", (self.admin_id,)).fetchone()

    def draft_broadcast(self, person, text):
        if person != self.admin_id:
            return
        job = self.broadcast_job()
        if job and job["confirmed"]:
            self.send(person, "Рассылка уже идёт. Бот сообщит, когда она завершится.")
            return
        text = text.strip()
        if not text or len(text.encode("utf-16-le")) // 2 > 3500:
            self.prompt(person, "broadcast", "", "Пришли текст рассылки одним сообщением до 3500 символов.")
            return
        code = secrets.token_urlsafe(12)
        with self.db:
            self.db.execute("DELETE FROM broadcast")
            self.db.execute("INSERT INTO broadcast VALUES (1, ?, ?, ?, 0)", (code, person, text))
            self.db.execute(
                "INSERT INTO broadcast_targets (code, person) SELECT ?, person FROM bot_users", (code,)
            )
            total = self.db.execute("SELECT COUNT(*) FROM broadcast_targets WHERE code = ?", (code,)).fetchone()[0]
            self.clear_input(person)
        self.send(
            person, f"Предпросмотр рассылки ({total} получателей)\n\n{text}",
            [[button("Отправить всем", "broadcast_send", code), button("Отменить", "broadcast_cancel", code)]],
        )

    def handle_broadcast_action(self, person, action, code):
        if person != self.admin_id:
            return
        job = self.broadcast_job()
        if not job or job["code"] != code or job["confirmed"]:
            self.send(person, "Этот черновик рассылки больше недоступен.")
            return
        with self.db:
            if action == "broadcast_cancel":
                self.db.execute("DELETE FROM broadcast WHERE code = ?", (code,))
            else:
                self.db.execute("UPDATE broadcast SET confirmed = 1 WHERE code = ?", (code,))
        self.send(person, "Рассылка отменена." if action == "broadcast_cancel" else "Рассылка запущена.")

    def broadcast_batch(self, job):
        if time.monotonic() < self.broadcast_pause_until:
            return
        code = job["code"]
        pending = self.db.execute(
            "SELECT person FROM broadcast_targets WHERE code = ? AND status = 0 ORDER BY person LIMIT 12", (code,)
        ).fetchall()
        for target in pending:
            person = target["person"]
            status = 1
            try:
                self.send(person, job["message"])
            except TelegramError as error:
                if error.code not in (400, 403):
                    self.broadcast_pause_until = time.monotonic() + (error.retry_after or 5)
                    print(error, file=sys.stderr)
                    return
                status = 2
            with self.db:
                self.db.execute(
                    "UPDATE broadcast_targets SET status = ? WHERE code = ? AND person = ?",
                    (status, code, person),
                )
            time.sleep(0.05)

        waiting, sent, failed = self.db.execute(
            """SELECT COUNT(CASE WHEN status = 0 THEN 1 END),
                      COUNT(CASE WHEN status = 1 THEN 1 END),
                      COUNT(CASE WHEN status = 2 THEN 1 END)
               FROM broadcast_targets WHERE code = ?""",
            (code,),
        ).fetchone()
        if waiting == 0:
            with self.db:
                self.db.execute("DELETE FROM broadcast WHERE code = ?", (code,))
            self.send(job["admin"], f"Рассылка завершена. Отправлено — {sent}. Не доставлено — {failed}.")

    def game(self, code):
        return self.db.execute("SELECT * FROM games WHERE code = ?", (code,)).fetchone()

    def member(self, code, person):
        return self.db.execute(
            "SELECT * FROM members WHERE game = ? AND person = ?", (code, person)
        ).fetchone()

    def add_member(self, code, user):
        self.db.execute(
            """INSERT INTO members (game, person, name) VALUES (?, ?, ?)
               ON CONFLICT (game, person) DO UPDATE SET name = excluded.name""",
            (code, user["id"], display_name(user)),
        )

    def used_wish_update(self, code, person):
        return self.db.execute(
            "SELECT 1 FROM wish_updates WHERE game = ? AND person = ?", (code, person)
        ).fetchone() is not None

    def show_game(self, person, game, notice=""):
        code = game["code"]
        counts = self.db.execute(
            "SELECT COUNT(*), COUNT(CASE WHEN delivered = 1 THEN 1 END) FROM members WHERE game = ?",
            (code,),
        ).fetchone()
        count, delivered = counts
        member = self.member(code, person)
        owner = game["owner"] == person
        text = f"🎁 {game['title']}\nБюджет на подарок — {game['budget']}\nУчастников — {count}"
        rows = []
        if member:
            wish = member["wish"] or "пока пусто"
            text += f"\nТвоё пожелание — {wish}"
        if game["drawn"]:
            text += "\nЖеребьёвка завершена."
            if member:
                rows.append([button("Мой получатель", "result", code)])
                if self.used_wish_update(code, person):
                    text += "\nТы уже использовал одну правку после жеребьёвки."
                else:
                    label = "Изменить пожелание" if member["wish"] else "Добавить пожелание"
                    rows.append([button(label, "wish_update", code)])
            if owner:
                text += f"\nРезультаты получили {delivered} из {count}."
                if delivered < count:
                    rows.append([button("Повторить отправку", "retry", code)])
        else:
            if member:
                rows.append([button("Написать пожелание", "wish", code)])
                rows.append([button("Выйти из игры", "leave", code)])
            elif owner:
                rows.append([button("Участвовать", "join", code)])
            if owner:
                link = f"https://t.me/{self.username}?start={code}"
                text += f"\n\nОтправь участникам эту ссылку\n{link}"
                rows.append([button("Участники", "roster", code), button("Изменить бюджет", "budget", code)])
                rows.append([button("Провести жеребьёвку", "draw", code)])
        if notice:
            text = f"{notice}\n\n{text}"
        self.send(person, text, rows)

    def show_games(self, person):
        games = self.db.execute(
            """SELECT g.code, g.title, g.drawn FROM games g
               LEFT JOIN members m ON m.game = g.code AND m.person = ?
               WHERE g.owner = ? OR m.person IS NOT NULL
               ORDER BY g.drawn, g.rowid DESC""",
            (person, person),
        ).fetchall()
        if not games:
            self.send(person, "У тебя пока нет игр.", [[button("Создать игру", "new")]])
        for start in range(0, len(games), 20):
            rows = [
                [button(f"{'🎁' if g['drawn'] else '🎅'} {g['title']}", "open", g["code"])]
                for g in games[start : start + 20]
            ]
            self.send(person, "Мои игры", rows)

    def join(self, user, code):
        person = user["id"]
        game = self.game(code)
        if not game:
            self.send(person, "Игра не найдена. Проверь ссылку у организатора.")
        elif game["drawn"] and not self.member(code, person):
            self.send(person, "Жеребьёвка уже состоялась. Вступить в игру больше нельзя.")
        elif game["drawn"]:
            self.show_game(person, game)
        else:
            with self.db:
                self.add_member(code, user)
            self.show_game(person, game, "Ты в игре!")

    def save_input(self, user, pending, text):
        person = user["id"]
        action, value = pending["action"], pending["value"]
        if action == "broadcast":
            self.draft_broadcast(person, text)
            return
        text = text.strip()
        if action in ("create", "budget"):
            text = " ".join(text.split())
            if not text or len(text) > 60:
                self.send(person, "Укажи бюджет в пределах 60 символов, например 1500 ₽.")
                return
        if action in ("wish", "wish_update") and len(text) > 1000:
            self.send(person, "Сократи пожелание до 1000 символов и отправь его ещё раз.")
            return
        if action == "wish_update":
            self.save_wish_update(value, person, text)
            return

        if action == "create":
            code = secrets.token_urlsafe(12)
            with self.db:
                self.db.execute(
                    "INSERT INTO games (code, title, owner, budget) VALUES (?, ?, ?, ?)",
                    (code, value, person, text),
                )
                self.add_member(code, user)
                self.clear_input(person)
            self.show_game(person, self.game(code), "Игра создана. Ты уже в списке участников.")
            return

        with self.db:
            self.clear_input(person)
            if action == "budget":
                saved = self.db.execute(
                    "UPDATE games SET budget = ? WHERE code = ? AND owner = ? AND drawn = 0",
                    (text, value, person),
                ).rowcount
            else:
                saved = self.db.execute(
                    """UPDATE members SET wish = ? WHERE game = ? AND person = ?
                       AND EXISTS (SELECT 1 FROM games WHERE code = ? AND drawn = 0)""",
                    ("" if text == "-" else text, value, person, value),
                ).rowcount
        if saved:
            self.show_game(person, self.game(value), "Бюджет сохранён." if action == "budget" else "Пожелание сохранено.")
        else:
            self.send(person, "Изменение больше недоступно. Открой /games.")

    def save_wish_update(self, code, person, wish):
        if not wish or wish == "-":
            self.send(person, "Напиши новое пожелание или отправь /cancel.")
            return

        with self.db:
            self.clear_input(person)
            game = self.game(code)
            member = self.member(code, person)
            if not game or not game["drawn"] or not member or self.used_wish_update(code, person):
                notice = "Изменение больше недоступно. Открой /games."
            elif member["wish"] == wish:
                notice = "Пожелание совпадает с текущим. Правка ещё доступна."
            else:
                self.db.execute("UPDATE members SET wish = ? WHERE game = ? AND person = ?", (wish, code, person))
                self.db.execute(
                    "INSERT INTO wish_updates (game, person, notify_at) VALUES (?, ?, ?)",
                    (code, person, int(time.time())),
                )
                notice = "Пожелание сохранено. Бот отправит его твоему Тайному Санте."

        if game and member:
            self.show_game(person, game, notice)
        else:
            self.send(person, notice)

    def deliver_wish_updates(self):
        updates = self.db.execute(
            """SELECT u.game, u.person, games.title, target.name, target.wish, giver.person AS giver
               FROM wish_updates u
               JOIN games ON games.code = u.game
               JOIN members target ON target.game = u.game AND target.person = u.person
               JOIN members giver ON giver.game = u.game AND giver.recipient = u.person
               WHERE u.notify_at <= ?
               ORDER BY u.notify_at
               LIMIT 10""",
            (int(time.time()),),
        ).fetchall()
        for update in updates:
            try:
                self.send(
                    update["giver"],
                    f"🎁 {update['title']}\n\n"
                    f"Новое пожелание от твоего получателя, {update['name']}\n{update['wish']}",
                    private_result=True,
                )
            except TelegramError as error:
                print(error, file=sys.stderr)
                retry_at = int(time.time()) + (error.retry_after or (3600 if error.code in (400, 403) else 60))
                with self.db:
                    if error.code in (0, 429) or error.code >= 500:
                        self.db.execute("UPDATE wish_updates SET notify_at = ? WHERE notify_at < ?", (retry_at, retry_at))
                        return
                    self.db.execute(
                        "UPDATE wish_updates SET notify_at = ? WHERE game = ? AND person = ?",
                        (retry_at, update["game"], update["person"]),
                    )
            else:
                with self.db:
                    self.db.execute(
                        "UPDATE wish_updates SET notify_at = NULL WHERE game = ? AND person = ?",
                        (update["game"], update["person"]),
                    )

    def draw(self, code):
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            if self.game(code)["drawn"]:
                return True
            people = [
                row["person"] for row in self.db.execute("SELECT person FROM members WHERE game = ?", (code,))
            ]
            if len(people) < 2:
                return False
            recipients = people.copy()
            rng = secrets.SystemRandom()
            while any(person == recipient for person, recipient in zip(people, recipients)):
                rng.shuffle(recipients)
            self.db.executemany(
                "UPDATE members SET recipient = ? WHERE game = ? AND person = ?",
                [(recipient, code, person) for person, recipient in zip(people, recipients)],
            )
            self.db.execute("UPDATE games SET drawn = 1 WHERE code = ?", (code,))
        return True

    def send_result(self, game, person):
        code = game["code"]
        member = self.member(code, person)
        recipient = self.member(code, member["recipient"])
        wish = recipient["wish"] or "Пожелание не указано."
        self.send(
            person,
            f"🎁 {game['title']}\n\n"
            f"Ты даришь подарок участнику {recipient['name']}.\n"
            f"Бюджет на подарок — {game['budget']}\n\n"
            f"Пожелание получателя\n{wish}",
            private_result=True,
        )
        with self.db:
            self.db.execute("UPDATE members SET delivered = 1 WHERE game = ? AND person = ?", (code, person))

    def deliver(self, game):
        people = self.db.execute(
            "SELECT person FROM members WHERE game = ? AND delivered = 0", (game["code"],)
        ).fetchall()
        for row in people:
            try:
                self.send_result(game, row["person"])
            except TelegramError as error:
                print(error, file=sys.stderr)
                if error.code == 429 or error.code == 0:
                    break

    def show_roster(self, person, game):
        rows = self.db.execute(
            "SELECT name, wish FROM members WHERE game = ? ORDER BY rowid", (game["code"],)
        ).fetchall()
        lines = [f"Участники игры «{game['title']}» ({len(rows)})"]
        for index, row in enumerate(rows, 1):
            line = f"{index}. {row['name']}"
            if row["wish"]:
                line += " ✓"
            if len("\n".join(lines)) + len(line) > 1700:
                self.send(person, "\n".join(lines))
                lines = []
            lines.append(line)
        lines.append("\n✓ — есть пожелание.")
        self.send(person, "\n".join(lines), [[button("К игре", "open", game["code"])]])

    def handle_action(self, user, action, code):
        person = user["id"]
        if action == "broadcast_open":
            self.draft_broadcast(person, "")
            return
        if action in ("broadcast_send", "broadcast_cancel"):
            self.handle_broadcast_action(person, action, code)
            return
        with self.db:
            self.clear_input(person)
        if action == "new":
            self.ask_budget(person, "create", "Тайный Санта")
            return
        game = self.game(code)
        member = self.member(code, person)
        owner = game and game["owner"] == person
        if not game or not (member or owner):
            self.send(person, "Игра недоступна. Открой /games.")
            return

        if action == "open":
            self.show_game(person, game)
        elif action == "result" and game["drawn"] and member:
            self.send_result(game, person)
        elif action == "retry" and game["drawn"] and owner:
            self.deliver(game)
            self.show_game(person, game)
        elif action == "roster" and owner:
            self.show_roster(person, game)
        elif action == "wish_update" and game["drawn"] and member and not self.used_wish_update(code, person):
            self.prompt(
                person, "wish_update", code,
                "Напиши новое пожелание одним сообщением. После жеребьёвки его можно изменить один раз. "
                "Бот отправит обновление только твоему Тайному Санте.",
            )
        elif game["drawn"]:
            self.show_game(person, game)
        elif action == "join":
            self.join(user, code)
        elif action == "leave" and member:
            with self.db:
                self.db.execute("DELETE FROM members WHERE game = ? AND person = ?", (code, person))
            self.send(person, "Ты вышел из игры. До жеребьёвки можно вернуться по приглашению.")
        elif action == "wish" and member:
            self.prompt(
                person, "wish", code,
                "Напиши пожелание одним сообщением. Его получит твой Тайный Санта. "
                "Чтобы удалить пожелание, отправь один дефис (-).",
            )
        elif action == "budget" and owner:
            self.ask_budget(person, "budget", code)
        elif action == "draw" and owner:
            if self.draw(code):
                game = self.game(code)
                self.deliver(game)
                self.show_game(person, game)
            else:
                self.show_game(person, game, "Для жеребьёвки нужны хотя бы два участника.")

    def handle_message(self, user, text):
        person = user["id"]
        if not text.startswith("/"):
            pending = self.db.execute(
                "SELECT * FROM pending_input WHERE person = ?", (person,)
            ).fetchone()
            if pending:
                self.save_input(user, pending, text)
            else:
                self.send(person, "Открой /games или создай новую игру командой /new.")
            return

        command, *args = text.split(maxsplit=1)
        command = command.split("@", 1)[0].lower()
        argument = args[0].strip() if args else ""
        with self.db:
            self.clear_input(person)
        if command == "/start" and argument:
            self.join(user, argument)
        elif command in ("/start", "/help"):
            rows = [[button("Создать игру", "new")]]
            if person == self.admin_id:
                rows.append([button("Рассылка от имени бота", "broadcast_open")])
            self.send(person, HELP, rows)
        elif command == "/new":
            title = " ".join(argument.split()) or "Тайный Санта"
            if len(title) > 48:
                self.send(person, "Название должно быть не длиннее 48 символов. Попробуй /new ещё раз.")
            else:
                self.ask_budget(person, "create", title)
        elif command == "/games":
            self.show_games(person)
        elif command == "/id":
            self.send(person, f"Твой Telegram ID — {person}")
        elif command == f"/{self.admin_command}" and person == self.admin_id:
            self.draft_broadcast(person, argument)
        elif command == "/cancel":
            self.send(person, "Ввод отменён. Твои игры доступны через /games.")
        else:
            self.send(person, "Доступные команды — /new, /games и /help.")

    def handle(self, update):
        callback = update.get("callback_query")
        if callback:
            try:
                self.telegram.call("answerCallbackQuery", callback_query_id=callback["id"])
            except TelegramError as error:
                print(error, file=sys.stderr)
            chat = callback.get("message", {}).get("chat", {})
            action, separator, code = callback.get("data", "").partition(":")
            if separator and chat.get("type") == "private" and chat["id"] == callback["from"]["id"]:
                self.remember_user(callback["from"]["id"])
                self.handle_action(callback["from"], action, code)
            return
        message = update.get("message", {})
        chat = message.get("chat", {})
        if chat.get("type") == "private" and "from" in message and chat["id"] == message["from"]["id"]:
            self.remember_user(message["from"]["id"])
            if "text" in message:
                self.handle_message(message["from"], message["text"])

    def run(self):
        offset = 0
        while True:
            self.deliver_wish_updates()
            job = self.broadcast_job()
            polling_timeout = 1 if job and job["confirmed"] else 30
            next_notice = self.db.execute("SELECT MIN(notify_at) FROM wish_updates").fetchone()[0]
            if next_notice is not None:
                polling_timeout = min(polling_timeout, max(1, next_notice - int(time.time())))
            try:
                updates = self.telegram.call(
                    "getUpdates",
                    offset=offset,
                    timeout=polling_timeout,
                    allowed_updates=["message", "callback_query"],
                )
            except TelegramError as error:
                if error.code in (401, 403, 404, 409):
                    raise
                print(error, file=sys.stderr)
                time.sleep(error.retry_after or 2)
                continue
            for update in updates:
                try:
                    self.handle(update)
                except TelegramError as error:
                    print(error, file=sys.stderr)
                offset = update["update_id"] + 1
            job = self.broadcast_job()
            if job and job["confirmed"]:
                try:
                    self.broadcast_batch(job)
                except TelegramError as error:
                    print(error, file=sys.stderr)


def load_admin_settings(data_directory):
    admin = os.environ.get("SANTA_ADMIN_ID", "").strip()
    admin_command = os.environ.get("SANTA_ADMIN_COMMAND", "").strip().lower()
    if not (admin or admin_command):
        config_path = data_directory / "santa-admin.json"
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            config = {}
        except ValueError:
            raise ValueError("Проверь формат файла santa-admin.json.") from None
        if not isinstance(config, dict):
            raise ValueError("Проверь формат файла santa-admin.json.")
        admin = str(config.get("SANTA_ADMIN_ID", "")).strip()
        admin_command = str(config.get("SANTA_ADMIN_COMMAND", "")).strip().lower()

    if admin and (not re.fullmatch(r"[1-9][0-9]{0,15}", admin) or int(admin) >= 2**52):
        raise ValueError("SANTA_ADMIN_ID должен содержать числовой Telegram ID.")
    if (admin or admin_command) and (
        not admin or not re.fullmatch(r"[a-z0-9_]{1,32}", admin_command) or admin_command in RESERVED_COMMANDS
    ):
        raise ValueError(
            "Для рассылки укажи SANTA_ADMIN_ID и SANTA_ADMIN_COMMAND. "
            "Укажи уникальное имя команды в SANTA_ADMIN_COMMAND без /, "
            "допустимы 1–32 латинские буквы, цифры или подчёркивания."
        )
    return int(admin) if admin else None, admin_command


def main():
    configured_directory = (
        os.environ.get("SANTA_DATA_DIR")
        or os.environ.get("DATA_DIR")
        or os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")
    )
    data_directory = Path(configured_directory) if configured_directory else Path(__file__).resolve().parent
    try:
        admin, admin_command = load_admin_settings(data_directory)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip() or os.environ.get("BOT_TOKEN", "").strip()
    if not token and sys.stdin.isatty():
        token = getpass.getpass("Токен от BotFather: ").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        print("Укажи в TELEGRAM_BOT_TOKEN токен бота, выданный командой /newbot в @BotFather.", file=sys.stderr)
        return 1
    telegram = Telegram(token)
    telegram_bot = telegram.call("getMe")
    username = telegram_bot["username"]
    os.umask(0o077)
    data_directory.mkdir(parents=True, exist_ok=True)
    database = data_directory / f"santa-{telegram_bot['id']}.sqlite3"
    telegram.call("setMyCommands", commands=COMMANDS)
    with closing(sqlite3.connect(database)) as db:
        santa = SecretSanta(telegram, username, db, admin, admin_command)
        santa.sync_admin_menu()
        print(f"Бот запущен. Открой https://t.me/{username}\nДля остановки нажми Ctrl+C.", flush=True)
        print(f"База данных: {database}", flush=True)
        print("Админская рассылка включена." if admin else "Админская рассылка не настроена.", flush=True)
        santa.run()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nБот остановлен.")
    except (TelegramError, sqlite3.Error, EOFError, OSError) as error:
        print(error, file=sys.stderr)
        if isinstance(error, TelegramError) and error.code == 409:
            print("Закрой другой запущенный экземпляр этого бота или используй токен нового бота.", file=sys.stderr)
        sys.exit(1)
