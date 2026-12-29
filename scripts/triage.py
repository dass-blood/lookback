#!/usr/bin/env python3
import os
import sys

if sys.version_info < (3, 11):
    sys.exit("triage: needs Python 3.11 or newer")

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), ".."))

from lookback.triage import main  # noqa: E402

sys.exit(main())
