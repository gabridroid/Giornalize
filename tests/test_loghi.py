import io
from datetime import datetime, timedelta, timezone

import pytest
import requests
from PIL import Image

from giornalize import loghi
from giornalize.config import Configurazione, Fonte

ORA = datetime(2026, 12, 8, tzinfo=timezone.utc)


def png(lato=64, colore=(200, 0, 0, 255)):
    b = io.BytesIO()
    Image.new("RGBA", (lato, lato // 2), colore).save(b, "PNG")
    return b.getvalue()


def test_icona_piu_grande_per_prima_e_niente_svg():
    html = ('<link rel="icon" sizes="32x32" href="/p.png"><link rel="icon" href="/x.svg">'
            '<link rel="apple-touch-icon" href="touch.png">')
    trovate = loghi.icone_dichiarate(html, "https://a.it/")
    assert trovate[:2] == ["https://a.it/touch.png", "https://a.it/p.png"]
    assert not any("svg" in t for t in trovate)


def test_prepara_quadrato_e_scarta_i_file_sbagliati():
    img = Image.open(io.BytesIO(loghi.prepara(png())))
    assert img.size == (loghi.LATO, loghi.LATO)
    assert img.getpixel((2, 2)) == (255, 255, 255)
    # logo bianco su trasparente: fondo scuro, altrimenti non si vede
    assert Image.open(io.BytesIO(loghi.prepara(png(colore=(255, 255, 255, 255))))).getpixel((2, 2)) != (255, 255, 255)
    for sbagliato in (b"<html>", png(16), png(colore=(0, 0, 0, 0))):
        with pytest.raises(ValueError):
            loghi.prepara(sbagliato)


def test_aggiorna_scarica_una_volta_e_resiste_agli_errori(tmp_path, monkeypatch):
    richieste = []

    def finta(url, timeout):
        richieste.append(url)
        if "rotto" in url:
            raise requests.ConnectionError()
        return png() if url.endswith(".png") else b"<html></html>"

    monkeypatch.setattr(loghi, "scarica", finta)
    monkeypatch.delenv("INSTAGRAM_TOKEN", raising=False)
    cfg = Configurazione({}, [Fonte("a", "A", "c", sito="https://a.it"), Fonte("b", "B", "c", sito="https://rotto.it"),
                              Fonte("y", "Y", "c", sito="https://www.youtube.com/@y")], [])
    assert loghi.aggiorna(cfg, tmp_path, ORA) == 1
    assert set(loghi.disponibili(cfg, tmp_path)) == {"a"}
    assert not any("youtube" in r for r in richieste)
    quante = len(richieste)
    assert loghi.aggiorna(cfg, tmp_path, ORA + timedelta(days=1)) == 0 and len(richieste) == quante


def test_iniziali():
    assert [loghi.iniziali(n) for n in ("Corriere della Sera", "ANSA", "Il Post", "L'Espresso")] == ["CS", "AN", "PO", "ES"]
