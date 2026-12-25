"""Aturan transaksi dobel antar COM. Dipakai bersama oleh bot Telegram dan dashboard."""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from typing import Any

EPOCH = date(1899, 12, 30)


def _number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return None if value != value else float(value)
    text = re.sub(r"[^\d.\-]", "", str(value or ""))
    try:
        return float(text)
    except ValueError:
        return None


def order_no(value: Any) -> str:
    return re.sub(r"\.0$", "", str(value if value is not None else "").strip())


def _day(value: Any) -> date | None:
    if value is None or value != value:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)):
        return EPOCH + timedelta(days=int(value))
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(str(value).strip(), fmt).date()
        except ValueError:
            pass
    return None


def _second(value: Any) -> int | None:
    if isinstance(value, (datetime, time)):
        return value.hour * 3600 + value.minute * 60 + value.second
    if isinstance(value, (int, float)):
        return None if value != value else round(value % 1 * 86400) % 86400
    match = re.fullmatch(r"(\d{1,2}):(\d{2}):(\d{2})", str(value or "").strip())
    return int(match[1]) * 3600 + int(match[2]) * 60 + int(match[3]) if match else None


def table_key(row: dict[str, Any]) -> tuple | None:
    """Sidik jari transaksi tanpa COM. None bila ada bagian yang tidak terbaca."""
    key = (order_no(row.get("No Order")), _day(row.get("Tanggal")), _second(row.get("Mulai")), _number(row.get("Total")))
    return None if not key[0] or None in key[1:] else key


def source_of(row: dict[str, Any]) -> str:
    return str(row.get("Sumber", "")).strip().upper()


def find_duplicates(rows: list[dict[str, Any]]) -> list[tuple[int, int, bool]]:
    """Kembalikan (indeks salinan, indeks asli, yakin).

    PDF yang salah label terbaca dengan kolom yang bergeser, sehingga Order kosong atau
    terpotong. Baris itulah salinannya. Bila Order tidak bisa membedakan, yakin=False.
    """
    com1: dict[tuple, int] = {}
    for i, row in enumerate(rows):
        key = table_key(row)
        if key and source_of(row) == "COM1":
            com1.setdefault(key, i)
    result = []
    for i, row in enumerate(rows):
        key = table_key(row)
        if not key or source_of(row) != "COM2" or key not in com1:
            continue
        j = com1[key]
        two, one = (str(rows[k].get("Order") or "").strip().upper() for k in (i, j))
        two = "" if two == "TANPA ORDER" else two
        one = "" if one == "TANPA ORDER" else one
        if one != two and one.startswith(two):
            result.append((i, j, True))
        elif one != two and two.startswith(one):
            result.append((j, i, True))
        else:
            result.append((i, j, False))
    return result


def fnb_copies(fnb: list[dict[str, Any]], pairs: list[tuple[str, str]]) -> tuple[list[int], list[int]]:
    """Rincian F&B milik salinan: (aman dihapus, satu-satunya rincian sehingga harus dipertahankan)."""
    owner = [f"{source_of(r)}-{order_no(r.get('No Faktur'))}" for r in fnb]
    have = set(owner)
    original = dict(pairs)
    drop, keep = [], []
    for i, invoice in enumerate(owner):
        if invoice in original:
            (drop if original[invoice] in have else keep).append(i)
    return drop, keep
