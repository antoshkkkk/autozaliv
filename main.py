"""Окно с кнопками для автопубликации видео. Запуск: python main.py"""
import os
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import core
from uploaders import BASE, tiktok_connect, youtube_credentials

CHECK_EVERY_MS = 30_000


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Автопостинг видео")
        self.geometry("1050x620")
        self.schedule_path = os.path.join(BASE, "schedule.csv")
        self.rows = []
        self.lock = threading.Lock()  # защищает rows и запись CSV
        self.running = False
        self.logq = queue.Queue()

        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=8, pady=6)
        for text, cmd in [("Открыть расписание", self.open_schedule),
                          ("Обновить", self.reload),
                          ("Подключить аккаунты", self.connect_accounts),
                          ("Опубликовать выбранное сейчас", self.post_selected)]:
            ttk.Button(bar, text=text, command=cmd).pack(side="left", padx=3)
        self.dry = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="Тестовый режим (ничего не загружать)",
                        variable=self.dry).pack(side="left", padx=12)
        self.start_btn = ttk.Button(bar, text="▶ Старт", command=self.toggle)
        self.start_btn.pack(side="right", padx=3)

        cols = ("publish_at", "account", "title", "video_path", "status", "result")
        names = ("Время", "Аккаунт", "Название", "Файл", "Статус", "Результат")
        widths = (130, 120, 200, 260, 70, 240)
        self.tree = ttk.Treeview(self, columns=cols, show="headings", height=14)
        for c, n, w in zip(cols, names, widths):
            self.tree.heading(c, text=n)
            self.tree.column(c, width=w, anchor="w")
        self.tree.pack(fill="both", expand=True, padx=8)
        self.logbox = tk.Text(self, height=10, state="disabled")
        self.logbox.pack(fill="x", padx=8, pady=6)

        self.reload()
        self.after(200, self.drain_log)

    # --- лог (потокобезопасно через очередь)
    def log(self, msg):
        from datetime import datetime
        self.logq.put(f"[{datetime.now():%H:%M:%S}] {msg}")

    def drain_log(self):
        while not self.logq.empty():
            self.logbox.config(state="normal")
            self.logbox.insert("end", self.logq.get() + "\n")
            self.logbox.see("end")
            self.logbox.config(state="disabled")
        self.after(200, self.drain_log)

    # --- таблица
    def reload(self):
        if not os.path.exists(self.schedule_path):
            return
        with self.lock:
            self.rows = core.load_schedule(self.schedule_path)
        self.refresh_tree()

    def refresh_tree(self):
        self.tree.delete(*self.tree.get_children())
        for i, r in enumerate(self.rows):
            self.tree.insert("", "end", iid=str(i), values=(
                r["publish_at"], r["account"], r["title"], r["video_path"],
                r["status"] or "pending", r["result"]))

    def open_schedule(self):
        p = filedialog.askopenfilename(filetypes=[("CSV", "*.csv")])
        if p:
            self.schedule_path = p
            self.reload()

    # --- аккаунты
    def connect_accounts(self):
        accounts = core.load_accounts()
        if not accounts:
            messagebox.showerror("Нет аккаунтов", "Заполните accounts.json (см. README).")
            return

        def work():
            for a in accounts.values():
                try:
                    if a["platform"] == "youtube":
                        youtube_credentials(a)
                        self.log(f"YouTube «{a['name']}» подключён")
                    elif a["platform"] == "tiktok":
                        tiktok_connect(a, self.log)
                except Exception as e:
                    self.log(f"Подключение «{a['name']}»: {e}")
        threading.Thread(target=work, daemon=True).start()

    # --- публикация
    def run_rows(self, indices):
        accounts = core.load_accounts()
        for i in indices:
            with self.lock:
                row = self.rows[i]
                core.publish_row(row, accounts, self.log, self.dry.get())
                core.save_schedule(self.schedule_path, self.rows)
            self.after(0, self.refresh_tree)

    def post_selected(self):
        sel = [int(i) for i in self.tree.selection()]
        if not sel:
            return
        for i in sel:  # ручной запуск повторяет и ошибочные строки
            if self.rows[i]["status"] == "error":
                self.rows[i]["status"] = ""
        threading.Thread(target=self.run_rows, args=(sel,), daemon=True).start()

    def toggle(self):
        self.running = not self.running
        self.start_btn.config(text="■ Стоп" if self.running else "▶ Старт")
        self.log("Планировщик " + ("запущен" if self.running else "остановлен"))
        if self.running:
            self.tick()

    def tick(self):
        if not self.running:
            return
        self.reload()
        due = [i for i, r in enumerate(self.rows) if core.is_due(r)]
        if due:
            threading.Thread(target=self.run_rows, args=(due,), daemon=True).start()
        self.after(CHECK_EVERY_MS, self.tick)


if __name__ == "__main__":
    App().mainloop()
