#!/usr/bin/python3
"""GUI tool to compose, preview and send e-mails to library members.

Uses the same back end as sender.py: MongoDB for members/rentals,
gmail3.GMail for sending, and the Jinja2 templates in text/.
"""

import json
import os
import queue
import re
import threading
import time
import tkinter as tk
from datetime import datetime, timezone
from tkinter import messagebox, scrolledtext, ttk

try:
    # Python 3.9+; on Windows it also needs the 'tzdata' package.
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("America/Los_Angeles")
except Exception:
    TZ = None  # fall back to the computer's local time zone

# Run from the script's folder so text/, credentials.json and config.py resolve.
os.chdir(os.path.dirname(os.path.abspath(__file__)))

from googleapiclient.errors import HttpError

from email_writer import EmailWriter
from gmail3 import GMail
from mongodb import MongoDB

GOOGLE_ACCOUNT = "hkmcc.library@gmail.com"
TOKEN_FILE = "credentials.json"
LOG_FILE = "emailLog.txt"
PENDING_FILE = "pendingSend.json"  # recipients not yet sent, for resuming
SEND_DELAY = 1.0  # seconds between messages, to stay under Gmail's rate limit
QUOTA_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded", "quotaExceeded"}
LANG = "kr"
INTERVAL_DAYS = 6

# Receiver groups: (text.json label key, subject key, template file)
GENERAL, COURTESY, HISTORY = 0, 1, 2
MESSAGE_TYPES = {
    GENERAL: ("generalMessage", "subject1", "general.txt"),
    COURTESY: ("courtesyNotice", "subject2", "CourtesyNotice.txt"),
    HISTORY: ("rentalHistory", "subject3", "CheckInOut.txt"),
}
RECEIVER_LABELS = {GENERAL: "all", COURTESY: "renters", HISTORY: "recentUser"}


def connectDb():
    if "MONGODB_PASSWORD" in os.environ:
        password = os.environ["MONGODB_PASSWORD"]
        connection = None
    else:
        from config import Config
        password = Config["password"]
        connection = Config.get("connection")
    if not connection:
        connection = ("mongodb+srv://linupa:{}@hkmcclibrary.s59ur1w.mongodb.net/"
                      "?retryWrites=true&w=majority")
    return MongoDB(connection.format(password))


def loadToken():
    tokenStr = os.environ.get("MAIL_TOKEN")
    if not tokenStr and os.path.isfile(TOKEN_FILE):
        with open(TOKEN_FILE, "r") as f:
            tokenStr = f.read()
    return json.loads(tokenStr) if tokenStr else None


def isQuotaError(error):
    """True if Gmail refused because the account's sending limit was reached."""
    status = getattr(error.resp, "status", None)
    if status == 429:
        return True
    if status == 403:
        try:
            details = error.error_details or []
        except Exception:
            details = []
        return any(isinstance(d, dict) and d.get("reason") in QUOTA_REASONS for d in details)
    return False


def retryAfterText(error):
    """Extract 'Retry after <UTC time>' from a Gmail error, shown in local time."""
    match = re.search(r"Retry after (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", str(error))
    if not match:
        return "later (usually within 24 hours)"
    utc = datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S")
    local = utc.replace(tzinfo=timezone.utc).astimezone(TZ)
    return local.strftime("%Y-%m-%d %H:%M")


def loadPending():
    if not os.path.isfile(PENDING_FILE):
        return None
    try:
        with open(PENDING_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"Cannot read {PENDING_FILE}: {e}")
        return None


def savePending(msgType, subject, template, keys, note):
    with open(PENDING_FILE, "w", encoding="utf-8") as f:
        json.dump({"msgType": msgType, "subject": subject, "template": template,
                   "keys": list(keys), "note": note, "savedAt": str(datetime.now())},
                  f, ensure_ascii=False, indent=1)


class LocalSender:
    def __init__(self, root):
        self.root = root
        self.db = None
        self.userList = {}
        self.previewIndex = 0
        self.sending = False
        self.resuming = False  # True while userList holds a resumed pending send
        self.events = queue.Queue()  # worker threads -> GUI thread
        self.writer = EmailWriter()

        with open("text/text.json", "r", encoding="utf-8") as f:
            self.text = json.load(f)[LANG]

        self.buildUi()
        self.root.after(100, self.pollEvents)
        threading.Thread(target=self.loadDb, daemon=True).start()

    # ---------------------------------------------------------------- UI
    def buildUi(self):
        t = self.text
        self.root.title("HKMCC Library")
        self.root.geometry("820x860")
        self.root.columnconfigure(0, weight=1)

        top = ttk.Frame(self.root, padding=6)
        top.grid(row=0, column=0, sticky="ew")
        for msgType, (labelKey, _, _) in MESSAGE_TYPES.items():
            ttk.Button(top, text=t[labelKey],
                       command=lambda m=msgType: self.loadTemplate(m)).grid(row=0, column=msgType, padx=4)
        ttk.Button(top, text=t["clear"], command=self.clearText).grid(row=0, column=3, padx=4)

        self.receiver = tk.IntVar(value=GENERAL)
        for msgType, labelKey in RECEIVER_LABELS.items():
            ttk.Radiobutton(top, text=t[labelKey], variable=self.receiver, value=msgType,
                            command=self.setReceiver).grid(row=1, column=msgType, pady=4)

        self.subject = ttk.Entry(self.root, width=100)
        self.subject.grid(row=1, column=0, sticky="ew", padx=6)

        self.body = scrolledtext.ScrolledText(self.root, width=100, height=18, undo=True)
        self.body.grid(row=2, column=0, sticky="nsew", padx=6, pady=4)

        nav = ttk.Frame(self.root, padding=(6, 0))
        nav.grid(row=3, column=0, sticky="ew")
        nav.columnconfigure(0, weight=1)
        self.state = ttk.Label(nav, text="")
        self.state.grid(row=0, column=0, sticky="w")
        ttk.Button(nav, text="⟳ " + t["preview"], command=self.setPreview).grid(row=0, column=1)
        ttk.Button(nav, text=t["prev"], command=lambda: self.movePreview(-1)).grid(row=0, column=2)
        ttk.Button(nav, text=t["next"], command=lambda: self.movePreview(1)).grid(row=0, column=3)

        self.preview = scrolledtext.ScrolledText(self.root, width=100, height=18, state="disabled")
        self.preview.grid(row=4, column=0, sticky="nsew", padx=6, pady=4)
        self.root.rowconfigure(2, weight=1)
        self.root.rowconfigure(4, weight=1)

        bottom = ttk.Frame(self.root, padding=6)
        bottom.grid(row=5, column=0, sticky="ew")
        bottom.columnconfigure(0, weight=1)
        self.testMode = tk.BooleanVar(value=True)
        ttk.Checkbutton(bottom, text="Test mode (log only, do not send)",
                        variable=self.testMode).grid(row=0, column=0, sticky="w")
        self.progress = ttk.Progressbar(bottom, length=200)
        self.progress.grid(row=0, column=1, padx=6)
        self.sendBtn = ttk.Button(bottom, text=t["send"], command=self.send, state="disabled")
        self.sendBtn.grid(row=0, column=2)

    def setState(self, msg):
        self.state.config(text=msg)

    def pollEvents(self):
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "state":
                    self.setState(value)
                elif kind == "dbReady":
                    self.db = value
                    self.sendBtn.config(state="normal")
                    self.setReceiver()
                    self.offerResume()
                elif kind == "progress":
                    self.progress.config(value=value)
                elif kind == "error":
                    messagebox.showerror("Error", value)
                elif kind == "sendDone":
                    summary, remaining = value if isinstance(value, tuple) else (value, None)
                    self.sending = False
                    self.sendBtn.config(state="normal")
                    if remaining is not None:
                        # Real send finished: keep only recipients that did not get the mail,
                        # so pressing Send again cannot email anyone twice.
                        self.userList = {k: self.userList[k] for k in remaining if k in self.userList}
                        self.resuming = bool(remaining)
                        self.previewIndex = 0
                        self.setPreview()
                    self.setState(summary.splitlines()[0])
                    messagebox.showinfo(self.text["confirm"], summary)
        except queue.Empty:
            pass
        self.root.after(100, self.pollEvents)

    # ---------------------------------------------------------------- data
    def loadDb(self):
        self.events.put(("state", "Connecting to MongoDB..."))
        try:
            db = connectDb()
        except Exception as e:
            self.events.put(("state", "DB connection failed"))
            self.events.put(("error", f"Failed to open MongoDB:\n{e}"))
            return
        self.events.put(("dbReady", db))

    def loadTemplate(self, msgType):
        _, subjectKey, template = MESSAGE_TYPES[msgType]
        with open(os.path.join("text", template), "r", encoding="utf-8") as f:
            content = f.read()
        self.subject.delete(0, tk.END)
        self.subject.insert(0, self.text[subjectKey])
        self.body.delete("1.0", tk.END)
        self.body.insert(tk.END, content)
        if self.receiver.get() != msgType:
            self.receiver.set(msgType)
            self.setReceiver()
        else:
            self.setPreview()

    def clearText(self):
        self.subject.delete(0, tk.END)
        self.body.delete("1.0", tk.END)
        self.setPreview()

    def receiverList(self, msgType):
        today = datetime.now(tz=TZ).date()
        if msgType == COURTESY:
            return self.db.getRecentDueDate(today, INTERVAL_DAYS)
        if msgType == HISTORY:
            return self.db.getRecentActivity(today, INTERVAL_DAYS)
        return self.db.getAllUsers()

    def setReceiver(self):
        if not self.db:
            return
        self.resuming = False
        self.userList = self.receiverList(self.receiver.get())
        self.previewIndex = 0
        self.setPreview()

    def offerResume(self):
        pending = loadPending()
        if not pending or not pending.get("keys"):
            return
        msg = (f"An unfinished send was saved on {pending.get('savedAt', '?')[:16]}.\n"
               f"{pending.get('note', '')}\n\n"
               f"Subject: {pending.get('subject', '')}\n"
               f"Remaining recipients: {len(pending['keys'])}\n\n"
               "Load it now so you can resume sending?")
        if not messagebox.askyesno("Resume", msg):
            return
        msgType = pending.get("msgType", GENERAL)
        self.receiver.set(msgType)
        self.subject.delete(0, tk.END)
        self.subject.insert(0, pending.get("subject", ""))
        self.body.delete("1.0", tk.END)
        self.body.insert(tk.END, pending.get("template", ""))
        current = self.receiverList(msgType)
        self.userList = {k: current[k] for k in pending["keys"] if k in current}
        missing = len(pending["keys"]) - len(self.userList)
        self.resuming = True
        self.previewIndex = 0
        self.setPreview()
        if missing:
            messagebox.showwarning("Resume", f"{missing} saved recipient(s) are no longer in this group and were dropped.")

    def getBody(self, entry, msgType, template):
        context = {
            "user": {"id": entry["id"], "name": entry["name"]},
            "content": "",
        }
        if msgType == COURTESY:
            context["content"] = "".join(
                self.writer.Render("item.txt", log) for log in entry.get("rent", []))
        elif msgType == HISTORY:
            checkout, checkin = "", ""
            for log in entry.get("rent", []):
                book = self.writer.Render("book.txt", log)
                if log["log"]["book_state"] == 0:
                    checkin += book
                elif log["log"]["book_state"] == 1:
                    checkout += book
            context.update({"checkout": checkout, "checkin": checkin})
        return self.writer.RenderString(template, context)

    # ---------------------------------------------------------------- preview
    def movePreview(self, step):
        self.previewIndex += step
        self.setPreview()

    def setPreview(self):
        keys = list(self.userList)
        self.preview.config(state="normal")
        self.preview.delete("1.0", tk.END)
        if not keys:
            self.preview.config(state="disabled")
            self.setState(f"Receive count: 0")
            return
        self.previewIndex %= len(keys)
        entry = self.userList[keys[self.previewIndex]]
        try:
            msg = self.getBody(entry, self.receiver.get(), self.body.get("1.0", "end-1c"))
        except Exception as e:
            msg = f"Template error: {e}"
        self.preview.insert(tk.END, f"To: {entry['name']} <{entry['email']}>\n")
        self.preview.insert(tk.END, f"Subject: {self.subject.get()}\n" + "-" * 24 + "\n")
        self.preview.insert(tk.END, msg)
        self.preview.config(state="disabled")
        self.setState(f"{self.text['preview']} {self.previewIndex + 1} / {len(keys)}")

    # ---------------------------------------------------------------- send
    def send(self):
        if self.sending or not self.userList:
            return
        subject = self.subject.get().strip()
        template = self.body.get("1.0", "end-1c")
        if not subject or not template.strip():
            messagebox.showwarning(self.text["confirm"], "Subject and body are required.")
            return
        test = self.testMode.get()
        msg = self.text["askToConfirm"].format(len(self.userList))
        if test:
            msg += "\n\n[TEST MODE: nothing will actually be sent]"
        if not messagebox.askokcancel(title=self.text["confirm"], message=msg):
            return
        self.sending = True
        self.sendBtn.config(state="disabled")
        users = dict(self.userList)
        msgType = self.receiver.get()
        threading.Thread(target=self.sendThread,
                         args=(users, msgType, subject, template, test, self.resuming),
                         daemon=True).start()

    def sendThread(self, users, msgType, subject, template, test, resuming):
        sent, skipped = 0, 0
        failed = []
        stopNote = None
        try:
            gmail = GMail(loadToken())
        except Exception as e:
            self.events.put(("error", f"Gmail login failed:\n{e}"))
            self.events.put(("sendDone", "Send aborted"))
            return

        keys = list(users)
        total = len(keys)
        with open(LOG_FILE, "a", encoding="utf-8") as log:
            log.write(f"{datetime.now()} localSender test={test} resume={resuming} recipients={total}\n"
                      + "=" * 30 + "\n")
            for i, key in enumerate(keys):
                user = users[key]
                toaddr = (user.get("email") or "").strip()
                self.events.put(("state", f"Send {key} {toaddr} ({i + 1}/{total})"))
                self.events.put(("progress", 100 * (i + 1) / total))
                if not toaddr:
                    skipped += 1
                    continue
                try:
                    content = self.getBody(user, msgType, template)
                    message = gmail.CreateMessage(GOOGLE_ACCOUNT, toaddr, subject, content)
                    if not test:
                        gmail.SendMessage(GOOGLE_ACCOUNT, message, raise_errors=True)
                    log.write(f"--- TO {key} <{toaddr}>\n{content}\n")
                    log.flush()
                    sent += 1
                except HttpError as e:
                    if isQuotaError(e):
                        stopNote = f"Gmail sending limit reached. Retry after {retryAfterText(e)}."
                        failed.extend(keys[i:])  # this one and everyone after it
                        log.write(f"--- STOPPED at {key}: {stopNote}\n")
                        break
                    failed.append(key)
                    print(f"Exception while sending to {key} ({e})")
                except Exception as e:
                    failed.append(key)
                    print(f"Exception while sending to {key} ({e})")
                time.sleep(0 if test else SEND_DELAY)

        if not test:
            if failed:
                savePending(msgType, subject, template, failed,
                            stopNote or f"{len(failed)} message(s) failed.")
            elif resuming and os.path.isfile(PENDING_FILE):
                os.remove(PENDING_FILE)

        verb = "Prepared (test)" if test else "Sent"
        summary = f"{verb}: {sent}, skipped (no email): {skipped}, not sent: {len(failed)}"
        if stopNote:
            summary = f"{stopNote}\n\n{summary}"
        if failed and not test:
            summary += f"\n\nThe {len(failed)} unsent recipient(s) were saved; restart this tool after the retry time to resume."
        self.events.put(("sendDone", (summary, None if test else failed)))


if __name__ == "__main__":
    root = tk.Tk()
    LocalSender(root)
    root.mainloop()
