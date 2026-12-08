import pytest

from giornalize import instagram, raccolta

MODULO = """### Link al post

https://www.instagram.com/p/ABC123/?utm_source=ig_web_copy_link

### Fonte

@factanza

### Titolo

Il caro affitti spiegato in cinque punti

### Riassunto

Un carosello sui prezzi degli affitti nelle città universitarie.

### Data e ora del post

_No response_
"""


def test_post_aggiunto_dal_modulo(config, ora, post_manuali_vuoti):
    notizia = instagram.aggiungi_da_modulo(MODULO, config, ora)
    assert notizia["fonte"] == "factanza"
    assert notizia["link"] == "https://www.instagram.com/p/ABC123/"
    assert notizia["canale"] == "manuale"
    assert notizia["pubblicato"] == raccolta.iso(ora.replace(second=0))  # data vuota = adesso
    # il post è nel file e viene riletto
    letti = instagram.leggi_post_manuali(config)
    assert [n["titolo"] for n in letti] == ["Il caro affitti spiegato in cinque punti"]
    assert "POST AGGIUNTI A MANO" in post_manuali_vuoti.read_text(encoding="utf-8")
    # lo stesso link non si aggiunge due volte
    with pytest.raises(instagram.ErrorePost, match="già stato aggiunto"):
        instagram.aggiungi_da_modulo(MODULO, config, ora)


def test_modulo_con_errori_spiegati(config, ora):
    with pytest.raises(instagram.ErrorePost, match="non trovo la fonte"):
        instagram.aggiungi_da_modulo(MODULO.replace("@factanza", "Pagina Sconosciuta"), config, ora)
    with pytest.raises(instagram.ErrorePost, match="data"):
        instagram.aggiungi_da_modulo(MODULO.replace("_No response_", "ieri sera"), config, ora)
    with pytest.raises(instagram.ErrorePost, match="link"):
        instagram.aggiungi_da_modulo(MODULO.replace("https://www.instagram.com/p/ABC123/", "instagram"), config, ora)


def test_post_scritti_male_saltati(config, post_manuali_vuoti):
    post_manuali_vuoti.write_text(
        """
- fonte: torcha
  link: https://www.instagram.com/p/UNO/
  titolo: Post giusto
  data: 2026-10-17 10:00
- fonte: torcha
  link: https://www.instagram.com/p/DUE/
  titolo: Post senza data
""", encoding="utf-8")
    notizie = instagram.leggi_post_manuali(config)
    assert [n["titolo"] for n in notizie] == ["Post giusto"]
    assert notizie[0]["pubblicato"] == "2026-10-17T08:00:00Z"  # ora italiana -> UTC


def test_titolo_dalla_didascalia():
    # prima frase sotto i 50 caratteri circa: si unisce alla seconda
    titolo, resto = instagram.titolo_da_didascalia(
        "Cosa sappiamo dello sciopero di venerdì 🚆\n\nTreni e bus fermi per 24 ore. #sciopero @trenitalia"
    )
    assert titolo == "Cosa sappiamo dello sciopero di venerdì. Treni e bus fermi per 24 ore."
    assert resto == ""
    titolo, resto = instagram.titolo_da_didascalia(
        "Il governo ha approvato il decreto sui trasporti pubblici locali per il 2027.\nCosa cambia per i pendolari."
    )
    assert titolo == "Il governo ha approvato il decreto sui trasporti pubblici locali per il 2027."
    assert resto == "Cosa cambia per i pendolari."


def test_titolo_social_ripulito():
    # senza emoji, hashtag, inviti e MAIUSCOLE; le emoji separano le frasi
    assert instagram.titolo_social(
        "🔴 IL GOVERNO APPROVA IL DECRETO SUI TRASPORTI. Ecco cosa cambia 👇 Seguici per altri aggiornamenti! #news"
    ) == "Il governo approva il decreto sui trasporti. Ecco cosa cambia"
    assert instagram.titolo_social("Link in bio 👆 #politica") == ""
    assert instagram.titolo_social("Ci risiamo. Il Parlamento rinvia ancora la legge sul fine vita.") == (
        "Ci risiamo. Il Parlamento rinvia ancora la legge sul fine vita.")


def test_titolo_non_spezza_le_abbreviazioni():
    titolo, _ = instagram.titolo_da_didascalia(
        "La recente approvazione del D.Lgs. 36/2023 cambia le regole per i comuni. Ecco i dettagli.")
    assert titolo.startswith("La recente approvazione del D.Lgs. 36/2023 cambia le regole")
    titolo, _ = instagram.titolo_da_didascalia("Secondo l'art. 21 della Costituzione la stampa non può essere soggetta a censure.")
    assert titolo == "Secondo l'art. 21 della Costituzione la stampa non può essere soggetta a censure."


def test_titolo_salta_gli_inviti():
    titolo, resto = instagram.titolo_da_didascalia(
        "Leggi l’articolo completo su actamedia.org!\nNel dibattito sull’intelligenza artificiale chi ha "
        "interessi economici giganteschi spinge per regole leggere.")
    assert titolo.startswith("Nel dibattito sull’intelligenza artificiale")
    assert "Leggi" not in titolo
    titolo, _ = instagram.titolo_da_didascalia("Swipe per scoprire tutto ➡️\nLe liste d'attesa in Puglia superano i 16 mesi per una risonanza.")
    assert titolo == "Le liste d'attesa in Puglia superano i 16 mesi per una risonanza."


def test_ricostruisci_post_salvati():
    titolo, resto = instagram.ricostruisci({
        "titolo": "Strage a Cracovia, in Polonia.",
        "estratto": "Un 25enne ha aperto il fuoco sulla folla nella piazza principale della città.",
    })
    assert titolo == "Strage a Cracovia, in Polonia. Un 25enne ha aperto il fuoco sulla folla nella piazza principale della città."
    # l'estratto salvato era tagliato: il nuovo estratto lo dice con i puntini
    _, resto = instagram.ricostruisci({
        "titolo": "Le liste d'attesa negli ospedali pugliesi superano ormai i sedici mesi per una risonanza.",
        "estratto": "La Regione promette un piano straordinario entro marzo. Intanto i pazienti…",
    })
    assert resto == "La Regione promette un piano straordinario entro marzo. Intanto i pazienti…"


def test_scarto_didascalie():
    formule = ["\\bin collaborazione con\\b", "#adv\\b", "\\b(paid )?partnership\\b"]
    assert instagram.scarto_didascalia("Un carosello realizzato in collaborazione con Marca", formule)
    assert instagram.scarto_didascalia("Nuovi prodotti #adv", formule)
    # "partner" da solo non basta: può essere il partner di una persona
    assert not instagram.scarto_didascalia("Una persona su tre controlla il telefono del partner", formule)


class _Risposta:
    def __init__(self, dati, codice=200):
        self._dati, self.status_code, self.content = dati, codice, b"x"

    def json(self):
        return self._dati

    def raise_for_status(self):
        if self.status_code >= 400:
            raise raccolta.requests.HTTPError(response=self)


def test_api_instagram(config, ora, monkeypatch):
    fonte = config.fonti_per_id["torcha"]
    fonte.instagram, fonte.instagram_api, fonte.feed, fonte.sito = "@torcha", True, [], ""
    # senza i segreti l'API resta spenta
    _, stato = raccolta.raccogli_fonte(fonte, config, ora)
    assert stato["esito"] == "nessun_canale"

    monkeypatch.setenv("INSTAGRAM_TOKEN", "segreto")
    monkeypatch.setenv("INSTAGRAM_ACCOUNT_ID", "123")
    chiamate = []

    def get_finto(url, params, timeout):
        chiamate.append((url, params))
        return _Risposta({"business_discovery": {"media": {"data": [
            {"caption": "Manovra, cosa cambia per i giovani\nLe misure spiegate. #manovra",
             "permalink": "https://www.instagram.com/p/XYZ/", "timestamp": "2026-10-17T10:00:00+0000"},
            {"caption": "", "permalink": "https://www.instagram.com/p/VUOTO/", "timestamp": "2026-10-17T09:00:00+0000"},
        ]}}})

    monkeypatch.setattr(instagram.requests, "get", get_finto)
    notizie, stato = raccolta.raccogli_fonte(fonte, config, ora)
    assert stato["esito"] == "ok"
    assert [(n["titolo"], n["estratto"], n["canale"]) for n in notizie] == [
        ("Manovra, cosa cambia per i giovani. Le misure spiegate.", "", "instagram")]
    assert "business_discovery.username(torcha)" in chiamate[0][1]["fields"]

    monkeypatch.setattr(instagram.requests, "get", lambda url, params, timeout: _Risposta(
        {"error": {"message": "Invalid user id"}}, 400))
    notizie, stato = raccolta.raccogli_fonte(fonte, config, ora)
    assert stato["esito"] == "errore" and "Invalid user id" in stato["errori"][0]


def test_codice_scaduto_spiegato(config, ora, monkeypatch):
    fonte = config.fonti_per_id["torcha"]
    fonte.instagram, fonte.instagram_api, fonte.feed, fonte.sito = "@torcha", True, [], ""
    monkeypatch.setenv("INSTAGRAM_TOKEN", "vecchio")
    monkeypatch.setenv("INSTAGRAM_ACCOUNT_ID", "123")
    monkeypatch.setattr(instagram.requests, "get", lambda url, params, timeout: _Risposta(
        {"error": {"message": "Error validating access token: Session has expired",
                   "type": "OAuthException", "code": 190}}, 400))
    _, stato = raccolta.raccogli_fonte(fonte, config, ora)
    assert stato["esito"] == "errore"
    assert "va rinnovato" in stato["errori"][0]
