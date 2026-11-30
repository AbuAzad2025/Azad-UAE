"""Drift guard: storefront i18n must not diverge from the canonical catalogue."""

from __future__ import annotations

import utils.i18n as i18n_mod
import utils.shop_i18n as shop_mod


def test_shared_keys_carry_identical_translations():
    shared = set(shop_mod.STRINGS) & set(i18n_mod.TRANSLATIONS)
    divergent = [key for key in sorted(shared) if shop_mod.STRINGS[key] != i18n_mod.TRANSLATIONS[key]]
    assert divergent == [], f"divergent shared keys: {divergent}"
