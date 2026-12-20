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
        if self.data["bans"]["mode"] not in ("rotate", "row"):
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

  .cd { display: flex; align-items: center; gap: 10px; min-width: 250px; max-width: 330px; box-sizing: border-box;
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
  .m-row .cd.in { animation: fIn .4s ease; } .m-row .cd.out { animation: fOut .45s ease forwards; }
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
var shownId = null, lastSwitch = 0, RETURN_MS = 8000, PAD = 14;

function pad(n) { return n < 10 ? "0" + n : "" + n; }
function fmt(ms) {
  var s = Math.max(0, Math.ceil(ms / 1000));
  var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  return (h > 0 ? h + ":" + pad(m) : pad(m)) + ":" + pad(s % 60);
}
function durMs() { return Math.max(100, (style.dur || 0.6) * 1000); }

function applyStyle(st) {
  style = st;
  document.body.className = "e-" + (st.effect || "slideleft") + " m-" + (st.mode === "row" ? "row" : "rotate");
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
  cards = {}; order = []; shownId = null;
}

function measure() {
  if (style.mode === "row") { stage.style.width = ""; stage.style.height = ""; return; }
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
  if (builtDesign && design !== builtDesign) { clearAll(); }
  builtDesign = design;
  applyStyle(state.style);
  var seen = {}, changed = false;
  state.cards.forEach(function (c) {
    seen[c.id] = true;
    if (!cards[c.id]) {
      cards[c.id] = makeCard(c); order.push(c.id); stage.appendChild(cards[c.id].el); changed = true;
      if (style.mode === "row") { cards[c.id].el.classList.add("in"); (function (e) { setTimeout(function () { e.classList.remove("in"); }, 600); })(cards[c.id].el); }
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
  if (style.mode === "row") {
    card.el.classList.add("out");
    setTimeout(finish, 500);
  } else if (shownId === id) {
    shownId = null; lastSwitch = Date.now();
    hideCard(card, finish);
  } else { finish(); }
}

function rotate(now) {
  if (style.mode === "row") { return; }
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
  s.onload = function () { if (window.BANS_STATE) { sync(window.BANS_STATE); tick(); } s.remove(); };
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
TW_SCOPES = [TW_SCOPE, TW_CHAT_SCOPE] + [g[3] for g in PROTECT_GROUPS]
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

    def decide(self, event, fetch=True):
        """None - обычный донат. Иначе словарь с action: ban / unban / skip."""
        d = self.d
        if not d["enabled"]:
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
            if self.find_active(nick):
                return dict(base, action="skip", reason="%s уже отстранён" % nick)
            shield = self.find_immunity(nick)
            if shield:
                return dict(base, action="skip", reason="у %s иммунитет до %s" % (
                    nick, time.strftime("%H:%M", time.localtime(shield["end"]))))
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
        return {"style": style, "cards": cards}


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
        self.bans = BansManager(self.store)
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
        side.grid_rowconfigure(7, weight=1)
        side.grid_columnconfigure(0, weight=1)

        self.label(side, "●  Донат-цель", 19, True).grid(row=0, column=0, sticky="w", padx=22, pady=(26, 2))
        self.label(side, "для OBS", 12, False, C["muted"]).grid(row=1, column=0, sticky="w", padx=44, pady=(0, 22))

        items = (("home", "⌂", "Главная"), ("goals", "◎", "Цели"),
                 ("connections", "⇄", "Подключения"), ("view", "◐", "Вид и OBS"),
                 ("bans", "⛔", "Отстранения"))
        for index, (name, icon, title) in enumerate(items):
            button = ctk.CTkButton(side, text="%s    %s" % (icon, title), anchor="w", height=46, corner_radius=12,
                                   fg_color="transparent", hover_color=C["card2"], text_color=C["muted"],
                                   font=font(15), command=lambda n=name: self.show_page(n))
            button.grid(row=2 + index, column=0, sticky="ew", padx=14, pady=3)
            self.nav[name] = button

        box = ctk.CTkFrame(side, fg_color=C["card"], corner_radius=14, border_width=1, border_color=C["line"])
        box.grid(row=8, column=0, sticky="ew", padx=14, pady=(0, 16))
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
        inner = FastScrollFrame(page, fg_color="transparent", corner_radius=0,
                                       scrollbar_button_color=C["line"],
                                       scrollbar_button_hover_color=C["muted"])
        inner.grid(row=0, column=0, sticky="nsew")
        inner.grid_columnconfigure(0, weight=1)
        return inner

    def show_page(self, name):
        titles = {"home": "Главная", "goals": "Цели", "connections": "Подключения", "view": "Вид и OBS",
                  "bans": "Отстранения за донат"}
        if name == "bans" and not self.bans_built:
            self.bans_built = True
            self.build_bans()
        if name == "view" and not self.view_built:
            self.view_built = True
            self.build_view()
            self.refresh_scene()
        for key, page in self.pages.items():
            if key == name:
                page.grid()
            else:
                page.grid_remove()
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
        tiers_card.grid(row=2, column=0, sticky="nsew", padx=(0, 7))
        self.label(tiers_card, "Ступени", 14, True).pack(anchor="w", padx=24, pady=(18, 6))
        self.home_tiers = FastScrollFrame(tiers_card, fg_color="transparent", height=150)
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

    def v_row(self, parent, title):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=4)
        self.label(row, title, 13, False, C["muted"], width=150, anchor="w").pack(side="left")
        return row

    def v_option(self, parent, title, key, choices):
        row = self.v_row(parent, title)
        by_label = {label: value for value, label in choices}
        current = self.store.data["settings"]["view"][key]
        menu = ctk.CTkOptionMenu(row, values=[label for _, label in choices], width=220, height=34,
                                 fg_color=C["card2"], button_color=C["line"], button_hover_color=C["muted"],
                                 dropdown_fg_color=C["card"], dropdown_hover_color=C["line"],
                                 text_color=C["text"], font=font(13), dropdown_font=font(13),
                                 command=lambda label: self.vset(key, by_label[label]))
        menu.set(dict((value, label) for value, label in choices).get(current, choices[0][1]))
        menu.pack(side="left")
        self.v_menus[key] = menu

    def v_slider(self, parent, title, key, low, high, ext=None):
        """Ползунок плюс поле для ввода числа. В поле можно вписать и больше, чем у ползунка (до ext)."""
        top = ext if ext is not None else high * 4
        row = self.v_row(parent, title)
        view = self.store.data["settings"]["view"]
        box = tk.Entry(row, width=6, justify="center", bg=C["card2"], fg=C["text"], insertbackground=C["text"],
                       relief="flat", highlightthickness=1, highlightbackground=C["line"],
                       highlightcolor=C["accent2"], font=("Segoe UI", 11))
        box.insert(0, str(view[key]))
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
        box.pack(side="right", ipady=3)
        slider.pack(side="left", fill="x", expand=True, padx=(0, 10))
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
        field.pack(side="left")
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
        self.font_button.pack(side="left")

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
        card.grid(row=row, column=column, columnspan=span, sticky="nsew", padx=(0, 12) if column == 0 and span == 1
                  else (0, 0), pady=(0, 12))
        self.label(card, title, 15, True).pack(anchor="w", padx=22, pady=(16, 6))
        if hint:
            hl = self.label(card, hint, 12, False, C["muted"], justify="left", wraplength=300)
            hl.pack(anchor="w", padx=22, pady=(0, 6))
            card.bind("<Configure>", lambda e, w=hl: w.configure(wraplength=max(180, e.width - 50)))
        return card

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
            self.button(trow, theme[0], lambda i=index: self.apply_theme(i), "soft", 60).grid(
                row=0, column=index, sticky="ew", padx=(0, 8 if index < len(THEMES) - 1 else 0))

        form = self.section(scroll, 1, 0, "Форма и стиль")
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

        texts = self.section(scroll, 2, 0, "Шрифты и размеры")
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

        where = self.section(scroll, 1, 1, "Что и где показывать",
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

        colors = self.section(scroll, 2, 1, "Цвета", "«Авто» берёт цвет из основных: текст или подходящий оттенок.")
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

        obs = self.section(scroll, 3, 0, "Подключение к OBS", span=2)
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
        write_overlay_state(snapshot)
        self.update_preview(snapshot)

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
        if self.bans.d["enabled"] and event.get("message"):
            threading.Thread(target=self.run_ban_action, args=(event,), daemon=True).start()
        self.after_change()

    def run_ban_action(self, event):
        with self.bans.exec_lock:  # донаты обрабатываются по одному, иначе два бана одного ника пройдут сразу
            try:
                action = self.bans.decide(event)
                text = self.bans.execute(action) if action else None
            except Exception as problem:  # сеть и API не должны ронять программу
                text = "Отстранения: ошибка %s" % problem
        if text:
            self.queue.put(("log", text))
            self.queue.put(("bans",))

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
                elif kind == "bans":
                    self.refresh_bans()
                elif kind == "nicks":
                    if getattr(self, "nick_popup", None) is not None or item[2]:
                        self.draw_nicks(item[1], item[2])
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

    def bans_style(self):
        settings = self.store.data["settings"]
        bg = settings["bg_color"]
        number = int(bg[1:], 16)
        d = self.bans.d
        return {"font": settings["view"]["font"], "scale": int(d["scale"]), "mode": d["mode"],
                "design": int(d["design"]), "effect": d["effect"], "interval": max(1.0, float(d["interval"])),
                "dur": min(3.0, max(0.1, float(d["effect_sec"]))), "all": int(d["alpha_all"]), "bg": int(d["alpha_bg"])}

    def bans_tick(self):
        if self.bans.tick():
            self.refresh_bans()
        if self.bans.needs_refresh() and time.time() > getattr(self, "tw_next_try", 0):
            self.tw_next_try = time.time() + 60
            threading.Thread(target=lambda: (self.bans.ensure_token(), self.queue.put(("bans",))),
                             daemon=True).start()
        self.root.after(1000, self.bans_tick)

    def refresh_bans(self):
        write_bans_state(self.bans.overlay_state(self.bans_style()))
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
        elif action["action"] == "immunity":
            text = "Даст иммунитет %s на %d мин." % (action["nick"], action["minutes"])
        else:
            text = "Разбанит %s." % action["nick"]
        self.test_result.configure(text="Проверка: " + text, text_color=C["good"] if good else C["warn"])
        self.log("Проверка: " + text)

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
        row = self.v_row(parent, title)
        by_label = {label: value for value, label in choices}
        menu = ctk.CTkOptionMenu(row, values=[label for _v, label in choices], width=width, height=34,
                                 fg_color=C["card2"], button_color=C["line"], button_hover_color=C["muted"],
                                 dropdown_fg_color=C["card"], dropdown_hover_color=C["line"],
                                 text_color=C["text"], font=font(13), dropdown_font=font(13),
                                 command=lambda label: self.b_save(key, by_label[label]))
        current = self.bans.d[key]
        menu.set(next((label for value, label in choices if value == current), choices[0][1]))
        menu.pack(side="left")

    def b_slider(self, parent, title, key, low, high):
        """Ползунок плюс поле с числом; сохраняет с небольшой задержкой, чтобы не писать файл на каждый пиксель."""
        row = self.v_row(parent, title)
        box = self.entry(row, 64, value=str(self.bans.d[key]))
        slider = ctk.CTkSlider(row, from_=low, to=high, number_of_steps=high - low, width=220,
                               progress_color=C["accent2"], button_color=C["accent"],
                               button_hover_color=mix(C["accent"], "#ffffff", 0.3), fg_color=C["line"])
        slider.set(self.bans.d[key])
        jobs = self.__dict__.setdefault("_slider_jobs", {})

        def save(number):
            if key in jobs:
                self.root.after_cancel(jobs[key])
            jobs[key] = self.root.after(250, lambda: self.b_save(key, number))

        def from_slider(value):
            number = int(round(value))
            box.delete(0, "end")
            box.insert(0, str(number))
            save(number)

        def from_box(event=None):
            try:
                number = max(low, min(high, int(float(box.get().replace(",", ".")))))
            except ValueError:
                number = int(self.bans.d[key])
            box.delete(0, "end")
            box.insert(0, str(number))
            slider.set(number)
            save(number)

        slider.configure(command=from_slider)
        slider.pack(side="left")
        box.pack(side="left", padx=12)
        box.bind("<Return>", from_box)
        box.bind("<FocusOut>", from_box)

    def b_switch(self, parent, title, key):
        switch = ctk.CTkSwitch(parent, text=title, font=font(13), text_color=C["text"],
                               progress_color=C["accent"], button_color="#ffffff", fg_color=C["line"],
                               command=lambda: self.b_save(key, bool(switch.get())))
        if self.bans.d[key]:
            switch.select()
        switch.pack(anchor="w", padx=22, pady=6)

    def b_field(self, parent, title, key, kind="text", width=220):
        row = self.v_row(parent, title)
        field = self.entry(row, width, value=str(self.bans.d[key]))
        field.pack(side="left")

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

        tw = self.section(page, 0, 0, "Twitch", "Через него программа отстраняет людей и берёт аватарки. "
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
        self.label(tw, "В приложении Twitch укажите Redirect URL: " + TW_REDIRECT, 12, False, C["muted"]).pack(
            anchor="w", padx=22, pady=(4, 2))
        redirect_row = ctk.CTkFrame(tw, fg_color="transparent")
        redirect_row.pack(fill="x", padx=22, pady=(0, 16))
        self.button(redirect_row, "Копировать Redirect URL", lambda: self.copy_text(TW_REDIRECT), "soft", 220).pack(
            side="left")

        rules = self.section(page, 1, 0, "Правила", span=2)
        self.b_switch(rules, "Отстранения включены", "enabled")
        self.b_switch(rules, "Тестовый режим (без отправки в Twitch)", "dry_run")
        self.b_field(rules, "₽ за 1 минуту", "rub_per_minute", "float", 120)
        self.b_field(rules, "Максимум, минут", "max_minutes", "int", 120)
        self.b_field(rules, "Разбан дороже в", "unban_factor", "float", 120)
        row = self.v_row(rules, "Слова команд")
        self.words_button = self.button(row, self.words_caption(), self.open_words_window, "soft", 380)
        self.words_button.pack(side="left")
        self.protected_row(rules)
        for key, title, _url, _scope in PROTECT_GROUPS:
            self.b_switch(rules, "Не отстранять " + (title if title == "VIP" else title.lower()), "protect_" + key)
        self.b_switch(rules, "Понимать и похожие формы слов автоматически (побань, забаньте-ка)", "smart_forms")
        self.label(rules, "Слова и ники пишите через запятую. Донат вида «бан ник» отстраняет, «разбан ник» "
                   "возвращает (стоит в N раз дороже суммы, которой отстранили). Группы (модераторы, VIP, "
                   "подписчики) Twitch сообщает сам; если входили раньше, войдите ещё раз, чтобы дать доступ.", 12, False, C["muted"],
                   justify="left", wraplength=520).pack(anchor="w", padx=22, pady=(4, 16))

        check = self.section(page, 2, 0, "Проверить сообщение", span=2, hint=
                             "«Проверить» пишет, что бы произошло, и ничего не отправляет. «Показать карточку в OBS» выводит "
                                  "тестовую карточку на 30 секунд, чтобы увидеть её в OBS.")
        row = self.v_row(check, "Текст доната")
        self.test_message = self.entry(row, 260, value="бан vasya, за дело")
        self.test_message.pack(side="left")
        row = self.v_row(check, "Сумма")
        self.test_amount = self.entry(row, 120, value="500")
        self.test_amount.pack(side="left")
        buttons = ctk.CTkFrame(check, fg_color="transparent")
        buttons.pack(anchor="w", padx=22, pady=(8, 4))
        self.button(buttons, "Проверить", self.test_bans, "soft", 140).pack(side="left")
        self.button(buttons, "Показать карточку в OBS", self.show_demo_card, "primary", 240).pack(side="left", padx=10)
        self.button(buttons, "Показать 3 карточки", lambda: self.show_demo_card(True), "soft", 200).pack(side="left")
        self.test_result = self.label(check, "", 13, False, C["muted"], wraplength=640, justify="left")
        self.test_result.pack(anchor="w", padx=22, pady=(2, 16))

        imm = self.section(page, 3, 0, "Иммунитет за донат", span=2,
                           hint="Донат «иммунитет ник» на нужную сумму защищает ник от отстранений на время. "
                                "Кратная сумма продлевает срок: при цене 500 ₽ донат 1000 ₽ даёт два срока (но не больше максимума).")
        self.b_switch(imm, "Иммунитет включён", "immunity_enabled")
        self.b_field(imm, "Цена, ₽", "immunity_rub", "float", 120)
        self.b_field(imm, "Срок за цену, минут", "immunity_minutes", "int", 120)
        self.b_field(imm, "Максимум, минут", "immunity_max", "int", 120)
        self.imm_list = ctk.CTkFrame(imm, fg_color="transparent")
        self.imm_list.pack(fill="x", padx=22, pady=(8, 16))

        active = self.section(page, 4, 0, "Сейчас отстранены", span=2)
        self.bans_list = ctk.CTkFrame(active, fg_color="transparent")
        self.bans_list.pack(fill="x", padx=22, pady=(0, 16))

        obs = self.section(page, 5, 0, "Карточка в OBS", span=2)
        self.label(obs, "Источники → «+» → Браузер → «Локальный файл» и путь (размер источника, например, "
                   "700 × 600):", 12, False, C["muted"]).pack(anchor="w", padx=22, pady=(0, 8))
        path = os.path.join(OVERLAY_DIR, "bans.html")
        row = ctk.CTkFrame(obs, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=(0, 6))
        self.button(row, "Скопировать путь", lambda: self.copy_text(path), "primary", 170).pack(side="right", padx=(14, 0))
        field = self.entry(row, 200, value=path)
        field.configure(state="readonly")
        field.pack(side="left", fill="x", expand=True)
        self.b_option(obs, "Дизайн", "design", [(i + 1, name) for i, name in enumerate(BAN_DESIGNS)])
        self.b_option(obs, "Показ", "mode", [("rotate", "По одной (карточки сменяют друг друга)"),
                                            ("row", "Все сразу (в ряд)")], 340)
        self.b_option(obs, "Эффект смены", "effect", BAN_EFFECTS)
        self.b_field(obs, "Менять каждые, сек", "interval", "float", 120)
        self.b_field(obs, "Время эффекта, сек", "effect_sec", "float", 120)
        self.label(obs, "«Менять каждые» - как часто карточка сменяется на следующую. «Время эффекта» - сколько длится сам "
                   "переход: чем меньше, тем быстрее.", 12, False, C["muted"], wraplength=640, justify="left").pack(
            anchor="w", padx=22, pady=(0, 6))
        self.b_slider(obs, "Прозрачность всей карточки, %", "alpha_all", 10, 100)
        self.b_slider(obs, "Прозрачность только фона, %", "alpha_bg", 0, 100)
        self.b_field(obs, "Масштаб карточек, %", "scale", "int", 120)
        ctk.CTkFrame(obs, fg_color="transparent", height=10).pack()
        self.fill_bans_list()
        self.fill_immunity_list()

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
