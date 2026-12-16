#!/usr/bin/env python3
"""
Донат-цель для OBS: общая шкала с несколькими ступенями.
Донаты собираются с DonationAlerts и DonateX, цели настраиваются в окне программы.
Нужен Python 3.9+ и одна библиотека для красивого окна:  pip install customtkinter

Запуск:  python donation_goal.py
Рядом с файлом появятся:
  goal_data.json      - ваши настройки, цели, токены (никому не показывайте)
  overlay/goal.html   - сюда указывает OBS (Browser Source, галочка "Локальный файл")
  overlay/state.js    - данные для шкалы, программа обновляет его сама
"""

import base64
import copy
import hashlib
import http.server
import json
import os
import queue
import secrets
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from tkinter import colorchooser

import customtkinter as ctk

APP_DIR = (
    os.path.dirname(sys.executable)
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
DATA_FILE = os.path.join(APP_DIR, "goal_data.json")
OVERLAY_DIR = os.path.join(APP_DIR, "overlay")

DA_PORT = 47831
DA_REDIRECT = "http://127.0.0.1:%d/callback" % DA_PORT
DA_SCOPE = "oauth-user-show oauth-donation-index"

# Client ID приложений программы. Если вписать сюда один раз, вход везде будет одной кнопкой.
# Client ID - публичное значение, его можно хранить в программе (секрет не нужен).
DA_APP_ID = "24282"
DX_APP_ID = "e5352a3c068e4525"

DX_PORT = 47832
DX_REDIRECT = "http://127.0.0.1:%d/callback" % DX_PORT
DX_SCOPE = "offline_access donations.read"

DEFAULT_DATA = {
    "settings": {
        "title": "Цель стрима",
        "symbol": "₽",
        "bar_color": "#b48cf0",
        "bg_color": "#18181b",
        "text_color": "#ffffff",
        "da_client_id": "",
        "da_client_secret": "",
        "dx_token": "",
        "dx_client_id": "",
        "dx_client_secret": "",
        "poll_seconds": 10,
        "count_test": False,
        # Курсы к рублю для DonationAlerts (DonateX присылает сумму в рублях сам).
        # Пример: "USD": 90. Валюта без курса не засчитывается, а попадает в журнал.
        "rates": {"RUB": 1},
    },
    "tiers": [
        {"amount": 2000, "name": "Продление стрима на 1 час"},
        {"amount": 5000, "name": "Бонус для зрителей"},
    ],
    "total": 0,
    "announced": [],
    "celebrate": None,
    "da": {"access_token": "", "refresh_token": "", "last_id": 0, "baselined": False},
    "dx": {"since": "", "seen": [], "access_token": "", "refresh_token": "", "expires_at": 0, "verifier": ""},
}


# ======================= ХРАНЕНИЕ =======================

def merge_defaults(data, defaults):
    for key, value in defaults.items():
        if key not in data:
            data[key] = copy.deepcopy(value)
        elif isinstance(value, dict) and isinstance(data[key], dict):
            merge_defaults(data[key], value)
    return data


def write_atomic(path, text):
    """Пишет файл целиком, чтобы OBS не прочитал половину. Несколько попыток на случай блокировки."""
    tmp = path + ".tmp"
    for attempt in range(5):
        try:
            with open(tmp, "w", encoding="utf-8") as file:
                file.write(text)
            os.replace(tmp, path)
            return True
        except OSError:
            time.sleep(0.1)
    return False


class Store:
    def __init__(self, path=DATA_FILE):
        self.path = path
        self.lock = threading.Lock()
        try:
            with open(path, encoding="utf-8") as file:
                self.data = json.load(file)
        except (OSError, ValueError):
            self.data = {}
        merge_defaults(self.data, DEFAULT_DATA)

    def save(self):
        with self.lock:
            write_atomic(self.path, json.dumps(self.data, ensure_ascii=False, indent=2))


# ======================= ЛОГИКА ЦЕЛИ =======================

def tier_key(tier):
    return "%s|%s" % (tier["amount"], tier["name"])


def fmt(number):
    number = float(number)
    if abs(number - round(number)) < 0.005:
        text = "{:,}".format(int(round(number)))
    else:
        text = "{:,.2f}".format(number)
    return text.replace(",", " ")


class Goal:
    def __init__(self, store):
        self.store = store

    def tiers(self):
        return sorted(self.store.data["tiers"], key=lambda t: t["amount"])

    def reached(self):
        total = self.store.data["total"]
        return [t for t in self.tiers() if total + 1e-9 >= t["amount"]]

    def _announce_new(self):
        data = self.store.data
        reached = self.reached()
        new = [t for t in reached if tier_key(t) not in data["announced"]]
        data["announced"] = sorted(set(data["announced"]) | {tier_key(t) for t in reached})
        if new:
            data["celebrate"] = {"name": new[-1]["name"], "amount": new[-1]["amount"], "at": time.time()}
        return new

    def sync_silently(self):
        """Помечает уже достигнутые ступени как объявленные (после правки целей или суммы)."""
        self.store.data["announced"] = sorted(tier_key(t) for t in self.reached())

    def add(self, amount):
        data = self.store.data
        data["total"] = round(data["total"] + amount, 2)
        return self._announce_new()

    def set_total(self, value):
        self.store.data["total"] = round(value, 2)
        self.sync_silently()

    def reset(self):
        data = self.store.data
        data["total"] = 0
        data["announced"] = []
        data["celebrate"] = None

    def snapshot(self):
        data = self.store.data
        settings = data["settings"]
        total = data["total"]
        tiers = self.tiers()
        return {
            "title": settings["title"],
            "symbol": settings["symbol"],
            "total": total,
            "max": tiers[-1]["amount"] if tiers else 0,
            "tiers": [
                {"amount": t["amount"], "name": t["name"], "done": total + 1e-9 >= t["amount"]}
                for t in tiers
            ],
            "colors": {
                "bar": settings["bar_color"],
                "bg": settings["bg_color"],
                "text": settings["text_color"],
            },
            "celebrate": data.get("celebrate"),
        }


# ======================= ОВЕРЛЕЙ ДЛЯ OBS =======================

OVERLAY_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>Цель донатов</title>
<style>
  html, body { margin: 0; padding: 0; background: transparent; overflow: hidden;
               font-family: "Segoe UI", Arial, sans-serif; }
  #box { margin: 8px; padding: 14px 18px; border-radius: 14px; box-sizing: border-box; }
  #head { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; }
  #title { font-size: 26px; font-weight: 700; }
  #sum { font-size: 22px; font-weight: 700; white-space: nowrap; }
  #track { position: relative; height: 26px; border-radius: 13px; margin: 12px 0 8px;
           background: rgba(255,255,255,.18); overflow: hidden; }
  #fill { height: 100%; width: 0; border-radius: 13px; transition: width .8s ease; }
  .tick { position: absolute; top: 0; bottom: 0; width: 3px; background: rgba(0,0,0,.45);
          transform: translateX(-50%); }
  #next { font-size: 18px; margin-bottom: 6px; }
  .row { font-size: 16px; margin: 2px 0; opacity: .75; }
  .row.done { opacity: 1; font-weight: 600; }
  #banner { display: none; margin-top: 10px; padding: 10px 14px; border-radius: 10px;
            font-size: 20px; font-weight: 700; text-align: center; }
</style>
</head>
<body>
<div id="box">
  <div id="head"><div id="title"></div><div id="sum"></div></div>
  <div id="track"><div id="fill"></div></div>
  <div id="next"></div>
  <div id="list"></div>
  <div id="banner"></div>
</div>
<script>
function fmt(n) {
  n = Number(n) || 0;
  var r = Math.round(n);
  var s = (Math.abs(n - r) < 0.005) ? String(r) : n.toFixed(2);
  return s.replace(/\\B(?=(\\d{3})+(?!\\d))/g, " ");
}
function el(id) { return document.getElementById(id); }

function render(g) {
  if (!g) { return; }
  var sym = g.symbol || "";
  var box = el("box");
  box.style.background = g.colors.bg;
  box.style.color = g.colors.text;
  el("fill").style.background = g.colors.bar;
  el("title").textContent = g.title;
  el("sum").textContent = g.max > 0 ? fmt(g.total) + " / " + fmt(g.max) + " " + sym : fmt(g.total) + " " + sym;

  var pct = g.max > 0 ? Math.min(100, g.total / g.max * 100) : 0;
  el("fill").style.width = pct + "%";

  var track = el("track");
  Array.prototype.slice.call(track.querySelectorAll(".tick")).forEach(function (t) { t.remove(); });
  g.tiers.forEach(function (t) {
    if (g.max > 0 && t.amount < g.max) {
      var tick = document.createElement("div");
      tick.className = "tick";
      tick.style.left = (t.amount / g.max * 100) + "%";
      track.appendChild(tick);
    }
  });

  var next = null;
  g.tiers.forEach(function (t) { if (!t.done && next === null) { next = t; } });
  if (next) {
    el("next").textContent = "Следующая цель: " + next.name + " (" + fmt(next.amount) + " " + sym + ")";
  } else {
    el("next").textContent = g.tiers.length ? "Все цели достигнуты!" : "";
  }

  var list = el("list");
  list.innerHTML = "";
  g.tiers.forEach(function (t) {
    var row = document.createElement("div");
    row.className = "row" + (t.done ? " done" : "");
    row.textContent = (t.done ? "\\u2714 " : "\\u25CB ") + fmt(t.amount) + " " + sym + " \\u2014 " + t.name;
    if (t.done) { row.style.color = g.colors.bar; }
    list.appendChild(row);
  });

  var banner = el("banner");
  var c = g.celebrate;
  if (c && (Date.now() / 1000 - c.at) < 10) {
    banner.style.display = "block";
    banner.style.background = g.colors.bar;
    banner.style.color = "#ffffff";
    banner.textContent = "Цель достигнута: " + c.name + "!";
  } else {
    banner.style.display = "none";
  }
}

function load() {
  var s = document.createElement("script");
  s.src = "state.js?" + Date.now();
  s.onload = function () { render(window.GOAL_STATE); s.remove(); };
  s.onerror = function () { s.remove(); };
  document.head.appendChild(s);
}
load();
setInterval(load, 2000);
</script>
</body>
</html>
"""


def ensure_overlay_html():
    os.makedirs(OVERLAY_DIR, exist_ok=True)
    write_atomic(os.path.join(OVERLAY_DIR, "goal.html"), OVERLAY_HTML)


def write_overlay_state(snapshot):
    os.makedirs(OVERLAY_DIR, exist_ok=True)
    text = "window.GOAL_STATE = " + json.dumps(snapshot, ensure_ascii=True) + ";\n"
    return write_atomic(os.path.join(OVERLAY_DIR, "state.js"), text)


# ======================= ПЛОЩАДКИ =======================

LAST_HTTP_ERROR = [""]


def http_request(url, method="GET", headers=None, form=None, timeout=15):
    """Возвращает (код ответа, разобранный JSON или None). Сеть не роняет программу."""
    body = urllib.parse.urlencode(form).encode("utf-8") if form is not None else None
    request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    request.add_header("User-Agent", "donation-goal/1.0")
    request.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
            status = response.status
    except urllib.error.HTTPError as error:
        try:
            detail = error.read().decode("utf-8", "replace")[:300].replace("\n", " ")
        except Exception:
            detail = ""
        LAST_HTTP_ERROR[0] = "HTTP %s %s" % (error.code, detail)
        return error.code, None
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise ConnectionError(str(error))
    try:
        return status, (json.loads(raw) if raw.strip() else None)
    except ValueError:
        return status, None


def to_rub(amount, currency, rates):
    rate = rates.get((currency or "RUB").upper())
    if rate is None:
        return None
    return round(float(amount) * float(rate), 2)


class DonationAlerts:
    """Официальный API DonationAlerts: OAuth + список донатов (опрос раз в несколько секунд)."""

    name = "DonationAlerts"
    TOKEN_URL = "https://www.donationalerts.com/oauth/token"
    LIST_URL = "https://www.donationalerts.com/api/v1/alerts/donations"

    def __init__(self, store, http=http_request):
        self.store = store
        self.http = http

    def app_id(self):
        return self.store.data["settings"]["da_client_id"].strip() or DA_APP_ID

    def has_secret(self):
        return bool(self.store.data["settings"]["da_client_secret"].strip())

    def configured(self):
        return bool(self.app_id())

    def logged_in(self):
        return bool(self.store.data["da"]["access_token"])

    def logout(self):
        da = self.store.data["da"]
        da.update({"access_token": "", "refresh_token": "", "last_id": 0, "baselined": False})
        self.store.save()

    def authorize_url(self):
        """Без секрета идём по упрощённой схеме (implicit): токен вернётся в адресе, секрет не нужен."""
        self.state = secrets.token_urlsafe(16)
        query = urllib.parse.urlencode({
            "client_id": self.app_id(),
            "redirect_uri": DA_REDIRECT,
            "response_type": "code" if self.has_secret() else "token",
            "scope": DA_SCOPE,
            "state": self.state,
        })
        return "https://www.donationalerts.com/oauth/authorize?" + query

    def login_with_result(self, result):
        """result - то, что вернул браузер: code (схема с секретом) или access_token (без секрета)."""
        if result.get("access_token"):
            da = self.store.data["da"]
            da["baselined"] = False
            self._save_tokens(result)
            return True
        if result.get("code"):
            return self.login_with_code(result["code"])
        return False

    def _save_tokens(self, body):
        da = self.store.data["da"]
        da["access_token"] = body["access_token"]
        if body.get("refresh_token"):
            da["refresh_token"] = body["refresh_token"]
        self.store.save()

    def login_with_code(self, code):
        settings = self.store.data["settings"]
        status, body = self.http(self.TOKEN_URL, "POST", form={
            "grant_type": "authorization_code",
            "client_id": self.app_id(),
            "client_secret": settings["da_client_secret"].strip(),
            "redirect_uri": DA_REDIRECT,
            "code": code,
        })
        if status == 200 and body and body.get("access_token"):
            self._save_tokens(body)
            return True
        return False

    def refresh(self):
        settings = self.store.data["settings"]
        refresh_token = self.store.data["da"]["refresh_token"]
        if not refresh_token or not self.has_secret():
            return False
        status, body = self.http(self.TOKEN_URL, "POST", form={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self.app_id(),
            "client_secret": settings["da_client_secret"].strip(),
            "scope": DA_SCOPE,
        })
        if status == 200 and body and body.get("access_token"):
            self._save_tokens(body)
            return True
        return False

    def _get(self, page):
        token = self.store.data["da"]["access_token"]
        return self.http("%s?page=%d" % (self.LIST_URL, page), headers={"Authorization": "Bearer " + token})

    def _fetch_newest(self):
        status, body = self._get(1)
        if status == 401 and self.refresh():
            status, body = self._get(1)
        if status != 200 or not isinstance(body, dict):
            return status, None
        items = body.get("data") or []
        last_page = (body.get("meta") or {}).get("last_page") or 1
        # Порядок в документации не указан: если список идёт от старых к новым, новые лежат на последней странице.
        if last_page > 1 and len(items) > 1 and items[0]["id"] < items[-1]["id"]:
            status, body = self._get(last_page)
            if status != 200 or not isinstance(body, dict):
                return status, None
            items = body.get("data") or []
        return 200, items

    def poll(self):
        if not self.configured():
            return [], "нужен Client ID приложения"
        if not self.logged_in():
            return [], "не подключено - нажмите «Войти через DonationAlerts»"
        status, items = self._fetch_newest()
        if items is None:
            if status == 401:
                return [], "нужно войти заново"
            return [], "ошибка %s" % status
        da = self.store.data["da"]
        ids = [item["id"] for item in items if "id" in item]
        if not da["baselined"]:
            da["last_id"] = max(ids) if ids else 0
            da["baselined"] = True
            self.store.save()
            return [], "подключено (прошлые донаты не учитываются)"
        rates = self.store.data["settings"]["rates"]
        events = []
        for item in sorted((i for i in items if i["id"] > da["last_id"]), key=lambda i: i["id"]):
            amount = to_rub(item.get("amount", 0), item.get("currency"), rates)
            events.append({
                "name": item.get("username") or "Аноним",
                "amount": amount,
                "currency": item.get("currency"),
                "raw_amount": item.get("amount"),
                "message": item.get("message") or "",
            })
            da["last_id"] = item["id"]
        if events:
            self.store.save()
        return events, "подключено"


class DonateX:
    """Публичный API DonateX: external token из кабинета, список донатов (суммa в рублях приходит готовой)."""

    name = "DonateX"
    LIST_URL = "https://donatex.gg/api/v1/donations"

    def __init__(self, store, http=http_request):
        self.store = store
        self.http = http

    AUTH_URL = "https://donatex.gg/api/connect/authorize"
    TOKEN_URL = "https://donatex.gg/api/connect/token"

    def app_id(self):
        return self.store.data["settings"]["dx_client_id"].strip() or DX_APP_ID

    def has_app(self):
        return bool(self.app_id())

    def verifier_ok(self):
        """Признак PKCE-входа: подмену кода и так закрывает code_verifier."""
        return True

    def logout(self):
        dx = self.store.data["dx"]
        dx.update({"access_token": "", "refresh_token": "", "expires_at": 0, "since": "", "seen": []})
        self.store.save()

    def logged_in(self):
        return bool(self.store.data["dx"]["access_token"])

    def configured(self):
        return self.logged_in() or bool(self.store.data["settings"]["dx_token"].strip())

    def authorize_url(self):
        """Ссылка для браузера (OAuth 2.0 + PKCE). Секретная часть PKCE хранится до обмена кода."""
        verifier = secrets.token_urlsafe(48)
        self.store.data["dx"]["verifier"] = verifier
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode().rstrip("=")
        self.state = secrets.token_urlsafe(16)
        query = urllib.parse.urlencode({
            "client_id": self.app_id(),
            "redirect_uri": DX_REDIRECT,
            "response_type": "code",
            "scope": DX_SCOPE,
            "state": self.state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        return self.AUTH_URL + "?" + query

    def _save_tokens(self, body):
        dx = self.store.data["dx"]
        dx["access_token"] = body["access_token"]
        if body.get("refresh_token"):
            dx["refresh_token"] = body["refresh_token"]
        dx["expires_at"] = time.time() + int(body.get("expires_in") or 3600)
        self.store.save()

    def _token_request(self, form):
        settings = self.store.data["settings"]
        form["client_id"] = self.app_id()
        if settings["dx_client_secret"].strip():
            form["client_secret"] = settings["dx_client_secret"].strip()
        status, body = self.http(self.TOKEN_URL, "POST", form=form)
        if status == 200 and body and body.get("access_token"):
            self._save_tokens(body)
            return True
        return False

    def login_with_code(self, code):
        return self._token_request({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": DX_REDIRECT,
            "code_verifier": self.store.data["dx"]["verifier"],
        })

    def refresh(self):
        refresh_token = self.store.data["dx"]["refresh_token"]
        if not refresh_token:
            return False
        return self._token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})

    def _auth_header(self):
        dx = self.store.data["dx"]
        if dx["access_token"]:
            if dx["expires_at"] and time.time() > dx["expires_at"] - 60:
                self.refresh()
            return "Bearer " + self.store.data["dx"]["access_token"]
        return "Bearer " + self.store.data["settings"]["dx_token"].strip()

    def _list(self, query):
        status, body = self.http(self.LIST_URL + "?" + query, headers={"Authorization": self._auth_header()})
        if status == 401 and self.logged_in() and self.refresh():
            status, body = self.http(self.LIST_URL + "?" + query, headers={"Authorization": self._auth_header()})
        return status, body

    def poll(self):
        if not self.configured():
            return [], "нужен вход или токен"
        settings = self.store.data["settings"]
        query = urllib.parse.urlencode({
            "skip": 0,
            "take": 30,
            "sortOrder": "NewestFirst",
            "hideTest": "false" if settings["count_test"] else "true",
        })
        status, body = self._list(query)
        if status == 401:
            return [], "нужно войти заново" if self.logged_in() else "токен не подходит (401)"
        if status == 429:
            return [], "лимит запросов, повторим позже"
        if status != 200 or not isinstance(body, list):
            return [], "ошибка %s" % status
        dx = self.store.data["dx"]
        if not dx["since"]:
            stamps = [d["timestamp"][:19] for d in body if d.get("timestamp")]
            dx["since"] = max(stamps) if stamps else datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            dx["seen"] = [d["id"] for d in body if "id" in d]
            self.store.save()
            return [], "подключено (прошлые донаты не учитываются)"
        seen = set(dx["seen"])
        events = []
        for item in sorted(body, key=lambda d: d.get("timestamp", "")):
            stamp = (item.get("timestamp") or "")[:19]
            if item["id"] in seen or stamp < dx["since"]:
                continue
            seen.add(item["id"])
            dx["since"] = max(dx["since"], stamp)
            if item.get("isTest") and not settings["count_test"]:
                continue
            amount = item.get("amountInRub")
            if amount is None:
                amount = to_rub(item.get("amount", 0), item.get("currency"), settings["rates"])
            events.append({
                "name": item.get("username") or "Аноним",
                "amount": amount,
                "currency": "RUB",
                "raw_amount": item.get("amount"),
                "message": item.get("message") or "",
            })
        dx["seen"] = list(seen)[-300:] if len(seen) > 300 else list(seen)
        if events:
            self.store.save()
        return events, "подключено"


CALLBACK_PAGE = """<!doctype html><meta charset="utf-8"><title>Донат-цель</title>
<body style="font-family:Segoe UI,Arial,sans-serif;background:#0d0c10;color:#f1ecf7;text-align:center;padding-top:90px">
<h2 id="m">Готово, можно закрыть эту вкладку и вернуться в программу.</h2>
<script>
var h = location.hash.replace(/^#/, "");
if (h) {
  fetch("/fragment?" + h).catch(function () {
    document.getElementById("m").textContent = "Не удалось передать ответ программе, попробуйте войти ещё раз.";
  });
}
</script></body>"""


def wait_for_callback(timeout=180, port=DA_PORT, state=None, state_optional=False):
    """Ждёт, пока сайт вернёт браузер на 127.0.0.1. Принимает и code в адресе, и access_token в части после #
    (её браузер не отправляет серверу, поэтому страница сама пересылает её на /fragment).
    Возвращает (словарь параметров или None, ошибка или None). state, если задан, должен совпасть."""
    result = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
            if parsed.path == "/fragment" or "code" in query or "error" in query:
                if "error" in query:
                    result["error"] = query["error"]
                elif state and not (state_optional and "state" not in query) and query.get("state", "") != state:
                    result["error"] = "state не совпал"
                elif "code" in query or "access_token" in query:
                    result["params"] = query
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(CALLBACK_PAGE.encode("utf-8"))

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", port), Handler)
    server.timeout = 1
    end = time.time() + timeout
    try:
        while not result and time.time() < end:
            server.handle_request()
    finally:
        server.server_close()
    return result.get("params"), result.get("error")


# ======================= ПРИЛОЖЕНИЕ =======================

C = {
    "bg": "#0d0c10",
    "side": "#131216",
    "card": "#1a181e",
    "card2": "#252229",
    "line": "#312d38",
    "text": "#f1ecf7",
    "muted": "#9d96aa",
    "accent": "#cfb2f5",
    "accent2": "#8f6fd6",
    "good": "#86d9a8",
    "warn": "#e3aa3d",
    "bad": "#e47f7f",
}


def mix(c1, c2, t):
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def font(size, bold=False):
    return ctk.CTkFont(family="Segoe UI", size=size, weight="bold" if bold else "normal")


def status_color(text):
    low = text.lower()
    if low.startswith("подключено"):
        return C["good"]
    if low.startswith("нуж") or low.startswith("не подключено") or low == "...":
        return C["warn"]
    return C["bad"]


class Ring(tk.Canvas):
    """Круговой индикатор с мягким свечением и переходом цвета от синего к фиолетовому."""

    def __init__(self, master, size=190):
        super().__init__(master, width=size, height=size, bg=C["card"], highlightthickness=0)
        self.size = size

    def set(self, pct, caption):
        self.delete("all")
        s, pad, width = self.size, 24, 14
        box = (pad, pad, s - pad, s - pad)
        self.create_oval(*box, outline=C["line"], width=width)
        pct = max(0.0, min(1.0, pct))
        if pct > 0:
            total = min(359.9, 360 * pct)
            for extra, strength in ((16, 0.10), (9, 0.20), (4, 0.34)):
                self.create_arc(*box, start=90, extent=-total, style="arc", width=width + extra,
                                outline=mix(C["card"], C["accent"], strength))
            step = 3.0
            count = int(total // step) + 1
            for i in range(count):
                length = min(step + 0.6, total - i * step)
                if length <= 0:
                    break
                self.create_arc(*box, start=90 - i * step, extent=-length, style="arc", width=width,
                                outline=mix(C["accent"], C["accent2"], i / max(1, count - 1)))
        self.create_text(s / 2, s / 2 - 8, text="%d%%" % round(pct * 100), fill=C["text"],
                         font=("Segoe UI", 28, "bold"))
        self.create_text(s / 2, s / 2 + 24, text=caption, fill=C["muted"], font=("Segoe UI", 10))


class Bar(tk.Canvas):
    """Шкала со ступенями: градиентная полоса, метки сумм под ней."""

    def __init__(self, master):
        super().__init__(master, height=92, bg=C["card"], highlightthickness=0)
        self.snap = None
        self.bind("<Configure>", lambda event: self.redraw())

    def set(self, snap):
        self.snap = snap
        self.redraw()

    def pill(self, x0, y0, x1, y1, color):
        h = y1 - y0
        self.create_oval(x0, y0, x0 + h, y1, fill=color, outline="")
        self.create_oval(x1 - h, y0, x1, y1, fill=color, outline="")
        self.create_rectangle(x0 + h / 2, y0, x1 - h / 2, y1, fill=color, outline="")

    def redraw(self):
        self.delete("all")
        snap = self.snap
        width = self.winfo_width()
        if not snap or width < 80:
            return
        left, right, top, bottom = 26, width - 26, 16, 40
        h = bottom - top
        self.pill(left, top, right, bottom, C["line"])
        if snap["max"] <= 0:
            return
        frac = max(0.0, min(1.0, snap["total"] / snap["max"]))
        x_end = left + (right - left) * frac
        if x_end - left >= h:
            self.pill(left - 2, top - 4, x_end + 2, bottom + 4, mix(C["card"], C["accent"], 0.16))
            x = int(left + h / 2)
            stop = int(x_end - h / 2)
            while x < stop:
                self.create_rectangle(x, top, min(x + 3, stop), bottom, outline="",
                                      fill=mix(C["accent"], C["accent2"], (x - left) / (right - left)))
                x += 2
            self.create_oval(left, top, left + h, bottom, fill=C["accent"], outline="")
            self.create_oval(x_end - h, top, x_end, bottom, outline="",
                             fill=mix(C["accent"], C["accent2"], frac))
        elif frac > 0:
            self.create_oval(left, top, left + h, bottom, fill=C["accent"], outline="")
        for tier in snap["tiers"]:
            x = left + (right - left) * tier["amount"] / snap["max"]
            if tier["amount"] < snap["max"]:
                self.create_line(x, top - 3, x, bottom + 3, fill=C["bg"], width=3)
            color = C["good"] if tier["done"] else C["muted"]
            anchor = "ne" if tier["amount"] >= snap["max"] else "n"
            self.create_text(x if anchor == "n" else right, bottom + 16, text=fmt(tier["amount"]),
                             fill=color, anchor=anchor, font=("Segoe UI", 10, "bold"))


class App:
    def __init__(self, root):
        self.root = root
        root.title("Донат-цель для OBS")
        root.geometry("1180x800")
        root.minsize(1020, 720)
        root.configure(fg_color=C["bg"])

        self.store = Store()
        self.goal = Goal(self.store)
        self.providers = {"da": DonationAlerts(self.store), "dx": DonateX(self.store)}
        self.queue = queue.Queue()
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.status_text = {"da": "...", "dx": "..."}
        self.status_widgets = {"da": [], "dx": []}
        self.selected = None
        self.pages = {}
        self.nav = {}

        ensure_overlay_html()
        self.build_shell()
        self.build_home()
        self.build_goals()
        self.build_connections()
        self.build_view()
        self.show_page("home")
        self.refresh_all()
        for key in ("da", "dx"):
            self.set_status(key, self.status_text[key])
        for key in ("da", "dx"):
            threading.Thread(target=self.poll_loop, args=(key,), daemon=True).start()
        root.after(300, self.process_queue)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---------- общие элементы ----------

    def card(self, parent, **kw):
        return ctk.CTkFrame(parent, fg_color=C["card"], corner_radius=18, border_width=1,
                            border_color=C["line"], **kw)

    def label(self, parent, text, size=13, bold=False, color=None, **kw):
        return ctk.CTkLabel(parent, text=text, font=font(size, bold), text_color=color or C["text"], **kw)

    def button(self, parent, text, command, kind="ghost", width=None):
        styles = {
            "primary": dict(fg_color=C["accent"], hover_color=mix(C["accent"], "#ffffff", 0.25),
                            text_color="#1f1530", border_width=0),
            "soft": dict(fg_color=C["card2"], hover_color=C["line"], text_color=C["text"],
                         border_width=1, border_color=C["line"]),
            "danger": dict(fg_color="transparent", hover_color=mix(C["card"], C["bad"], 0.18),
                           text_color=C["bad"], border_width=1, border_color=mix(C["card"], C["bad"], 0.4)),
        }
        style = styles.get(kind, styles["soft"])
        options = dict(text=text, command=command, height=38, corner_radius=12, font=font(13, True), **style)
        if width:
            options["width"] = width
        return ctk.CTkButton(parent, **options)

    def entry(self, parent, width=200, placeholder="", show=None, value=""):
        widget = ctk.CTkEntry(parent, width=width, height=38, corner_radius=10, border_width=1,
                              fg_color=C["card2"], border_color=C["line"], text_color=C["text"],
                              placeholder_text=placeholder, placeholder_text_color=C["muted"],
                              font=font(13), show=show)
        if value:
            widget.insert(0, value)
        return widget

    # ---------- каркас ----------

    def build_shell(self):
        root = self.root
        root.grid_columnconfigure(1, weight=1)
        root.grid_rowconfigure(0, weight=1)

        side = ctk.CTkFrame(root, width=230, fg_color=C["side"], corner_radius=20, border_width=1,
                            border_color=C["line"])
        side.grid(row=0, column=0, sticky="ns", padx=(16, 8), pady=16)
        side.grid_propagate(False)
        side.grid_rowconfigure(6, weight=1)
        side.grid_columnconfigure(0, weight=1)

        self.label(side, "●  Донат-цель", 19, True).grid(row=0, column=0, sticky="w", padx=22, pady=(26, 2))
        self.label(side, "для OBS", 12, False, C["muted"]).grid(row=1, column=0, sticky="w", padx=44, pady=(0, 22))

        items = (("home", "⌂", "Главная"), ("goals", "◎", "Цели"),
                 ("connections", "⇄", "Подключения"), ("view", "◐", "Вид и OBS"))
        for index, (name, icon, title) in enumerate(items):
            button = ctk.CTkButton(side, text="%s    %s" % (icon, title), anchor="w", height=46, corner_radius=12,
                                   fg_color="transparent", hover_color=C["card2"], text_color=C["muted"],
                                   font=font(15), command=lambda n=name: self.show_page(n))
            button.grid(row=2 + index, column=0, sticky="ew", padx=14, pady=3)
            self.nav[name] = button

        box = ctk.CTkFrame(side, fg_color=C["card"], corner_radius=14, border_width=1, border_color=C["line"])
        box.grid(row=7, column=0, sticky="ew", padx=14, pady=(0, 16))
        self.label(box, "Площадки", 12, True, C["muted"]).pack(anchor="w", padx=14, pady=(12, 4))
        for key, name in (("da", "DonationAlerts"), ("dx", "DonateX")):
            row = ctk.CTkFrame(box, fg_color="transparent", corner_radius=10, cursor="hand2")
            row.pack(fill="x", padx=6, pady=(0, 6))
            row.grid_columnconfigure(1, weight=1)
            dot = self.label(row, "●", 13, False, C["warn"])
            dot.grid(row=0, column=0, sticky="w", padx=(8, 0), pady=(6, 0))
            title = self.label(row, name, 13, True)
            title.grid(row=0, column=1, sticky="w", padx=(6, 8), pady=(6, 0))
            note = self.label(row, "", 11, False, C["muted"], wraplength=150, justify="left")
            note.grid(row=1, column=1, sticky="w", padx=(6, 8), pady=(0, 6))
            self.status_widgets[key].append((dot, note))
            for widget in (row, dot, title, note):
                widget.configure(cursor="hand2")
                widget.bind("<Button-1>", lambda e: self.show_page("connections"))
                widget.bind("<Enter>", lambda e, r=row: r.configure(fg_color=C["card2"]))
                widget.bind("<Leave>", lambda e, r=row: r.configure(fg_color="transparent"))

        content = ctk.CTkFrame(root, fg_color="transparent")
        content.grid(row=0, column=1, sticky="nsew", padx=(8, 16), pady=16)
        content.grid_columnconfigure(0, weight=1)
        content.grid_rowconfigure(1, weight=1)
        self.header = self.label(content, "", 28, True)
        self.header.grid(row=0, column=0, sticky="w", padx=4, pady=(4, 14))
        self.content = content

    def new_page(self, name, scroll=False):
        page = ctk.CTkFrame(self.content, fg_color="transparent")
        page.grid(row=1, column=0, sticky="nsew")
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(0, weight=1)
        self.pages[name] = page
        if not scroll:
            return page
        inner = ctk.CTkScrollableFrame(page, fg_color="transparent", corner_radius=0,
                                       scrollbar_button_color=C["line"],
                                       scrollbar_button_hover_color=C["muted"])
        inner.grid(row=0, column=0, sticky="nsew")
        inner.grid_columnconfigure(0, weight=1)
        return inner

    def show_page(self, name):
        titles = {"home": "Главная", "goals": "Цели", "connections": "Подключения", "view": "Вид и OBS"}
        self.pages[name].tkraise()
        self.header.configure(text=titles[name])
        for key, button in self.nav.items():
            active = key == name
            button.configure(fg_color="#3a3248" if active else "transparent",
                             text_color="#efe2ff" if active else C["muted"])

    # ---------- главная ----------

    def build_home(self):
        page = self.new_page("home")
        page.grid_columnconfigure(0, weight=3)
        page.grid_columnconfigure(1, weight=2)
        page.grid_rowconfigure(2, weight=1)

        hero = self.card(page)
        hero.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 14))
        hero.grid_columnconfigure(0, weight=1)
        left = ctk.CTkFrame(hero, fg_color="transparent")
        left.grid(row=0, column=0, sticky="nsew", padx=26, pady=22)
        self.hero_title = self.label(left, "", 14, False, C["muted"])
        self.hero_title.pack(anchor="w")
        self.hero_total = self.label(left, "", 46, True)
        self.hero_total.pack(anchor="w", pady=(2, 0))
        self.hero_of = self.label(left, "", 15, False, C["muted"])
        self.hero_of.pack(anchor="w", pady=(0, 16))
        row = ctk.CTkFrame(left, fg_color="transparent")
        row.pack(anchor="w")
        self.button(row, "+  Добавить сумму", self.manual_add, "primary", 170).pack(side="left", padx=(0, 8))
        self.button(row, "Задать сумму", self.manual_set, "soft", 140).pack(side="left", padx=8)
        self.button(row, "Сбросить", self.manual_reset, "danger", 110).pack(side="left", padx=8)
        self.ring = Ring(hero, 200)
        self.ring.grid(row=0, column=1, padx=(10, 26), pady=14)

        bar_card = self.card(page)
        bar_card.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 14))
        self.label(bar_card, "Прогресс по ступеням", 14, True).pack(anchor="w", padx=24, pady=(18, 0))
        self.bar = Bar(bar_card)
        self.bar.pack(fill="x", padx=8, pady=(8, 0))
        self.next_label = self.label(bar_card, "", 14, False, C["muted"])
        self.next_label.pack(anchor="w", padx=24, pady=(0, 18))

        tiers_card = self.card(page)
        tiers_card.grid(row=2, column=0, sticky="nsew", padx=(0, 7))
        self.label(tiers_card, "Ступени", 14, True).pack(anchor="w", padx=24, pady=(18, 6))
        self.home_tiers = ctk.CTkScrollableFrame(tiers_card, fg_color="transparent", height=150)
        self.home_tiers.pack(fill="both", expand=True, padx=10, pady=(0, 12))

        log_card = self.card(page)
        log_card.grid(row=2, column=1, sticky="nsew", padx=(7, 0))
        self.label(log_card, "Журнал событий", 14, True).pack(anchor="w", padx=24, pady=(18, 6))
        self.log_box = ctk.CTkTextbox(log_card, fg_color=C["card2"], text_color=C["muted"], corner_radius=12,
                                      font=font(12), wrap="word", height=150, border_width=0)
        self.log_box.pack(fill="both", expand=True, padx=18, pady=(0, 18))
        self.log_box.configure(state="disabled")

    # ---------- цели ----------

    def build_goals(self):
        page = self.new_page("goals")
        page.grid_rowconfigure(1, weight=1)

        top = self.card(page)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 14))
        row = ctk.CTkFrame(top, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=18)
        self.label(row, "Название шкалы", 13, False, C["muted"]).pack(side="left")
        self.title_entry = self.entry(row, 320, value=self.store.data["settings"]["title"])
        self.title_entry.pack(side="left", padx=(12, 24))
        self.label(row, "Валюта", 13, False, C["muted"]).pack(side="left")
        self.symbol_entry = self.entry(row, 70, value=self.store.data["settings"]["symbol"])
        self.symbol_entry.pack(side="left", padx=12)
        for widget in (self.title_entry, self.symbol_entry):
            widget.bind("<FocusOut>", lambda event: self.save_title())
            widget.bind("<Return>", lambda event: self.save_title())

        list_card = self.card(page)
        list_card.grid(row=1, column=0, sticky="nsew", pady=(0, 14))
        self.label(list_card, "Ступени цели (нажмите на строку, чтобы изменить)", 14, True).pack(
            anchor="w", padx=24, pady=(18, 6))
        self.goal_tiers = ctk.CTkScrollableFrame(list_card, fg_color="transparent")
        self.goal_tiers.pack(fill="both", expand=True, padx=10, pady=(0, 12))

        form = self.card(page)
        form.grid(row=2, column=0, sticky="ew")
        row = ctk.CTkFrame(form, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=18)
        self.tier_amount = self.entry(row, 110, "Сумма")
        self.tier_amount.pack(side="left", padx=(0, 10))
        self.button(row, "Удалить", self.tier_delete, "danger", 96).pack(side="right", padx=(6, 0))
        self.button(row, "Заменить", self.tier_replace, "soft", 110).pack(side="right", padx=6)
        self.button(row, "Добавить", self.tier_add, "primary", 110).pack(side="right", padx=6)
        self.tier_name = self.entry(row, 200, "Название / награда")
        self.tier_name.pack(side="left", fill="x", expand=True, padx=(0, 10))

    # ---------- подключения ----------

    def service_card(self, page, row, key, title, redirect, apps_url, login, logout, has_builtin, note_extra=""):
        """Карточка площадки: статус, кнопка входа, а своё приложение и токен спрятаны в «Дополнительно»."""
        card = self.card(page)
        card.grid(row=row, column=0, sticky="ew", pady=(0, 14))
        head = ctk.CTkFrame(card, fg_color="transparent")
        head.pack(fill="x", padx=24, pady=(18, 4))
        self.label(head, title, 17, True).pack(side="left")
        dot = self.label(head, "●", 14, False, C["warn"])
        dot.pack(side="left", padx=(14, 6))
        note = self.label(head, "", 13, False, C["muted"])
        note.pack(side="left")
        self.status_widgets[key].append((dot, note))

        if has_builtin:
            text = "Нажмите «Войти», разрешите доступ на сайте, и всё: программа подключится сама."
        else:
            text = ("Один раз нужен Client ID приложения: создайте приложение на сайте (кнопка ниже), вставьте туда "
                    "Redirect URI, а Client ID впишите в «Дополнительно». Секрет не нужен.\n"
                    "Дальше достаточно кнопки «Войти».")
        self.label(card, text + note_extra, 12, False, C["muted"], justify="left", wraplength=780).pack(
            anchor="w", padx=24, pady=(0, 10))
        buttons = ctk.CTkFrame(card, fg_color="transparent")
        buttons.pack(fill="x", padx=24, pady=(0, 6))
        self.button(buttons, "Войти через " + title, login, "primary", 250).pack(side="left", padx=(0, 8))
        self.button(buttons, "Отключить", logout, "soft", 140).pack(side="left", padx=8)

        extra = ctk.CTkFrame(card, fg_color="transparent")
        grid = ctk.CTkFrame(extra, fg_color="transparent")
        grid.pack(fill="x", padx=24, pady=(4, 8))
        grid.grid_columnconfigure(0, minsize=110)

        def toggle():
            if extra.winfo_ismapped():
                extra.pack_forget()
                more.configure(text="Дополнительно ▾")
            else:
                extra.pack(fill="x", padx=3, pady=(0, 8), after=more)
                more.configure(text="Дополнительно ▴")

        more = self.button(card, "Дополнительно ▾", toggle, "ghost", 170)
        more.pack(anchor="w", padx=24, pady=(4, 16))
        if not has_builtin:
            extra.pack(fill="x", padx=3, pady=(0, 8))
            more.configure(text="Дополнительно ▴")
        return card, grid, redirect, apps_url

    def build_connections(self):
        page = self.new_page("connections", scroll=True)
        settings = self.store.data["settings"]

        # --- DonationAlerts ---
        _, grid, redirect, apps_url = self.service_card(
            page, 0, "da", "DonationAlerts", DA_REDIRECT,
            "https://www.donationalerts.com/application/clients", self.da_login, self.da_logout, bool(DA_APP_ID))
        self.button(grid, "Открыть страницу приложений", lambda: webbrowser.open(apps_url),
                    "soft", 230).grid(row=0, column=1, sticky="w", padx=14, pady=5)
        self.label(grid, "Redirect URI", 13, False, C["muted"]).grid(row=1, column=0, sticky="w", pady=5)
        field = self.entry(grid, 420, value=redirect)
        field.configure(state="readonly")
        field.grid(row=1, column=1, padx=14)
        self.button(grid, "Копировать", lambda: self.copy_text(redirect), "soft", 120).grid(row=1, column=2)
        self.label(grid, "Client ID", 13, False, C["muted"]).grid(row=2, column=0, sticky="w", pady=5)
        self.da_id = self.entry(grid, 420, value=settings["da_client_id"])
        self.da_id.grid(row=2, column=1, padx=14)
        self.label(grid, "Client Secret", 13, False, C["muted"]).grid(row=3, column=0, sticky="w", pady=5)
        self.da_secret = self.entry(grid, 420, show="•", value=settings["da_client_secret"])
        self.da_secret.grid(row=3, column=1, padx=14)
        self.label(grid, "(необязательно)", 12, False, C["muted"]).grid(row=3, column=2, sticky="w")

        # --- DonateX ---
        _, grid, redirect, apps_url = self.service_card(
            page, 1, "dx", "DonateX", DX_REDIRECT,
            "https://donatex.gg/streamer/settings#oauth-apps", self.dx_login, self.dx_logout, bool(DX_APP_ID))
        self.button(grid, "Открыть страницу приложений", lambda: webbrowser.open(apps_url),
                    "soft", 230).grid(row=0, column=1, sticky="w", padx=14, pady=5)
        self.label(grid, "Redirect URI", 13, False, C["muted"]).grid(row=1, column=0, sticky="w", pady=5)
        field = self.entry(grid, 420, value=redirect)
        field.configure(state="readonly")
        field.grid(row=1, column=1, padx=14)
        self.button(grid, "Копировать", lambda: self.copy_text(redirect), "soft", 120).grid(row=1, column=2)
        self.label(grid, "Client ID", 13, False, C["muted"]).grid(row=2, column=0, sticky="w", pady=5)
        self.dx_id = self.entry(grid, 420, value=settings["dx_client_id"])
        self.dx_id.grid(row=2, column=1, padx=14)
        self.label(grid, "Client Secret", 13, False, C["muted"]).grid(row=3, column=0, sticky="w", pady=5)
        self.dx_secret = self.entry(grid, 420, show="•", value=settings["dx_client_secret"])
        self.dx_secret.grid(row=3, column=1, padx=14)
        self.label(grid, "(необязательно)", 12, False, C["muted"]).grid(row=3, column=2, sticky="w")
        self.label(grid, "Или токен", 13, False, C["muted"]).grid(row=4, column=0, sticky="w", pady=5)
        self.dx_token = self.entry(grid, 420, show="•", value=settings["dx_token"])
        self.dx_token.grid(row=4, column=1, padx=14)
        self.label(grid, "кабинет → Настройки → API и доступ", 12, False, C["muted"]).grid(
            row=5, column=1, sticky="w", padx=14)

        common = self.card(page)
        common.grid(row=2, column=0, sticky="ew")
        row = ctk.CTkFrame(common, fg_color="transparent")
        row.pack(fill="x", padx=24, pady=18)
        self.label(row, "Опрос каждые, сек", 13, False, C["muted"]).pack(side="left")
        self.poll_entry = self.entry(row, 60, value=str(settings["poll_seconds"]))
        self.poll_entry.pack(side="left", padx=(12, 22))
        self.test_switch = ctk.CTkSwitch(row, text="Считать тестовые донаты", font=font(13), text_color=C["text"],
                                         progress_color=C["accent"], button_color="#ffffff",
                                         fg_color=C["line"])
        if settings["count_test"]:
            self.test_switch.select()
        self.test_switch.pack(side="left", padx=6)
        self.button(row, "Сохранить и проверить", self.save_connections, "primary", 210).pack(side="right")

    # ---------- вид и OBS ----------

    def build_view(self):
        page = self.new_page("view")
        colors = self.card(page)
        colors.grid(row=0, column=0, sticky="ew", pady=(0, 14))
        self.label(colors, "Цвета шкалы в OBS", 15, True).pack(anchor="w", padx=24, pady=(18, 8))
        self.swatches = {}
        for key, title in (("bar_color", "Цвет полосы"), ("bg_color", "Фон плашки"), ("text_color", "Текст")):
            row = ctk.CTkFrame(colors, fg_color="transparent")
            row.pack(fill="x", padx=24, pady=5)
            self.label(row, title, 13, False, C["muted"], width=130, anchor="w").pack(side="left")
            swatch = ctk.CTkButton(row, text="", width=70, height=34, corner_radius=10, border_width=1,
                                   border_color=C["line"], fg_color=self.store.data["settings"][key],
                                   hover_color=self.store.data["settings"][key],
                                   command=lambda k=key: self.pick_color(k))
            swatch.pack(side="left", padx=12)
            self.button(row, "Выбрать цвет", lambda k=key: self.pick_color(k), "soft", 140).pack(side="left")
            self.swatches[key] = swatch
        ctk.CTkFrame(colors, fg_color="transparent", height=14).pack()

        obs = self.card(page)
        obs.grid(row=1, column=0, sticky="ew")
        self.label(obs, "Подключение к OBS", 15, True).pack(anchor="w", padx=24, pady=(18, 4))
        self.label(obs, "Источники → «+» → Браузер → поставьте галочку «Локальный файл» и вставьте путь:",
                   12, False, C["muted"]).pack(anchor="w", padx=24, pady=(0, 10))
        path = os.path.join(OVERLAY_DIR, "goal.html")
        row = ctk.CTkFrame(obs, fg_color="transparent")
        row.pack(fill="x", padx=24, pady=(0, 6))
        field = self.entry(row, 640, value=path)
        field.configure(state="readonly")
        field.pack(side="left")
        self.button(row, "Скопировать путь", lambda: self.copy_text(path), "primary", 170).pack(side="left", padx=14)
        self.label(obs, "Размер источника подберите по числу ступеней, например 700 × 320.",
                   12, False, C["muted"]).pack(anchor="w", padx=24, pady=(6, 20))

    # ---------- обновление экрана ----------

    def render_tiers(self, parent, snapshot, selectable, chips=True):
        for child in parent.winfo_children():
            child.destroy()
        if not snapshot["tiers"]:
            self.label(parent, "Ступеней пока нет. Добавьте их на вкладке «Цели».", 13, False, C["muted"]).pack(
                anchor="w", padx=14, pady=10)
            return
        for index, tier in enumerate(snapshot["tiers"]):
            chosen = selectable and self.selected == index
            row = ctk.CTkFrame(parent, corner_radius=12, height=48,
                               fg_color="#3a3248" if chosen else "transparent",
                               border_width=1 if chosen else 0, border_color=C["accent"])
            row.pack(fill="x", padx=4, pady=3)
            row.pack_propagate(False)
            dot = self.label(row, "✔" if tier["done"] else "○", 15, True,
                             C["good"] if tier["done"] else C["muted"], width=34)
            dot.pack(side="left", padx=(10, 0))
            amount = self.label(row, "%s %s" % (fmt(tier["amount"]), snapshot["symbol"]), 14, True, width=104,
                                anchor="w")
            amount.pack(side="left")
            chip = ctk.CTkLabel(row, text="достигнута" if tier["done"] else "в процессе", font=font(11, True),
                                text_color=C["good"] if tier["done"] else C["warn"], corner_radius=8,
                                fg_color=mix(C["card"], C["good"] if tier["done"] else C["warn"], 0.14),
                                width=96, height=26)
            if chips:
                chip.pack(side="right", padx=12)
            name = self.label(row, tier["name"], 14, False, C["text"] if tier["done"] else "#c4bdd0", anchor="w")
            name.pack(side="left", fill="x", expand=True, padx=(6, 8))
            if selectable:
                for widget in (row, dot, amount, name, chip):
                    widget.bind("<Button-1>", lambda event, i=index: self.select_tier(i))

    def refresh_all(self):
        snapshot = self.goal.snapshot()
        symbol = snapshot["symbol"]
        self.hero_title.configure(text=snapshot["title"])
        self.hero_total.configure(text="%s %s" % (fmt(snapshot["total"]), symbol))
        if snapshot["max"] > 0:
            self.hero_of.configure(text="из %s %s" % (fmt(snapshot["max"]), symbol))
            pct = snapshot["total"] / snapshot["max"]
        else:
            self.hero_of.configure(text="цели не заданы")
            pct = 0
        done = sum(1 for t in snapshot["tiers"] if t["done"])
        self.ring.set(pct, "%d из %d ступеней" % (done, len(snapshot["tiers"])))
        self.bar.set(snapshot)
        next_tier = next((t for t in snapshot["tiers"] if not t["done"]), None)
        if next_tier:
            self.next_label.configure(text="Следующая цель: %s  ·  %s %s" % (
                next_tier["name"], fmt(next_tier["amount"]), symbol))
        else:
            self.next_label.configure(text="Все цели достигнуты!" if snapshot["tiers"]
                                      else "Добавьте цели на вкладке «Цели»")
        if self.selected is not None and self.selected >= len(snapshot["tiers"]):
            self.selected = None
        self.render_tiers(self.home_tiers, snapshot, False, False)
        self.render_tiers(self.goal_tiers, snapshot, True)
        for key, swatch in self.swatches.items():
            color = self.store.data["settings"][key]
            swatch.configure(fg_color=color, hover_color=color)
        write_overlay_state(snapshot)

    def set_status(self, key, text):
        self.status_text[key] = text
        color = status_color(text)
        for dot, note in self.status_widgets[key]:
            dot.configure(text_color=color)
            note.configure(text=text)

    def log(self, text):
        stamp = time.strftime("%H:%M:%S")
        self.log_box.configure(state="normal")
        self.log_box.insert("end", "%s   %s\n" % (stamp, text))
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def after_change(self):
        self.store.save()
        self.refresh_all()

    # ---------- диалоги ----------

    def dialog(self, title, text, yes="OK", no=None):
        result = {"value": False}
        top = ctk.CTkToplevel(self.root)
        top.title(title)
        top.configure(fg_color=C["card"])
        top.geometry("440x200")
        top.resizable(False, False)
        top.transient(self.root)
        self.label(top, title, 17, True).pack(anchor="w", padx=26, pady=(24, 4))
        self.label(top, text, 13, False, C["muted"], wraplength=388, justify="left").pack(anchor="w", padx=26)
        row = ctk.CTkFrame(top, fg_color="transparent")
        row.pack(side="bottom", anchor="e", padx=22, pady=20)

        def finish(value):
            result["value"] = value
            top.destroy()

        if no:
            self.button(row, no, lambda: finish(False), "soft", 110).pack(side="left", padx=6)
        self.button(row, yes, lambda: finish(True), "primary", 110).pack(side="left", padx=6)
        top.after(200, lambda: (top.lift(), top.focus_force(), top.grab_set()))
        self.root.wait_window(top)
        return result["value"]

    def ask_number(self, title, prompt):
        value = ctk.CTkInputDialog(text=prompt, title=title).get_input()
        if value is None or not value.strip():
            return None
        try:
            return float(value.replace(" ", "").replace(",", "."))
        except ValueError:
            self.dialog("Ошибка", "Нужно число, например 500")
            return None

    # ---------- донаты ----------

    def on_donation(self, source, event):
        name = self.providers[source].name
        if event["amount"] is None:
            self.log("%s: %s прислал %s %s, но для этой валюты не задан курс. Добавьте её в «rates» файла "
                     "goal_data.json - сумма не засчитана." % (name, event["name"], event["raw_amount"],
                                                               event["currency"]))
            return
        new_tiers = self.goal.add(event["amount"])
        symbol = self.store.data["settings"]["symbol"]
        message = (" «%s»" % event["message"][:60]) if event["message"] else ""
        self.log("%s: %s - %s %s%s" % (name, event["name"], fmt(event["amount"]), symbol, message))
        for tier in new_tiers:
            self.log("ЦЕЛЬ ДОСТИГНУТА: %s (%s %s)" % (tier["name"], fmt(tier["amount"]), symbol))
            self.root.bell()
        self.after_change()

    def process_queue(self):
        try:
            while True:
                item = self.queue.get_nowait()
                kind = item[0]
                if kind == "status":
                    self.set_status(item[1], item[2])
                elif kind == "donation":
                    self.on_donation(item[1], item[2])
                elif kind == "log":
                    self.log(item[1])
        except queue.Empty:
            pass
        self.root.after(300, self.process_queue)

    def poll_loop(self, key):
        provider = self.providers[key]
        last_status = None
        while not self.stop.is_set():
            try:
                events, status = provider.poll()
            except Exception as error:  # сеть, лимиты, смена API - программа продолжает работать
                events, status = [], "нет связи: %s" % error
            if status != last_status:
                self.queue.put(("status", key, status))
                last_status = status
            for event in events:
                self.queue.put(("donation", key, event))
            try:
                seconds = max(5, int(self.store.data["settings"]["poll_seconds"]))
            except (TypeError, ValueError):
                seconds = 10
            self.wake.wait(seconds)
            self.wake.clear()

    # ---------- кнопки ----------

    def manual_add(self):
        value = self.ask_number("Добавить сумму", "Сколько добавить к собранному?")
        if value is None:
            return
        new_tiers = self.goal.add(value)
        self.log("Вручную добавлено: %s %s" % (fmt(value), self.store.data["settings"]["symbol"]))
        for tier in new_tiers:
            self.log("ЦЕЛЬ ДОСТИГНУТА: %s" % tier["name"])
        self.after_change()

    def manual_set(self):
        value = self.ask_number("Задать сумму", "Какая сумма собрана сейчас?")
        if value is None:
            return
        self.goal.set_total(value)
        self.log("Сумма задана вручную: %s" % fmt(value))
        self.after_change()

    def manual_reset(self):
        if self.dialog("Сброс", "Обнулить собранную сумму?", "Сбросить", "Отмена"):
            self.goal.reset()
            self.log("Шкала сброшена в 0")
            self.after_change()

    def parse_amount(self, text):
        try:
            value = float(text.replace(" ", "").replace(",", "."))
        except ValueError:
            self.dialog("Ошибка", "Сумма должна быть числом, например 2000")
            return None
        if value <= 0:
            self.dialog("Ошибка", "Сумма должна быть больше нуля")
            return None
        return int(value) if value == int(value) else value

    def fill_form(self, amount, name):
        self.tier_amount.delete(0, "end")
        self.tier_name.delete(0, "end")
        if amount != "":
            self.tier_amount.insert(0, str(amount))
        if name:
            self.tier_name.insert(0, name)

    def select_tier(self, index):
        self.selected = index
        tier = self.goal.tiers()[index]
        self.fill_form(tier["amount"], tier["name"])
        self.render_tiers(self.goal_tiers, self.goal.snapshot(), True)

    def tier_add(self):
        amount = self.parse_amount(self.tier_amount.get())
        name = self.tier_name.get().strip()
        if amount is None:
            return
        if not name:
            self.dialog("Ошибка", "Впишите название цели")
            return
        self.store.data["tiers"].append({"amount": amount, "name": name})
        self.goal.sync_silently()
        self.selected = None
        self.fill_form("", "")
        self.after_change()

    def tier_replace(self):
        if self.selected is None:
            self.dialog("Подсказка", "Сначала нажмите на строку в списке ступеней")
            return
        amount = self.parse_amount(self.tier_amount.get())
        name = self.tier_name.get().strip()
        if amount is None or not name:
            return
        target = self.goal.tiers()[self.selected]
        for tier in self.store.data["tiers"]:
            if tier is target:
                tier["amount"], tier["name"] = amount, name
                break
        self.goal.sync_silently()
        self.selected = None
        self.fill_form("", "")
        self.after_change()

    def tier_delete(self):
        if self.selected is None:
            return
        target = self.goal.tiers()[self.selected]
        self.store.data["tiers"] = [t for t in self.store.data["tiers"] if t is not target]
        self.goal.sync_silently()
        self.selected = None
        self.fill_form("", "")
        self.after_change()

    def save_title(self):
        settings = self.store.data["settings"]
        settings["title"] = self.title_entry.get().strip() or "Цель стрима"
        settings["symbol"] = self.symbol_entry.get().strip()
        self.after_change()

    def pick_color(self, key):
        current = self.store.data["settings"][key]
        picked = colorchooser.askcolor(color=current, parent=self.root)
        if picked and picked[1]:
            self.store.data["settings"][key] = picked[1]
            self.after_change()

    def save_connections(self):
        settings = self.store.data["settings"]
        settings["da_client_id"] = self.da_id.get().strip()
        settings["da_client_secret"] = self.da_secret.get().strip()
        settings["dx_token"] = self.dx_token.get().strip()
        settings["dx_client_id"] = self.dx_id.get().strip()
        settings["dx_client_secret"] = self.dx_secret.get().strip()
        settings["count_test"] = bool(self.test_switch.get())
        try:
            settings["poll_seconds"] = max(5, int(self.poll_entry.get()))
        except ValueError:
            settings["poll_seconds"] = 10
        self.poll_entry.delete(0, "end")
        self.poll_entry.insert(0, str(settings["poll_seconds"]))
        self.store.save()
        self.log("Настройки подключений сохранены, проверяю...")
        self.wake.set()

    def da_login(self):
        self.save_connections()
        provider = self.providers["da"]
        if not provider.configured():
            self.dialog("DonationAlerts", "Сначала впишите Client ID приложения (раздел «Дополнительно»)")
            return
        threading.Thread(target=self._login_thread, args=(provider, "DonationAlerts", DA_PORT), daemon=True).start()

    def dx_login(self):
        self.save_connections()
        provider = self.providers["dx"]
        if not provider.has_app():
            self.dialog("DonateX", "Сначала впишите Client ID приложения (раздел «Дополнительно»)")
            return
        threading.Thread(target=self._login_thread, args=(provider, "DonateX", DX_PORT), daemon=True).start()

    def _login_thread(self, provider, title, port):
        """Одна кнопка: открыть сайт, дождаться согласия, забрать токен."""
        self.queue.put(("log", "Открываю браузер: войдите в %s и нажмите «Разрешить»." % title))
        try:
            url = provider.authorize_url()
            webbrowser.open(url)
            params, error = wait_for_callback(port=port, state=getattr(provider, "state", None),
                                              state_optional=hasattr(provider, "verifier_ok"))
        except OSError as problem:
            self.queue.put(("log", "Не удалось принять ответ от %s (порт %d занят?): %s" % (title, port, problem)))
            return
        if not params:
            self.queue.put(("log", "Вход не завершён%s." % ((": " + error) if error else " (время вышло)")))
            return
        try:
            if hasattr(provider, "login_with_result"):
                ok = provider.login_with_result(params)
            else:
                ok = provider.login_with_code(params.get("code", ""))
        except ConnectionError as problem:
            self.queue.put(("log", "Нет связи с %s: %s" % (title, problem)))
            return
        if ok:
            self.queue.put(("log", "%s подключён." % title))
            self.wake.set()
        else:
            self.queue.put(("log", "%s не принял вход: проверьте Client ID и Redirect URI в приложении. Ответ сайта: %s" % (
                title, LAST_HTTP_ERROR[0] or "нет ответа")))

    def da_logout(self):
        self.providers["da"].logout()
        self.log("DonationAlerts отключён.")
        self.wake.set()

    def dx_logout(self):
        self.providers["dx"].logout()
        self.log("DonateX отключён.")
        self.wake.set()

    def copy_text(self, text):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.log("Скопировано: " + text)

    def on_close(self):
        self.stop.set()
        self.wake.set()
        self.store.save()
        self.root.destroy()


def main():
    ctk.set_appearance_mode("dark")
    root = ctk.CTk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
