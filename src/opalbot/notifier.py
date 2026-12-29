"""Telegram Bot notifier and whitelisted admin command handler."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from opalbot.models import DirectionMode, TradingMode


class TelegramNotifier:
    def __init__(
        self,
        bot_token: str,
        admin_chat_id: str,
        trading_mode: TradingMode,
        direction_mode_getter: Callable[[], DirectionMode] | None = None,
        timeout: int = 10,
    ) -> None:
        self.bot_token = bot_token.strip()
        self.admin_chat_id = str(admin_chat_id).strip()
        self.trading_mode = trading_mode
        self.direction_mode_getter = direction_mode_getter or (lambda: DirectionMode.BOTH)
        self.timeout = timeout
        self._last_update_id: int | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.admin_chat_id)

    def format_message(self, body: str) -> str:
        dir_mode = self.direction_mode_getter().value
        return f"[{self.trading_mode.value} | {dir_mode}] {body}"

    def send(self, body: str) -> bool:
        formatted = self.format_message(body)
        if not self.enabled:
            return False
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = json.dumps({"chat_id": self.admin_chat_id, "text": formatted}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status == 200
        except urllib.error.HTTPError:
            return False
        except Exception:  # noqa: BLE001
            return False

    def is_authorized(self, chat_id: str | int) -> bool:
        if not self.admin_chat_id:
            return False
        return str(chat_id).strip() == self.admin_chat_id

    def parse_command(self, chat_id: str | int, text: str) -> tuple[str, list[str]] | None:
        """Return (command, args) only if sender matches admin whitelist and message starts with '/'."""
        if not self.is_authorized(chat_id):
            return None
        stripped = (text or "").strip()
        if not stripped.startswith("/"):
            return None
        parts = stripped.split()
        cmd = parts[0].lower().split("@")[0]
        return cmd, parts[1:]

    def poll_updates(self, timeout_sec: int = 1) -> list[dict[str, Any]]:
        if not self.enabled:
            return []
        params: dict[str, Any] = {"timeout": timeout_sec}
        if self._last_update_id is not None:
            params["offset"] = self._last_update_id + 1
        url = f"https://api.telegram.org/bot{self.bot_token}/getUpdates?{urllib.parse.urlencode(params)}"
        try:
            with urllib.request.urlopen(url, timeout=timeout_sec + 5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            return []
        results = data.get("result", [])
        if results:
            self._last_update_id = max(int(item["update_id"]) for item in results)
        return results
