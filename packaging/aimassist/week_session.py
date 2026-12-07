#!/usr/bin/env python3
"""Cron entry: this week's session. `hermes cron` runs a script with no arguments, so the step is
the file; the work is in templates.py, the naming in templates.json beside it."""

import sys

sys.dont_write_bytecode = True

import templates

sys.exit(templates.main([], kind='week-session'))
