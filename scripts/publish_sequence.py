#!/usr/bin/env python3
"""Convenience wrapper so the publisher CLI runs from a checkout without install.

All arguments are forwarded to ``prepress.publish.main``; see
``python3 scripts/publish_sequence.py --help``.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from prepress.publish import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
