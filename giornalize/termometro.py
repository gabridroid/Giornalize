"""Il termometro di "Fuori dai radar".

Un controllo esterno: cerca una notizia su un servizio che raccoglie le
notizie di tutti i giornali (Google News oppure GDELT) e conta quante
grandi testate italiane ne hanno parlato. Se sono almeno `min_grandi`
(di solito 2), la notizia è considerata "coperta" e non entra in pagina.

Il controllo è prudente: una richiesta alla volta, con una pausa tra una e
l'altra, e i risultati vengono salvati per non ripetere ricerche inutili.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import feedparser
import requests

from .testo import parole

log = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (compatible; GiornalizeBot/1.0; controllo di copertura)"

GOOGLE_NEWS = "https://news.google.com/rss/search"
GDELT = "https://api.gdeltproject.org/api/v2/doc/doc"


class ErroreTermometro(Exception):
    """Il servizio non ha risposto o ha risposto in modo inatteso."""


@dataclass
class Uscita:
    """Un articolo di una grande testata trovato dal termometro."""
    testata: str
    dominio: str
    titolo: str
    link: str
    data: str  # ISO, UTC


@dataclass
class Esito:
    servizio: str
    domanda: str
    riuscito: bool
    errore: str = ""
    risultati: int = 0                      # quanti articoli ha restituito il servizio
    grandi: list[Uscita] = field(default_factory=list)  # uno per testata, il più vecchio
    controllato: str = ""                   # ISO, UTC

    @property
    def testate(self) -> list[str]:
        return [u.testata for u in self.grandi]

    def come_dati(self) -> dict:
        return asdict(self)

    @classmethod
    def da_dati(cls, d: dict) -> "Esito":
        d = dict(d)
        d["grandi"] = [Uscita(**u) for u in d.get("grandi", [])]
        return cls(**d)


# -- parole chiave ------------------------------------------------------------

def parole_chiave(titolo: str, quante: int = 6) -> list[str]:
    """Le parole da cercare: prima i nomi propri (parole con la maiuscola
    dentro la frase, sigle), poi le parole più lunghe e quindi più specifiche."""
    forme: list[str] = []
    viste: set[str] = set()
    for _, originale in parole(titolo):
        chiave = originale.lower()
        if chiave not in viste:
            viste.add(chiave)
            forme.append(originale)
    # Numeri di 3 o 4 cifre (anni, quantità): aiutano molto a trovare la notizia.
    numeri = list(dict.fromkeys(re.findall(r"(?<![\d.,])\d{3,4}(?![\d.,]*\d)", titolo)))
    if not forme:
        return numeri[:quante]
    # La prima parola del titolo ha sempre la maiuscola: conta come nome
    # proprio solo se è una sigla, se subito dopo ci sono una virgola o i due
    # punti ("Foggia, ...") o se anche la parola dopo ha la maiuscola
    # ("Marc Marquez si ritira").
    inizio = titolo.lstrip(" «\"'“‘")
    m = re.match(r"([^\W\d_]+)(\s*[,:])?\s*(\S?)", inizio)
    primo = m.group(1) if m else ""
    prima_propria = bool(m) and (bool(m.group(2)) or m.group(3)[:1].isupper())

    def propria(w: str) -> bool:
        if w.isupper() and len(w) >= 2:
            return True
        if not w[0].isupper():
            return False
        return prima_propria if w == primo else True

    proprie = [w for w in forme if propria(w)]
    altre = [w for w in forme if not propria(w)]
    altre.sort(key=len, reverse=True)  # sort stabile: a parità di lunghezza resta l'ordine del titolo
    return (proprie + numeri + altre)[:quante]


# -- elenco delle grandi testate ---------------------------------------------

class ElencoGrandi:
    """Dominio -> nome della testata. Un indirizzo conta solo se il suo
    dominio è proprio uno di quelli elencati (con o senza "www."): così le
    edizioni locali (es. napoli.repubblica.it) non contano come grandi."""

    def __init__(self, voci: list[dict]):
        self.per_dominio: dict[str, str] = {}
        for voce in voci or []:
            for dominio in voce.get("domini", []):
                self.per_dominio[_dominio(dominio)] = voce["nome"]

    def testata(self, indirizzo: str) -> str:
        return self.per_dominio.get(_dominio(indirizzo), "")


def _dominio(indirizzo: str) -> str:
    indirizzo = (indirizzo or "").strip().lower()
    if "://" not in indirizzo:
        indirizzo = "http://" + indirizzo
    host = urlsplit(indirizzo).netloc.split(":")[0]
    return host[4:] if host.startswith("www.") else host


# -- lettura delle risposte (separata dalla rete, così si può provare) -------

def leggi_google_news(contenuto: bytes, elenco: ElencoGrandi) -> tuple[int, list[Uscita]]:
    feed = feedparser.parse(contenuto)
    if feed.bozo and not feed.entries and not getattr(feed, "feed", {}).get("title"):
        raise ErroreTermometro("risposta di Google News non leggibile")
    uscite = []
    for voce in feed.entries:
        fonte = voce.get("source") or {}
        indirizzo_fonte = fonte.get("href", "")
        testata = elenco.testata(indirizzo_fonte)
        if not testata:
            continue
        titolo = voce.get("title", "")
        nome = fonte.get("title", "")
        if nome and titolo.endswith(" - " + nome):
            titolo = titolo[: -len(nome) - 3]
        uscite.append(Uscita(testata=testata, dominio=_dominio(indirizzo_fonte), titolo=titolo,
                             link=voce.get("link", ""), data=_iso_rss(voce.get("published", ""))))
    return len(feed.entries), uscite


def leggi_gdelt(contenuto: bytes, elenco: ElencoGrandi) -> tuple[int, list[Uscita]]:
    testo = contenuto.decode("utf-8", "replace").strip()
    if not testo:
        return 0, []
    if not testo.startswith("{"):
        # GDELT risponde con una frase quando la ricerca non va bene
        raise ErroreTermometro("GDELT: " + testo[:160])
    try:
        dati = json.loads(testo)
    except json.JSONDecodeError as e:
        raise ErroreTermometro(f"GDELT: risposta non leggibile ({e})")
    articoli = dati.get("articles", [])
    uscite = []
    for a in articoli:
        testata = elenco.testata(a.get("url", ""))
        if not testata:
            continue
        uscite.append(Uscita(testata=testata, dominio=_dominio(a.get("url", "")), titolo=a.get("title", ""),
                             link=a.get("url", ""), data=_iso_gdelt(a.get("seendate", ""))))
    return len(articoli), uscite


def una_per_testata(uscite: list[Uscita]) -> list[Uscita]:
    """Per ogni testata tiene l'articolo più vecchio (serve a dire "ripresa
    dopo N giorni")."""
    prime: dict[str, Uscita] = {}
    for u in sorted(uscite, key=lambda u: u.data or "9999"):
        prime.setdefault(u.testata, u)
    return list(prime.values())


def _iso_rss(valore: str) -> str:
    try:
        return parsedate_to_datetime(valore).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, IndexError):
        return ""


def _iso_gdelt(valore: str) -> str:
    try:
        return datetime.strptime(valore, "%Y%m%dT%H%M%SZ").strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return ""


# -- il termometro ------------------------------------------------------------

class Termometro:
    def __init__(self, impostazioni: dict, sessione: requests.Session | None = None):
        self.imp = impostazioni or {}
        self.elenco = ElencoGrandi(self.imp.get("domini_grandi", []))
        self.sessione = sessione or requests.Session()
        self.sessione.headers["User-Agent"] = USER_AGENT
        self._ultima_richiesta: dict[str, float] = {}
        self.richieste = 0

    @property
    def servizi(self) -> list[str]:
        """Il servizio principale e, se c'è, quello di riserva."""
        primo = self.imp.get("servizio", "google_news")
        riserva = self.imp.get("riserva") or ""
        return [primo] + ([riserva] if riserva and riserva != primo else [])

    def _aspetta(self, servizio: str) -> None:
        pausa = float((self.imp.get("pausa_secondi") or {}).get(servizio, 5))
        trascorso = time.monotonic() - self._ultima_richiesta.get(servizio, -1e9)
        if trascorso < pausa:
            time.sleep(pausa - trascorso)
        self._ultima_richiesta[servizio] = time.monotonic()

    def _scarica(self, servizio: str, url: str, parametri: dict) -> bytes:
        timeout = float(self.imp.get("timeout_secondi", 20))
        for tentativo in range(2):
            self._aspetta(servizio)
            self.richieste += 1
            try:
                risposta = self.sessione.get(url, params=parametri, timeout=timeout)
            except requests.RequestException as e:
                raise ErroreTermometro(f"{servizio} non raggiungibile ({type(e).__name__})")
            if risposta.status_code == 429 and tentativo == 0:
                # troppe richieste: si aspetta il doppio e si riprova una volta
                time.sleep(2 * float((self.imp.get("pausa_secondi") or {}).get(servizio, 5)))
                continue
            if risposta.status_code != 200:
                raise ErroreTermometro(f"{servizio} ha risposto {risposta.status_code}")
            return risposta.content
        raise ErroreTermometro(f"{servizio}: troppe richieste (429)")

    def domanda(self, titolo: str) -> str:
        return " ".join(parole_chiave(titolo, int(self.imp.get("parole", 6))))

    def cerca(self, servizio: str, domanda: str, dal: datetime, al: datetime) -> tuple[int, list[Uscita]]:
        if servizio == "google_news":
            q = f"{domanda} after:{(dal - timedelta(days=1)):%Y-%m-%d} before:{(al + timedelta(days=1)):%Y-%m-%d}"
            contenuto = self._scarica(servizio, GOOGLE_NEWS,
                                      {"q": q, "hl": "it", "gl": "IT", "ceid": "IT:it"})
            return leggi_google_news(contenuto, self.elenco)
        if servizio == "gdelt":
            contenuto = self._scarica(servizio, GDELT, {
                "query": f"{domanda} sourcelang:italian",
                "mode": "artlist", "format": "json", "maxrecords": 250, "sort": "datedesc",
                "startdatetime": f"{dal:%Y%m%d%H%M%S}", "enddatetime": f"{al:%Y%m%d%H%M%S}",
            })
            return leggi_gdelt(contenuto, self.elenco)
        raise ErroreTermometro(f"servizio sconosciuto: {servizio}")

    def controlla(self, titolo: str, dal: datetime, al: datetime, servizio: str | None = None) -> Esito:
        """Cerca la notizia tra `dal` e `al`. Prova il servizio principale e,
        se non risponde, quello di riserva."""
        domanda = self.domanda(titolo)
        adesso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if not domanda:
            return Esito(servizio="", domanda="", riuscito=False, errore="titolo senza parole utili",
                         controllato=adesso)
        errori = []
        riserva = int(self.imp.get("parole_riserva") or 0)
        domanda_corta = " ".join(parole_chiave(titolo, riserva)) if riserva else ""
        for s in ([servizio] if servizio else self.servizi):
            try:
                quanti, uscite = self.cerca(s, domanda, dal, al)
                # Trovate poche grandi testate? Si riprova con meno parole:
                # i grandi titolano spesso con parole diverse.
                if (domanda_corta and domanda_corta != domanda
                        and len(una_per_testata(uscite)) < int(self.imp.get("min_grandi", 2))):
                    altri, altre = self.cerca(s, domanda_corta, dal, al)
                    quanti, uscite = quanti + altri, uscite + altre
                    domanda = f"{domanda} | {domanda_corta}"
            except ErroreTermometro as e:
                errori.append(str(e))
                log.info("Termometro: %s", e)
                continue
            return Esito(servizio=s, domanda=domanda, riuscito=True, risultati=quanti,
                         grandi=una_per_testata(uscite), controllato=adesso)
        return Esito(servizio=servizio or self.servizi[0], domanda=domanda, riuscito=False,
                     errore="; ".join(errori), controllato=adesso)

    def coperta(self, esito: Esito) -> bool:
        return esito.riuscito and len(esito.grandi) >= int(self.imp.get("min_grandi", 2))
