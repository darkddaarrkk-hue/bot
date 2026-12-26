#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram Bot Hosting Manager
Python 3.10+
Run on a Linux VPS/server. Only the configured Telegram admin can use it.

Workflow:
  /start       show control panel
  /new         create a project, then upload its .py files and optional .txt requirements
  /finish      install requirements and mark project ready
  /projects    list projects
  /run         choose a project to start
  /stop        choose a project to stop
  /logs        show recent output
  /delete      delete a project and its files

Security note: uploaded Python files are arbitrary code. Only use this with files
you trust. This is a lightweight personal manager, not a secure multi-tenant sandbox.
"""

import asyncio
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatAction
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters
)

# ===================== SETTINGS =====================
BOT_TOKEN = "8589867530:AAEUOWplpzhM7UNRgH4dVGRoTFoQK-J-2uY"
ADMIN_ID = 5643656889  # Replace with your numeric Telegram user ID
BASE_DIR = Path(__file__).resolve().parent / "hosted_projects"
MAX_UPLOAD_MB = 40
INSTALL_TIMEOUT_SECONDS = 900
# ====================================================

BASE_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO
)
log = logging.getLogger("hosting-manager")

# Runtime process registry. PID files are also written so status survives bot restart.
PROCESSES: dict[str, subprocess.Popen] = {}
USER_STATE: dict[int, dict] = {}


def is_admin(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id == ADMIN_ID)


async def guard(update: Update) -> bool:
    if not is_admin(update):
        if update.effective_message:
            await update.effective_message.reply_text("غير مصرح لك باستخدام هذا البوت.")
        return False
    return True


def safe_name(value: str) -> str:
    value = value.strip()
    value = re.sub(r"[^a-zA-Z0-9_-]+", "_", value)
    value = value.strip("_-")
    return value[:40] or f"project_{int(time.time())}"


def project_dir(name: str) -> Path:
    return BASE_DIR / safe_name(name)


def project_names() -> list[str]:
    return sorted(p.name for p in BASE_DIR.iterdir() if p.is_dir())


def pid_file(name: str) -> Path:
    return project_dir(name) / ".host_pid"


def log_file(name: str) -> Path:
    return project_dir(name) / "runtime.log"


def get_pid(name: str) -> Optional[int]:
    try:
        return int(pid_file(name).read_text().strip())
    except Exception:
        return None


def process_running(name: str) -> bool:
    proc = PROCESSES.get(name)
    if proc is not None and proc.poll() is None:
        return True
    pid = get_pid(name)
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def entry_file(folder: Path) -> tuple[Optional[Path], str]:
    py_files = sorted(
        p for p in folder.glob("*.py")
        if p.is_file() and not p.name.startswith(".")
    )
    if not py_files:
        return None, "لم يتم رفع أي ملف Python."
    if len(py_files) == 1:
        return py_files[0], ""
    main = folder / "main.py"
    if main.exists():
        return main, ""
    return None, "يوجد أكثر من ملف Python ولا يوجد main.py. أعد رفع main.py أو احذف الملفات الزائدة."


def requirements_file(folder: Path) -> Optional[Path]:
    # Any uploaded .txt file is treated as the dependency list.
    files = sorted(p for p in folder.glob("*.txt") if p.is_file())
    return files[0] if files else None


def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ إنشاء مشروع", callback_data="menu:new"),
         InlineKeyboardButton("📁 مشاريعي", callback_data="menu:projects")],
        [InlineKeyboardButton("🚀 تشغيل مشروع", callback_data="menu:run"),
         InlineKeyboardButton("🛑 إيقاف مشروع", callback_data="menu:stop")],
        [InlineKeyboardButton("📤 تعليمات الرفع", callback_data="menu:upload"),
         InlineKeyboardButton("📜 السجلات", callback_data="menu:logs")],
        [InlineKeyboardButton("🗑 حذف مشروع", callback_data="menu:delete"),
         InlineKeyboardButton("ℹ️ المساعدة", callback_data="menu:help")],
        [InlineKeyboardButton("🔄 تحديث اللوحة", callback_data="menu:home")]
    ])


def back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ الرئيسية", callback_data="menu:home")]])


def keyboard_for_projects(action: str) -> InlineKeyboardMarkup:
    rows = []
    for name in project_names():
        rows.append([InlineKeyboardButton(f"📦 {name}", callback_data=f"{action}:{name}")])
    if not rows:
        rows = [[InlineKeyboardButton("لا توجد مشاريع حتى الآن", callback_data="noop")]]
    rows.append([InlineKeyboardButton("⬅️ الرئيسية", callback_data="menu:home")])
    return InlineKeyboardMarkup(rows)


async def show_home(target, edit=False):
    count = len(project_names())
    running = sum(1 for n in project_names() if process_running(n))
    text = (
        "🖥️ <b>مركز إدارة الاستضافة</b>\\n"
        "━━━━━━━━━━━━━━━━━━\\n"
        "مرحباً بك في لوحة التحكم الخاصة بك.\\n\\n"
        f"📦 إجمالي المشاريع: <b>{count}</b>\\n"
        f"🟢 مشاريع تعمل: <b>{running}</b>\\n"
        f"🔴 مشاريع متوقفة: <b>{count-running}</b>\\n"
        "━━━━━━━━━━━━━━━━━━\\n"
        "اختر العملية التي تريد تنفيذها:"
    )
    if edit:
        await target.edit_message_text(text, reply_markup=main_keyboard(), parse_mode="HTML")
    else:
        await target.reply_text(text, reply_markup=main_keyboard(), parse_mode="HTML")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    await show_home(update.effective_message)


async def new_project(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    if not context.args:
        await update.effective_message.reply_text("استخدم: /new اسم_المشروع\nمثال: /new my_bot")
        return
    name = safe_name(" ".join(context.args))
    folder = project_dir(name)
    if folder.exists():
        await update.effective_message.reply_text("هذا المشروع موجود بالفعل. اختر اسمًا آخر أو احذفه أولاً.")
        return
    folder.mkdir(parents=True)
    USER_STATE[update.effective_user.id] = {"mode": "upload", "project": name}
    await update.effective_message.reply_text(
        f"🆕 <b>تم إنشاء المشروع: {name}</b>\n\n"
        "📎 أرسل ملفات <code>.py</code> وملف المكتبات <code>.txt</code>.\n"
        "يمكنك إرسال عدة ملفات متتالية. بعد الانتهاء اضغط الزر أدناه.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ انتهيت من رفع الملفات", callback_data="upload:finish")],
            [InlineKeyboardButton("❌ إلغاء الرفع", callback_data="upload:cancel")],
            [InlineKeyboardButton("⬅️ الرئيسية", callback_data="menu:home")]
        ])
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    state = USER_STATE.pop(update.effective_user.id, None)
    await update.effective_message.reply_text(
        "تم إلغاء وضع الرفع. الملفات التي رُفعت بالفعل بقيت داخل المشروع."
        if state else "لا توجد عملية رفع نشطة."
    )


async def receive_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    user_id = update.effective_user.id
    state = USER_STATE.get(user_id)
    if not state or state.get("mode") != "upload":
        await update.effective_message.reply_text("ابدأ أولاً بالأمر /new اسم_المشروع")
        return

    doc = update.effective_message.document
    filename = Path(doc.file_name or "").name
    suffix = Path(filename).suffix.lower()
    if suffix not in {".py", ".txt"}:
        await update.effective_message.reply_text("المسموح فقط ملفات Python بامتداد .py وملف مكتبات .txt")
        return
    if doc.file_size and doc.file_size > MAX_UPLOAD_MB * 1024 * 1024:
        await update.effective_message.reply_text(f"حجم الملف أكبر من الحد ({MAX_UPLOAD_MB}MB).")
        return

    folder = project_dir(state["project"])
    target = folder / filename
    if target.exists():
        await update.effective_message.reply_text("يوجد ملف بالاسم نفسه داخل المشروع. غيّر اسم الملف ثم أعد إرساله.")
        return

    await update.effective_message.chat.send_action(ChatAction.TYPING)
    try:
        tg_file = await context.bot.get_file(doc.file_id)
        await tg_file.download_to_drive(custom_path=target)
        await update.effective_message.reply_text(f"تم استلام الملف: {filename}")
    except Exception as exc:
        log.exception("File download failed")
        await update.effective_message.reply_text(f"فشل تنزيل الملف: {exc}")


async def finish_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    user_id = update.effective_user.id
    state = USER_STATE.get(user_id)
    if not state or state.get("mode") != "upload":
        await update.effective_message.reply_text("لا توجد عملية رفع. استخدم /new اسم_المشروع")
        return
    name = state["project"]
    folder = project_dir(name)
    entry, error = entry_file(folder)
    if error:
        await update.effective_message.reply_text(error)
        return

    req = requirements_file(folder)
    if req:
        await update.effective_message.reply_text("⏳ جارٍ تثبيت المكتبات من ملف TXT...")
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-m", "pip", "install", "-r", str(req)],
                cwd=str(folder), capture_output=True, text=True,
                timeout=INSTALL_TIMEOUT_SECONDS
            )
            if result.returncode != 0:
                tail = (result.stderr or result.stdout)[-3000:]
                await update.effective_message.reply_text(
                    "❌ فشل تثبيت المكتبات:\n" + tail
                )
                return
        except subprocess.TimeoutExpired:
            await update.effective_message.reply_text("انتهت مهلة تثبيت المكتبات.")
            return
        except Exception as exc:
            await update.effective_message.reply_text(f"حدث خطأ أثناء التثبيت: {exc}")
            return

    USER_STATE.pop(user_id, None)
    await update.effective_message.reply_text(
        f"✅ المشروع جاهز: {name}\n"
        f"ملف التشغيل: {entry.name}\n"
        f"ملف المكتبات: {req.name if req else 'لم يتم رفع ملف TXT'}\n\n"
        "استخدم /run لتشغيله."
    )


async def projects(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    names = project_names()
    if not names:
        await update.effective_message.reply_text("لا توجد مشاريع حتى الآن. استخدم /new اسم_المشروع")
        return
    lines = ["📂 المشاريع:"]
    for name in names:
        entry, err = entry_file(project_dir(name))
        status = "🟢 يعمل" if process_running(name) else "🔴 متوقف"
        entry_text = entry.name if entry else "ملف التشغيل غير محدد"
        lines.append(f"• {name} — {status}\n  التشغيل: {entry_text}")
    await update.effective_message.reply_text("\n".join(lines))


async def run_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    if not project_names():
        await update.effective_message.reply_text("لا توجد مشاريع.")
        return
    await update.effective_message.reply_text("اختر المشروع الذي تريد تشغيله:", reply_markup=keyboard_for_projects("run"))


async def stop_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    if not project_names():
        await update.effective_message.reply_text("لا توجد مشاريع.")
        return
    await update.effective_message.reply_text("اختر المشروع الذي تريد إيقافه:", reply_markup=keyboard_for_projects("stop"))


async def logs_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    if not project_names():
        await update.effective_message.reply_text("لا توجد مشاريع.")
        return
    await update.effective_message.reply_text("اختر المشروع لعرض سجلاته:", reply_markup=keyboard_for_projects("logs"))


async def delete_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    if not project_names():
        await update.effective_message.reply_text("لا توجد مشاريع.")
        return
    await update.effective_message.reply_text(
        "⚠️ اختر المشروع لحذفه نهائيًا مع ملفاته:", reply_markup=keyboard_for_projects("delete")
    )


def stop_process(name: str) -> bool:
    proc = PROCESSES.get(name)
    pid = proc.pid if proc and proc.poll() is None else get_pid(name)
    if not pid:
        PROCESSES.pop(name, None)
        return False
    try:
        # Processes are started in their own process group on Linux.
        os.killpg(pid, signal.SIGTERM)
        try:
            if proc:
                proc.wait(timeout=5)
        except Exception:
            pass
    except ProcessLookupError:
        pass
    except Exception:
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
    PROCESSES.pop(name, None)
    try:
        pid_file(name).unlink(missing_ok=True)
    except Exception:
        pass
    return True


async def menu_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await guard(update):
        await query.answer()
        return
    await query.answer()
    data = query.data or ""

    if data == "menu:home":
        await show_home(query, edit=True)
    elif data == "menu:new":
        await query.edit_message_text(
            "➕ <b>إنشاء مشروع جديد</b>\\n\\n"
            "أرسل الأمر بهذا الشكل:\\n<code>/new اسم_المشروع</code>\\n\\n"
            "بعدها ارفع ملفات Python وملف المكتبات TXT.",
            parse_mode="HTML", reply_markup=back_keyboard()
        )
    elif data == "menu:projects":
        names = project_names()
        if not names:
            await query.edit_message_text("📁 لا توجد مشاريع بعد. اضغط إنشاء مشروع للبدء.", reply_markup=back_keyboard())
        else:
            lines = ["📁 <b>قائمة المشاريع</b>", "━━━━━━━━━━━━━━━━━━"]
            for name in names:
                entry, err = entry_file(project_dir(name))
                status = "🟢 يعمل" if process_running(name) else "🔴 متوقف"
                lines.append(f"{status} <b>{name}</b>\\n   ملف التشغيل: <code>{entry.name if entry else 'غير محدد'}</code>")
            await query.edit_message_text("\\n".join(lines), parse_mode="HTML", reply_markup=back_keyboard())
    elif data == "menu:run":
        await query.edit_message_text("🚀 اختر المشروع المراد تشغيله:", reply_markup=keyboard_for_projects("run"))
    elif data == "menu:stop":
        await query.edit_message_text("🛑 اختر المشروع المراد إيقافه:", reply_markup=keyboard_for_projects("stop"))
    elif data == "menu:logs":
        await query.edit_message_text("📜 اختر المشروع لعرض سجلاته:", reply_markup=keyboard_for_projects("logs"))
    elif data == "menu:delete":
        await query.edit_message_text(
            "⚠️ <b>إدارة الحذف</b>\\nاختر المشروع. سيطلب منك البوت تأكيد الحذف قبل تنفيذه.",
            parse_mode="HTML", reply_markup=keyboard_for_projects("askdelete")
        )
    elif data == "menu:upload":
        await query.edit_message_text(
            "📤 <b>طريقة رفع مشروع</b>\\n\\n"
            "1. اضغط إنشاء مشروع أو أرسل <code>/new اسم</code>.\\n"
            "2. ارفع كل ملفات Python المطلوبة.\\n"
            "3. ارفع ملف TXT يحتوي أسماء المكتبات، كل مكتبة في سطر.\\n"
            "4. اضغط «انتهيت من رفع الملفات».\\n"
            "5. بعد نجاح التجهيز شغّل المشروع من اللوحة.",
            parse_mode="HTML", reply_markup=back_keyboard()
        )
    elif data == "menu:help":
        await query.edit_message_text(
            "ℹ️ <b>مساعدة سريعة</b>\\n\\n"
            "• ملف Python واحد: يتم تشغيله مباشرة.\\n"
            "• عدة ملفات: يجب وجود <code>main.py</code>.\\n"
            "• ملف TXT: يُستخدم لتثبيت المكتبات عبر pip.\\n"
            "• لكل مشروع مجلد وسجل تشغيل مستقل.\\n"
            "• لا ترفع أكوادًا غير موثوقة؛ الملفات تعمل بصلاحيات الخادم.",
            parse_mode="HTML", reply_markup=back_keyboard()
        )


async def upload_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await guard(update):
        await query.answer()
        return
    await query.answer()
    if query.data == "upload:finish":
        await query.edit_message_text("⏳ جارٍ تجهيز المشروع وتثبيت المكتبات...")
        await finish_upload(update, context)
    elif query.data == "upload:cancel":
        USER_STATE.pop(update.effective_user.id, None)
        await query.edit_message_text("تم إلغاء وضع رفع الملفات. الملفات التي وصلت بالفعل لم تُحذف.", reply_markup=back_keyboard())


async def handle_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await guard(update):
        await query.answer()
        return
    await query.answer()
    data = query.data or ""
    if data == "noop":
        return
    try:
        action, name = data.split(":", 1)
    except ValueError:
        return
    if name not in project_names():
        await query.edit_message_text("المشروع لم يعد موجودًا.")
        return

    folder = project_dir(name)
    if action == "askdelete":
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("⚠️ نعم، احذف المشروع", callback_data=f"delete:{name}")],
            [InlineKeyboardButton("↩️ إلغاء", callback_data="menu:home")]
        ])
        await query.edit_message_text(
            f"هل أنت متأكد من حذف المشروع <b>{name}</b> وجميع ملفاته؟",
            parse_mode="HTML", reply_markup=keyboard
        )
        return
    if action == "run":
        if process_running(name):
            await query.edit_message_text(f"المشروع {name} يعمل بالفعل.")
            return
        entry, error = entry_file(folder)
        if error:
            await query.edit_message_text(error)
            return
        log_path = log_file(name)
        try:
            log_handle = open(log_path, "a", encoding="utf-8", buffering=1)
            log_handle.write(f"\n\n--- Started {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
            proc = subprocess.Popen(
                [sys.executable, "-u", str(entry)],
                cwd=str(folder),
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True
            )
            log_handle.close()
            PROCESSES[name] = proc
            pid_file(name).write_text(str(proc.pid), encoding="utf-8")
            await query.edit_message_text(f"▶️ تم تشغيل {name}\nPID: {proc.pid}\nاستخدم /logs لمتابعة الإخراج.")
        except Exception as exc:
            await query.edit_message_text(f"فشل تشغيل المشروع: {exc}")

    elif action == "stop":
        stopped = stop_process(name)
        await query.edit_message_text(
            f"⏹ تم إرسال أمر الإيقاف إلى {name}." if stopped else f"المشروع {name} متوقف بالفعل."
        )

    elif action == "logs":
        path = log_file(name)
        if not path.exists():
            await query.edit_message_text("لا توجد سجلات لهذا المشروع بعد.")
            return
        content = path.read_text(encoding="utf-8", errors="replace")[-3500:]
        await query.edit_message_text(
            f"📄 آخر سجلات {name}:\n\n{content or '(السجل فارغ)'}"
        )

    elif action == "delete":
        if process_running(name):
            stop_process(name)
        shutil.rmtree(folder, ignore_errors=True)
        await query.edit_message_text(f"🗑 تم حذف المشروع {name} وملفاته.")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.exception("Unhandled bot error", exc_info=context.error)


def main():
    if BOT_TOKEN == "PUT_YOUR_TELEGRAM_BOT_TOKEN_HERE":
        raise SystemExit("ضع توكن البوت في BOT_TOKEN داخل mainadmin.py")
    if ADMIN_ID == 123456789:
        raise SystemExit("ضع رقم Telegram user ID الخاص بك في ADMIN_ID داخل mainadmin.py")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("new", new_project))
    app.add_handler(CommandHandler("finish", finish_upload))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("projects", projects))
    app.add_handler(CommandHandler("run", run_command))
    app.add_handler(CommandHandler("stop", stop_command))
    app.add_handler(CommandHandler("logs", logs_command))
    app.add_handler(CommandHandler("delete", delete_command))
    app.add_handler(CallbackQueryHandler(menu_router, pattern=r"^menu:"))
    app.add_handler(CallbackQueryHandler(upload_router, pattern=r"^upload:"))
    app.add_handler(CallbackQueryHandler(handle_choice))
    app.add_handler(MessageHandler(filters.Document.ALL, receive_document))
    app.add_error_handler(error_handler)

    log.info("Hosting manager started.")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
