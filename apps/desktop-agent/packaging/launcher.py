"""PyInstaller entry point for JoltIQ Companion.app."""
import sys

from joltiq_agent.app import main

sys.exit(main())
