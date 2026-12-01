"""UI module: show how fresh the data is and run `update.py` from the sidebar."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import streamlit as st

from . import config
from .i18n import Lang, t

UPDATE_SCRIPT = config.ROOT / "update.py"
RESULT_KEY = "update_result"
TOKEN_FILE = Path.home() / ".tokens" / "robinhood.pickle"


def _latest_day(directory: Path) -> date | None:
    files = list(directory.glob("*.csv")) if directory.exists() else []
    return max((date.fromisoformat(f.stem) for f in files), default=None)


def _alpaca_key_present() -> bool:
    if os.environ.get("ALPACA_API_KEY"):
        return True
    env = config.ROOT / ".env"
    return env.exists() and "ALPACA_API_KEY=" in env.read_text(encoding="utf-8")


def _run_update(lang: Lang) -> tuple[int, list[str]]:
    lines: list[str] = []
    with st.status(t("u_running", lang), expanded=True) as status:
        proc = subprocess.Popen(
            [sys.executable, str(UPDATE_SCRIPT)],
            cwd=config.ROOT,
            stdin=subprocess.DEVNULL,  # never wait for a password: an expired login is reported instead
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                lines.append(line)
                status.write(line)
        code = proc.wait()
        status.update(
            label=t("u_done" if code == 0 else "u_partial" if code == 2 else "u_failed", lang),
            state="complete" if code == 0 else "error",
        )
    return code, lines


def update_panel(trades_through: date | None, lang: Lang) -> None:
    sb = st.sidebar
    sb.divider()
    sb.header(t("u_header", lang))
    market = _latest_day(config.STOCK_MINUTE_DIR / "SPY")
    sb.caption(t("u_asof", lang, trades=trades_through or "—", market=market or "—"))
    if not _alpaca_key_present():
        sb.warning(t("u_no_key", lang), icon="🔑")
    if not TOKEN_FILE.exists():
        sb.info(t("u_no_login", lang), icon="🔐")

    if sb.button(t("u_button", lang), width="stretch", key="run_update"):
        code, lines = _run_update(lang)
        st.cache_data.clear()
        st.session_state[RESULT_KEY] = (code, lines[-12:])
        st.rerun()

    if result := st.session_state.get(RESULT_KEY):
        code, lines = result
        message = t("u_done" if code == 0 else "u_partial" if code == 2 else "u_failed", lang)
        (sb.success if code == 0 else sb.warning if code == 2 else sb.error)(message)
        with sb.expander(t("u_log", lang)):
            st.code("\n".join(lines), language=None)
