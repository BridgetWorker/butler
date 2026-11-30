#!/usr/bin/env python3
"""Cron wrapper for the Butler check-in sweep (copy to ~/.hermes/scripts/ and register as a no-agent cron job).

Edit PLUGIN_DIR to the installed plugin directory (the folder that contains the `butler` package).
Stdout is delivered verbatim by Hermes; empty stdout stays silent; a non-zero exit becomes an error alert.
The script decides whether a check-in slot is open, so a schedule such as "*/30 * * * *" is safe.
"""
import os
import sys

PLUGIN_DIR = os.environ.get('BUTLER_PLUGIN_DIR', os.path.expanduser('~/.hermes/plugins/butler'))

if PLUGIN_DIR not in sys.path:
    sys.path.insert(0, PLUGIN_DIR)

from butler.sweep import main  # noqa: E402

if __name__ == '__main__':
    sys.exit(main())
