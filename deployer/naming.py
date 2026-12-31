"""Tournament name rules, checked before any payment is taken.

A name becomes the App Platform app ``mittab-<name>``, the database cluster
``mittab-db-<name>``, the DNS label ``<name>.<domain>`` and, with a test site,
``mittab-<name>-test``. App names must match ``[a-z][a-z0-9-]{0,30}[a-z0-9]``
(at most 32 characters), so 32 - len("mittab-") - len("-test") = 20 is the
hard limit; 19 keeps the form's existing limit and leaves the longest name,
``mittab-db-<name>-test`` (34 characters), well inside the cluster-name limit.
"""
import re

MAX_LENGTH = 19
RESERVED_SUFFIXES = ("-test",)
_NAME = re.compile(r"[a-z](?:[a-z0-9-]*[a-z0-9])?", re.ASCII)


def tournament_name_error(raw):
    """Return why ``raw`` cannot be a main tournament name, or None."""
    if not raw:
        return "Name is required"
    if not raw.isascii():
        return "Use only letters a-z, digits and hyphens"
    name = raw.lower()
    if len(name) > MAX_LENGTH:
        return f"Name must be at most {MAX_LENGTH} characters"
    # fullmatch, so a trailing newline cannot slip past "$".
    if not _NAME.fullmatch(name):
        return ("Use only letters a-z, digits and hyphens, start with a letter "
                "and do not end with a hyphen")
    if "--" in name:
        return "Do not use two hyphens in a row"
    for suffix in RESERVED_SUFFIXES:
        if name.endswith(suffix):
            return f"Names ending in '{suffix}' are reserved for test sites"
    return None
