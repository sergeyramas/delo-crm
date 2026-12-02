#!/usr/bin/env python3
"""CLI: миграция унаследованных согласий на ПДн в needs_reconfirm и откат по batch_id.

    python tools/migrate_legacy_consents.py up [--all] [--batch-id ID]
    python tools/migrate_legacy_consents.py down --batch-id ID

up без --all трогает только учебные данные. С --all — все унаследованные согласия наёмных водителей
и перевозчиков; на боевых данных работает только при PD_CONSENT_BLANK_APPROVED=1.
Обе подкоманды выполняются в одной транзакции и печатают JSON с batch_id и счётчиками.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.checklist import (  # noqa: E402
    migrate_legacy_consents_to_reconfirm,
    rollback_legacy_consents_migration,
)
from app.config import Settings  # noqa: E402
from app.db import Database  # noqa: E402
from app.logic import ApiError  # noqa: E402


def _counts(result: dict) -> dict:
    """Любые списки результата превращаются в счётчики; batch_id и скаляры остаются как есть."""
    out: dict = {}
    for key, value in result.items():
        if isinstance(value, (list, tuple, set)):
            out[f"{key}_count"] = len(value)
        else:
            out[key] = value
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    up = sub.add_parser("up", help="перевести унаследованные согласия в needs_reconfirm")
    up.add_argument("--all", action="store_true", help="не только учебные данные (боевые — после PD_CONSENT_BLANK_APPROVED=1)")
    up.add_argument("--batch-id", default="", help="идентификатор партии; по умолчанию генерируется")
    down = sub.add_parser("down", help="откатить партию миграции")
    down.add_argument("--batch-id", required=True, help="идентификатор партии, выданный командой up")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    db = Database(Settings.from_env())
    db.init()
    try:
        with db.tx() as conn:
            if args.command == "up":
                result = migrate_legacy_consents_to_reconfirm(
                    conn,
                    batch_id=args.batch_id or None,
                    training_only=not args.all,
                    # Без include_all_hired: сохраняется фильтр consent_status != 'confirmed',
                    # лично подтверждённые согласия наёмных водителей не сбрасываются.
                )
            else:
                result = rollback_legacy_consents_migration(conn, args.batch_id)
    except ApiError as exc:
        print(json.dumps({"ok": False, "status": exc.status, "error": exc.message}, ensure_ascii=False), file=sys.stderr)
        return 2
    payload = {"ok": True, "command": args.command, **_counts(result)}
    payload.setdefault("batch_id", args.batch_id)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
