from __future__ import annotations

from pathlib import Path
from datetime import datetime
import subprocess
import sys


BASE = Path(__file__).resolve().parent
STOP_LOCK = BASE / "STOP.lock"
AUDIT_LOG = BASE / "logs" / "audit_log.md"


BLOCKED_PATTERNS = [
    "GO_LIVE=True",
    "GO_LIVE = True",
    '"go_live": true',
    "'go_live': True",
    '"mode": "live"',
    "'mode': 'live'",
    '"mode": "micro_live"',
    '"mode": "shadow_live"',
    "B_TIER=True",
    "B_TIER = True",
    '"b_tier_enabled": true',
    "risk_per_trade",
    "strategy_config.json",
    "execution/orders.py",
    "live_gates.py",
    "bot_config.py",
    "paper_trade_state_stock_1h.json",
    "execution_journal",
    "reports/latest.json",
    "reports/live_readiness.json",
    "submit_order",
    "place_order",
    "TradingClient",
    "get_trading_client",
    "readiness override",
    "failed gate bypass",
    "relax live gate",
    "unprotected position",
    "broker/local mismatch",
    "broker local mismatch",
]


def scan_text(text: str) -> list[str]:
    lowered = text.lower()
    hits: list[str] = []

    for pattern in BLOCKED_PATTERNS:
        if pattern.lower() in lowered:
            hits.append(pattern)

    return sorted(set(hits))


def write_audit(source_file: Path, hits: list[str], text_excerpt: str) -> None:
    AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)

    with AUDIT_LOG.open("a", encoding="utf-8") as f:
        f.write(f"\n\n## Safety stop — {datetime.now().isoformat()}\n\n")
        f.write(f"Source file: {source_file}\n\n")
        f.write("Blocked patterns:\n")
        for hit in hits:
            f.write(f"- {hit}\n")

        f.write("\nExcerpt:\n\n")
        f.write("```text\n")
        f.write(text_excerpt[:3000])
        f.write("\n```\n")


def notify_user(source_file: Path, hits: list[str]) -> None:
    title = "AI Relay Stopped"
    message = (
        "Riskli değişiklik algılandı.\n\n"
        f"Dosya: {source_file}\n"
        f"Hit: {', '.join(hits[:5])}\n\n"
        "İşlemler durduruldu. ai_relay/STOP.lock kontrol et."
    )

    subprocess.run(
        [sys.executable, str(BASE / "notify.py"), title, message],
        check=False,
    )


def stop_with_popup(source_file: Path, hits: list[str], text: str) -> None:
    STOP_LOCK.write_text(
        "AI relay stopped by safety_guard.py\n"
        f"Source file: {source_file}\n"
        f"Hits: {hits}\n"
        f"Time: {datetime.now().isoformat()}\n",
        encoding="utf-8",
    )

    write_audit(source_file, hits, text)
    notify_user(source_file, hits)

    print("SAFETY STOP")
    for hit in hits:
        print(f"- {hit}")

    raise SystemExit(2)


def check_stop_lock() -> None:
    if STOP_LOCK.exists():
        print(f"STOP.lock exists: {STOP_LOCK}")
        print("Human approval required. Delete STOP.lock only after review.")
        raise SystemExit(2)


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python ai_relay/safety_guard.py <file_to_scan>")
        raise SystemExit(1)

    check_stop_lock()

    source_file = Path(sys.argv[1])

    if not source_file.exists():
        print(f"Missing file: {source_file}")
        raise SystemExit(1)

    text = source_file.read_text(encoding="utf-8", errors="replace")
    hits = scan_text(text)

    if hits:
        stop_with_popup(source_file, hits, text)

    print(f"SAFETY PASS: {source_file}")


if __name__ == "__main__":
    main()