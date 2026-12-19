"""Local, read-only view of remembered server identities."""

import base64
from datetime import datetime

import paramiko
from PyQt5.QtWidgets import (
    QAbstractItemView, QDialog, QHeaderView, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from core.ssh_identity import fingerprint, identity_records


class SSHIdentityDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("服务器身份与指纹")
        self.resize(800, 360)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(
            "首次连接保存身份，后续连接校验变化。首次记录的指纹可与服务器管理员提供的指纹核对。", self))
        self.table = QTableWidget(0, 4, self)
        self.table.setHorizontalHeaderLabels(["服务器", "密钥类型", "SHA256 指纹", "首次记录"])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.table)
        self.message = QLabel(self)
        layout.addWidget(self.message)
        refresh = QPushButton("刷新", self)
        refresh.clicked.connect(self.refresh)
        layout.addWidget(refresh)
        self.refresh()

    def refresh(self):
        self.table.setRowCount(0)
        try:
            records = identity_records()
            for row in records:
                key = paramiko.PKey.from_type_string(
                    row["key_type"], base64.b64decode(row["public_key"]))
                index = self.table.rowCount()
                self.table.insertRow(index)
                values = (row["hostname"], row["key_type"], fingerprint(key),
                          datetime.fromtimestamp(row["first_seen"]).strftime("%Y-%m-%d %H:%M:%S"))
                for column, value in enumerate(values):
                    self.table.setItem(index, column, QTableWidgetItem(value))
            self.message.setText("" if records else "尚无首次连接记录")
        except Exception:
            self.message.setText("身份记录读取失败，请检查本地记录文件")
