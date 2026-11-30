#!/usr/bin/env python3
"""Cron wrapper for the Butler morning brief (copy to ~/.hermes/scripts/ and register as a no-agent cron job).

Edit PLUGIN_DIR to the installed plugin directory (the folder that contains the `butler` package).
Stdout is delivered verbatim by Hermes; empty stdout stays silent; a non-zero exit becomes an error alert.
The script decides whether today's brief is due, so a frequent schedule such as "*/15 6-10 * * *" is safe.
"""
import os
import sys

PLUGIN_DIR = os.environ.get('BUTLER_PLUGIN_DIR', os.path.expanduser('~/.hermes/plugins/butler'))

if PLUGIN_DIR not in sys.path:
    sys.path.insert(0, PLUGIN_DIR)

from butler.brief import main  # noqa: E402

if __name__ == '__main__':
    sys.exit(main())
