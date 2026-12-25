from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
from pathlib import Path
from typing import Any
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta

import gspread
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters
import uvicorn

from dedup import find_duplicates, fnb_copies, order_no, source_of, table_key
from kbc_processor import parse_upload

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("kbc-import-bot")

TABLE_COLUMNS = ["ID Unik", "No Order", "Tanggal", "Table Number", "Tamu", "Order", "Mulai", "Selesai", "Table", "F&B", "Sub total", "Total", "Sumber"]
FNB_COLUMNS = ["ID Unik", "No Faktur", "Tanggal", "Jam", "F&B", "Modal", "Jual", "Qty", "Sub total", "Nama PDF", "Sumber", "Status Pemetaan"]


def allowed_ids() -> set[int]:
    raw = os.getenv("ALLOWED_TELEGRAM_USER_IDS", "")
    return {int(value.strip()) for value in raw.split(",") if value.strip().isdigit()}


def is_authorized(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id in allowed_ids())


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message:
        await update.effective_message.reply_text(
            "Bot import laporan KBC siap. Kirim /myid untuk melihat ID Telegram-mu. "
            "Admin perlu memasukkan ID itu ke ALLOWED_TELEGRAM_USER_IDS. Setelah diizinkan, kirim PDF/ZIP dengan caption /com1 atau /com2, atau pastikan nama file memuat COM1/COM2."
        )


async def myid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if update.effective_message and user:
        await update.effective_message.reply_text(f"Telegram user ID kamu: {user.id}")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message:
        await update.effective_message.reply_text(
            "Cara pakai:\n"
            "1. Kirim PDF/ZIP dengan caption /com1 atau /com2 sesuai komputer sumber. Nama file yang memuat COM1/COM2 juga dikenali otomatis.\n"
            "2. Bisa juga kirim /com1 atau /com2 sebelum file, lalu kirim PDF/ZIP.\n"
            "3. Bot mengenali otomatis laporan Table atau F&B, memetakan nama item, lalu append baris baru.\n"
            "4. Kirim ulang file aman: ID transaksi dipakai untuk melewati baris yang sudah masuk.\n"
            "5. File yang salah label COM ditahan, tidak ditulis.\n"
            "6. /cekdobel memeriksa transaksi dobel antar COM. /hapusdobel menghapusnya setelah dikonfirmasi.\n"
            "Perintah: /com1, /com2, /source, /cekdobel, /hapusdobel, /myid, /help. Kirim laporan lewat chat pribadi dengan bot."
        )


async def select_source(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message:
        return
    if not is_authorized(update):
        await update.effective_message.reply_text("Akun ini belum diizinkan mengirim data. Minta admin memasukkan Telegram user ID-mu ke daftar akses.")
        return
    command = update.effective_message.text.split()[0].split("@")[0].lower()
    source = "COM1" if command == "/com1" else "COM2"
    if os.getenv("BOT_MODE", "polling").strip().lower() == "webhook":
        await update.effective_message.reply_text(
            f"Sumber {source}. Untuk memastikan sumber terbaca di server, kirim file dengan caption /{source.lower()} "
            f"atau sertakan {source} di nama file."
        )
    else:
        context.user_data["source"] = source
        await update.effective_message.reply_text(f"Sumber disetel ke {source}. Sekarang kirim PDF atau ZIP.")


async def current_source(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message:
        await update.effective_message.reply_text(f"Sumber saat ini: {context.user_data.get('source', 'belum disetel')}")


def _col_letter(number: int) -> str:
    result = ""
    while number:
        number, rem = divmod(number - 1, 26)
        result = chr(65 + rem) + result
    return result


def _worksheet(book: Any, title: str, required: list[str]):
    try:
        ws = book.worksheet(title)
    except gspread.WorksheetNotFound:
        raise RuntimeError(f"Tab Google Sheets '{title}' tidak ditemukan. Periksa nilai TABLE_WORKSHEET/FNB_WORKSHEET.")
    headers = ws.row_values(1)
    if not any(str(h).strip() for h in headers):
        ws.update(range_name=f"A1:{_col_letter(len(required))}1", values=[required], value_input_option="RAW")
        headers = list(required)
    elif "ID Unik" not in headers and len(ws.get_all_values()) > 1:
        raise RuntimeError(f"Tab '{title}' sudah berisi data tetapi belum memiliki kolom ID Unik. Gunakan master siap impor yang sudah diberi ID agar bot dapat mencegah duplikasi.")
    missing = [name for name in required if name not in headers]
    if missing:
        start = len(headers) + 1
        end = start + len(missing) - 1
        ws.update(range_name=f"{_col_letter(start)}1:{_col_letter(end)}1", values=[missing], value_input_option="RAW")
        headers.extend(missing)
    return ws, headers


def _append_new(book: Any, title: str, required: list[str], rows: list[dict[str, Any]]) -> tuple[int, int]:
    if not rows:
        return 0, 0
    ws, headers = _worksheet(book, title, required)
    id_column = headers.index("ID Unik") + 1
    existing = set(value for value in ws.col_values(id_column)[1:] if value)
    fresh = []
    skipped = 0
    for row in rows:
        identity = str(row["ID Unik"])
        if identity in existing:
            skipped += 1
            continue
        existing.add(identity)
        fresh.append([row.get(header, "") for header in headers])
    if fresh:
        # Chunk requests to stay within Sheets API payload limits.
        for offset in range(0, len(fresh), 500):
            ws.append_rows(fresh[offset:offset + 500], value_input_option="USER_ENTERED", insert_data_option="INSERT_ROWS")
    return len(fresh), skipped


def _read_tab(book: Any, title: str) -> tuple[Any, list[str], list[list[Any]], list[dict[str, Any]]]:
    """Baca satu tab dengan nilai asli. Baris data ke-i berada di baris sheet i + 2."""
    try:
        ws = book.worksheet(title)
    except gspread.WorksheetNotFound:
        raise RuntimeError(f"Tab Google Sheets '{title}' tidak ditemukan. Periksa nilai TABLE_WORKSHEET/FNB_WORKSHEET.")
    values = ws.get_all_values(value_render_option="UNFORMATTED_VALUE")
    if not values:
        return ws, [], [], []
    headers = [str(h).strip() for h in values[0]]
    return ws, headers, values[1:], [dict(zip(headers, row)) for row in values[1:]]


def _tab_names() -> tuple[str, str]:
    return os.getenv("TABLE_WORKSHEET", "Billiard Master"), os.getenv("FNB_WORKSHEET", "F&B Master")


def _check_labels(book: Any, data: dict[str, list[dict[str, Any]]]) -> None:
    """Tahan upload bila isinya sudah tercatat atas nama COM lain. Dipanggil sebelum menulis apa pun."""
    existing = _read_tab(book, _tab_names()[0])[3]
    table = existing + data["TABLE"]
    keys = {source: {table_key(r) for r in table if source_of(r) == source} - {None} for source in ("COM1", "COM2")}
    orders = {source: {order_no(r.get("No Order")) for r in table if source_of(r) == source} for source in ("COM1", "COM2")}
    for source, other in (("COM1", "COM2"), ("COM2", "COM1")):
        same = [r for r in data["TABLE"] if r["Sumber"] == source and table_key(r) in keys[other]]
        # Baris yang ID-nya sudah ada tidak akan ditulis lagi, jadi kirim ulang file lama tetap aman.
        known = {str(r.get("ID Unik", "")).strip() for r in existing}
        same = [r for r in same if r["ID Unik"] not in known]
        if same:
            raise ValueError(
                f"{len(same)} transaksi di laporan {source} sudah tercatat sebagai {other} (contoh: order {same[0]['No Order']}). "
                f"Tidak ada data yang ditulis. Periksa apakah file ini sebenarnya milik {other}. "
                f"Kalau label {source} sudah benar, berarti catatan {other} di sheet yang salah dan perlu dihapus dulu."
            )
        invoices = {order_no(r["No Faktur"]) for r in data["FNB"] if r["Sumber"] == source}
        wrong = {i for i in invoices if i in orders[other] and i not in orders[source]}
        if len(wrong) > len(invoices) / 2:
            raise ValueError(
                f"Laporan F&B dikirim sebagai {source}, tetapi {len(wrong)} dari {len(invoices)} fakturnya milik {other}. "
                f"Tidak ada data yang ditulis. Kirim ulang dengan caption /{other.lower()}."
            )


def _open_book() -> Any:
    credential_file = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json")
    spreadsheet_id = os.getenv("GOOGLE_SHEET_ID", "").strip()
    if not spreadsheet_id:
        raise RuntimeError("GOOGLE_SHEET_ID belum diisi pada .env.")
    credential_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if credential_json:
        try:
            client = gspread.service_account_from_dict(json.loads(credential_json))
        except (json.JSONDecodeError, ValueError) as exc:
            raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON bukan JSON service account yang valid.") from exc
    else:
        if not Path(credential_file).is_file():
            raise RuntimeError(f"File service account tidak ditemukan: {credential_file}")
        client = gspread.service_account(filename=credential_file)
    return client.open_by_key(spreadsheet_id)


def _write_to_sheets(data: dict[str, list[dict[str, Any]]]) -> dict[str, tuple[int, int]]:
    book = _open_book()
    table_name, fnb_name = _tab_names()
    _check_labels(book, data)
    return {
        "TABLE": _append_new(book, table_name, TABLE_COLUMNS, data["TABLE"]),
        "FNB": _append_new(book, fnb_name, FNB_COLUMNS, data["FNB"]),
    }


ARCHIVE_TAB = "Arsip Dobel"


def _scan_duplicates(book: Any) -> dict[str, Any]:
    table_name, fnb_name = _tab_names()
    table, fnb = _read_tab(book, table_name), _read_tab(book, fnb_name)
    rows = table[3]
    found = find_duplicates(rows)
    sure = sorted({copy: original for copy, original, certain in found if certain}.items())
    ids = lambda i: str(rows[i]["ID Unik"]).strip()
    drop, keep = fnb_copies(fnb[3], [(ids(c), ids(o)) for c, o in sure])
    return {
        "table": table, "fnb": fnb, "table_rows": [c for c, _ in sure], "fnb_rows": drop, "fnb_kept": len(keep),
        "unsure": [ids(c) for c, _, certain in found if not certain],
        "value": sum(float(rows[c]["Total"]) for c, _ in sure if isinstance(rows[c]["Total"], (int, float))),
        "by_source": {s: sum(source_of(rows[c]) == s for c, _ in sure) for s in ("COM1", "COM2")},
    }


def _delete_rows(book: Any, targets: list[tuple[Any, list[int]]]) -> None:
    """Hapus baris (indeks data) dari bawah ke atas dalam satu permintaan, jadi semua berhasil atau tidak sama sekali."""
    requests = []
    for ws, indexes in targets:
        blocks: list[list[int]] = []
        for i in sorted(indexes):
            if blocks and i == blocks[-1][1]:
                blocks[-1][1] = i + 1
            else:
                blocks.append([i, i + 1])
        for start, end in reversed(blocks):
            requests.append({"deleteDimension": {"range": {"sheetId": ws.id, "dimension": "ROWS", "startIndex": start + 1, "endIndex": end + 1}}})
    book.batch_update({"requests": requests})


def _remove_duplicates(expected: int) -> dict[str, Any]:
    book = _open_book()
    scan = _scan_duplicates(book)
    if len(scan["table_rows"]) != expected:
        return scan | {"done": False}
    stamp = datetime.now(timezone(timedelta(hours=7))).strftime("%Y-%m-%d %H:%M")
    archive = []
    for key, picked in (("table", scan["table_rows"]), ("fnb", scan["fnb_rows"])):
        ws, _, values, _ = scan[key]
        archive.extend([stamp, ws.title, i + 2, *values[i]] for i in picked)
    try:
        store = book.worksheet(ARCHIVE_TAB)
    except gspread.WorksheetNotFound:
        store = book.add_worksheet(ARCHIVE_TAB, rows=1, cols=16)
        store.update(range_name="A1:C1", values=[["Waktu Hapus", "Tab Asal", "Baris Asal"]], value_input_option="RAW")
    # Arsip dulu. Kalau langkah ini gagal, tidak ada baris yang terhapus.
    for offset in range(0, len(archive), 500):
        store.append_rows(archive[offset:offset + 500], value_input_option="RAW", insert_data_option="INSERT_ROWS", table_range="A1")
    _delete_rows(book, [(scan["table"][0], scan["table_rows"]), (scan["fnb"][0], scan["fnb_rows"])])
    return scan | {"done": True}


def _scan_text(scan: dict[str, Any]) -> str:
    n = len(scan["table_rows"])
    lines = [f"Ditemukan {n:,} transaksi dobel senilai Rp{scan['value']:,.0f}.".replace(",", ".")] if n else ["Tidak ada transaksi dobel yang bisa dihapus otomatis."]
    if n:
        lines.append(f"Salinan salah label: {scan['by_source']['COM1']} di COM1, {scan['by_source']['COM2']} di COM2.")
        lines.append(f"Rincian F&B yang ikut dihapus: {len(scan['fnb_rows'])} baris.")
    if scan["fnb_kept"]:
        lines.append(f"{scan['fnb_kept']} baris F&B dipertahankan karena itu satu-satunya rincian. Labelnya perlu dicek manual.")
    if scan["unsure"]:
        lines.append(f"{len(scan['unsure'])} dobel lain perlu dicek manual: " + ", ".join(scan["unsure"][:10]))
    return "\n".join(lines)


async def check_duplicates(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message:
        return
    if not is_authorized(update):
        await message.reply_text("Akun ini belum diizinkan.")
        return
    try:
        scan = await asyncio.to_thread(lambda: _scan_duplicates(_open_book()))
        text = _scan_text(scan)
        if scan["table_rows"]:
            text += f"\n\nBelum ada yang dihapus. Untuk menghapus, kirim:\n/hapusdobel {len(scan['table_rows'])}"
        await message.reply_text(text)
    except Exception as exc:
        log.exception("Gagal memeriksa dobel")
        await message.reply_text(f"Pemeriksaan gagal, tidak ada yang diubah.\nAlasan: {exc}")


async def remove_duplicates(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message:
        return
    if not is_authorized(update):
        await message.reply_text("Akun ini belum diizinkan.")
        return
    if len(context.args or []) != 1 or not context.args[0].isdigit() or int(context.args[0]) < 1:
        await message.reply_text("Kirim /cekdobel dulu, lalu /hapusdobel diikuti jumlah yang ditampilkan.")
        return
    try:
        result = await asyncio.to_thread(_remove_duplicates, int(context.args[0]))
        if result["done"]:
            await message.reply_text(f"Selesai dihapus.\n{_scan_text(result)}\nSalinannya tersimpan di tab '{ARCHIVE_TAB}'.")
        else:
            await message.reply_text(f"Jumlahnya tidak cocok, jadi tidak ada yang dihapus.\n{_scan_text(result)}\nKirim /cekdobel lagi.")
    except Exception as exc:
        log.exception("Gagal menghapus dobel")
        await message.reply_text(f"Penghapusan berhenti. Kirim /cekdobel untuk melihat keadaan terakhir.\nAlasan: {exc}")


async def receive_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message or not message.document:
        return
    if not is_authorized(update):
        await message.reply_text("Akun ini belum diizinkan mengirim data. Minta admin memasukkan Telegram user ID-mu ke daftar akses.")
        return
    document = message.document
    filename = document.file_name or "laporan.pdf"
    if document.file_size and document.file_size > 20 * 1024 * 1024:
        await message.reply_text("File lebih dari 20 MB. Pecah ZIP atau kirim PDF satu per satu.")
        return
    caption = message.caption or ""
    caption_source = "COM1" if "/com1" in caption.lower() else "COM2" if "/com2" in caption.lower() else None
    default_source = caption_source or context.user_data.get("source")
    if os.getenv("BOT_MODE", "polling").strip().lower() == "webhook" and not caption_source:
        default_source = None
    await message.reply_text(f"Saya sedang membaca {filename}. Data baru akan ditulis setelah seluruh file lolos pembacaan dan pemetaan.")
    try:
        tg_file = await context.bot.get_file(document.file_id)
        content = bytes(await tg_file.download_as_bytearray())
        parsed = await asyncio.to_thread(parse_upload, filename, content, default_source)
        result = await asyncio.to_thread(_write_to_sheets, parsed)
        table_added, table_skipped = result["TABLE"]
        fnb_added, fnb_skipped = result["FNB"]
        await message.reply_text(
            "Import selesai.\n"
            f"Table: {table_added:,} baris baru, {table_skipped:,} dilewati karena sudah ada.\n"
            f"F&B: {fnb_added:,} baris baru, {fnb_skipped:,} dilewati karena sudah ada.\n"
            "Modal diambil dari daftar menu. Harga Jual transaksi PDF tetap dipertahankan."
        )
    except Exception as exc:
        log.exception("Gagal memproses upload %s", filename)
        await message.reply_text(f"Proses berhenti karena terjadi kesalahan. Jika sebagian tab sudah terisi, kirim ulang file dengan aman—ID Unik akan melewati baris yang sudah masuk.\nAlasan: {exc}")


def build_application() -> Application:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN belum diisi pada .env.")
    if not os.getenv("ALLOWED_TELEGRAM_USER_IDS", "").strip():
        raise RuntimeError("ALLOWED_TELEGRAM_USER_IDS harus diisi agar bot tidak menerima laporan dari akun umum.")
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("myid", myid))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("com1", select_source))
    app.add_handler(CommandHandler("com2", select_source))
    app.add_handler(CommandHandler("source", current_source))
    app.add_handler(CommandHandler("cekdobel", check_duplicates))
    app.add_handler(CommandHandler("hapusdobel", remove_duplicates))
    app.add_handler(MessageHandler(filters.Document.ALL, receive_document))
    return app


telegram_app: Application | None = None
webhook_lock = asyncio.Lock()


@asynccontextmanager
async def lifespan(_: FastAPI):
    global telegram_app
    telegram_app = build_application()
    await telegram_app.initialize()
    await telegram_app.start()

    webhook_url = os.getenv("WEBHOOK_URL", "").strip()
    if webhook_url:
        secret = os.getenv("WEBHOOK_SECRET", "").strip()
        if not secret:
            raise RuntimeError("WEBHOOK_SECRET wajib diisi saat WEBHOOK_URL digunakan.")
        path = os.getenv("WEBHOOK_PATH", "telegram-webhook").strip("/")
        if not webhook_url.rstrip("/").endswith("/" + path):
            raise RuntimeError(f"WEBHOOK_URL harus berakhir dengan /{path}.")
        await telegram_app.bot.set_webhook(
            url=webhook_url,
            secret_token=secret,
            allowed_updates=Update.ALL_TYPES,
        )
        log.info("Telegram webhook aktif di %s", webhook_url)
    else:
        log.warning("WEBHOOK_URL belum diisi; layanan aktif tetapi Telegram belum diarahkan ke webhook.")

    try:
        yield
    finally:
        await telegram_app.stop()
        await telegram_app.shutdown()
        telegram_app = None


web_app = FastAPI(lifespan=lifespan)


@web_app.get("/")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "kbc-telegram-importer"}


@web_app.post("/{webhook_path}")
async def telegram_webhook(webhook_path: str, request: Request) -> dict[str, str]:
    expected_path = os.getenv("WEBHOOK_PATH", "telegram-webhook").strip("/")
    if webhook_path != expected_path:
        raise HTTPException(status_code=404, detail="Not found")

    secret = os.getenv("WEBHOOK_SECRET", "").strip()
    provided_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secret or not hmac.compare_digest(provided_secret, secret):
        raise HTTPException(status_code=403, detail="Invalid webhook secret")

    if telegram_app is None or not telegram_app.running:
        raise HTTPException(status_code=503, detail="Bot is starting")
    try:
        update_data = await request.json()
        update = Update.de_json(update_data, telegram_app.bot)
        # Keep work inside the HTTP request so Cloud Run keeps CPU allocated
        # while a PDF is parsed and rows are appended to Google Sheets.
        async with webhook_lock:
            await telegram_app.process_update(update)
    except Exception:
        log.exception("Webhook menerima payload yang tidak valid")
        raise HTTPException(status_code=400, detail="Invalid Telegram update")
    return {"ok": "true"}


def main() -> None:
    mode = os.getenv("BOT_MODE", "polling").strip().lower()
    if mode == "webhook":
        port = int(os.getenv("PORT", "8080"))
        log.info("KBC Telegram importer berjalan dalam mode webhook pada port %s", port)
        uvicorn.run(web_app, host="0.0.0.0", port=port)
        return
    if mode != "polling":
        raise RuntimeError("BOT_MODE hanya boleh bernilai polling atau webhook.")
    app = build_application()
    log.info("KBC Telegram importer berjalan; hentikan dengan Ctrl+C.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
