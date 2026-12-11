# -*- coding: utf-8 -*-
"""工程模式密碼管理。

密碼不寫在程式碼裡，而是以 PBKDF2-SHA256 雜湊（加鹽）存在程式旁的 pn532_password.json。
找不到設定檔時使用初始密碼 00000000。
"""

import hashlib
import hmac
import json
import os
import secrets
import sys

DEFAULT_PASSWORD = "00000000"
PASSWORD_FILE = "pn532_password.json"
ITERATIONS = 200_000
MIN_LENGTH = 4


def base_dir():
    """程式所在資料夾（打包成 exe 時為 exe 所在資料夾）。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def password_path():
    return os.path.join(base_dir(), PASSWORD_FILE)


def _hash(password, salt, iterations=ITERATIONS):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)


def _load():
    try:
        with open(password_path(), "r", encoding="utf-8") as f:
            d = json.load(f)
        return bytes.fromhex(d["salt"]), bytes.fromhex(d["hash"]), int(d.get("iterations", ITERATIONS))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise RuntimeError("密碼設定檔 %s 損毀或無法讀取：%s" % (PASSWORD_FILE, e))


def verify_password(password):
    """檢查密碼是否正確。沒有設定檔時以初始密碼比對。"""
    stored = _load()
    if stored is None:
        return hmac.compare_digest(password.encode("utf-8"), DEFAULT_PASSWORD.encode("utf-8"))
    salt, digest, iterations = stored
    return hmac.compare_digest(_hash(password, salt, iterations), digest)


def set_password(new_password):
    """設定新密碼（寫入設定檔）。"""
    if len(new_password) < MIN_LENGTH:
        raise ValueError("新密碼至少要 %d 個字元" % MIN_LENGTH)
    salt = secrets.token_bytes(16)
    data = {"salt": salt.hex(), "hash": _hash(new_password, salt).hex(), "iterations": ITERATIONS}
    path = password_path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)  # 先寫暫存檔再取代，避免寫到一半損毀


def reset_password():
    """刪除設定檔，恢復初始密碼。"""
    try:
        os.remove(password_path())
    except FileNotFoundError:
        pass
