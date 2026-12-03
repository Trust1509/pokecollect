"""
#139: Wer denselben Einstellungswert liest, liest ihn gleich — Einstellungsseite
und Zeitplan (`price_update_hour`) teilen sich `zahlen.einstellung_als_zahl`;
der Zeitplan kappt danach auf 0–23. Werte kommen roh aus der Datenbank, wie nach
dem Restore eines Alt-Backups (über die API ist nur 0–23 schreibbar). Erfunden.
"""

import pytest

from app.api.v1.settings import _int_or
from app.services.cron import _price_update_hour
from app.services.zahlen import einstellung_als_zahl


class _Db:
    def __init__(self, wert):
        self.wert = wert

    def get(self, _modell, _schluessel):
        class _Zeile:
            value = self.wert

        return _Zeile()


@pytest.mark.parametrize("roh, seite, lauf", [
    ("7", 7, 7), ("+7", 7, 7), ("1_0", 10, 10), (" 07 ", 7, 7), ("-1", -1, 0), ("99", 99, 23),
    ("²", 3, 3), ("abc", 3, 3), ("١٢", 12, 12),
])
def test_seite_und_zeitplan_lesen_denselben_wert(roh, seite, lauf):
    assert _int_or(roh, 3) == seite
    assert _price_update_hour(_Db(roh)) == lauf
    # Der Zeitplan ist die gekappte Seite — nie ein anderer Wert.
    assert lauf == max(0, min(23, seite))


def test_unlesbare_einstellung_meldet_sich_im_log(caplog):
    with caplog.at_level("WARNING"):
        assert einstellung_als_zahl("²", 5) == 5
    assert "Einstellung unlesbar" in caplog.text


def test_lesbare_einstellung_meldet_sich_nicht(caplog):
    with caplog.at_level("WARNING"):
        assert einstellung_als_zahl("42", 5) == 42
    assert "unlesbar" not in caplog.text
