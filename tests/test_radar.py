"""Prove di "Fuori dai radar": regole di ingresso, termometro, memoria,
riga di stato, archivio settimanale e controllo manuale."""

from datetime import timedelta

import pytest

from giornalize import archivio, radar, raccolta
from giornalize.sito import Costruttore
from giornalize.termometro import Esito, Uscita


VARIANTE_A = {"categorie": ["Testate online e settimanali", "Inchiesta e fact-checking", "Divulgatori social"],
              "canali": []}
VARIANTE_B = {"categorie": ["Inchiesta e fact-checking"], "canali": ["instagram"]}


@pytest.fixture(autouse=True)
def variante_a(config):
    """Le prove partono dalla variante A (la più larga); quella attiva in
    config.yaml si prova a parte."""
    config.impostazioni["fuori_dai_radar"]["da_soli"] = dict(VARIANTE_A)


def notizia(i, fonte, titolo, link, ore, ora, canale="rss", estratto=""):
    return {"id": f"x{i}", "fonte": fonte, "titolo": titolo, "estratto": estratto, "link": link,
            "pubblicato": raccolta.iso(ora - timedelta(hours=ore)), "raccolto": raccolta.iso(ora), "canale": canale}


@pytest.fixture
def notizie_radar(ora):
    return [
        # 1. inchiesta di una sola fonte, nessun grande: entra (variante A e B)
        notizia(1, "irpimedia", "Spyware, una falsa app del Viminale prendeva di mira i richiedenti asilo",
                "https://irpimedia.example.it/spyware-viminale", 10, ora),
        # 2. opinione: non conta
        notizia(2, "valigiablu", "Perché il decreto sicurezza è sbagliato: il commento",
                "https://valigiablu.example.it/opinioni/decreto", 9, ora),
        # 3. genere escluso (spettacolo)
        notizia(3, "torcha", "Robert Pattinson sarà il nuovo James Bond nel film di Villeneuve",
                "https://www.instagram.com/p/BOND/", 8, ora, canale="instagram"),
        # 4. post sponsorizzato
        notizia(4, "factanza", "Le liste d'attesa negli ospedali pugliesi superano i sedici mesi",
                "https://www.instagram.com/p/SPONSOR/", 7, ora, canale="instagram",
                estratto="Un carosello realizzato in collaborazione con Marca Farmaceutica"),
        # 5-7. storia raccontata da due grandi: non entra
        notizia(5, "will", "Sciopero dei treni venerdì, cosa sapere sulle fasce garantite",
                "https://will.example.it/sciopero-treni", 6, ora),
        notizia(6, "ansa", "Sciopero dei treni venerdì, le fasce garantite",
                "https://ansa.example.it/sciopero-treni", 6, ora),
        notizia(7, "corriere", "Sciopero treni venerdì: fasce garantite e rimborsi",
                "https://corriere.example.it/sciopero-treni", 5, ora),
        # 8. un solo quotidiano locale: non basta
        notizia(8, "localea", "Bari, chiusa la mensa della scuola Mazzini per infiltrazioni d'acqua",
                "https://localea.example.it/news/bari/mensa-mazzini", 5, ora),
        # 9-10. due quotidiani locali di editori diversi: entra in "Dai territori"
        notizia(9, "localea", "Foggia, risonanza magnetica fissata a marzo 2028 per una paziente con tumore",
                "https://localea.example.it/news/bari/foggia-risonanza-2028", 4, ora),
        notizia(10, "localeb", "Foggia, tumore al cervello: risonanza magnetica fissata a marzo 2028",
                "https://localeb.example.it/puglia/foggia/risonanza-2028", 3, ora),
        # 11. locale fuori dalle sezioni di cronaca locale (ultima ora)
        notizia(11, "localea", "Tajani posta foto con il nuovo cane Argo dopo gli attacchi hacker",
                "https://localea.example.it/news/ultima-ora/tajani-cane", 3, ora),
        # 12. debunking: va in "Falsi in circolazione"
        notizia(12, "facta", "È falso che il video del ponte crollato sia di questa settimana",
                "https://facta.example.it/ponte-video-falso", 2, ora),
        # 13. divulgatore con un sito, da solo: entra solo nella variante A
        notizia(13, "nicolaporro", "Garage sotterranei e condominio, ecco chi paga le corsie comuni",
                "https://nicolaporro.example.it/garage-condominio", 2, ora),
    ]


def _storie(config, tmp_path, notizie, ora):
    archivio.scrivi(tmp_path / "data" / "notizie.json", notizie, ora)
    costruttore = Costruttore(config, tmp_path / "data", tmp_path / "site")
    return costruttore.storie(costruttore.notizie_valide())


def test_regole_di_ingresso(config, tmp_path, ora, notizie_radar):
    storie = _storie(config, tmp_path, notizie_radar, ora)
    esito = radar.valuta(storie, radar.Regole(config))
    principali = {c.principale["id"]: c for c in esito.candidati}
    assert set(principali) == {"x1", "x9", "x12", "x13"}
    assert principali["x1"].sezione == "inchieste"
    assert principali["x9"].sezione == "territori" and [n["id"] for n in principali["x9"].altre] == ["x10"]
    assert principali["x12"].sezione == "falsi"
    motivi = {n["id"]: m for n, m in esito.scarti}
    assert motivi["x2"] == "opinione, rubrica o diretta"
    assert motivi["x3"] == "genere: spettacolo e gossip"
    assert motivi["x4"] == "sponsor"
    assert motivi["x5"] == "grandi nei nostri feed"
    assert motivi["x8"] == "un solo editore locale"
    assert motivi["x11"] == "sezione locale"


def test_variante_prudente(config, tmp_path, ora, notizie_radar):
    storie = _storie(config, tmp_path, notizie_radar, ora)
    regole = radar.Regole(config, da_soli=VARIANTE_B)
    principali = {c.principale["id"] for c in radar.valuta(storie, regole).candidati}
    assert principali == {"x1", "x9", "x12"}  # Nicola Porro da solo non basta più


def test_variante_attiva_in_config():
    from giornalize.config import carica
    assert carica()["fuori_dai_radar"]["da_soli"] == VARIANTE_B


def test_regole_uguali_per_tutte_le_aree(config, tmp_path, ora):
    # stessa notizia, due divulgatori di aree opposte: stesso trattamento, in tutte e due le varianti
    for variante, attese in ((VARIANTE_A, ["x1"]), (VARIANTE_B, [])):
        for fonte in ("progressista", "nicolaporro"):
            n = notizia(1, fonte, "Il comune di Roma taglia le corse notturne degli autobus in periferia",
                        f"https://{fonte}.example.it/bus-notturni", 2, ora)
            storie = _storie(config, tmp_path, [n], ora)
            regole = radar.Regole(config, da_soli=variante)
            assert [c.principale["id"] for c in radar.valuta(storie, regole).candidati] == attese


class TermometroFinto:
    """Risponde secondo un dizionario titolo -> grandi testate trovate (o None = errore)."""

    def __init__(self, risposte):
        self.risposte = risposte
        self.chiamate = []

    def controlla(self, titolo, dal, al):
        self.chiamate.append(titolo)
        grandi = self.risposte.get(titolo, [])
        if grandi is None:
            return Esito(servizio="google_news", domanda=titolo, riuscito=False, errore="google_news ha risposto 503")
        return Esito(servizio="google_news", domanda=titolo, riuscito=True, risultati=len(grandi),
                     grandi=[Uscita(testata=t, dominio="x.it", titolo=titolo, link=f"https://{t}.it/a", data=d)
                             for t, d in grandi])

    def coperta(self, esito):
        return esito.riuscito and len(esito.grandi) >= 2


def test_termometro_memoria_e_riga_di_stato(config, tmp_path, ora, notizie_radar):
    config.impostazioni["termometro"]["attivo"] = True
    storie = _storie(config, tmp_path, notizie_radar, ora)
    valutazione = radar.valuta(storie, radar.Regole(config))
    dopo_un_giorno = raccolta.iso(ora + timedelta(days=1))
    termometro = TermometroFinto({
        # coperta: due grandi prima dell'ingresso
        "Garage sotterranei e condominio, ecco chi paga le corsie comuni": [("ANSA", raccolta.iso(ora)), ("Libero", raccolta.iso(ora))],
        # il termometro non risponde
        "È falso che il video del ponte crollato sia di questa settimana": None,
    })
    stato = radar.StatoRadar(tmp_path / "data" / "radar")
    conto = stato.aggiorna(valutazione, storie, config, termometro, ora)
    assert conto["entrate"] == 2 and conto["coperte"] == 1 and conto["falliti"] == 1
    in_pagina = {v["id"]: v for v in stato.in_pagina()}
    assert set(in_pagina) == {"x1", "x9"}
    assert radar.riga_stato(in_pagina["x1"]).testo.startswith("Controllato ")
    assert "nessuna grande testata" in radar.riga_stato(in_pagina["x1"]).testo
    stato.salva(ora)

    # Il giorno dopo: il termometro trova il Corriere sull'inchiesta (ripresa),
    # e il fact-checking, dopo 24 ore senza risposta, entra comunque.
    stato = radar.StatoRadar(tmp_path / "data" / "radar")
    termometro.risposte["Spyware, una falsa app del Viminale prendeva di mira i richiedenti asilo"] = [
        ("Corriere della Sera", dopo_un_giorno)]
    stato.aggiorna(radar.valuta(storie, radar.Regole(config)), storie, config, termometro, ora + timedelta(days=1, hours=1))
    in_pagina = {v["id"]: v for v in stato.in_pagina()}
    riga = radar.riga_stato(in_pagina["x1"])
    assert riga.testo == "Ripresa da Corriere della Sera dopo 1 giorno"
    assert riga.link == [("Corriere della Sera", "https://Corriere della Sera.it/a")]
    assert in_pagina["x12"].get("senza_controllo")
    assert "Controllo esterno non riuscito" in radar.riga_stato(in_pagina["x12"]).testo
    # mai giudizi sul perché
    for v in in_pagina.values():
        assert "censur" not in radar.riga_stato(v).testo.lower()

    # Archivio settimanale permanente, e dopo 7 giorni la notizia esce dalla pagina.
    settimana = radar.settimana(ora)
    assert (tmp_path / "data" / "radar" / f"{settimana}.json").exists()
    stato.aggiorna(radar.Valutazione(), [], config, termometro, ora + timedelta(days=9))
    assert stato.in_pagina() == []
    assert "x1" in radar.leggi_settimana(tmp_path / "data" / "radar" / f"{settimana}.json")


def test_termometro_spento(config, tmp_path, ora, notizie_radar):
    config.impostazioni["termometro"]["attivo"] = False
    storie = _storie(config, tmp_path, notizie_radar, ora)
    stato = radar.StatoRadar(tmp_path / "data" / "radar")
    stato.aggiorna(radar.valuta(storie, radar.Regole(config)), storie, config, None, ora)
    assert {v["id"] for v in stato.in_pagina()} == {"x1", "x9", "x12", "x13"}
    assert "controllo esterno spento" in radar.riga_stato(stato.in_pagina()[0]).testo


def test_pagina_e_selezione(config, tmp_path, ora, notizie_radar):
    config.impostazioni["termometro"]["attivo"] = False
    storie = _storie(config, tmp_path, notizie_radar, ora)
    stato = radar.StatoRadar(tmp_path / "data" / "radar")
    stato.aggiorna(radar.valuta(storie, radar.Regole(config)), storie, config, None, ora)
    stato.salva(ora)

    selezione = tmp_path / "selezione.yaml"
    selezione.write_text(
        "nascondi:\n  - https://nicolaporro.example.it/garage-condominio\n"
        "note:\n  - link: https://irpimedia.example.it/spyware-viminale\n"
        "    nota: Riguarda i diritti di chi chiede asilo.\nfirma: Gabriele\n", encoding="utf-8")
    costruttore = Costruttore(config, tmp_path / "data", tmp_path / "site")
    costruttore.percorso_selezione = selezione
    costruttore.costruisci(ora)
    home = (tmp_path / "site" / "index.html").read_text(encoding="utf-8")
    assert "Spyware, una falsa app del Viminale" in home
    assert "Garage sotterranei" not in home                      # nascosta
    assert "Riguarda i diritti di chi chiede asilo." in home     # nota "perché conta"
    assert "— Gabriele" in home
    assert "Verifica tu" in home
    # ogni notizia nella sua sezione; i quotidiani locali hanno la loro pagina
    territori = (tmp_path / "site" / "territori.html").read_text(encoding="utf-8")
    assert home.index('id="inchieste"') < home.index("Spyware")
    assert 'id="territori"' not in home and "Foggia" not in home and 'href="territori.html"' in home
    assert 'id="territori"' in territori and "Foggia" in territori and "Spyware" not in territori
    settimane = (tmp_path / "site" / "settimane.html").read_text(encoding="utf-8")
    assert "settimana-" in settimane


def test_selezione_vuota_o_mancante(tmp_path):
    assert radar.leggi_selezione(tmp_path / "manca.yaml").nascoste == set()
    vuoto = tmp_path / "vuoto.yaml"
    vuoto.write_text("", encoding="utf-8")
    s = radar.leggi_selezione(vuoto)
    assert s.nascoste == set() and s.note == {} and s.firma == ""


def test_termometro_che_non_risponde(config, tmp_path, ora, notizie_radar):
    config.impostazioni["termometro"]["attivo"] = True
    storie = _storie(config, tmp_path, notizie_radar, ora)
    tutto_errore = TermometroFinto({})
    tutto_errore.controlla = lambda titolo, dal, al: Esito(servizio="google_news", domanda=titolo, riuscito=False,
                                                          errore="google_news non raggiungibile")
    stato = radar.StatoRadar(tmp_path / "data" / "radar")
    conto = stato.aggiorna(radar.valuta(storie, radar.Regole(config)), storie, config, tutto_errore, ora)
    # dopo 5 errori di fila si smette di insistere; niente entra finché non passano 24 ore
    assert conto["controlli"] == 4 and conto["falliti"] == 4 and conto["entrate"] == 0
    assert not stato.termometro_fermo(ora)
    assert stato.termometro_fermo(ora + timedelta(days=1, hours=1))


def test_data_con_l_articolo_giusto():
    assert radar._giorno("2026-12-08T10:00:00Z") == "l'8 dicembre"
    assert radar._giorno("2026-12-11T10:00:00Z") == "l'11 dicembre"
    assert radar._giorno("2026-12-09T10:00:00Z") == "il 9 dicembre"
    assert radar._giorno("2026-12-01T10:00:00Z") == "il 1° dicembre"
