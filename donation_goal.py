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
import re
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

from cast_icons import CAST_ICONS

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
DX_APP_ID = "42867642f16548ed"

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
        "lang": "ru",
        "ui_scale": 100,
        "nav_open": {"obs": True, "chat": True},
        "count_test": False,
        # Курсы к рублю для DonationAlerts (DonateX присылает сумму в рублях сам).
        # Пример: "USD": 90. Валюта без курса не засчитывается, а попадает в журнал.
        "rates": {"RUB": 1},
        "view": {},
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
    "bans": {},
    "plugins": {"goal": True, "snow": True},
    "snow": {"key": "", "channel": "", "mode": "chat", "size": 100, "every": 3, "nicks": {},
             "salute": True, "salute_min": 0, "sound": True, "volume": 70,
             "timeout": True, "timeouts": {}, "chatmsg": True},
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
        merge_defaults(self.data["bans"], BANS_DEFAULTS)
        if self.data["bans"]["ban_words"].strip().lower() == "бан":
            self.data["bans"]["ban_words"] = BAN_WORDS_DEFAULT
        if self.data["bans"]["mode"] not in ("rotate", "row", "col"):
            self.data["bans"]["mode"] = "rotate"
        if self.data["bans"]["unban_words"].strip().lower() == "разбан":
            self.data["bans"]["unban_words"] = UNBAN_WORDS_DEFAULT
        view = self.data["settings"]["view"]
        if view.get("show_next") is False:
            view.setdefault("next_pos", "hidden")
            view["next_pos"] = "hidden"
        if view.get("show_list") is False:
            view["list_pos"] = "hidden"
        view.pop("show_next", None)
        view.pop("show_list", None)
        view.pop("text_shadow", None)
        view.pop("line_gap", None)
        merge_defaults(view, VIEW_DEFAULTS)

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


# ======================= ВИД ШКАЛЫ (ОБЩИЙ ДЛЯ ПРЕВЬЮ И OBS) =======================
# Программа считает «сцену»: список фигур и надписей с прозрачностью, градиентами и размытием.
# Окно предпросмотра и страница для OBS рисуют одну и ту же сцену, поэтому они выглядят одинаково.

SHAPES = [("bar", "Полоса"), ("ring", "Круг")]
STYLES = [("flat", "Плоская"), ("gradient", "Градиент"), ("glass", "Стекло"), ("neon", "Неон"),
          ("blocks", "Блоки"), ("thin", "Тонкая линия с точкой")]
POSITIONS = [
    ("top-left", "Сверху слева"), ("top-center", "Сверху по центру"), ("top-right", "Сверху справа"),
    ("in-left", "Внутри слева"), ("in-center", "Внутри по центру"), ("in-right", "Внутри справа"),
    ("bottom-left", "Снизу слева"), ("bottom-center", "Снизу по центру"), ("bottom-right", "Снизу справа"),
    ("hidden", "Не показывать"),
]
LIST_POSITIONS = [item for item in POSITIONS if not item[0].startswith("in-")]
TEXT_FX = [("none", "Без эффекта"), ("shadow", "Тень"), ("glow", "Свечение")]
FONT_CHOICES = ["Segoe UI", "Arial", "Verdana", "Tahoma", "Trebuchet MS", "Calibri", "Cambria", "Georgia",
                "Times New Roman", "Consolas", "Courier New", "Impact", "Comic Sans MS", "Arial Black"]

VIEW_DEFAULTS = {
    "shape": "bar", "style": "flat", "font": "Segoe UI",
    "width": 700, "obs_scale": 100, "padding": 18, "box_radius": 14, "bg_on": True, "bg_alpha": 100,
    "bar_height": 26, "ring_size": 200, "ring_thickness": 24, "bar_stroke": 0, "show_ticks": True,
    "title_size": 26, "amount_size": 22, "percent_size": 18, "next_size": 18, "list_size": 16,
    "title_bold": True, "amount_bold": True, "next_bold": False, "text_fx": "none", "line_gap_pct": 135,
    "title_pos": "top-left", "current_pos": "top-right", "goal_pos": "top-right", "percent_pos": "hidden",
    "next_pos": "bottom-left", "list_pos": "bottom-left",
    "next_label": "Следующая цель", "done_text": "Все цели достигнуты!",
    "bar2_color": "", "track_color": "", "stroke_color": "",
    "title_color": "", "amount_color": "", "next_color": "", "list_color": "",
}


THEMES = [
    ("Классика", {"bar_color": "#7c5cff", "bg_color": "#17141f", "text_color": "#ffffff"},
     {"shape": "bar", "style": "gradient", "bar_height": 26, "bg_on": True, "text_fx": "none", "bar2_color": "",
      "track_color": "", "bar_stroke": 0}),
    ("Стекло", {"bar_color": "#6aa8ff", "bg_color": "#1b2338", "text_color": "#ffffff"},
     {"shape": "bar", "style": "glass", "bar_height": 34, "bg_on": True, "bg_alpha": 55, "text_fx": "shadow",
      "box_radius": 22, "bar2_color": "", "track_color": "", "bar_stroke": 0}),
    ("Неон", {"bar_color": "#ff2bd6", "bg_color": "#0b0713", "text_color": "#ffe9fb"},
     {"shape": "bar", "style": "neon", "bar_height": 22, "bg_on": True, "bg_alpha": 100, "text_fx": "glow",
      "box_radius": 12, "bar2_color": "", "track_color": "", "bar_stroke": 0}),
    ("Минимал", {"bar_color": "#ffffff", "bg_color": "#000000", "text_color": "#ffffff"},
     {"shape": "bar", "style": "thin", "bar_height": 12, "bg_on": False, "text_fx": "shadow", "bar2_color": "",
      "track_color": "", "bar_stroke": 0}),
    ("Круг", {"bar_color": "#35e0a1", "bg_color": "#10201c", "text_color": "#ffffff"},
     {"shape": "ring", "style": "gradient", "ring_size": 220, "ring_thickness": 26, "bg_on": True, "bg_alpha": 100,
      "text_fx": "none", "bar2_color": "", "track_color": "", "bar_stroke": 0}),
    ("Блоки", {"bar_color": "#ffb020", "bg_color": "#1c1710", "text_color": "#fff6e0"},
     {"shape": "bar", "style": "blocks", "bar_height": 28, "bg_on": True, "bg_alpha": 100, "text_fx": "none",
      "bar2_color": "", "track_color": "", "bar_stroke": 0}),
]



def money(value, symbol):
    return fmt(value) + ((" " + symbol) if symbol.strip() else "")


def _num(value):
    return round(value, 2)


def _rrect(x, y, w, h, r, fill="", a=1.0, g=None, stroke="", sa=1.0, sw=0, blur=0):
    w = max(0.0, w)
    return {"t": "rrect", "x": _num(x), "y": _num(y), "w": _num(w), "h": _num(h),
            "r": _num(max(0.0, min(r, w / 2, h / 2))), "fill": fill, "a": a, "g": g,
            "stroke": stroke, "sa": sa, "sw": sw, "blur": blur}


def _rect(x, y, w, h, fill, a=1.0):
    return {"t": "rect", "x": _num(x), "y": _num(y), "w": _num(max(0.0, w)), "h": _num(h), "fill": fill, "a": a}


def _oval(cx, cy, r, fill, a=1.0, blur=0):
    return {"t": "oval", "x": _num(cx), "y": _num(cy), "r": _num(max(0.0, r)), "fill": fill, "a": a, "blur": blur}


def _arc(cx, cy, r, w, a0, a1, color, a=1.0, round_cap=False, blur=0):
    """Дуга (градусы: 0 = вверх, по часовой стрелке). Нулевая длина не рисуется, но остаётся в списке."""
    return {"t": "arc", "x": _num(cx), "y": _num(cy), "r": _num(r), "w": _num(w), "a0": _num(a0), "a1": _num(a1),
            "color": color, "a": a, "round": round_cap, "blur": blur}


def _clip(x, y, w, h, r):
    """Всё, что нарисовано до _unclip, обрезается по скруглённой рамке (как overflow: hidden в CSS)."""
    return {"t": "clip", "x": _num(x), "y": _num(y), "w": _num(max(0.0, w)), "h": _num(h),
            "r": _num(max(0.0, min(r, w / 2, h / 2)))}


def _unclip():
    return {"t": "unclip"}


def _text(x, y, s, size, color, align="left", bold=True, fx="none"):
    return {"t": "text", "x": _num(x), "y": _num(y + size * 0.36), "s": s, "size": size, "color": color, "align": align,
            "bold": bold, "fx": fx}


def _vgrad(top, bottom, a_top=1.0, a_bottom=1.0):
    return {"d": "v", "c": [top, bottom], "a": [a_top, a_bottom]}


def _hgrad(left, right):
    return {"d": "h", "c": [left, right], "a": [1.0, 1.0]}


def _bar_items(items, x, y, w, h, pct, style, c):
    """Полоса. Число фигур зависит только от настроек, а не от процента: так работает плавная анимация."""
    r = h / 2.0
    fw = w * pct
    bar, bar2, track, bg = c["bar"], c["bar2"], c["track"], c["bg"]
    light = mix(bar, "#ffffff", 0.32)
    sw, scol = c["stroke"], c["stroke_color"]
    if style == "blocks":
        count, gap = 20, 4
        bw = (w - gap * (count - 1)) / count
        filled = int(round(pct * count))
        for i in range(count):
            bx = x + i * (bw + gap)
            if i < filled:
                items.append(_rrect(bx, y, bw, h, 4, g=_vgrad(bar2, bar), stroke=scol, sw=sw))
            else:
                items.append(_rrect(bx, y, bw, h, 4, track, a=0.9, stroke=scol, sw=sw))
        return
    if style == "thin":
        th = 6
        ty = y + (h - th) / 2.0
        items.append(_rrect(x, ty, w, th, th / 2.0, track))
        items.append(_rrect(x, ty, fw, th, th / 2.0, g=_hgrad(bar, bar2)))
        head = _oval(x + fw, ty + th / 2.0, 0, bar)
        glow = _oval(x + fw, ty + th / 2.0, 0, bar, 0.85, blur=6)
        if fw > 0:
            glow["r"], head["r"] = 11, 6.5
            head["fill"] = "#ffffff"
        items.append(glow)
        items.append(head)
    elif style == "glass":
        items.append(_rrect(x, y + 4, w, h, r, "#000000", 0.35, blur=7))
        items.append(_rrect(x, y, w, h, r, g=_vgrad(track, track, 0.75, 0.40)))
        items.append(_rrect(x + 1, y + 1, w - 2, h * 0.34, r, g=_vgrad("#000000", "#000000", 0.18, 0.0)))
        items.append(_clip(x, y, w, h, r))
        items.append(_rrect(x, y, fw, h, 0, g=_vgrad(bar2, bar, 0.96, 0.82)))
        items.append(_rrect(x, y + 1, fw, h * 0.46, 0, g=_vgrad("#ffffff", "#ffffff", 0.55, 0.04)))
        items.append(_rrect(x, y + h - 3, fw, 1.5, 0, "#ffffff", 0.30))
        items.append(_rrect(x + fw - 1.5, y, 1.5, h, 0, "#ffffff", 0.45))
        items.append(_unclip())
        items.append(_rrect(x, y, w, h, r, stroke=scol, sa=0.7, sw=1))
    elif style == "neon":
        items.append(_rrect(x, y, w, h, r, track, 0.55, stroke=bar, sa=0.45, sw=1))
        items.append(_rrect(x, y, fw, h, r, bar, 0.8, blur=11))
        items.append(_rrect(x, y, fw, h, r, bar, 0.9, blur=4))
        items.append(_clip(x, y, w, h, r))
        items.append(_rrect(x, y, fw, h, 0, mix(bar, bar2, 0.5)))
        items.append(_rrect(x, y + h * 0.24, fw, max(1.5, h * 0.14), 0, "#ffffff", 0.6))
        items.append(_unclip())
    elif style == "gradient":
        items.append(_rrect(x, y, w, h, r, track))
        items.append(_clip(x, y, w, h, r))
        items.append(_rrect(x, y, fw, h, 0, g=_hgrad(bar, bar2)))
        items.append(_unclip())
        items.append(_rrect(x, y, w, h, r, stroke=scol, sw=sw))
    else:
        items.append(_rrect(x, y, w, h, r, track))
        items.append(_clip(x, y, w, h, r))
        items.append(_rrect(x, y, fw, h, 0, bar))
        items.append(_unclip())
        items.append(_rrect(x, y, w, h, r, stroke=scol, sw=sw))
    for amount in c["ticks"]:
        items.append(_rect(x + w * amount - 1.5, y, 3, h, "#000000", 0.5))


def _ring_items(items, cx, cy, r_out, th, pct, style, c):
    bar, bar2, track = c["bar"], c["bar2"], c["track"]
    light = mix(bar, "#ffffff", 0.32)
    mid = r_out - th / 2.0
    end = 360.0 * pct
    if style == "blocks":
        count, gap = 24, 3.0
        filled = int(round(pct * count))
        each = 360.0 / count
        for i in range(count):
            items.append(_arc(cx, cy, mid, th, i * each + gap / 2, (i + 1) * each - gap / 2,
                              bar if i < filled else track, 1.0 if i < filled else 0.9))
        return
    if style == "thin":
        th = 6
        mid = r_out - th / 2.0
        items.append(_arc(cx, cy, mid, th, 0, 360, track))
        items.append(_arc(cx, cy, mid, th, 0, end, bar, 1.0, True))
        import math
        angle = math.radians(end - 90)
        hx, hy = cx + mid * math.cos(angle), cy + mid * math.sin(angle)
        items.append(_oval(hx, hy, 11 if pct > 0 else 0, bar, 0.85, blur=6))
        items.append(_oval(hx, hy, 6.5 if pct > 0 else 0, "#ffffff"))
        return
    if style == "glass":
        items.append(_arc(cx, cy + 4, mid, th, 0, 360, "#000000", 0.30, False, blur=7))
        items.append(_arc(cx, cy, mid, th, 0, 360, track, 0.6))
        items.append(_arc(cx, cy, r_out - 0.5, 1, 0, 360, c["stroke_color"], 0.6))
        items.append(_arc(cx, cy, r_out - th + 0.5, 1, 0, 360, c["stroke_color"], 0.45))
        items.append(_arc(cx, cy, mid, th, 0, end, mix(bar, bar2, 0.4), 0.88, False))
        items.append(_arc(cx, cy, mid + th * 0.2, th * 0.3, 0, end, "#ffffff", 0.40, False))
        return
    if style == "neon":
        items.append(_arc(cx, cy, mid, th * 0.55, 0, 360, track, 0.6))
        items.append(_arc(cx, cy, mid, th * 1.5, 0, end, bar, 0.8, True, blur=11))
        items.append(_arc(cx, cy, mid, th * 1.1, 0, end, bar, 0.9, True, blur=4))
        items.append(_arc(cx, cy, mid, th * 0.8, 0, end, mix(bar, bar2, 0.5), 1.0, False))
        items.append(_arc(cx, cy, mid, max(1.5, th * 0.2), 0, end, "#ffffff", 0.6, False))
        return
    items.append(_arc(cx, cy, mid, th, 0, 360, track))
    if style == "gradient":
        count = 60
        for i in range(count):
            items.append(_arc(cx, cy, mid, th, end * i / count, min(end, end * (i + 1) / count + 0.8),
                              mix(bar, bar2, i / (count - 1))))
        import math
        angle = math.radians(end - 90)
        pass
    else:
        items.append(_arc(cx, cy, mid, th, 0, end, bar, 1.0, False))


def build_scene(snap, view):
    v = view
    width = int(v["width"])
    pad = int(v["padding"])
    colors = snap["colors"]
    bar, bg, fg = colors["bar"], colors["bg"], colors["text"]
    symbol = snap["symbol"]
    total, goal = snap["total"], snap["max"]
    pct = max(0.0, min(1.0, total / goal)) if goal > 0 else 0.0
    style = v["style"]
    ring = v["shape"] == "ring"
    paint = {
        "bar": bar, "bg": bg,
        "bar2": v["bar2_color"] or mix(bar, "#ffffff", 0.38),
        "track": v["track_color"] or mix(bg, fg, 0.2),
        "stroke": int(v["bar_stroke"]), "stroke_color": v["stroke_color"] or mix(bg, fg, 0.45),
        "ticks": ([t["amount"] / goal for t in snap["tiers"] if goal > 0 and t["amount"] < goal]
                  if (not ring and v["show_ticks"]) else []),
    }
    fx = v["text_fx"]
    gap_k = int(v["line_gap_pct"]) / 100.0
    tiers = snap["tiers"]
    upcoming = [t for t in tiers if not t["done"]]
    if not tiers:
        next_text = ""
    elif upcoming:
        label = v["next_label"].strip()
        body = "%s (%s)" % (upcoming[0]["name"], money(upcoming[0]["amount"], symbol))
        next_text = ("%s: %s" % (label, body)) if label else body
    else:
        next_text = v["done_text"]
    texts = {
        "title": (snap["title"], v["title_size"], v["title_color"] or fg, v["title_bold"]),
        "current": (money(total, symbol), v["amount_size"], v["amount_color"] or fg, v["amount_bold"]),
        "goal": (money(goal, symbol) if goal > 0 else "", v["amount_size"], v["amount_color"] or fg, v["amount_bold"]),
        "percent": ("%d%%" % round(pct * 100), v["percent_size"], v["amount_color"] or fg, v["amount_bold"]),
        "next": (next_text, v["next_size"], v["next_color"] or fg, v["next_bold"]),
    }
    rows = []
    for tier in tiers:
        rows.append(("%s — %s" % (money(tier["amount"], symbol), tier["name"]), v["list_size"],
                     v["list_color"] or (bar if tier["done"] else mix(bg, fg, 0.75)), tier["done"],
                     bar if tier["done"] else mix(bg, fg, 0.6), tier["done"]))
    place = {}
    for key in ("title", "current", "goal", "percent", "next"):
        pos = v[key + "_pos"]
        if pos != "hidden" and texts[key][0].strip():
            place.setdefault(pos, []).append(key)
    list_pos = v["list_pos"] if rows and v["list_pos"] != "hidden" else None

    def lines(pos, stacked=False):
        keys = place.get(pos, [])
        out, parts, i = [], [], 0
        while i < len(keys):
            key = keys[i]
            if key == "current" and i + 1 < len(keys) and keys[i + 1] == "goal":
                if stacked:
                    out.append((texts["current"][0], texts["current"][1], texts["current"][2], texts["current"][3]))
                    out.append(("из " + texts["goal"][0], max(10, int(texts["goal"][1] * 0.7)), texts["goal"][2],
                                texts["goal"][3]))
                else:
                    parts.append(("%s / %s" % (fmt(total), money(goal, symbol)), texts["current"]))
                i += 2
                continue
            if stacked:
                out.append(texts[key])
            else:
                parts.append((texts[key][0], texts[key]))
            i += 1
        if parts:
            first = parts[0][1]
            out.insert(0, ("   ".join(p[0] for p in parts), max(p[1][1] for p in parts), first[2], first[3]))
        if pos == list_pos:
            out += rows
        return out

    def zone_height(zone):
        heights = [sum(line[1] * gap_k for line in lines("%s-%s" % (zone, side)))
                   for side in ("left", "center", "right")]
        return max(heights)

    def fit_size(text, size, bold, limit):
        """Если надпись не влезает по ширине, уменьшаем её шрифт."""
        try:
            width_now = pil_font(v["font"], bold, 100).getlength(text) * size / 100.0
        except Exception:
            return size
        if width_now <= limit or width_now <= 0:
            return size
        return max(8, int(size * limit / width_now))

    def emit_zone(items, zone, top, left, right):
        for side, x, align in (("left", left, "left"), ("center", (left + right) / 2.0, "center"),
                               ("right", right, "right")):
            y = top
            for line in lines("%s-%s" % (zone, side)):
                text, size, color, bold = line[:4]
                both = bool(lines("%s-left" % zone) and lines("%s-right" % zone)) and side != "center"
                limit = (right - left) * (0.48 if both else 1.0) - (size * 0.9 if len(line) > 4 else 0)
                size = fit_size(text, size, bold, limit)
                mid_y = y + size * gap_k / 2.0
                if len(line) > 4 and align == "left":
                    dot = size * 0.26
                    if line[5]:
                        items.append(_oval(x + dot + 1, mid_y, dot, line[4]))
                    else:
                        items.append(_arc(x + dot + 1, mid_y, dot - 1, 2, 0, 360, line[4]))
                    items.append(_text(x + size * 0.9, mid_y, text, size, color, align, bold, fx))
                else:
                    items.append(_text(x, mid_y, text, size, color, align, bold, fx))
                y += size * gap_k

    items = []
    y = pad
    top_h, bottom_h, in_h = zone_height("top"), zone_height("bottom"), zone_height("in")
    gap = 8
    if top_h:
        emit_zone(items, "top", y, pad, width - pad)
        y += top_h + gap
    if not ring:
        bar_h = 6 if style == "thin" else int(v["bar_height"])
        region = max(bar_h, in_h + 8 if in_h else 0)
        _bar_items(items, pad, y + (region - bar_h) / 2.0, width - 2 * pad, bar_h, pct, style, paint)
        if in_h:
            emit_zone(items, "in", y + (region - in_h) / 2.0, pad + 12, width - pad - 12)
        y += region
    else:
        diameter = int(v["ring_size"])
        thickness = 6 if style == "thin" else int(v["ring_thickness"])
        cx, cy = width / 2.0, y + diameter / 2.0
        _ring_items(items, cx, cy, diameter / 2.0, thickness, pct, style, paint)
        stack = []
        for side in ("left", "center", "right"):
            stack += lines("in-" + side, stacked=True)
        top = cy - sum(line[1] * gap_k for line in stack) / 2.0
        for line in stack:
            text, size, color, bold = line[:4]
            items.append(_text(cx, top + size * gap_k / 2.0, text, size, color, "center", bold, fx))
            top += size * gap_k
        y += diameter
    if bottom_h:
        y += gap
        emit_zone(items, "bottom", y, pad, width - pad)
        y += bottom_h
    height = int(round(y + pad))
    if v["bg_on"]:
        items.insert(0, _rrect(0, 0, width, height, int(v["box_radius"]), bg, int(v["bg_alpha"]) / 100.0))
    return {"w": width, "h": height, "zoom": int(v["obs_scale"]) / 100.0, "font": v["font"], "items": items}


# ======================= ОВЕРЛЕЙ ДЛЯ OBS =======================

OVERLAY_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>Цель донатов</title>
<style>
  html, body { margin: 0; padding: 0; background: transparent; overflow: hidden; }
  #wrap { position: relative; display: inline-block; }
  canvas { display: block; }
  #banner { display: none; position: absolute; left: 50%; bottom: 10px; transform: translateX(-50%);
            padding: 10px 18px; border-radius: 10px; font: 700 20px "Segoe UI", Arial, sans-serif;
            color: #fff; white-space: nowrap; }
</style>
</head>
<body>
<div id="wrap"><canvas id="cv"></canvas><div id="banner"></div></div>
<script>
var cv = document.getElementById("cv");
var ctx = cv.getContext("2d");
var shown = null, lastJson = "", raf = 0;
var qs = parseFloat(new URLSearchParams(location.search).get("s"));
// По умолчанию рисуем 1 к 1 с пикселями источника: так края и текст самые чёткие.
var S = Math.max(isFinite(qs) && qs > 0 ? qs : 1, window.devicePixelRatio || 1);

function lerp(a, b, t) { return a + (b - a) * t; }

function mixItem(a, b, t) {
  if (!a || a.t !== b.t) { return b; }
  var o = {};
  for (var k in b) {
    var x = a[k], y = b[k];
    if (typeof y === "number" && typeof x === "number") { o[k] = lerp(x, y, t); }
    else { o[k] = y; }
  }
  return o;
}

function rgba(hex, a) {
  var n = parseInt(hex.slice(1), 16);
  return "rgba(" + (n >> 16) + "," + ((n >> 8) & 255) + "," + (n & 255) + "," + a + ")";
}

function rr(x, y, w, h, r) {
  r = Math.max(0, Math.min(r, w / 2, h / 2));
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}

function paintOf(it) {
  var g = it.g;
  if (!g) { return rgba(it.fill, it.a); }
  var grad = g.d === "v" ? ctx.createLinearGradient(0, it.y, 0, it.y + it.h)
                         : ctx.createLinearGradient(it.x, 0, it.x + it.w, 0);
  grad.addColorStop(0, rgba(g.c[0], g.a[0]));
  grad.addColorStop(1, rgba(g.c[1], g.a[1]));
  return grad;
}

function px(v) { return Math.round(v * SC) / SC; }

function drawItem(it, family) {
  ctx.save();
  if (!it.blur) {
    // координаты по целым пикселям: без размытых краёв
    if (it.t === "rrect" || it.t === "rect") {
      var x2 = px(it.x + it.w), y2 = px(it.y + it.h);
      it = Object.assign({}, it, { x: px(it.x), y: px(it.y) });
      it.w = x2 - it.x; it.h = y2 - it.y;
    } else if (it.t === "text") {
      it = Object.assign({}, it, { x: px(it.x), y: px(it.y) });
    }
  }
  if (it.blur) { ctx.filter = "blur(" + (it.blur * SC) + "px)"; }
  if (it.t === "rrect") {
    if (it.w > 0) {
      rr(it.x, it.y, it.w, it.h, it.r);
      ctx.fillStyle = paintOf(it);
      if (it.fill || it.g) { ctx.fill(); }
      if (it.stroke && it.sw) {
        var s = it.sw / 2;
        rr(it.x + s, it.y + s, it.w - it.sw, it.h - it.sw, it.r - s);
        ctx.strokeStyle = rgba(it.stroke, it.sa); ctx.lineWidth = it.sw; ctx.stroke();
      }
    }
  } else if (it.t === "rect") {
    if (it.w > 0) { ctx.fillStyle = rgba(it.fill, it.a); ctx.fillRect(it.x, it.y, it.w, it.h); }
  } else if (it.t === "oval") {
    if (it.r > 0) { ctx.beginPath(); ctx.arc(it.x, it.y, it.r, 0, 6.2832); ctx.fillStyle = rgba(it.fill, it.a); ctx.fill(); }
  } else if (it.t === "arc") {
    if (Math.abs(it.a1 - it.a0) > 0.01) {
      var k = Math.PI / 180;
      ctx.beginPath();
      ctx.arc(it.x, it.y, it.r, (it.a0 - 90) * k, (it.a1 - 90) * k);
      ctx.lineWidth = it.w; ctx.lineCap = it.round ? "round" : "butt";
      ctx.strokeStyle = rgba(it.color, it.a); ctx.stroke();
    }
  } else if (it.t === "text") {
    ctx.font = (it.bold ? "700 " : "400 ") + it.size + "px " + family;
    ctx.textAlign = it.align; ctx.textBaseline = "alphabetic";
    if (it.fx === "shadow") {
      ctx.fillStyle = "rgba(0,0,0,0.65)"; ctx.fillText(it.s, it.x + 1.5, it.y + 2);
    } else if (it.fx === "glow") {
      ctx.filter = "blur(" + (Math.max(3, it.size * 0.22) * SC) + "px)";
      ctx.fillStyle = rgba(it.color, 0.9); ctx.fillText(it.s, it.x, it.y);
      ctx.filter = "none";
    }
    ctx.fillStyle = it.color; ctx.fillText(it.s, it.x, it.y);
  }
  ctx.restore();
}

var SC = S;

function draw(scene) {
  // Размер на странице = размер сцены x масштаб из программы (по умолчанию 100%).
  var fit = scene.zoom > 0 ? scene.zoom : 1;
  SC = S * fit;
  var pw = Math.round(scene.w * SC), ph = Math.round(scene.h * SC);
  if (cv.width !== pw || cv.height !== ph) {
    cv.width = pw;
    cv.height = ph;
  }
  cv.style.width = (scene.w * fit) + "px";
  cv.style.height = (scene.h * fit) + "px";
  document.getElementById("banner").style.fontSize = (20 * fit) + "px";
  ctx.setTransform(SC, 0, 0, SC, 0, 0);
  ctx.clearRect(0, 0, scene.w, scene.h);
  var family = '"' + scene.font + '", "Segoe UI", Arial, sans-serif';
  scene.items.forEach(function (it) {
    if (it.t === "clip") {
      var cx1 = px(it.x), cy1 = px(it.y), cx2 = px(it.x + it.w), cy2 = px(it.y + it.h);
      ctx.save(); rr(cx1, cy1, cx2 - cx1, cy2 - cy1, it.r); ctx.clip();
    } else if (it.t === "unclip") {
      ctx.restore();
    } else { drawItem(it, family); }
  });
}

function sameShape(a, b) {
  if (!a || a.w !== b.w || a.h !== b.h || a.items.length !== b.items.length) { return false; }
  for (var i = 0; i < a.items.length; i++) { if (a.items[i].t !== b.items[i].t) { return false; } }
  return true;
}

function show(scene) {
  cancelAnimationFrame(raf);
  if (!shown || !sameShape(shown, scene)) { shown = scene; draw(scene); return; }
  var from = shown, start = performance.now(), len = 700;
  function step(now) {
    var t = Math.min(1, (now - start) / len);
    t = t * (2 - t);
    var frame = { w: scene.w, h: scene.h, font: scene.font,
                  items: scene.items.map(function (it, i) { return mixItem(from.items[i], it, t); }) };
    draw(frame);
    if (t < 1) { raf = requestAnimationFrame(step); } else { shown = scene; }
  }
  raf = requestAnimationFrame(step);
}

function render(g) {
  if (!g || !g.scene) { return; }
  document.body.style.visibility = g.off ? "hidden" : "visible";
  var json = JSON.stringify(g.scene);
  if (json !== lastJson) { lastJson = json; show(g.scene); }
  var banner = document.getElementById("banner");
  var c = g.celebrate;
  if (c && (Date.now() / 1000 - c.at) < 10) {
    banner.style.display = "block";
    banner.style.background = g.colors.bar;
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
window.addEventListener("resize", function () { if (shown) { draw(shown); } });
load();
setInterval(load, 1500);
</script>
</body>
</html>
"""


# ======================= ОВЕРЛЕЙ ОТСТРАНЕНИЙ ДЛЯ OBS =======================

BANS_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>Отстранения</title>
<style>
  html, body { margin: 0; padding: 0; background: transparent; overflow: hidden; }
  #wrap { transform-origin: top left; display: inline-block; }
  #stage { position: relative; }
  .m-rotate #stage { overflow: hidden; perspective: 900px; }
  .m-row #stage { display: flex; flex-wrap: wrap; gap: 10px; align-items: flex-start; padding: 14px; }
  .m-rotate .cd { position: absolute; left: 14px; top: 14px; display: none; width: max-content; }
  .m-row .cd { position: relative; }
  .m-col #stage { display: flex; flex-direction: column; gap: 10px; align-items: flex-start; padding: 14px; }
  .m-col .cd { position: relative; }

  .cd { color: #fff; display: flex; align-items: center; gap: 10px; min-width: 250px; max-width: 330px; box-sizing: border-box;
        opacity: var(--all, 1); font-family: inherit; }
  .cd > .bgl { position: absolute; left: 0; top: 0; right: 0; bottom: 0; border-radius: inherit; opacity: var(--bga, 1); pointer-events: none; }
  .cd > .pgw { position: absolute; left: 0; top: 0; right: 0; bottom: 0; border-radius: inherit; overflow: hidden; pointer-events: none; }
  .cd > .av, .cd > .rg, .cd > .tx, .cd > .tm, .cd > .cn { position: relative; }
  .cd .av { flex: none; display: flex; align-items: center; justify-content: center; font-weight: 700; color: #fff; border-radius: 50%; overflow: hidden; }
  .cd .av img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .cd .tx { display: flex; flex-direction: column; min-width: 0; flex: 1; }
  .cd .tt { font-size: 10px; letter-spacing: .09em; text-transform: uppercase; opacity: .75; }
  .cd .nk { font-size: 16px; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .cd .tm { font-variant-numeric: tabular-nums; font-weight: 700; font-size: 20px; }
  .cd .pg { position: absolute; left: 0; bottom: 0; height: 3px; width: 100%; }
  .cd .pg i { display: block; height: 100%; width: var(--w, 50%); background: var(--ac, #cfb2f5); }
  .cd .cn { position: absolute; right: 9px; top: 3px; font-size: 9px; line-height: 1; opacity: .6; }
  .cd .tm { margin-top: 9px; }
  .cd .tx { padding-bottom: 3px; }
  .cd.back .tm { display: none; }

  .d1 { padding: 10px 16px 12px 10px; border-radius: 18px; color: #fff; }
  .d1 .bgl { background: rgba(255,255,255,.14); backdrop-filter: blur(14px); border: 1px solid rgba(255,255,255,.28); box-shadow: 0 8px 26px rgba(0,0,0,.28); }
  .d1 .av { width: 42px; height: 42px; background: linear-gradient(135deg,#b794ff,#6ea8ff); font-size: 19px; }
  .d1 .pg { --ac: rgba(255,255,255,.8); height: 2px; }
  .d2 { padding: 9px 16px 11px 9px; border-radius: 12px; color: #bff4ff; }
  .d2 .bgl { background: #0b0a12; border: 1.5px solid #54e1ff; box-shadow: 0 0 14px rgba(84,225,255,.55), inset 0 0 12px rgba(84,225,255,.18); }
  .d2 .av { width: 38px; height: 38px; background: transparent; border: 1.5px solid #ff4fd8; color: #ff9aea; box-shadow: 0 0 10px #ff4fd8; font-size: 17px; }
  .d2 .tm { color: #ff9aea; text-shadow: 0 0 8px #ff4fd8; } .d2 .nk { text-shadow: 0 0 8px #54e1ff; }
  .d2 .pg { --ac: #54e1ff; box-shadow: 0 0 8px #54e1ff; }
  .d3 { padding: 9px 14px 11px 10px; border-radius: 10px; color: #f1ecf7; }
  .d3 .bgl { background: #17161b; }
  .d3 .av { width: 32px; height: 32px; background: #3a3548; font-size: 15px; }
  .d3 .tt { opacity: .5; } .d3 .pg { --ac: #cfb2f5; height: 2px; }
  .d4 { padding: 10px 16px 12px 10px; border-radius: 14px; color: #1b1822; }
  .d4 .bgl { background: #fff; box-shadow: 0 6px 20px rgba(0,0,0,.25); }
  .d4 .av { width: 40px; height: 40px; background: #1b1822; font-size: 18px; } .d4 .tt { color: #8a8398; opacity: 1; }
  .d4 .pg { --ac: #7b4cff; height: 4px; }
  .d5 { padding: 10px 16px 12px 10px; border-radius: 16px; color: #fff; }
  .d5 .bgl { background: linear-gradient(135deg,#7b4cff,#ff4c8b); box-shadow: 0 8px 22px rgba(123,76,255,.4); }
  .d5 .av { width: 42px; height: 42px; background: rgba(255,255,255,.25); font-size: 19px; }
  .d5 .pg { --ac: rgba(255,255,255,.85); height: 4px; }
  .d6 { padding: 8px 18px 8px 8px; border-radius: 999px; color: #f1ecf7; }
  .d6 .bgl { background: #1a1820; border: 1px solid #2f2b3a; }
  .d6 .rg { flex: none; width: 46px; height: 46px; border-radius: 50%; display: flex; align-items: center; justify-content: center;
            background: conic-gradient(#cfb2f5 calc(var(--p, 50) * 1%), #34303f 0); position: relative; }
  .d6 .av { width: 38px; height: 38px; background: #26232e; font-size: 17px; } .d6 .pgw { display: none; }
  .d7 { padding: 9px 14px; border-radius: 2px; color: #5bff8a; font-family: Consolas, "Courier New", monospace; }
  .d7 .bgl { background: #050805; border: 1px solid #1d5a30; }
  .d7 .av { display: none; } .d7 .tt { opacity: .7; text-transform: none; letter-spacing: 0; font-size: 11px; }
  .d7 .nk { font-size: 15px; } .d7 .nk::before { content: "> ban "; opacity: .6; } .d7 .tm { font-size: 17px; }
  .d7 .pg { --ac: #5bff8a; height: 2px; }
  .d8 { padding: 10px 16px 10px 20px; border-radius: 8px; color: #f1ecf7; }
  .d8 .bgl { background: #1e1b26; border-left: 8px solid #ff7a59; }
  .d8 .av { width: 34px; height: 34px; background: #ff7a59; font-size: 16px; } .d8 .pg { --ac: #ff7a59; height: 2px; }
  .d9 { padding: 9px 14px; border-radius: 12px; color: #111; }
  .d9 .bgl { background: #ffd84d; border: 3px solid #111; box-shadow: 5px 5px 0 #111; }
  .d9 .av { width: 36px; height: 36px; background: #ff5d8f; border: 3px solid #111; font-size: 16px; }
  .d9 .tt { opacity: 1; font-weight: 800; } .d9 .nk { font-weight: 800; } .d9 .tm { font-weight: 800; } .d9 .pg { --ac: #111; height: 5px; }
  .d10 { padding: 4px 6px 8px 4px; gap: 8px; color: #fff; text-shadow: 0 1px 6px rgba(0,0,0,.9); }
  .d10 .bgl { background: transparent; }
  .d10 .av { width: 24px; height: 24px; background: #7b4cff; font-size: 12px; }
  .d10 .cn { display: none; } .d10 .tt { display: none; } .d10 .nk { font-size: 15px; } .d10 .tm { font-size: 15px; opacity: .9; }
  .d10 .pg { height: 2px; background: rgba(255,255,255,.25); --ac: #fff; }

  /* эффекты смены; длительность берётся из --dur */
  .e-slideleft  .out { animation: slOut var(--dur,.6s) ease forwards; } .e-slideleft  .in { animation: slIn var(--dur,.6s) ease; }
  .e-slideright .out { animation: srOut var(--dur,.6s) ease forwards; } .e-slideright .in { animation: srIn var(--dur,.6s) ease; }
  .e-slideup    .out { animation: suOut var(--dur,.6s) ease forwards; } .e-slideup    .in { animation: suIn var(--dur,.6s) ease; }
  .e-slidedown  .out { animation: sdOut var(--dur,.6s) ease forwards; } .e-slidedown  .in { animation: sdIn var(--dur,.6s) ease; }
  .e-fade       .out { animation: fOut var(--dur,.6s) ease forwards; }  .e-fade       .in { animation: fIn var(--dur,.6s) ease; }
  .e-zoom       .out { animation: zOut var(--dur,.6s) ease forwards; }  .e-zoom       .in { animation: zIn var(--dur,.6s) ease; }
  .e-cube       .out { animation: cOut var(--dur,.6s) ease forwards; transform-origin: 100% 50%; } .e-cube .in { animation: cIn var(--dur,.6s) ease; transform-origin: 0 50%; }
  .e-flip       .out { animation: flOut var(--dur,.6s) ease forwards; } .e-flip .in { animation: flIn var(--dur,.6s) ease; }
  .e-flipx      .out { animation: fxOut var(--dur,.6s) ease forwards; } .e-flipx .in { animation: fxIn var(--dur,.6s) ease; }
  .e-blur       .out { animation: bOut var(--dur,.6s) ease forwards; }  .e-blur .in { animation: bIn var(--dur,.6s) ease; }
  .e-drop       .out { animation: dpOut var(--dur,.6s) ease-in forwards; } .e-drop .in { animation: dpIn var(--dur,.6s) cubic-bezier(.3,1.5,.5,1); }
  @keyframes slOut { to { transform: translateX(-110%); } } @keyframes slIn { from { transform: translateX(110%); } }
  @keyframes srOut { to { transform: translateX(110%); } }  @keyframes srIn { from { transform: translateX(-110%); } }
  @keyframes suOut { to { transform: translateY(-130%); } } @keyframes suIn { from { transform: translateY(130%); } }
  @keyframes sdOut { to { transform: translateY(130%); } }  @keyframes sdIn { from { transform: translateY(-130%); } }
  @keyframes fOut { to { opacity: 0; } } @keyframes fIn { from { opacity: 0; } }
  @keyframes zOut { to { opacity: 0; transform: scale(.6); } } @keyframes zIn { from { opacity: 0; transform: scale(1.5); } }
  @keyframes cOut { to { transform: translateX(-100%) rotateY(-90deg); } } @keyframes cIn { from { transform: translateX(100%) rotateY(90deg); } }
  @keyframes flOut { to { transform: rotateY(90deg); opacity: 0; } } @keyframes flIn { from { transform: rotateY(-90deg); opacity: 0; } }
  @keyframes fxOut { to { transform: rotateX(90deg); opacity: 0; } } @keyframes fxIn { from { transform: rotateX(-90deg); opacity: 0; } }
  @keyframes bOut { to { opacity: 0; filter: blur(12px); } } @keyframes bIn { from { opacity: 0; filter: blur(12px); } }
  @keyframes dpOut { to { opacity: 0; transform: translateY(40px) scale(.9); } } @keyframes dpIn { from { opacity: 0; transform: translateY(-60px); } }
</style>
</head>
<body class="e-slideleft m-rotate">
<div id="wrap"><div id="stage"></div></div>
<script>
var wrap = document.getElementById("wrap");
var stage = document.getElementById("stage");
var cards = {}, order = [], style = null, builtDesign = 0;
var shownId = null, lastSwitch = 0, RETURN_MS = 8000, PAD = 14, shown = [], page = 0, builtMode = "";

function pad(n) { return n < 10 ? "0" + n : "" + n; }
function fmt(ms) {
  var s = Math.max(0, Math.ceil(ms / 1000));
  var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  return (h > 0 ? h + ":" + pad(m) : pad(m)) + ":" + pad(s % 60);
}
function durMs() { return Math.max(100, (style.dur || 0.6) * 1000); }

function applyStyle(st) {
  style = st;
  document.body.className = "e-" + (st.effect || "slideleft") + " m-" + (st.mode === "row" ? "row" : st.mode === "col" ? "col" : "rotate");
  wrap.style.zoom = (st.scale || 100) / 100;
  wrap.style.fontFamily = '"' + st.font + '", "Segoe UI", Arial, sans-serif';
  var r = document.documentElement.style;
  r.setProperty("--all", (st.all == null ? 100 : st.all) / 100);
  r.setProperty("--bga", (st.bg == null ? 100 : st.bg) / 100);
  r.setProperty("--dur", (st.dur || 0.6) + "s");
}

function makeCard(c) {
  var design = style.design || 3;
  var el = document.createElement("div");
  el.className = "cd d" + design;
  var av = '<div class="av"></div>';
  if (design === 6) { av = '<div class="rg">' + av + '</div>'; }
  el.innerHTML = '<div class="bgl"></div>' + av + '<div class="tx"><div class="tt"></div><div class="nk"></div></div>' +
    '<div class="tm"></div><div class="pgw"><div class="pg"><i></i></div></div><div class="cn"></div>';
  el.querySelector(".nk").textContent = c.nick;
  var ava = el.querySelector(".av");
  ava.textContent = (c.nick || "?").charAt(0).toUpperCase();
  if (c.avatar) {
    var img = new Image();
    img.onload = function () { ava.textContent = ""; ava.appendChild(img); };
    img.src = c.avatar;
  }
  return { el: el, title: el.querySelector(".tt"), time: el.querySelector(".tm"), bar: el.querySelector(".pg i"),
           ring: el.querySelector(".rg"), count: el.querySelector(".cn"), data: c, gone: false, timer: 0 };
}

function clearAll() {
  Object.keys(cards).forEach(function (id) { if (cards[id].el.parentNode) { cards[id].el.parentNode.removeChild(cards[id].el); } });
  cards = {}; order = []; shownId = null; shown = []; page = 0;
}

function measure() {
  if (style.mode !== "rotate") { stage.style.width = ""; stage.style.height = ""; return; }
  var w = 0, h = 0;
  order.forEach(function (id) {
    var el = cards[id].el, was = el.style.display;
    el.style.display = "flex";
    w = Math.max(w, el.offsetWidth); h = Math.max(h, el.offsetHeight);
    el.style.display = was;
  });
  stage.style.width = (w + 2 * PAD) + "px";
  stage.style.height = (h + 2 * PAD) + "px";
}

function sync(state) {
  var design = state.style.design || 3;
  var gm = state.style.mode === "row" || state.style.mode === "col" ? state.style.mode : "rotate";
  if ((builtDesign && design !== builtDesign) || (builtMode && builtMode !== gm)) { clearAll(); }
  builtDesign = design; builtMode = gm;
  applyStyle(state.style);
  var seen = {}, changed = false;
  state.cards.forEach(function (c) {
    seen[c.id] = true;
    if (!cards[c.id]) {
      cards[c.id] = makeCard(c); order.push(c.id); stage.appendChild(cards[c.id].el); changed = true;
      if (style.mode !== "rotate") { cards[c.id].el.style.display = "none"; }
    }
    cards[c.id].data = c;
  });
  Object.keys(cards).forEach(function (id) { if (!seen[id] && !cards[id].gone) { remove(id); } });
  if (changed) { measure(); }
}

function showCard(card) {
  clearTimeout(card.timer);
  card.el.style.display = "flex";
  card.el.classList.remove("out");
  void card.el.offsetWidth;
  card.el.classList.add("in");
  card.timer = setTimeout(function () { card.el.classList.remove("in"); }, durMs() + 60);
}
function hideCard(card, done) {
  clearTimeout(card.timer);
  card.el.classList.remove("in");
  void card.el.offsetWidth;
  card.el.classList.add("out");
  card.timer = setTimeout(function () {
    card.el.classList.remove("out"); card.el.style.display = "none"; if (done) { done(); }
  }, durMs() + 60);
}

function remove(id) {
  var card = cards[id];
  if (!card) { return; }
  card.gone = true;
  var finish = function () {
    if (card.el.parentNode) { card.el.parentNode.removeChild(card.el); }
    delete cards[id]; order = order.filter(function (x) { return x !== id; }); measure();
  };
  if (style.mode !== "rotate") {
    var at = shown.indexOf(id);
    if (at >= 0) { shown.splice(at, 1); hideCard(card, finish); } else { finish(); }
  } else if (shownId === id) {
    shownId = null; lastSwitch = Date.now();
    hideCard(card, finish);
  } else { finish(); }
}

function paginate(now) {
  var ids = order.filter(function (id) { return !cards[id].gone; });
  ids.forEach(function (id) { cards[id].count.textContent = ""; });
  if (!ids.length) { return; }
  var n = Math.max(1, Math.round(style.visible || 3));
  var pages = Math.ceil(ids.length / n);
  var every = Math.max(0.5, style.interval || 3) * 1000;
  if (page >= pages) { page = 0; }
  if (pages > 1 && now - lastSwitch >= every && !paginate.busy) { page = (page + 1) % pages; lastSwitch = now; }
  var want = ids.slice(page * n, page * n + n);
  var same = want.length === shown.length && want.every(function (id) { return shown.indexOf(id) >= 0; });
  if (same || paginate.busy) { return; }
  var gone = shown.filter(function (id) { return want.indexOf(id) < 0 && cards[id]; });
  var fresh = want.filter(function (id) { return shown.indexOf(id) < 0; });
  gone.forEach(function (id) { hideCard(cards[id]); });
  shown = want.slice();
  var go = function () {
    paginate.busy = false;
    fresh.forEach(function (id) { if (cards[id] && !cards[id].gone) { showCard(cards[id]); } });
  };
  if (gone.length) { paginate.busy = true; setTimeout(go, durMs() + 80); } else { go(); }
}

function rotate(now) {
  if (style.mode !== "rotate") { paginate(now); return; }
  var ids = order.filter(function (id) { return !cards[id].gone; });
  ids.forEach(function (id, i) { cards[id].count.textContent = ids.length > 1 ? (i + 1) + "/" + ids.length : ""; });
  if (!ids.length) { return; }
  var every = Math.max(1, style.interval || 3) * 1000;
  if (shownId === null) {
    if (now - lastSwitch < durMs() * 0.6) { return; }
    shownId = ids[0]; lastSwitch = now; showCard(cards[shownId]);
  } else if (ids.length > 1 && now - lastSwitch >= every) {
    var next = ids[(ids.indexOf(shownId) + 1) % ids.length];
    hideCard(cards[shownId]); shownId = next; lastSwitch = now; showCard(cards[next]);
  }
}

function tick() {
  var now = Date.now();
  if (!style) { return; }
  Object.keys(cards).forEach(function (id) {
    var card = cards[id], c = card.data;
    if (card.gone) { return; }
    var back = c.ret > 0 || now >= c.end;
    var since = c.ret > 0 ? c.ret : c.end;
    if (back) {
      card.el.classList.add("back");
      card.title.textContent = "Вернулся в чат";
      card.bar.style.setProperty("--w", "0%");
      if (card.ring) { card.ring.style.setProperty("--p", 0); }
      if (now - since > RETURN_MS) { remove(id); }
    } else {
      var left = c.end - now, pct = 100 * left / Math.max(1, c.end - c.start);
      card.el.classList.remove("back");
      card.title.textContent = "Отстранён от чата";
      card.time.textContent = fmt(left);
      card.bar.style.setProperty("--w", pct + "%");
      if (card.ring) { card.ring.style.setProperty("--p", pct); }
    }
  });
  rotate(now);
}

function load() {
  var s = document.createElement("script");
  s.src = "bans_state.js?" + Date.now();
  s.onload = function () {
    var st = window.BANS_STATE;
    if (st) {
      if (typeof st.ts === "number" && Date.now() - st.ts > 8000) st = { style: st.style, cards: [] };
      sync(st); tick();
    }
    s.remove();
  };
  s.onerror = function () { s.remove(); };
  document.head.appendChild(s);
}
load();
setInterval(load, 1000);
setInterval(tick, 200);
</script>
</body>
</html>
"""


def ensure_overlay_html():
    os.makedirs(OVERLAY_DIR, exist_ok=True)
    write_atomic(os.path.join(OVERLAY_DIR, "goal.html"), OVERLAY_HTML)
    write_atomic(os.path.join(OVERLAY_DIR, "bans.html"), BANS_HTML)


_LAST_STATE = [None]
_LAST_BANS = [None]


def write_bans_state(state):
    text = "window.BANS_STATE = " + json.dumps(state, ensure_ascii=True) + ";\n"
    if _LAST_BANS[0] == text:
        return True
    os.makedirs(OVERLAY_DIR, exist_ok=True)
    if write_atomic(os.path.join(OVERLAY_DIR, "bans_state.js"), text):
        _LAST_BANS[0] = text
        return True
    return False



def write_overlay_state(snapshot):
    text = "window.GOAL_STATE = " + json.dumps(snapshot, ensure_ascii=True) + ";\n"
    if _LAST_STATE[0] == text:
        return True
    os.makedirs(OVERLAY_DIR, exist_ok=True)
    if write_atomic(os.path.join(OVERLAY_DIR, "state.js"), text):
        _LAST_STATE[0] = text
        return True
    return False


# ======================= ПЛОЩАДКИ =======================

LAST_HTTP_ERROR = [""]
LAST_HTTP_BODY = [None]


def http_request(url, method="GET", headers=None, form=None, timeout=15, raw=None):
    """Возвращает (код ответа, разобранный JSON или None). Сеть не роняет программу."""
    body = urllib.parse.urlencode(form).encode("utf-8") if form is not None else raw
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
        try:
            LAST_HTTP_BODY[0] = json.loads(detail) if detail.strip().startswith("{") else None
        except ValueError:
            LAST_HTTP_BODY[0] = None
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
            if item["id"] in seen:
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
        current = [d["id"] for d in body if "id" in d]
        older = [i for i in dx["seen"] if i not in set(current)][-300:]
        dx["seen"] = older + current
        if events:
            self.store.save()
        return events, "подключено"


CALLBACK_PAGE = """<!doctype html><meta charset="utf-8"><title>Donation Tools</title>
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


# ======================= ОТСТРАНЕНИЯ ЗА ДОНАТ =======================

TW_PORT = 47833
TW_REDIRECT = "http://localhost:%d/callback" % TW_PORT
TW_SCOPE = "moderator:manage:banned_users"
TW_CHAT_SCOPE = "moderator:read:chatters"
PROTECT_GROUPS = [  # ключ настройки, подпись, адрес Twitch, нужное право
    ("mods", "Модераторов", "moderation/moderators", "moderation:read"),
    ("vips", "VIP", "channels/vips", "channel:read:vips"),
    ("subs", "Подписчиков", "subscriptions", "channel:read:subscriptions"),
]
TW_WRITE_SCOPE = "user:write:chat"
TW_SCOPES = [TW_SCOPE, TW_CHAT_SCOPE, TW_WRITE_SCOPE] + [g[3] for g in PROTECT_GROUPS]
TW_TOKEN_URL = "https://id.twitch.tv/oauth2/token"
TW_DEVICE_URL = "https://id.twitch.tv/oauth2/device"
TW_APP_ID = "yyow6ffuffxlg8igducziyddi602n7"  # Client ID публичного приложения Twitch
LOGIN_RE = re.compile(r"[A-Za-z0-9_]{3,25}")
TOKEN_RE = re.compile(r"@?\w+", re.UNICODE)
RETURN_SHOW_SECONDS = 8
BAN_WORDS_DEFAULT = "бан, бань, банить, забань, забанить, забаньте, отстрани, отстранить, ban"
UNBAN_WORDS_DEFAULT = "разбан, разбань, разбанить, разбаньте, разблокируй, unban"
IMMUNITY_WORDS_DEFAULT = "иммунитет, имунитет, защита, immunity"
BAN_DESIGNS = ["Стекло", "Неон", "Минимал тёмная", "Светлая", "Градиент", "Кольцо", "Терминал", "Билет", "Стикер",
               "Тонкая, без фона"]
BAN_EFFECTS = [("slideleft", "Слайд влево"), ("slideright", "Слайд вправо"), ("slideup", "Слайд вверх"),
               ("slidedown", "Слайд вниз"), ("fade", "Плавное растворение"), ("zoom", "Приближение"), ("cube", "Куб"),
               ("flip", "Переворот по горизонтали"), ("flipx", "Переворот по вертикали"),
               ("blur", "Растворение с размытием"), ("drop", "Падение с отскоком")]

BANS_DEFAULTS = {
    "enabled": False,
    "dry_run": True,
    "rub_per_minute": 100,
    "max_minutes": 60,
    "unban_factor": 2,
    "ban_words": BAN_WORDS_DEFAULT,
    "unban_words": UNBAN_WORDS_DEFAULT,
    "immunity_words": IMMUNITY_WORDS_DEFAULT,
    "immunity_enabled": True,
    "immunity_rub": 500,
    "immunity_minutes": 60,
    "immunity_max": 240,
    "immunity": [],
    "protected": "",
    "smart_forms": True,
    "protect_mods": True,
    "protect_vips": False,
    "protect_subs": False,
    "scale": 100,
    "mode": "rotate",
    "visible": 3,
    "design": 3,
    "effect": "slideleft",
    "interval": 3,
    "effect_sec": 0.6,
    "alpha_all": 100,
    "alpha_bg": 100,
    "client_id": "",
    "token": "",
    "refresh_token": "",
    "scopes": "",
    "user_id": "",
    "login": "",
    "expires_at": 0,
    "active": [],
    "recent": [],
}


def split_words(text):
    return [w.strip().lower() for w in re.split(r"[,;\n]", text or "") if w.strip()]


# Формы слов, которые понимаем сами: бан, бань, забань, забанить, забаньте, ban; разбан, разбань, разбанить, unban.
BAN_FORMS = re.compile(r"(?:за|по)?бан(?:ь|ить|ьте|ьте-ка|ь-ка)?|ban|отстран(?:и|ить|ите)")
UNBAN_FORMS = re.compile(r"раз(?:бан(?:ь|ить|ьте|ь-ка)?|блокируй|блокировать)|unban")
CYR_RE = re.compile(r"[А-Яа-яЁё\-]+")


def parse_command(message, ban_words, unban_words, smart=True, immunity_words=()):
    """Ищет в сообщении команду и ник. Возвращает None (команды нет), {"cmd","nick"} или {"error"}."""
    tokens = [m.group(0) for m in TOKEN_RE.finditer(message or "")]
    for index, token in enumerate(tokens):
        word = token.lstrip("@").lower().replace("ё", "е")
        if token.startswith("@"):
            continue
        if word in unban_words or (smart and UNBAN_FORMS.fullmatch(word)):
            cmd = "unban"
        elif word in immunity_words:
            cmd = "immunity"
        elif word in ban_words or (smart and BAN_FORMS.fullmatch(word)):
            cmd = "ban"
        else:
            continue
        rest = tokens[index + 1:]
        mentions = {t[1:].lower() for t in tokens if t.startswith("@") and LOGIN_RE.fullmatch(t[1:])}
        direct = None
        for follow in rest[:3]:  # «забаньте уже vasya»: пропускаем русские слова-связки
            first = follow.lstrip("@")
            if LOGIN_RE.fullmatch(first):
                direct = first
                break
            if not CYR_RE.fullmatch(first):
                break
        candidates = set(mentions)
        if direct:
            candidates.add(direct.lower())
        if len(candidates) > 1:
            return {"error": "в сообщении несколько ников"}
        if not candidates:
            return {"error": "после команды нет ника"}
        nick = direct or next(iter(mentions))
        return {"cmd": cmd, "nick": nick}
    return None


class TwitchAuth:
    """Вход в Twitch одной кнопкой: токен приходит в адресе (implicit), секрет не нужен."""

    def __init__(self, manager):
        self.manager = manager
        self.state = ""

    def authorize_url(self):
        self.state = secrets.token_urlsafe(16)
        return "https://id.twitch.tv/oauth2/authorize?" + urllib.parse.urlencode({
            "client_id": self.manager.client_id(),
            "redirect_uri": TW_REDIRECT,
            "response_type": "token",
            "scope": " ".join(TW_SCOPES),
            "state": self.state,
            "force_verify": "true",
        })

    def login_with_result(self, result):
        token = result.get("access_token")
        if not token:
            return False
        return self.manager.accept_token(token)


class BansManager:
    """Разбор донатов-команд, учёт активных отстранений и вызовы Twitch API."""

    def __init__(self, store, http=http_request, now=time.time, sleep=time.sleep):
        self.store = store
        self.http = http
        self.now = now
        self.sleep = sleep
        self.lock = threading.RLock()
        self.exec_lock = threading.Lock()
        self.refresh_lock = threading.Lock()
        self.chat_cache = (0, [], "")
        self.auth = TwitchAuth(self)

    @property
    def d(self):
        return self.store.data["bans"]

    def client_id(self):
        return self.d["client_id"].strip() or TW_APP_ID

    def logged_in(self):
        d = self.d
        return bool(d["token"]) and (d["expires_at"] > self.now() + 30 or bool(d["refresh_token"]))

    def ready(self):
        """Обновляет токен, если он на исходе, и говорит, можно ли звать Twitch."""
        self.ensure_token()
        return self.logged_in() and self.d["expires_at"] > self.now() + 5

    def needs_refresh(self):
        d = self.d
        return bool(d["refresh_token"]) and d["expires_at"] < self.now() + 900

    def ensure_token(self):
        """Продлевает токен по refresh token. Возвращает True, если токен свежий."""
        with self.refresh_lock:
            d = self.d
            if not d["refresh_token"]:
                return bool(d["token"]) and d["expires_at"] > self.now() + 5
            if d["expires_at"] > self.now() + 300:
                return True
            try:
                status, body = self.http(TW_TOKEN_URL, "POST", form={
                    "grant_type": "refresh_token", "refresh_token": d["refresh_token"],
                    "client_id": self.client_id()})
            except ConnectionError:
                return False
            if status == 200 and isinstance(body, dict) and body.get("access_token"):
                d.update({"token": body["access_token"],
                          "refresh_token": body.get("refresh_token") or d["refresh_token"],
                          "expires_at": self.now() + int(body.get("expires_in") or 3600)})
                self.store.save()
                return True
            if status in (400, 401):
                d.update({"token": "", "refresh_token": "", "expires_at": 0})
                self.store.save()
            return False

    def logout(self):
        self.d.update({"token": "", "refresh_token": "", "scopes": "", "user_id": "", "login": "", "expires_at": 0})
        self.chat_cache = (0, [], "")
        self.__dict__["group_cache"] = {}
        self.store.save()

    def device_login(self, on_code):
        """Вход без возврата на localhost: Twitch показывает страницу с кодом, программа ждёт согласия.
        Даёт refresh token. None - Twitch не принял такой вход (тогда пробуем обычный)."""
        status, body = self.http(TW_DEVICE_URL, "POST", form={"client_id": self.client_id(),
                                                              "scopes": " ".join(TW_SCOPES)})
        if status != 200 or not isinstance(body, dict) or not body.get("device_code"):
            return None
        on_code(body.get("user_code", ""), body.get("verification_uri", ""))
        interval = max(1, int(body.get("interval") or 5))
        deadline = self.now() + int(body.get("expires_in") or 300)
        while self.now() < deadline:
            self.sleep(interval)
            status, tok = self.http(TW_TOKEN_URL, "POST", form={
                "client_id": self.client_id(), "scopes": " ".join(TW_SCOPES),
                "device_code": body["device_code"],
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
            if status == 200 and isinstance(tok, dict) and tok.get("access_token"):
                return self.accept_token(tok["access_token"], tok.get("refresh_token", ""))
            message = str((tok or LAST_HTTP_BODY[0] or {}).get("message", "")).lower() if status != 200 else ""
            if "pending" in message:
                continue
            if "slow" in message:
                interval += 5
                continue
            return False
        return False

    def status_text(self):
        d = self.d
        if not self.client_id():
            return "нужен Client ID приложения Twitch"
        if not d["token"]:
            return "не подключено - нажмите «Войти через Twitch»"
        if not self.logged_in():
            return "нужно войти заново (токен истёк)"
        if d["refresh_token"]:
            return "подключено как %s (токен продлевается сам)" % d["login"]
        until = time.strftime("%H:%M", time.localtime(d["expires_at"]))
        return "подключено как %s (токен до %s, войдите ещё раз)" % (d["login"], until)

    def accept_token(self, token, refresh=""):
        status, body = self.http("https://id.twitch.tv/oauth2/validate", headers={"Authorization": "OAuth " + token})
        if status != 200 or not isinstance(body, dict) or not body.get("user_id"):
            return False
        scopes = body.get("scopes") or []
        if TW_SCOPE not in scopes:
            return False
        self.d.update({"token": token, "user_id": body["user_id"], "login": body.get("login", ""),
                       "scopes": " ".join(scopes), "refresh_token": refresh or "",
                       "expires_at": self.now() + int(body.get("expires_in") or 0)})
        if not self.d["client_id"].strip() and body.get("client_id"):
            self.d["client_id"] = body["client_id"]
        self.store.save()
        return True

    # ----- решение по донату -----

    def demo_card(self, nick, seconds=30):
        """Тестовая карточка для OBS: не трогает Twitch и правила, живёт несколько секунд."""
        start = self.now()
        with self.lock:
            self.d["active"].append({
                "id": "t%d_%s" % (int(start * 1000), nick.lower()), "nick": nick.lower(), "name": nick, "user_id": "",
                "avatar": "", "start": start, "end": start + seconds, "minutes": max(1, seconds // 60),
                "paid": 0, "donor": "тест", "ret": 0})
            self.store.save()

    def find_immunity(self, nick):
        nick = nick.lower()
        for entry in self.d["immunity"]:
            if entry["nick"] == nick and entry["end"] > self.now():
                return entry
        return None

    def remove_immunity(self, entry_id):
        with self.lock:
            self.d["immunity"] = [e for e in self.d["immunity"] if e["id"] != entry_id]
            self.store.save()

    def find_active(self, nick):
        nick = nick.lower()
        for entry in self.d["active"]:
            if entry["nick"] == nick and entry["end"] > self.now():
                return entry
        return None

    def group_members(self, key, force=False):
        """Ники модераторов / VIP / подписчиков (кэш 5 минут). None - узнать не удалось."""
        cache = self.__dict__.setdefault("group_cache", {})
        stamp, names = cache.get(key, (0, None))
        if names is not None and not force and self.now() - stamp < 300:
            return names
        group = next(g for g in PROTECT_GROUPS if g[0] == key)
        d = self.d
        if not self.ready() or group[3] not in d["scopes"].split():
            return None
        names, cursor = set(), ""
        for _ in range(20):
            query = {"broadcaster_id": d["user_id"], "first": 100}
            if cursor:
                query["after"] = cursor
            try:
                status, body = self.http("https://api.twitch.tv/helix/%s?%s" % (group[2], urllib.parse.urlencode(query)),
                                         headers=self.headers())
            except ConnectionError:
                return None
            if status != 200 or not isinstance(body, dict):
                return None
            names |= {(u.get("user_login") or "").lower() for u in body.get("data", [])}
            cursor = (body.get("pagination") or {}).get("cursor", "")
            if not cursor:
                break
        names.discard("")
        cache[key] = (self.now(), names)
        return names

    def group_block(self, nick, fetch=True):
        """Причина, по которой ник трогать нельзя из-за включённых групп, иначе None."""
        d = self.d
        for key, title, _url, _scope in PROTECT_GROUPS:
            if not d.get("protect_" + key):
                continue
            cache = self.__dict__.setdefault("group_cache", {})
            names = self.group_members(key) if fetch else (cache.get(key) or (0, None))[1]
            if names is None:
                if d["dry_run"] or not fetch:
                    continue
                return "не удалось проверить, входит ли %s в группу «%s» (нажмите «Войти через Twitch» ещё раз)" % (
                    nick, title.lower())
            if nick.lower() in names:
                return "%s в списке защищённых (%s)" % (nick, title if title == "VIP" else title.lower())
        return None

    def decide(self, event, fetch=True, force=False):
        """None - обычный донат. Иначе словарь с action: ban / unban / skip."""
        d = self.d
        if not d["enabled"] and not force:
            return None
        parsed = parse_command(event.get("message", ""), split_words(d["ban_words"]), split_words(d["unban_words"]),
                               d.get("smart_forms", True), split_words(d["immunity_words"]))
        if parsed is None:
            return None
        amount = float(event.get("amount") or 0)
        donor = event.get("name", "")
        if "error" in parsed:
            return {"action": "skip", "reason": parsed["error"], "amount": amount, "donor": donor}
        nick, cmd = parsed["nick"], parsed["cmd"]
        base = {"nick": nick, "amount": amount, "donor": donor}
        if cmd == "immunity":
            if not d["immunity_enabled"]:
                return None
            cost = max(1.0, float(d["immunity_rub"]))
            periods = int(amount // cost)
            if periods < 1:
                return dict(base, action="skip", reason="мало: на иммунитет нужно минимум %s" % fmt(cost))
            minutes = min(periods * int(d["immunity_minutes"]), int(d["immunity_max"]))
            return dict(base, action="immunity", minutes=max(1, minutes))
        if cmd == "ban":
            protected = set(split_words(d["protected"])) | {d["login"].lower()}
            protected.discard("")
            if nick.lower() in protected:
                return dict(base, action="skip", reason="%s защищён от отстранения" % nick)
            active = self.find_active(nick)
            shield = self.find_immunity(nick)
            if shield:
                return dict(base, action="skip", reason="у %s иммунитет до %s" % (
                    nick, time.strftime("%H:%M", time.localtime(shield["end"]))))
            if active:
                rate = max(1, float(d["rub_per_minute"]))
                add = int(amount // rate)
                if add < 1:
                    return dict(base, action="skip", reason="мало: на отстранение нужно минимум %s" % fmt(rate))
                left = max(0, int((active["end"] - self.now()) // 60))
                room = int(d["max_minutes"]) - left
                if room < 1:
                    return dict(base, action="skip", reason="у %s уже максимальный срок" % nick)
                return dict(base, action="extend", entry_id=active["id"], minutes=min(add, room), capped=add > room)
            blocked = self.group_block(nick, fetch)
            if blocked:
                return dict(base, action="skip", reason=blocked)
            rate = max(1, float(d["rub_per_minute"]))
            minutes = int(amount // rate)
            if minutes < 1:
                return dict(base, action="skip", reason="мало: на отстранение нужно минимум %s" % fmt(rate))
            capped = minutes > int(d["max_minutes"])
            return dict(base, action="ban", minutes=min(minutes, int(d["max_minutes"])), capped=capped)
        entry = self.find_active(nick)
        if not entry:
            return dict(base, action="skip", reason="%s сейчас не отстранён" % nick)
        need = round(float(d["unban_factor"]) * float(entry["paid"]), 2)
        if amount + 1e-9 < need:
            return dict(base, action="skip", reason="для разбана %s нужно минимум %s" % (nick, fmt(need)))
        return dict(base, action="unban", entry_id=entry["id"])

    # ----- выполнение -----

    def headers(self):
        self.ensure_token()
        return {"Authorization": "Bearer " + self.d["token"], "Client-Id": self.client_id()}

    def chatters_info(self, force=False):
        """Кто сейчас в чате: (список ников, пояснение, если списка нет). Кэш на 20 секунд."""
        stamp, cached, note = self.chat_cache
        if not force and self.now() - stamp < 20 and (cached or note):
            return cached, note
        d = self.d
        if not self.ready():
            return [], "Подключите Twitch, чтобы видеть зрителей в чате."
        if TW_CHAT_SCOPE not in d["scopes"].split():
            result = ([], "Нажмите «Войти через Twitch» ещё раз: нужен доступ к списку зрителей.")
            self.chat_cache = (self.now(), result[0], result[1])
            return result
        names, cursor = [], ""
        for _ in range(10):
            query = {"broadcaster_id": d["user_id"], "moderator_id": d["user_id"], "first": 1000}
            if cursor:
                query["after"] = cursor
            try:
                status, body = self.http("https://api.twitch.tv/helix/chat/chatters?" + urllib.parse.urlencode(query),
                                         headers=self.headers())
            except ConnectionError:
                return [], "Нет связи с Twitch."
            if status != 200 or not isinstance(body, dict):
                return [], "Twitch не дал список зрителей (%s)." % (LAST_HTTP_ERROR[0] or status)
            names += [c.get("user_login", "").lower() for c in body.get("data", []) if c.get("user_login")]
            cursor = (body.get("pagination") or {}).get("cursor", "")
            if not cursor:
                break
        names = sorted(set(names))
        note = "" if names else "В чате пока никого нет."
        self.chat_cache = (self.now(), names, note)
        return names, note

    def suggestions(self, chatters, typed=""):
        """Кого можно предложить: не защищённых, не отстранённых сейчас и не самого стримера."""
        d = self.d
        typed = typed.strip().lstrip("@").lower()
        skip = set(split_words(d["protected"])) | {d["login"].lower()}
        skip |= {e["nick"] for e in d["active"] if e["end"] > self.now()}
        skip.discard(typed)
        names = [n for n in chatters if n not in skip and typed in n]
        names.sort(key=lambda n: (not n.startswith(typed), n))
        return names

    def get_user(self, login):
        status, body = self.http("https://api.twitch.tv/helix/users?" + urllib.parse.urlencode({"login": login}),
                                 headers=self.headers())
        if status == 200 and isinstance(body, dict) and body.get("data"):
            return body["data"][0]
        return None if status == 200 else False

    def twitch_ban(self, user_id, minutes, reason):
        query = urllib.parse.urlencode({"broadcaster_id": self.d["user_id"], "moderator_id": self.d["user_id"]})
        payload = json.dumps({"data": {"user_id": user_id, "duration": int(minutes * 60), "reason": reason[:500]}})
        headers = dict(self.headers(), **{"Content-Type": "application/json"})
        return self.http("https://api.twitch.tv/helix/moderation/bans?" + query, "POST", headers=headers,
                         raw=payload.encode("utf-8"))

    def twitch_unban(self, user_id):
        query = urllib.parse.urlencode({"broadcaster_id": self.d["user_id"], "moderator_id": self.d["user_id"],
                                        "user_id": user_id})
        return self.http("https://api.twitch.tv/helix/moderation/bans?" + query, "DELETE", headers=self.headers())

    def execute(self, action):
        """Выполняет решение. Возвращает строку для журнала. Вызывается не из окна (сеть)."""
        d = self.d
        dry = d["dry_run"]
        nick = action["nick"]
        if action["action"] == "skip":
            return "Отстранения: донат %s от %s не сработал - %s." % (fmt(action["amount"]), action["donor"],
                                                                      action["reason"])
        if action["action"] == "immunity":
            with self.lock:
                entry = self.find_immunity(nick)
                now = self.now()
                if entry:
                    entry["end"] += action["minutes"] * 60
                    entry["paid"] = round(entry["paid"] + action["amount"], 2)
                else:
                    self.d["immunity"].append({"id": "i" + secrets.token_hex(4), "nick": nick.lower(), "name": nick,
                                               "end": now + action["minutes"] * 60, "paid": action["amount"],
                                               "donor": action["donor"]})
                    entry = self.d["immunity"][-1]
                self.store.save()
            return "ИММУНИТЕТ: %s под защитой до %s (донат %s от %s)." % (
                nick, time.strftime("%H:%M", time.localtime(entry["end"])), fmt(action["amount"]), action["donor"])
        if action["action"] == "ban":
            minutes = action["minutes"]
            info = {"id": "", "login": nick.lower(), "display_name": nick, "profile_image_url": ""}
            if not dry:
                if not self.ready():
                    return "Отстранения: не подключён Twitch, %s не отстранён (донат %s)." % (nick, fmt(action["amount"]))
                try:
                    found = self.get_user(nick)
                except ConnectionError as problem:
                    return "Отстранения: нет связи с Twitch (%s), %s не отстранён." % (problem, nick)
                if not found:
                    return "Отстранения: на Twitch нет пользователя «%s», донат %s от %s без действия." % (
                        nick, fmt(action["amount"]), action["donor"])
                info = found
                try:
                    status, _ = self.twitch_ban(info["id"], minutes, "Донат от %s" % action["donor"])
                except ConnectionError as problem:
                    return "Отстранения: нет связи с Twitch (%s), %s не отстранён." % (problem, nick)
                if status != 200:
                    return "Отстранения: Twitch не принял бан %s: %s" % (nick, LAST_HTTP_ERROR[0] or status)
            start = self.now()
            with self.lock:
                d["active"].append({
                    "id": "b%d" % int(start * 1000), "nick": info["login"].lower(), "name": info["display_name"],
                    "user_id": info["id"], "avatar": info.get("profile_image_url", ""), "start": start,
                    "end": start + minutes * 60, "minutes": minutes, "paid": action["amount"],
                    "donor": action["donor"], "ret": 0})
                self.store.save()
            note = " (ограничено максимумом)" if action.get("capped") else ""
            return "ОТСТРАНЁН: %s на %d мин от %s за %s%s%s" % (
                info["display_name"], minutes, action["donor"], fmt(action["amount"]), note,
                " [тест: на Twitch не отправлено]" if dry else "")
        if action["action"] == "extend":
            with self.lock:
                entry = next((e for e in d["active"] if e["id"] == action["entry_id"]), None)
            if not entry:
                return "Отстранения: такого отстранения уже нет."
            add = action["minutes"]
            total = int(-(-(entry["end"] + add * 60 - self.now()) // 60))
            if not dry and entry["user_id"]:
                if not self.ready():
                    return "Отстранения: не подключён Twitch, срок %s не продлён." % entry["name"]
                try:
                    status, _ = self.twitch_ban(entry["user_id"], total, "Донат от %s" % action["donor"])
                except ConnectionError as problem:
                    return "Отстранения: нет связи с Twitch (%s), срок не продлён." % problem
                if status != 200:
                    return "Отстранения: Twitch не принял продление %s: %s" % (entry["name"], LAST_HTTP_ERROR[0] or status)
            with self.lock:
                entry["end"] += add * 60
                entry["minutes"] = int(entry.get("minutes", 0)) + add
                entry["paid"] = round(float(entry["paid"]) + action["amount"], 2)
                self.store.save()
            note = " (ограничено максимумом)" if action.get("capped") else ""
            return "ПРОДЛЕНО: %s ещё на %d мин, всего осталось %d мин (от %s за %s)%s%s" % (
                entry["name"], add, total, action["donor"], fmt(action["amount"]), note,
                " [тест: на Twitch не отправлено]" if dry else "")
        return self.release(action["entry_id"], "донат %s от %s" % (fmt(action["amount"]), action["donor"]))

    def release(self, entry_id, why):
        d = self.d
        with self.lock:
            entry = next((e for e in d["active"] if e["id"] == entry_id), None)
        if not entry:
            return "Отстранения: такого отстранения уже нет."
        if not d["dry_run"] and entry["user_id"]:
            if not self.ready():
                return "Отстранения: не подключён Twitch, разбан %s не выполнен." % entry["name"]
            try:
                status, _ = self.twitch_unban(entry["user_id"])
            except ConnectionError as problem:
                return "Отстранения: нет связи с Twitch (%s), разбан не выполнен." % problem
            if status not in (200, 204):
                return "Отстранения: Twitch не принял разбан %s: %s" % (entry["name"], LAST_HTTP_ERROR[0] or status)
        with self.lock:
            d["active"] = [e for e in d["active"] if e["id"] != entry_id]
            entry["ret"] = self.now()
            d["recent"].append(entry)
            self.store.save()
        return "РАЗБАН: %s вернулся в чат (%s)" % (entry["name"], why)

    def tick(self):
        """Окончание бана по времени: переносит в «вернулись», чистит старое. True, если что-то изменилось."""
        now = self.now()
        d = self.d
        changed = False
        with self.lock:
            for entry in list(d["active"]):
                if entry["end"] <= now:
                    d["active"].remove(entry)
                    entry["ret"] = entry["end"]
                    d["recent"].append(entry)
                    changed = True
            left = [e for e in d["immunity"] if e["end"] > now]
            if len(left) != len(d["immunity"]):
                d["immunity"] = left
                changed = True
            keep = [e for e in d["recent"] if now - e["ret"] < RETURN_SHOW_SECONDS + 2]
            if len(keep) != len(d["recent"]):
                d["recent"] = keep
                changed = True
            if changed:
                self.store.save()
        return changed

    def overlay_state(self, style):
        with self.lock:
            cards = [dict(id=e["id"], nick=e["name"], avatar=e["avatar"], start=int(e["start"] * 1000),
                          end=int(e["end"] * 1000), ret=int(e["ret"] * 1000)) for e in self.d["active"]]
            cards += [dict(id=e["id"], nick=e["name"], avatar=e["avatar"], start=int(e["start"] * 1000),
                           end=int(e["end"] * 1000), ret=int(e["ret"] * 1000)) for e in self.d["recent"]]
        if not self.d["enabled"]:
            cards = [c for c in cards if c["id"].startswith("t")]
        return {"style": style, "cards": cards, "ts": int(time.time() * 1000)}


# ======================= НОВЫЙ ГОД: СНЕГ, ПЕРСОНАЖИ, САЛЮТ =======================

SNOW_PORT = 47834          # по этому локальному адресу оверлей в OBS общается с программой
SNOW_ROLES = [("janitor", "Дворник"), ("sled", "Снегоход"), ("dad", "Папа"), ("mom", "Мама"),
              ("kidA", "Сын"), ("kidB", "Дочь"), ("bum", "Бомж")]
SNOW_CHAT_WORDS = {"дворник": "janitor", "снегоход": "sled", "папа": "dad", "мама": "mom",
                   "сын": "kidA", "дочь": "kidB", "бомж": "bum"}
# что писать в чат и в причину тайм-аута, когда персонаж выходит на экран
SNOW_JOBS = {"janitor": "чистить снег", "sled": "кататься на снегоходе", "dad": "гулять во двор",
             "mom": "гулять во двор", "kidA": "играть в снежки", "kidB": "играть в снежки",
             "bum": "бродить по сугробам"}
SNOW_MODES = [("chat", "По чату"), ("0.12", "Тихо"), ("0.5", "Оживление"), ("1", "Пурга")]


def overlay_asset(name):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(base, name), encoding="utf-8") as file:
        return file.read()


def ensure_snow_html(key):
    """Кладёт в overlay два слоя OBS: снег с персонажами и верхний слой с фейерверками."""
    try:
        template = overlay_asset("snow_overlay.html")
    except OSError:
        return False
    marker = '<script>\n"use strict";'
    if marker not in template:
        return False
    os.makedirs(OVERLAY_DIR, exist_ok=True)
    for name, sky in (("snow.html", False), ("salute.html", True)):
        head = "<script>window.DT=%d;window.DT_KEY=%s;%s</script>\n" % (
            SNOW_PORT, json.dumps(key), "window.SKY=true;" if sky else "")
        text = template.replace(marker, head + marker, 1)
        path = os.path.join(OVERLAY_DIR, name)
        try:
            with open(path, encoding="utf-8") as file:
                if file.read() == text:
                    continue
        except OSError:
            pass
        if not write_atomic(path, text):
            return False
    return True


class SnowHub:
    """Настройки новогоднего оверлея, команды для OBS и тайм-аут тем, кто закреплён за персонажами."""

    def __init__(self, store, bans, log=None, changed=None, now=time.time):
        self.store = store
        self.bans = bans
        self.log = log or (lambda text: None)
        self.changed = changed or (lambda: None)
        self.now = now
        self.lock = threading.RLock()
        self.cmds = []
        self.last_id = int(now() * 1000)
        self.seen = {"snow": 0, "sky": 0}
        self.chatters = []
        self.jobs = queue.Queue()
        self.present = set()            # какие персонажи сейчас на экране
        self.timed_out = {}             # роль -> (user_id, имя, логин), пока персонаж на экране
        self.beat = 0                   # когда OBS последний раз сообщал, кто на экране
        self.server = None
        if not self.d["key"]:
            self.d["key"] = secrets.token_urlsafe(16)
            store.save()

    @property
    def d(self):
        return self.store.data["snow"]

    @property
    def on(self):
        return bool(self.store.data["plugins"]["snow"])

    def channel(self):
        return self.d["channel"].strip() or self.bans.d["login"]

    def connected(self, layer="snow"):
        return self.now() - self.seen[layer] < 5

    # ----- команды и состояние для оверлея -----

    def push(self, cmd, **extra):
        with self.lock:
            self.last_id = max(self.last_id + 1, int(self.now() * 1000))
            self.cmds = [c for c in self.cmds if self.last_id - c["id"] < 15000]
            self.cmds.append(dict(extra, cmd=cmd, id=self.last_id))

    def call(self, role):
        self.push("call", role=role)

    def wants_salute(self, amount):
        """Салют на этот донат? amount - в рублях, None - валюта без курса."""
        low = float(self.d["salute_min"] or 0)
        return bool(self.d["salute"]) and (low <= 0 or (amount is not None and float(amount) >= low))

    def salute(self, total=0):
        if not self.on:
            return False
        # общая отметка времени: оба слоя запускают фейерверк одновременно
        self.push("salute", at=(int(self.now()) + 1) * 1000, total=total)
        return True

    def pin(self, role, nick):
        nick = str(nick or "").strip().lstrip("@")[:25]
        with self.store.lock:
            nicks = dict(self.d["nicks"])
            if nick:
                nicks[role] = nick
            else:
                nicks.pop(role, None)
            self.d["nicks"] = nicks
        self.store.save()
        self.changed()

    def state(self, layer="snow"):
        d = self.d
        # звук играет только один слой, иначе он двоится: снег, а без него - верхний
        sound = bool(d["sound"]) and (layer == "snow" or not self.connected("snow"))
        with self.lock:
            now = int(self.now() * 1000)
            cmds = [c for c in self.cmds if now - c["id"] < 15000]
            return {"on": self.on, "seq": self.last_id, "cmds": cmds, "channel": self.channel(),
                    "mode": d["mode"], "every": d["every"], "size": d["size"], "nicks": d["nicks"],
                    "sound": sound, "volume": d["volume"]}

    def handle_event(self, event):
        kind = event.get("type")
        if kind == "chatters":
            names = [str(n).lower() for n in event.get("names", [])][:60]
            self.chatters = [n for n in names if LOGIN_RE.fullmatch(n)]
        elif kind == "cmd":
            word, arg = event.get("word", ""), str(event.get("arg", ""))
            if word == "салют":
                self.salute()
            elif word in SNOW_CHAT_WORDS and arg:
                role = SNOW_CHAT_WORDS[word]
                self.pin(role, "" if arg == "-" else arg)
                self.log("Новый год: %s - %s (команда из чата)" % (dict(SNOW_ROLES)[role],
                                                                   "никто" if arg == "-" else arg))
        elif kind == "onscreen":
            roles = event.get("roles")
            if isinstance(roles, list):
                self.beat = self.now()
                self.jobs.put({str(r) for r in roles if str(r) in SNOW_JOBS})

    # ----- тайм-аут тем, кто закреплён за персонажами (по очереди в своём потоке) -----

    def work(self):
        while True:
            try:
                roles = self.jobs.get(timeout=3)
            except queue.Empty:
                # OBS закрыли или выключили: всех возвращаем
                if not self.present or self.now() - self.beat < 15:
                    continue
                roles = set()
            if roles is None:
                return
            try:
                self.onscreen(roles)
            except Exception as problem:  # сеть и API не должны ронять программу
                self.log("Новый год: ошибка тайм-аута %s" % problem)

    def timeout_on(self, role):
        d = self.d
        return bool(d["timeouts"].get(role, role == "janitor" and d["timeout"]))

    def onscreen(self, roles):
        came, self.present = roles - self.present, set(roles)
        # персонаж ушёл, или для него выключили тайм-аут
        for role in list(self.timed_out):
            if role not in roles or not (self.on and self.timeout_on(role)):
                self.release(role)
        for role in (r for r, _ in SNOW_ROLES if r in came):
            self.take(role)

    def take(self, role):
        nick = self.d["nicks"].get(role, "")
        if not (self.on and self.timeout_on(role) and nick):
            return
        bans, who, nick_l = self.bans, dict(SNOW_ROLES)[role], nick.lower()
        for other in self.timed_out.values():
            if other[2] == nick_l:      # тот же человек уже отстранён из-за другого персонажа
                self.timed_out[role] = other
                return
        if not LOGIN_RE.fullmatch(nick):
            return self.log("%s %s: для тайм-аута нужен логин латиницей." % (who, nick))
        if not bans.ready():
            return self.log("%s: Twitch не подключён, %s без тайм-аута." % (who, nick))
        if bans.find_active(nick):
            return self.log("%s: %s уже отстранён за донат." % (who, nick))
        user = bans.get_user(nick_l)
        if not user:
            return self.log("%s: не нашла на Twitch «%s»." % (who, nick))
        if user["id"] == bans.d["user_id"]:
            return self.log("%s: себя отстранить нельзя." % who)
        mods = bans.group_members("mods", force=True)
        if mods is None:
            return self.log("%s: не смогла проверить модераторов, войдите в Twitch ещё раз." % who)
        if nick_l in mods:
            return self.log("%s: %s модератор, без тайм-аута." % (who, nick))
        # 5 минут - запас на случай сбоя; обычно снимаем сразу, как персонаж уйдёт
        status, _ = bans.twitch_ban(user["id"], 5, "Пора %s" % SNOW_JOBS[role])
        if status != 200:
            return self.log("%s: Twitch не дал тайм-аут %s: %s" % (who, nick, LAST_HTTP_ERROR[0] or status))
        name = user.get("display_name") or nick
        self.timed_out[role] = (user["id"], name, nick_l)
        self.log("%s: %s в тайм-ауте, пока персонаж на экране." % (who, name))
        if self.d["chatmsg"]:
            self.say("❄️ %s уходит из чата: пора %s. Скоро вернётся!" % (name, SNOW_JOBS[role]))

    def release(self, role):
        entry = self.timed_out.pop(role, None)
        if not entry:
            return
        user_id, name, login = entry
        if any(other[2] == login for other in self.timed_out.values()):
            return
        if self.bans.find_active(login):  # пока гулял, прилетел бан за донат: его не снимаем
            return
        if self.bans.ready():
            status, _ = self.bans.twitch_unban(user_id)
            if status in (200, 204):
                self.log("%s: %s вернулся в чат." % (dict(SNOW_ROLES)[role], name))

    def release_all(self):
        for role in list(self.timed_out):
            self.release(role)

    def can_say(self):
        return TW_WRITE_SCOPE in self.bans.d["scopes"].split()

    def say(self, message):
        if not self.can_say():
            return self.log("Новый год: чтобы писать в чат, нажмите «Войти через Twitch» ещё раз.")
        payload = json.dumps({"broadcaster_id": self.bans.d["user_id"], "sender_id": self.bans.d["user_id"],
                              "message": message})
        headers = dict(self.bans.headers(), **{"Content-Type": "application/json"})
        status, _ = self.bans.http("https://api.twitch.tv/helix/chat/messages", "POST", headers=headers,
                                   raw=payload.encode("utf-8"))
        if status != 200:
            self.log("Новый год: сообщение в чат не отправилось (%s)." % (LAST_HTTP_ERROR[0] or status))

    # ----- локальный сервер для OBS -----

    def start(self, port=SNOW_PORT):
        hub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self, code, data=None):
                body = b"" if data is None else json.dumps(data).encode("utf-8")
                self.send_response(code)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def query(self):
                url = urllib.parse.urlparse(self.path)
                query = urllib.parse.parse_qs(url.query)
                # без ключа из файла оверлея чужие страницы в браузере ничего сделать не смогут
                good = query.get("k", [""])[0] == hub.d["key"]
                return url.path, query, good

            def do_OPTIONS(self):
                self.reply(204)

            def do_GET(self):
                path, query, good = self.query()
                if not good or path != "/snow/state":
                    return self.reply(403)
                layer = query.get("layer", ["snow"])[0]
                if layer in hub.seen:
                    hub.seen[layer] = hub.now()
                self.reply(200, hub.state(layer))

            def do_POST(self):
                path, _query, good = self.query()
                if not good or path != "/snow/event":
                    return self.reply(403)
                try:
                    size = min(20000, int(self.headers.get("Content-Length") or 0))
                    event = json.loads(self.rfile.read(size).decode("utf-8"))
                    if isinstance(event, dict):
                        hub.handle_event(event)
                except (ValueError, TypeError):
                    return self.reply(400)
                self.reply(200, {})

            def log_message(self, *args):
                pass

        class Server(http.server.ThreadingHTTPServer):
            # в Windows «повторное использование адреса» пустило бы две копии на один порт
            allow_reuse_address = os.name != "nt"

        threading.Thread(target=self.work, daemon=True).start()
        try:
            self.server = Server(("127.0.0.1", port), Handler)
        except OSError:
            return False
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return True

    def stop(self):
        try:
            self.release_all()
        except Exception:
            pass
        self.jobs.put(None)
        if self.server:
            self.server.shutdown()
            self.server.server_close()


# ======================= ЯЗЫК =======================

EN = {
"Общие": "General",
"Общие настройки": "General settings",
"Размер интерфейса": "Interface size",
"Делает крупнее шрифты и элементы всей программы. 100% - как настроено в Windows. Блоки внутри окна сами перестраиваются под его ширину: широкое окно - колонки рядом.": "Makes fonts and controls of the whole app larger. 100% = your Windows setting. Blocks rearrange to the window width: a wide window shows columns side by side.",
"О программе": "About",
"Версия": "Version",
"сборка от": "build of",
"Полезные инструменты для стрима: цель донатов, новогодние снег и персонажи, отстранения за донат.": "Donation goal from DonationAlerts and DonateX for OBS, plus Twitch chat timeouts for donations.",
"Разработана dinik при помощи Claude (Anthropic).": "Made by dinik with the help of Claude (Anthropic).",
"Следующая цель": "Next goal",
"Все цели достигнуты!": "All goals reached!",
"Цель стрима": "Stream goal",
"Полоса": "Bar",
"Круг": "Ring",
"Плоская": "Flat",
"Блоки": "Blocks",
"Тонкая линия с точкой": "Thin line with dot",
"Сверху слева": "Top left",
"Сверху по центру": "Top center",
"Сверху справа": "Top right",
"Внутри слева": "Inside left",
"Внутри по центру": "Inside center",
"Внутри справа": "Inside right",
"Снизу слева": "Bottom left",
"Снизу по центру": "Bottom center",
"Снизу справа": "Bottom right",
"Не показывать": "Hidden",
"Без эффекта": "No effect",
"Тень": "Shadow",
"Свечение": "Glow",
"Классика": "Classic",
"Минимал": "Minimal",
"Стекло": "Glass",
"Неон": "Neon",
"Минимал тёмная": "Minimal dark",
"Светлая": "Light",
"Градиент": "Gradient",
"Кольцо": "Ring",
"Терминал": "Terminal",
"Билет": "Ticket",
"Стикер": "Sticker",
"Тонкая, без фона": "Thin, no background",
"Модераторов": "Moderators",
"Подписчиков": "Subscribers",
"Слайд влево": "Slide left",
"Слайд вправо": "Slide right",
"Слайд вверх": "Slide up",
"Слайд вниз": "Slide down",
"Плавное растворение": "Fade",
"Приближение": "Zoom",
"Куб": "Cube",
"Переворот по горизонтали": "Flip horizontal",
"Переворот по вертикали": "Flip vertical",
"Растворение с размытием": "Blur fade",
"Падение с отскоком": "Drop with bounce",
"подключено": "connected",
"Продление стрима на 1 час": "Extend the stream by 1 hour",
"Бонус для зрителей": "Bonus for viewers",
"нужен Client ID приложения Twitch": "Twitch app Client ID needed",
"не подключено - нажмите «Войти через Twitch»": "not connected - press \"Sign in with Twitch\"",
"нужно войти заново (токен истёк)": "sign in again (token expired)",
"подключено как %s (токен до %s, войдите ещё раз)": "connected as %s (token until %s, sign in again)",
"В чате пока никого нет.": "Nobody is in the chat yet.",
"Отстранения: такого отстранения уже нет.": "Bans: this ban no longer exists.",
"РАЗБАН: %s вернулся в чат (%s)": "UNBAN: %s is back in chat (%s)",
"не подключено": "not connected",
"Донат-цель для OBS": "Donation Goal for OBS",
"Главная": "Home",
"Цели": "Goals",
"Подключения": "Connections",
"Вид и OBS": "Look & OBS",
"Отстранения за донат": "Bans for donations",
"Сумма": "Amount",
"Название / награда": "Name / reward",
"Нажмите «Войти», разрешите доступ на сайте, и всё: программа подключится сама.": "Press \"Sign in\", allow access on the site, and that's it: the program connects by itself.",
"Один раз нужен Client ID приложения: создайте приложение на сайте (кнопка ниже), вставьте туда Redirect URI, а Client ID впишите в «Дополнительно». Секрет не нужен.\nДальше достаточно кнопки «Войти».": "Once, you need the app Client ID: create an app on the site (button below), paste the Redirect URI there and enter the Client ID under \"Advanced\". No secret needed.\nAfter that the \"Sign in\" button is enough.",
"Дополнительно ▾": "Advanced ▾",
"Дополнительно ▴": "Advanced ▴",
"Шрифт": "Font",
"реальные данные": "real data",
"Готовые темы": "Ready-made themes",
"Один клик настраивает стиль и цвета. Дальше всё можно поправить ниже.": "One click sets style and colors. You can tweak everything below.",
"Форма и стиль": "Shape and style",
"Форма": "Shape",
"Стиль": "Style",
"Ширина, px": "Width, px",
"Масштаб в OBS, %": "OBS scale, %",
"Толщина полосы": "Bar thickness",
"Размер круга": "Ring size",
"Толщина круга": "Ring thickness",
"Обводка полосы": "Bar outline",
"Скругление плашки": "Panel corner radius",
"Отступ": "Padding",
"Прозрачность фона, %": "Background opacity, %",
"Фон плашки (выключите, чтобы был прозрачный)": "Panel background (turn off for transparent)",
"Метки ступеней на полосе": "Tier marks on the bar",
"Шрифты и размеры": "Fonts and sizes",
"Эффект текста": "Text effect",
"Название": "Title",
"Суммы": "Amounts",
"Процент": "Percent",
"Список ступеней": "Tier list",
"Межстрочный интервал, %": "Line spacing, %",
"Название жирным": "Bold title",
"Суммы и процент жирным": "Bold amounts and percent",
"«Следующая цель» жирным": "Bold \"Next goal\"",
"Что и где показывать": "What to show and where",
"Если два элемента стоят в одном месте, они пишутся рядом. Например, «Накоплено» и «Цель» вместе дают «1 200 / 5 000 ₽». В круге «Внутри» значит в центре кольца.": "If two items share a spot they are written side by side, e.g. \"Collected\" and \"Goal\" give \"1 200 / 5 000 ₽\". For the ring, \"Inside\" means the center of the ring.",
"Накоплено": "Collected",
"Цель (сумма)": "Goal (amount)",
"Подпись цели": "Goal caption",
"Когда все цели готовы": "When all goals are done",
"Цвета": "Colors",
"«Авто» берёт цвет из основных: текст или подходящий оттенок.": "\"Auto\" takes the color from the main ones: text or a matching shade.",
"Второй цвет градиента": "Second gradient color",
"Подложка полосы": "Bar track",
"Цвет обводки": "Outline color",
"Фон плашки": "Panel background",
"Текст": "Text",
"Суммы и процент": "Amounts and percent",
"Подключение к OBS": "OBS connection",
"Добавить сумму": "Add amount",
"Сколько добавить к собранному?": "How much to add to the total?",
"Задать сумму": "Set amount",
"Какая сумма собрана сейчас?": "What is the current total?",
"Сброс": "Reset",
"Обнулить собранную сумму?": "Reset the collected amount to zero?",
"Сбросить": "Reset",
"Отмена": "Cancel",
"Настройки подключений сохранены, проверяю...": "Connection settings saved, checking...",
"DonationAlerts отключён.": "DonationAlerts disconnected.",
"DonateX отключён.": "DonateX disconnected.",
"Twitch отключён.": "Twitch disconnected.",
"Проверка": "Check",
"Нельзя отстранять": "Never ban",
"Бан": "Ban",
"Разбан": "Unban",
"Иммунитет": "Immunity",
"Список слов:  бан %d  /  разбан %d  /  иммунитет %d": "Word list:  ban %d  /  unban %d  /  immunity %d",
"Слова команд": "Command words",
"Через него программа отстраняет людей и берёт аватарки. Вход нужен один раз: токен продлевается сам. Если не запускать программу около месяца, войдите заново.": "The program bans people and fetches avatars through it. Sign in once: the token renews itself. If you don't run the program for about a month, sign in again.",
"Правила": "Rules",
"Отстранения включены": "Bans enabled",
"Тестовый режим (без отправки в Twitch)": "Test mode (nothing is sent to Twitch)",
"₽ за 1 минуту": "₽ per 1 minute",
"Максимум, минут": "Maximum, minutes",
"Разбан дороже в": "Unban costs x",
"Понимать и похожие формы слов автоматически (побань, забаньте-ка)": "Understand similar word forms automatically",
"Проверить сообщение": "Check a message",
"Текст доната": "Donation text",
"Иммунитет за донат": "Immunity for a donation",
"Иммунитет включён": "Immunity enabled",
"Цена, ₽": "Price, ₽",
"Срок за цену, минут": "Minutes per price",
"Сейчас отстранены": "Currently banned",
"Карточка в OBS": "Card in OBS",
"Дизайн": "Design",
"Показ": "Display",
"Эффект смены": "Switch effect",
"Менять каждые, сек": "Switch every, sec",
"Время эффекта, сек": "Effect time, sec",
"Прозрачность всей карточки, %": "Whole card opacity, %",
"Прозрачность только фона, %": "Background-only opacity, %",
"Масштаб карточек, %": "Card scale, %",
"нужен Client ID приложения": "app Client ID needed",
"не подключено - нажмите «Войти через DonationAlerts»": "not connected - press \"Sign in with DonationAlerts\"",
"подключено (прошлые донаты не учитываются)": "connected (past donations are not counted)",
"нужен вход или токен": "sign-in or token needed",
"лимит запросов, повторим позже": "rate limit, will retry later",
"в сообщении несколько ников": "several nicks in the message",
"после команды нет ника": "no nick after the command",
"подключено как %s (токен продлевается сам)": "connected as %s (token renews itself)",
"Подключите Twitch, чтобы видеть зрителей в чате.": "Connect Twitch to see viewers in chat.",
"Нажмите «Войти через Twitch» ещё раз: нужен доступ к списку зрителей.": "Press \"Sign in with Twitch\" again: access to the viewer list is needed.",
"Отстранения: донат %s от %s не сработал - %s.": "Bans: donation %s from %s did not work - %s.",
"ИММУНИТЕТ: %s под защитой до %s (донат %s от %s).": "IMMUNITY: %s is protected until %s (donation %s from %s).",
"ОТСТРАНЁН: %s на %d мин от %s за %s%s%s": "BANNED: %s for %d min by %s for %s%s%s",
"донат %s от %s": "donation %s from %s",
"Отстранения": "Bans",
"Считать тестовые донаты": "Count test donations",
"%d из %d ступеней": "%d of %d tiers",
"Вручную добавлено: %s %s": "Added manually: %s %s",
"Сумма задана вручную: %s": "Amount set manually: %s",
"Шкала сброшена в 0": "Goal reset to 0",
"Ошибка": "Error",
"Сумма должна быть больше нуля": "The amount must be greater than zero",
"Впишите название цели": "Enter a goal name",
"Подсказка": "Hint",
"Сначала нажмите на строку в списке ступеней": "First click a row in the tier list",
"Сначала впишите Client ID приложения (раздел «Дополнительно»)": "First enter the app Client ID (under \"Advanced\")",
"Нужен Client ID": "Client ID needed",
"Впишите Client ID приложения Twitch в поле ниже.": "Enter the Twitch app Client ID in the field below.",
"Это обычный донат, команды в нём нет.": "This is a regular donation, no command in it.",
"Проверка: ": "Check: ",
"%s и ещё два ника": "%s and two more nicks",
"новое слово": "new word",
"«Проверить» пишет, что бы произошло, и ничего не отправляет. «Показать карточку в OBS» выводит тестовую карточку на 30 секунд, чтобы увидеть её в OBS.": "\"Check\" tells what would happen and sends nothing. \"Show card in OBS\" shows a test card for 30 seconds so you can see it in OBS.",
"бан vasya, за дело": "ban vasya, deserved",
"Донат «иммунитет ник» на нужную сумму защищает ник от отстранений на время. Кратная сумма продлевает срок: при цене 500 ₽ донат 1000 ₽ даёт два срока (но не больше максимума).": "A donation \"immunity nick\" of the right amount protects the nick from bans for a while. A multiple extends the time: at 500 ₽ a 1000 ₽ donation gives two periods (up to the maximum).",
"Скопировано: ": "Copied: ",
"нужно войти заново": "sign in again",
"ошибка %s": "error %s",
"токен не подходит (401)": "token rejected (401)",
"тест": "test",
"не удалось проверить, входит ли %s в группу «%s» (нажмите «Войти через Twitch» ещё раз)": "could not check whether %s is in the group \"%s\" (press \"Sign in with Twitch\" again)",
"%s в списке защищённых (%s)": "%s is in the protected list (%s)",
"Отстранения: не подключён Twitch, разбан %s не выполнен.": "Bans: Twitch not connected, unban of %s not done.",
"Отстранения: Twitch не принял разбан %s: %s": "Bans: Twitch refused to unban %s: %s",
"Площадки": "Platforms",
"+  Добавить сумму": "+  Add amount",
"Прогресс по ступеням": "Progress by tiers",
"Ступени": "Tiers",
"Журнал событий": "Event log",
"Название шкалы": "Goal title",
"Валюта": "Currency",
"Ступени цели (нажмите на строку, чтобы изменить)": "Goal tiers (click a row to edit)",
"Удалить": "Delete",
"Заменить": "Replace",
"Добавить": "Add",
"Отключить": "Disconnect",
"Открыть страницу приложений": "Open apps page",
"Копировать": "Copy",
"(необязательно)": "(optional)",
"Или токен": "Or token",
"кабинет → Настройки → API и доступ": "dashboard → Settings → API and access",
"Опрос каждые, сек": "Poll every, sec",
"Сохранить и проверить": "Save and check",
"Предпросмотр: так шкала выглядит в OBS": "Preview: how the goal looks in OBS",
"Проба заполнения": "Fill test",
"Реальные данные": "Real data",
"Источники → «+» → Браузер → поставьте галочку «Локальный файл» и вставьте путь:": "Sources → \"+\" → Browser → tick \"Local file\" and paste the path:",
"Скопировать путь": "Copy path",
"Размер источника в OBS: ширина %d, высота %d": "OBS source size: width %d, height %d",
"цели не заданы": "no goals set",
"Нужно число, например 500": "A number is needed, e.g. 500",
"ЦЕЛЬ ДОСТИГНУТА: %s (%s %s)": "GOAL REACHED: %s (%s %s)",
"ЦЕЛЬ ДОСТИГНУТА: %s": "GOAL REACHED: %s",
"Сумма должна быть числом, например 2000": "The amount must be a number, e.g. 2000",
"Открываю браузер: войдите в %s и нажмите «Разрешить».": "Opening the browser: sign in to %s and press \"Allow\".",
"Проверка: сумма должна быть числом.": "Check: the amount must be a number.",
"Тестовая карточка: %s показана в OBS на время теста. Если её там нет, проверьте путь к bans.html в OBS (ниже) и размер источника.": "Test card: %s is shown in OBS for the test. If it is not there, check the bans.html path in OBS (below) and the source size.",
"Выбрать из чата": "Pick from chat",
"Слова команд в сообщении доната": "Command words in the donation message",
"Команда срабатывает, если слово стоит целиком, а после него идёт ник: «забань vasya». Регистр не важен.": "The command works when the whole word is followed by a nick: \"ban vasya\". Case does not matter.",
"Вернуть стандартные": "Restore defaults",
"Войти через Twitch": "Sign in with Twitch",
"Открыть консоль Twitch": "Open Twitch console",
"Копировать Redirect URL": "Copy Redirect URL",
"Не отстранять ": "Do not ban ",
"Проверить": "Check",
"▶  Провести тест": "▶  Run test",
"Показать карточку в OBS": "Show card in OBS",
"Показать 3 карточки": "Show 3 cards",
"Источники → «+» → Браузер → «Локальный файл» и путь (размер источника, например, 700 × 600):": "Sources → \"+\" → Browser → \"Local file\" and the path (source size e.g. 700 × 600):",
"По одной (сменяют друг друга)": "One at a time (cards replace each other)",
"Все сразу (в ряд)": "All at once (in a row)",
"«Менять каждые» - как часто карточка сменяется на следующую. «Время эффекта» - сколько длится сам переход: чем меньше, тем быстрее.": "\"Switch every\" is how often a card changes to the next. \"Effect time\" is how long the transition lasts: smaller is faster.",
"Аноним": "Anonymous",
"%s сейчас не отстранён": "%s is not banned right now",
"для разбана %s нужно минимум %s": "to unban %s you need at least %s",
"Нет связи с Twitch.": "No connection to Twitch.",
"Twitch не дал список зрителей (%s).": "Twitch did not give the viewer list (%s).",
"Отстранения: не подключён Twitch, %s не отстранён (донат %s).": "Bans: Twitch not connected, %s not banned (donation %s).",
"Отстранения: на Twitch нет пользователя «%s», донат %s от %s без действия.": "Bans: no Twitch user \"%s\", donation %s from %s did nothing.",
"Отстранения: Twitch не принял бан %s: %s": "Bans: Twitch refused to ban %s: %s",
"Отстранения: нет связи с Twitch (%s), разбан не выполнен.": "Bans: no connection to Twitch (%s), unban not done.",
"Войти через ": "Sign in with ",
"Авто": "Auto",
"Ступеней пока нет. Добавьте их на вкладке «Цели».": "No tiers yet. Add them on the \"Goals\" tab.",
"достигнута": "reached",
"в процессе": "in progress",
"из %s %s": "of %s %s",
"Следующая цель: %s  ·  %s %s": "Next goal: %s  ·  %s %s",
"Добавьте цели на вкладке «Цели»": "Add goals on the \"Goals\" tab",
"Отстранения: ошибка %s": "Bans: error %s",
"Вход не завершён%s.": "Sign-in not completed%s.",
"%s подключён.": "%s connected.",
"%s не принял вход: проверьте Client ID и Redirect URI в приложении. Ответ сайта: %s": "%s rejected the sign-in: check the Client ID and Redirect URI in the app. Site reply: %s",
"Открываю браузер: убедитесь, что код %s совпадает, и нажмите «Разрешить».": "Opening the browser: make sure the code %s matches and press \"Allow\".",
"Twitch подключён, токен будет продлеваться сам.": "Twitch connected, the token will renew itself.",
"Не сработает: %s.": "Will not work: %s.",
"Отстранит %s на %d мин%s.": "Will ban %s for %d min%s.",
"Сейчас ни у кого нет иммунитета.": "Nobody has immunity right now.",
"Снять": "Remove",
"Сейчас никто не отстранён.": "Nobody is banned right now.",
"Разбанить": "Unban",
"В приложении Twitch укажите Redirect URL: ": "In the Twitch app set the Redirect URL: ",
"мало: на иммунитет нужно минимум %s": "too little: immunity needs at least %s",
"%s защищён от отстранения": "%s is protected from bans",
"%s уже отстранён": "%s is already banned",
"у %s иммунитет до %s": "%s has immunity until %s",
"мало: на отстранение нужно минимум %s": "too little: a ban needs at least %s",
"Отстранения: нет связи с Twitch (%s), %s не отстранён.": "Bans: no connection to Twitch (%s), %s not banned.",
"Донат от %s": "Donation from %s",
"нет связи: %s": "no connection: %s",
"Не удалось принять ответ от %s (порт %d занят?): %s": "Could not receive the reply from %s (port %d busy?): %s",
"Нет связи с %s: %s": "No connection to %s: %s",
"Нет связи с Twitch: %s": "No connection to Twitch: %s",
"Twitch не принял вход или время вышло. Ответ сайта: %s": "Twitch rejected the sign-in or time ran out. Site reply: %s",
"Даст иммунитет %s на %d мин.": "Will give %s immunity for %d min.",
"Разбанит %s.": "Will unban %s.",
"%s   ·   до %s   ·   заплатил %s (%s)": "%s   ·   until %s   ·   paid %s (%s)",
"%s   ·   %d:%02d осталось   ·   заплатил %s (%s)": "%s   ·   %d:%02d left   ·   paid %s (%s)",
"из ": "of ",
"нет ответа": "no reply",
"Никого не нашлось.": "Nobody found.",
"вручную": "manually",
" (ограничено максимумом)": " (capped at the maximum)",
" [тест: на Twitch не отправлено]": " [test: not sent to Twitch]",
" (время вышло)": " (time is up)"
}

DESIGN_THUMBS = {
 1: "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kBdUEK/rt9YWVFBBvwLafcDo6rGCCirol7u+IAlwraGtV9tdUEEF/fK+6KO7tGHDhs7Zs2efgOsMOoIr2SvAX1BB/FKVDSe4rk9zTRRFR9x///1HnXTSSTNwPeFeZOL3xBVUUEGvf0qF5anAgoGBgeqnPvWppw2u8WN67bXXzrr88svnzJw5swP3IobNtVqtYa21xhhTcS+kM7VardACCirodUSVSmVUlXscxxhjwkql0g7Mq9Vq1UceeeTlyy+//MWVK1fGBpgXRVEYx3EKmKVLl565ePHi86IomhcEQbfXODAp2jMXVBCv5/5/JW8ZaTQaWzdu3LjixhtvvO3qq69+EShFUYRRoz8j4GfvUa9effXVh1500UWLpk+fPq+np2dWtVqdEYbhNGNM1doC9wUV9HpS49M07avValuHh4e37Ny5c8OqVatWXnvttU8sX758G1CqVCqlWq22u8/N4V6zR9PV1RX29/eD8/TVstfzTJ06Nert7a10dHSE9XrduFpZu1vVz77765r9LqiggiYmY4xt9jv/CVhjjN2yZUt97dq1We1LLGlf6erqCuM4Tmu1WuL3sjnM69y5+7NSqZjOzs4QMAMDA7ZWq9kxenX538eK9xfAL6ggJtVKa6zf+ZZeo96229nZaTo7OxkcHEwEdr9f7e4O870ecINc87/dvyuVir8+k+CmCahNAfaCCtqnoGeMt79lEt8CCOD5ptT532mpCRchF98L5LXHS9ttBnhTSPqCCnrNJX3+hc/5V0Lmm37a/wBdAdLEmghCSwAAAABJRU5ErkJggg==",
 2: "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",
 3: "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",
 4: "iVBORw0KGgoAAAANSUhEUgAAARAAAABGCAYAAAAEqstLAAAt+klEQVR42u2dd3hUZfbHP7dMTSY9mQSSUEJvoStFOggCK4jispZ11767ru7quj9d17L2XlGxoojYUXdVOihSpLP0FiAkJCGdJFNv+f0xM5dJSIBQdN293+eZZ+7M3Ln9/b7nfM95zysAIiBwDNHL0Z+FRn4/0bJ+gm2ZMGHi3EFv5LPQ4PuTLesn2JaxLJ8CIZzwPSMjQwDQNM34b/RyNJr63oQJE2cPoijqJ/s+slxUVNQYuZyIlKLXFQRAaoQYmrI2BIAuXbpI2dnZ4rx581RAa8Byp2JxmERiwsS5tzxOZpEAiGPHjpXy8/O17du3q1G/N2WV1LNMBEBuQBB61HI9Uhk4cKC0cuVKDfCGicM5fvx4W+fOnW2pqakiQDAYNMghejkaiqKYBGLCxFmGLMuNEojFYtEbLpeWlmo7duzwf/XVV37AE5YyHAMHDhRXrlypNkIWegNXqB6BCCeyQrp06SKVlpZSWlpaCzj27t3b2+12T7DZbOeJougWBCEFcJi30ISJnw28uq6Xqapa4vP5VpWUlPyzQ4cOmwBfampqbGpqKmGLpEnrA9AFwHIC90Xo37+/vGbNGm+YtcYnJib+SZKkQVGujwkTJn7+UFRVXVFZWflcamrqVwD9+/d3rFmzRmnCGjEIxBrxhcI/GFGZMHkc3bt3b7fWrVs/JUnShdE7bMTVMWHCxM9LM9E1TUMURSlKepi/d+/eO7p06bK1f//+cWESiayvhdu7FrEyrA2IQADo06ePZf369TWHDh0am56e/oYsyxlRgqlJGiZM/JeRiaZpuiiKAKKqqoeLioquz8rKmtenTx/X+vXrg43oIboA2KLIQATIzc21bt68uaqwsHBSenr6R6IoWsIWh2xeZxMm/vvdGUDWNC1QVFR0WWZm5pe5ubkJmzdvDoR/NyKvYgPyENq1ayfX1dV5ly9f3jU9Pf3VMHmoJnmYMPE/AxlQRVG0pqenv7Z8+fKudXV13nbt2kUCLiJRrog9SvcQ2rZtK+Xl5Xn9fv8/rVbrGNPyMGHif9sSCQQCC2w228S2bds68vLyokO8uhjFJkJubq6cl5dXs2/fvqlh8jjnloeu6/VeJkyY+M+yRKxW65g9e/ZMzsvLq8nNza2XvS4RCuOKgKAoin7bbbfFTZ48+W1BEFIEQTirWaMRklBVLZwHKxz3Cqe8G+tE1jNhwsRPBiEuLq5LXV3dh8uXLw96vV4jiCJGCadSeXm5d9q0af0kSeokCIIe7eucmbyro6oqgiAgiiKyLBFWe1FVFY/Hi8fjRVXVSJ6+sY4gCKiqalonJkz8NBABXZblLldffXWf8vJyX25ubiTkK0bcE9Hv90uAmpmZOSwq3iudqcWhaRqSJCEhoaoqu3ft4dtly9m6dRvl5RWUl5VTWloGQGpqCskpySQnJ9GtW1eGDruADh3bI0mSQTYRUjFhwsSPBg0Qs7OzRwALwlyhAZoxDqaoqEiLj4+Pdzqdg86G26Kqaog4JIn8g4eY/d4cFi9exu5de6iqqgZdR5JlJEk0COLQoQJUVUNVFBAEEhLi6dCxPSNHDeeKK39JdnZWvW2bMGHix3NjnE7n4Pj4+PiioqJIMhkC4IqPj5eqq6v1oUOHOhYtWrRcluV2EdZpvtUBuq4hiiLl5RW8/tpbvPP2exzKP4Td4cBmsyLLsmGhRL9HLIvIu6Io+P0BfF4vWdlZXPPbq7j2umtISUlG0zQEQcQ0Rk7tnpjXycSZWiCKouweOHDg0LVr1/ri4+Oprq5WxejU9ZycHJsgCImnO+Q+RAQ6oijywfsfMWLYWB556AmqqqpISU3B6XQgiiFNQ1VVNE1D0zRDXI18jvwuigJOp4OU1BSqqqp4+MHHGTl8HHPe/zCsoZydyE2I9PQG59Hc8z69/za1nTOFElT47MNvqCir4l9zF1FSXGac65kemxkx+9+zPsIde2KnTp2sUaNyRREQdF0XAGw2mxTOTD2tBywSSXnwH49y0423UHy4iKSkBGRZRlGUMFk0r2FrmoaiKMiyTFJSAkWHi7j5xj/y0IOPGfs704dZEDDE2saiPg033/BzZH1V1Rr5r96g8TXdOM+mtiNbZHr3706My0lu787ExcceqwBzmvcWQFXUqOve+DU5l+TyY+3HRKNwxsbGyuFrLwCC3EBtPaPwrN/v58+33cl7784hITEh7IaoZy0ErCgqdrsdu93OE48+TVFhEU8/9zhWq/W0GmCkYfi8fr5b+gMV5dUIgkDnru3o0asTAEWHS1m1fAOiJBAMBLFYLOjoDBrSlzR3MgA/rNzIgX0FBBWFlpnpDB15PqIo4PcHWPjNcoIBBVVVkWWZQCBIbq9OdOySw+HCEr7/dh02qwVd10lJTWTA4D5I8jF954tPFtK2fTbdczsax6uqGksWrGTA4N7EupwAVJRVsWnDdoaPGoAgCqxd/W8O5R/GYpHRdUhIjOOCYf0QBIHVKzaSmpZETvtWhqa0eMFKBg7uQ6zLWY8wItd1z679bFq/HVVRiY2LYcjw8wxS+n7Z2pCFIwihUVa6RsvMdAYM7n3ctd69I4+qqhr6D8g1LKVF81cwfPQAbDarsd6WTTvJ23eIi6eMNsh5yYIV1BytQ9dDVq6iKLTv2IaefboAcPRoLd98uZRhIwfgzkhB13QE0fTdzkHBIjE6UUTUNE0ENFVVhTOJtNz5l7/x9luzcLvTUFTl5EXSTscZ0zQEAZKSk3jrrXeRLTLPv/j0aUdoVFVj7sfzSUpOYOLkkVRVHWXBV8tRFIXe/bqRkpLAmIsG4/MF+Pj9f3H5lROxWq3Y7CHSWrpwFUWHjzBq7GAsFpkl81fw1eeLmTB5JBaLzPBRA9B1+Pzj+fTsm0OrNpmGBlRdVYOmqIycOAy/P8DShatYvXIjg4b0BaAgv4jSkjIC/gBdurdHDJ+bruscOniYPv27G72w1+uj4FAROjoCAocLinGnp9CjZ2dUVcNqPdZXFBeVYrXKxn81TSP/wGH6ndejUYLdtSOPZYtWMXrcBaRnpLJx3TbmfjSPy6/6BXa7lV59u6LrOt8tWYMkSQwa2scI0zfcVlXFUY6Ulhv7VhSVg/sL0aLyfjRVY+f2fVRVHqUgv4jM7AwEQWDgBX3QdZ35X32HOyOF7j07IcsymqYjigJ7du6n+HApu3fl4c5IMZv7OUCYI4QwZ9S3OgKBgHg6DVqSJF58/mVmRshDOTfkEW3GKoqC253GzLdmMf2lGUiShKZpzbY+9u0+AMCF44cQE+ukZWY6EyaP4N8bd6BpGharhVhXDHHxLuwOG3HxLmJdTiwWmbpaD3t3H2DKL8eS5k4mMSmeyVPHktEyDV0L9ZIxsU5iXU4cTjuxrhhcrhiDfARBICbWQawrhuSURPoP6ElhQYlxjFv/vYve5/XAZreSv7+wHjlarBZsNqvhTthsViwWS1R1Komk5ARccTEkJLpwxjiiKlTJ2Gw2478Wy7FtNXadNqzdysgLB9G2XTbOGAeDhvYlITGO7Vt2A+Bwhs7BGePAGXNsubEqlpIsIUuSsW+7w4bNZq1n7eQfPIzdYad3v25s2bzLcL1C1zIGp9NBTIwTlysGh8OGKIbc2L27DzJh0kjyDxzG5/Ob1sc5QEOOkM+kpkeEPL761zweuO9h4uJcho7wI7EhrjgX99/7IK1bZzN+wjjCtQ1OmUBKj1SQ0SI15IaFTd7EpAREScRT5zNchJDoq4ddkZCLUVlRTWJiPDabzehRRUmkb4OePHKtIr2srukghRqQ3x/EU+fF5wuwdvVmWma6AfD5/FSWH2XshGE4HTb27j5Am5wso5EpisK8fy3D6XSAAEera+sRqChKrP5+I4cOFlFX66FDpzZ07dEh9Jsgsmb1ZgoOFRvaVE11LaIkHqftKMEgwUCQFpnp4WsUin6lt0ilorwqfG4qoiiHrcNj2cTR9yHCTZnZ6axZtZm8vfnEJ7jYsXUvdbWeevveu+sA7Tq0onPXdsx55wv8/gA2m9WwNCJie3RIvyC/CJvNSk6HVuTty2fvrgN0y+1o/MfEWRdVj2kgEUGkOS5M5GGpqKjkb3fdiyiJiKLYLCvgbOgioigiIHDP3fczePBA4uLjjvPhTyY2er0+BEFA0zXQw9VSVO2kPZhskQkqSj1xz9itfnJKli0ShwtK+OzDeYiSSFZ2BucN7AlA/v5CKsorWbNqE9VVNezbk8/wUQqyRQZdRxQEslu3INYViyBAeWklB/YX1Ls/qe4kslu1wO8PkJSSYFwXTddwu5Np3aYlmqajqCrFh0tDxHbcoyIiiAJKUEG329B0kEUBTdWbKVSHLoY7I5Vho85n84YdyLKMM8aOxSobz42iqOzbm4+GTs3RWsrLq9m/7xCduuSESbpxgXvXjjwqKqpYs2oTZaWV1Byto1tuRzN8fY5cmEjgReYMksYEQWDm27PYt28/yclJIdflR4amaThjnOzbl8fbb8/itj/9oV5PeLIHulWblnz95VI0TTfEy9279mOxWnE67fXIqKFlk5KahNfjo6SozPC5a47W8v2ydYwZf0G9ZDdRFI47JiWokt26BeMnjUQKE7DRC+8+SHqLNLweH1arBZvNwr49+XTs0hZV05BkmW65HXE47IaIeii/qN72u3RtR9uwUNowatEmJ4uOXXKMz5s37DguqqHrOrIsERfvYue2vfQf2JNI4aq8ffn07d+9nnsSPZ7pROjcrR2du7UzPhfkF6OFyWv/vkMhF8tqwevx0TLTzZ5dB+jUJccgg+j9RFzXwoISslu1wOv1k94ijbw9B6ipqcPlijHzYM6hJVKvIvupztsSMU+Li4p5+813iIlxnrLlEd1ImvrPqaxzHIk4nbz5xkymTbsMd7r7pK5MJAyZnpFKVnYGc979gh49O1NbW8eWTTsZfdGQeiFiXdfx1HmNHi/SuPoPzOXLzxbSq29XRFFk0/ptdO4aSr+PJh+v139cREoJKgT8QSwW2RAPRUmksqKagwcKueEPv0IKm/ZJKYmsX7uFDp3bIAgCnjovnjofdnso6u7xePF6fMa2g4EgP6zcxJEjFQSDCnFxMXTv2SnkNvkC1NV5jXMLBhXq6jxNhkUHDO7Nl58uxOcLkJySwPate4mJcdC+U9t6ZBzwB+pFkE40NkoQBBDA5/VTV+sxflu/Zgu9+3UzIiu6rvPai+9TVlpJSmooRcnvCxAMBg2Lb8umXVhkmVFjBxvb8dR5WLd6M8NHD2yWRWripG2tnuQhATFWq1UIBoN069bNeckll9wgiqL1RMlkkcb52ow3mfvZF8TFxZ2S9qHrOl6vl2BQQVGCRjSiIbxeL4FAkGAwgCzLJ735uq5jtVo5XHiYNHcq5w8475S0kMhmc9q3QhQEigpLUFWNISP6k5mVftyDZ7VZyGiRZkR7dF3HnZ5CSmoShwtKOFpdQ49enenVt+txYWVJlnCnpxgWQ2RgoSsuhpS0JONqC4JAzdE60tKSSXOnhAlUJzEpHl3TSc9IRZJELBaJjBZpWCxyuEcWccbYcaenIAgCssWCqipouk4woCDLEi0y3QiCgCSJpLqTcbliooRUmYyMtJCL1KCXj4l10rZdFkWHS6msqCYzO53howdGZQ4T3q5EckoiCYlxJwyrR8gjsmy1WYxjU4IKnbrmIEmiQTQxLic2m5VYV4xxLVPTknCFP9fUeGjdNpO4+FjjOUxMjEeURFLTkhEQzAKcZ8Ha0HU98Nlnn72+detWX4QzBCDV6XRKHo9HmzZtWtKsWbPWSpIUeyIvPtJTTbxoCqtWrSY2NvaEBCIIAj6fj+7du3HLrTcDAnv37OXZZ14gqparse07/vInWrdphaapPP3UC+zds8/IEWgKkiRRW1vLgIHn8+VXn4Yo8gx6nVPttRpb77/NZDZ7cMz8j5BGWnvVVVf1mzNnToXT6RQ9Ho9aTwM5FRcm0rPv2b2XrVu3YbfbUbWTWx+SJFFaWsqYMaOIiY1BVVU++vBT8vMPYbPZjMhDTk4bbrv9FgSgrLSMu/56r2HGn1Dc0UJJZlu3bGPfnn2079DulCMyofM6VrW+KV++se1FLBFdD+VfhHRHodHtR3rqekSsH79+aHscFz2I3v9xx6KDph+LODSWbh5ZX9d0w9o50bk1dY46NBrZON2M2hOeVyPXruF+GttvU9fWxFlxYaIk9vpzXp5yQ1uyZBmVlZUhN0Q/eQ9ms9k4eDCfDz/81Ej6GjZ8CB6PB1EMCYgej4dhw4eCrocJ5jOKioqxWk9sfUQakCzLVFZWsmTxsgakcCrajBB+NZ2MdqIGJoqhaEVTD2xjIqogNL5+aHvCCfd/3LEI9Rt15JiiX8fu+vHHcnJ379g5NhUWPVURtVnn1ci1a7ifxvbb1LU9XaE+5HYrBINKk7pcaNiFGlU4S212WoOqHttXU6+m2kJkHFkkufNE656NsTHRRZWF5objdu7cbWSFnvqDIrFo4WKjkY4eMwKbLWTBqKqKw2FnxMhhxgOxaNGSJnWSpjQNTdPYuXO3WcnMxFlNFbBYZGRZxmKRGyW5iOUky8eS5CLlLJoz+DCkb4X21dSrqYQ/UQyVxjhWuCu07jlKrTDyQJrlwkhSaJWy0jIjjfiUw61OB6tXr+HAgYO0adOa8wecR6tWWRQWFiEIkJ2dxXnnh9K49+zZx/p1G3A6HafM4pqmI8syZWVl9Y7VhInTraQniAIbN25m3tfziYmJoba2ltFjRtKvf1+DNCKNd/v2Hfzzi684eDAfRVFp0SKDocMuYPiIocdpSYZLGCabyLYWL1rKD6vXhjJ5mxh4eenUS8jKyjT+H3n/fvlKFsxfRGFhIXabnS5dO/OLi8eTlZ3VLHe+OS6M3IhZclIxTVVVSktLm1XUR9d1LBYLZaXlzJ+3kJtuvp64uDiGDL2AmW+9CwIMvmAgcXEhBX/hgkVUVlaSmJjYLDNQFCXKy8rr3VzTEjFxuuULamtr+f3Nt/LDD2uIjYnlaF0pNvtzBoFE3K4Zr77BIw89Tnl5JT6fDw0Vm8XOSy++whVXTuOJpx42hho0rAEcbZ28994cZr7zJjG2BDx+byOeukrPXj3Jyso08p1EUeSeu+9jxqtv4vcHUFUFXQ8NWXju2Zd4+NEHmHr5lLPZFoToVPZmO0kBf4CSklLDPGsOZEli3jcLueHGaxFFkdFjRjD7vTlomsbw4UON9OQF8xYhy5Zm33RZljhypBS/P2CETE9mGUUubDRDh/zIY/VNolO0o0W7pszZ6HUaFow2MmgbiH7RD0TDivWhbYlmWvaPJhbqSJLIs8+8yNYt22iV3Sqs/4jExDgNvUKWZWa+PYvb//RXXC4XCQnxjB49mdS0VObPX0RxUTFvvPYWNruNJ5582LiXgUCADRs20blzJ+Lj44jO30lJyCAlNYWs7MxGInwaSUkJxvMhSRIzXn2DZ595iYSEeCRJok2b1gSCAQoLDuPxePnjLbeTkZHOBUMGoaraKQUlTrXJRaey682jIOG0xq44nA42rN/Izp276NKlM+ed35/k5CSCisKAQecDsGP7TjZu3IzD4TitsTWqpp1y5ZwTCaMNXaBIwz9RmDMyiK6pdU68P+k4n7qx+iKmRXXus5slSWTD+o3MeOUNYmNjsVgsKIpCIBAwLA+LRcbr9fLySzNwOmOQJInnXniSSy+7BIAbb76OX195HXt272XWO7O54leXk9urBz6fjxuv/wOfz/2SQYMGMvuDmSQmJqAoKhXllXi8Htp1yOGTT+eEI1+ghzuyiM6haSHyOpR/iGeeeoHY2BgcDjsPPfIAEydehNfn5fFHn+aF518moHp58B+PMm/Bl8bAwzN9hs4old1qs5KSmkx+fn6zC/pYLDLl5ZV889V8unTpTHJyEt17dMPj8eJ2pwEwf94iqqqqm50eH3GvUlNTsEaN8DwRtm7dTtHhItLT0+neo6txcevqPGzcsJFgUKFr186kudNCQ9t37WHPnj34PD5atc6mX/++9fxQQRTYsX0n27fvQJJk0tJSOX9Af0RRRFVV1vywlro6D+07tKNVq2yjRygpOcK2rduxWGT69e+L3W5HURTW/LCOkpIjCAL06t2TVq2yTRL5EVyXQCDA3//2D6oqq+jWvQuXT5vKs0+/UK/jFEWR3bv3UlJyhGAwyPARQ7j0skvQdZ1gMEhOTluu+e3V3HnHXWh+ja+/nkdurx6UlpYx75sFOBwOvv9+Bdu37WDQ4AEEAn7Ky8sBSElOrjdKuTGSA/jk47kUl5RgkWVu/t0N/HLaZQDExMbw5NOP0q5dDtXV1cTFx6OpGrJFPpuRGUE+nQFRkiSRkpxcr4ZDc0xDm83KgvmL+eNtv8NisdK3bx/qPHVGWvXCBYuwWa2npR5rqkZycpLRmzfV0CKjOBctXMydt/+N3NzuLP72G1wuFwAL5i/i11ddS2pqKku/nUcgEOC+vz/IW2++S0VlBbqm4XLFcdH4C3np5ecMM/TJJ57l2adfoLS0DAEBh9PB0GGDeXH6s2RnZzH9pRnMnjOH3/z617w1cwa6Hio9++rLr3P/Px5i1PARfDVvLjt27OTWW25n1cofQkPTBYGMjHTu+tud3HTzdSaJnFPrQ+K1GW+xcuUqJFnmjjv/TGpqCl6vF6GBBen1eIznKSU1xajlG/kuPd2NLMuoqOzYESpNkJGRzpTLJvPJx3MZNXoE3bqHMpfrPB6O1tSgqRrZ2VkUFhzm008/p7i4mBYZGYweM5KOnTrUE0TXrduAAMTExHDZ5VOora1jyeKlHDpUQGJiIr+68nLjmT4X8yydVv0PgMSkBBRFOa2kIbvdzpYtW9m0aQsAo0YPZ8yFowDYsmUrW7aEEtSaSyCCIBBUFFJSkk86jiZy3BdPmkh2q0z25eWxcsVq4/ulS5ZR46ll+IghZLfK5t2Z7/HYE0+QnJLE008/xvRXXqB9hxze/+BDXnn5NURR5Ntly3nkoceRJIm/3/t/vPr6iwwY0J9/ff0FTz/xHKIocsmUSbiccaxauZriomJkOTQaeOHCJVhlK5deNhmr1crtt/2VhYsXMnr0SF6Z8QJ/vv1WvF4vD9z3EFu3bDuX4bn/efLYvXsPzz3zIpqmM2z4BVx62WSqqqoadT+zs7OwWq3Y7XZ+WLWGmppaLBYLVqsVSZJYuGARgUAQ2SJTWlpmuB7TX36O9RtW8uHHs43Op6K8Ar/PjyvOxYYNGxkzegK33vYHHn/sKf52132MHD6O119723BtA4EgBYcK0TWdli1akH8wn+FDL2TSpKn84ZY/8fubb6Vzh1688PzLoUTDc/C8yKcT2kKEjp06nPb4AkmWqC4/yoJ5i+jTpxedu3QyiiwvXLCYo0drSE5KRDkN/UMUBYPRT2SqRSI0bdq0ZtDggbz73mwWL1rG2HFjqKioZPnyFbicsfxi0kR0XWfCxPGs6bmCzKxMMjLSAcg/mM/6DRvZHCbCgoJCNE0jISGBa6+/hszMTH51xeVs3LjZmJJi9JgRdOrYge07drBkybdM+9VUVq1czc4du8jOyuKiCePQdZ0XX36W8rJ76H9eP6Pmxrxv5rNv3342b95Ct+5dw7UuzIZ/tqdYve/vD1FaWkpCQiL3/+PvRlJYQ9FbURRatGzBgIHn8dmnn1NUVMxvfn0DN918HS1btuC99z5g9nsfEB8fh8fjwev1GkmUAFnZmfWs4cqKKrxeL0pQYcniZfQ/rx/jJ9zF/rwDrPx+Jaqq8te/3E1O29aMGDWcQMBPTU0NssVCnbeO6357M4qicudf/kxRUTFLFi8jGAxyz933k5nZgkumTDpr4dzTJpBIdt/IkSN4Mv7Z07JCdE3Hbrcxf95C/vb3v+JwHKtetWD+olDxmOb6aULIdExMTGTEiGGnZKqFVHSJ8RPG8cnHn7F0yTJ0XWftD+vYtyePjp06MHzEUARBID3DTVV1FV99NY91a9axc8du9u8/QLwrDiU8MnTAwPNwu9PYs2cvFwwcRc9euQwZMojxE8aRmdkyVADJ5WLMuNGs3biOJYuX8asrLmfxoqWUV5Ux5dKLycpqCUDbtm3IP3iIRx95ki2bt7Jjx07KyyuQJDFKFzKLCp/NnA9Jkpg96wPmz1uAKIrccuvN9OqVa1SAi+58op+te++/m507d7N963bmfbOApUuWhaY1qazgzr/8mfnzFlJVVYXT4TBc64i1Ey3Md+3WmY8/fZ+8vP04HHYumTLJWP+Rh5/kuWdeAB3eeWc2I0YND/0vXI3uUH4hvXrn8u57b9KyZQsAZr/3AXf8+f+w2axMf3EGF0+aeNbnUxKjRNRTGs4fOdlOnTvSuUsn/H5/sxlN0zRsNht5+/L4v7/+nWeeep5nnnqee+6+n9279mCz2ZptbkmihM/no1v3rrRrn9NkxKRh1h/AqFEjyGmXw569+1i3dgNr1qylxlvJ2HFjcMWGCge/+cZMzu83lN/d+EeWLvmOLl07c/6A/nj9XiNbNienLXO/+IgbbryW+Pg4vl++gjvuuIsB/YfyxGNPGw/MxInjSE5IZs2adRw+XMTy5SuIscdw8cUha6euzsMvp17F2DETefjBxykoLOTCsaNxu90Eg0FT+zgH5CFKIvkH83ns0ScB6JHbg6t/fQXV1Uepra3FU+epNzC0trbWCMm3a5fDvPlfcNufb6F371CORt9+ffjo49nc9Lvrqa2tQ9d03OluYzoSSZLweLz1Qvwul4vBFwzk6l9fwWVTpyBJkhGF/P0tN+J2uxElka1bt+P3+7Hb7cS5QgNZJVHktj/dQsuWLQgEAui6zhVX/jJsqWrk5x/i8OGiUy6RcQrD+ZsvojYUIEeOHM6K5auIjY09vYMSBKa/+IpRJ0OSJBIS4k+rgYRurJ+R4VT4U5m9LqIjJCUnMnrMSJ559jn+9c+vWbt2Ha6YJMZPHAeAz+fjzTdmEgwGeOLJh7n1T39AEASeePwZPvrkE0NY8/n8pLlTuff+u0hNTaWgoJDXZ7zNi89PZ/pLM7jq6ivIaJFO33596N27F//espVZ78zm4IF8OnfuxJChgxEEgZUrVjHvm4W0bduGjz6dTffu3UIWTv+h4YFlJoGcVe1D15CQWL16DYcLi4iLi6PocBEjho5F01QQQhX5ZVnG5Ypl+ouv8vJLM5jx+nSGDR9CZWUlDqeThx65H0VV8dR5sNvtWK0WPvl4LlWVVQiiSLfuXYxAwjNPPcfrr73NLy4ez8OPPIDFauHIkdJwFrVAdnYmTqfTqP/rio0lOTmJgoJC/D5fuMyjjcyslmzevAWn00lCQrzhEUSsa7c7DVUJDRWpq6vjnEycawyMEUW9OdGYX//mStrmtMHn8532wKXk5CTc7jTc7jRD/Dwdt8rn89E2pw3Trri8WUqzUZpgwjiSE5P55uv5/HvzVvr160Pfvr2PbUsHSZKx2ayheqTfLOCdt2aRnJCCqoZcinfenkV2y/ZMmjiVjRs2kZiYgNVqIRAIkJyShMPpMJJ/fnHxeDx1Hj766DOqq6uZMHEcsa5YwzERRQFJkrHb7dTW1HLP3fdz8GA+sWGLyATnpMZunaeO2tpaSkqOcPBgPgUFhyk8VEhFRaVhgVdXHSU/v8DICRk7+hd06diTPj0HUFFeQVycC6vVQl1dHTNefQMEcLliGTV6JAAlxSU8/dTzVFSEZm5cu3YdgiDw3qw5DB08mpFDLzQKhcuyhCzL/HvzFvbvP4AoCrRp0zpUCxfo378fuq7j8/lYuvS78HgdC7IscfhwERvWb8JqsxIfH2e4NmfSAYU5Qq+XSHY6oyc1TSM93c31N/6We+6+jyR7EorW/JKGZ2PeGEmUqPZUc8MNvyU93d2sbLuImzNw0ADatG7N2g0bgCB3/OU2ZFkmGAxis9m45NJJrF+/kTtuv5t77n6AVHcqnTp1ZPvuzVRXVQNw0YRxfPLxXJYt+44LBo3C4bBTXXWUjBbp3Hvf34weQpJCustzz75EwaECYmNjmTzlYoPQBgzoT+8+vfh22XL69R6MKAp079GNrKxM1qz/Hp/PZ7b2s9mLhp+B888/jzfffjU090+4poumhspHrlq5mvdnf4iiqFw2dTLDhg+lU6cOSJLEgEHn88r01/B4vFxz1XVccdU0BAE+/+yfbN2yHa/HyyVTJpGb2z0sssfTvXs3VqxYSYeOHcjKCgnsQ4dewGOPPIkgirw+483QgNPRI9i//yDPPPV8eKpXP5dOnWy4zVMuncT06TOorKhk5tvvYpElxk+8iPKyMh595CmOVh+ltraOKZdOxuVyne1MVATA7XA4JK/Xq1122WVJc+bM+eFkBYWie+6amlpGDh/Lgf0HcTgcP3poUZREvB4vbdq2YfHSr40eujksG8mpWLhgMevWbcButzN16hRaZraop1p/8slcVq1YjdPpZOovp2Cz2nh/zkd069qFSy+bHHJjvD4+/fRzNm3aTCAQpEOH9kyYOM5IAIs+tl9OvZovPv+ScRddyKdzPzCKEYmiQHFxCbPefZ+iw0W0aduaK6/6Fd99u5xNm/7N5Mm/oEf4YRTNMMyPgk8//Zxrr7kJvz/Ai9Of5rrrfxO6n4LAkZIjTJ3yKzZs2ITdZjfmRNKBYDDIgIHnMXvOTNLSUg1trriohBUrVtKzZw9y2uUY9/LRR57kkQcfD2W+qirx8XHU1taiKCqKonDNb67ixZeeRpQkdD2k470/+0P+8Lvb0LXQcIj4hHgC/gAer5dgMMiYC0fy7ntvERfnOl0LxCgoNG3atPM+/vjjCofDIXq9XvW0CSQ63XrhgsVcMe0arFbrWZlqsjm6h67rBAIBZn8wk9GjR/6kjepEyV3HftOpqanlUH4h1197M2vXruetmTO48qpphm5jJon9dKHc0PSkUW6NoiLJEp98PJf/u/MeAoEg9z1wN9ded42R0yEIAiXFJTzwwCN8/a95hg4RHx/PJVMu5s+3/5GExIQm72vDUbUfffgpb74xk3179+H1eIl1uejQsT0TfzGe667/Tb109Mjzvmzpdzzz1PPs2LEzLM6KtG6TzcUXT+Dm399AbGzsmTxXJySQNIfDIZ8OgUQLqtNffJW777qXxMTEH606uyzLVFZU8sjjD/L7P9x4SsLpyc4lUv0qUleh4e8ghHsRwfguMj4helBcNMEJgmhU1KqoqGTksHHk5+dztPoo48aPZc6H7+B0Oo+rshXajoCua8b4h0j4z7Q8flwEg0F8Pj8QKo4VmU61YcexZ88+CgsKcTjstG7TBrc7tdHOpbHBkw3J5MCBg5QUl5DdKpsWLTKa7KiiPx86VEBBQSFOp5OOHdtjt9vPxhiqpghEkTkL/qOqqvz+lpvYtXsPr73yBukZ6UZlpHNleUiSRHFRMTfcdJ1BHmfaqEIFYE78+8kG4zUcFNfQ5auqqqJtTmtaZmYwZOgF3HDjtcTExDQ6H+2x7YhRxyeZrfkngMViqTfzX2OWMED79jm0b59z3PxJjVVMa+xeRkcQ27RpTZs2ret1YI0NsIxEXSRJJCsrk6yszJP+56wmkgmCoJ9JY46Iqo89/iCqojD7vQ+IjXWdk4mmItusrKzi2uuv4bEnHmpy5Op/EiLH1rZtG0PvMEfY/jwH2jV2rxqWa4iQxul0aseqmB2r0dtUB1Yvp0kPjdqNPs5z1eFEOEPkLBS8j1wsp9PJ9Fee5x8P3ofP58Pj8ZzStAynug9ZlvF4PAQCAR58+F6mv/I8TqfjtGtx8h8QNjTJ4+eDU3nOIu7smXZokbq4ke2c0raE+rVwf4TnShAb+DlnLGhqmsYfb/sd738wkw4d21NRUUkwGErCCaXeNivPzKjtGAwGqaiopEOH9rw/5x3+eOvvUVXtZ9sAI/kgJnmY+JlO83BcItkZJ5lEuzNjLhzFwsVf8+DD95GcnERZWRkej8cYcyDLcj2mjvw3+jdN0/F4PJSVlZGcnMQjjz3AwiVfM2rMCKPoy8+1AZrEYeK/4JnVIyUNdUCoqKhQdF2vA2LPhrAaE+Pk1tt+z6WXTmLWrDksXrSUXTt3U1FRia6FiptIkmzMdq8oKqqqoAQVBFEkMTGBnr1yGTVqBFdePY3MzJb1Ij8mTJj4Ua3muoqKCiUse+iALgBp4VmmcLvd9gMHDnxtt9s7A9rp1AtpaKZHwo6Rhr9z5y6++3YF+QfzOVJSSnFJCUVFxUCo0Eq6O400dxqtWmczZOhgOnbsUO///+liqQkT/4XQANHn8+1o3br1RSUlJT6n04nH49EEIBWQIokhtbW1c2JiYoYDanju3LPi70cTScNkNL/fD4DNZmtUtTaJw4SJnxQqINXV1S2NjY2dFkk8BdRIa9VbtGghAXXV1dXrz3b+RiScFD1jViQCIYoiDocDh8NhFPlR1VDabiQkZoqNJkz89KJ/ZWXlWqAuzBV6tIiq+/1+DbBu2LBhebixiudChIlEVSKkEF0JKhJRiQipptVhwsR/BCRBEFi3bt33gDXMFYYGkhImC8nhcAht27aVNm7cuMBisXSMjCw3r58JE//T+ocQDAZ39erVa0xeXp7q9Xr1sFujiVFRGC0pKUnctm3b0W3btr0UpbSaMGHifzvnQ9i2bdtL27Ztq05KShLDpGJYIMlhspCcTqdot9tFp9PJ7t27/+VwOHpGBBRdPwspqyZMmPh5MEZoonpVFEXJ6/Wuz87Onqhpmujz+TSPx6OFeUGPtkB0j8ejA0JBQUHgiy++uENRlMpwJEYTIpUQzZf5Ml//1a+w7KiKoigpilI1d+7c/ysrK1MAIcwRerQFkkT9Cu1Senq6tbi4+Oh33303tk/PQe+KoigLYjisazo1Jkz890IAXUO1xyCB5l++fMVvhgwZMi8jI8NVVFQUDFseAEqkIlkCIaG03is9Pd1SXFxc89it6y+z1uU+4zsqOYMqqiAiIJjCqgkT/4W+i6YL6PiQBl4aLGs9YuXv2mcOW5yenu4qLi4OhrWPeq8IgQgNCEQARLe7lbWk5GDVTZO+GJzlHPMPzWfv5feBooEOiiBoogCCGagxYYKfa4KppunoAsiyCDY7SA7fxryqr+5646tL17jd2QklJfn+KOE0mkB0AYhvikAAMd7mtlb7S+rcHW3OmwasvMSudrshUGfpaJUFImQiCJgKqwkTPzOlVNchQhp+RdNtscpOn7j1jVeXDvys5KDfGx/vdlZXlwSiCaMxAnGFhVKhAYEY39ls8bLfX60DdTk5OQmXDHyqj8XfY4DdktzLZnG29dYK8X4PokkiJkz8PMjD7hRUe6xa4w969/mVivVe66ZVX666dcPevYeqgRibLV7w+6uVKOJQGxCIHnFhXFHEQVOWCNjFeFucXO0/ogE+IBCfTXyrhB4xgboUq6daFmQ9NLOdji6g6+HlY7PdhSwlEyZMcE510GMVBgXESHkyPfK9Ioh6TIKqyY4jSn71ltrqfKoBK2CPt6WJ1f6jCvi0E1geRGsgsY1YH9FWCPW/t4txNpdstbrEsppCDfxa1BQRQhPLDaeSMGHCxDku9tPgs974sk1McbUUA4Ey7ag/EE0cehRZRFsfekMXJraB5SE0IJGG3zf4zSbUJwy9wWeTREyY+InJI4o0hAYk4m9IDNF5HloTvxmWiBxeEKJ+EBthroZD+yPraeBvaHU0JA4haooIocG2TSIxYeLsEYfQwMIQGlgeNCCI6M/qST7rjZHM/wMevP5qR06uvwAAAABJRU5ErkJggg==",
 5: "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",
 6: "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",
 7: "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",
 8: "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",
 9: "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",
 10: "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",
}

EN.update({
    "Правила отстранений": "Ban rules", "Карточка отстранения в OBS": "Ban card in OBS", "для OBS": "for OBS",
    "НАСТРОЙКИ": "SETTINGS", "Язык": "Language", "▶  Показать в OBS": "▶  Show in OBS",
    "Предпросмотр: дизайн, масштаб и прозрачность всей карточки. Точный вид с эффектами и прозрачностью фона покажет кнопка «Показать в OBS».":
        "Preview: design, scale and whole-card opacity. The exact look with effects and background opacity is shown by the \"Show in OBS\" button.",
    "Выбери дизайн": "Pick a design",
    "у %s уже максимальный срок": "%s already has the maximum duration",
    "Отстранения: не подключён Twitch, срок %s не продлён.": "Bans: Twitch not connected, duration of %s not extended.",
    "Отстранения: нет связи с Twitch (%s), срок не продлён.": "Bans: no connection to Twitch (%s), duration not extended.",
    "Отстранения: Twitch не принял продление %s: %s": "Bans: Twitch refused to extend %s: %s",
    "ПРОДЛЕНО: %s ещё на %d мин, всего осталось %d мин (от %s за %s)%s%s": "EXTENDED: %s for %d more min, %d min left in total (from %s for %s)%s%s",
    "Продлит отстранение %s ещё на %d мин%s.": "Will extend the ban of %s by %d more min%s.", "Горизонтально (в ряд)": "Horizontal (in a row)",
    "Вертикально (в столбик)": "Vertical (in a column)", "Сколько показывать сразу": "How many at once", "Прозрачность карточки, %": "Card opacity, %", "Прозрачность фона, %": "Background opacity, %",
    "Впиши текст доната и нажми «Проверить»: программа напишет, что бы произошло, и ничего не отправит. Саму карточку показывает кнопка «Показать в OBS» выше.":
        "Enter a donation text and press \"Check\": the program says what would happen and sends nothing. The card itself is shown by the \"Show in OBS\" button above.", "Показ и эффекты": "Display and effects",
    "Язык изменён, программа перезапустится.": "Language changed, the program will restart.",
})
EN.update({'ЧАТ': 'CHAT', 'Баны': 'Bans', 'Цель донатов': 'Donation goal', 'Новый год': 'New Year', 'Обзор': 'Overview', 'Персонажи': 'Characters', 'Снег': 'Snow', 'Салют': 'Fireworks', 'Подключить к OBS': 'Add to OBS', 'Подключения': 'Connections', 'Настройки': 'Settings', 'Главная': 'Home', 'Плагин выключен. Включите его ползунком слева от названия.': 'The plugin is off. Turn it on with the switch left of the title.', 'Выключен': 'Off', 'Работает': 'Working', 'Подключите площадку донатов': 'Connect a donation service', 'Жду OBS: добавьте источник': 'Waiting for OBS: add the source', 'Нужно войти в Twitch': 'Sign in to Twitch', 'Тестовый режим': 'Test mode', 'Настроить →': 'Settings →', 'Шкала на стриме и ступени цели': 'On-stream bar and goal tiers', 'Снег от чата, персонажи, салют за донат': 'Chat-driven snow, characters, donation fireworks', 'Отстранения в чате за донат': 'Chat timeouts for donations', 'ВКЛЮЧЕНО: %d ИЗ %d': 'ENABLED: %d OF %d', 'Сейчас отстранены: %d': 'Timed out now: %d', '%s из %s': '%s of %s', 'Дворник': 'Janitor', 'Снегоход': 'Snowmobile', 'Папа': 'Dad', 'Мама': 'Mom', 'Сын': 'Son', 'Дочь': 'Daughter', 'Бомж': 'Drifter', 'Позвать': 'Call', 'Когда дворник чистит снег': 'While the janitor clears snow', 'Тайм-аут тому, кто за ним закреплён': 'Time out the chatter assigned to him', 'Писать в чат, что он ушёл чистить снег': 'Post in chat that they left to clear snow', 'По чату': 'By chat', 'Тихо': 'Calm', 'Оживление': 'Lively', 'Пурга': 'Blizzard', 'Сила вручную': 'Manual strength', 'Размер персонажей': 'Character size', 'Персонажи выходят': 'Characters appear', 'раз в %d мин': 'every %d min', 'Насыпать сугробы': 'Add drifts', 'Убрать сугробы': 'Clear drifts', 'Сменить ветер': 'Change wind', 'Растопить снеговика': 'Melt the snowman', 'Канал Twitch': 'Twitch channel', 'Салют на любой донат': 'Fireworks on any donation', 'Проверить салют': 'Test fireworks', 'Два источника в OBS': 'Two sources in OBS', 'Скопировать путь': 'Copy path', 'Язык': 'Language'})
EN.update({'Тайм-аут на выходе': 'Timeout while out', 'Тайм-аут, пока персонаж на экране': 'Timeout while a character is on screen', 'Включается ползунком у каждого персонажа. Действует на того, чей ник закреплён за ним, и снимается, когда персонаж уходит. На салюте тайм-аутов нет.': 'Toggle it on each character. It applies to the viewer pinned to that character and is lifted when the character leaves. No timeouts during fireworks.', 'Писать в чат, что зритель ушёл гулять': 'Say in chat that the viewer went for a walk', 'Салют на донат': 'Fireworks on donation', 'От какой суммы, ₽': 'Minimum amount, ₽', 'Любой': 'Any', 'или своя': 'or custom', 'сумма': 'amount', 'Звуки фейерверков': 'Firework sounds', 'Громкость': 'Volume', 'Звук идёт из браузерного источника. Чтобы управлять им в микшере OBS, включите в свойствах источника snow.html «Управлять звуком через OBS».': 'The sound comes from the browser source. To control it in the OBS mixer, enable "Control audio via OBS" in the snow.html source properties.'})
EN.update({'● Twitch подключён (тот же вход, что для отстранений)': '● Twitch connected (same sign-in as for timeouts)', '● Twitch не подключён: персонажи выйдут без тайм-аута': '● Twitch not connected: characters will come without a timeout', '● Twitch подключён. Чтобы программа писала в чат, войдите ещё раз': '● Twitch connected. Sign in again to let the program post in chat', 'На донат все персонажи выбегают, втыкают ракеты в снег и запускают. Фейерверки рисует верхний слой OBS.': 'On a donation all characters run out, stick rockets in the snow and launch them. The top OBS layer draws the fireworks.', 'как у входа в Twitch': 'same as Twitch sign-in'})
LANG = "ru"
_EN_PATTERNS = []


def _build_patterns():
    for key, value in EN.items():
        if "%" in key:
            rx = re.escape(key)
            rx = re.sub(r"%[0-9]*d", r"(-?\\d+)", rx.replace("%", "%"))
            rx = rx.replace(re.escape("%s"), "(.*?)").replace("%s", "(.*?)")
            try:
                _EN_PATTERNS.append((re.compile("^" + rx + "$", re.S), value))
            except re.error:
                pass


def tr(text):
    """Перевод строки интерфейса (только если выбран английский). Незнакомое остаётся как есть."""
    if LANG != "en" or not isinstance(text, str) or not text:
        return text
    hit = EN.get(text)
    if hit is not None:
        return hit
    for rx, value in _EN_PATTERNS:
        m = rx.match(text)
        if m:
            try:
                return value % tuple(int(g) if re.fullmatch(r"-?\d+", g) and "%d" in value else g for g in m.groups())
            except (TypeError, ValueError):
                return value
    return text


def install_i18n(lang):
    """Включает перевод: подменяет тексты у виджетов customtkinter при создании и изменении."""
    global LANG
    LANG = lang
    if lang != "en":
        return
    _build_patterns()

    def patch(cls, keys):
        original_init, original_conf = cls.__init__, cls.configure

        def init(self, *args, **kw):
            for k in keys:
                if isinstance(kw.get(k), str):
                    kw[k] = tr(kw[k])
            original_init(self, *args, **kw)

        def conf(self, *args, **kw):
            for k in keys:
                if isinstance(kw.get(k), str):
                    kw[k] = tr(kw[k])
            return original_conf(self, *args, **kw)

        cls.__init__, cls.configure = init, conf

    patch(ctk.CTkLabel, ("text",))
    patch(ctk.CTkButton, ("text",))
    patch(ctk.CTkSwitch, ("text",))
    patch(ctk.CTkEntry, ("placeholder_text",))


def read_lang():
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as handle:
            return json.load(handle).get("settings", {}).get("lang", "ru")
    except Exception:
        return "ru"



# ======================= ПРИЛОЖЕНИЕ =======================

class FastScrollFrame(ctk.CTkScrollableFrame):
    """Прокручиваемая область с нормальным шагом колёсика (в Windows у customtkinter это ~20 пикселей за щелчок)."""
    STEP = 110  # пикселей за один щелчок

    def _mouse_wheel_all(self, event):
        if not self._check_if_valid_scroll(event.widget):
            return
        canvas = self._parent_canvas
        if sys.platform.startswith("win"):
            notches = event.delta / 120.0
        elif sys.platform == "darwin":
            notches = event.delta / 4.0
        else:
            notches = 1.0 if getattr(event, "num", 0) == 4 else -1.0
        if self._shift_pressed or canvas.yview() == (0.0, 1.0):
            return
        step = float(canvas.cget("yscrollincrement") or 1)
        units = int(round(-notches * self.STEP / step))
        if units:
            canvas.yview("scroll", units, "units")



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


APP_VERSION = "3.4"
APP_DATE = "24.12.2026"


def system_dpi_scale():
    """Во сколько раз Windows увеличила интерфейс (125% -> 1.25). Вне Windows - 1."""
    if sys.platform.startswith("win"):
        try:
            import ctypes
            return max(1.0, min(3.0, ctypes.windll.user32.GetDpiForSystem() / 96.0))
        except Exception:
            return 1.0
    return 1.0


def font(size, bold=False):
    return ctk.CTkFont(family="Segoe UI", size=size, weight="bold" if bold else "normal")


def status_color(text):
    low = text.lower()
    if low.startswith("подключено"):
        return C["good"]
    if low.startswith("нуж") or low.startswith("не подключено") or low == "...":
        return C["warn"]
    return C["bad"]


def paint_scene(canvas, scene, background, x=0, y=0, anchor="nw"):
    """Рисует сцену со сглаживанием и кладёт на холст картинкой (чтобы не было «лесенки» tkinter)."""
    from PIL import Image, ImageTk
    picture = render_scene_image(scene, 1.0, 3)
    back = Image.new("RGBA", picture.size, background)
    back.alpha_composite(picture)
    canvas._aa_photo = ImageTk.PhotoImage(back.convert("RGB"))
    canvas.delete("all")
    canvas.create_image(x, y, anchor=anchor, image=canvas._aa_photo)


class Ring(tk.Canvas):
    """Круговой индикатор с мягким свечением и переходом цвета от синего к фиолетовому."""

    def __init__(self, master, size=190):
        super().__init__(master, width=size, height=size, bg=C["card"], highlightthickness=0)
        self.size = size
        self._last = None

    def set(self, pct, caption):
        pct = max(0.0, min(1.0, pct))
        key = (round(pct, 4), caption)
        if key == self._last:
            return
        self._last = key
        points = self.winfo_fpixels("1i") / 72.0
        s, thick = self.size, 14
        mid = s / 2.0 - 24 - thick / 2.0 + 7
        mid = (s - 48) / 2.0
        cx = cy = s / 2.0
        items = [_arc(cx, cy, mid, thick, 0, 360, C["line"])]
        total = min(359.9, 360 * pct)
        if pct > 0:
            items.append(_arc(cx, cy, mid, thick + 16, 0, total, C["accent"], 0.10, False, blur=3))
            items.append(_arc(cx, cy, mid, thick + 9, 0, total, C["accent"], 0.20, False, blur=3))
            items.append(_arc(cx, cy, mid, thick + 4, 0, total, C["accent"], 0.34, False, blur=2))
            count = 60
            for i in range(count):
                items.append(_arc(cx, cy, mid, thick, total * i / count, min(total, total * (i + 1) / count + 0.7),
                                  mix(C["accent"], C["accent2"], i / (count - 1))))
        items.append(_text(cx, cy - 8, "%d%%" % round(pct * 100), 28 * points, C["text"], "center", True))
        items.append(_text(cx, cy + 24, caption, 10 * points, C["muted"], "center", False))
        paint_scene(self, {"w": s, "h": s, "font": "Segoe UI", "items": items}, (26, 24, 30, 255))


class Bar(tk.Canvas):
    """Шкала со ступенями: градиентная полоса, метки сумм под ней."""

    def __init__(self, master):
        super().__init__(master, height=92, bg=C["card"], highlightthickness=0)
        self.snap = None
        self._job = None
        self._last = None
        self.bind("<Configure>", lambda event: self.schedule())

    def set(self, snap):
        self.snap = snap
        self.schedule()

    def schedule(self):
        if self._job:
            self.after_cancel(self._job)
        self._job = self.after(30, self.redraw)

    def redraw(self):
        self._job = None
        snap = self.snap
        width = self.winfo_width()
        if not snap or width < 80:
            return
        key = (width, json.dumps(snap, sort_keys=True, default=str))
        if key == self._last:
            return
        self._last = key
        points = self.winfo_fpixels("1i") / 72.0
        left, right, top, bottom = 26, width - 26, 16, 40
        h = bottom - top
        items = [_rrect(left, top, right - left, h, h / 2.0, C["line"])]
        if snap["max"] > 0:
            frac = max(0.0, min(1.0, snap["total"] / snap["max"]))
            fw = (right - left) * frac
            if frac > 0:
                items.append(_rrect(left - 2, top - 4, fw + 4, h + 8, h / 2.0 + 2, C["accent"], 0.22, blur=4))
            items.append(_clip(left, top, right - left, h, h / 2.0))
            items.append(_rrect(left, top, fw, h, 0, g=_hgrad(C["accent"], mix(C["accent"], C["accent2"], max(frac, 0.05)))))
            items.append(_unclip())
            size = 10 * points
            for tier in snap["tiers"]:
                x = left + (right - left) * tier["amount"] / snap["max"]
                if tier["amount"] < snap["max"]:
                    items.append(_rect(x - 1.5, top - 3, 3, h + 6, C["bg"]))
                color = C["good"] if tier["done"] else C["muted"]
                last = tier["amount"] >= snap["max"]
                items.append(_text(right if last else x, bottom + 16 + size * 0.6, fmt(tier["amount"]), size, color,
                                   "right" if last else "center", True))
        paint_scene(self, {"w": width, "h": 92, "font": "Segoe UI", "items": items}, (26, 24, 30, 255))


# ======================= РИСОВАНИЕ СЦЕНЫ В ОКНЕ ПРОГРАММЫ (PILLOW) =======================

_FONT_FILES = []
_FONT_CACHE = {}


def parse_font_entry(name, value, fonts_dir):
    """Запись реестра Windows («Arial Bold (TrueType)» -> файл) в список (имя, путь)."""
    import re
    clean = re.sub(r"\s*\((TrueType|OpenType)\)\s*$", "", name).strip().lower()
    path = value if os.path.isabs(value) else os.path.join(fonts_dir, value)
    return [(part.strip(), path) for part in clean.split(" & ") if part.strip()]


def parse_font_entry(name, value, fonts_dir):
    """Запись реестра Windows («Arial Bold (TrueType)» -> файл) в список (имя, путь)."""
    import re
    clean = re.sub(r"\s*\((TrueType|OpenType)\)\s*$", "", name).strip().lower()
    path = value if os.path.isabs(value) else os.path.join(fonts_dir, value)
    return [(part.strip(), path) for part in clean.split(" & ") if part.strip()]


def _font_index():
    """Имена шрифтов Windows -> файлы."""
    if _FONT_FILES:
        return _FONT_FILES[0]
    index = {}
    fonts_dir = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    try:
        import winreg
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                key = winreg.OpenKey(root, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts")
            except OSError:
                continue
            position = 0
            while True:
                try:
                    name, value, _kind = winreg.EnumValue(key, position)
                except OSError:
                    break
                position += 1
                for part, path in parse_font_entry(name, str(value), fonts_dir):
                    index[part] = path
    except ImportError:
        pass
    # запасной вариант, если реестр не прочитался
    for name, file in (("segoe ui", "segoeui.ttf"), ("segoe ui bold", "segoeuib.ttf"), ("arial", "arial.ttf"),
                       ("arial bold", "arialbd.ttf"), ("tahoma", "tahoma.ttf"), ("verdana", "verdana.ttf")):
        path = os.path.join(fonts_dir, file)
        if name not in index and os.path.exists(path):
            index[name] = path
    _FONT_FILES.append(index)
    return index


def pil_font(family, bold, pixels):
    from PIL import ImageFont
    key = (family, bool(bold), pixels)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    index = _font_index()
    names = [family.lower() + " bold", family.lower()] if bold else [family.lower(), family.lower() + " regular"]
    candidates = [index[n] for n in names if n in index]
    if not candidates and not index:
        try:
            import subprocess
            found = subprocess.run(["fc-match", "-f", "%{file}", family + (":bold" if bold else "")],
                                   capture_output=True, text=True, timeout=5).stdout.strip()
            if found:
                candidates.append(found)
        except Exception:
            pass
    for fallback in ("segoe ui bold" if bold else "segoe ui", "arial bold" if bold else "arial"):
        if fallback in index:
            candidates.append(index[fallback])
    result = None
    for path in candidates:
        try:
            result = ImageFont.truetype(path, pixels)
            break
        except OSError:
            continue
    if result is None:
        try:
            result = ImageFont.load_default(pixels)
        except TypeError:
            result = ImageFont.load_default()
    _FONT_CACHE[key] = result
    return result


def render_scene_image(scene, scale=1.0, supersample=2):
    """Рисует сцену с настоящим сглаживанием: в увеличенном размере, потом уменьшает."""
    import math
    from PIL import Image, ImageChops, ImageDraw, ImageFilter
    k = scale * supersample
    width, height = max(1, int(round(scene["w"] * k))), max(1, int(round(scene["h"] * k)))
    base = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    stack = [base]
    clips = []

    def rgb(color):
        number = int(color[1:], 16)
        return (number >> 16, (number >> 8) & 255, number & 255)

    def rgba(color, alpha):
        return rgb(color) + (int(round(max(0.0, min(1.0, alpha)) * 255)),)

    def composite(box, draw_fn, blur=0):
        """Рисует на маленьком прозрачном слое по рамке box (x0, y0, x1, y1), размывает и кладёт на холст."""
        margin = int(blur * k * 3) + 3
        x0, y0 = max(0, int(box[0]) - margin), max(0, int(box[1]) - margin)
        x1, y1 = min(width, int(box[2]) + margin + 1), min(height, int(box[3]) + margin + 1)
        if x1 <= x0 or y1 <= y0:
            return
        layer = Image.new("RGBA", (x1 - x0, y1 - y0), (0, 0, 0, 0))
        draw_fn(layer, ImageDraw.Draw(layer), -x0, -y0)
        if blur:
            layer = layer.filter(ImageFilter.GaussianBlur(blur * k))
        stack[-1].alpha_composite(layer, (x0, y0))

    def gradient_image(size, spec):
        w, h = size
        vertical = spec["d"] == "v"
        count = h if vertical else w
        c0, c1 = rgb(spec["c"][0]), rgb(spec["c"][1])
        a0, a1 = spec["a"]
        data = []
        for i in range(max(1, count)):
            t = i / max(1, count - 1)
            data.append(tuple(int(round(c0[j] + (c1[j] - c0[j]) * t)) for j in range(3)) +
                        (int(round((a0 + (a1 - a0) * t) * 255)),))
        strip = Image.new("RGBA", (1, count) if vertical else (count, 1))
        strip.putdata(data)
        return strip.resize((w, h), Image.NEAREST)

    for it in scene["items"]:
        kind = it["t"]
        blur = it.get("blur", 0)
        if kind == "clip":
            stack.append(Image.new("RGBA", (width, height), (0, 0, 0, 0)))
            clips.append(it)
        elif kind == "unclip":
            layer = stack.pop()
            c = clips.pop()
            mask = Image.new("L", (width, height), 0)
            cw, ch = c["w"] * k, c["h"] * k
            if cw >= 1:
                ImageDraw.Draw(mask).rounded_rectangle(
                    [c["x"] * k, c["y"] * k, c["x"] * k + cw - 1, c["y"] * k + ch - 1], c["r"] * k, fill=255)
            layer.putalpha(ImageChops.multiply(layer.getchannel("A"), mask))
            stack[-1].alpha_composite(layer)
        elif kind == "rrect":
            x, y, w, h, r = (it[n] * k for n in ("x", "y", "w", "h", "r"))
            if w < 1:
                continue

            def draw_rrect(layer, d, ox, oy, it=it, x=x, y=y, w=w, h=h, r=r):
                box = [x + ox, y + oy, x + ox + w - 1, y + oy + h - 1]
                if it["g"]:
                    size = (int(round(w)), int(round(h)))
                    mask = Image.new("L", size, 0)
                    ImageDraw.Draw(mask).rounded_rectangle([0, 0, size[0] - 1, size[1] - 1], r, fill=255)
                    grad = gradient_image(size, it["g"])
                    grad.putalpha(ImageChops.multiply(grad.getchannel("A"), mask))
                    layer.alpha_composite(grad, (int(round(box[0])), int(round(box[1]))))
                elif it["fill"]:
                    d.rounded_rectangle(box, r, fill=rgba(it["fill"], it["a"]))
                if it["stroke"] and it["sw"]:
                    ring = Image.new("RGBA", layer.size, (0, 0, 0, 0))
                    ImageDraw.Draw(ring).rounded_rectangle(box, r, outline=rgba(it["stroke"], it["sa"]),
                                                           width=max(1, int(round(it["sw"] * k))))
                    layer.alpha_composite(ring)

            composite((x, y, x + w, y + h), draw_rrect, blur)
        elif kind == "rect":
            x, y, w, h = (it[n] * k for n in ("x", "y", "w", "h"))
            if w < 0.5:
                continue
            composite((x, y, x + w, y + h),
                      lambda layer, d, ox, oy, it=it, x=x, y=y, w=w, h=h:
                      d.rectangle([x + ox, y + oy, x + ox + w - 1, y + oy + h - 1], fill=rgba(it["fill"], it["a"])))
        elif kind == "oval":
            cx, cy, r = it["x"] * k, it["y"] * k, it["r"] * k
            if r <= 0:
                continue
            composite((cx - r, cy - r, cx + r, cy + r),
                      lambda layer, d, ox, oy, it=it, cx=cx, cy=cy, r=r:
                      d.ellipse([cx + ox - r, cy + oy - r, cx + ox + r, cy + oy + r], fill=rgba(it["fill"], it["a"])),
                      blur)
        elif kind == "arc":
            if abs(it["a1"] - it["a0"]) < 0.01:
                continue
            cx, cy, mid, thick = it["x"] * k, it["y"] * k, it["r"] * k, it["w"] * k
            outer, inner = mid + thick / 2.0, max(0.0, mid - thick / 2.0)

            def draw_arc(layer, d, ox, oy, it=it, cx=cx, cy=cy, mid=mid, thick=thick, outer=outer, inner=inner):
                steps = max(2, int(abs(it["a1"] - it["a0"]) / 1.2))
                top, bottom = [], []
                for i in range(steps + 1):
                    angle = math.radians(it["a0"] + (it["a1"] - it["a0"]) * i / steps - 90)
                    top.append((cx + ox + outer * math.cos(angle), cy + oy + outer * math.sin(angle)))
                    bottom.append((cx + ox + inner * math.cos(angle), cy + oy + inner * math.sin(angle)))
                fill = rgba(it["color"], it["a"])
                d.polygon(top + bottom[::-1], fill=fill)
                if it["round"]:
                    for deg in (it["a0"], it["a1"]):
                        angle = math.radians(deg - 90)
                        px, py = cx + ox + mid * math.cos(angle), cy + oy + mid * math.sin(angle)
                        d.ellipse([px - thick / 2, py - thick / 2, px + thick / 2, py + thick / 2], fill=fill)

            composite((cx - outer - thick, cy - outer - thick, cx + outer + thick, cy + outer + thick), draw_arc,
                      blur)
        elif kind == "text":
            pixels = max(6, int(round(it["size"] * k)))
            font = pil_font(scene["font"], it["bold"], pixels)
            anchor = {"left": "ls", "center": "ms", "right": "rs"}[it["align"]]
            tx, ty = it["x"] * k, it["y"] * k
            span = font.getlength(it["s"]) if hasattr(font, "getlength") else pixels * len(it["s"])

            def draw_text(layer, d, ox, oy, it=it, tx=tx, ty=ty, font=font, anchor=anchor, shadow=0, glow=False):
                if shadow:
                    d.text((tx + ox + 1.5 * k, ty + oy + 2 * k), it["s"], font=font, fill=(0, 0, 0, 166),
                           anchor=anchor)
                else:
                    d.text((tx + ox, ty + oy), it["s"], font=font,
                           fill=rgba(it["color"], 0.9 if glow else 1.0), anchor=anchor)

            box = (tx - span - pixels, ty - pixels * 1.5, tx + span + pixels, ty + pixels * 1.5)
            if it["fx"] == "shadow":
                composite(box, lambda layer, d, ox, oy: draw_text(layer, d, ox, oy, shadow=1))
            elif it["fx"] == "glow":
                composite(box, lambda layer, d, ox, oy: draw_text(layer, d, ox, oy, glow=True),
                          max(3.0, it["size"] * 0.22))
            composite(box, lambda layer, d, ox, oy: draw_text(layer, d, ox, oy))
    target = (max(1, int(round(scene["w"] * scale))), max(1, int(round(scene["h"] * scale))))
    return base.resize(target, Image.LANCZOS) if supersample != 1 else base


class ScenePreview(tk.Canvas):
    """Предпросмотр шкалы: та же сцена, что в OBS. Рисуется в фоновом потоке, окно не подвисает."""

    def __init__(self, master, height=270):
        tk.Canvas.__init__(self, master, height=height, bg=C["card2"], highlightthickness=0, bd=0)
        self.scene = None
        self._photo = None
        self._job = None
        self._checker = (None, None)
        self._want = None
        self._busy = False
        self._result = None
        self._shown_key = None
        self.bind("<Configure>", lambda event: self.schedule())

    def schedule(self):
        if self._job:
            self.after_cancel(self._job)
        self._job = self.after(40, self.redraw)

    def show(self, scene):
        self.scene = scene
        self.schedule()

    def backdrop(self, cw, ch):
        from PIL import Image, ImageDraw
        if self._checker[0] != (cw, ch):
            tile = Image.new("RGBA", (28, 28), (27, 25, 32, 255))
            draw = ImageDraw.Draw(tile)
            draw.rectangle([14, 0, 27, 13], fill=(34, 31, 39, 255))
            draw.rectangle([0, 14, 13, 27], fill=(34, 31, 39, 255))
            image = Image.new("RGBA", (cw, ch))
            for top in range(0, ch, 28):
                for left in range(0, cw, 28):
                    image.paste(tile, (left, top))
            self._checker = ((cw, ch), image)
        return self._checker[1]

    def redraw(self):
        self._job = None
        cw, ch = self.winfo_width(), self.winfo_height()
        scene = self.scene
        if cw < 40 or ch < 40 or not scene or not self.winfo_ismapped():
            return
        scale = min((cw - 24) / scene["w"], (ch - 24) / scene["h"], 1.25)
        key = (json.dumps(scene, sort_keys=True), round(scale, 3), cw, ch)
        if key == self._shown_key:
            return
        self._want = key + (scene, scale)
        if not self._busy:
            self._busy = True
            threading.Thread(target=self._work, daemon=True).start()
            self.after(20, self._collect)

    def _work(self):
        while True:
            want, self._want = self._want, None
            if want is None:
                break
            key, scene, scale = want[:4], want[4], want[5]
            try:
                picture = render_scene_image(scene, scale, 2)
                self._result = (key, picture, want[2], want[3])
            except Exception:
                self._result = None
        self._busy = False

    def _collect(self):
        result, self._result = self._result, None
        if result is not None:
            from PIL import ImageTk
            key, picture, cw, ch = result
            if (cw, ch) == (self.winfo_width(), self.winfo_height()):
                canvas = self.backdrop(cw, ch).copy()
                canvas.alpha_composite(picture, ((cw - picture.width) // 2, (ch - picture.height) // 2))
                self._photo = ImageTk.PhotoImage(canvas.convert("RGB"))
                self.delete("all")
                self.create_image(0, 0, anchor="nw", image=self._photo)
                self._shown_key = key
        if self._busy or self._want is not None:
            self.after(20, self._collect)
        elif self._result is not None:
            self.after(1, self._collect)


TOOLS = {
    "goal": ("Цель донатов", "goal", [("overview", "Обзор"), ("goals", "Цели"), ("view", "Вид и OBS")]),
    "snow": ("Новый год", "snow", [("cast", "Персонажи"), ("snowfx", "Снег"), ("salute", "Салют"),
                                   ("snowobs", "Подключить к OBS")]),
    "bans": ("Баны", "ban", [("bans", "Правила"), ("bancard", "Карточка в OBS")]),
}


class App:
    def __init__(self, root):
        self.root = root
        root.title("DINIK Tools")
        root.configure(fg_color=C["bg"])

        self.store = Store()
        self.base_dpi = system_dpi_scale()
        self.ui_factor = 1.0
        self.apply_ui_scale(self.store.data["settings"].get("ui_scale", 100), resize=False)
        root.geometry("1180x800")
        root.minsize(760, 560)
        self.goal = Goal(self.store)
        self.providers = {"da": DonationAlerts(self.store), "dx": DonateX(self.store)}
        self.bans = BansManager(self.store)
        self.queue = queue.Queue()
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.status_text = {"da": "...", "dx": "..."}
        self.status_widgets = {"da": [], "dx": []}
        self.selected = None
        self.pages = {}
        self.nav = {}
        self.nav_state = {}
        self.groups = {}
        self.painted = {}
        self.last_tab = {}
        self.tiles = {}
        self.snow_built = False
        self.snow = SnowHub(self.store, self.bans, log=lambda text: self.queue.put(("log", text)))
        self.snow_server_ok = True

        ensure_overlay_html()
        ensure_snow_html(self.snow.d["key"])
        self.build_shell()
        self.build_dashboard()
        self.build_overview()
        self.build_goals()
        self.build_connections()
        self.build_settings()
        self.swatches = {}
        self.view_swatches = {}
        self.v_menus = {}
        self._view_job = None
        self.preview_pct = None
        self.view_built = False
        self.bans_built = False
        self.show_page("home")
        self.refresh_all()
        for key in ("da", "dx"):
            self.set_status(key, self.status_text[key])
        for key in ("da", "dx"):
            threading.Thread(target=self.poll_loop, args=(key,), daemon=True).start()
        root.after(300, self.process_queue)
        root.after(1000, self.bans_tick)
        self.refresh_bans()
        self.snow_server_ok = self.snow.start()
        root.after(1000, self.plugins_tick)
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

    def entry(self, parent, width=200, placeholder="", show=None, value="", justify="left"):
        widget = ctk.CTkEntry(parent, width=width, height=38, corner_radius=10, border_width=1, justify=justify,
                              fg_color=C["card2"], border_color=C["line"], text_color=C["text"],
                              placeholder_text=placeholder, placeholder_text_color=C["muted"],
                              font=font(13), show=show)
        if value:
            widget.insert(0, value)
        return widget

    # ---------- обзор цели ----------

    def build_overview(self):
        page = self.new_page("overview")
        page.grid_columnconfigure(0, weight=3)
        page.grid_columnconfigure(1, weight=2)
        page.grid_rowconfigure(0, weight=0)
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
        tiers_card.grid(row=2, column=0, columnspan=2, sticky="nsew")
        self.label(tiers_card, "Ступени", 14, True).pack(anchor="w", padx=24, pady=(18, 6))
        self.home_tiers = FastScrollFrame(tiers_card, fg_color="transparent", height=150)
        self.home_tiers.pack(fill="both", expand=True, padx=10, pady=(0, 12))


    # ---------- каркас: узкая панель, заголовок с ползунком плагина, вкладки ----------

    def nav_icon(self, name, color, dot=False):
        """Значки меню рисуются кодом, чтобы выглядеть одинаково на любой системе."""
        cache = self.__dict__.setdefault("_icons", {})
        key = (name, color, dot)
        if key not in cache:
            from PIL import Image, ImageDraw
            s = 4
            image = Image.new("RGBA", (32 * s, 28 * s), (0, 0, 0, 0))
            draw = ImageDraw.Draw(image)
            w = int(2 * s)

            def line(*points):
                draw.line([(x * s, y * s) for x, y in points], fill=color, width=w, joint="curve")

            def circle(cx, cy, r):
                draw.ellipse([(cx - r) * s, (cy - r) * s, (cx + r) * s, (cy + r) * s], outline=color, width=w)

            if name == "home":
                line((6, 13), (16, 4), (26, 13))
                line((8, 12), (8, 25), (13, 25), (13, 17), (19, 17), (19, 25), (24, 25), (24, 12))
            elif name == "goal":
                circle(16, 14, 11)
                circle(16, 14, 5)
            elif name == "snow":
                line((16, 2), (16, 26))
                line((5.6, 8), (26.4, 20))
                line((5.6, 20), (26.4, 8))
            elif name == "ban":
                circle(16, 14, 11)
                line((8.5, 6.5), (23.5, 21.5))
            elif name == "plug":
                line((12, 3), (12, 9))
                line((20, 3), (20, 9))
                line((9, 9), (23, 9), (23, 13), (21, 18), (16, 20), (11, 18), (9, 13), (9, 9))
                line((16, 20), (16, 26))
            elif name == "gear":
                import math
                circle(16, 14, 7)
                circle(16, 14, 2.5)
                for i in range(8):
                    a = math.pi * i / 4
                    line((16 + 7 * math.cos(a), 14 + 7 * math.sin(a)), (16 + 11 * math.cos(a), 14 + 11 * math.sin(a)))
            if dot:
                draw.ellipse([26 * s, 0, 32 * s, 6 * s], fill=C["good"])
            cache[key] = ctk.CTkImage(light_image=image, dark_image=image, size=(32, 28))
        return cache[key]

    def nav_button(self, parent, name, icon, title):
        button = ctk.CTkButton(parent, text=tr(title), image=self.nav_icon(icon, C["muted"]), compound="top",
                               width=124, height=62, corner_radius=14, fg_color="transparent",
                               hover_color=C["card2"], text_color=C["muted"], font=font(12),
                               command=lambda: self.open_tool(name) if name in TOOLS else self.show_page(name))
        self.nav[name] = (button, icon)
        return button

    def nav_group(self, parent, key, title, tools):
        box = ctk.CTkFrame(parent, fg_color=C["card"], corner_radius=14, border_width=1, border_color=C["line"])
        box.pack(fill="x", padx=8, pady=(8, 0))
        head = ctk.CTkButton(box, text=title, width=124, height=34, corner_radius=12, fg_color="transparent",
                             hover_color=C["card2"], text_color=C["text"], font=font(12, True),
                             command=lambda: self.toggle_group(key))
        head.pack(padx=4, pady=3)
        body = ctk.CTkFrame(box, fg_color="transparent", width=124, height=1)
        body.pack_propagate(False)
        for tool in tools:
            self.nav_button(body, tool, TOOLS[tool][1], TOOLS[tool][0]).pack(pady=(0, 4))
        group = {"box": box, "head": head, "body": body, "title": title, "tools": tools,
                 "height": 66 * len(tools), "open": False, "job": None}
        self.groups[key] = group
        self.set_group(key, bool(self.store.data["settings"]["nav_open"].get(key, True)), animate=False)

    def set_group(self, key, opened, animate=True):
        group = self.groups[key]
        if group["open"] == opened and animate:
            return
        group["open"] = opened
        group["head"].configure(text="%s  %s" % (group["title"], "▴" if opened else "▾"))
        body = group["body"]
        if group["job"]:
            self.root.after_cancel(group["job"])
            group["job"] = None
        if opened and not body.winfo_manager():
            body.pack(padx=4, pady=(0, 2))
        if not animate:
            body.configure(height=group["height"])
            if not opened:
                body.pack_forget()
            self.paint_nav()
            return
        steps = 9

        def step(i):
            t = i / steps
            t = t * t * (3 - 2 * t)
            body.configure(height=max(1, int(group["height"] * (t if opened else 1 - t))))
            if i < steps:
                group["job"] = self.root.after(16, lambda: step(i + 1))
            else:
                group["job"] = None
                if not opened:
                    body.pack_forget()

        step(1)
        self.paint_nav()

    def toggle_group(self, key):
        opened = not self.groups[key]["open"]
        self.store.data["settings"]["nav_open"] = dict(self.store.data["settings"]["nav_open"], **{key: opened})
        self.store.save()
        self.set_group(key, opened)

    def build_shell(self):
        root = self.root
        root.grid_columnconfigure(1, weight=1)
        root.grid_rowconfigure(0, weight=1)

        side = ctk.CTkFrame(root, width=150, fg_color=C["side"], corner_radius=20, border_width=1,
                            border_color=C["line"])
        side.grid(row=0, column=0, sticky="ns", padx=(12, 6), pady=12)
        side.pack_propagate(False)
        self.label(side, "DINIK", 17, True, C["accent"]).pack(pady=(14, 8))
        bottom = ctk.CTkFrame(side, fg_color="transparent")
        bottom.pack(side="bottom", pady=(0, 10))
        self.nav_button(bottom, "connections", "plug", "Подключения").pack()
        self.nav_button(bottom, "settings", "gear", "Настройки").pack(pady=(4, 0))
        self.nav_button(side, "home", "home", "Главная").pack()
        self.nav_group(side, "obs", "OBS", ["goal", "snow"])
        self.nav_group(side, "chat", tr("ЧАТ"), ["bans"])

        content = ctk.CTkFrame(root, fg_color="transparent")
        content.grid(row=0, column=1, sticky="nsew", padx=(6, 12), pady=12)
        content.grid_columnconfigure(0, weight=1)
        content.grid_rowconfigure(3, weight=1)
        self.content = content

        top = ctk.CTkFrame(content, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=4, pady=(2, 10))
        pills = ctk.CTkFrame(top, fg_color="transparent")
        pills.pack(side="right")
        for key, name in (("da", "DonationAlerts"), ("dx", "DonateX"), ("tw", "Twitch")):
            pill = ctk.CTkFrame(pills, fg_color=C["card"], corner_radius=16, border_width=1,
                                border_color=C["line"], cursor="hand2")
            pill.pack(side="left", padx=(8, 0))
            dot = self.label(pill, "●", 12, False, C["warn"])
            dot.pack(side="left", padx=(12, 4), pady=3)
            text = self.label(pill, name, 12, False, C["muted"])
            text.pack(side="left", padx=(0, 12), pady=3)
            if key == "tw":
                self.tw_dot = dot
            else:
                self.status_widgets[key].append((dot, None))
            target = "bans" if key == "tw" else "connections"
            for widget in (pill, dot, text):
                widget.configure(cursor="hand2")
                widget.bind("<Button-1>", lambda e, n=target: self.show_page(n))
        self.head_switch = ctk.CTkSwitch(top, text="", width=52, switch_width=48, switch_height=26,
                                         progress_color=C["good"], button_color="#ffffff", fg_color=C["line"],
                                         command=lambda: self.set_plugin(self.tool, bool(self.head_switch.get())))
        self.header = self.label(top, "", 24, True)
        self.header.pack(side="left")
        self.head_state = self.label(top, "", 12, False, C["muted"])
        self.head_state.pack(side="left", padx=(12, 0), pady=(6, 0))

        self.tabs = ctk.CTkFrame(content, fg_color="transparent")
        self.tabs.grid(row=1, column=0, sticky="ew", padx=2, pady=(0, 10))
        self.tab_rows = {}
        for tool, (_title, _icon, pages) in TOOLS.items():
            row = ctk.CTkFrame(self.tabs, fg_color="transparent")
            buttons = {}
            for page, title in pages:
                button = ctk.CTkButton(row, text=tr(title), width=110, height=36, corner_radius=12,
                                       fg_color="transparent", hover_color=C["card2"], text_color=C["muted"],
                                       font=font(13, True), command=lambda p=page: self.show_page(p))
                button.pack(side="left", padx=(0, 6))
                buttons[page] = button
            self.tab_rows[tool] = (row, buttons)

        self.off_note = ctk.CTkFrame(content, fg_color=C["card"], corner_radius=12, border_width=1,
                                     border_color=C["warn"])
        self.label(self.off_note, "Плагин выключен. Включите его ползунком слева от названия.", 13, False,
                   C["warn"]).pack(anchor="w", padx=16, pady=7)

    def new_page(self, name, scroll=False):
        page = ctk.CTkFrame(self.content, fg_color="transparent")
        page.grid(row=3, column=0, sticky="nsew")
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(0, weight=1)
        self.pages[name] = page
        if not scroll:
            return page
        inner = FastScrollFrame(page, fg_color="transparent", corner_radius=0,
                                scrollbar_button_color=C["line"],
                                scrollbar_button_hover_color=C["muted"])
        inner.grid(row=0, column=0, sticky="nsew")
        inner.grid_columnconfigure(0, weight=1)
        return inner

    def open_tool(self, tool):
        self.show_page(self.last_tab.get(tool) or TOOLS[tool][2][0][0])

    def show_page(self, name):
        titles = {"home": "Главная", "connections": "Подключения", "settings": "Общие настройки"}
        if name in ("bans", "bancard") and not self.bans_built:
            self.bans_built = True
            self.build_bans()
        if name == "view" and not self.view_built:
            self.view_built = True
            self.build_view()
            self.refresh_scene()
        if name in ("cast", "snowfx", "salute", "snowobs") and not self.snow_built:
            self.snow_built = True
            self.build_snow()
        tool = next((t for t, v in TOOLS.items() if name in [p for p, _ in v[2]]), None)
        self.page, self.tool = name, tool
        for key, page in self.pages.items():
            if key == name:
                page.grid()
            else:
                page.grid_remove()
        for key, (row, buttons) in self.tab_rows.items():
            if key == tool:
                row.pack(fill="x")
                for page, button in buttons.items():
                    button.configure(fg_color="#3a3248" if page == name else "transparent",
                                     text_color="#efe2ff" if page == name else C["muted"])
            else:
                row.pack_forget()
        if tool:
            self.last_tab[tool] = name
            self.tabs.grid()
            self.head_switch.pack(side="left", padx=(0, 12), before=self.header)
            self.header.configure(text=TOOLS[tool][0])
            for group, data in self.groups.items():
                if tool in data["tools"] and not data["open"]:
                    self.set_group(group, True)
        else:
            self.tabs.grid_remove()
            self.head_switch.pack_forget()
            self.header.configure(text=titles[name])
        self.painted = {}
        self.paint_plugins()

    def paint_nav(self):
        if not hasattr(self, "groups") or not hasattr(self, "page"):
            return
        current = self.tool or self.page
        for name, (button, icon) in self.nav.items():
            active = name == current
            dot = name in TOOLS and self.plugin_on(name)
            state = (active, dot)
            if self.nav_state.get(name) != state:
                self.nav_state[name] = state
                button.configure(fg_color="#3a3248" if active else "transparent",
                                 text_color="#efe2ff" if active else C["muted"],
                                 image=self.nav_icon(icon, "#efe2ff" if active else C["muted"], dot))
        for group in self.groups.values():
            hidden_here = not group["open"] and current in group["tools"]
            group["box"].configure(border_color=C["accent2"] if hidden_here else C["line"])

    # ---------- плагины: включить, выключить, состояние ----------

    def plugin_on(self, tool):
        if tool == "bans":
            return bool(self.bans.d["enabled"])
        return bool(self.store.data["plugins"][tool])

    def set_plugin(self, tool, value):
        if tool == "bans":
            self.bans.d["enabled"] = value
            self.store.save()
            self.refresh_bans()
        else:
            self.store.data["plugins"][tool] = value
            self.store.save()
            if tool == "goal":
                self.refresh_scene()
            elif not value:
                self.snow.jobs.put(False)
        self.log("%s: %s" % (TOOLS[tool][0], "плагин включён" if value else "плагин выключен"))
        self.paint_plugins()

    def plugin_status(self, tool):
        """(цвет, текст): что сейчас происходит с плагином."""
        if not self.plugin_on(tool):
            return C["muted"], "Выключен"
        if tool == "goal":
            if any(p.logged_in() for p in self.providers.values()) or \
                    self.store.data["settings"]["dx_token"].strip():
                return C["good"], "Работает"
            return C["warn"], "Подключите площадку донатов"
        if tool == "snow":
            if not self.snow_server_ok:
                return C["bad"], "Порт %d занят: закройте вторую копию" % SNOW_PORT
            if self.snow.connected("snow"):
                return C["good"], "Работает"
            return C["warn"], "Жду OBS: добавьте источник"
        if not self.bans.logged_in():
            return C["warn"], "Нужно войти в Twitch"
        if self.bans.d["dry_run"]:
            return C["warn"], "Тестовый режим"
        return C["good"], "Работает"

    def paint(self, widget, **options):
        """configure только когда значение изменилось: лишние перерисовки заметны."""
        key = str(widget)
        if self.painted.get(key) != options:
            self.painted[key] = options
            widget.configure(**options)

    def paint_switch(self, switch, on):
        if bool(switch.get()) != on:
            switch.select() if on else switch.deselect()

    def paint_plugins(self):
        if not getattr(self, "tiles", None) or not hasattr(self, "page"):
            return
        self.paint(self.count_label, text="ВКЛЮЧЕНО: %d ИЗ %d" % (
            sum(self.plugin_on(t) for t in TOOLS), len(TOOLS)))
        for tool, tile in self.tiles.items():
            color, text = self.plugin_status(tool)
            on = self.plugin_on(tool)
            self.paint_switch(tile["switch"], on)
            self.paint(tile["status"], text="●  " + tr(text), text_color=color)
            self.paint(tile["card"], border_color=mix(C["card"], C["good"], 0.45) if on else C["line"])
        if self.tool:
            color, text = self.plugin_status(self.tool)
            self.paint_switch(self.head_switch, self.plugin_on(self.tool))
            self.paint(self.head_state, text=tr(text), text_color=color)
        else:
            self.paint(self.head_state, text="")
        if self.tool and not self.plugin_on(self.tool):
            self.off_note.grid(row=2, column=0, sticky="ew", padx=2, pady=(0, 10))
        else:
            self.off_note.grid_remove()
        self.paint(self.tw_dot, text_color=C["good"] if self.bans.logged_in() else C["warn"])
        total, tiers = self.store.data["total"], self.goal.tiers()
        symbol = self.store.data["settings"]["symbol"]
        top = tiers[-1]["amount"] if tiers else 0
        self.paint(self.tile_amount, text="%s из %s" % (money(total, symbol), money(top, symbol)) if top
                   else money(total, symbol))
        share = min(1.0, total / top) if top else 0.0
        if self.painted.get("share") != share:
            self.painted["share"] = share
            self.tile_bar.set(share)
        active = sum(1 for e in self.bans.d["active"] if e["end"] > time.time())
        self.paint(self.tile_bans, text="Сейчас отстранены: %d" % active)
        self.paint_nav()

    def plugins_tick(self):
        self.paint_plugins()
        if self.snow_built:
            self.paint_snow()
        self.root.after(1000, self.plugins_tick)

    # ---------- главная: плашки плагинов и журнал ----------

    def build_dashboard(self):
        page = self.new_page("home", scroll=True)
        self.count_label = self.label(page, "", 12, True, C["muted"])
        self.count_label.grid(row=0, column=0, sticky="w", padx=4, pady=(0, 8))
        grid = ctk.CTkFrame(page, fg_color="transparent")
        grid.grid(row=1, column=0, sticky="ew")
        self.tiles = {}
        about = {"goal": "Шкала на стриме и ступени цели", "snow": "Снег от чата, персонажи, салют за донат",
                 "bans": "Отстранения в чате за донат"}
        for tool, (title, icon, _pages) in TOOLS.items():
            card = ctk.CTkFrame(grid, fg_color=C["card"], corner_radius=18, border_width=1,
                                border_color=C["line"], height=232)
            card.pack_propagate(False)
            head = ctk.CTkFrame(card, fg_color="transparent")
            head.pack(fill="x", padx=18, pady=(16, 4))
            badge = ctk.CTkLabel(head, text="", image=self.nav_icon(icon, C["accent"]), width=40, height=40,
                                 fg_color="#3a3248", corner_radius=12)
            badge.pack(side="left")
            name = self.label(head, title, 16, True)
            name.pack(side="left", padx=(10, 0))
            switch = ctk.CTkSwitch(head, text="", width=48, switch_width=44, switch_height=24,
                                   progress_color=C["good"], button_color="#ffffff", fg_color=C["line"])
            switch.configure(command=lambda t=tool, s=switch: self.set_plugin(t, bool(s.get())))
            switch.pack(side="right")
            desc = self.label(card, about[tool], 12, False, C["muted"], wraplength=260, justify="left")
            desc.pack(anchor="w", padx=18, pady=(2, 6))
            foot = ctk.CTkFrame(card, fg_color="transparent")
            foot.pack(side="bottom", fill="x", padx=18, pady=(0, 12))
            status = self.label(foot, "", 12, True, C["muted"], wraplength=190, justify="left")
            status.pack(side="left")
            more = self.label(foot, "Настроить →", 12, True, C["accent"])
            more.pack(side="right")
            extra = ctk.CTkFrame(card, fg_color="transparent")
            extra.pack(fill="x", padx=18)
            clickable = [card, head, badge, name, desc, foot, status, more, extra]
            if tool == "goal":
                self.tile_bar = ctk.CTkProgressBar(extra, height=12, progress_color=C["accent"], fg_color=C["line"])
                self.tile_bar.pack(fill="x", pady=(10, 4))
                self.tile_amount = self.label(extra, "", 12, False, C["muted"])
                self.tile_amount.pack(anchor="w")
                clickable += [self.tile_bar, self.tile_amount]
            elif tool == "snow":
                row = ctk.CTkFrame(extra, fg_color="transparent")
                row.pack(anchor="w", pady=(4, 0))
                clickable.append(row)
                for role in ("janitor", "dad", "mom", "kidA", "sled"):
                    face = ctk.CTkLabel(row, text="", image=self.cast_image(role, 58, 56), height=60)
                    face.pack(side="left", anchor="s", padx=(0, 6))
                    clickable.append(face)
            else:
                self.tile_bans = self.label(extra, "", 12, False, C["muted"])
                self.tile_bans.pack(anchor="w", pady=(14, 0))
                clickable.append(self.tile_bans)
            for widget in clickable:
                widget.configure(cursor="hand2")
                widget.bind("<Button-1>", lambda e, t=tool: self.open_tool(t))
            self.tiles[tool] = {"card": card, "switch": switch, "status": status}
        self.arrange_tiles(grid, [t["card"] for t in self.tiles.values()], 300, 3)

        log_card = self.card(page)
        log_card.grid(row=2, column=0, sticky="nsew", padx=6, pady=(8, 6))
        self.label(log_card, "Журнал событий", 14, True).pack(anchor="w", padx=24, pady=(14, 6))
        self.log_box = ctk.CTkTextbox(log_card, fg_color=C["card2"], text_color=C["muted"], corner_radius=12,
                                      font=font(12), wrap="word", height=300, border_width=0)
        self.log_box.pack(fill="both", expand=True, padx=18, pady=(0, 18))
        self.log_box.configure(state="disabled")

    def arrange_tiles(self, grid, cards, min_width, most):
        """Раскладывает карточки в столько колонок, сколько помещается по ширине."""
        state = {"n": 0}

        def arrange(event=None):
            width = grid.winfo_width() / self.ui_factor
            n = most if width <= 1 else max(1, min(most, int(width // min_width)))
            if n == state["n"]:
                return
            state["n"] = n
            for i in range(most):
                grid.grid_columnconfigure(i, weight=1 if i < n else 0, uniform="tile" if i < n else "")
            for i, card in enumerate(cards):
                card.grid(row=i // n, column=i % n, sticky="nsew", padx=6, pady=6)

        grid.bind("<Configure>", arrange)
        arrange()

    # ---------- Новый год ----------

    def cast_image(self, role, width, height):
        cache = self.__dict__.setdefault("_cast_images", {})
        if (role, width, height) not in cache:
            from PIL import Image
            import io
            image = Image.open(io.BytesIO(base64.b64decode(CAST_ICONS[role]))).convert("RGBA")
            k = min(width / image.width, height / image.height)
            size = (max(1, int(image.width * k)), max(1, int(image.height * k)))
            cache[(role, width, height)] = ctk.CTkImage(light_image=image, dark_image=image, size=size)
        return cache[(role, width, height)]

    def snow_save(self, key, value):
        self.snow.d[key] = value
        self.store.save()

    def snow_switch(self, parent, title, key):
        switch = ctk.CTkSwitch(parent, text=title, font=font(13), text_color=C["text"],
                               progress_color=C["accent"], button_color="#ffffff", fg_color=C["line"],
                               command=lambda: self.snow_save(key, bool(switch.get())))
        if self.snow.d[key]:
            switch.select()
        return switch

    def snow_slider(self, parent, title, low, high, value, caption, command):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=5)
        self.label(row, title, 13, False, C["muted"], width=170, anchor="w").pack(side="left")
        note = self.label(row, caption(value), 12, False, C["muted"], width=90, anchor="e")
        note.pack(side="right")
        slider = ctk.CTkSlider(row, from_=low, to=high, number_of_steps=int(high - low), width=120,
                               progress_color=C["accent"], button_color=C["accent"], fg_color=C["line"])
        slider.set(value)

        def moved(number):
            number = int(round(number))
            note.configure(text=caption(number))
            command(number)

        slider.configure(command=moved)
        slider.pack(side="left", fill="x", expand=True)
        return slider, note

    def build_snow(self):
        d = self.snow.d

        # --- персонажи ---
        page = self.new_page("cast", scroll=True)
        grid = ctk.CTkFrame(page, fg_color="transparent")
        grid.grid(row=0, column=0, sticky="ew")
        cards, self.nick_boxes = [], {}
        for role, title in SNOW_ROLES:
            card = self.card(grid)
            ctk.CTkLabel(card, text="", image=self.cast_image(role, 130, 92), height=96).pack(pady=(10, 0))
            self.label(card, title, 15, True).pack(pady=(2, 6))
            box = ctk.CTkComboBox(card, values=["никто"], height=36, corner_radius=10, border_width=1,
                                  fg_color=C["card2"], border_color=C["line"], button_color=C["line"],
                                  button_hover_color=C["muted"], dropdown_fg_color=C["card"],
                                  dropdown_hover_color=C["line"], text_color=C["text"], font=font(13),
                                  dropdown_font=font(13), command=lambda v, r=role: self.pin_nick(r, v))
            box.pack(fill="x", padx=16)
            box.bind("<Return>", lambda e, r=role: self.pin_nick(r, self.nick_boxes[r].get()))
            box.bind("<FocusOut>", lambda e, r=role: self.pin_nick(r, self.nick_boxes[r].get()))
            box.bind("<FocusIn>", lambda e, b=box: b.set("") if b.get() == "никто" else None)
            self.nick_boxes[role] = box
            switch = ctk.CTkSwitch(card, text="Тайм-аут на выходе", font=font(12), text_color=C["text"],
                                   progress_color=C["accent"], button_color="#ffffff", fg_color=C["line"])
            switch.configure(command=lambda r=role, w=switch: self.set_timeout(r, bool(w.get())))
            if self.snow.timeout_on(role):
                switch.select()
            switch.pack(pady=(10, 0))
            self.button(card, "Позвать", lambda r=role: self.call_role(r), "soft", 110).pack(pady=(10, 14))
            cards.append(card)
        self.arrange_tiles(grid, cards, 210, 4)
        bar = self.card(page)
        bar.grid(row=1, column=0, sticky="ew", padx=6, pady=(6, 12))
        self.label(bar, "Тайм-аут, пока персонаж на экране", 14, True).pack(anchor="w", padx=22, pady=(14, 4))
        self.label(bar, "Включается ползунком у каждого персонажа. Действует на того, чей ник закреплён за ним, "
                   "и снимается, когда персонаж уходит. На салюте тайм-аутов нет.", 12, False, C["muted"],
                   wraplength=640, justify="left").pack(anchor="w", padx=22, pady=(0, 4))
        self.snow_switch(bar, "Писать в чат, что зритель ушёл гулять", "chatmsg").pack(anchor="w", padx=22, pady=5)
        self.snow_twitch = self.label(bar, "", 12, True, C["muted"], wraplength=640, justify="left")
        self.snow_twitch.pack(anchor="w", padx=22, pady=(4, 4))
        self.button(bar, "Войти через Twitch", self.tw_login, "soft", 190).pack(anchor="w", padx=22, pady=(0, 6))
        self.label(bar, "Ник можно выбрать из тех, кто пишет в чате, или вписать. Из чата (вы и модераторы): "
                   "!дворник ник, !снегоход ник, !бомж ник; !дворник - открепляет.", 12, False, C["muted"],
                   wraplength=640, justify="left").pack(anchor="w", padx=22, pady=(0, 14))

        # --- снег ---
        page = self.new_page("snowfx", scroll=True)
        card = self.section(page, 0, 0, "Снег", span=2)
        labels = [tr(title) for _mode, title in SNOW_MODES]
        self.mode_seg = ctk.CTkSegmentedButton(
            card, values=labels, height=38, fg_color=C["card2"], selected_color="#6b4fb0",
            selected_hover_color="#6b4fb0", unselected_color=C["card2"], text_color="#efe2ff", font=font(13, True),
            command=lambda label: self.set_snow_mode(SNOW_MODES[labels.index(label)][0]))
        self.mode_seg.pack(fill="x", padx=22, pady=(4, 8))
        for mode, title in SNOW_MODES:
            if d["mode"] == mode:
                self.mode_seg.set(tr(title))
        level = 12 if d["mode"] == "chat" else int(round(float(d["mode"]) * 100))
        self.strength, self.strength_note = self.snow_slider(
            card, "Сила вручную", 0, 100, level, lambda v: "%d%%" % v,
            lambda v: self.set_snow_mode("%g" % (v / 100.0), slider=True))
        self.snow_slider(card, "Размер персонажей", 50, 160, d["size"], lambda v: "%d%%" % v,
                         lambda v: self.snow_save("size", v))
        self.snow_slider(card, "Персонажи выходят", 1, 15, d["every"], lambda v: tr("раз в %d мин") % v,
                         lambda v: self.snow_save("every", v))
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=(10, 4))
        for text, cmd, width in (("Насыпать сугробы", "drifts", 160), ("Убрать сугробы", "clear", 150),
                                 ("Сменить ветер", "wind", 140), ("Растопить снеговика", "melt", 180)):
            self.button(row, text, lambda c=cmd: self.snow_command(c), "soft", width).pack(
                side="left", padx=(0, 8), pady=4)
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=(6, 18))
        self.label(row, "Канал Twitch", 13, False, C["muted"], width=170, anchor="w").pack(side="left")
        channel = self.entry(row, 260, "как у входа в Twitch", value=d["channel"])
        channel.pack(side="left")

        def set_channel(event=None):
            text = channel.get().strip().lower().rstrip("/").rsplit("/", 1)[-1].lstrip("#@")
            self.snow_save("channel", re.sub(r"[^a-z0-9_]", "", text))

        channel.bind("<Return>", set_channel)
        channel.bind("<FocusOut>", set_channel)

        # --- салют ---
        page = self.new_page("salute", scroll=True)
        card = self.section(page, 0, 0, "Салют", span=2)
        self.label(card, "На донат все персонажи выбегают, втыкают ракеты в снег и запускают. Фейерверки рисует "
                   "верхний слой OBS.", 12, False, C["muted"], wraplength=640, justify="left").pack(
            anchor="w", padx=22, pady=(0, 6))
        self.snow_switch(card, "Салют на донат", "salute").pack(anchor="w", padx=22, pady=6)
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=5)
        self.label(row, "От какой суммы, ₽", 13, False, C["muted"], width=170, anchor="w").pack(side="left")
        self.salute_sums = [(tr("Любой"), 0), ("50", 50), ("100", 100), ("200", 200)]
        self.salute_seg = ctk.CTkSegmentedButton(
            row, values=[title for title, _ in self.salute_sums], height=34, fg_color=C["card2"],
            selected_color="#6b4fb0", selected_hover_color="#6b4fb0", unselected_color=C["card2"],
            text_color="#efe2ff", font=font(13, True),
            command=lambda title: self.set_salute_min(dict(self.salute_sums)[title]))
        self.salute_seg.pack(side="left")
        self.label(row, "или своя", 12, False, C["muted"]).pack(side="left", padx=(14, 8))
        self.salute_own = self.entry(row, 90, "сумма", justify="center")
        self.salute_own.pack(side="left")
        self.salute_own.bind("<Return>", lambda e: self.own_salute_min())
        self.salute_own.bind("<FocusOut>", lambda e: self.own_salute_min())
        self.paint_salute_min()
        self.snow_switch(card, "Звуки фейерверков", "sound").pack(anchor="w", padx=22, pady=(10, 6))
        self.snow_slider(card, "Громкость", 0, 100, d["volume"], lambda v: "%d%%" % v,
                         lambda v: self.snow_save("volume", v))
        self.label(card, "Звук идёт из браузерного источника. Чтобы управлять им в микшере OBS, включите в свойствах "
                   "источника snow.html «Управлять звуком через OBS».", 12, False, C["muted"], wraplength=640,
                   justify="left").pack(anchor="w", padx=22, pady=(2, 6))
        self.button(card, "Проверить салют", self.test_salute, "primary", 190).pack(anchor="w", padx=22,
                                                                                  pady=(6, 18))

        # --- подключение к OBS ---
        page = self.new_page("snowobs", scroll=True)
        card = self.section(page, 0, 0, "Два источника в OBS", span=2)
        self.label(card, "Источники → «+» → Браузер → «Локальный файл». Ширина 1920, высота 1080.", 12, False,
                   C["muted"], wraplength=640, justify="left").pack(anchor="w", padx=22, pady=(0, 6))
        for title, name in (("1. Снег и персонажи: поставить позади захвата браузера", "snow.html"),
                            ("2. Фейерверки: поставить поверх всего", "salute.html")):
            self.label(card, title, 13, True).pack(anchor="w", padx=22, pady=(8, 2))
            path = os.path.join(OVERLAY_DIR, name)
            row = ctk.CTkFrame(card, fg_color="transparent")
            row.pack(fill="x", padx=22, pady=(0, 4))
            self.button(row, "Скопировать путь", lambda p=path: self.copy_text(p), "soft", 170).pack(
                side="right", padx=(12, 0))
            field = self.entry(row, 200, value=path)
            field.configure(state="readonly")
            field.pack(side="left", fill="x", expand=True)
        self.obs_state = self.label(card, "", 13, True, C["muted"], wraplength=640, justify="left")
        self.obs_state.pack(anchor="w", padx=22, pady=(10, 18))
        self.paint_snow()

    def set_snow_mode(self, mode, slider=False):
        self.snow_save("mode", mode)
        if slider:
            for value, title in SNOW_MODES:
                self.mode_seg.set(tr(title) if value == mode else "")
                if value == mode:
                    break
        elif mode != "chat":
            number = int(round(float(mode) * 100))
            self.strength.set(number)
            self.strength_note.configure(text="%d%%" % number)

    def set_salute_min(self, value):
        if value != self.snow.d["salute_min"]:
            self.snow_save("salute_min", value)
            self.log("Салют: на донаты от %g ₽" % value if value else "Салют: на любой донат")
        self.paint_salute_min()

    def own_salute_min(self):
        text = self.salute_own.get().strip().replace(" ", "").replace(",", ".")
        if not text:
            return
        try:
            value = float(text)
        except ValueError:
            return self.paint_salute_min()
        if 0 <= value < 1e9:
            self.set_salute_min(int(value) if value == int(value) else value)

    def paint_salute_min(self):
        low = self.snow.d["salute_min"]
        match = [title for title, value in self.salute_sums if value == low]
        self.salute_seg.set(match[0] if match else "")
        if match:
            if self.salute_own.get():
                self.salute_own.delete(0, "end")
        elif self.salute_own.get() != "%g" % low:
            self.salute_own.delete(0, "end")
            self.salute_own.insert(0, "%g" % low)

    def set_timeout(self, role, value):
        with self.store.lock:
            self.snow.d["timeouts"] = dict(self.snow.d["timeouts"], **{role: value})
        self.store.save()
        self.log("Новый год: %s - тайм-аут %s" % (dict(SNOW_ROLES)[role], "включён" if value else "выключен"))

    def pin_nick(self, role, value):
        value = "" if value.strip() in ("", "никто") else value.strip().lstrip("@")
        if value != self.snow.d["nicks"].get(role, ""):
            self.snow.pin(role, value)
            self.log("Новый год: %s - %s" % (dict(SNOW_ROLES)[role], value or "никто"))
        self.paint_snow(force=role)

    def call_role(self, role):
        self.pin_nick(role, self.nick_boxes[role].get())
        if self.snow_command("call", role=role):
            self.log("Новый год: выходит %s" % dict(SNOW_ROLES)[role].lower())

    def snow_command(self, cmd, **extra):
        if not self.snow.on:
            self.log("Новый год: сначала включите плагин ползунком.")
            return False
        if not self.snow.connected("snow"):
            self.log("Новый год: OBS не отвечает. Добавьте источник snow.html (вкладка «Подключить к OBS»).")
            return False
        self.snow.push(cmd, **extra)
        return True

    def test_salute(self):
        if not self.snow.salute():
            self.log("Новый год: сначала включите плагин ползунком.")
        elif not self.snow.connected("sky"):
            self.log("Салют: не вижу верхний слой salute.html в OBS.")

    def paint_snow(self, force=None):
        focus = str(self.root.focus_get() or "") if self.root.winfo_exists() else ""
        names = sorted(set(self.snow.chatters) | set(self.bans.chat_cache[1]))[:40]
        for role, box in self.nick_boxes.items():
            values = ["никто"] + names
            if list(box.cget("values")) != values:
                box.configure(values=values)
            if role != force and focus.startswith(str(box)):
                continue
            nick = self.snow.d["nicks"].get(role, "") or "никто"
            if box.get() != nick:
                box.set(nick)
            self.paint(box, text_color=C["muted"] if nick == "никто" else C["text"])
        if not self.bans.logged_in():
            self.paint(self.snow_twitch, text="● Twitch не подключён: персонажи выйдут без тайм-аута",
                       text_color=C["warn"])
        elif not self.snow.can_say():
            self.paint(self.snow_twitch, text="● Twitch подключён. Чтобы программа писала в чат, войдите ещё раз",
                       text_color=C["warn"])
        else:
            self.paint(self.snow_twitch, text="● Twitch подключён (тот же вход, что для отстранений)",
                       text_color=C["good"])
        main, sky = self.snow.connected("snow"), self.snow.connected("sky")
        self.paint(self.obs_state, text="OBS: снег %s, фейерверки %s" % (
            "подключён" if main else "не вижу", "подключены" if sky else "не вижу"),
            text_color=C["good"] if main and sky else C["warn"])

    # ---------- цели ----------

    def build_goals(self):
        page = self.new_page("goals")
        page.grid_rowconfigure(0, weight=0)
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
        self.goal_tiers = FastScrollFrame(list_card, fg_color="transparent")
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

    SHAPE_PRESETS = {
        "bar": {"title_pos": "top-left", "current_pos": "top-right", "goal_pos": "top-right",
                "percent_pos": "hidden", "next_pos": "bottom-left", "list_pos": "bottom-left"},
        "ring": {"title_pos": "top-center", "current_pos": "in-center", "goal_pos": "in-center",
                 "percent_pos": "hidden", "next_pos": "bottom-center", "list_pos": "bottom-center"},
    }

    def apply_theme(self, index):
        _name, colors, view_part = THEMES[index]
        settings = self.store.data["settings"]
        settings.update(colors)
        view = settings["view"]
        view.update(view_part)
        view.update(self.SHAPE_PRESETS[view["shape"]])
        self.store.save()
        self.refresh_all()
        self.root.after(0, self.rebuild_view)

    def rebuild_view(self):
        old = self.pages.get("view")
        self.view_built = True
        self.build_view()
        if old is not None:
            old.destroy()
        self.show_page("view")
        self.refresh_all()

    def vset(self, key, value):
        view = self.store.data["settings"]["view"]
        if key == "shape" and value != view["shape"]:
            view.update(self.SHAPE_PRESETS[value])
            labels = dict(POSITIONS)
            for pos_key in self.SHAPE_PRESETS[value]:
                if pos_key in self.v_menus:
                    self.v_menus[pos_key].set(labels[view[pos_key]])
        view[key] = value
        if self._view_job:
            self.root.after_cancel(self._view_job)
        self._view_job = self.root.after(120, self._apply_view)

    def _apply_view(self):
        self._view_job = None
        self.store.save()
        self.refresh_scene()

    LABEL_W = 200
    CTRL_W = 440

    def v_row(self, parent, title):
        """Строка настройки: подпись фиксированной ширины слева, органы управления справа ровной колонкой."""
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=4)
        self.label(row, title, 13, False, C["muted"], width=self.LABEL_W, anchor="w").pack(side="left")
        ctrl = ctk.CTkFrame(row, fg_color="transparent", width=self.CTRL_W, height=40)
        ctrl.pack(side="left")
        ctrl.pack_propagate(False)

        def fit(event):
            wanted = max(140, min(self.CTRL_W, int(event.width / self.ui_factor) - self.LABEL_W - 8))
            if abs(wanted - getattr(ctrl, "_w_last", 0)) > 2:
                ctrl._w_last = wanted
                ctrl.configure(width=wanted)

        row.bind("<Configure>", fit)
        return ctrl

    def v_option(self, parent, title, key, choices):
        choices = [(v, tr(l)) for v, l in choices]
        row = self.v_row(parent, title)
        by_label = {label: value for value, label in choices}
        current = self.store.data["settings"]["view"][key]
        menu = ctk.CTkOptionMenu(row, values=[label for _, label in choices], width=220, height=34,
                                 fg_color=C["card2"], button_color=C["line"], button_hover_color=C["muted"],
                                 dropdown_fg_color=C["card"], dropdown_hover_color=C["line"],
                                 text_color=C["text"], font=font(13), dropdown_font=font(13),
                                 command=lambda label: self.vset(key, by_label[label]))
        menu.set(dict((value, label) for value, label in choices).get(current, choices[0][1]))
        menu.pack(side="left", fill="x", expand=True)
        self.v_menus[key] = menu

    def v_slider(self, parent, title, key, low, high, ext=None):
        """Ползунок плюс поле для ввода числа. В поле можно вписать и больше, чем у ползунка (до ext)."""
        top = ext if ext is not None else high * 4
        row = self.v_row(parent, title)
        view = self.store.data["settings"]["view"]
        box = self.entry(row, 64, value=str(view[key]), justify="center")
        slider = ctk.CTkSlider(row, from_=low, to=high, number_of_steps=high - low, width=120,
                               progress_color=C["accent2"], button_color=C["accent"],
                               button_hover_color=mix(C["accent"], "#ffffff", 0.3), fg_color=C["line"])

        def put(number):
            box.delete(0, "end")
            box.insert(0, str(number))

        def from_slider(value):
            number = int(round(value))
            put(number)
            self.vset(key, number)

        def from_box(event=None):
            try:
                number = int(round(float(box.get().replace(",", ".").strip())))
            except ValueError:
                put(view[key])
                return
            number = max(low, min(top, number))
            put(number)
            slider.set(max(low, min(high, number)))
            self.vset(key, number)

        slider.configure(command=from_slider)
        slider.set(max(low, min(high, view[key])))
        self.add_stepper(row, box, 1, from_box, "right")
        box.pack(side="right")
        slider.pack(side="left", fill="x", expand=True, padx=(0, 12))
        box.bind("<Return>", from_box)
        box.bind("<FocusOut>", from_box)

    def v_switch(self, parent, title, key):
        switch = ctk.CTkSwitch(parent, text=title, font=font(13), text_color=C["text"],
                               progress_color=C["accent"], button_color="#ffffff", fg_color=C["line"],
                               command=lambda: self.vset(key, bool(switch.get())))
        if self.store.data["settings"]["view"][key]:
            switch.select()
        switch.pack(anchor="w", padx=22, pady=6)

    def v_text(self, parent, title, key):
        row = self.v_row(parent, title)
        field = self.entry(row, 220, value=self.store.data["settings"]["view"][key])
        field.pack(side="left", fill="x", expand=True)
        field.bind("<KeyRelease>", lambda event: self.vset(key, field.get()))

    def v_font(self, parent):
        import tkinter.font as tkfont
        row = self.v_row(parent, "Шрифт")
        installed = sorted({name for name in tkfont.families(self.root) if not name.startswith("@")},
                           key=str.lower)
        self.font_names = installed
        self.font_button = ctk.CTkButton(
            row, text=self.store.data["settings"]["view"]["font"], width=220, height=34, anchor="w",
            fg_color=C["card2"], hover_color=C["line"], text_color=C["text"], font=font(13), corner_radius=8,
            command=self.open_font_picker)
        self.font_button.pack(side="left", fill="x", expand=True)

    def open_font_picker(self):
        """Свой список шрифтов: поиск, прокрутка колесом мыши, тёмный стиль."""
        if getattr(self, "font_popup", None) is not None:
            try:
                self.font_popup.destroy()
            except tk.TclError:
                pass
        current = self.store.data["settings"]["view"]["font"]
        popup = tk.Toplevel(self.root)
        self.font_popup = popup
        popup.overrideredirect(True)
        popup.configure(bg=C["line"])
        width, height = 300, 380
        x = self.font_button.winfo_rootx()
        y = self.font_button.winfo_rooty() + self.font_button.winfo_height() + 4
        y = min(y, max(0, self.root.winfo_screenheight() - height - 50))
        popup.geometry("%dx%d+%d+%d" % (width, height, x, y))
        body = tk.Frame(popup, bg=C["card"])
        body.pack(fill="both", expand=True, padx=1, pady=1)
        query = tk.StringVar()
        search = tk.Entry(body, textvariable=query, bg=C["card2"], fg=C["text"], insertbackground=C["text"],
                          relief="flat", highlightthickness=0, font=("Segoe UI", 11))
        search.pack(fill="x", padx=10, pady=(10, 6), ipady=6)
        frame = tk.Frame(body, bg=C["card"])
        frame.pack(fill="both", expand=True, padx=(6, 2), pady=(0, 8))
        bar = ctk.CTkScrollbar(frame, orientation="vertical", width=12, fg_color=C["card"],
                               button_color=C["line"], button_hover_color=C["muted"])
        listbox = tk.Listbox(frame, bg=C["card"], fg=C["text"], selectbackground=C["accent2"],
                             selectforeground="#ffffff", activestyle="none", relief="flat", bd=0,
                             highlightthickness=0, font=("Segoe UI", 11), exportselection=False,
                             yscrollcommand=bar.set)
        bar.configure(command=listbox.yview)
        bar.pack(side="right", fill="y")
        listbox.pack(side="left", fill="both", expand=True)
        shown = []

        def fill(*_):
            text = query.get().strip().lower()
            popular = [name for name in FONT_CHOICES if name in self.font_names and text in name.lower()]
            rest = [name for name in self.font_names if name not in popular and text in name.lower()]
            shown[:] = popular + rest
            listbox.delete(0, "end")
            for name in shown:
                listbox.insert("end", name)
            if current in shown:
                index = shown.index(current)
                listbox.selection_set(index)
                listbox.see(index)

        def close(*_):
            try:
                popup.destroy()
            except tk.TclError:
                pass
            self.font_popup = None

        def choose(*_):
            selection = listbox.curselection()
            if not selection:
                return
            name = shown[selection[0]]
            self.font_button.configure(text=name)
            close()
            self.vset("font", name)

        def wheel(event):
            step = -1 if (getattr(event, "delta", 0) > 0 or getattr(event, "num", 0) == 4) else 1
            listbox.yview_scroll(step * 3, "units")
            return "break"

        for widget in (listbox, search, body, frame):
            widget.bind("<MouseWheel>", wheel)
            widget.bind("<Button-4>", wheel)
            widget.bind("<Button-5>", wheel)
        listbox.bind("<ButtonRelease-1>", choose)
        listbox.bind("<Return>", choose)
        search.bind("<Return>", lambda event: (listbox.selection_set(0) if not listbox.curselection() else None,
                                               choose()))
        search.bind("<Down>", lambda event: (listbox.focus_set(), listbox.selection_set(0)))
        popup.bind("<Escape>", close)
        query.trace_add("write", fill)
        fill()
        popup.update_idletasks()
        search.focus_force()

        def outside(event):
            if self.font_popup is None:
                return
            inside = str(event.widget).startswith(str(popup)) or event.widget is self.font_button
            if not inside:
                close()
                self.root.unbind("<Button-1>", self._font_outside_id)

        self._font_outside_id = self.root.bind("<Button-1>", outside, add="+")

    def effective_color(self, key):
        settings = self.store.data["settings"]
        view = settings["view"]
        if view.get(key):
            return view[key]
        if key == "bar2_color":
            return mix(settings["bar_color"], "#ffffff", 0.38)
        if key == "track_color":
            return mix(settings["bg_color"], settings["text_color"], 0.2)
        if key == "stroke_color":
            return mix(settings["bg_color"], settings["text_color"], 0.45)
        return settings["text_color"]

    def v_color(self, parent, title, key, scope="view"):
        row = self.v_row(parent, title)
        auto = scope == "view"
        start = self.effective_color(key) if auto else self.store.data["settings"][key]
        swatch = ctk.CTkButton(row, text="", width=70, height=32, corner_radius=10, border_width=1,
                               border_color=C["line"], fg_color=start, hover_color=start,
                               command=(lambda k=key: self.pick_view_color(k)) if auto
                               else (lambda k=key: self.pick_color(k)))
        swatch.pack(side="left")
        if auto:
            self.view_swatches[key] = swatch
            self.button(row, "Авто", lambda k=key: self.vset(k, ""), "soft", 70).pack(side="left", padx=(8, 0))
        else:
            self.swatches[key] = swatch

    def pick_view_color(self, key):
        picked = colorchooser.askcolor(color=self.effective_color(key), parent=self.root)
        if picked and picked[1]:
            self.vset(key, picked[1])

    def section(self, parent, row, column, title, hint=None, span=1):
        card = self.card(parent)
        if getattr(parent, "_is_col", False):
            card.pack(fill="x", pady=(0, 12))
        else:
            card.grid(row=row, column=column, columnspan=span, sticky="nsew", pady=(0, 12),
                      padx=(0, 12) if column == 0 and span == 1 else (0, 0))
        self.label(card, title, 15, True).pack(anchor="w", padx=22, pady=(16, 6))
        if hint:
            self.label(card, hint, 12, False, C["muted"], justify="left", wraplength=300).pack(
                anchor="w", padx=22, pady=(0, 6))

        def rewrap(event, c=card):
            wrap = max(180, int(event.width / self.ui_factor) - 50)
            for child in c.winfo_children():
                if isinstance(child, ctk.CTkLabel):
                    try:
                        current = int(child.cget("wraplength"))
                        if current and abs(current - wrap) > 4:
                            child.configure(wraplength=wrap)
                    except Exception:
                        pass

        card.bind("<Configure>", rewrap)
        return card

    def make_pair(self, parent, row):
        """Две независимые колонки карточек. Окно широкое - стоят рядом, узкое - одна под другой."""
        pair = ctk.CTkFrame(parent, fg_color="transparent")
        pair.grid(row=row, column=0, columnspan=2, sticky="ew")
        left = ctk.CTkFrame(pair, fg_color="transparent")
        right = ctk.CTkFrame(pair, fg_color="transparent")
        left._is_col = right._is_col = True
        state = {"n": 0}

        def arrange(event=None):
            n = 2 if pair.winfo_width() / self.ui_factor >= 1100 else 1
            if state["n"] == n:
                return
            state["n"] = n
            if n == 2:
                pair.grid_columnconfigure(0, weight=1, uniform="pair")
                pair.grid_columnconfigure(1, weight=1, uniform="pair")
                left.grid(row=0, column=0, columnspan=1, sticky="new", padx=(0, 8))
                right.grid(row=0, column=1, columnspan=1, sticky="new", padx=(8, 0))
            else:
                pair.grid_columnconfigure(0, weight=1, uniform="")
                pair.grid_columnconfigure(1, weight=0, uniform="")
                left.grid(row=0, column=0, columnspan=2, sticky="new", padx=0)
                right.grid(row=1, column=0, columnspan=2, sticky="new", padx=0)

        pair.bind("<Configure>", arrange)
        arrange()
        return left, right

    def build_view(self):
        page = self.new_page("view")
        page.grid_rowconfigure(0, weight=0)
        page.grid_rowconfigure(1, weight=1)
        self.swatches = {}
        self.view_swatches = {}
        self.v_menus = {}
        self._view_job = None
        self.preview_pct = None

        prev = self.card(page)
        prev.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        head = ctk.CTkFrame(prev, fg_color="transparent")
        head.pack(fill="x", padx=22, pady=(14, 6))
        self.label(head, "Предпросмотр: так шкала выглядит в OBS", 15, True).pack(side="left")
        self.size_label = self.label(head, "", 12, False, C["muted"])
        self.size_label.pack(side="right")
        self.preview = ScenePreview(prev, height=270)
        self.preview.pack(fill="x", padx=14, pady=(0, 8))
        test = ctk.CTkFrame(prev, fg_color="transparent")
        test.pack(fill="x", padx=22, pady=(0, 14))
        self.label(test, "Проба заполнения", 12, False, C["muted"]).pack(side="left")
        self.test_value = self.label(test, "реальные данные", 12, True, width=110, anchor="e")
        self.test_value.pack(side="left", padx=(10, 0))

        def sample(value):
            self.preview_pct = int(round(value))
            self.test_value.configure(text="%d%%" % self.preview_pct)
            if self._view_job:
                self.root.after_cancel(self._view_job)
            self._view_job = self.root.after(60, self._apply_view)

        def real():
            self.preview_pct = None
            self.test_value.configure(text="реальные данные")
            self.refresh_scene()

        slider = ctk.CTkSlider(test, from_=0, to=100, number_of_steps=100, width=300, progress_color=C["accent2"],
                               button_color=C["accent"], fg_color=C["line"], command=sample)
        slider.set(40)
        slider.pack(side="left", padx=12)
        self.button(test, "Реальные данные", real, "soft", 170).pack(side="left")

        scroll = FastScrollFrame(page, fg_color="transparent", corner_radius=0,
                                        scrollbar_button_color=C["line"], scrollbar_button_hover_color=C["muted"])
        scroll.grid(row=1, column=0, sticky="nsew")
        scroll.grid_columnconfigure(0, weight=1, uniform="cols")
        scroll.grid_columnconfigure(1, weight=1, uniform="cols")

        themes_card = self.section(scroll, 0, 0, "Готовые темы", "Один клик настраивает стиль и цвета. "
                                   "Дальше всё можно поправить ниже.", span=2)
        trow = ctk.CTkFrame(themes_card, fg_color="transparent")
        trow.pack(fill="x", padx=22, pady=(0, 16))
        for index, theme in enumerate(THEMES):
            trow.grid_columnconfigure(index, weight=1, uniform="th")
            self.button(trow, tr(theme[0]), lambda i=index: self.apply_theme(i), "soft", 60).grid(
                row=0, column=index, sticky="ew", padx=(0, 8 if index < len(THEMES) - 1 else 0))

        left, right = self.make_pair(scroll, 1)
        form = self.section(left, 1, 0, "Форма и стиль")
        self.v_option(form, "Форма", "shape", SHAPES)
        self.v_option(form, "Стиль", "style", STYLES)
        self.v_slider(form, "Ширина, px", "width", 100, 1400, 4000)
        self.v_slider(form, "Масштаб в OBS, %", "obs_scale", 50, 400, 800)
        self.v_slider(form, "Толщина полосы", "bar_height", 8, 80)
        self.v_slider(form, "Размер круга", "ring_size", 120, 420)
        self.v_slider(form, "Толщина круга", "ring_thickness", 6, 90)
        self.v_slider(form, "Обводка полосы", "bar_stroke", 0, 6, 20)
        self.v_slider(form, "Скругление плашки", "box_radius", 0, 50, 200)
        self.v_slider(form, "Отступ", "padding", 6, 50)
        self.v_slider(form, "Прозрачность фона, %", "bg_alpha", 0, 100, 100)
        self.v_switch(form, "Фон плашки (выключите, чтобы был прозрачный)", "bg_on")
        self.v_switch(form, "Метки ступеней на полосе", "show_ticks")
        ctk.CTkFrame(form, fg_color="transparent", height=10).pack()

        texts = self.section(left, 2, 0, "Шрифты и размеры")
        self.v_font(texts)
        self.v_option(texts, "Эффект текста", "text_fx", TEXT_FX)
        self.v_slider(texts, "Название", "title_size", 10, 90)
        self.v_slider(texts, "Суммы", "amount_size", 10, 90)
        self.v_slider(texts, "Процент", "percent_size", 10, 70)
        self.v_slider(texts, "Следующая цель", "next_size", 10, 60)
        self.v_slider(texts, "Список ступеней", "list_size", 10, 50)
        self.v_slider(texts, "Межстрочный интервал, %", "line_gap_pct", 100, 220, 400)
        self.v_switch(texts, "Название жирным", "title_bold")
        self.v_switch(texts, "Суммы и процент жирным", "amount_bold")
        self.v_switch(texts, "«Следующая цель» жирным", "next_bold")
        ctk.CTkFrame(texts, fg_color="transparent", height=10).pack()

        where = self.section(right, 1, 1, "Что и где показывать",
                             "Если два элемента стоят в одном месте, они пишутся рядом. "
                             "Например, «Накоплено» и «Цель» вместе дают «1 200 / 5 000 ₽». "
                             "В круге «Внутри» значит в центре кольца.")
        self.v_option(where, "Название", "title_pos", POSITIONS)
        self.v_option(where, "Накоплено", "current_pos", POSITIONS)
        self.v_option(where, "Цель (сумма)", "goal_pos", POSITIONS)
        self.v_option(where, "Процент", "percent_pos", POSITIONS)
        self.v_option(where, "Следующая цель", "next_pos", POSITIONS)
        self.v_option(where, "Список ступеней", "list_pos", LIST_POSITIONS)
        self.v_text(where, "Подпись цели", "next_label")
        self.v_text(where, "Когда все цели готовы", "done_text")
        ctk.CTkFrame(where, fg_color="transparent", height=10).pack()

        colors = self.section(right, 2, 1, "Цвета", "«Авто» берёт цвет из основных: текст или подходящий оттенок.")
        self.v_color(colors, "Полоса", "bar_color", "settings")
        self.v_color(colors, "Второй цвет градиента", "bar2_color")
        self.v_color(colors, "Подложка полосы", "track_color")
        self.v_color(colors, "Цвет обводки", "stroke_color")
        self.v_color(colors, "Фон плашки", "bg_color", "settings")
        self.v_color(colors, "Текст", "text_color", "settings")
        self.v_color(colors, "Название", "title_color")
        self.v_color(colors, "Суммы и процент", "amount_color")
        self.v_color(colors, "Следующая цель", "next_color")
        self.v_color(colors, "Список ступеней", "list_color")
        ctk.CTkFrame(colors, fg_color="transparent", height=10).pack()

        obs = self.section(scroll, 2, 0, "Подключение к OBS", span=2)
        self.label(obs, "Источники → «+» → Браузер → поставьте галочку «Локальный файл» и вставьте путь:",
                   12, False, C["muted"]).pack(anchor="w", padx=22, pady=(0, 8))
        path = os.path.join(OVERLAY_DIR, "goal.html")
        row = ctk.CTkFrame(obs, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=(0, 6))
        self.button(row, "Скопировать путь", lambda: self.copy_text(path), "primary", 170).pack(side="right", padx=(14, 0))
        field = self.entry(row, 200, value=path)
        field.configure(state="readonly")
        field.pack(side="left", fill="x", expand=True)
        self.obs_size = self.label(obs, "", 13, True)
        self.obs_size.pack(anchor="w", padx=22, pady=(6, 18))

    def update_preview(self, snapshot):
        if not self.view_built:
            return
        view = self.store.data["settings"]["view"]
        real_scene = snapshot["scene"]
        zoom = real_scene.get("zoom", 1.0)
        shown_w, shown_h = int(round(real_scene["w"] * zoom)), int(round(real_scene["h"] * zoom))
        self.size_label.configure(text="%d × %d px" % (shown_w, shown_h))
        self.obs_size.configure(text="Размер источника в OBS: ширина %d, высота %d" % (shown_w, shown_h))
        sample = dict(snapshot)
        if self.preview_pct is not None and snapshot["max"] > 0:
            total = snapshot["max"] * self.preview_pct / 100.0
            sample["total"] = total
            sample["tiers"] = [dict(t, done=total + 1e-9 >= t["amount"]) for t in snapshot["tiers"]]
        self.preview.show(build_scene(sample, view))
        for key, swatch in self.view_swatches.items():
            color = self.effective_color(key)
            swatch.configure(fg_color=color, hover_color=color)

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

    def refresh_scene(self):
        """Лёгкое обновление: только сцена, файл для OBS и превью (для настроек вида)."""
        snapshot = self.goal.snapshot()
        snapshot["scene"] = build_scene(snapshot, self.store.data["settings"]["view"])
        snapshot["off"] = not self.store.data["plugins"]["goal"]
        write_overlay_state(snapshot)
        self.update_preview(snapshot)
        for key, swatch in self.swatches.items():
            color = self.store.data["settings"][key]
            swatch.configure(fg_color=color, hover_color=color)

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
        snapshot["scene"] = build_scene(snapshot, self.store.data["settings"]["view"])
        snapshot["off"] = not self.store.data["plugins"]["goal"]
        write_overlay_state(snapshot)
        self.update_preview(snapshot)

    def set_status(self, key, text):
        self.status_text[key] = text
        color = status_color(text)
        for dot, note in self.status_widgets[key]:
            dot.configure(text_color=color)
            if note is not None:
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
        top.title(tr(title))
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
        value = ctk.CTkInputDialog(text=tr(prompt), title=tr(title)).get_input()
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
        if self.snow.wants_salute(event["amount"]):
            self.snow.salute(self.store.data["total"] + float(event["amount"] or 0))
        if self.bans.d["enabled"] and event.get("message"):
            threading.Thread(target=self.run_ban_action, args=(event,), daemon=True).start()
        if event["amount"] is None:
            self.log("%s: %s прислал %s %s, но для этой валюты не задан курс. Добавьте её в «rates» файла "
                     "goal_data.json - сумма не засчитана." % (name, event["name"], event["raw_amount"],
                                                               event["currency"]))
            return
        symbol = self.store.data["settings"]["symbol"]
        message = (" «%s»" % event["message"][:60]) if event["message"] else ""
        self.log("%s: %s - %s %s%s" % (name, event["name"], fmt(event["amount"]), symbol, message))
        new_tiers = self.goal.add(event["amount"])
        for tier in new_tiers:
            self.log("ЦЕЛЬ ДОСТИГНУТА: %s (%s %s)" % (tier["name"], fmt(tier["amount"]), symbol))
            self.root.bell()
        self.after_change()

    def run_ban_action(self, event):
        with self.bans.exec_lock:  # донаты обрабатываются по одному, иначе два бана одного ника пройдут сразу
            try:
                action = self.bans.decide(event)
                text = self.bans.execute(action) if action else (
                    "Отстранения: в донате от %s нет команды - «%s»" % (event.get("name", ""), event["message"][:60]))
            except Exception as problem:  # сеть и API не должны ронять программу
                text = "Отстранения: ошибка %s" % problem
        if text:
            self.queue.put(("log", text))
            self.queue.put(("bans",))

    def process_queue(self):
        try:
            while True:
                item = self.queue.get_nowait()
                try:
                    self.handle_queue_item(item)
                except Exception as problem:  # одна ошибка не должна навсегда остановить приём донатов
                    try:
                        self.log("Ошибка обработки (%s): %s" % (item[0], problem))
                    except Exception:
                        pass
        except queue.Empty:
            pass
        self.root.after(300, self.process_queue)

    def handle_queue_item(self, item):
        kind = item[0]
        if kind == "status":
            self.set_status(item[1], item[2])
        elif kind == "donation":
            self.on_donation(item[1], item[2])
        elif kind == "log":
            self.log(item[1])
            self.paint_plugins()
        elif kind == "bans":
            self.refresh_bans()
        elif kind == "testresult":
            good = item[1].startswith(("ОТСТРАНЁН", "ПРОДЛЕНО", "РАЗБАН", "ИММУНИТЕТ"))
            self.test_result.configure(text=item[1], text_color=C["good"] if good else C["warn"])
        elif kind == "nicks":
            if getattr(self, "nick_popup", None) is not None or item[2]:
                self.draw_nicks(item[1], item[2])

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

    def bans_style(self):
        settings = self.store.data["settings"]
        bg = settings["bg_color"]
        number = int(bg[1:], 16)
        d = self.bans.d
        return {"font": settings["view"]["font"], "scale": int(d["scale"]), "mode": d["mode"], "visible": max(1, int(d.get("visible", 3))),
                "design": int(d["design"]), "effect": d["effect"], "interval": max(0.5, float(d["interval"])),
                "dur": min(3.0, max(0.1, float(d["effect_sec"]))), "all": int(d["alpha_all"]), "bg": int(d["alpha_bg"])}

    def bans_tick(self):
        if self.bans.tick():
            self.refresh_bans()
        elif time.time() - getattr(self, "_hb", 0) >= 3:
            self._hb = time.time()
            write_bans_state(self.bans.overlay_state(self.bans_style()))
        if self.bans.needs_refresh() and time.time() > getattr(self, "tw_next_try", 0):
            self.tw_next_try = time.time() + 60
            threading.Thread(target=lambda: (self.bans.ensure_token(), self.queue.put(("bans",))),
                             daemon=True).start()
        self.root.after(1000, self.bans_tick)

    def refresh_bans(self):
        write_bans_state(self.bans.overlay_state(self.bans_style()))
        if self.bans_built:
            self.draw_card_preview()
        if self.bans_built:
            self.fill_bans_list()
            self.fill_immunity_list()
            self.tw_status.configure(text=self.bans.status_text(),
                                     text_color=status_color(self.bans.status_text()))

    def tw_login(self):
        if not self.bans.client_id():
            self.dialog("Нужен Client ID", "Впишите Client ID приложения Twitch в поле ниже.")
            return
        threading.Thread(target=self._tw_login_thread, daemon=True).start()

    def _tw_login_thread(self):
        def show(code, uri):
            self.queue.put(("log", "Открываю браузер: убедитесь, что код %s совпадает, и нажмите «Разрешить»." % code))
            webbrowser.open(uri)

        try:
            result = self.bans.device_login(show)
        except ConnectionError as problem:
            self.queue.put(("log", "Нет связи с Twitch: %s" % problem))
            return
        if result is None:
            self._login_thread(self.bans.auth, "Twitch", TW_PORT)
        elif result:
            self.queue.put(("log", "Twitch подключён, токен будет продлеваться сам."))
            self.wake.set()
        else:
            self.queue.put(("log", "Twitch не принял вход или время вышло. Ответ сайта: %s" % (
                LAST_HTTP_ERROR[0] or "нет ответа")))
        self.queue.put(("bans",))

    def tw_logout(self):
        self.bans.logout()
        self.log("Twitch отключён.")
        self.refresh_bans()

    def manual_release(self, entry_id):
        threading.Thread(target=lambda: (self.queue.put(("log", self.bans.release(entry_id, "вручную"))),
                                         self.queue.put(("bans",))), daemon=True).start()

    def test_bans(self):
        try:
            amount = float(self.test_amount.get().replace(",", ".").replace(" ", ""))
        except ValueError:
            self.log("Проверка: сумма должна быть числом.")
            return
        event = {"message": self.test_message.get(), "amount": amount, "name": "Проверка"}
        was = self.bans.d["enabled"]
        self.bans.d["enabled"] = True
        action = self.bans.decide(event, fetch=False)
        self.bans.d["enabled"] = was
        good = True
        if action is None:
            text, good = "Это обычный донат, команды в нём нет.", False
        elif action["action"] == "skip":
            text, good = "Не сработает: %s." % action["reason"], False
        elif action["action"] == "ban":
            text = "Отстранит %s на %d мин%s." % (action["nick"], action["minutes"],
                                                 " (ограничено максимумом)" if action["capped"] else "")
        elif action["action"] == "extend":
            text = "Продлит отстранение %s ещё на %d мин%s." % (action["nick"], action["minutes"],
                                                               " (ограничено максимумом)" if action["capped"] else "")
        elif action["action"] == "immunity":
            text = "Даст иммунитет %s на %d мин." % (action["nick"], action["minutes"])
        else:
            text = "Разбанит %s." % action["nick"]
        self.test_result.configure(text="Проверка: " + text, text_color=C["good"] if good else C["warn"])
        self.log("Проверка: " + text)

    def run_test(self):
        """Полный тестовый донат: те же шаги, что у настоящего (решение, Twitch, карточка в OBS)."""
        if not self.bans.d["enabled"]:
            self.test_result.configure(text="Сначала включите плагин ползунком слева от названия.",
                                       text_color=C["warn"])
            return
        try:
            amount = float(self.test_amount.get().replace(",", ".").replace(" ", ""))
        except ValueError:
            self.log("Тест: сумма должна быть числом.")
            return
        message = self.test_message.get()
        if not self.bans.d["dry_run"]:
            if not self.dialog("Тест без «тестового режима»",
                               "Тестовый режим выключен: бан реально уйдёт на Twitch. Продолжить?", "Да, провести", "Отмена"):
                return
        self.test_result.configure(text="Тест: выполняю…", text_color=C["muted"])
        event = {"message": message, "amount": amount, "name": "Тест"}

        def work():
            with self.bans.exec_lock:
                try:
                    action = self.bans.decide(event, force=True)
                    text = self.bans.execute(action) if action else "В тексте нет команды (бан / разбан / иммунитет)."
                except Exception as problem:
                    text = "Тест: ошибка %s" % problem
            self.queue.put(("testresult", text))
            self.queue.put(("log", "Тест: " + text))
            self.queue.put(("bans",))

        threading.Thread(target=work, daemon=True).start()

    def show_demo_card(self, several=False):
        parsed = parse_command(self.test_message.get(), split_words(self.bans.d["ban_words"]),
                               split_words(self.bans.d["unban_words"]), True,
                               split_words(self.bans.d["immunity_words"]))
        nick = parsed["nick"] if parsed and "nick" in parsed else "vasya"
        if several:
            for name, seconds in ((nick, 60), ("Petya_77", 45), ("kolyan_the_great", 30)):
                self.bans.demo_card(name, seconds)
            nick = "%s и ещё два ника" % nick
        else:
            self.bans.demo_card(nick)
        self.refresh_bans()
        self.test_result.configure(text="Тестовая карточка: %s показана в OBS на время теста. Если её там нет, "
                                        "проверьте путь к bans.html в OBS (ниже) и размер источника." % nick,
                                   text_color=C["good"])

    def b_save(self, key, value):
        self.bans.d[key] = value
        self.store.save()
        self.refresh_bans()

    def b_option(self, parent, title, key, choices, width=300):
        choices = [(v, tr(l)) for v, l in choices]
        row = self.v_row(parent, title)
        by_label = {label: value for value, label in choices}
        menu = ctk.CTkOptionMenu(row, values=[label for _v, label in choices], width=width, height=34,
                                 fg_color=C["card2"], button_color=C["line"], button_hover_color=C["muted"],
                                 dropdown_fg_color=C["card"], dropdown_hover_color=C["line"],
                                 text_color=C["text"], font=font(13), dropdown_font=font(13),
                                 command=lambda label: self.b_save(key, by_label[label]))
        current = self.bans.d[key]
        menu.set(next((label for value, label in choices if value == current), choices[0][1]))
        menu.pack(side="left", fill="x", expand=True)

    def add_stepper(self, row, box, step, commit, side="left"):
        """Две маленькие стрелки ▲▼ рядом с полем числа: прибавить / убавить на шаг."""
        frame = ctk.CTkFrame(row, fg_color="transparent")
        frame.pack(side=side, padx=(4, 0))

        def bump(sign):
            try:
                cur = float(box.get().replace(",", ".").strip())
            except ValueError:
                cur = 0.0
            text = "%g" % round(cur + sign * step, 3)
            box.delete(0, "end")
            box.insert(0, text)
            commit()

        for sign, glyph in ((1, "▲"), (-1, "▼")):
            ctk.CTkButton(frame, text=glyph, width=26, height=17, corner_radius=5, font=font(8),
                          fg_color=C["card2"], hover_color=C["line"], text_color=C["muted"], border_width=0,
                          command=lambda sg=sign: bump(sg)).pack(pady=1)

    def b_num(self, parent, title, key, low, high, step=1, top=None, slider=True):
        """Число: ползунок + поле + стрелки. Сохраняет с небольшой задержкой, чтобы не писать файл на каждый пиксель."""
        row = self.v_row(parent, title)
        top = top if top is not None else high
        is_float = isinstance(step, float)
        text_of = lambda n: "%g" % round(n, 2)
        box = self.entry(row, 64, value=text_of(self.bans.d[key]), justify="center")
        jobs = self.__dict__.setdefault("_slider_jobs", {})
        holder = {}

        def save(number):
            if key in jobs:
                self.root.after_cancel(jobs[key])
            jobs[key] = self.root.after(250, lambda: self.b_save(key, number))

        def set_n(number):
            number = max(low, min(top, number))
            number = round(number, 2) if is_float else int(round(number))
            box.delete(0, "end")
            box.insert(0, text_of(number))
            if "sl" in holder:
                holder["sl"].set(max(low, min(high, number)))
            save(number)

        def from_box(event=None):
            try:
                number = float(box.get().replace(",", ".").strip())
            except ValueError:
                number = self.bans.d[key]
            set_n(number)

        if slider:
            steps = max(1, int(round((high - low) / float(step))))
            sl = ctk.CTkSlider(row, from_=low, to=high, number_of_steps=steps, width=200,
                               progress_color=C["accent2"], button_color=C["accent"],
                               button_hover_color=mix(C["accent"], "#ffffff", 0.3), fg_color=C["line"],
                               command=lambda v: set_n(low + round((v - low) / float(step)) * step))
            sl.set(max(low, min(high, self.bans.d[key])))
            holder["sl"] = sl
        self.add_stepper(row, box, step, from_box, "right")
        box.pack(side="right")
        if slider:
            holder["sl"].pack(side="left", fill="x", expand=True, padx=(0, 12))
        box.bind("<Return>", from_box)
        box.bind("<FocusOut>", from_box)

    def b_slider(self, parent, title, key, low, high):
        self.b_num(parent, title, key, low, high, 1)


    def b_switch(self, parent, title, key):
        switch = ctk.CTkSwitch(parent, text=title, font=font(13), text_color=C["text"],
                               progress_color=C["accent"], button_color="#ffffff", fg_color=C["line"],
                               command=lambda: self.b_save(key, bool(switch.get())))
        if self.bans.d[key]:
            switch.select()
        switch.pack(anchor="w", padx=22, pady=6)

    def b_field(self, parent, title, key, kind="text", width=220, step=1):
        row = self.v_row(parent, title)
        field = self.entry(row, 64 if kind in ("int", "float") else width, value=str(self.bans.d[key]),
                           justify="center" if kind in ("int", "float") else "left")

        def commit(event=None):
            text = field.get().strip()
            if kind == "text":
                self.b_save(key, text)
                return
            try:
                number = float(text.replace(",", ".")) if kind == "float" else int(float(text.replace(",", ".")))
            except ValueError:
                field.delete(0, "end")
                field.insert(0, str(self.bans.d[key]))
                return
            number = max(1, number)
            field.delete(0, "end")
            field.insert(0, str(number))
            self.b_save(key, number)

        field.bind("<Return>", commit)
        field.bind("<FocusOut>", commit)
        if kind in ("int", "float"):
            self.add_stepper(row, field, step, commit, "right")
            field.pack(side="right")
        else:
            field.pack(side="left", fill="x", expand=True)
        return field, row

    # ----- ники из чата: подсказки при вводе и список «Из чата» -----

    def protected_row(self, parent):
        field, row = self.b_field(parent, "Нельзя отстранять", "protected", "text", 240)
        self.button(parent, "Выбрать из чата", lambda: self.show_nicks(field, True), "soft", 170).pack(
            anchor="w", padx=22, pady=(2, 4))
        field.bind("<KeyRelease>", lambda e: self.show_nicks(field, False) if e.keysym not in (
            "Return", "Escape", "Tab") else self.close_nicks(), add="+")
        field.bind("<Escape>", lambda e: self.close_nicks(), add="+")
        self.nicks_fetching = False

    def close_nicks(self):
        popup = getattr(self, "nick_popup", None)
        if popup is not None:
            try:
                popup.destroy()
            except tk.TclError:
                pass
        self.nick_popup = None

    def show_nicks(self, field, full):
        text = field.get()
        typed = text.rsplit(",", 1)[-1].strip()
        if not full and len(typed.lstrip("@")) < 1:
            self.close_nicks()
            return
        names, note = self.bans.chat_cache[1], self.bans.chat_cache[2]
        stale = full or time.time() - self.bans.chat_cache[0] > 20
        if stale and not self.nicks_fetching:
            self.nicks_fetching = True

            def work():
                try:
                    self.bans.chatters_info(force=True)
                finally:
                    self.nicks_fetching = False
                    self.queue.put(("nicks", field, full))

            threading.Thread(target=work, daemon=True).start()
        self.draw_nicks(field, full, names, note)

    def draw_nicks(self, field, full, names=None, note=None):
        if names is None:
            names, note = self.bans.chat_cache[1], self.bans.chat_cache[2]
        typed = "" if full else field.get().rsplit(",", 1)[-1].strip()
        items = self.bans.suggestions(names, typed)[:60 if full else 8]
        self.close_nicks()
        if not items and (not full and not typed or (not full and not note)):
            return
        popup = tk.Toplevel(self.root)
        self.nick_popup = popup
        popup.overrideredirect(True)
        popup.configure(bg=C["line"])
        body = tk.Frame(popup, bg=C["card"])
        body.pack(fill="both", expand=True, padx=1, pady=1)
        rows = min(max(len(items), 1), 9)
        if items:
            frame = tk.Frame(body, bg=C["card"])
            frame.pack(fill="both", expand=True, padx=(4, 2), pady=4)
            bar = ctk.CTkScrollbar(frame, orientation="vertical", width=12, fg_color=C["card"],
                                   button_color=C["line"], button_hover_color=C["muted"])
            listbox = tk.Listbox(frame, bg=C["card"], fg=C["text"], selectbackground=C["accent2"],
                                 selectforeground="#ffffff", activestyle="none", relief="flat", bd=0,
                                 highlightthickness=0, font=("Segoe UI", 11), exportselection=False,
                                 height=rows, yscrollcommand=bar.set)
            bar.configure(command=listbox.yview)
            if len(items) > rows:
                bar.pack(side="right", fill="y")
            listbox.pack(side="left", fill="both", expand=True)
            for name in items:
                listbox.insert("end", " " + name)

            def pick(event):
                index = listbox.nearest(event.y)
                if 0 <= index < len(items):
                    self.pick_nick(field, items[index], full)
                return "break"

            def wheel(event):
                step = -1 if (getattr(event, "delta", 0) > 0 or getattr(event, "num", 0) == 4) else 1
                listbox.yview_scroll(step * 3, "units")
                return "break"

            listbox.bind("<ButtonPress-1>", pick)
            for name in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                listbox.bind(name, wheel)
        else:
            tk.Label(body, text=note or "Никого не нашлось.", bg=C["card"], fg=C["muted"], font=("Segoe UI", 10),
                     wraplength=250, justify="left").pack(padx=10, pady=8)
        x = field.winfo_rootx()
        y = field.winfo_rooty() + field.winfo_height() + 2
        popup.update_idletasks()
        height = popup.winfo_reqheight()
        y = min(y, max(0, self.root.winfo_screenheight() - height - 50))
        popup.geometry("%dx%d+%d+%d" % (max(260, field.winfo_width()), height, x, y))
        if not getattr(self, "nick_click_bound", False):
            self.nick_click_bound = True
            self.root.bind("<Button-1>", self.nick_outside_click, add="+")

    def nick_outside_click(self, event):
        popup = getattr(self, "nick_popup", None)
        if popup is None:
            return
        try:
            if str(event.widget).startswith(str(popup)):
                return
        except tk.TclError:
            pass
        self.close_nicks()

    def pick_nick(self, field, nick, full):
        parts = [w.strip() for w in field.get().split(",")]
        if parts and parts[-1] and (not full or nick.startswith(parts[-1].lstrip("@").lower())):
            parts = parts[:-1]
        parts = [w for w in parts if w]
        parts.append(nick)
        text = ", ".join(parts)
        field.delete(0, "end")
        field.insert(0, text)
        self.b_save("protected", text)
        if full:
            self.draw_nicks(field, True)
        else:
            self.close_nicks()

    def fill_immunity_list(self):
        for child in self.imm_list.winfo_children():
            child.destroy()
        items = [e for e in self.bans.d["immunity"] if e["end"] > time.time()]
        if not items:
            self.label(self.imm_list, "Сейчас ни у кого нет иммунитета.", 13, False, C["muted"]).pack(anchor="w")
            return
        for entry in items:
            row = ctk.CTkFrame(self.imm_list, fg_color="transparent")
            row.pack(fill="x", pady=3)
            self.label(row, "%s   ·   до %s   ·   заплатил %s (%s)" % (
                entry["name"], time.strftime("%H:%M", time.localtime(entry["end"])), fmt(entry["paid"]),
                entry["donor"]), 13).pack(side="left")
            self.button(row, "Снять", lambda i=entry["id"]: (self.bans.remove_immunity(i), self.refresh_bans()),
                        "danger", 90).pack(side="right")

    # ----- окно со списками слов -----

    WORD_LISTS = [("ban_words", "Бан", BAN_WORDS_DEFAULT), ("unban_words", "Разбан", UNBAN_WORDS_DEFAULT),
                  ("immunity_words", "Иммунитет", IMMUNITY_WORDS_DEFAULT)]

    def words_caption(self):
        d = self.bans.d
        return "Список слов:  бан %d  /  разбан %d  /  иммунитет %d" % tuple(
            len(split_words(d[k])) for k, _t, _x in self.WORD_LISTS)

    def open_words_window(self):
        top = getattr(self, "words_top", None)
        if top is not None:
            try:
                top.lift()
                top.focus_force()
                return
            except tk.TclError:
                pass
        top = ctk.CTkToplevel(self.root)
        self.words_top = top
        top.title("Слова команд")
        top.configure(fg_color=C["card"])
        top.geometry("820x560")
        top.minsize(700, 420)
        top.transient(self.root)
        self.label(top, "Слова команд в сообщении доната", 17, True).pack(anchor="w", padx=24, pady=(20, 2))
        self.label(top, "Команда срабатывает, если слово стоит целиком, а после него идёт ник: «забань vasya». "
                   "Регистр не важен.", 12, False, C["muted"], wraplength=760, justify="left").pack(
            anchor="w", padx=24, pady=(0, 10))
        columns = ctk.CTkFrame(top, fg_color="transparent")
        columns.pack(fill="both", expand=True, padx=16, pady=(0, 16))
        for index in range(3):
            columns.grid_columnconfigure(index, weight=1, uniform="w")
        columns.grid_rowconfigure(0, weight=1)
        for index, (key, title, default) in enumerate(self.WORD_LISTS):
            self.words_column(columns, index, key, title, default)

        def closed():
            self.words_top = None
            top.destroy()

        top.protocol("WM_DELETE_WINDOW", closed)
        top.after(200, lambda: (top.lift(), top.focus_force()))

    def words_column(self, parent, index, key, title, default):
        card = ctk.CTkFrame(parent, fg_color=C["card2"], corner_radius=12)
        card.grid(row=0, column=index, sticky="nsew", padx=6)
        self.label(card, title, 15, True).pack(anchor="w", padx=14, pady=(12, 6))
        holder = FastScrollFrame(card, fg_color="transparent", corner_radius=0,
                                        scrollbar_button_color=C["line"], scrollbar_button_hover_color=C["muted"])
        holder.pack(fill="both", expand=True, padx=4)

        def words():
            return split_words(self.bans.d[key])

        def save(items):
            self.b_save(key, ", ".join(items))
            self.words_button.configure(text=self.words_caption())
            draw()

        def remove(word):
            save([w for w in words() if w != word])

        def draw():
            for child in holder.winfo_children():
                child.destroy()
            for word in words():
                row = ctk.CTkFrame(holder, fg_color="transparent")
                row.pack(fill="x", pady=1)
                self.label(row, word, 13).pack(side="left", padx=(8, 0))
                ctk.CTkButton(row, text="✕", width=28, height=24, fg_color="transparent", hover_color=C["line"],
                              text_color=C["muted"], font=font(12),
                              command=lambda w=word: remove(w)).pack(side="right")

        entry = self.entry(card, 150, placeholder="новое слово")
        entry.pack(fill="x", padx=12, pady=(8, 6))

        def add(event=None):
            word = entry.get().strip().lower().replace("ё", "е")
            entry.delete(0, "end")
            if word and word not in words():
                save(words() + [word])

        entry.bind("<Return>", add)
        self.button(card, "Добавить", add, "soft", 120).pack(anchor="w", padx=12, pady=(0, 4))
        self.button(card, "Вернуть стандартные", lambda: save(split_words(default)), "soft", 190).pack(
            anchor="w", padx=12, pady=(0, 12))
        draw()

    def fill_bans_list(self):
        for child in self.bans_list.winfo_children():
            child.destroy()
        active = self.bans.d["active"]
        if not active:
            self.label(self.bans_list, "Сейчас никто не отстранён.", 13, False, C["muted"]).pack(anchor="w", pady=4)
            return
        for entry in active:
            row = ctk.CTkFrame(self.bans_list, fg_color="transparent")
            row.pack(fill="x", pady=3)
            left = max(0, int(entry["end"] - time.time()))
            self.label(row, "%s   ·   %d:%02d осталось   ·   заплатил %s (%s)" % (
                entry["name"], left // 60, left % 60, fmt(entry["paid"]), entry["donor"]), 13).pack(side="left")
            self.button(row, "Разбанить", lambda i=entry["id"]: self.manual_release(i), "danger", 110).pack(
                side="right")

    def build_bans(self):
        page = self.new_page("bans", scroll=True)
        d = self.bans.d
        page.grid_columnconfigure(0, weight=1)
        left, right = self.make_pair(page, 0)

        tw = self.section(left, 0, 0, "Twitch", "Через него программа отстраняет людей и берёт аватарки. "
                          "Вход нужен один раз: токен продлевается сам. Если не запускать программу около месяца, войдите заново.", span=2)
        self.tw_status = self.label(tw, self.bans.status_text(), 13, True,
                                    status_color(self.bans.status_text()))
        self.tw_status.pack(anchor="w", padx=22, pady=(0, 6))
        self.b_field(tw, "Client ID", "client_id", "text", 420)
        row = ctk.CTkFrame(tw, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=(6, 4))
        self.button(row, "Войти через Twitch", self.tw_login, "primary", 190).pack(side="left")
        self.button(row, "Отключить", self.tw_logout, "danger", 120).pack(side="left", padx=10)
        self.button(row, "Открыть консоль Twitch", lambda: webbrowser.open("https://dev.twitch.tv/console/apps"),
                    "soft", 210).pack(side="left")
        self.label(tw, tr("В приложении Twitch укажите Redirect URL: ") + TW_REDIRECT, 12, False, C["muted"]).pack(
            anchor="w", padx=22, pady=(4, 2))
        redirect_row = ctk.CTkFrame(tw, fg_color="transparent")
        redirect_row.pack(fill="x", padx=22, pady=(0, 16))
        self.button(redirect_row, "Копировать Redirect URL", lambda: self.copy_text(TW_REDIRECT), "soft", 220).pack(
            side="left")

        rules = self.section(right, 1, 0, "Правила")
        self.b_switch(rules, "Тестовый режим (без отправки в Twitch)", "dry_run")
        self.b_field(rules, "₽ за 1 минуту", "rub_per_minute", "float", 120, 10)
        self.b_field(rules, "Максимум, минут", "max_minutes", "int", 120, 5)
        self.b_field(rules, "Разбан дороже в", "unban_factor", "float", 120, 0.5)
        row = self.v_row(rules, "Слова команд")
        self.words_button = self.button(row, self.words_caption(), self.open_words_window, "soft", 380)
        self.words_button.pack(side="left", fill="x", expand=True)
        self.protected_row(rules)
        for key, title, _url, _scope in PROTECT_GROUPS:
            self.b_switch(rules, "Не отстранять " + (title if title == "VIP" else title.lower()), "protect_" + key)
        self.b_switch(rules, "Понимать и похожие формы слов автоматически (побань, забаньте-ка)", "smart_forms")
        self.label(rules, "Слова и ники пишите через запятую. Донат вида «бан ник» отстраняет, «разбан ник» "
                   "возвращает (стоит в N раз дороже суммы, которой отстранили). Группы (модераторы, VIP, "
                   "подписчики) Twitch сообщает сам; если входили раньше, войдите ещё раз, чтобы дать доступ.", 12, False, C["muted"],
                   justify="left", wraplength=520).pack(anchor="w", padx=22, pady=(4, 16))

        imm = self.section(left, 3, 0, "Иммунитет за донат",
                           hint="Донат «иммунитет ник» на нужную сумму защищает ник от отстранений на время. "
                                "Кратная сумма продлевает срок: при цене 500 ₽ донат 1000 ₽ даёт два срока (но не больше максимума).")
        self.b_switch(imm, "Иммунитет включён", "immunity_enabled")
        self.b_field(imm, "Цена, ₽", "immunity_rub", "float", 120, 50)
        self.b_field(imm, "Срок за цену, минут", "immunity_minutes", "int", 120, 5)
        self.b_field(imm, "Максимум, минут", "immunity_max", "int", 120, 10)
        self.imm_list = ctk.CTkFrame(imm, fg_color="transparent")
        self.imm_list.pack(fill="x", padx=22, pady=(8, 16))

        active = self.section(right, 4, 0, "Сейчас отстранены")
        self.bans_list = ctk.CTkFrame(active, fg_color="transparent")
        self.bans_list.pack(fill="x", padx=22, pady=(0, 16))

        page2 = self.new_page("bancard", scroll=True)
        page2.grid_columnconfigure(0, weight=1)
        obs = self.section(page2, 0, 0, "Карточка в OBS", span=2)
        self.label(obs, "Источники → «+» → Браузер → «Локальный файл» и путь (размер источника, например, "
                   "700 × 600):", 12, False, C["muted"]).pack(anchor="w", padx=22, pady=(0, 8))
        path = os.path.join(OVERLAY_DIR, "bans.html")
        row = ctk.CTkFrame(obs, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=(0, 10))
        self.button(row, "Скопировать путь", lambda: self.copy_text(path), "primary", 170).pack(side="right", padx=(14, 0))
        field = self.entry(row, 200, value=path)
        field.configure(state="readonly")
        field.pack(side="left", fill="x", expand=True)

        design = self.section(page2, 1, 0, "Дизайн", span=2)
        body = ctk.CTkFrame(design, fg_color="transparent")
        body.pack(fill="x", padx=18, pady=(0, 16))
        body.grid_columnconfigure(1, weight=1)
        picker = ctk.CTkFrame(body, fg_color="transparent")
        picker.grid(row=0, column=0, sticky="n", padx=(0, 16))
        self.design_tiles = {}
        for i in range(10):
            tile = ctk.CTkLabel(picker, text="", image=self.design_image(i + 1, 150, 66), corner_radius=10,
                                fg_color="#000a24", width=154, height=70)
            tile.grid(row=i // 2, column=i % 2, padx=3, pady=3)
            tile.bind("<Button-1>", lambda e, n=i + 1: self.pick_design(n))
            self.design_tiles[i + 1] = tile
        side = ctk.CTkFrame(body, fg_color="transparent")
        side.grid(row=0, column=1, sticky="new")
        self.card_preview = ctk.CTkLabel(side, text="", fg_color="#000a24", corner_radius=12, width=330, height=170)
        self.card_preview.pack(anchor="w")
        self.label(side, "Предпросмотр: дизайн, масштаб и прозрачность всей карточки. Точный вид с эффектами и "
                   "прозрачностью фона покажет кнопка «Показать в OBS».", 11, False, C["muted"], wraplength=300,
                   justify="left").pack(anchor="w", pady=(6, 6))
        self.button(side, "▶  Показать в OBS", lambda: self.show_demo_card(True), "primary", 190).pack(anchor="w")

        left2, right2 = self.make_pair(page2, 2)
        opts = self.section(right2, 3, 0, "Показ и эффекты")
        check = self.section(left2, 2, 0, "Проверить сообщение", hint=
                             "«Проверить» только пишет, что бы произошло, и ничего не делает. «Провести тест» делает всё по-настоящему: "
                                  "отстранение (в тестовом режиме без Twitch), карточка в OBS и запись в журнале.")
        row = self.v_row(check, "Текст доната")
        self.test_message = self.entry(row, 260, value="бан vasya, за дело")
        self.test_message.pack(side="left", fill="x", expand=True)
        row = self.v_row(check, "Сумма")
        self.test_amount = self.entry(row, 120, value="500")
        self.test_amount.pack(side="right")
        buttons = ctk.CTkFrame(check, fg_color="transparent")
        buttons.pack(anchor="w", padx=22, pady=(8, 4))
        self.button(buttons, "Проверить", self.test_bans, "soft", 140).pack(side="left")
        self.button(buttons, "▶  Провести тест", self.run_test, "primary", 170).pack(side="left", padx=(10, 0))
        self.test_result = self.label(check, "", 13, False, C["muted"], wraplength=640, justify="left")
        self.test_result.pack(anchor="w", padx=22, pady=(2, 16))


        self.b_option(opts, "Показ", "mode", [("rotate", "По одной (сменяют друг друга)"),
                                             ("row", "Горизонтально (в ряд)"),
                                             ("col", "Вертикально (в столбик)")], 340)
        self.b_num(opts, "Сколько показывать сразу", "visible", 1, 10, 1)
        self.b_option(opts, "Эффект смены", "effect", BAN_EFFECTS)
        self.b_num(opts, "Менять каждые, сек", "interval", 0.5, 30, 0.5)
        self.b_num(opts, "Время эффекта, сек", "effect_sec", 0.1, 3, 0.1)
        self.label(opts, "«Менять каждые» - как часто карточка сменяется на следующую. «Время эффекта» - сколько длится сам "
                   "переход: чем меньше, тем быстрее.", 12, False, C["muted"], wraplength=640, justify="left").pack(
            anchor="w", padx=22, pady=(0, 6))
        self.b_slider(opts, "Прозрачность карточки, %", "alpha_all", 10, 100)
        self.b_slider(opts, "Прозрачность фона, %", "alpha_bg", 0, 100)
        self.b_num(opts, "Масштаб карточек, %", "scale", 30, 300, 1, 500)
        ctk.CTkFrame(opts, fg_color="transparent", height=10).pack()
        self.draw_card_preview()
        self.fill_bans_list()
        self.fill_immunity_list()

    def _thumb(self, number):
        cache = self.__dict__.setdefault("_thumb_cache", {})
        if number not in cache:
            from PIL import Image
            import io
            cache[number] = Image.open(io.BytesIO(base64.b64decode(DESIGN_THUMBS[number]))).convert("RGBA")
        return cache[number]

    def design_image(self, number, width, height, scale=None, alpha=1.0):
        """Картинка-превью дизайна на тёмно-синем фоне (как сцена стримера)."""
        from PIL import Image
        thumb = self._thumb(number)
        k = min(width / thumb.width, height / thumb.height)
        if scale is not None:
            k = min(k, scale)
        card = thumb.resize((max(1, int(thumb.width * k)), max(1, int(thumb.height * k))), Image.LANCZOS)
        if alpha < 1.0:
            card.putalpha(card.getchannel("A").point(lambda v: int(v * alpha)))
        bg = Image.new("RGBA", (width, height), (0, 10, 36, 255))
        bg.alpha_composite(card, ((width - card.width) // 2, (height - card.height) // 2))
        return ctk.CTkImage(light_image=bg, dark_image=bg, size=(width, height))

    def pick_design(self, number):
        self.b_save("design", number)

    def draw_card_preview(self):
        if not getattr(self, "card_preview", None):
            return
        d = self.bans.d
        current = int(d.get("design", 3))
        for number, tile in self.design_tiles.items():
            tile.configure(fg_color="#cfb2f5" if number == current else "#000a24")
        image = self.design_image(current, 330, 170, max(0.3, min(2.0, d.get("scale", 100) / 100.0)),
                                  max(0.1, min(1.0, d.get("alpha_all", 100) / 100.0)))
        self.card_preview.configure(image=image)

    def apply_ui_scale(self, percent, resize=True):
        """Размер интерфейса: 100% - как в Windows, больше - крупнее шрифты и элементы."""
        try:
            percent = int(percent)
        except (TypeError, ValueError):
            percent = 100
        factor = self.base_dpi * max(70, min(250, percent)) / 100.0
        old = self.ui_factor
        if abs(factor - old) < 0.001 and not resize:
            return
        ctk.set_widget_scaling(factor)
        ctk.set_window_scaling(factor)
        self.ui_factor = factor
        if resize:
            try:
                root = self.root
                root.update_idletasks()
                width = int(root.winfo_width() * factor / old)
                height = int(root.winfo_height() * factor / old)
                width = min(width, root.winfo_screenwidth() - 40)
                height = min(height, root.winfo_screenheight() - 80)
                tk.Tk.geometry(root, "%dx%d" % (width, height))
            except Exception:
                pass

    def set_ui_scale(self, value):
        try:
            percent = int(str(value).rstrip("%"))
        except ValueError:
            return
        self.store.data["settings"]["ui_scale"] = percent
        self.store.save()
        self.apply_ui_scale(percent)

    def build_settings(self):
        page = self.new_page("settings", scroll=True)
        left, right = self.make_pair(page, 0)
        size = self.section(left, 0, 0, "Размер интерфейса",
                            "Делает крупнее шрифты и элементы всей программы. 100% - как настроено в Windows. "
                            "Блоки внутри окна сами перестраиваются под его ширину: широкое окно - колонки рядом.")
        row = ctk.CTkFrame(size, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=(4, 18))
        values = ["100%", "115%", "130%", "150%", "175%", "200%"]
        current = int(self.store.data["settings"].get("ui_scale", 100))
        seg = ctk.CTkSegmentedButton(row, values=values, command=self.set_ui_scale, height=38,
                                     fg_color=C["card2"], selected_color="#6b4fb0", selected_hover_color="#6b4fb0",
                                     unselected_color=C["card2"], text_color="#efe2ff", font=font(13, True))
        seg.set(min(values, key=lambda v: abs(int(v[:-1]) - current)))
        seg.pack(fill="x")

        speak = self.section(left, 1, 0, "Язык")
        lang = ctk.CTkSegmentedButton(speak, values=["RU", "EN"], command=self.change_lang, height=38,
                                      fg_color=C["card2"], selected_color="#6b4fb0", selected_hover_color="#6b4fb0",
                                      unselected_color=C["card2"], text_color="#efe2ff", font=font(13, True))
        lang.set(LANG.upper())
        lang.pack(fill="x", padx=22, pady=(4, 18))

        about = self.section(right, 0, 0, "О программе")
        self.label(about, "DINIK Tools", 22, True).pack(anchor="w", padx=22, pady=(0, 2))
        self.label(about, "%s %s  (%s %s)" % (tr("Версия"), APP_VERSION, tr("сборка от"), APP_DATE), 14, False,
                   C["accent"]).pack(anchor="w", padx=22, pady=(0, 10))
        self.label(about, "Полезные инструменты для стрима: цель донатов, новогодние снег и персонажи, отстранения за донат.",
                   12, False, C["muted"], justify="left", wraplength=320).pack(anchor="w", padx=22, pady=(0, 8))
        self.label(about, "Разработана dinik при помощи Claude (Anthropic).", 13, False, C["text"], justify="left",
                   wraplength=320).pack(anchor="w", padx=22, pady=(0, 18))

    def change_lang(self, value):
        lang = value.lower()
        if lang == LANG:
            return
        self.store.data["settings"]["lang"] = lang
        self.store.save()
        self.on_close()
        args = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, os.path.abspath(sys.argv[0])]
        import subprocess
        subprocess.Popen(args)

    def copy_text(self, text):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.log("Скопировано: " + text)

    def on_close(self):
        try:
            state = self.bans.overlay_state(self.bans_style())
            state["cards"] = []
            state["ts"] = 0
            write_bans_state(state)
        except Exception:
            pass
        self.snow.stop()
        self.stop.set()
        self.wake.set()
        self.store.save()
        self.root.destroy()


def main():
    if sys.platform.startswith("win"):
        # Окно не должно пересчитывать весь интерфейс при переезде на другой монитор (это и давало лаги):
        # фиксируем масштаб по системе, а Windows сама растянет окно на втором мониторе.
        try:
            import ctypes
            ctk.deactivate_automatic_dpi_awareness()
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    ctk.set_appearance_mode("dark")
    install_i18n(read_lang())
    root = ctk.CTk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
