"""Costruzione del sito statico (cartella site/) a partire dai dati raccolti."""

from __future__ import annotations

import hashlib
import logging
import re
import shutil
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote_plus, urlsplit
from zoneinfo import ZoneInfo

import markdown
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import instagram, loghi, radar
from .archivio import data, giorno, leggi, leggi_stato, leggi_storico
from .config import RADICE, Configurazione
from .raggruppa import Gruppo, coseno, raggruppa, raggruppa_storie, somiglianza_gruppi
from .temi import Tema, carica_temi
from .testo import chiave_link, maiuscole_in_minuscole, solo_data, taglia

log = logging.getLogger("giornalize.sito")

FUSO = ZoneInfo("Europe/Rome")
GIORNI_SETTIMANA = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]
MESI = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio",
        "agosto", "settembre", "ottobre", "novembre", "dicembre"]
NON_COLLOCABILE = "non collocabile"

# Etichette da togliere dai titoli usati come titolo di una storia.
_ETICHETTE_TITOLO = re.compile(
    r"^\s*(video|foto|live|diretta|ultim'ora|ultima ora|esclusiva)\s*[|:–-]\s*"
    r"|\s*(?:[|–-]\s*((guarda )?(il |le )?(video|foto)|live|diretta)|\(\s*(video|foto|live|diretta)\s*\))\s*$",
    re.IGNORECASE,
)
# Etichette in maiuscolo in fondo al titolo, anche senza trattino ("... LIVE").
_ETICHETTE_MAIUSCOLE = re.compile(r"\s+(LIVE|VIDEO|FOTO|DIRETTA|HIGHLIGHTS)\s*$")
# Titoli poco adatti a fare da titolo di una storia (dirette, riepiloghi).
_TITOLO_GENERICO = re.compile(r"\b(live|diretta|news di oggi|le notizie di oggi)\b", re.IGNORECASE)


def data_breve(iso: str) -> str:
    """'2026-10-17T19:30:00Z' -> '17 ott, 21:30' (ora italiana)."""
    m = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(FUSO)
    return f"{m.day} {MESI[m.month - 1][:3]}, {m:%H:%M}"


def data_lunga(momento: datetime) -> str:
    m = momento.astimezone(FUSO)
    return f"{m.day} {MESI[m.month - 1]} {m.year} alle {m:%H:%M}"


def giorno_lungo(g: date) -> str:
    """date(2026, 10, 23) -> 'giovedì 23 ottobre'"""
    return f"{GIORNI_SETTIMANA[g.weekday()]} {g.day} {MESI[g.month - 1]}"


def giorno_breve(g: date) -> str:
    """date(2026, 10, 23) -> 'gio 23'"""
    return f"{GIORNI_SETTIMANA[g.weekday()][:3]} {g.day}"


def titolo_pulito(titolo: str) -> str:
    """Titolo adatto a fare da titolo di una storia: senza etichette tipo
    "VIDEO" o "LIVE" e senza parole tutte in maiuscolo."""
    t = _ETICHETTE_TITOLO.sub("", _ETICHETTE_MAIUSCOLE.sub("", titolo)).strip(" -–|:")
    return maiuscole_in_minuscole(t) or titolo


@dataclass
class Filone:
    """Un aspetto di una storia (es. "decreto · aiuti · gasolio"): un gruppo
    del primo passaggio, con le sue fonti e la sua barra."""
    id: str
    etichetta: str
    fonti: list[str]
    notizie: list[dict]
    copertura: list[tuple[object, int]]
    tutte: list[tuple[dict, list[dict]]]


@dataclass
class VistaTema:
    """Un tema da seguire pronto per la pagina: chi ne ha scritto, quando, e chi no."""
    tema: Tema
    notizie: list[dict]
    conteggio: Counter                       # articoli per fonte
    assenti: list[str]                       # fonti lette nel periodo che non ne hanno scritto
    copertura: list[tuple[object, int]]
    striscia: list[tuple[date, int]]         # articoli per giorno, tutti i giorni del periodo
    giorni: list[tuple[date, list[tuple[dict, list[dict]]]]]  # giorni con articoli, dal più recente
    tabella_giorni: list[date]
    tabella: list[tuple[str, list[int]]]     # fonte -> articoli per giorno
    verifica: str

    @property
    def fonti(self) -> list[str]:
        return [f for f, _ in self.conteggio.most_common()]


@dataclass
class Storia:
    """Una storia pronta per le pagine: il gruppo di notizie più tutto ciò
    che serve per mostrarla (titolo, copertura per area, titoli a confronto)."""
    gruppo: Gruppo
    titolo: str
    fonte_titolo: str
    copertura: list[tuple[object, int]]
    confronto: list[dict]
    tutte: list[tuple[dict, list[dict]]]
    verifica: str = ""
    # Filoni mostrati (solo se la storia ne ha almeno due con più fonti),
    # gli articoli che non stanno in nessuno di questi, e per ogni articolo
    # l'etichetta del suo filone.
    filoni: list[Filone] = field(default_factory=list)
    altri_articoli: list[tuple[dict, list[dict]]] = field(default_factory=list)
    filone_di: dict[str, str] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.gruppo.id

    @property
    def fonti(self) -> list[str]:
        return self.gruppo.fonti

    @property
    def ultimo(self) -> str:
        return self.gruppo.ultimo


@dataclass
class VoceRadar:
    """Una notizia di "Fuori dai radar" pronta per la pagina."""
    id: str
    sezione: str
    notizia: dict
    fonte: object
    altre: list[tuple[dict, object]]
    riga: radar.RigaStato
    verifica: str
    nota: str = ""

    @property
    def instagram(self) -> bool:
        return self.notizia.get("canale") in ("instagram", "manuale") and "instagram.com" in self.notizia["link"]


@dataclass
class SezioneRadar:
    chiave: str
    nome: str
    voci: list[VoceRadar]


class Costruttore:
    def __init__(self, config: Configurazione, cartella_dati: Path, cartella_sito: Path):
        self.config = config
        self.cartella_dati = cartella_dati
        self.cartella_sito = cartella_sito
        # Il controllo manuale di "Fuori dai radar" (notizie nascoste, note).
        self.percorso_selezione = RADICE / "contenuti" / "selezione.yaml"
        self.ordine_categorie = {c.nome: i for i, c in enumerate(config.categorie)}
        self.ordine_aree = {a.nome: i for i, a in enumerate(config.aree)}
        self.aree_per_nome = {a.nome: a for a in config.aree}
        asse = [a.nome for a in config.aree if a.nome != NON_COLLOCABILE]
        # Ordine in cui scegliere i titoli a confronto: dagli estremi verso il
        # centro (sinistra, destra, centro-sinistra, centro-destra, centro),
        # poi le fonti non collocabili. Così si vede la massima varietà.
        dall_esterno = []
        while asse:
            dall_esterno.append(asse.pop(0))
            if asse:
                dall_esterno.append(asse.pop())
        self.priorita_aree = dall_esterno + [NON_COLLOCABILE]
        self.env = Environment(
            loader=FileSystemLoader(RADICE / "templates"),
            autoescape=select_autoescape(["html"]),
            trim_blocks=True,
            lstrip_blocks=True,
        )
        self.env.filters["data_breve"] = data_breve
        self.env.filters["iniziali"] = loghi.iniziali
        self.env.filters["giorno_lungo"] = giorno_lungo
        self.env.filters["giorno_breve"] = giorno_breve
        self.env.filters["giorni_fa"] = lambda iso, giorni: (
            datetime.fromisoformat(iso.replace("Z", "+00:00")) - timedelta(days=giorni)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # -- notizie ---------------------------------------------------------------

    def notizie_valide(self, archivio: list[dict] | None = None) -> list[dict]:
        """Notizie raccolte in automatico + post aggiunti a mano (senza
        doppioni), tolte quelle escluse dai filtri."""
        cfg = self.config
        if archivio is None:
            archivio = leggi(self.cartella_dati / "notizie.json")
        link_noti = {chiave_link(n["link"]) for n in archivio}
        # I post approvati in redazione entrano con aggiorna_radar, dopo l'attesa.
        manuali = [n for n in instagram.leggi_post_manuali(cfg)
                   if not n.get("ai") and chiave_link(n["link"]) not in link_noti]
        valide = []
        for n in archivio + manuali:
            fonte = cfg.fonti_per_id.get(n["fonte"])
            if not fonte or not fonte.attiva or solo_data(n["titolo"]):
                continue
            if n.get("canale") == "instagram" and fonte.redazione:
                continue  # didascalie salvate prima della redazione: non si mostrano
            if n.get("canale") == "instagram":
                # I titoli delle didascalie si ricalcolano con le regole attuali
                # anche per i post salvati prima (titolo + estratto = inizio
                # della didascalia).
                titolo, resto = instagram.ricostruisci(n)
                n = dict(n, titolo=titolo or n["titolo"],
                         estratto=taglia(resto, cfg["estratto"]["max_caratteri"]) if fonte.mostra_estratto else "")
            if cfg.scartata(fonte, n["link"], n["titolo"]):
                continue
            valide.append(n)
        return valide

    def storie(self, notizie: list[dict]) -> list[Gruppo]:
        r = self.config["raggruppamento"]
        gruppi = raggruppa(notizie, r["soglia_somiglianza"], r["peso_titolo"], r["parole_chiave"])
        return raggruppa_storie(gruppi, r["soglia_storie"], r["soglia_aggancio"])

    # -- presentazione di una storia ----------------------------------------------

    def fonte(self, id_fonte: str):
        return self.config.fonti_per_id[id_fonte]

    def _agenzia(self, n: dict) -> bool:
        return self.fonte(n["fonte"]).categoria in (self.config["oggi"].get("titolo_preferito_da") or [])

    def scegli_titolo(self, g: Gruppo) -> dict:
        """Il titolo della storia è quello di un articolo vero, il più
        rappresentativo: prima si cerca tra le agenzie (di solito più
        neutre), poi tra le fonti non collocabili, infine tra tutte."""
        def candidati(filtro):
            return [n for n in g.notizie if filtro(n) and n.get("canale") != "instagram"
                    and len(n["titolo"]) >= 25 and not _TITOLO_GENERICO.search(n["titolo"])]

        for filtro in (
            self._agenzia,
            lambda n: self.fonte(n["fonte"]).area == NON_COLLOCABILE,
            lambda n: True,
        ):
            scelti = candidati(filtro)
            if scelti:
                return max(scelti, key=g.centralita)
        return max(g.notizie, key=g.centralita)

    def scegli_confronto(self, g: Gruppo, quanti: int, filoni: list[list[dict]]) -> list[dict]:
        """Titoli da mettere uno sotto l'altro, una fonte per volta.

        Prima conta che siano diversi nel contenuto (aspetti diversi della
        storia), poi che vengano da aree politiche diverse: a ogni passo si
        sceglie il titolo meno simile a quelli già scelti, con un vantaggio
        per le aree non ancora presenti e per chi non è un'agenzia."""
        candidati = [n for notizie in filoni for n in notizie]
        if not candidati:
            return []
        rango = {a: i for i, a in enumerate(self.priorita_aree)}

        # Il primo è il titolo più rappresentativo del filone principale.
        primo = max(filoni[0], key=lambda n: (not self._agenzia(n), g.centralita(n)))
        scelti = [primo]
        while len(scelti) < quanti:
            fonti_scelte = {n["fonte"] for n in scelti}
            aree_scelte = {self.fonte(n["fonte"]).area for n in scelti}
            migliore, punteggio = None, -1.0
            for n in candidati:
                if n["fonte"] in fonti_scelte:
                    continue
                v = g.vettori.get(n["id"], {})
                diversita = 1 - max(coseno(v, g.vettori.get(x["id"], {})) for x in scelti)
                area = self.fonte(n["fonte"]).area
                valore = (diversita
                          + (0.25 if area not in aree_scelte else 0)
                          + 0.02 * (len(rango) - rango.get(area, len(rango))) / len(rango)
                          + (0.05 if not self._agenzia(n) else 0)
                          + 0.01 * g.centralita(n))
                if valore > punteggio:
                    migliore, punteggio = n, valore
            if migliore is None:
                break
            scelti.append(migliore)
        scelti.sort(key=lambda n: (self.ordine_aree.get(self.fonte(n["fonte"]).area, 99), n["fonte"]))
        return scelti

    def copertura(self, fonti: list[str]) -> list[tuple[object, int]]:
        """Quante fonti diverse per area politica, nell'ordine dell'asse."""
        conteggio = Counter(self.fonte(f).area for f in set(fonti))
        return [(a, conteggio[a.nome]) for a in self.config.aree if conteggio[a.nome]]

    def filoni(self, g: Gruppo) -> list[tuple[Gruppo, list[dict]]]:
        """I filoni della storia (gruppi del primo passaggio) con le notizie
        che ne restano, dal più raccontato al meno raccontato."""
        presenti = {n["id"] for n in g.notizie}
        risultato = []
        for f in g.filoni or [g]:
            notizie = [n for n in f.notizie if n["id"] in presenti]
            if notizie:
                risultato.append((f, notizie))
        risultato.sort(key=lambda x: (-len({n["fonte"] for n in x[1]}), -len(x[1]), x[0].id))
        return risultato

    def per_fonte(self, notizie: list[dict]) -> list[tuple[dict, list[dict]]]:
        """(notizia più recente, altre notizie della stessa fonte) per ogni
        fonte, in ordine di area politica e poi di nome."""
        gruppi: dict[str, list[dict]] = {}
        for n in sorted(notizie, key=lambda n: n["pubblicato"], reverse=True):
            gruppi.setdefault(n["fonte"], []).append(n)

        def chiave(id_fonte):
            fonte = self.fonte(id_fonte)
            return (self.ordine_aree.get(fonte.area, 99), fonte.nome.lower())

        return [(gruppi[f][0], gruppi[f][1:]) for f in sorted(gruppi, key=chiave)]

    def verifica(self, titolo: str) -> str:
        """Link "Verifica tu": cerca il titolo sui siti delle grandi testate
        (le stesse del termometro, in config.yaml)."""
        domini = sorted({
            voce["domini"][0]
            for voce in (self.config.impostazioni.get("termometro") or {}).get("domini_grandi") or []
            if voce.get("domini")
        })
        parole = " ".join(re.findall(r"[^\W_]+", titolo)[:10])
        domanda = f"{parole} ({' OR '.join('site:' + d for d in domini)})" if domini else parole
        return f"https://www.google.com/search?q={quote_plus(domanda)}"

    def vista(self, g: Gruppo, con_verifica: bool = False) -> Storia:
        principale = self.scegli_titolo(g)
        quanti = self.config["oggi"].get("titoli_a_confronto", 4)
        titolo = titolo_pulito(principale["titolo"])

        filoni = self.filoni(g)
        con_piu_fonti = [(f, ns) for f, ns in filoni if len({n["fonte"] for n in ns}) >= 2]
        # Per il confronto contano gli aspetti raccontati da almeno due fonti
        # (se ci sono): un articolo isolato non rappresenta la storia.
        pool = [ns for _, ns in con_piu_fonti] or [ns for _, ns in filoni]
        mostrati: list[Filone] = []
        altri: list[dict] = []
        filone_di: dict[str, str] = {}
        if len(con_piu_fonti) >= 2:
            massimo = self.config["oggi"].get("max_filoni", 6)
            for f, ns in con_piu_fonti[:massimo]:
                etichetta = " · ".join(f.parole_chiave[:3]) or "altro"
                fonti = list(dict.fromkeys(n["fonte"] for n in ns))
                mostrati.append(Filone(id=f.id, etichetta=etichetta, fonti=fonti, notizie=ns,
                                       copertura=self.copertura(fonti), tutte=self.per_fonte(ns)))
                filone_di.update({n["id"]: etichetta for n in ns})
            altri = [n for n in g.notizie if n["id"] not in filone_di]

        return Storia(
            gruppo=g,
            titolo=titolo,
            fonte_titolo=self.fonte(principale["fonte"]).nome,
            copertura=self.copertura(g.fonti),
            confronto=self.scegli_confronto(g, quanti, pool),
            tutte=self.per_fonte(g.notizie),
            verifica=self.verifica(titolo) if con_verifica else "",
            filoni=mostrati,
            altri_articoli=self.per_fonte(altri),
            filone_di=filone_di,
        )

    def punteggio(self, g: Gruppo, ora: datetime) -> float:
        """Più fonti = più importante; le storie ferme da ore perdono peso."""
        ore = (ora - datetime.fromisoformat(g.ultimo.replace("Z", "+00:00"))).total_seconds() / 3600
        return len(g.fonti) / (1 + max(ore, 0) / 12)

    # -- sezioni ---------------------------------------------------------------

    def conta(self, g: Gruppo, categorie: list[str], notizie: list[dict] | None = None) -> int:
        fonti = {n["fonte"] for n in (notizie if notizie is not None else g.notizie)}
        return sum(1 for f in fonti if self.fonte(f).categoria in categorie)

    def temi(self, ora: datetime, temi: list[Tema]) -> tuple[list[VistaTema], list[str], int]:
        """Per ogni tema: chi ne ha scritto e quando, negli ultimi giorni
        (archivio + storico). Restituisce anche le fonti attive che nel
        periodo non hanno dato nessuna notizia e quanti giorni copre lo storico."""
        impostazioni = self.config.impostazioni.get("temi", {})
        oggi = ora.astimezone(FUSO).date()
        dal = oggi - timedelta(days=int(impostazioni.get("giorni", 30)) - 1)
        per_id = {n["id"]: n for n in leggi_storico(self.cartella_dati / "storico", dal)}
        per_id.update({n["id"]: n for n in leggi(self.cartella_dati / "notizie.json")})
        notizie = [n for n in self.notizie_valide(list(per_id.values())) if dal <= giorno(n) <= oggi]
        if notizie:
            dal = max(dal, min(giorno(n) for n in notizie))  # lo storico può essere più corto
        periodo = [dal + timedelta(days=i) for i in range((oggi - dal).days + 1)]
        tabella_giorni = periodo[-int(impostazioni.get("giorni_tabella", 14)):]

        def ordine(id_fonte):
            fonte = self.fonte(id_fonte)
            return (self.ordine_aree.get(fonte.area, 99), fonte.nome.lower())

        lette = sorted({n["fonte"] for n in notizie}, key=ordine)
        non_lette = sorted((f.id for f in self.config.fonti if f.attiva and f.id not in lette), key=ordine)

        viste = []
        for tema in temi:
            trovate = sorted((n for n in notizie if tema.corrisponde(f"{n['titolo']} {n.get('estratto', '')}")),
                             key=lambda n: n["pubblicato"], reverse=True)
            conteggio = Counter(n["fonte"] for n in trovate)
            per_giorno: dict[date, list[dict]] = {}
            for n in trovate:
                per_giorno.setdefault(giorno(n), []).append(n)
            celle = Counter((n["fonte"], giorno(n)) for n in trovate)
            parole = " ".join(gruppo[0].testo.rstrip("*") for gruppo in tema.gruppi)
            viste.append(VistaTema(
                tema=tema,
                notizie=trovate,
                conteggio=conteggio,
                assenti=[f for f in lette if f not in conteggio],
                copertura=self.copertura(list(conteggio)),
                striscia=[(g, len(per_giorno.get(g, []))) for g in periodo],
                giorni=[(g, self.per_fonte(per_giorno[g])) for g in sorted(per_giorno, reverse=True)],
                tabella_giorni=tabella_giorni,
                tabella=[(f, [celle[(f, g)] for g in tabella_giorni]) for f in lette],
                verifica=self.verifica(parole),
            ))
        return viste, non_lette, len(periodo)

    # -- Fuori dai radar ---------------------------------------------------------

    def _vista_voce(self, voce: dict, selezione: radar.Selezione) -> VoceRadar | None:
        fonti = self.config.fonti_per_id
        n = voce["notizia"]
        if n["fonte"] not in fonti or selezione.nascosta(voce):
            return None
        if n.get("canale") == "instagram" and fonti[n["fonte"]].redazione:
            return None  # entrata prima della redazione, mai approvata
        altre = [(a, fonti[a["fonte"]]) for a in voce.get("altre", []) if a["fonte"] in fonti]
        return VoceRadar(id=voce["id"], sezione=voce["sezione"], notizia=n, fonte=fonti[n["fonte"]],
                         altre=altre, riga=radar.riga_stato(voce), verifica=self.verifica(n["titolo"]),
                         nota=selezione.nota(voce))

    def _sezioni(self, voci: list[dict]) -> list[SezioneRadar]:
        selezione = radar.leggi_selezione(self.percorso_selezione)
        viste = [v for v in (self._vista_voce(voce, selezione) for voce in voci) if v]
        viste.sort(key=lambda v: (v.notizia["pubblicato"], v.id), reverse=True)  # dalla più recente
        return [SezioneRadar(chiave, nome, [v for v in viste if v.sezione == chiave])
                for chiave, nome in radar.SEZIONI.items()]

    def voci_radar(self) -> list[SezioneRadar]:
        """Le notizie in pagina adesso, divise nelle tre sezioni."""
        return self._sezioni(radar.StatoRadar(self.cartella_dati / "radar").in_pagina())

    def settimane_radar(self) -> list[tuple[str, str, list[SezioneRadar]]]:
        """(nome file, titolo, sezioni) per ogni settimana archiviata."""
        cartella = self.cartella_dati / "radar"
        risultato = []
        for nome in radar.settimane(cartella):
            voci = list(radar.leggi_settimana(cartella / f"{nome}.json").values())
            anno, numero = nome.split("-W")
            lunedi = date.fromisocalendar(int(anno), int(numero), 1)
            domenica = lunedi + timedelta(days=6)
            titolo = (f"{lunedi.day} {MESI[lunedi.month - 1]} – {domenica.day} {MESI[domenica.month - 1]} {domenica.year}"
                      if lunedi.month != domenica.month else
                      f"{lunedi.day}–{domenica.day} {MESI[domenica.month - 1]} {domenica.year}")
            risultato.append((f"settimana-{nome}.html", titolo, self._sezioni(voci)))
        return risultato

    # -- "Oggi" dei giorni passati -------------------------------------------------------

    def oggi_passati(self, ora: datetime) -> list[tuple[date, list[Storia]]]:
        """Per ogni giorno passato conservato nello storico, le storie più
        raccontate di quel giorno (ora italiana), come le mostrava "Oggi"."""
        cfg = self.config["oggi"]
        oggi = ora.astimezone(FUSO).date()
        cartella = self.cartella_dati / "storico"
        giorni = []
        for percorso in sorted(cartella.glob("*.json")) if cartella.exists() else []:
            try:
                g = date.fromisoformat(percorso.stem)
            except ValueError:
                continue
            if g >= oggi:
                continue
            notizie = [dict(n, raccolto=n.get("raccolto", n["pubblicato"])) for n in leggi(percorso)]
            notizie = [n for n in self.notizie_valide(notizie) if giorno(n) == g]
            fine = datetime.combine(g + timedelta(days=1), datetime.min.time(), tzinfo=FUSO)
            storie = [st for st in self.storie(notizie) if len(st.fonti) >= cfg["min_fonti"]]
            storie.sort(key=lambda st: self.punteggio(st, fine), reverse=True)
            giorni.append((g, [self.vista(st) for st in storie[: cfg["max_storie"]]]))
        return sorted(giorni, reverse=True)

    def prepara(self, ora: datetime) -> dict:
        cfg = self.config
        notizie = self.notizie_valide()
        futuro = ora + timedelta(hours=1)

        def finestra(ore):
            inizio = ora - timedelta(hours=ore)
            return [n for n in notizie if inizio <= data(n) <= futuro]

        # Oggi: le storie più raccontate delle ultime ore.
        oggi = finestra(cfg["oggi"]["finestra_ore"])
        storie_oggi = [s for s in self.storie(oggi) if len(s.fonti) >= cfg["oggi"]["min_fonti"]]
        storie_oggi.sort(key=lambda s: self.punteggio(s, ora), reverse=True)
        storie_oggi = storie_oggi[: cfg["oggi"]["max_storie"]]

        # Tutte le notizie e Fuori dai radar: una finestra più ampia.
        tutte = finestra(cfg["tutte"]["finestra_ore"])
        storie_tutte = self.storie(tutte)
        multiple = sorted((s for s in storie_tutte if len(s.fonti) >= 2),
                          key=lambda s: self.punteggio(s, ora), reverse=True)
        massimo = cfg["tutte"]["max_notizie_singole_per_fonte"]
        conteggio: Counter = Counter()
        singole = []
        for n in sorted((n for s in storie_tutte if len(s.fonti) < 2 for n in s.notizie),
                        key=lambda n: n["pubblicato"], reverse=True):
            if conteggio[n["fonte"]] < massimo:
                conteggio[n["fonte"]] += 1
                singole.append(n)

        return {
            "notizie": notizie,
            "oggi": oggi,
            "tutte": tutte,
            "storie_oggi": [self.vista(s) for s in storie_oggi],
            "storie_tutte": [self.vista(s) for s in multiple],
            "singole": singole,
            "radar": self.voci_radar(),
            "stato": leggi_stato(self.cartella_dati / "stato_fonti.json"),
        }

    # -- scrittura -----------------------------------------------------------

    def costruisci(self, ora: datetime) -> dict:
        cfg = self.config
        dati = self.prepara(ora)

        if self.cartella_sito.exists():
            shutil.rmtree(self.cartella_sito)
        self.cartella_sito.mkdir(parents=True)
        shutil.copytree(RADICE / "static", self.cartella_sito / "static")

        cartella_loghi = self.cartella_sito / "static" / "loghi"
        cartella_loghi.mkdir(parents=True, exist_ok=True)
        file_loghi = loghi.disponibili(cfg, self.cartella_dati / "loghi")
        for id_fonte, percorso in file_loghi.items():
            shutil.copyfile(percorso, cartella_loghi / f"{id_fonte}.png")

        # Cambia quando cambiano stile o script: così il browser non mostra mai
        # una pagina nuova con lo stile vecchio che aveva in memoria.
        versione = hashlib.sha1(b"".join(
            p.read_bytes() for p in sorted((RADICE / "static").iterdir()) if p.is_file())).hexdigest()[:10]

        fonti_attive = [f for f in cfg.fonti if f.attiva]
        notizie_per_fonte = Counter(n["fonte"] for n in dati["tutte"])
        comuni = {
            "sito": cfg["sito"],
            "versione_stile": versione,
            "cfg": cfg.impostazioni,
            "categorie": cfg.categorie,
            "aree": cfg.aree,
            "colori_aree": {a.nome: a.colore for a in cfg.aree},
            "fonti": cfg.fonti_per_id,
            "loghi": {i: f"static/loghi/{i}.png" for i in file_loghi},
            "fonti_attive": sorted(fonti_attive, key=lambda f: f.nome.lower()),
            "aggiornato": data_lunga(ora),
            "aggiornato_iso": ora.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "firma": radar.leggi_selezione(self.percorso_selezione).firma,
            "ora_iso": ora.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

        viste_temi, non_lette, giorni_periodo = self.temi(ora, carica_temi())
        settimane = self.settimane_radar()
        passati = self.oggi_passati(ora)
        giorni_passati = [(f"oggi-{g.isoformat()}.html", g) for g, _ in passati]
        termometro = radar.StatoRadar(self.cartella_dati / "radar").termometro
        pagine = {
            "index.html": ("fuori_dai_radar.html", {"pagina": "radar", "sezioni": dati["radar"],
                                                    "settimane": settimane[:8], "settimana": None}),
            "oggi.html": ("oggi.html", {"pagina": "oggi", "storie": dati["storie_oggi"],
                                        "giorni_passati": giorni_passati, "giorno": None}),
            "tutte.html": ("tutte.html", {"pagina": "tutte", "storie": dati["storie_tutte"],
                                          "singole": dati["singole"]}),
            "territori.html": ("fuori_dai_radar.html", {
                "pagina": "radar", "territori": True, "sezioni": [s for s in dati["radar"] if s.chiave == "territori"]}),
            "fuori-dai-radar.html": ("rimando.html", {"pagina": "radar", "destinazione": "index.html"}),
            "poco-coperte.html": ("rimando.html", {"pagina": "radar", "destinazione": "index.html"}),
            "settimane.html": ("settimane.html", {"pagina": "radar", "settimane": settimane}),
            "fonti.html": ("fonti.html", {"pagina": "fonti", "stato": dati["stato"],
                                          "notizie_per_fonte": notizie_per_fonte,
                                          "ultimo_post": self.ultimo_post(),
                                          "termometro": termometro,
                                          "termometro_fermo": radar.StatoRadar(self.cartella_dati / "radar").termometro_fermo(ora)}),
            "temi.html": ("temi.html", {"pagina": "temi", "temi": viste_temi, "non_lette": non_lette,
                                        "giorni_periodo": giorni_periodo}),
            "come-funziona.html": ("come_funziona.html", {"pagina": "come"}),
            "perche.html": ("perche.html", {"pagina": "perche", "testo": self._testo_perche()}),
            "404.html": ("404.html", {"pagina": "404"}),
        }
        for nome_file, titolo, sezioni in settimane:
            pagine[nome_file] = ("fuori_dai_radar.html", {"pagina": "radar", "sezioni": sezioni,
                                                          "settimane": [], "settimana": titolo})
        for (nome_file, g), (_, storie) in zip(giorni_passati, passati):
            pagine[nome_file] = ("oggi.html", {"pagina": "oggi", "storie": storie,
                                               "giorni_passati": giorni_passati, "giorno": g})
        for nome_file, (modello, contesto) in pagine.items():
            html = self.env.get_template(modello).render(**comuni, **contesto)
            (self.cartella_sito / nome_file).write_text(html, encoding="utf-8")

        riassunto = {
            "notizie_archivio": len(dati["notizie"]),
            "notizie_oggi": len(dati["oggi"]),
            "storie_oggi": len(dati["storie_oggi"]),
            "storie_tutte": len(dati["storie_tutte"]),
            "fuori_dai_radar": sum(len(sez.voci) for sez in dati["radar"]),
            "settimane_archiviate": len(settimane),
            "giorni_oggi_archiviati": len(passati),
            "post_manuali": sum(1 for n in dati["tutte"] if n.get("canale") == "manuale"),
        }
        log.info("Sito costruito in %s: %s", self.cartella_sito, riassunto)
        return riassunto

    def ultimo_post(self) -> dict[str, str]:
        """La data dell'ultima notizia di ogni fonte nello storico (serve a
        segnalare gli account che non pubblicano più, es. chronocol.media)."""
        ultimo: dict[str, str] = {}
        cartella = self.cartella_dati / "storico"
        for percorso in sorted(cartella.glob("*.json")) if cartella.exists() else []:
            for n in leggi(percorso):
                if n["pubblicato"] > ultimo.get(n["fonte"], ""):
                    ultimo[n["fonte"]] = n["pubblicato"]
        return ultimo

    def _testo_perche(self) -> str:
        percorso = RADICE / "contenuti" / "perche-esiste.md"
        testo = percorso.read_text(encoding="utf-8") if percorso.exists() else ""
        testo = re.sub(r"<!--.*?-->", "", testo, flags=re.S)  # i commenti restano privati
        html = markdown.markdown(testo, extensions=["extra", "sane_lists"])
        # I segnaposto [SEGNAPOSTO: ...] vengono evidenziati, così si vede
        # subito cosa manca da scrivere.
        return re.sub(r"\[SEGNAPOSTO:\s*(.*?)\]", r'<mark class="segnaposto">\1</mark>', html, flags=re.S)
