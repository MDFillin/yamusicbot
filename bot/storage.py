"""Хранилище бота в SQLite: аккаунты Яндекса пользователей, их настройки, кэш file_id и данные для админ-панели."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from pathlib import Path

from bot.crypto import KeyMismatch, TokenCipher

log = logging.getLogger(__name__)

# ---------- защита от SQL-инъекций ----------
# Главное правило: значения попадают в запрос только параметрами (?, :имя), а текст запроса собирается лишь
# из литералов и заранее известных фрагментов. Это правило проверяет tests/test_sql_safety.py по исходникам.
# Ниже — второй рубеж на случай, если правило когда-нибудь нарушат: после запуска соединение не может
# подключить другой файл (ATTACH — через него инъекция в SQLite пишет файлы на диск), поменять схему,
# настройки (PRAGMA) и загрузить расширение. Обычным запросам бота всё это после запуска не нужно.
_DENIED_ACTIONS = {
    getattr(sqlite3, name) for name in (
        "SQLITE_ATTACH", "SQLITE_DETACH", "SQLITE_ALTER_TABLE", "SQLITE_REINDEX", "SQLITE_ANALYZE",
        "SQLITE_CREATE_INDEX", "SQLITE_CREATE_TABLE", "SQLITE_CREATE_TEMP_INDEX", "SQLITE_CREATE_TEMP_TABLE",
        "SQLITE_CREATE_TEMP_TRIGGER", "SQLITE_CREATE_TEMP_VIEW", "SQLITE_CREATE_TRIGGER", "SQLITE_CREATE_VIEW",
        "SQLITE_CREATE_VTABLE", "SQLITE_DROP_INDEX", "SQLITE_DROP_TABLE", "SQLITE_DROP_TEMP_INDEX",
        "SQLITE_DROP_TEMP_TABLE", "SQLITE_DROP_TEMP_TRIGGER", "SQLITE_DROP_TEMP_VIEW", "SQLITE_DROP_TRIGGER",
        "SQLITE_DROP_VIEW", "SQLITE_DROP_VTABLE",
    ) if hasattr(sqlite3, name)
}
_READABLE_PRAGMAS = {"journal_mode", "synchronous", "busy_timeout", "secure_delete", "page_count", "page_size",
                     "freelist_count", "trusted_schema"}
_DENIED_FUNCTIONS = {"load_extension", "fts3_tokenizer", "readfile", "writefile", "edit", "sqlite_offset"}


def _authorizer(action: int, arg1: str | None, arg2: str | None, db_name: str | None, source: str | None) -> int:
    if action in _DENIED_ACTIONS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA:  # arg1 — имя, arg2 — значение: читать можно, менять нельзя
        return sqlite3.SQLITE_OK if arg2 is None and (arg1 or "").lower() in _READABLE_PRAGMAS else sqlite3.SQLITE_DENY
    if action == getattr(sqlite3, "SQLITE_FUNCTION", -1) and (arg2 or "").lower() in _DENIED_FUNCTIONS:
        return sqlite3.SQLITE_DENY
    if db_name not in (None, "main", "temp"):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    user_id INTEGER PRIMARY KEY,   -- Telegram ID
    token TEXT NOT NULL,           -- OAuth-токен Яндекс Музыки, зашифрованный (bot/crypto.py)
    login TEXT,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ytm_accounts (
    user_id INTEGER PRIMARY KEY,   -- Telegram ID
    auth_type TEXT NOT NULL,       -- oauth | browser
    credentials TEXT NOT NULL,     -- JSON учётных данных YouTube Music, зашифрованный (bot/crypto.py)
    account_name TEXT,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS upload_targets (
    user_id INTEGER PRIMARY KEY,
    kind INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS file_ids (
    account INTEGER NOT NULL,      -- uid аккаунта Яндекса: без Плюса Яндекс отдаёт другой файл
    track_id TEXT NOT NULL,
    bitrate INTEGER NOT NULL,
    file_id TEXT NOT NULL,
    PRIMARY KEY (account, track_id, bitrate)
);
CREATE TABLE IF NOT EXISTS user_settings (
    user_id INTEGER NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- Все, кто писал боту или открывал приложение (для админ-панели, рассылки и блокировок).
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    first_name TEXT,
    last_name TEXT,
    username TEXT,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    banned INTEGER NOT NULL DEFAULT 0,
    ban_reason TEXT,
    blocked_bot INTEGER NOT NULL DEFAULT 0  -- пользователь сам заблокировал бота (узнаём при отправке)
);
CREATE TABLE IF NOT EXISTS activity (
    user_id INTEGER NOT NULL,
    day TEXT NOT NULL,             -- ГГГГ-ММ-ДД: был активен в этот день
    PRIMARY KEY (user_id, day)
);
CREATE TABLE IF NOT EXISTS counters (
    user_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    key TEXT NOT NULL,             -- download | upload
    n INTEGER NOT NULL,
    PRIMARY KEY (user_id, day, key)
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at INTEGER NOT NULL,
    actor INTEGER NOT NULL,        -- кто: админ (или чужой, если это попытка войти в админку)
    action TEXT NOT NULL,
    target INTEGER,
    details TEXT
);
-- Админы, назначенные владельцем из приложения (владельцы — ADMIN_IDS в .env, их здесь нет).
CREATE TABLE IF NOT EXISTS admins (
    user_id INTEGER PRIMARY KEY,
    granted_by INTEGER NOT NULL,
    granted_at INTEGER NOT NULL
);
-- Статистика прослушиваний: история Яндекса, собранная ботом (день, трек, откуда играл).
CREATE TABLE IF NOT EXISTS listens (
    user_id INTEGER NOT NULL,
    day TEXT NOT NULL,             -- ГГГГ-ММ-ДД, как в истории Яндекса
    track_id TEXT NOT NULL,
    context TEXT NOT NULL,         -- album:ID | playlist:UID:KIND | artist:ID | wave:SEEDS | none
    PRIMARY KEY (user_id, day, track_id, context)
);
CREATE TABLE IF NOT EXISTS track_meta (
    track_id TEXT PRIMARY KEY,
    title TEXT,
    album_id TEXT,
    album TEXT,
    genre TEXT,
    duration_ms INTEGER,
    cover_uri TEXT
);
CREATE TABLE IF NOT EXISTS track_artists (
    track_id TEXT NOT NULL,
    pos INTEGER NOT NULL,
    artist_id TEXT NOT NULL,
    name TEXT,
    PRIMARY KEY (track_id, pos)
);
CREATE TABLE IF NOT EXISTS contexts (
    key TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    title TEXT
);
-- Каждое прослушивание, замеченное вживую (Ynison — плеер официальных приложений, или плеер «Медиатеки»):
-- с временем начала и сколько слушали. Повтор трека — отдельная строка.
CREATE TABLE IF NOT EXISTS plays (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    ts INTEGER NOT NULL,           -- начало, unix-время
    day TEXT NOT NULL,             -- ГГГГ-ММ-ДД по Москве
    track_id TEXT NOT NULL,
    context TEXT NOT NULL,
    ms INTEGER NOT NULL,           -- сколько слушали
    source TEXT NOT NULL           -- live | app
);
-- Какие треки бот видел вживую в какой день, в том числе пропущенные: такие дни и треки не добираются
-- из истории Яндекса (там нет повторов, а пропущенный трек выглядит как прослушанный).
CREATE TABLE IF NOT EXISTS live_seen (
    user_id INTEGER NOT NULL,
    track_id TEXT NOT NULL,
    day TEXT NOT NULL,
    PRIMARY KEY (user_id, track_id, day)
);
-- Общие плейлисты (bot/shared.py): у каждого участника свой плейлист в своём аккаунте, бот держит их одинаковыми.
CREATE TABLE IF NOT EXISTS shared (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    owner INTEGER NOT NULL,        -- кто создал (Telegram ID)
    code TEXT NOT NULL UNIQUE,     -- приглашение: t.me/<бот>?start=join_<code>
    created_at INTEGER NOT NULL,
    synced_at INTEGER
);
CREATE TABLE IF NOT EXISTS shared_members (
    shared_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    kind INTEGER NOT NULL,         -- плейлист участника в его аккаунте Яндекса
    joined_at INTEGER NOT NULL,
    synced INTEGER NOT NULL DEFAULT 0,  -- 1 — снимок shared_seen уже есть
    error TEXT,                    -- почему не получилось в прошлый раз
    PRIMARY KEY (shared_id, user_id)
);
-- Общий список: что сейчас в общем плейлисте, в каком порядке и кто добавил.
CREATE TABLE IF NOT EXISTS shared_tracks (
    shared_id INTEGER NOT NULL,
    pos INTEGER NOT NULL,
    track_id TEXT NOT NULL,
    album_id TEXT,                 -- NULL у загруженных файлов: добавить такой может только его владелец
    added_by INTEGER NOT NULL,
    PRIMARY KEY (shared_id, track_id)
);
-- Что было в плейлисте участника после прошлой синхронизации: по разнице видно, что он сам добавил и удалил.
CREATE TABLE IF NOT EXISTS shared_seen (
    shared_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    track_id TEXT NOT NULL,
    PRIMARY KEY (shared_id, user_id, track_id)
);
-- Перенос музыки между сервисами (bot/transfer.py). Вход в Spotify: у каждого своё приложение (Client ID),
-- токены зашифрованы, как и вход в Яндекс.
CREATE TABLE IF NOT EXISTS spotify_accounts (
    user_id INTEGER PRIMARY KEY,
    client_id TEXT NOT NULL,
    tokens TEXT,                   -- JSON токенов, зашифрованный; NULL — приложение задано, но вход не выполнен
    name TEXT,                     -- имя в Spotify
    connected_at INTEGER
);
-- Найденные соответствия треков (общие для всех: каталог один). dst_id NULL — не нашли.
CREATE TABLE IF NOT EXISTS transfer_matches (
    direction TEXT NOT NULL,       -- ym2sp | sp2ym
    src_id TEXT NOT NULL,
    dst_id TEXT,
    at INTEGER NOT NULL,
    PRIMARY KEY (direction, src_id)
);
CREATE TABLE IF NOT EXISTS transfer_jobs (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    direction TEXT NOT NULL,
    status TEXT NOT NULL,          -- running | done | cancelled | failed | interrupted
    state TEXT NOT NULL,           -- JSON: источники, прогресс, что не нашлось
    created_at INTEGER NOT NULL,
    finished_at INTEGER
);
CREATE INDEX IF NOT EXISTS transfer_jobs_user ON transfer_jobs (user_id, id);
CREATE INDEX IF NOT EXISTS shared_members_user ON shared_members (user_id);
CREATE INDEX IF NOT EXISTS plays_user_day ON plays (user_id, day);
CREATE INDEX IF NOT EXISTS listens_user_track ON listens (user_id, track_id);
CREATE INDEX IF NOT EXISTS track_artists_artist ON track_artists (artist_id);
CREATE INDEX IF NOT EXISTS users_last_seen ON users (last_seen);
CREATE INDEX IF NOT EXISTS activity_day ON activity (day);
CREATE INDEX IF NOT EXISTS counters_day ON counters (day, key);
"""


class Storage:
    def __init__(self, path: Path, cipher: TokenCipher | None = None) -> None:
        self.path = path
        self._cipher = cipher or TokenCipher.load(path.parent)
        self._undecryptable: set[int] = set()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None)  # autocommit: каждая запись сразу в базе
        # Бот — один процесс с одним потоком событий: соединение одно, пул не нужен (запросы и так идут по очереди).
        # Дорогим было другое — fsync на каждую запись (~1,5 мс, и весь бот в это время стоит). В режиме WAL
        # с synchronous=NORMAL запись ~0,06 мс; при внезапном отключении питания могут потеряться последние
        # доли секунды записей, но база остаётся целой.
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("PRAGMA busy_timeout=5000")  # если базу держит кто-то ещё (sqlite3 в консоли) — подождать
        self._db.execute("PRAGMA secure_delete=ON")  # удалённое (входы после /logout) затирается нулями
        # Функции и триггеры, записанные в самой базе, не выполняются с правами бота (если файл базы подменят).
        self._db.execute("PRAGMA trusted_schema=OFF")
        # LOWER в SQLite понимает только латиницу, а искать людей нужно и по-русски.
        self._db.create_function("PYLOWER", 1, lambda v: v.lower() if isinstance(v, str) else v, deterministic=True)
        self._db.executescript(SCHEMA)
        for file in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
            try:
                os.chmod(file, 0o600)  # тут входы пользователей (журнал WAL тоже их содержит)
            except OSError:
                pass
        self._import_json(path.with_name("storage.json"))
        self._backfill_users()
        self._encrypt_tokens()
        self._forget_unparsed_live()
        self._lock_down()

    def _lock_down(self) -> None:
        """Схема и миграции готовы — дальше соединению можно только читать и писать строки (см. _authorizer)."""
        if hasattr(self._db, "enable_load_extension"):
            self._db.enable_load_extension(False)
        if hasattr(self._db, "setlimit"):
            self._db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)  # другой файл не подключить вовсе
            self._db.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 100_000)  # самый длинный запрос бота — ~2 тыс.
        self._db.set_authorizer(_authorizer)

    def close(self) -> None:
        self._db.close()

    def _one(self, sql: str, *args) -> tuple | None:
        return self._db.execute(sql, args).fetchone()

    def _all(self, sql: str, *args) -> list[tuple]:
        return self._db.execute(sql, args).fetchall()

    # ---------- перенос музыки (bot/transfer.py) ----------

    def get_spotify(self, user_id: int) -> tuple[str, dict | None, str | None] | None:
        """(Client ID, токены или None, имя в Spotify) или None, если Spotify не настраивали."""
        row = self._one("SELECT client_id, tokens, name FROM spotify_accounts WHERE user_id = ?", user_id)
        if row is None:
            return None
        tokens = None
        if row[1]:
            try:
                tokens = json.loads(self._cipher.decrypt(row[1]))
            except (KeyMismatch, ValueError):
                log.error("Вход в Spotify пользователя %s не расшифровывается — нужно войти заново", user_id)
        return row[0], tokens, row[2]

    def set_spotify_client(self, user_id: int, client_id: str) -> None:
        """Новое приложение — прежний вход к нему не подходит."""
        self._db.execute(
            "INSERT INTO spotify_accounts (user_id, client_id) VALUES (?, ?) ON CONFLICT (user_id) DO UPDATE SET "
            "client_id = excluded.client_id, tokens = NULL, name = NULL, connected_at = NULL", (user_id, client_id))

    def set_spotify_tokens(self, user_id: int, tokens: dict, name: str | None = None) -> None:
        if name is None:
            self._db.execute("UPDATE spotify_accounts SET tokens = ? WHERE user_id = ?",
                             (self._cipher.encrypt(json.dumps(tokens)), user_id))
        else:
            self._db.execute("UPDATE spotify_accounts SET tokens = ?, name = ?, connected_at = ? WHERE user_id = ?",
                             (self._cipher.encrypt(json.dumps(tokens)), name, int(time.time()), user_id))

    def forget_spotify_login(self, user_id: int) -> None:
        self._db.execute("UPDATE spotify_accounts SET tokens = NULL, name = NULL, connected_at = NULL "
                         "WHERE user_id = ?", (user_id,))

    def get_matches(self, direction: str, src_ids: list[str]) -> dict[str, tuple[str | None, int]]:
        result: dict[str, tuple[str | None, int]] = {}
        for i in range(0, len(src_ids), 500):
            chunk = src_ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            for src, dst, at in self._all(
                    f"SELECT src_id, dst_id, at FROM transfer_matches WHERE direction = ? AND src_id IN ({marks})",
                    direction, *chunk):
                result[src] = (dst, at)
        return result

    def set_match(self, direction: str, src_id: str, dst_id: str | None) -> None:
        self._db.execute("INSERT OR REPLACE INTO transfer_matches (direction, src_id, dst_id, at) VALUES (?, ?, ?, ?)",
                         (direction, src_id, dst_id, int(time.time())))

    def add_transfer_job(self, user_id: int, direction: str, state: dict) -> int:
        cur = self._db.execute(
            "INSERT INTO transfer_jobs (user_id, direction, status, state, created_at) VALUES (?, ?, 'running', ?, ?)",
            (user_id, direction, json.dumps(state, ensure_ascii=False), int(time.time())))
        return int(cur.lastrowid)

    def update_transfer_job(self, job_id: int, status: str, state: dict) -> None:
        finished = None if status == "running" else int(time.time())
        self._db.execute("UPDATE transfer_jobs SET status = ?, state = ?, finished_at = ? WHERE id = ?",
                         (status, json.dumps(state, ensure_ascii=False), finished, job_id))

    def last_transfer_job(self, user_id: int) -> tuple[int, str, str, dict] | None:
        """(id, направление, статус, состояние) последнего переноса."""
        row = self._one("SELECT id, direction, status, state FROM transfer_jobs WHERE user_id = ? ORDER BY id DESC "
                        "LIMIT 1", user_id)
        return (row[0], row[1], row[2], json.loads(row[3])) if row else None

    def interrupt_transfer_jobs(self) -> list[tuple[int, dict]]:
        """После перезапуска бота: незаконченные переносы помечаются прерванными. Возвращает (пользователь,
        состояние) каждого — чтобы продолжить их заново."""
        rows = self._all("SELECT user_id, state FROM transfer_jobs WHERE status = 'running' ORDER BY id")
        self._db.execute("UPDATE transfer_jobs SET status = 'interrupted', finished_at = ? WHERE status = 'running'",
                         (int(time.time()),))
        return [(row[0], json.loads(row[1])) for row in rows]

    def backup(self, dest: Path) -> None:
        """Целостная копия базы (можно делать на ходу)."""
        target = sqlite3.connect(dest)
        try:
            self._db.backup(target)
        finally:
            target.close()

    # ---------- аккаунты ----------

    def get_account(self, user_id: int) -> tuple[str, str | None] | None:
        """(токен, логин) или None, если пользователь не подключал Яндекс."""
        row = self._one("SELECT token, login FROM accounts WHERE user_id = ?", user_id)
        if row is None:
            return None
        try:
            return self._cipher.decrypt(row[0]), row[1]
        except KeyMismatch:
            if user_id not in self._undecryptable:
                self._undecryptable.add(user_id)
                log.error("Вход пользователя %s зашифрован другим ключом (сменился ENCRYPTION_KEY или удалён "
                          "data/secret.key?) — ему придётся подключить Яндекс заново", user_id)
            return None  # для бота это «Яндекс не подключён»: человек войдёт снова, и запись перезапишется

    def set_account(self, user_id: int, token: str, login: str | None) -> None:
        self._undecryptable.discard(user_id)
        self._db.execute(
            "INSERT INTO accounts (user_id, token, login, created_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (user_id) DO UPDATE SET token = excluded.token, login = excluded.login",
            (user_id, self._cipher.encrypt(token), login, int(time.time())),
        )
        now = int(time.time())
        self._db.execute("INSERT OR IGNORE INTO users (user_id, first_seen, last_seen) VALUES (?, ?, ?)",
                         (user_id, now, now))

    def set_login(self, user_id: int, login: str | None) -> None:
        self._db.execute("UPDATE accounts SET login = ? WHERE user_id = ?", (login, user_id))

    def delete_account(self, user_id: int) -> bool:
        deleted = self._db.execute("DELETE FROM accounts WHERE user_id = ?", (user_id,)).rowcount
        self._db.execute("DELETE FROM upload_targets WHERE user_id = ?", (user_id,))
        return bool(deleted)

    def account_count(self) -> int:
        return self._one("SELECT COUNT(*) FROM accounts")[0]

    # ---------- аккаунты YouTube Music и активный режим (ym | ytm) ----------

    def get_ytm_account(self, user_id: int) -> tuple[str, dict, str | None] | None:
        """(auth_type, credentials, account_name) или None, если YouTube Music не подключён."""
        row = self._one("SELECT auth_type, credentials, account_name FROM ytm_accounts WHERE user_id = ?", user_id)
        if row is None:
            return None
        try:
            creds = json.loads(self._cipher.decrypt(row[1]))
        except (KeyMismatch, ValueError):
            log.error("Вход в YouTube Music пользователя %s не расшифровывается — нужно войти заново", user_id)
            return None
        if not isinstance(creds, dict):
            return None
        return row[0], creds, row[2]

    def set_ytm_account(self, user_id: int, auth_type: str, credentials: dict, account_name: str | None = None) -> None:
        if auth_type not in ("oauth", "browser"):
            raise ValueError(f"Unsupported YTM auth_type: {auth_type}")
        now = int(time.time())
        self._db.execute(
            "INSERT INTO ytm_accounts (user_id, auth_type, credentials, account_name, created_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (user_id) DO UPDATE SET auth_type = excluded.auth_type, "
            "credentials = excluded.credentials, account_name = excluded.account_name",
            (user_id, auth_type, self._cipher.encrypt(json.dumps(credentials, ensure_ascii=False)), account_name, now),
        )
        self._db.execute("INSERT OR IGNORE INTO users (user_id, first_seen, last_seen) VALUES (?, ?, ?)",
                         (user_id, now, now))

    def delete_ytm_account(self, user_id: int) -> bool:
        return bool(self._db.execute("DELETE FROM ytm_accounts WHERE user_id = ?", (user_id,)).rowcount)

    def ytm_account_count(self) -> int:
        return self._one("SELECT COUNT(*) FROM ytm_accounts")[0]

    def get_mode(self, user_id: int) -> str:
        """Активный режим пользователя: 'ym' (Яндекс Музыка) или 'ytm' (YouTube Music)."""
        return "ytm" if self.get_setting(user_id, "mode") == "ytm" else "ym"

    def set_mode(self, user_id: int, mode: str) -> None:
        if mode not in ("ym", "ytm"):
            raise ValueError(f"Unsupported mode: {mode}")
        self.set_setting(user_id, "mode", mode)

    # ---------- кэш file_id: один раз скачанный трек повторно отправляется мгновенно ----------

    def get_file_id(self, account: int, track_id: str, bitrate: int) -> str | None:
        row = self._one(
            "SELECT file_id FROM file_ids WHERE account = ? AND track_id = ? AND bitrate = ?",
            account, track_id, bitrate,
        )
        return row[0] if row else None

    def set_file_id(self, account: int, track_id: str, bitrate: int, file_id: str) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO file_ids (account, track_id, bitrate, file_id) VALUES (?, ?, ?, ?)",
            (account, track_id, bitrate, file_id),
        )

    # ---------- плейлист, куда сразу загружаются присланные файлы ----------

    def get_upload_target(self, user_id: int) -> int | None:
        row = self._one("SELECT kind FROM upload_targets WHERE user_id = ?", user_id)
        return row[0] if row else None

    def set_upload_target(self, user_id: int, kind: int | None) -> None:
        if kind is None:
            self._db.execute("DELETE FROM upload_targets WHERE user_id = ?", (user_id,))
        else:
            self._db.execute("INSERT OR REPLACE INTO upload_targets (user_id, kind) VALUES (?, ?)", (user_id, kind))

    # ---------- настройки пользователя (качество и т. п.) ----------

    def get_setting(self, user_id: int, key: str) -> str | None:
        row = self._one("SELECT value FROM user_settings WHERE user_id = ? AND key = ?", user_id, key)
        return row[0] if row else None

    def set_setting(self, user_id: int, key: str, value: str | None) -> None:
        if value is None:
            self._db.execute("DELETE FROM user_settings WHERE user_id = ? AND key = ?", (user_id, key))
        else:
            self._db.execute("INSERT OR REPLACE INTO user_settings (user_id, key, value) VALUES (?, ?, ?)",
                             (user_id, key, value))

    # ---------- пользователи (админ-панель) ----------

    def touch_user(self, user_id: int, first_name: str | None, last_name: str | None, username: str | None,
                   day: str, now: int | None = None) -> None:
        now = now or int(time.time())
        self._db.execute(
            "INSERT INTO users (user_id, first_name, last_name, username, first_seen, last_seen) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (user_id) DO UPDATE SET first_name = excluded.first_name, "
            "last_name = excluded.last_name, username = excluded.username, last_seen = excluded.last_seen, "
            "blocked_bot = 0",
            (user_id, first_name, last_name, username, now, now),
        )
        self._db.execute("INSERT OR IGNORE INTO activity (user_id, day) VALUES (?, ?)", (user_id, day))

    def get_user(self, user_id: int) -> dict | None:
        rows = self._users("WHERE u.user_id = ?", (user_id,), limit=1)
        return rows[0] if rows else None

    def list_users(self, query: str = "", status: str = "all", offset: int = 0, limit: int = 50) -> list[dict]:
        where, args = self._user_filter(query, status)
        return self._users(where + " ORDER BY u.last_seen DESC", args, limit, offset)

    def count_users(self, query: str = "", status: str = "all") -> int:
        where, args = self._user_filter(query, status)
        return self._one(f"SELECT COUNT(*) FROM users u LEFT JOIN accounts a ON a.user_id = u.user_id {where}",
                         *args)[0]

    @staticmethod
    def _user_filter(query: str, status: str) -> tuple[str, tuple]:
        conditions, args = [], []
        if query:
            q = query.strip().lstrip("@").lower()
            if q.lstrip("-").isdigit():
                conditions.append("u.user_id = ?")
                args.append(int(q))
            else:
                conditions.append("(PYLOWER(COALESCE(u.username, '')) LIKE ? ESCAPE '\\' OR "
                                  "PYLOWER(COALESCE(u.first_name, '') || ' ' || COALESCE(u.last_name, '')) "
                                  "LIKE ? ESCAPE '\\' OR PYLOWER(COALESCE(a.login, '')) LIKE ? ESCAPE '\\')")
                like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                args += [like, like, like]
        conditions.append({
            "connected": "a.user_id IS NOT NULL",
            "banned": "u.banned = 1",
            "blocked": "u.blocked_bot = 1",
        }.get(status, "1 = 1"))
        return "WHERE " + " AND ".join(conditions), tuple(args)

    def _users(self, where: str, args: tuple, limit: int, offset: int = 0) -> list[dict]:
        rows = self._all(
            "SELECT u.user_id, u.first_name, u.last_name, u.username, u.first_seen, u.last_seen, u.banned, "
            "u.ban_reason, u.blocked_bot, a.login, a.created_at, "
            "(SELECT COALESCE(SUM(n), 0) FROM counters c WHERE c.user_id = u.user_id AND c.key = 'download'), "
            "(SELECT COALESCE(SUM(n), 0) FROM counters c WHERE c.user_id = u.user_id AND c.key = 'upload') "
            f"FROM users u LEFT JOIN accounts a ON a.user_id = u.user_id {where} LIMIT ? OFFSET ?",
            *args, limit, offset,
        )
        keys = ("id", "first_name", "last_name", "username", "first_seen", "last_seen", "banned", "ban_reason",
                "blocked_bot", "yandex_login", "connected_at", "downloads", "uploads")
        users = []
        for row in rows:
            user = dict(zip(keys, row, strict=True))
            user["banned"], user["blocked_bot"] = bool(user["banned"]), bool(user["blocked_bot"])
            user["connected"] = user["connected_at"] is not None
            users.append(user)
        return users

    def user_ids(self, status: str = "all") -> list[int]:
        where, args = self._user_filter("", status)
        return [r[0] for r in self._all(
            f"SELECT u.user_id FROM users u LEFT JOIN accounts a ON a.user_id = u.user_id {where} "
            "AND u.banned = 0 AND u.blocked_bot = 0 ORDER BY u.user_id", *args)]

    def set_banned(self, user_id: int, banned: bool, reason: str | None = None) -> None:
        now = int(time.time())
        self._db.execute(
            "INSERT INTO users (user_id, first_seen, last_seen, banned, ban_reason) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (user_id) DO UPDATE SET banned = excluded.banned, ban_reason = excluded.ban_reason",
            (user_id, now, now, int(banned), reason if banned else None),
        )

    def is_banned(self, user_id: int) -> bool:
        row = self._one("SELECT banned FROM users WHERE user_id = ?", user_id)
        return bool(row and row[0])

    def first_seen(self, user_id: int) -> int | None:
        row = self._one("SELECT first_seen FROM users WHERE user_id = ?", user_id)
        return row[0] if row else None

    def set_blocked_bot(self, user_id: int) -> None:
        self._db.execute("UPDATE users SET blocked_bot = 1 WHERE user_id = ?", (user_id,))

    def _encrypt_tokens(self) -> None:
        """Шифрует входы, сохранённые прежними версиями, и перешифровывает основным ключом после его смены."""
        changed = 0
        for user_id, stored in self._all("SELECT user_id, token FROM accounts"):
            if self._cipher.is_encrypted(stored) and not self._cipher.rotating:
                continue
            try:
                token = self._cipher.decrypt(stored)
            except KeyMismatch:
                continue  # ни один ключ не подходит — get_account объяснит в логе
            self._db.execute("UPDATE accounts SET token = ? WHERE user_id = ?", (self._cipher.encrypt(token), user_id))
            changed += 1
        if changed:
            # Старые открытые значения могли остаться в свободных страницах файла и в журнале — убираем.
            self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._db.execute("VACUUM")
            log.info("Входы пользователей в базе зашифрованы: %s", changed)

    def _backfill_users(self) -> None:
        """Кто подключил Яндекс до появления таблицы users, тоже должен быть в списке пользователей."""
        self._db.execute(
            "INSERT OR IGNORE INTO users (user_id, first_seen, last_seen) "
            "SELECT user_id, created_at, created_at FROM accounts"
        )

    # ---------- счётчики и статистика ----------

    def add_count(self, user_id: int, day: str, key: str, n: int = 1) -> None:
        self._db.execute(
            "INSERT INTO counters (user_id, day, key, n) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (user_id, day, key) DO UPDATE SET n = n + excluded.n",
            (user_id, day, key, n),
        )

    def get_count(self, user_id: int, day: str, key: str) -> int:
        row = self._one("SELECT n FROM counters WHERE user_id = ? AND day = ? AND key = ?", user_id, day, key)
        return row[0] if row else 0

    def reset_counts(self, user_id: int, day: str) -> None:
        self._db.execute("DELETE FROM counters WHERE user_id = ? AND day = ?", (user_id, day))

    def daily_counts(self, key: str, since: str) -> dict[str, int]:
        return dict(self._all("SELECT day, SUM(n) FROM counters WHERE key = ? AND day >= ? GROUP BY day", key, since))

    def total_count(self, key: str) -> int:
        return self._one("SELECT COALESCE(SUM(n), 0) FROM counters WHERE key = ?", key)[0]

    def daily_active(self, since: str) -> dict[str, int]:
        return dict(self._all("SELECT day, COUNT(*) FROM activity WHERE day >= ? GROUP BY day", since))

    def active_since(self, since: str) -> int:
        return self._one("SELECT COUNT(DISTINCT user_id) FROM activity WHERE day >= ?", since)[0]

    def new_users_since(self, ts: int) -> int:
        return self._one("SELECT COUNT(*) FROM users WHERE first_seen >= ?", ts)[0]

    def new_users_by_day(self, since_ts: int, offset: int) -> dict[str, int]:
        """Новые пользователи по дням (offset — сдвиг часового пояса в секундах)."""
        return dict(self._all(
            "SELECT DATE(first_seen + ?, 'unixepoch'), COUNT(*) FROM users WHERE first_seen >= ? GROUP BY 1",
            offset, since_ts,
        ))

    def user_stats(self) -> dict[str, int]:
        total, banned, blocked = self._one(
            "SELECT COUNT(*), COALESCE(SUM(banned), 0), COALESCE(SUM(blocked_bot), 0) FROM users")
        return {"total": total, "banned": banned, "blocked": blocked, "connected": self.account_count()}

    def top_users(self, key: str, since: str, limit: int = 5) -> list[tuple[int, int]]:
        return self._all(
            "SELECT user_id, SUM(n) FROM counters WHERE key = ? AND day >= ? GROUP BY user_id "
            "ORDER BY 2 DESC LIMIT ?", key, since, limit)

    # ---------- назначенные админы ----------

    def admin_ids(self) -> set[int]:
        return {r[0] for r in self._all("SELECT user_id FROM admins")}

    def get_admin(self, user_id: int) -> tuple[int, int] | None:
        """(кто назначил, когда) или None."""
        return self._one("SELECT granted_by, granted_at FROM admins WHERE user_id = ?", user_id)

    def add_admin(self, user_id: int, granted_by: int) -> None:
        self._db.execute("INSERT OR IGNORE INTO admins (user_id, granted_by, granted_at) VALUES (?, ?, ?)",
                         (user_id, granted_by, int(time.time())))

    def remove_admin(self, user_id: int) -> bool:
        return bool(self._db.execute("DELETE FROM admins WHERE user_id = ?", (user_id,)).rowcount)

    def users_by_ids(self, ids: list[int]) -> list[dict]:
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        return self._users(f"WHERE u.user_id IN ({marks}) ORDER BY u.last_seen DESC", tuple(ids), len(ids))

    # ---------- статистика прослушиваний ----------

    def add_listens(self, user_id: int, rows: list[tuple[str, str, str]]) -> int:
        """rows: (день, трек, контекст). Возвращает, сколько записей новых."""
        before = self._db.total_changes
        self._db.execute("BEGIN")
        try:
            self._db.executemany("INSERT OR IGNORE INTO listens (user_id, day, track_id, context) VALUES (?, ?, ?, ?)",
                                 [(user_id, *r) for r in rows])
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        return self._db.total_changes - before

    def known_tracks(self, track_ids: list[str]) -> set[str]:
        found: set[str] = set()
        for i in range(0, len(track_ids), 500):
            chunk = track_ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            found |= {r[0] for r in self._all(f"SELECT track_id FROM track_meta WHERE track_id IN ({marks})", *chunk)}
        return found

    def save_track_meta(self, track_id: str, title: str | None, album_id: str | None, album: str | None,
                        genre: str | None, duration_ms: int | None, cover_uri: str | None,
                        artists: list[tuple[str, str | None]]) -> None:
        self._db.execute("INSERT OR REPLACE INTO track_meta VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (track_id, title, album_id, album, genre, duration_ms, cover_uri))
        self._db.execute("DELETE FROM track_artists WHERE track_id = ?", (track_id,))
        self._db.executemany("INSERT INTO track_artists VALUES (?, ?, ?, ?)",
                             [(track_id, i, artist_id, name) for i, (artist_id, name) in enumerate(artists)])

    def unknown_contexts(self, keys: list[str]) -> list[str]:
        known: set[str] = set()
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            marks = ",".join("?" * len(chunk))
            known |= {r[0] for r in self._all(f"SELECT key FROM contexts WHERE key IN ({marks})", *chunk)}
        return [k for k in keys if k not in known]

    def save_context(self, key: str, type_: str, title: str | None) -> None:
        self._db.execute("INSERT OR REPLACE INTO contexts VALUES (?, ?, ?)", (key, type_, title))

    def add_play(self, user_id: int, ts: int, day: str, track_id: str, context: str, ms: int, source: str) -> int:
        if source == "live":  # из плеера «Медиатеки» в историю Яндекса ничего не попадает — там заменять нечего
            self.mark_seen(user_id, track_id, day)
        return self._db.execute(
            "INSERT INTO plays (user_id, ts, day, track_id, context, ms, source) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, ts, day, track_id, context, ms, source)).lastrowid

    def ongoing_play(self, user_id: int, track_id: str, since: int) -> tuple[int, int, int] | None:
        """Последнее прослушивание трека вживую, начатое не раньше since: (id, начало, сколько слушали)."""
        return self._one("SELECT id, ts, ms FROM plays WHERE user_id = ? AND track_id = ? AND source = 'live' "
                         "AND ts >= ? ORDER BY ts DESC LIMIT 1", user_id, track_id, since)

    def update_play_ms(self, play_id: int, ms: int) -> None:
        self._db.execute("UPDATE plays SET ms = ? WHERE id = ?", (ms, play_id))

    def mark_seen(self, user_id: int, track_id: str, day: str) -> None:
        self._db.execute("INSERT OR IGNORE INTO live_seen VALUES (?, ?, ?)", (user_id, track_id, day))

    def recent_plays(self, user_id: int, limit: int = 20) -> list[dict]:
        rows = self._all("SELECT ts, track_id, context, ms, source FROM plays WHERE user_id = ? "
                         "ORDER BY ts DESC, id DESC LIMIT ?", user_id, limit)
        return [dict(zip(("ts", "track_id", "context", "ms", "source"), r, strict=True)) for r in rows]

    def delete_listens(self, user_id: int) -> int:
        deleted = self._db.execute("DELETE FROM listens WHERE user_id = ?", (user_id,)).rowcount
        deleted += self._db.execute("DELETE FROM plays WHERE user_id = ?", (user_id,)).rowcount
        self._db.execute("DELETE FROM live_seen WHERE user_id = ?", (user_id,))
        return deleted

    # Все прослушивания пользователя за дни :s..:e — единый набор, по которому считается статистика:
    # замеченные вживую (каждый повтор — отдельно, время — сколько реально слушали) плюс история Яндекса
    # там, где бот вживую ничего не видел (бот был выключен, трек играл не через Ynison): такой трек
    # засчитывается один раз за день, время — по длительности. Соседние дни проверяются тоже: день в истории
    # Яндекса может быть по времени пользователя, а не по Москве.
    _PLAYS = """
        SELECT day, track_id, context, ms FROM plays WHERE user_id = :u AND day BETWEEN :s AND :e
        UNION ALL
        SELECT l.day, l.track_id, MIN(l.context), NULL FROM listens l
        WHERE l.user_id = :u AND l.day BETWEEN :s AND :e AND NOT EXISTS (
            SELECT 1 FROM live_seen x WHERE x.user_id = :u AND x.track_id = l.track_id
            AND x.day BETWEEN date(l.day, '-1 day') AND date(l.day, '+1 day'))
        GROUP BY l.day, l.track_id"""
    _ALL_TIME = {"s": "0000-00-00", "e": "9999-99-99"}

    def _q(self, sql: str, params: dict) -> list[tuple]:
        return self._db.execute(sql, params).fetchall()

    def listening_since(self, user_id: int) -> str | None:
        return self._q(f"SELECT MIN(day) FROM ({self._PLAYS})", {"u": user_id, **self._ALL_TIME})[0][0]

    def listening_days(self, user_id: int) -> list[str]:
        return [r[0] for r in self._q(f"SELECT DISTINCT day FROM ({self._PLAYS}) ORDER BY day",
                                      {"u": user_id, **self._ALL_TIME})]

    def listening_stats(self, user_id: int, start: str, end: str, top: int = 10) -> dict:
        """Статистика за дни start..end включительно по единому набору прослушиваний (_PLAYS)."""
        args = {"u": user_id, "s": start, "e": end, "top": top}
        plays = self._PLAYS
        total, ms, estimated = self._q(
            f"SELECT COUNT(*), COALESCE(SUM(COALESCE(p.ms, m.duration_ms, 0)), 0), "
            f"COALESCE(SUM(p.ms IS NULL), 0) FROM ({plays}) p LEFT JOIN track_meta m USING (track_id)", args)[0]
        tracks, artists = self._q(
            f"SELECT COUNT(DISTINCT p.track_id), COUNT(DISTINCT a.artist_id) FROM ({plays}) p "
            "LEFT JOIN track_artists a USING (track_id)", args)[0]
        by_day = dict(self._q(f"SELECT day, COUNT(*) FROM ({plays}) GROUP BY day", args))
        top_artists = self._q(
            f"SELECT a.artist_id, MAX(a.name), COUNT(*) c FROM ({plays}) p JOIN track_artists a USING (track_id) "
            "GROUP BY a.artist_id ORDER BY c DESC, MAX(a.name) LIMIT :top", args)
        top_tracks = self._q(
            f"SELECT p.track_id, COUNT(*) c FROM ({plays}) p GROUP BY p.track_id ORDER BY c DESC, "
            "MAX(p.day) DESC LIMIT :top", args)
        top_albums = self._q(
            f"SELECT m.album_id, MAX(m.album), MAX(m.cover_uri), COUNT(*) c FROM ({plays}) p "
            "JOIN track_meta m USING (track_id) WHERE m.album_id IS NOT NULL GROUP BY m.album_id "
            "ORDER BY c DESC LIMIT :top", args)
        genres = self._q(
            f"SELECT m.genre, COUNT(*) c FROM ({plays}) p JOIN track_meta m USING (track_id) "
            "WHERE m.genre IS NOT NULL AND m.genre != '' GROUP BY m.genre ORDER BY c DESC", args)
        sources = self._q(
            "SELECT COALESCE(c.type, CASE WHEN p.context = 'none' THEN 'other' ELSE substr(p.context, 1, "
            f"instr(p.context, ':') - 1) END) t, COUNT(*) n FROM ({plays}) p LEFT JOIN contexts c "
            "ON c.key = p.context GROUP BY t ORDER BY n DESC", args)
        top_sources = self._q(
            f"SELECT p.context, MAX(c.type), MAX(c.title), COUNT(*) n FROM ({plays}) p LEFT JOIN contexts c "
            "ON c.key = p.context WHERE p.context != 'none' GROUP BY p.context ORDER BY n DESC LIMIT 5", args)
        # Новое — то, что впервые прозвучало в этом периоде (за всё время наблюдений).
        ever = {"u": user_id, **self._ALL_TIME, "ps": start, "pe": end}
        new_tracks = self._q(
            f"SELECT COUNT(*) FROM (SELECT track_id FROM ({plays}) GROUP BY track_id "
            "HAVING MIN(day) BETWEEN :ps AND :pe)", ever)[0][0]
        new_artists = self._q(
            f"SELECT a.artist_id, MAX(a.name) FROM ({plays}) p JOIN track_artists a USING (track_id) "
            "GROUP BY a.artist_id HAVING MIN(p.day) BETWEEN :ps AND :pe ORDER BY COUNT(*) DESC", ever)
        return {
            "plays": total, "minutes": ms // 60000, "estimated": estimated, "tracks": tracks, "artists": artists,
            "by_day": by_day,
            "top_artists": [{"id": i, "name": n, "plays": c} for i, n, c in top_artists],
            "top_tracks": [{"id": i, "plays": c} for i, c in top_tracks],
            "top_albums": [{"id": i, "title": t, "cover_uri": cov, "plays": c} for i, t, cov, c in top_albums],
            "genres": [{"id": g, "plays": c} for g, c in genres],
            "sources": [{"type": t, "plays": n} for t, n in sources],
            "top_sources": [{"key": k, "type": t, "title": title, "plays": n} for k, t, title, n in top_sources],
            "new_tracks": new_tracks,
            "new_artists": [{"id": i, "name": n} for i, n in new_artists],
        }

    def track_info(self, track_ids: list[str]) -> dict[str, tuple[str, list[tuple[str, str]]]]:
        """{трек: (название, [(id исполнителя, имя), …])} из кэша данных треков."""
        result: dict[str, tuple[str, list[tuple[str, str]]]] = {}
        for track_id in track_ids:
            row = self._one("SELECT title FROM track_meta WHERE track_id = ?", track_id)
            if row and row[0]:
                artists = [(a, n) for a, n in self._all(
                    "SELECT artist_id, name FROM track_artists WHERE track_id = ? ORDER BY pos", track_id) if n]
                result[track_id] = (row[0], artists)
        return result

    def album_title(self, album_id: str) -> str | None:
        row = self._one("SELECT album FROM track_meta WHERE album_id = ? AND album IS NOT NULL LIMIT 1", album_id)
        return row[0] if row else None

    def artist_name(self, artist_id: str) -> str | None:
        row = self._one("SELECT name FROM track_artists WHERE artist_id = ? AND name IS NOT NULL LIMIT 1", artist_id)
        return row[0] if row else None

    def stats_users(self) -> list[int]:
        return [r[0] for r in self._all("SELECT user_id FROM user_settings WHERE key = 'stats' AND value = '1'")]

    # ---------- общие плейлисты (bot/shared.py) ----------

    def create_shared(self, title: str, owner: int, code: str) -> int:
        cur = self._db.execute("INSERT INTO shared (title, owner, code, created_at) VALUES (?, ?, ?, ?)",
                               (title, owner, code, int(time.time())))
        return int(cur.lastrowid)

    def _shared_row(self, row: tuple | None) -> dict | None:
        if row is None:
            return None
        return dict(zip(("id", "title", "owner", "code", "created_at", "synced_at"), row, strict=True))

    def get_shared(self, shared_id: int) -> dict | None:
        return self._shared_row(self._one(
            "SELECT id, title, owner, code, created_at, synced_at FROM shared WHERE id = ?", shared_id))

    def shared_by_code(self, code: str) -> dict | None:
        return self._shared_row(self._one(
            "SELECT id, title, owner, code, created_at, synced_at FROM shared WHERE code = ?", code))

    def shared_ids(self) -> list[int]:
        return [r[0] for r in self._all("SELECT id FROM shared ORDER BY id")]

    def shared_for_user(self, user_id: int) -> list[dict]:
        rows = self._all("SELECT s.id, s.title, s.owner, s.code, s.created_at, s.synced_at FROM shared s "
                         "JOIN shared_members m ON m.shared_id = s.id WHERE m.user_id = ? ORDER BY s.id", user_id)
        return [self._shared_row(r) for r in rows]

    def set_shared_synced(self, shared_id: int) -> None:
        self._db.execute("UPDATE shared SET synced_at = ? WHERE id = ?", (int(time.time()), shared_id))

    def set_shared_owner(self, shared_id: int, owner: int) -> None:
        self._db.execute("UPDATE shared SET owner = ? WHERE id = ?", (owner, shared_id))

    def delete_shared(self, shared_id: int) -> None:
        self._db.execute("DELETE FROM shared_seen WHERE shared_id = ?", (shared_id,))
        self._db.execute("DELETE FROM shared_tracks WHERE shared_id = ?", (shared_id,))
        self._db.execute("DELETE FROM shared_members WHERE shared_id = ?", (shared_id,))
        self._db.execute("DELETE FROM shared WHERE id = ?", (shared_id,))

    def add_shared_member(self, shared_id: int, user_id: int, kind: int) -> None:
        self._db.execute("INSERT OR REPLACE INTO shared_members (shared_id, user_id, kind, joined_at) "
                         "VALUES (?, ?, ?, ?)", (shared_id, user_id, kind, int(time.time())))
        self._db.execute("DELETE FROM shared_seen WHERE shared_id = ? AND user_id = ?", (shared_id, user_id))

    def remove_shared_member(self, shared_id: int, user_id: int) -> None:
        self._db.execute("DELETE FROM shared_members WHERE shared_id = ? AND user_id = ?", (shared_id, user_id))
        self._db.execute("DELETE FROM shared_seen WHERE shared_id = ? AND user_id = ?", (shared_id, user_id))

    def shared_members(self, shared_id: int) -> list[dict]:
        rows = self._all("SELECT user_id, kind, joined_at, synced, error FROM shared_members WHERE shared_id = ? "
                         "ORDER BY joined_at, user_id", shared_id)
        return [dict(zip(("user_id", "kind", "joined_at", "synced", "error"), r, strict=True)) for r in rows]

    def set_shared_member_error(self, shared_id: int, user_id: int, error: str | None) -> None:
        self._db.execute("UPDATE shared_members SET error = ? WHERE shared_id = ? AND user_id = ?",
                         (error, shared_id, user_id))

    def shared_tracks(self, shared_id: int) -> list[tuple[str, str | None, int]]:
        """[(трек, альбом или None, кто добавил)] в порядке общего плейлиста."""
        return [(r[0], r[1], r[2]) for r in self._all(
            "SELECT track_id, album_id, added_by FROM shared_tracks WHERE shared_id = ? ORDER BY pos", shared_id)]

    def set_shared_tracks(self, shared_id: int, tracks: list[tuple[str, str | None, int]]) -> None:
        self._db.execute("BEGIN")
        try:
            self._db.execute("DELETE FROM shared_tracks WHERE shared_id = ?", (shared_id,))
            self._db.executemany(
                "INSERT INTO shared_tracks (shared_id, pos, track_id, album_id, added_by) VALUES (?, ?, ?, ?, ?)",
                [(shared_id, i, t, a, by) for i, (t, a, by) in enumerate(tracks)])
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def shared_seen(self, shared_id: int, user_id: int) -> set[str]:
        return {r[0] for r in self._all(
            "SELECT track_id FROM shared_seen WHERE shared_id = ? AND user_id = ?", shared_id, user_id)}

    def set_shared_seen(self, shared_id: int, user_id: int, track_ids: set[str]) -> None:
        self._db.execute("BEGIN")
        try:
            self._db.execute("DELETE FROM shared_seen WHERE shared_id = ? AND user_id = ?", (shared_id, user_id))
            self._db.executemany("INSERT INTO shared_seen (shared_id, user_id, track_id) VALUES (?, ?, ?)",
                                 [(shared_id, user_id, t) for t in track_ids])
            self._db.execute("UPDATE shared_members SET synced = 1, error = NULL WHERE shared_id = ? AND user_id = ?",
                             (shared_id, user_id))
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    # ---------- журнал действий админа ----------

    def add_audit(self, actor: int, action: str, target: int | None = None, details: str | None = None) -> None:
        self._db.execute("INSERT INTO audit (at, actor, action, target, details) VALUES (?, ?, ?, ?, ?)",
                         (int(time.time()), actor, action, target, details))
        self._db.execute("DELETE FROM audit WHERE id <= (SELECT MAX(id) - 2000 FROM audit)")

    def audit(self, limit: int = 100) -> list[dict]:
        rows = self._all("SELECT at, actor, action, target, details FROM audit ORDER BY id DESC LIMIT ?", limit)
        return [dict(zip(("at", "actor", "action", "target", "details"), r, strict=True)) for r in rows]

    # ---------- служебное ----------

    def get_meta(self, key: str) -> str | None:
        row = self._one("SELECT value FROM meta WHERE key = ?", key)
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    def _forget_unparsed_live(self) -> None:
        """Однократно: в первой версии точного подсчёта играющий трек принимался за «паузу» (Ynison не присылает
        paused=false), и треки только помечались «виденными вживую», не засчитываясь. Эти пометки убираем —
        пусть такие дни доберутся из истории Яндекса, а не пропадут."""
        if self.get_meta("live_seen_fixed"):
            return
        self._db.execute("DELETE FROM live_seen WHERE NOT EXISTS (SELECT 1 FROM plays p WHERE p.user_id = "
                         "live_seen.user_id AND p.track_id = live_seen.track_id AND p.day = live_seen.day)")
        self.set_meta("live_seen_fixed", "1")

    def _import_json(self, legacy: Path) -> None:
        """Однократно переносит настройки из прежнего storage.json (кэш file_id не переносим — он без аккаунта)."""
        if self.get_meta("json_imported") or not legacy.exists():
            return
        try:
            data = json.loads(legacy.read_text("utf-8"))
            targets = {int(u): int(k) for u, k in (data.get("upload_targets") or {}).items()}
        except (OSError, ValueError, TypeError, AttributeError):
            log.exception("Не удалось прочитать %s — старые настройки не перенесены", legacy)
            targets = {}
        for user_id, kind in targets.items():
            if self.get_upload_target(user_id) is None:
                self.set_upload_target(user_id, kind)
        self.set_meta("json_imported", "1")
        log.info("Настройки из %s перенесены в базу", legacy.name)
