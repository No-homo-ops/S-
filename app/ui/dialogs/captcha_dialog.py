from __future__ import annotations

import httpx
from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QLineEdit, QVBoxLayout

from app.vk_client.models import CaptchaChallenge, CaptchaSolution
from app.workers.tasks import run_task


class CaptchaDialog(QDialog):
    def __init__(self, challenge: CaptchaChallenge, thread_pool, parent=None):
        super().__init__(parent)
        self.challenge = challenge
        self.pool = thread_pool
        self.solution: CaptchaSolution | None = None
        self.setWindowTitle("Нужна капча")
        self.resize(360, 260)

        self.hint = QLabel("Введите текст с картинки и повторите действие.")
        self.hint.setWordWrap(True)
        self.image = QLabel("Загрузка капчи...")
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image.setMinimumHeight(120)
        self.input = QLineEdit()
        self.input.setPlaceholderText("Текст капчи")

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)

        root = QVBoxLayout(self)
        root.addWidget(self.hint)
        root.addWidget(self.image)
        root.addWidget(self.input)
        root.addWidget(buttons)
        self._load_image()

    def _load_image(self) -> None:
        url = self.challenge.img_url

        def work():
            from app.http_pool import shared_http_client

            r = shared_http_client().get(url, timeout=10.0, follow_redirects=True)
            r.raise_for_status()
            return r.content

        def on_done(data: bytes):
            pix = QPixmap()
            pix.loadFromData(data)
            if not pix.isNull():
                self.image.setPixmap(pix.scaledToHeight(120, Qt.TransformationMode.SmoothTransformation))
            else:
                self.image.setText("Не удалось отобразить капчу")

        def on_error(_err):
            self.image.setText("Не удалось загрузить капчу")

        run_task(self.pool, work, on_result=on_done, on_error=on_error)

    def _accept(self) -> None:
        key = self.input.text().strip()
        if not key:
            return
        self.solution = CaptchaSolution(sid=self.challenge.sid, key=key)
        self.accept()
