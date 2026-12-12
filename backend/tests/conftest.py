"""Test settings.

The HMI itself no longer runs simulated drivers. These tests do need them,
because no machine is attached to the test runner, so this file turns the
test-only switch on for the whole test session.
"""
import os

os.environ.setdefault("JANATICS_ALLOW_SIM", "1")
