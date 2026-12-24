"""The doctor's Python check follows requires-python (#188)."""
from collections import namedtuple
from unittest.mock import patch

from carta.install.preflight import PreflightChecker


_V = namedtuple("_V", "major minor micro")


def _check(version):
    checker = PreflightChecker.__new__(PreflightChecker)
    with patch("carta.install.preflight.sys") as fake_sys:
        fake_sys.version_info = version
        return checker._check_python_version()


def test_python_310_fails():
    assert _check(_V(3, 10, 14)).status == "fail"


def test_python_311_passes():
    assert _check(_V(3, 11, 0)).status == "pass"
