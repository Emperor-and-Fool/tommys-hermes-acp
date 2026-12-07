#!/usr/bin/env python3
"""Cron entry: the year's project and folder — at the 1 January schedule, the new year. `hermes cron` runs a script with no arguments, so
the step is the file; the work is in templates.py, the naming in templates.json beside it."""

import sys

sys.dont_write_bytecode = True

import templates

sys.exit(templates.main([], kind='new-year'))
