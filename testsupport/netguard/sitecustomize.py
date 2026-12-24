"""Install the carta test network guard in Python subprocesses started by tests.

Python imports ``sitecustomize`` at startup from ``sys.path``; the root
``conftest.py`` puts this directory on ``PYTHONPATH``. Inert unless
``CARTA_TEST_NETGUARD=1``, so a leaked ``PYTHONPATH`` changes nothing.
"""
import os

if os.environ.get("CARTA_TEST_NETGUARD") == "1":
    import carta_netguard

    carta_netguard.install()
