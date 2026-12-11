"""Verify a small operation provided by the installed dependency."""

from importlib import import_module

six = import_module("six")

assert six.ensure_text(b"reproproof") == "reproproof"
