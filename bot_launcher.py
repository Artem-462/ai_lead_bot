from __future__ import annotations

import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import messagebox, scrolledtext
except ImportError:  # pragma: no cover - headless Python without Tk
    tk = None  # type: ignore[assignment]
    messagebox = None  # type: ignore[assignment]
    scrolledtext = None  # type: ignore[assignment]

BASE_DIR = Path(__file__).resolve().parent
MAX_LOG_LINES = 1500
STOP_TIMEOUT_SEC = 5.0


def resolve_python_executable(base_dir: Path) -> Path:
    candidates = (
        base_dir / "venv" / "Scripts" / "python.exe",
        base_dir / ".venv" / "Scripts" / "python.exe",
        base_dir / "venv" / "bin" / "python",
        base_dir / ".venv" / "bin" / "python",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return Path(sys.executable)


def validate_launch_prerequisites(base_dir: Path) -> list[str]:
    missing: list[str] = []
    if not (base_dir / "main.py").is_file():
        missing.append("Файл main.py не найден")
    if not (base_dir / ".env").is_file():
        missing.append("Файл .env не найден (скопируйте .env.example в .env)")
    return missing


class BotLauncherApp:
    def __init__(self, root: tk.Tk, base_dir: Path = BASE_DIR) -> None:
        self.root = root
        self.base_dir = base_dir
        self.process: subprocess.Popen[str] | None = None
        self.log_queue: queue.Queue[str] = queue.Queue()
        self._stopping = False
        self._restart_pending = False

        self.root.title("AI Lead Bot")
        self.root.geometry("760x480")
        self.root.minsize(620, 380)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build_ui()
        self._set_status("Остановлен", "#6b7280")
        self._update_buttons()
        self._append_log("Лаунчер готов. Нажмите «▶ Запустить бота».\n")
        self.root.after(100, self._poll_state)

    def _build_ui(self) -> None:
        top_frame = tk.Frame(self.root, padx=12, pady=10)
        top_frame.pack(fill=tk.X)

        status_row = tk.Frame(top_frame)
        status_row.pack(fill=tk.X, pady=(0, 8))

        tk.Label(status_row, text="Статус:", font=("Segoe UI", 10, "bold")).pack(side=tk.LEFT)
        self.status_dot = tk.Label(status_row, text="●", font=("Segoe UI", 12))
        self.status_dot.pack(side=tk.LEFT, padx=(6, 4))
        self.status_label = tk.Label(status_row, text="", font=("Segoe UI", 10))
        self.status_label.pack(side=tk.LEFT)

        btn_row = tk.Frame(top_frame)
        btn_row.pack(fill=tk.X)

        self.start_btn = tk.Button(
            btn_row,
            text="▶ Запустить бота",
            command=self.start_bot,
            bg="#16a34a",
            fg="#ffffff",
            activebackground="#15803d",
            activeforeground="#ffffff",
            font=("Segoe UI", 10, "bold"),
            padx=12,
            pady=6,
            relief=tk.FLAT,
            cursor="hand2",
        )
        self.start_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.stop_btn = tk.Button(
            btn_row,
            text="■ Остановить",
            command=self.stop_bot,
            bg="#dc2626",
            fg="#ffffff",
            activebackground="#b91c1c",
            activeforeground="#ffffff",
            font=("Segoe UI", 10, "bold"),
            padx=12,
            pady=6,
            relief=tk.FLAT,
            cursor="hand2",
        )
        self.stop_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.restart_btn = tk.Button(
            btn_row,
            text="↻ Перезапустить",
            command=self.restart_bot,
            bg="#2563eb",
            fg="#ffffff",
            activebackground="#1d4ed8",
            activeforeground="#ffffff",
            font=("Segoe UI", 10),
            padx=10,
            pady=6,
            relief=tk.FLAT,
            cursor="hand2",
        )
        self.restart_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.clear_btn = tk.Button(
            btn_row,
            text="Очистить логи",
            command=self.clear_logs,
            font=("Segoe UI", 10),
            padx=10,
            pady=6,
            relief=tk.GROOVE,
            cursor="hand2",
        )
        self.clear_btn.pack(side=tk.RIGHT, padx=(6, 0))

        self.folder_btn = tk.Button(
            btn_row,
            text="Открыть папку",
            command=self.open_folder,
            font=("Segoe UI", 10),
            padx=10,
            pady=6,
            relief=tk.GROOVE,
            cursor="hand2",
        )
        self.folder_btn.pack(side=tk.RIGHT)

        log_frame = tk.Frame(self.root, padx=12, pady=(0, 12))
        log_frame.pack(fill=tk.BOTH, expand=True)

        self.log_text = scrolledtext.ScrolledText(
            log_frame,
            wrap=tk.WORD,
            font=("Consolas", 9),
            bg="#111827",
            fg="#e5e7eb",
            insertbackground="#e5e7eb",
            state=tk.DISABLED,
            borderwidth=0,
            padx=8,
            pady=8,
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def _is_running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def _set_status(self, text: str, color: str) -> None:
        self.status_dot.configure(fg=color)
        self.status_label.configure(text=text)

    def _update_buttons(self) -> None:
        running = self._is_running()
        if self._stopping:
            self.start_btn.configure(state=tk.DISABLED)
            self.stop_btn.configure(state=tk.DISABLED)
            self.restart_btn.configure(state=tk.DISABLED)
        elif running:
            self.start_btn.configure(state=tk.DISABLED)
            self.stop_btn.configure(state=tk.NORMAL)
            self.restart_btn.configure(state=tk.NORMAL)
        else:
            self.start_btn.configure(state=tk.NORMAL)
            self.stop_btn.configure(state=tk.DISABLED)
            self.restart_btn.configure(state=tk.DISABLED)

    def _append_log(self, text: str) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, text)
        line_count = int(self.log_text.index("end-1c").split(".")[0])
        if line_count > MAX_LOG_LINES:
            excess = line_count - MAX_LOG_LINES
            self.log_text.delete("1.0", f"{excess + 1}.0")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def clear_logs(self) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def open_folder(self) -> None:
        if hasattr(os, "startfile"):
            os.startfile(str(self.base_dir))
            return
        self._append_log(f"Папка проекта: {self.base_dir}\n")

    def _reader_loop(self, proc: subprocess.Popen[str]) -> None:
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    self.log_queue.put(line)
        except OSError:
            pass
        finally:
            if proc.stdout is not None:
                proc.stdout.close()

    def start_bot(self) -> None:
        if self._is_running() or self._stopping:
            return

        missing = validate_launch_prerequisites(self.base_dir)
        if missing:
            details = "\n".join(f"- {item}" for item in missing)
            self._set_status("Ошибка запуска", "#dc2626")
            self._append_log(f"[Лаунчер] Невозможно запустить бота:\n{details}\n")
            messagebox.showerror("Ошибка запуска", details)
            return

        python_exe = resolve_python_executable(self.base_dir)
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
        kwargs: dict[str, object] = {}
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
            if creationflags:
                kwargs["creationflags"] = creationflags

        self._set_status("Запускается...", "#d97706")
        self._append_log(f"[Лаунчер] Запуск: {python_exe} main.py\n")

        try:
            proc = subprocess.Popen(
                [str(python_exe), str(self.base_dir / "main.py")],
                cwd=str(self.base_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                **kwargs,
            )
        except OSError as exc:
            self._set_status("Ошибка запуска", "#dc2626")
            self._append_log(f"[Лаунчер] Ошибка запуска процесса: {exc}\n")
            messagebox.showerror("Ошибка запуска", str(exc))
            return

        self.process = proc
        self._set_status(f"Работает (PID: {proc.pid})", "#16a34a")
        self._update_buttons()
        threading.Thread(target=self._reader_loop, args=(proc,), daemon=True).start()

    def _terminate_process(self, proc: subprocess.Popen[str]) -> None:
        try:
            if proc.poll() is None:
                if sys.platform == "win32" and hasattr(signal, "CTRL_BREAK_EVENT"):
                    try:
                        proc.send_signal(signal.CTRL_BREAK_EVENT)
                    except OSError:
                        proc.terminate()
                else:
                    proc.terminate()
                deadline = time.monotonic() + STOP_TIMEOUT_SEC
                while proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.1)
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)
        except (OSError, subprocess.SubprocessError):
            pass

    def stop_bot(self, *, restart_after: bool = False) -> None:
        if self._stopping:
            return
        proc = self.process
        if proc is None or proc.poll() is not None:
            self.process = None
            self._set_status("Остановлен", "#6b7280")
            self._update_buttons()
            if restart_after:
                self.start_bot()
            return

        self._stopping = True
        self._restart_pending = restart_after
        self._set_status("Останавливается...", "#d97706")
        self._update_buttons()
        self._append_log("[Лаунчер] Остановка бота...\n")

        def _worker() -> None:
            self._terminate_process(proc)
            self.log_queue.put("[Лаунчер] Процесс остановлен.\n")

        threading.Thread(target=_worker, daemon=True).start()

    def restart_bot(self) -> None:
        if self._is_running():
            self.stop_bot(restart_after=True)
        else:
            self.start_bot()

    def _poll_state(self) -> None:
        while True:
            try:
                line = self.log_queue.get_nowait()
            except queue.Empty:
                break
            self._append_log(line)

        if self.process is not None:
            exit_code = self.process.poll()
            if exit_code is not None:
                was_stopping = self._stopping
                should_restart = self._restart_pending
                self.process = None
                self._stopping = False
                self._restart_pending = False
                if was_stopping:
                    self._set_status("Остановлен", "#6b7280")
                elif exit_code == 0:
                    self._set_status("Остановлен", "#6b7280")
                    self._append_log("[Лаунчер] Бот завершил работу (код 0).\n")
                else:
                    self._set_status(f"Ошибка (код {exit_code})", "#dc2626")
                    self._append_log(f"[Лаунчер] Бот аварийно завершился с кодом {exit_code}.\n")
                self._update_buttons()
                if should_restart:
                    self.start_bot()

        self.root.after(100, self._poll_state)

    def _on_close(self) -> None:
        proc = self.process
        if proc is not None and proc.poll() is None:
            if not messagebox.askyesno("Выход", "Бот сейчас запущен. Остановить его и закрыть окно?"):
                return
            self._terminate_process(proc)
        self.root.destroy()


def main() -> None:
    if tk is None:
        raise RuntimeError("Tkinter is not available in this Python installation")
    root = tk.Tk()
    BotLauncherApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
