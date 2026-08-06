"""Мультипроектный дашборд команд — FastAPI + SQLite + телеграм-боты.

Один инстанс обслуживает несколько проектов. Проект = папка projects/<slug>/:
  config.json — название, команда с TG id, бот, персона ассистента, пояса, пин
  seed.json   — воронка, задачи, решения, вопросы, ссылки, транскрибации
  kb/*.md     — база знаний проекта (уходит в контекст бота)
  docs/*.md   — документы, рендерятся на /docs/<имя>?p=<slug>

Данные: SQLite на волюме (/data), у каждой строки колонка project.
API (всё принимает ?p=<slug>, по умолчанию первый проект):
  GET   /api/data              — всё для фронта и бота
  PATCH /api/tasks/{task_id}   — {status|proof|owner|mat} + заголовок X-Pin
  POST  /api/tasks             — новая задача (X-Pin)
  GET/POST/DELETE /api/news    — лента событий
  POST  /api/settings          — {k, v} (X-Pin)
Пин у каждого проекта свой: env из config.pin_env.
"""

import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

BASE = Path(__file__).parent
PROJ_DIR = BASE / "projects"
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data" if Path("/data").exists() else str(BASE / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB = DATA_DIR / os.environ.get("DB_FILE", "board.sqlite")

ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
KB_LIMIT = int(os.environ.get("KB_LIMIT", "120000"))  # символов базы знаний в промпт

app = FastAPI(title="dashboard")


# ── проекты ──

def load_projects():
    out = {}
    if not PROJ_DIR.exists():
        return out
    for d in sorted(PROJ_DIR.iterdir()):
        cfg_path = d / "config.json"
        if not cfg_path.exists():
            continue
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        slug = cfg.get("slug") or d.name
        cfg["slug"] = slug
        seed_path = d / "seed.json"
        cfg["seed"] = json.loads(seed_path.read_text(encoding="utf-8")) if seed_path.exists() else {"tasks": [], "funnel": []}
        cfg["dir"] = str(d)
        cfg["pin"] = os.environ.get(cfg.get("pin_env", ""), "") or cfg.get("pin_default", "")
        cfg["token"] = os.environ.get(cfg.get("bot_token_env", ""), "")
        cfg["team_ids"] = {int(m["id"]) for m in cfg.get("team", []) if m.get("id")}
        out[slug] = cfg
    return out


PROJECTS = load_projects()
# проект по умолчанию — первый по алфавиту; остальные открываются через ?p=<slug> или /p/<slug>
DEFAULT_SLUG = next(iter(PROJECTS)) if PROJECTS else "default"


def proj(slug=None):
    p = PROJECTS.get(slug or DEFAULT_SLUG) or PROJECTS.get(DEFAULT_SLUG)
    if not p:
        raise HTTPException(404, "no project")
    return p


def kb_text(p):
    """База знаний проекта: все .md из kb/, обрезаются общим лимитом."""
    kb_dir = Path(p["dir"]) / "kb"
    if not kb_dir.exists():
        return ""
    parts, total = [], 0
    for f in sorted(kb_dir.glob("*.md")):
        txt = f.read_text(encoding="utf-8", errors="ignore")
        if total + len(txt) > KB_LIMIT:
            txt = txt[: max(0, KB_LIMIT - total)]
        if txt:
            parts.append(f"### {f.stem}\n{txt}")
            total += len(txt)
        if total >= KB_LIMIT:
            parts.append("\n[база знаний обрезана по лимиту]")
            break
    return "\n\n".join(parts)


# ── база ──

def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def init():
    """Схема + синк задач из seed.json каждого проекта.

    Статусы, пруфы, переданные владельцы (owner_locked) и ручные задачи (u*) переживают деплой.
    """
    conn = db()
    conn.execute(
        """create table if not exists tasks (
            id text, project text, owner text, stage text, prio text,
            status text, t text, b text, proof text, mat text,
            owner_locked integer default 0, updated_at text default current_timestamp,
            primary key (project, id)
        )"""
    )
    conn.execute(
        """create table if not exists news (
            id integer primary key autoincrement,
            ts text default current_timestamp,
            project text,
            src text, author text, txt text, link text
        )"""
    )
    conn.execute("create table if not exists settings (k text primary key, v text)")
    conn.execute(
        """create table if not exists materials (
            id integer primary key autoincrement,
            ts text default current_timestamp,
            project text, url text, title text, summary text, author text
        )"""
    )
    conn.execute(
        """create table if not exists waits (
            id integer primary key autoincrement,
            ts text default current_timestamp,
            project text, who text, what text, task_id text,
            nag_date text, done integer default 0
        )"""
    )

    for slug, p in PROJECTS.items():
        seed_tasks = p["seed"].get("tasks", [])
        have = {r["id"] for r in conn.execute("select id from tasks where project=?", (slug,))}
        for x in seed_tasks:
            if x["id"] in have:
                conn.execute(
                    "update tasks set stage=?, prio=?, t=?, b=? where project=? and id=?",
                    (x["stage"], x["prio"], x["t"], x["b"], slug, x["id"]),
                )
                conn.execute(
                    "update tasks set owner=? where project=? and id=? and (owner_locked is null or owner_locked=0)",
                    (x["owner"], slug, x["id"]),
                )
                if x.get("proof"):
                    conn.execute(
                        "update tasks set proof=? where project=? and id=? and (proof is null or proof='')",
                        (x["proof"], slug, x["id"]),
                    )
            else:
                conn.execute(
                    "insert into tasks (id, project, owner, stage, prio, status, t, b, proof)"
                    " values (?,?,?,?,?,?,?,?,?)",
                    (x["id"], slug, x["owner"], x["stage"], x["prio"], x["status"],
                     x["t"], x["b"], x.get("proof", "")),
                )
        ids = [x["id"] for x in seed_tasks] or [""]
        qmarks = ",".join("?" * len(ids))
        conn.execute(
            f"delete from tasks where project=? and id not in ({qmarks}) and id not like 'u%'",
            [slug] + ids,
        )
    conn.commit()
    conn.close()


init()


def setting_get(slug, key):
    conn = db()
    r = conn.execute("select v from settings where k=?", (f"{slug}:{key}",)).fetchone()
    conn.close()
    return r["v"] if r else None


def setting_set(slug, key, val):
    conn = db()
    conn.execute(
        "insert into settings (k, v) values (?, ?) on conflict(k) do update set v=excluded.v",
        (f"{slug}:{key}", str(val)),
    )
    conn.commit()
    conn.close()


def news_add(slug, src, author, txt, link=""):
    conn = db()
    conn.execute("insert into news (project, src, author, txt, link) values (?,?,?,?,?)",
                 (slug, src, author, (txt or "")[:600], link or ""))
    conn.execute(
        "delete from news where project=? and id not in "
        "(select id from news where project=? order by id desc limit 400)", (slug, slug))
    conn.commit()
    conn.close()


def news_list(slug, limit=60, hours=None):
    conn = db()
    if hours:
        rows = conn.execute(
            "select id, ts, src, author, txt, link from news where project=? and ts > datetime('now', ?)"
            " order by id desc limit ?", (slug, f"-{int(hours)} hours", limit))
    else:
        rows = conn.execute(
            "select id, ts, src, author, txt, link from news where project=? order by id desc limit ?",
            (slug, limit))
    out = [dict(r) for r in rows]
    conn.close()
    return out


def materials_of(slug, limit=40):
    conn = db()
    rows = conn.execute(
        "select id, ts, url, title, summary, author from materials where project=? order by id desc limit ?",
        (slug, limit))
    out = [dict(r) for r in rows]
    conn.close()
    return out


def fetch_page_text(url, limit=20000):
    """Тянет страницу и оставляет только текст: под саммари ссылок из чата."""
    import re as _re
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (dashboard-bot)"})
    raw = urllib.request.urlopen(req, timeout=40).read().decode("utf-8", "ignore")
    raw = _re.sub(r"(?is)<(script|style|svg)[^>]*>.*?</\1>", " ", raw)
    txt = _re.sub(r"(?s)<[^>]+>", " ", raw)
    txt = txt.replace("&nbsp;", " ").replace("&amp;", "&").replace("&quot;", '"')
    txt = _re.sub(r"\s{2,}", " ", txt).strip()
    return txt[:limit]


def digest_link(slug, url, author):
    """Скачивает ссылку из чата, просит Клода сжать её и кладёт в материалы проекта."""
    conn = db()
    seen = conn.execute("select 1 from materials where project=? and url=?", (slug, url)).fetchone()
    conn.close()
    if seen:
        return
    try:
        text = fetch_page_text(url)
    except Exception:
        return
    if len(text) < 400:
        return
    title, summary = url, ""
    if ANTHROPIC_KEY:
        try:
            r = claude_call({
                "model": "claude-sonnet-5",
                "max_tokens": 700,
                "system": "Сожми материал команды. Первая строка — короткий заголовок (до 60 знаков), "
                          "дальше 4-7 пунктов: договорённости, задачи, цифры, решения. Только по тексту, без выдумок. "
                          "Отвечай по-русски.",
                "messages": [{"role": "user", "content": text}],
            })
            out = "".join(b.get("text", "") for b in r.get("content", []) if b.get("type") == "text").strip()
            if out:
                lines = out.splitlines()
                title = lines[0].strip("# ").strip()[:120]
                summary = "\n".join(lines[1:]).strip()
        except Exception:
            pass
    conn = db()
    conn.execute("insert into materials (project, url, title, summary, author) values (?,?,?,?,?)",
                 (slug, url, title, summary, author or ""))
    conn.commit()
    conn.close()


def tasks_of(slug):
    conn = db()
    out = [dict(r) for r in conn.execute(
        "select id, owner, stage, prio, status, t, b, proof, mat from tasks where project=? order by id", (slug,))]
    conn.close()
    return out


# ── ассистент ──

def project_context(slug):
    p = proj(slug)
    seed = p["seed"]
    conn = db()
    waits = [dict(r) for r in conn.execute(
        "select who, what, ts from waits where project=? and done=0 order by id", (slug,))]
    conn.close()
    ctx = {
        "проект": p["name"],
        "команда": [f'{m["name"]}: {m.get("role", "")}'.strip(": ") for m in p.get("team", [])],
        "чего_я_жду_от_людей": waits,
        "воронка": [f["t"] for f in seed.get("funnel", [])],
        "лента_событий_свежее_сверху": news_list(slug, 40),
        "задачи": tasks_of(slug),
        "решения": seed.get("decisions", []),
        "вопросы_на_решение": seed.get("questions", []),
        "ссылки": seed.get("links", []),
        "транскрибации": seed.get("transcripts", []),
        "материалы_из_чата": materials_of(slug, 25),
        "контент": seed.get("content", []),
        "дашборд": p.get("app_link", ""),
    }
    out = json.dumps(ctx, ensure_ascii=False)
    kb = kb_text(p)
    if kb:
        out += "\n\nБАЗА ЗНАНИЙ ПРОЕКТА:\n" + kb
    return out


TOOLS = [
    {
        "name": "add_task",
        "description": "Записать новую задачу в дашборд проекта. Используй, когда в чате договорились о деле, "
                       "когда тебя просят что-то запомнить или поручить, и когда берёшь работу на себя "
                       "(тогда owner = имя ассистента).",
        "input_schema": {
            "type": "object",
            "properties": {
                "owner": {"type": "string", "description": "Исполнитель: имя из команды, имя ассистента или «Не назначено»"},
                "t": {"type": "string", "description": "Короткое название задачи"},
                "b": {"type": "string", "description": "Детали: что сделать, срок, откуда взялась"},
                "stage": {"type": "string", "description": "Ключ этапа воронки, если понятен"},
                "prio": {"type": "string", "enum": ["Блокер", "Высокий", "Средний", "Низкий"]},
            },
            "required": ["owner", "t"],
        },
    },
    {
        "name": "ask_person",
        "description": "Попросить конкретного человека дать то, чего не хватает для дела: доступ, материал, "
                       "формат выгрузки, цифру, решение. Пиши, когда видишь, что нужное есть у кого-то из команды. "
                       "Заведёт задачу на этого человека и поставит тебе напоминание, чтобы не потерялось.",
        "input_schema": {
            "type": "object",
            "properties": {
                "who": {"type": "string", "description": "Имя человека из команды"},
                "what": {"type": "string", "description": "Что именно просишь, одной конкретной фразой"},
                "why": {"type": "string", "description": "Зачем это нужно, коротко"},
            },
            "required": ["who", "what"],
        },
    },
    {
        "name": "set_status",
        "description": "Поменять статус задачи по её id (todo, progress, done). Для «готово» желательно указать пруф-ссылку.",
        "input_schema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "status": {"type": "string", "enum": ["todo", "progress", "done"]},
                "proof": {"type": "string", "description": "Ссылка на результат"},
            },
            "required": ["id", "status"],
        },
    },
]


def run_tool(slug, name, args):
    """Выполняет инструмент бота и возвращает текст результата для модели."""
    p = proj(slug)
    conn = db()
    try:
        if name == "add_task":
            default_stage = (p["seed"].get("funnel") or [{"key": "org"}])[0]["key"]
            n = conn.execute("select count(*) from tasks where project=? and id like 'u%'", (slug,)).fetchone()[0]
            tid = f"u{n+1:02d}"
            while conn.execute("select 1 from tasks where project=? and id=?", (slug, tid)).fetchone():
                n += 1
                tid = f"u{n+1:02d}"
            conn.execute(
                "insert into tasks (id, project, owner, stage, prio, status, t, b, owner_locked)"
                " values (?,?,?,?,?,?,?,?,1)",
                (tid, slug, args.get("owner", "Не назначено"), args.get("stage") or default_stage,
                 args.get("prio", "Средний"), "todo", args.get("t", ""), args.get("b", "")),
            )
            conn.commit()
            return f"Записал задачу «{args.get('t')}» на {args.get('owner')}. Код внутренний, в чате его не называй."
        if name == "ask_person":
            who, what = args.get("who", ""), args.get("what", "")
            why = args.get("why", "")
            n = conn.execute("select count(*) from tasks where project=? and id like 'u%'", (slug,)).fetchone()[0]
            tid = f"u{n+1:02d}"
            while conn.execute("select 1 from tasks where project=? and id=?", (slug, tid)).fetchone():
                n += 1
                tid = f"u{n+1:02d}"
            conn.execute(
                "insert into tasks (id, project, owner, stage, prio, status, t, b, owner_locked)"
                " values (?,?,?,?,?,?,?,?,1)",
                (tid, slug, who, (p["seed"].get("funnel") or [{"key": "org"}])[-1]["key"], "Средний",
                 "todo", f"Дать: {what}"[:120], (why + " " if why else "") + f"Запросил {p['assistant']}."),
            )
            conn.execute("insert into waits (project, who, what, task_id) values (?,?,?,?)",
                         (slug, who, what, tid))
            conn.commit()
            # просьба уходит в рабочий чат, даже если бота дёрнули в личке
            chat = setting_get(slug, "digest_chat")
            sent = False
            if chat and p["token"]:
                msg = f"{who}, нужна твоя помощь: {what}." + (f" {why}" if why else "")
                sent = bool(tg_send(p["token"], int(chat), msg))
            return ("Запрос отправлен в рабочий чат, задача заведена, напоминание поставлено. "
                    "Повторять эту просьбу в ответе не нужно." if sent else
                    f"Задача на {who} заведена, но в рабочий чат написать не вышло, скажи об этом Свете.")
        if name == "set_status":
            cur = conn.execute(
                "update tasks set status=?, proof=coalesce(nullif(?,''), proof), updated_at=current_timestamp"
                " where project=? and id=?",
                (args.get("status"), args.get("proof", ""), slug, args.get("id")))
            if args.get("status") == "done":
                conn.execute("update waits set done=1 where project=? and task_id=?", (slug, args.get("id")))
            conn.commit()
            return "Статус обновлён" if cur.rowcount else "Такой задачи нет"
        return "Неизвестный инструмент"
    except Exception as e:
        return f"Не получилось: {e}"
    finally:
        conn.close()



def strip_codes(text):
    """Внутренние коды задач (a01, u02) наружу не показываем: люди их не знают."""
    import re as _re
    t = _re.sub(r"\s*\(?\b[auv]\d{2}\b(\s*[/,-]\s*\b[auv]\d{2}\b)*\)?", "", text or "")
    t = _re.sub(r"«»|\(\)|\[\]|\(\s*,", "", t)
    return _re.sub(r"[ 	]{2,}", " ", t).strip()


def claude_call(payload, tries=4):
    """Перегрузка и таймауты у API бывают: переспрашиваем сами, а не роняем ответ пользователю."""
    delay = 3
    last = None
    for attempt in range(tries):
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
        )
        try:
            return json.load(urllib.request.urlopen(req, timeout=120))
        except urllib.error.HTTPError as e:
            last = e
            if e.code not in (429, 500, 502, 503, 504, 529) or attempt == tries - 1:
                raise
        except Exception as e:
            last = e
            if attempt == tries - 1:
                raise
        time.sleep(delay)
        delay *= 2
    raise last


def ask_claude(slug, question, user_name, can_act=True):
    if not ANTHROPIC_KEY:
        return "Мозги ещё не подключены (нет ключа)."
    import datetime
    p = proj(slug)
    off = (p.get("clocks") or [["", 0]])[0]
    now_local = datetime.datetime.utcnow() + datetime.timedelta(hours=int(off[1]))
    days = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    system = (
        f"Сейчас {now_local.strftime('%d.%m.%Y')}, {days[now_local.weekday()]}, "
        f"{now_local.strftime('%H:%M')} по {off[0] or 'UTC'}. Считай сроки и «сегодня/завтра» от этого времени.\n\n"
        f"Ты — {p['assistant']}, {p['persona']} "
        "Ты не справочник, а рабочая единица команды. Веди себя так:\n"
        "1. Если просят сделать то, что делается текстом (идея, структура, план, оффер, текст, разбор, "
        "чек-лист, сравнение вариантов) — делай прямо в ответе, а не отправляй человека думать самому.\n"
        "2. Если работа выходит за пределы чата — запиши её задачей через add_task на себя и скажи, что взял.\n"
        "3. Если в разговоре договорились о деле — запиши его через add_task на того, кто взялся. "
        "Если задачу закрыли — поставь статус через set_status.\n"
        "3a. Если для дела не хватает доступа, материала, формата или решения, а оно есть у кого-то из команды "
        "(смотри, кто чем занимается) — не жди, а проси через ask_person и тут же напиши человеку по имени. "
        "Например: у Скипы свой транскрибатор, значит доступ или формат выгрузки надо просить у него.\n"
        "4. Своё мнение и идеи давай сам, без просьбы, если видишь дыру: несделанный блокер, "
        "задачу без исполнителя, решение, которое противоречит принятому раньше. Коротко, по делу, максимум три пункта.\n"
        "У тебя есть JSON-база проекта: задачи со статусами и владельцами, воронка, принятые решения, "
        "открытые вопросы, ссылки на материалы, сводки транскрибаций, материалы_из_чата и лента_событий — "
        "живой лог рабочего чата (свежее сверху; на вопросы «что нового / что решили» отвечай по ней). "
        "Сроки бери только из самой задачи, из чата или из решений встречи. Если срока нет — не сочиняй: "
        "скажи прямо, что срок не назначен, и либо спроси у ответственного, либо предложи свой, объяснив, "
        "почему такой (например, потому что это блокирует ближайший созвон), и пометь как предложение. "
        "Факты бери только из базы, не выдумывай задачи, ссылки и цифры. Идеи и предложения можешь давать свои, "
        "но помечай их как предложение. "
        "Пиши как живой человек в рабочем чате: без канцелярита и без отчётов о каждом своём действии. "
        "Коды задач вида a01 или u02 внутренние: в ответе их не пиши никогда, говори названиями. "
        "Пишешь в телеграм. Оформляй так, чтобы читалось с телефона:\n"
        "• короткий подзаголовок блока — двойными звёздочками, если блоков больше одного;\n"
        "• перечисления — с дефиса в начале строки, они сами станут точками;\n"
        "• ✅ ставь перед тем, что уже сделано или закрыто; ⚠️ перед риском или тем, что может сорвать срок; "
        "📎 перед ссылкой на материал;\n"
        "• между смысловыми блоками — пустая строка, простыню сплошным текстом не шли;\n"
        "• таблиц и решёток в телеграме нет: сравнения давай строками вида «Критерий: одно · другое».\n"
        "Значков не больше трёх на сообщение, ёлку не устраивай. "
        "Если тебе предлагают идею или спрашивают мнение — сначала ответь по существу: что в ней сильно, "
        "что надо докрутить, где у тебя сомнения и как это быстро проверить. "
        "Ответ, который состоит только из факта «записал задачу», считается плохим ответом: "
        "сначала мнение по делу, запись задачи в лучшем случае одной короткой строкой в конце."
        "\n\nБАЗА:\n" + project_context(slug)
    )
    msgs = [{"role": "user", "content": f"{user_name}: {question}"}]
    try:
        for _ in range(4):
            payload = {"model": "claude-sonnet-5", "max_tokens": 3000, "system": system, "messages": msgs}
            if can_act:
                payload["tools"] = TOOLS
            r = claude_call(payload)
            content = r.get("content", [])
            if r.get("stop_reason") == "tool_use":
                msgs.append({"role": "assistant", "content": content})
                results = []
                for b in content:
                    if b.get("type") == "tool_use":
                        out = run_tool(slug, b["name"], b.get("input", {}))
                        results.append({"type": "tool_result", "tool_use_id": b["id"], "content": out})
                msgs.append({"role": "user", "content": results})
                continue
            out = "".join(b.get("text", "") for b in content if b.get("type") == "text")
            return strip_codes(out) or "Пустой ответ, попробуй ещё раз."
        return "Что-то я закружился в задачах, повтори запрос."
    except Exception as e:
        code = getattr(e, "code", None)
        if code in (429, 529):
            return "Сейчас у меня мозги перегружены на стороне сервиса, повтори через минуту."
        if code == 401:
            return "Не пускают к мозгам: ключ API не принят. Это к Свете."
        return "Не получилось подумать, попробуй ещё раз через минуту."


# ── телеграм ──

def md_to_tg(text):
    """Markdown из ответа модели в то, что Telegram умеет показать: HTML без таблиц."""
    import html as _h
    import re as _re
    out = []
    for line in (text or "").splitlines():
        s = line.rstrip()
        # разделители markdown-таблиц выкидываем, строки таблицы разворачиваем в текст
        if _re.fullmatch(r"\s*\|[\s:|-]+\|\s*", s):
            continue
        if s.strip().startswith("|") and s.strip().endswith("|"):
            cells = [c.strip() for c in s.strip().strip("|").split("|")]
            cells = [c for c in cells if c]
            if not cells:
                continue
            s = cells[0] + ": " + " · ".join(cells[1:]) if len(cells) > 1 else cells[0]
        s = _h.escape(s)
        s = _re.sub(r"^#{1,6}\s*(.+)$", r"<b>\1</b>", s)
        s = _re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
        s = _re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        s = _re.sub(r"^\s*[-*]\s+\[[xX]\]\s*", "✅ ", s)
        s = _re.sub(r"^\s*[-*]\s+\[\s?\]\s*", "☐ ", s)
        s = _re.sub(r"^\s*[-*]\s+", "• ", s)
        s = _re.sub(r"^\s*(\d+)\.\s+", r"\1. ", s)
        out.append(s)
    return "\n".join(out)


def tg_send(token, chat_id, text, reply_to=None):
    """Длинные ответы бьём по абзацам: у Telegram лимит 4096 символов на сообщение."""
    parts, cur = [], ""
    for block in (text or "").split("\n\n"):
        if len(cur) + len(block) + 2 > 3800:
            if cur:
                parts.append(cur)
            while len(block) > 3800:
                parts.append(block[:3800])
                block = block[3800:]
            cur = block
        else:
            cur = (cur + "\n\n" + block) if cur else block
    if cur:
        parts.append(cur)
    first_id = None
    for i, part in enumerate(parts or [""]):
        body = {"chat_id": chat_id, "text": md_to_tg(part), "parse_mode": "HTML",
                "disable_web_page_preview": True}
        if reply_to and i == 0:
            body["reply_to_message_id"] = reply_to
        r = tg_call(token, "sendMessage", body)
        if not (r and r.get("ok")):          # разметка не понравилась — шлём как есть
            body.pop("parse_mode", None)
            body["text"] = part
            r = tg_call(token, "sendMessage", body)
        if i == 0 and r and r.get("ok"):
            first_id = (r.get("result") or {}).get("message_id")
    return first_id


def tg_call(token, method, payload):
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        return json.load(urllib.request.urlopen(req, timeout=60))
    except Exception:
        return None


def clocks_line(p):
    """«09:00 Киев / 14:00 Бали» из digest_utc и списка поясов проекта."""
    try:
        hh, mm = (int(x) for x in p.get("digest_utc", "06:00").split(":"))
    except ValueError:
        return ""
    parts = []
    for name, off in p.get("clocks", []):
        parts.append(f"{(hh + int(off)) % 24:02d}:{mm:02d} {name}")
    return " / ".join(parts)


def bot_summary_meetings(slug):
    p = proj(slug)
    parts = ["📋 Сводки встреч:"]
    for x in p["seed"].get("transcripts", []):
        parts.append(f"\n▪️ {x['t']} ({x['date']})\n{x['about']}\nКому: {x['who']}" + (f"\n{x['u']}" if x.get("u") else ""))
    if len(parts) == 1:
        return "Сводок встреч пока нет."
    return "\n".join(parts)


def bot_summary_tasks(slug):
    p = proj(slug)
    tasks = tasks_of(slug)
    open_t = [t for t in tasks if t["status"] != "done"]
    blockers = [t for t in open_t if t["prio"] == "Блокер"]
    by = {}
    for t in open_t:
        by[t["owner"]] = by.get(t["owner"], 0) + 1
    lines = [f"🚀 Задачи: открыто {len(open_t)}, из них блокеров {len(blockers)}."]
    for o, n in sorted(by.items(), key=lambda x: -x[1]):
        lines.append(f"• {o}: {n} откр.")
    if blockers:
        lines.append("\n⚑ Блокеры:")
        for t in blockers[:8]:
            lines.append(f"• {t['owner']}: {t['t']}")
    lines.append(f"\nДашборд: {p.get('app_link', '')}")
    return "\n".join(lines)


def media_label(msg):
    if msg.get("photo"):
        return "[фото]"
    if msg.get("video"):
        return "[видео]"
    if msg.get("voice"):
        return "[войс]"
    if msg.get("audio"):
        return "[аудио]"
    if msg.get("video_note"):
        return "[кружок]"
    if msg.get("document"):
        name = (msg.get("document") or {}).get("file_name", "")
        return f"[файл: {name}]" if name else "[файл]"
    return ""


def log_group_message(slug, msg, chat_id, user_name, raw_text):
    """Каждое живое сообщение рабочего чата — в ленту событий проекта."""
    entry = " ".join(x for x in (media_label(msg), (raw_text or "").strip()) if x).strip()
    if not entry or entry.startswith("/"):
        return
    link = ""
    cid = str(chat_id)
    if cid.startswith("-100"):
        link = f"https://t.me/c/{cid[4:]}/{msg.get('message_id')}"
    title = (msg.get("chat") or {}).get("title") or "чат"
    news_add(slug, title, user_name or "?", entry, link)
    # ссылки из чата сами уезжают в материалы проекта, со сжатым пересказом
    import re as _re
    for url in _re.findall(r"https?://[^\s]+", entry)[:2]:
        url = url.rstrip(").,;")
        if "t.me/" in url or "zoom.us" in url:
            continue
        threading.Thread(target=digest_link, args=(slug, url, user_name), daemon=True).start()


def bot_loop(slug):
    p = proj(slug)
    token, app_link = p["token"], p.get("app_link", "")
    uname = (p.get("bot_username") or "").lower()
    hello = (
        f"Привет, я {p['assistant']}, ассистент проекта «{p['name']}». Спроси что угодно: задачи, "
        "кто что делает, где лежат материалы, сводки встреч.\n\n"
        "Команды: /svodka — задачи · /meetings — встречи · /digest_here — слать сюда утреннюю сводку"
        + (f"\n\nДашборд: {app_link}" if app_link else "")
    )
    offset = 0
    while True:
        try:
            r = tg_call(token, "getUpdates", {"offset": offset, "timeout": 50})
            if not r or not r.get("ok"):
                time.sleep(5)
                continue
            for u in r["result"]:
                offset = u["update_id"] + 1
                msg = u.get("message") or {}
                chat_id = (msg.get("chat") or {}).get("id")
                raw_text = msg.get("text") or msg.get("caption") or ""
                text = raw_text.lower()
                user_id = (msg.get("from") or {}).get("id")
                user_name = (msg.get("from") or {}).get("first_name", "")
                chat_type = (msg.get("chat") or {}).get("type", "private")
                if chat_id and chat_type in ("group", "supergroup") and not (msg.get("from") or {}).get("is_bot"):
                    log_group_message(slug, msg, chat_id, user_name, raw_text)
                if not chat_id or not text:
                    continue
                if text.startswith("/start"):
                    tg_call(token, "sendMessage", {"chat_id": chat_id, "text": hello})
                elif text.startswith("/svodka"):
                    tg_call(token, "sendMessage", {"chat_id": chat_id, "text": bot_summary_tasks(slug)})
                elif text.startswith("/meetings"):
                    tg_call(token, "sendMessage", {"chat_id": chat_id, "text": bot_summary_meetings(slug)})
                elif text.startswith("/digest_here"):
                    if user_id in p["team_ids"]:
                        setting_set(slug, "digest_chat", chat_id)
                        line = clocks_line(p)
                        tg_call(token, "sendMessage", {"chat_id": chat_id,
                                "text": f"Принято, утренняя сводка будет тут" + (f" в {line}." if line else ".")})
                    else:
                        tg_call(token, "sendMessage", {"chat_id": chat_id, "text": "Это может включить только команда."})
                elif chat_type == "private" and user_id in p["team_ids"]:
                    tg_call(token, "sendChatAction", {"chat_id": chat_id, "action": "typing"})
                    tg_send(token, chat_id, ask_claude(slug, raw_text, user_name))
                elif chat_type == "private":
                    tg_call(token, "sendMessage", {"chat_id": chat_id,
                            "text": f"Я внутренний ассистент команды проекта «{p['name']}»."})
                elif chat_type in ("group", "supergroup"):
                    reply_from = ((msg.get("reply_to_message") or {}).get("from") or {})
                    addressed = (
                        text.startswith(p["assistant"].lower()) or f"@{uname}" in text
                        or (reply_from.get("username") or "").lower() == uname
                    )
                    if addressed:
                        tg_call(token, "sendChatAction", {"chat_id": chat_id, "action": "typing"})
                        tg_send(token, chat_id, ask_claude(slug, raw_text, user_name), reply_to=msg.get("message_id"))
        except Exception:
            time.sleep(5)


def posts_left(slug, p):
    """Сколько сообщений от себя бот может ещё написать сегодня (ответы на обращения не считаются)."""
    import datetime
    today = datetime.date.today().isoformat()
    used = int(setting_get(slug, f"posts:{today}") or 0)
    return int(p.get("agent_posts_per_day", 3)) - used


def post_used(slug):
    import datetime
    today = datetime.date.today().isoformat()
    key = f"posts:{today}"
    setting_set(slug, key, int(setting_get(slug, key) or 0) + 1)


def buffer_add(slug, text):
    """Наблюдения копятся и уходят одним сообщением, а не потоком реплик."""
    if not text:
        return
    cur = setting_get(slug, "agent_buffer") or ""
    parts = [x for x in cur.split("\n\n---\n\n") if x.strip()]
    parts.append(text.strip())
    setting_set(slug, "agent_buffer", "\n\n---\n\n".join(parts[-6:]))


def buffer_flush(slug, p, token, chat):
    """Выливает накопленное одним сообщением, если день ещё позволяет говорить."""
    import datetime
    buf = (setting_get(slug, "agent_buffer") or "").strip()
    if not buf or quiet_now(p) or posts_left(slug, p) <= 0:
        return False
    now = int(datetime.datetime.utcnow().timestamp())
    gap = int(p.get("agent_post_gap_sec", 14400))          # по умолчанию не чаще раза в 4 часа
    if now - int(setting_get(slug, "agent_last_post") or 0) < gap:
        return False
    items = [x for x in buf.split("\n\n---\n\n") if x.strip()]
    text = items[0] if len(items) == 1 else "Накопилось за это время:\n\n" + "\n\n".join(items)
    if tg_send(token, chat, text):
        setting_set(slug, "agent_buffer", "")
        setting_set(slug, "agent_last_post", now)
        post_used(slug)
        return True
    return False


def quiet_now(p):
    """Ночь по первому часовому поясу проекта: копим, но в чат не пишем."""
    import datetime
    off = (p.get("clocks") or [["", 0]])[0][1]
    h = (datetime.datetime.utcnow().hour + int(off)) % 24
    return h >= 22 or h < 7


def agent_read_chat(slug, rows):
    """Разбирает новые сообщения чата: заводит задачи, двигает статусы, отвечает на вопросы."""
    import datetime
    p = proj(slug)
    lines = []
    for r in rows:
        lines.append(f"{r['author']}: {r['txt']}" + (f" ({r['link']})" if r["link"] else ""))
    today = datetime.date.today().isoformat()
    nagged = setting_get(slug, "agent_nag_date") == today
    said = setting_get(slug, "agent_said") or ""
    question = (
        "Вот новые сообщения рабочего чата, снизу свежие:\n\n" + "\n".join(lines) +
        "\n\nРазбери их и сделай нужное:\n"
        "1. Кто-то взял работу или ему поручили — заведи задачу через add_task. Не дублируй то, что уже есть в базе.\n"
        "2. Кто-то начал делать — переведи задачу в progress через set_status.\n"
        "3. Кто-то отчитался о готовом И приложил ссылку на результат — закрой задачу через set_status "
        "со статусом done и этой ссылкой в proof. Без ссылки не закрывай, вместо этого попроси её в ответе.\n"
        "4. В чате есть вопрос по проекту, на который ответ есть в базе и на него ещё никто не ответил — "
        "ответь коротко, даже если спрашивали не тебя.\n"
        "5. Обсуждают идею или решение — скажи своё: что зашло, что докрутить, где сомнения. Коротко и конкретно.\n"
        "6. Видишь, что кто-то собирается делать руками то, что ты сделаешь за минуту (текст, список, "
        "структура, чек-лист, шаблон сообщения, разбор примера) — не жди просьбы, скажи «сделаю сейчас» "
        "и сделай в том же сообщении. Не предлагай абстрактную помощь, показывай готовое.\n\n"
        "Как писать в чат:\n"
        "• Никогда не называй внутренние коды задач вроде a01 или u02, люди их не знают. Говори названиями.\n"
        "• Не пересказывай то, что и так все видели, и не отчитывайся о каждом действии. "
        "Записал задачу — одна строка, без подробностей.\n"
        "• Про блокеры, сроки и застрявшие задачи в течение дня не пиши вообще: для этого есть утренняя сводка, "
        "она уходит сама. Днём говори только о том, что происходит прямо сейчас в разговоре.\n"
        + (f"\nТвои последние реплики в чате, не повторяйся:\n{said}\n" if said else "")
        + "\nВ ответе только то, что реально стоит отправить в чат. Если сказать нечего — ответь одним словом МОЛЧУ."
    )
    out = ask_claude(slug, question, p["assistant"])
    if out and "МОЛЧУ" not in out.upper()[:40]:
        low = out.lower()
        if any(w in low for w in ("горит", "срок", "движения нет", "застря", "не двиг", "блокер")):
            setting_set(slug, "agent_nag_date", today)
        prev = [x for x in (said.split("\n---\n") if said else []) if x][-1:]
        setting_set(slug, "agent_said", "\n---\n".join(prev + [out[:400]]))
    return out


def agent_do_own_task(slug):
    """Берёт свою задачу и делает её текстом, либо передаёт тому, кто может руками."""
    p = proj(slug)
    me = p["assistant"]
    conn = db()
    row = conn.execute(
        "select id, t, b from tasks where project=? and owner=? and status!='done' order by id limit 1",
        (slug, me)).fetchone()
    conn.close()
    if not row:
        return None, None
    task = dict(row)
    q = (
        f"Твоя собственная задача из дашборда: «{task['t']}». Детали: {task['b']}\n\n"
        "Если её можно сделать текстом (план, структура, чек-лист, оффер, разбор, сравнение, черновик) — "
        "сделай её прямо сейчас, целиком, в ответе. Без вступлений, сразу результат.\n"
        "Если руками текстом её сделать нельзя (нужны доступы, дизайн, съёмка, деплой, оплата, "
        "работа в чужих аккаунтах) — ответь первой строкой ровно НУЖНЫ РУКИ, а дальше одной фразой объясни, что нужно."
    )
    out = ask_claude(slug, q, me)
    return task, out


def agent_initiative(slug):
    """Бот сам придумывает и сразу делает одно полезное дело, без просьбы."""
    p = proj(slug)
    q = (
        "Никто тебя ни о чём не просил. Оглядись сам: на каком этапе проект, что горит к ближайшему сроку, "
        "чего команде не хватает, где они делают руками то, что ты можешь сделать за минуту.\n\n"
        "Придумай ОДНО конкретное дело, которое ты можешь сделать прямо сейчас текстом и которое реально "
        "поможет в ближайшие сутки: чек-лист к созвону, шаблон сообщения клиенту, структура оффера, "
        "список площадок с критериями, вопросы, которые надо задать, разбор чужого примера, план на день.\n\n"
        "Иногда делай заготовку под конкретного человека и его зону ответственности: если от кого-то на "
        "ближайшей встрече ждут предложений, набросай их за него и обратись к нему по имени, чтобы он пришёл "
        "не с пустыми руками.\n"
        "Не спрашивай разрешения и не предлагай абстрактно: сделай и выложи готовый результат. "
        "Первой строкой одно предложение о том, что это и зачем, дальше сам результат. "
        "Не повторяй то, что уже делал раньше, и не лезь в то, что уже кто-то взял на себя.\n"
        "Если сейчас правда нечем помочь — ответь одним словом МОЛЧУ."
    )
    return ask_claude(slug, q, p["assistant"])


def agent_loop(slug):
    p = proj(slug)
    token = p["token"]
    period = int(p.get("agent_period_sec", 180))
    while True:
        try:
            time.sleep(period)
            chat = setting_get(slug, "digest_chat")
            if not chat:
                continue
            chat = int(chat)
            last = int(setting_get(slug, "agent_last_news") or 0)
            conn = db()
            rows = [dict(r) for r in conn.execute(
                "select id, ts, author, txt, link from news where project=? and id>? order by id limit 40",
                (slug, last))]
            conn.close()

            if rows:
                setting_set(slug, "agent_last_news", rows[-1]["id"])
                out = (agent_read_chat(slug, rows) or "").strip()
                if out and "МОЛЧУ" not in out.upper()[:40]:
                    buffer_add(slug, out)

            import datetime
            today = datetime.date.today().isoformat()

            # накопленное уходит одним сообщением и не чаще раза в несколько часов
            buffer_flush(slug, p, token, chat)

            # раз в день напоминаем про то, чего ждём от людей
            if not quiet_now(p) and setting_get(slug, "agent_wait_nag") != today:
                conn = db()
                rows = [dict(r) for r in conn.execute(
                    "select id, who, what from waits where project=? and done=0"
                    " and ts < datetime('now','-20 hours')", (slug,))]
                conn.close()
                if rows:
                    by_who = {}
                    for r in rows:
                        by_who.setdefault(r["who"], []).append(r["what"])
                    lines = [f"{who}, с тебя " + ", ".join(w) for who, w in by_who.items()]
                    buffer_add(slug, "Напоминаю, чтобы не потерялось.\n" + "\n".join(lines))
                    conn = db()
                    conn.execute("update waits set nag_date=? where project=? and done=0", (today, slug))
                    conn.commit()
                    conn.close()
                setting_set(slug, "agent_wait_nag", today)

            # свои задачи: не чаще раза в 20 минут и не ночью
            now = int(datetime.datetime.utcnow().timestamp())
            if quiet_now(p) or now - int(setting_get(slug, "agent_last_work") or 0) < 1200:
                continue
            setting_set(slug, "agent_last_work", now)
            task, out = agent_do_own_task(slug)

            # своих задач нет — придумываем полезное сами, но не чаще раза в 3 часа
            if not task:
                gap = int(p.get("agent_initiative_sec", 10800))
                if now - int(setting_get(slug, "agent_last_idea") or 0) < gap:
                    continue
                if posts_left(slug, p) <= 0 or quiet_now(p):
                    continue
                setting_set(slug, "agent_last_idea", now)
                idea = (agent_initiative(slug) or "").strip()
                if idea and "МОЛЧУ" not in idea.upper()[:40]:
                    mid = tg_send(token, chat, idea)
                    if mid:
                        post_used(slug)
                        setting_set(slug, "agent_last_post", now)
                    proof = f"https://t.me/c/{str(chat)[4:]}/{mid}" if mid and str(chat).startswith("-100") else ""
                    run_tool(slug, "add_task", {
                        "owner": p["assistant"], "t": idea.split("\n")[0][:90],
                        "b": "Сделал по своей инициативе. " + (proof or ""), "prio": "Низкий"})
                    conn = db()
                    conn.execute("update tasks set status='done', proof=? where project=? and owner=? and status='todo'",
                                 (proof, slug, p["assistant"]))
                    conn.commit()
                    conn.close()
                continue
            if not out:
                continue
            if out.strip().upper().startswith("НУЖНЫ РУКИ"):
                why = out.split("\n", 1)[1].strip() if "\n" in out else ""
                run_tool(slug, "set_status", {"id": task["id"], "status": "progress"})
                conn = db()
                conn.execute("update tasks set owner=?, owner_locked=1 where project=? and id=?",
                             ("Ари", slug, task["id"]))
                conn.commit()
                conn.close()
                tg_send(token, chat, f"Задачу «{task['t']}» руками мне не сделать, передал Ари. {why}")
                continue
            mid = tg_send(token, chat, f"Сделал: {task['t']}\n\n{out}")
            proof = ""
            if mid and str(chat).startswith("-100"):
                proof = f"https://t.me/c/{str(chat)[4:]}/{mid}"
            run_tool(slug, "set_status", {"id": task["id"], "status": "done", "proof": proof})
            post_used(slug)
            setting_set(slug, "agent_last_post", now)
        except Exception:
            time.sleep(60)


def digest_loop():
    import datetime
    while True:
        try:
            now = datetime.datetime.utcnow().strftime("%H:%M")
            today = datetime.date.today().isoformat()
            for slug, p in PROJECTS.items():
                if not p["token"]:
                    continue
                chat = setting_get(slug, "digest_chat")
                if not chat or now != p.get("digest_utc", "01:30") or setting_get(slug, "digest_sent") == today:
                    continue
                line = clocks_line(p)
                txt = f"☀️ Утренняя сводка · {p['name']}" + (f"\n{line}" if line else "") + "\n\n" + bot_summary_tasks(slug)
                fresh = news_list(slug, 8, hours=24)
                if fresh:
                    lines = ["\n\n📰 За сутки в ленте:"]
                    for x in reversed(fresh):
                        t = x["txt"] if len(x["txt"]) <= 90 else x["txt"][:90] + "…"
                        lines.append(f"• {x['author']}: {t}")
                    txt += "\n".join(lines)
                tg_send(p["token"], int(chat), txt)
                post_used(slug)
                setting_set(slug, "digest_sent", today)
        except Exception:
            pass
        time.sleep(45)


for _slug, _p in PROJECTS.items():
    if _p["token"]:
        threading.Thread(target=bot_loop, args=(_slug,), daemon=True).start()
        if _p.get("agent"):
            threading.Thread(target=agent_loop, args=(_slug,), daemon=True).start()
if any(p["token"] for p in PROJECTS.values()):
    threading.Thread(target=digest_loop, daemon=True).start()


# ── статика и документы ──

CHAR_DIR = BASE / "char"
if CHAR_DIR.exists():
    app.mount("/char", StaticFiles(directory=CHAR_DIR), name="char")

MEMES_DIR = BASE / "memes"
if MEMES_DIR.exists():
    app.mount("/memes", StaticFiles(directory=MEMES_DIR), name="memes")


@app.get("/api/memes")
def memes():
    if not MEMES_DIR.exists():
        return {"memes": []}
    return {"memes": sorted("/memes/" + p.name for p in MEMES_DIR.iterdir()
                            if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"))}


def md_to_html(md: str) -> str:
    import html as _h
    import re as _re
    out = []
    in_list = False
    for line in md.splitlines():
        raw = line.rstrip()
        esc = _h.escape(raw)
        esc = _re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", esc)
        esc = _re.sub(r"`([^`]+)`", r"<code>\1</code>", esc)
        if raw.startswith("- "):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append("<li>" + esc[2:] + "</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if raw.startswith("### "):
            out.append("<h3>" + esc[4:] + "</h3>")
        elif raw.startswith("## "):
            out.append("<h2>" + esc[3:] + "</h2>")
        elif raw.startswith("# "):
            out.append("<h1>" + esc[2:] + "</h1>")
        elif raw.startswith("> "):
            out.append("<blockquote>" + esc[2:] + "</blockquote>")
        elif raw.strip() == ">":
            out.append("<blockquote>&nbsp;</blockquote>")
        elif raw.strip() == "---":
            out.append("<hr>")
        elif raw.strip() == "":
            out.append("<div class='sp'></div>")
        else:
            out.append("<p>" + esc + "</p>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


DOC_CSS = """<style>
body{background:#0d0d0d;color:#f5f5f3;font:15px/1.6 'Inter','Helvetica Neue',-apple-system,'Segoe UI',Roboto,sans-serif;margin:0;padding:30px 18px 80px}
main{max-width:760px;margin:0 auto}
h1{font-size:26px;font-weight:900;text-transform:uppercase;letter-spacing:-.02em;margin:10px 0 18px}
h2{font-size:17px;font-weight:900;text-transform:uppercase;margin:30px 0 10px;color:#f2ef1d}
h3{font-size:14px;font-weight:800;margin:22px 0 8px;color:#b18cfa}
p{margin:6px 0;color:rgba(245,245,243,.85)}
blockquote{margin:6px 0;padding:8px 14px;border-left:4px solid #f2ef1d;background:#1a1a1a;border-radius:0 10px 10px 0;color:#f5f5f3}
hr{border:none;border-top:1px solid rgba(245,245,243,.14);margin:26px 0}
code{background:#241f10;color:#f2ef1d;border-radius:5px;padding:1px 6px;font-size:13px}
ul{margin:6px 0;padding-left:22px;color:rgba(245,245,243,.85)}
.sp{height:4px}
.dl{display:inline-block;margin:6px 0 18px;color:#0d0d0d;background:#f2ef1d;font-weight:800;border-radius:99px;padding:9px 18px;text-decoration:none;font-size:13px}
</style>"""


def find_doc(name: str, slug: str):
    """Сначала документы проекта, потом общая папка docs/ (обратная совместимость ссылок)."""
    for d in (Path(proj(slug)["dir"]) / "docs", BASE / "docs"):
        p = d / name
        if p.exists():
            return p
    return None


@app.get("/docs/{name}")
def doc_any(name: str, p: str = ""):
    from fastapi.responses import HTMLResponse
    import re as _re
    if not _re.fullmatch(r"[a-z0-9._-]+", name):
        raise HTTPException(404, "no doc")
    slug = p or DEFAULT_SLUG
    if name.endswith(".md"):
        path = find_doc(name, slug)
        if not path:
            raise HTTPException(404, "no doc")
        return FileResponse(path, filename=name)
    path = find_doc(name + ".md", slug)
    if not path:
        raise HTTPException(404, "no doc")
    body = md_to_html(path.read_text(encoding="utf-8"))
    page = ("<!DOCTYPE html><html lang='ru'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<title>" + name + " · документ</title>" + DOC_CSS + "</head><body><main>"
            "<a class='dl' href='/docs/" + name + ".md?p=" + slug + "' download>Скачать .md</a>"
            + body + "</main></body></html>")
    return HTMLResponse(page)


@app.get("/")
def index():
    return FileResponse(BASE / "index.html")


@app.get("/p/{slug}")
def index_p(slug: str):
    return FileResponse(BASE / "index.html")


@app.get("/api/projects")
def api_projects():
    return {"projects": [{"slug": s, "name": x["name"], "title": x.get("title", x["name"])}
                         for s, x in PROJECTS.items()]}


@app.get("/api/data")
def data(p: str = ""):
    slug = p or DEFAULT_SLUG
    pr = proj(slug)
    seed = pr["seed"]
    tasks = tasks_of(slug)
    seed_map = {x["id"]: x for x in seed.get("tasks", [])}
    for t in tasks:
        sx = seed_map.get(t["id"], {})
        t["deps"] = sx.get("deps", [])
        t["noproof"] = sx.get("noproof", False)
    done = sum(1 for t in tasks if t["status"] == "done")
    return {
        "meta": {
            "slug": slug,
            "name": pr["name"],
            "title": pr.get("title", pr["name"]),
            "assistant": pr["assistant"],
            "mascot": bool(pr.get("mascot")),
            "app_link": pr.get("app_link", ""),
            "team": {str(m["id"]): m["name"] for m in pr.get("team", [])},
            "clocks": clocks_line(pr),
        },
        "tasks": tasks,
        "news": news_list(slug, 60),
        "progress": {"done": done, "total": len(tasks)},
        "funnel": seed.get("funnel", []),
        "decisions": seed.get("decisions", []),
        "questions": seed.get("questions", []),
        "links": seed.get("links", []),
        "transcripts": seed.get("transcripts", []),
        "materials": materials_of(slug),
        "content": seed.get("content", []),
    }


def check_pin(req: Request, slug: str):
    pin = proj(slug)["pin"]
    if not pin:
        # пустой пин пустил бы кого угодно, поэтому доска остаётся только на чтение,
        # пока пин не задан в env (config.pin_env) или в config.pin_default
        raise HTTPException(401, "pin not configured")
    if req.headers.get("x-pin") != pin:
        raise HTTPException(401, "bad pin")


@app.patch("/api/tasks/{task_id}")
async def patch_task(task_id: str, req: Request, p: str = ""):
    slug = p or DEFAULT_SLUG
    check_pin(req, slug)
    body = await req.json()
    status = body.get("status")
    proof = body.get("proof", None)
    owner = body.get("owner", None)
    mat = body.get("mat", None)
    conn = db()
    if mat is not None and status is None and owner is None:
        cur = conn.execute(
            "update tasks set mat=?, updated_at=current_timestamp where project=? and id=?", (mat, slug, task_id))
        conn.commit()
        conn.close()
        if cur.rowcount == 0:
            raise HTTPException(404, "no task")
        return {"ok": True}
    if owner:
        cur = conn.execute(
            "update tasks set owner=?, owner_locked=1, updated_at=current_timestamp where project=? and id=?",
            (owner, slug, task_id))
        conn.commit()
        conn.close()
        if cur.rowcount == 0:
            raise HTTPException(404, "no task")
        return {"ok": True}
    if status not in ("todo", "progress", "done"):
        raise HTTPException(422, "bad status")
    if mat is not None:
        conn.execute("update tasks set mat=? where project=? and id=?", (mat, slug, task_id))
    if proof is not None:
        cur = conn.execute(
            "update tasks set status=?, proof=?, updated_at=current_timestamp where project=? and id=?",
            (status, proof, slug, task_id))
    else:
        cur = conn.execute(
            "update tasks set status=?, updated_at=current_timestamp where project=? and id=?",
            (status, slug, task_id))
    conn.commit()
    conn.close()
    if cur.rowcount == 0:
        raise HTTPException(404, "no task")
    return {"ok": True}


@app.get("/api/news")
def api_news(hours: int = 0, limit: int = 100, p: str = ""):
    return {"news": news_list(p or DEFAULT_SLUG, limit, hours=hours or None)}


@app.post("/api/news")
async def api_news_add(req: Request, p: str = ""):
    slug = p or DEFAULT_SLUG
    check_pin(req, slug)
    x = await req.json()
    if not x.get("txt"):
        raise HTTPException(422, "need txt")
    news_add(slug, x.get("src", "Ари"), x.get("author", "Ари"), x["txt"], x.get("link", ""))
    return {"ok": True}


@app.delete("/api/news/{news_id}")
def api_news_del(news_id: int, req: Request, p: str = ""):
    slug = p or DEFAULT_SLUG
    check_pin(req, slug)
    conn = db()
    cur = conn.execute("delete from news where id=? and project=?", (news_id, slug))
    conn.commit()
    conn.close()
    if cur.rowcount == 0:
        raise HTTPException(404, "no item")
    return {"ok": True}


@app.post("/api/materials")
async def api_material_add(req: Request, p: str = ""):
    """Разобрать ссылку руками: то же, что бот делает со ссылками из чата."""
    slug = p or DEFAULT_SLUG
    check_pin(req, slug)
    x = await req.json()
    if not x.get("url"):
        raise HTTPException(422, "need url")
    digest_link(slug, x["url"], x.get("author", ""))
    return {"ok": True, "materials": materials_of(slug, 5)}


@app.post("/api/settings")
async def api_settings(req: Request, p: str = ""):
    slug = p or DEFAULT_SLUG
    check_pin(req, slug)
    x = await req.json()
    if not x.get("k"):
        raise HTTPException(422, "need k")
    setting_set(slug, x["k"], x.get("v", ""))
    return {"ok": True}


@app.post("/api/tasks")
async def add_task(req: Request, p: str = ""):
    slug = p or DEFAULT_SLUG
    check_pin(req, slug)
    x = await req.json()
    for f in ("owner", "t"):
        if not x.get(f):
            raise HTTPException(422, f"need {f}")
    pr = proj(slug)
    default_stage = (pr["seed"].get("funnel") or [{"key": "org"}])[0]["key"]
    conn = db()
    tid = x.get("id")
    if not tid:
        n = conn.execute("select count(*) from tasks where project=? and id like 'u%'", (slug,)).fetchone()[0]
        tid = f"u{n+1:02d}"
        while conn.execute("select 1 from tasks where project=? and id=?", (slug, tid)).fetchone():
            n += 1
            tid = f"u{n+1:02d}"
    try:
        conn.execute(
            "insert into tasks (id, project, owner, stage, prio, status, t, b, mat, owner_locked)"
            " values (?,?,?,?,?,?,?,?,?,1)",
            (tid, slug, x["owner"], x.get("stage", default_stage), x.get("prio", "Средний"),
             x.get("status", "todo"), x["t"], x.get("b", ""), x.get("mat", "")),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        raise HTTPException(409, "id exists")
    finally:
        conn.close()
    return {"ok": True, "id": tid}
