# helpers/paths.py
#
# Path helpers shared by scene processing and all discovery modules.

import os
import re

import config


def translate_path(stash_path):
    """
    Translate a path as Stash sees it into a path on this machine using
    config.translations.

    Only prefixes are matched (a directory named like a mount point in the middle
    of a path is left alone). When several entries share the same 'orig' prefix,
    the first one whose translated file actually exists wins, so alternative
    local mount points can be listed one after another.
    """
    candidates = []
    for t in config.translations:
        if stash_path.startswith(t['orig']):
            candidates.append(t['local'] + stash_path[len(t['orig']):])
    if not candidates:
        return stash_path
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    return candidates[0]


def is_excluded(stash_path):
    """True when the (untranslated) Stash path falls under config.excluded_paths."""
    return any(stash_path.startswith(ep) for ep in (config.excluded_paths or []))


def path_filters():
    """The --path-filter texts (config.path_filter: a string or a list), [] when unset."""
    value = getattr(config, "path_filter", None)
    if not value:
        return []
    return [value] if isinstance(value, str) else [t for t in value if t]


def path_filter_regex():
    """
    Stash path regex for --path-filter: any of the texts anywhere in the path,
    ignoring case (Go regexp syntax). None when no filter is set.
    """
    texts = path_filters()
    if not texts:
        return None
    return "(?i)(" + "|".join(re.escape(t) for t in texts) + ")"


def matches_path_filter(stash_path):
    """Client-side --path-filter check (the same rule as path_filter_regex)."""
    texts = path_filters()
    if not texts:
        return True
    path = (stash_path or "").lower()
    return any(t.lower() in path for t in texts)
