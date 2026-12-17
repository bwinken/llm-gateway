#!/usr/bin/env python3
"""Ask the directory's change detector to send everybody again (a *resync*).

For the first switch-on of the AD detector module, and after events were
missed (the admin's Status tab says when: the webhook was switched off at
the detector for a while, or the last resync was not seen whole).

It signs in at Keycloak as the module's own client
(``AD_DETECTOR_KEYCLOAK_*``) and posts one request to the detector's
API (``AD_DETECTOR_API_URL``), for this gateway's webhook
(``AD_DETECTOR_WEBHOOK_NAME``). The detector then posts everybody to
``POST /v1/webhooks/ad-detector`` in batches, and the gateway applies them
as it applies events: people the directory reports disabled are marked (and
disabled, with ``AD_DETECTOR_MODE=enforce``), departments follow, and a
person the gateway knew who is not in a resync it saw whole is taken as
deleted, however many they are. So unlike the preflight, this one has an
effect: it asks before it does it, unless ``--yes``.

The detector takes one resync per webhook every ten minutes.

Usage:
    uv run python scripts/ad_detector_resync.py
    uv run python scripts/ad_detector_resync.py --yes
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.services import ad_detector  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Ask the detector to send everybody again to this gateway.")
    parser.add_argument("--yes", action="store_true", help="Do not ask first.")
    args = parser.parse_args()

    s = ad_detector.settings()
    reason = ad_detector.unavailable_reason(s)
    if reason is not None:
        print(f"The webhook is not served ({reason}): what the detector sent would be refused. Nothing was asked.")
        return 1
    acts = ("disabled by the gateway" if s["mode"] == "enforce" else "marked for an admin")
    print(f"The detector will send everybody to the webhook '{s['webhook_name'] or '(AD_DETECTOR_WEBHOOK_NAME is not set)'}'.")
    print(f"Accounts of people the directory reports disabled or deleted are then {acts}, and departments follow.")
    print("A person the gateway knew who is not among them is taken as deleted, however many they are.")
    if not args.yes and input("Ask for it? [y/N] ").strip().lower() not in ("y", "yes"):
        print("Nothing was asked.")
        return 1
    try:
        answer = ad_detector.resync(s)
    except ad_detector.DirectoryError as exc:
        print(f"Not done: {exc}")
        return 1
    resources = answer.get("resources") if isinstance(answer.get("resources"), dict) else {}
    print(f"Accepted: resync {answer.get('sync_id', '?')}, "
          + ", ".join(f"{count} {what}" for what, count in resources.items()) + ".")
    print("The admin's Status tab (AD detector) says whether it was seen whole.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
