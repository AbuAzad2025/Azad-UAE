"""i18n helpers — gettext wrappers and dictionary t()."""

from __future__ import annotations

from unittest.mock import MagicMock


class TestGettextWrappers:
    def test_underscore_calls_gettext(self, mocker):
        mocker.patch("utils.i18n.gettext", return_value="حفظ")
        from utils.i18n import _

        assert _("Save") == "حفظ"

    def test_lazy_calls_lazy_gettext(self, mocker):
        mocker.patch("utils.i18n.lazy_gettext", return_value="lazy")
        from utils.i18n import _l

        assert _l("Save") == "lazy"


class TestGetCurrentLanguage:
    def test_reads_session_language(self, mocker):
        mocker.patch("utils.i18n.session", {"language": "en"})
        from utils.i18n import get_current_language

        assert get_current_language() == "en"

    def test_defaults_ar_on_runtime_error(self, mocker):
        mock_session = MagicMock()
        mock_session.get.side_effect = RuntimeError("no request")
        mocker.patch("utils.i18n.session", mock_session)
        from utils.i18n import get_current_language

        assert get_current_language() == "ar"

    def test_defaults_ar_when_missing(self, mocker):
        mocker.patch("utils.i18n.session", {})
        from utils.i18n import get_current_language

        assert get_current_language() == "ar"


class TestIsRtl:
    def test_arabic_is_rtl(self, mocker):
        mocker.patch("utils.i18n.get_current_language", return_value="ar")
        from utils.i18n import is_rtl

        assert is_rtl() is True

    def test_english_not_rtl(self, mocker):
        mocker.patch("utils.i18n.get_current_language", return_value="en")
        from utils.i18n import is_rtl

        assert is_rtl() is False


class TestTFunction:
    def test_known_key_arabic(self, mocker):
        mocker.patch("utils.i18n.get_current_language", return_value="ar")
        from utils.i18n import t

        assert t("Save") == "حفظ"

    def test_known_key_english(self, mocker):
        mocker.patch("utils.i18n.get_current_language", return_value="en")
        from utils.i18n import t

        assert t("Save") == "Save"

    def test_unknown_key_passthrough(self, mocker):
        mocker.patch("utils.i18n.get_current_language", return_value="ar")
        from utils.i18n import t

        assert t("UnknownKey") == "UnknownKey"

    def test_format_kwargs(self, mocker):
        mocker.patch("utils.i18n.get_current_language", return_value="en")
        from utils.i18n import t

        assert t("Hello {name}", name="Ahmad") == "Hello Ahmad"


class TestJsTranslationDict:
    def test_only_client_keys_are_injected(self):
        from utils.i18n import TRANSLATIONS, js_translation_dict

        injected = js_translation_dict()
        # A key called from sales-index.js must be available to window.t().
        assert "page_total" in injected
        assert injected["page_total"]["ar"] == TRANSLATIONS["page_total"]["ar"]
        assert all(key in TRANSLATIONS for key in injected)
        # The point of the subset is to avoid shipping the full ~660 KB map.
        assert len(injected) < len(TRANSLATIONS) / 10

    def test_every_literal_js_lookup_key_exists(self):
        import re
        from pathlib import Path

        from utils.i18n import TRANSLATIONS

        root = Path(__file__).resolve().parents[3] / "static" / "js"
        pattern = re.compile(r"""(?:window\.t|_t|_safeT)\(\s*["']([^"']{1,80})["']""")
        missing: set[str] = set()
        for source in root.rglob("*.js"):
            if "dist" in source.parts:
                continue
            for key in pattern.findall(source.read_text(encoding="utf-8", errors="ignore")):
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", key) and key not in TRANSLATIONS:
                    missing.add(key)
        assert missing == set(), f"JS lookup keys missing from the catalogue: {sorted(missing)}"
