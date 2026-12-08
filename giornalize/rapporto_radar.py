"""Rapporto su "Fuori dai radar": ricostruisce la pagina giorno per giorno
sullo storico (data/storico/) con le regole nuove e la confronta con le
regole di prima.

    python -m giornalize rapporto-radar                 senza termometro
    python -m giornalize rapporto-radar --termometro    con il termometro (lento:
                                                        una ricerca per notizia)

Scrive data/rapporto_radar.md (riepilogo, controlli, Instagram, elenco
completo della variante attiva) e data/rapporto_radar_altra_variante.md.
I risultati del termometro restano in data/radar/cache_rapporto.json, così
un secondo giro non rifà le stesse ricerche.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from . import radar
from .archivio import data, giorno, leggi
from .config import Configurazione
from .radar import FUSO, Regole, da_iso, iso
from .raggruppa import somiglianza_gruppi
from .sito import Costruttore
from .termometro import Esito, Termometro

log = logging.getLogger("giornalize.rapporto")

ORE_DEI_GIRI = (7, 15, 23)  # tre "aggiornamenti" simulati al giorno, ora italiana
# Variante A con il termometro: troppe notizie per controllarle tutte (ore di
# ricerche), quindi se ne controlla una su CAMPIONE e si stima il resto.
CAMPIONE = 4

VARIANTI = {
    "A": ("tutte le fonti radar non locali entrano con un solo articolo", None),
    "B": ("da sole entrano solo inchiesta e fact-checking e i post Instagram; le altre fonti radar "
          "(testate online, divulgatori con un sito) ne servono 2",
          {"categorie": ["Inchiesta e fact-checking"], "canali": ["instagram"]}),
}

ATTESE = [
    ("IrpiMedia, No Tav e «schedatura di massa» (10/11)", r"no tav.*300|schedatura di massa"),
    ("IrpiMedia, braccialetto antistalking (23/11)", r"braccialetto antistalking"),
    ("IrpiMedia, spyware e falsa app del Viminale (27/11)", r"falsa app del viminale"),
    ("Pagella Politica, dati sui controlli alle frontiere con la Spagna (13/11)", r"controlli alle frontiere con la spagna"),
    ("Pagella Politica, FdI e i coloranti per i manifestanti (24/11)", r"manifestanti con dei coloranti"),
    ("progressista.io, «Per l'ecografia c'è posto ad aprile 2027» (01/12)", r"ecografia c.è posto ad aprile 2027"),
    ("Quotidiano del Sud, Foggia, risonanza magnetica a marzo 2028 (09/11)", r"foggia.*risonanza|risonanza.*2028"),
]
NON_ATTESE = [
    ("il nuovo James Bond", r"james bond|pattinson"),
    ("il colore Pantone dell'anno", r"pantone|aqua splash"),
    ("GTA VI", r"\bgta\b"),
    ("il ritiro di Márquez", r"m[aá]rquez.*ritir|ritir.*m[aá]rquez"),
]


@dataclass
class Voce:
    principale: dict
    altre: list[dict]
    sezione: str
    entrata: datetime
    membri: set[str]
    controllo: str               # "controllata", "non controllata", "controllo non riuscito"
    grandi_prima: list[dict] = field(default_factory=list)
    riprese: list[dict] = field(default_factory=list)


@dataclass
class Simulazione:
    variante: str
    voci: list[Voce] = field(default_factory=list)
    coperte: list[tuple[dict, list[dict]]] = field(default_factory=list)  # (notizia, grandi trovate)
    scarti: dict[str, tuple[dict, str]] = field(default_factory=dict)      # id -> (notizia, motivo)
    _note: dict[str, set[str]] = field(default_factory=dict)              # membri già visti

    def nota(self, ids: list[str]) -> bool:
        return any(i in self._note for i in ids)


class TermometroRapporto:
    """Il termometro per il passato: una ricerca per notizia, su tutto il
    periodo (dal giorno prima a 7 giorni dopo), con i risultati in cache."""

    def __init__(self, config: Configurazione, percorso_cache: Path, attivo: bool, fine: datetime):
        self.imp = config.impostazioni.get("termometro") or {}
        self.attivo = attivo
        self.fine = fine
        self.percorso = percorso_cache
        self.cache: dict[str, dict] = {}
        if percorso_cache.exists():
            try:
                self.cache = json.loads(percorso_cache.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                self.cache = {}
        self.termometro = Termometro(self.imp) if attivo else None
        self.nuove = 0

    def esito(self, notizia: dict, sempre: bool = True) -> Esito | None:
        """Con sempre=False (variante A) si controlla solo un campione, una
        notizia su CAMPIONE: le altre restano "non controllate" e il rapporto
        stima quante ne escluderebbe il termometro."""
        if notizia["id"] in self.cache:
            return Esito.da_dati(self.cache[notizia["id"]])
        if not self.attivo:
            return None
        if not sempre and int(hashlib.sha1(notizia["id"].encode()).hexdigest(), 16) % CAMPIONE:
            return None
        pubblicata = da_iso(notizia["pubblicato"])
        esito = self.termometro.controlla(notizia["titolo"], pubblicata - timedelta(days=1),
                                          min(pubblicata + timedelta(days=int(self.imp.get("giorni", 7))), self.fine))
        if esito.riuscito:
            self.cache[notizia["id"]] = esito.come_dati()
            self.nuove += 1
            if self.nuove % 20 == 0:
                self.salva()
                log.info("Termometro: %d ricerche fatte", self.nuove)
        return esito

    def salva(self) -> None:
        self.percorso.parent.mkdir(parents=True, exist_ok=True)
        self.percorso.write_text(json.dumps(self.cache, ensure_ascii=False), encoding="utf-8")


def _momenti(primo: date, ultimo: date, fine: datetime) -> list[datetime]:
    momenti = []
    g = primo
    while g <= ultimo:
        for ora in ORE_DEI_GIRI:
            m = datetime.combine(g, time(ora), tzinfo=FUSO)
            if m <= fine:
                momenti.append(m.astimezone(timezone.utc))
        g += timedelta(days=1)
    return momenti


def _vecchio_radar(costruttore: Costruttore, storie, config: Configurazione) -> set[str]:
    """Le regole di prima (fino all'8 dicembre): almeno 2 fonti "alternative"
    (testate online, inchiesta, divulgatori: Il Post, Open, Fanpage e
    QuiFinanza comprese), al massimo 1 tra agenzie e quotidiani nazionali,
    più le segnalazioni di una sola fonte d'inchiesta. Restituisce gli id
    delle notizie mostrate."""
    grandi = {"Agenzie e all-news", "Quotidiani nazionali"}
    alternative = {"Testate online e settimanali", "Inchiesta e fact-checking", "Divulgatori social"}
    categoria = lambda n: config.fonti_per_id[n["fonte"]].categoria  # noqa: E731
    conta = lambda s, cat: len({n["fonte"] for n in s.notizie if categoria(n) in cat})  # noqa: E731
    coperte = [s for s in storie if conta(s, grandi) > 1]
    mostrate: set[str] = set()
    for s in storie:
        if conta(s, grandi) > 1:
            continue
        ammesse = [n for n in s.notizie if categoria(n) not in alternative
                   or config.fuori_dai_radar_ammessa(dict(n, raccolto=n.get("raccolto", "")))]
        fonti_alt = {n["fonte"] for n in ammesse if categoria(n) in alternative}
        if not fonti_alt:
            continue
        if len(fonti_alt) >= 2 or (len(fonti_alt) == 1 and categoria(
                next(n for n in ammesse if n["fonte"] in fonti_alt)) == "Inchiesta e fact-checking"):
            if not any(somiglianza_gruppi(s, c) >= 0.20 for c in coperte):
                mostrate |= {n["id"] for n in ammesse if categoria(n) in alternative}
    return mostrate


def _passo(sim: Simulazione, valutazione: radar.Valutazione, storie, regole: Regole,
           termometro: TermometroRapporto, momento: datetime, minimo: int) -> None:
    durata = timedelta(days=int(regole.fdr.get("giorni_in_pagina", 7)))
    for n, motivo in valutazione.scarti:
        if n["id"] not in sim._note:
            sim.scarti.setdefault(n["id"], (n, motivo))
    for c in valutazione.candidati:
        if sim.nota(c.membri):
            for v in sim.voci:  # notizie nuove sulla stessa storia: si aggiungono
                if v.membri & set(c.membri):
                    for n in c.altre:
                        if n["id"] not in v.membri:
                            v.altre.append(n)
                            v.membri.add(n["id"])
            continue
        for i in c.membri:
            sim._note[i] = set(c.membri)
            sim.scarti.pop(i, None)
        esito = termometro.esito(c.principale, sempre=sim.variante != "A")
        if esito is None:
            controllo, prima, dopo = "non controllata", [], []
        elif not esito.riuscito:
            controllo, prima, dopo = "controllo non riuscito", [], []
        else:
            controllo = "controllata"
            prima = [u.__dict__ for u in esito.grandi if u.data and da_iso(u.data) <= momento]
            dopo = [u.__dict__ for u in esito.grandi if u.data and da_iso(u.data) > momento]
        if len(prima) >= minimo:
            sim.coperte.append((c.principale, prima))
            continue
        sim.voci.append(Voce(principale=c.principale, altre=list(c.altre), sezione=c.sezione, entrata=momento,
                             membri=set(c.membri), controllo=controllo, grandi_prima=prima,
                             riprese=[u for u in dopo if da_iso(u["data"]) <= momento + durata]))
    # Riprese dai nostri feed, finché la notizia è in pagina.
    indice = {n["id"]: s for s in storie for n in s.notizie}
    for v in sim.voci:
        if momento - v.entrata > durata:
            continue
        for membro in list(v.membri):
            s = indice.get(membro)
            if not s:
                continue
            for g in s.notizie:
                if regole.grande(g) and da_iso(g["pubblicato"]) > v.entrata and \
                        g["fonte"] not in {r.get("fonte") for r in v.riprese}:
                    v.riprese.append({"testata": regole.fonte(g).nome, "fonte": g["fonte"], "titolo": g["titolo"],
                                      "link": g["link"], "data": g["pubblicato"]})


def esegui(config: Configurazione, cartella_dati: Path, con_termometro: bool, fine: datetime) -> dict:
    costruttore = Costruttore(config, cartella_dati, cartella_dati.parent / "site")
    cartella = cartella_dati / "storico"
    grezze = []
    giorni = sorted(date.fromisoformat(p.stem) for p in cartella.glob("*.json"))
    for p in sorted(cartella.glob("*.json")):
        grezze += [dict(n, raccolto=n.get("raccolto", "")) for n in leggi(p)]
    notizie = costruttore.notizie_valide(grezze)
    notizie.sort(key=lambda n: n["pubblicato"])
    momenti = _momenti(giorni[0], giorni[-1], fine)
    log.info("Rapporto: %d notizie, %d giorni (%s - %s), %d giri simulati",
             len(notizie), len(giorni), giorni[0], giorni[-1], len(momenti))

    termometro = TermometroRapporto(config, cartella_dati / "radar" / "cache_rapporto.json", con_termometro, fine)
    minimo = int((config.impostazioni.get("termometro") or {}).get("min_grandi", 2))
    regole = {nome: Regole(config, da_soli=soli) for nome, (_, soli) in VARIANTI.items()}
    simulazioni = {nome: Simulazione(nome) for nome in VARIANTI}
    collocazione: dict[str, dict[str, set[str]]] = {"prima": defaultdict(set), "dopo": defaultdict(set)}
    instagram = {n["id"]: n for n in notizie if n.get("canale") == "instagram"}
    cfg_oggi, cfg_tutte = config["oggi"], config["tutte"]
    finestra_radar = timedelta(hours=int(config["fuori_dai_radar"].get("finestra_ore", 72)))

    def finestra(momento, ore):
        inizio = momento - (ore if isinstance(ore, timedelta) else timedelta(hours=ore))
        return [n for n in notizie if inizio <= data(n) <= momento]

    for i, momento in enumerate(momenti, start=1):
        storie72 = costruttore.storie(finestra(momento, finestra_radar))
        for nome in sorted(simulazioni, key=lambda k: k == "A"):  # prima B: le sue ricerche servono anche ad A
            sim = simulazioni[nome]
            _passo(sim, radar.valuta(storie72, regole[nome]), storie72, regole[nome], termometro, momento, minimo)
        # "Oggi" e "Tutte" (uguali prima e dopo) e il vecchio Fuori dai radar.
        storie48 = costruttore.storie(finestra(momento, cfg_tutte["finestra_ore"]))
        storie24 = [s for s in costruttore.storie(finestra(momento, cfg_oggi["finestra_ore"]))
                    if len(s.fonti) >= cfg_oggi["min_fonti"]]
        storie24.sort(key=lambda s: costruttore.punteggio(s, momento), reverse=True)
        in_oggi = {n["id"] for s in storie24[: cfg_oggi["max_storie"]] for n in s.notizie}
        in_tutte = {n["id"] for s in storie48 if len(s.fonti) >= 2 for n in s.notizie}
        conteggio: Counter = Counter()
        for n in sorted((n for s in storie48 if len(s.fonti) < 2 for n in s.notizie),
                        key=lambda n: n["pubblicato"], reverse=True):
            if conteggio[n["fonte"]] < cfg_tutte["max_notizie_singole_per_fonte"]:
                conteggio[n["fonte"]] += 1
                in_tutte.add(n["id"])
        vecchio = _vecchio_radar(costruttore, storie48, config)
        for id_post in instagram:
            for posto, insieme in (("Oggi", in_oggi), ("Tutte", in_tutte)):
                if id_post in insieme:
                    collocazione["prima"][id_post].add(posto)
                    collocazione["dopo"][id_post].add(posto)
            if id_post in vecchio:
                collocazione["prima"][id_post].add("Fuori dai radar")
        if i % 10 == 0:
            log.info("Rapporto: giro %d di %d (%s)", i, len(momenti), momento.astimezone(FUSO).strftime("%d/%m %H:%M"))
    termometro.salva()

    attiva = "B" if (config["fuori_dai_radar"].get("da_soli") or {}).get("canali") else "A"
    for nome, sim in simulazioni.items():
        for v in sim.voci:
            if nome == attiva:
                for m in v.membri:
                    if m in instagram:
                        collocazione["dopo"][m].add("Fuori dai radar")
    return {"simulazioni": simulazioni, "attiva": attiva, "giorni": giorni, "momenti": momenti,
            "collocazione": collocazione, "instagram": instagram, "notizie": notizie,
            "termometro": termometro, "config": config}


# -- scrittura del rapporto --------------------------------------------------------------

def _giorno(d: datetime | str) -> str:
    if isinstance(d, str):
        d = da_iso(d)
    return d.astimezone(FUSO).strftime("%d/%m")


def _riga_voce(v: Voce, config: Configurazione) -> str:
    n = v.principale
    fonte = config.fonti_per_id[n["fonte"]].nome
    social = " (post Instagram)" if n.get("canale") == "instagram" else ""
    anche = (" · anche su " + ", ".join(dict.fromkeys(config.fonti_per_id[a["fonte"]].nome for a in v.altre))) if v.altre else ""
    stato = ""
    if v.riprese:
        stato = " · ripresa da " + ", ".join(dict.fromkeys(r["testata"] for r in v.riprese))
    if v.grandi_prima:
        stato += " · prima ne aveva parlato " + ", ".join(u["testata"] for u in v.grandi_prima)
    if v.controllo != "controllata":
        stato += f" · {v.controllo}"
    titolo = n["titolo"].replace("|", "/")
    return f"- {_giorno(n['pubblicato'])} · **{fonte}**{social}: [{titolo}]({n['link']}){anche}{stato}"


def _elenco(sim: Simulazione, config: Configurazione) -> list[str]:
    righe = []
    per_settimana: dict[str, list[Voce]] = defaultdict(list)
    for v in sim.voci:
        per_settimana[radar.settimana(v.entrata)].append(v)
    for nome in sorted(per_settimana):
        voci = per_settimana[nome]
        anno, numero = nome.split("-W")
        lunedi = date.fromisocalendar(int(anno), int(numero), 1)
        righe.append(f"\n### Settimana {lunedi:%d/%m} – {lunedi + timedelta(days=6):%d/%m} ({len(voci)} notizie)\n")
        for chiave, titolo in radar.SEZIONI.items():
            dentro = sorted((v for v in voci if v.sezione == chiave), key=lambda v: v.principale["pubblicato"], reverse=True)
            righe.append(f"**{titolo}** ({len(dentro)})\n")
            righe += [_riga_voce(v, config) for v in dentro] or ["- nessuna"]
            righe.append("")
    return righe


def _cerca(sim: Simulazione, schema: str) -> tuple[str, str]:
    """Cerca una notizia attesa: (esito, dettaglio)."""
    rx = re.compile(schema, re.I)
    for v in sim.voci:
        for n in [v.principale] + v.altre:
            if rx.search(n["titolo"]):
                ruolo = "" if n is v.principale else f" (come «anche su» di {v.principale['fonte']})"
                dettaglio = f"entra il {_giorno(v.entrata)} in «{radar.SEZIONI[v.sezione]}»{ruolo}"
                if v.grandi_prima:
                    dettaglio += "; prima ne aveva parlato " + ", ".join(u["testata"] for u in v.grandi_prima)
                if v.riprese:
                    dettaglio += "; poi ripresa da " + ", ".join(dict.fromkeys(r["testata"] for r in v.riprese))
                return "✅ compare", dettaglio
    for n, grandi in sim.coperte:
        if rx.search(n["titolo"]):
            return "⛔ esclusa dal termometro", "ne avevano già parlato " + ", ".join(
                f"{u['testata']} ({_giorno(u['data'])})" for u in grandi)
    for n, motivo in sim.scarti.values():
        if rx.search(n["titolo"]):
            return "❌ non compare", f"scartata: {motivo}"
    return "❌ non compare", "non trovata tra le candidate"


def scrivi(risultato: dict, cartella_dati: Path, con_termometro: bool) -> Path:
    config: Configurazione = risultato["config"]
    sims: dict[str, Simulazione] = risultato["simulazioni"]
    attiva = risultato["attiva"]
    giorni = risultato["giorni"]
    n_giorni = len(giorni)
    termometro: TermometroRapporto = risultato["termometro"]
    r = []
    r.append("# Rapporto su «Fuori dai radar»\n")
    r.append(f"Ricostruzione giorno per giorno dal {giorni[0]:%d/%m/%Y} al {giorni[-1]:%d/%m/%Y} "
             f"({n_giorni} giorni, tre aggiornamenti simulati al giorno), con le regole nuove.\n")
    if con_termometro:
        r.append(f"**Termometro: acceso** (Google News, ricerca sul periodo dal giorno prima a 7 giorni dopo "
                 f"ogni notizia; {len(termometro.cache)} ricerche in cache). Una notizia è esclusa se, al "
                 "momento in cui sarebbe entrata, almeno 2 grandi testate ne avevano già parlato; gli "
                 "articoli dei grandi usciti dopo diventano «ripresa da».\n")
    else:
        r.append("**Termometro: spento.** Da qui non si raggiungono Google News né GDELT, quindi questa "
                 "versione mostra cosa uscirebbe **senza** termometro. La versione con il termometro si "
                 "genera su GitHub (azione «Rapporto Fuori dai radar»).\n")

    r.append("\n## Le due varianti a confronto\n")
    r.append("| | " + " | ".join(f"Variante {k}" for k in sims) + " |")
    r.append("|---|" + "---|" * len(sims))
    r.append("| Regola | " + " | ".join(VARIANTI[k][0] for k in sims) + " |")
    r.append("| Notizie in 30 giorni | " + " | ".join(str(len(s.voci)) for s in sims.values()) + " |")
    r.append("| Media al giorno | " + " | ".join(f"{len(s.voci) / n_giorni:.1f}" for s in sims.values()) + " |")
    for chiave, titolo in radar.SEZIONI.items():
        r.append(f"| … {titolo} | " + " | ".join(
            f"{sum(v.sezione == chiave for v in s.voci)} ({sum(v.sezione == chiave for v in s.voci) / n_giorni:.1f}/giorno)"
            for s in sims.values()) + " |")
    giorni_vuoti = {k: sum(1 for g in giorni if not any(v.entrata.astimezone(FUSO).date() == g for v in s.voci))
                    for k, s in sims.items()}
    r.append("| Giorni senza nessuna notizia nuova | " + " | ".join(str(giorni_vuoti[k]) for k in sims) + " |")
    r.append("| Escluse dal termometro | " + " | ".join(str(len(s.coperte)) for s in sims.values()) + " |")
    if con_termometro:
        stime = []
        for s in sims.values():
            controllate = sum(1 for v in s.voci if v.controllo == "controllata") + len(s.coperte)
            non = sum(1 for v in s.voci if v.controllo == "non controllata")
            if not non or not controllate:
                stime.append(f"{len(s.voci) / n_giorni:.1f} (tutte controllate)" if not non else "—")
                continue
            quota = len(s.coperte) / controllate
            stima = (len(s.voci) - non) + non * (1 - quota)
            stime.append(f"{stima / n_giorni:.1f} al giorno (stima: {non} notizie fuori campione, il termometro "
                         f"ne esclude il {quota:.0%})")
        r.append("| Media al giorno con il termometro | " + " | ".join(stime) + " |")
    r.append("| Notizie poi riprese dai grandi | " + " | ".join(str(sum(1 for v in s.voci if v.riprese)) for s in sims.values()) + " |")
    r.append(f"\nNel file `config.yaml` adesso è attiva la **variante {attiva}**.\n")

    r.append("\n### Fonti più presenti\n")
    for k, s in sims.items():
        conto = Counter(config.fonti_per_id[v.principale["fonte"]].nome for v in s.voci)
        r.append(f"- **Variante {k}**: " + ", ".join(f"{nome} {n}" for nome, n in conto.most_common(12)))

    r.append("\n## Quante notizie ha scartato ciascun filtro\n")
    r.append("Notizie delle fonti radar che non sono mai entrate, per il primo motivo incontrato "
             "(ogni notizia contata una volta).\n")
    motivi = sorted({m for s in sims.values() for _, m in s.scarti.values()} | {"termometro"})
    r.append("| Filtro | " + " | ".join(f"Variante {k}" for k in sims) + " |")
    r.append("|---|" + "---|" * len(sims))
    for m in motivi:
        valori = [len(s.coperte) if m == "termometro" else sum(1 for _, x in s.scarti.values() if x == m) for s in sims.values()]
        r.append(f"| {m} | " + " | ".join(str(x) for x in valori) + " |")

    r.append("\n## Le notizie che devono comparire\n")
    for k in sims:
        r.append(f"\n**Variante {k}**\n")
        for nome, schema in ATTESE:
            esito, dettaglio = _cerca(sims[k], schema)
            r.append(f"- {esito}: {nome} — {dettaglio}")
    r.append("\n## Le cose che non devono comparire\n")
    for k in sims:
        r.append(f"\n**Variante {k}**\n")
        for nome, schema in NON_ATTESE:
            esito, dettaglio = _cerca(sims[k], schema)
            buono = "✅ non compare" if esito != "✅ compare" else "❌ compare"
            r.append(f"- {buono}: {nome}" + (f" — {dettaglio}" if esito == "✅ compare" else ""))
        brutti = [v for v in sims[k].voci if v.principale.get("canale") == "instagram" and (
            re.match(r"^(leggi|segui|scopri|swipe)\b", v.principale["titolo"], re.I)
            or re.search(r"\b(d\.lgs|art|n)\.$", v.principale["titolo"], re.I))]
        r.append(f"- {'✅' if not brutti else '❌'} titoli Instagram tagliati o fatti solo di un invito: {len(brutti)}")
        insalute = [v for v in sims[k].voci if "/in-salute/" in v.principale["link"]]
        r.append(f"- {'✅' if not insalute else '❌'} comunicati della sezione «in-salute» della Gazzetta: {len(insalute)}")

    r.append("\n## Instagram: dove finiscono i post, prima e dopo\n")
    r.append("Per ogni post si conta il posto «migliore» in cui è comparso almeno una volta "
             "(Fuori dai radar, poi Oggi, poi Tutte). «Prima» = regole fino all'8 dicembre; «dopo» = "
             f"regole nuove (variante {attiva}). Oggi e Tutte non cambiano.\n")
    ordine = ["Fuori dai radar", "Oggi", "Tutte"]

    def posto(insieme):
        return next((p for p in ordine if p in insieme), "da nessuna parte")

    per_account: dict[str, Counter] = defaultdict(Counter)
    for id_post, n in risultato["instagram"].items():
        per_account[n["fonte"]]["totale"] += 1
        per_account[n["fonte"]]["prima: " + posto(risultato["collocazione"]["prima"].get(id_post, set()))] += 1
        per_account[n["fonte"]]["dopo: " + posto(risultato["collocazione"]["dopo"].get(id_post, set()))] += 1
    colonne = ["da nessuna parte", "Tutte", "Oggi", "Fuori dai radar"]
    r.append("| Account | Post | " + " | ".join(f"Prima: {c}" for c in colonne) + " | " + " | ".join(f"Dopo: {c}" for c in colonne) + " |")
    r.append("|---|---|" + "---|" * (2 * len(colonne)))
    totale: Counter = Counter()
    for fonte, c in sorted(per_account.items(), key=lambda x: -x[1]["totale"]):
        totale.update(c)
        r.append(f"| {config.fonti_per_id[fonte].nome} | {c['totale']} | "
                 + " | ".join(str(c[f'prima: {x}']) for x in colonne) + " | "
                 + " | ".join(str(c[f'dopo: {x}']) for x in colonne) + " |")
    r.append(f"| **Totale** | {totale['totale']} | " + " | ".join(str(totale[f'prima: {x}']) for x in colonne)
             + " | " + " | ".join(str(totale[f'dopo: {x}']) for x in colonne) + " |")

    # Account fermi
    ultimo: dict[str, str] = {}
    for n in risultato["notizie"]:
        if n["pubblicato"] > ultimo.get(n["fonte"], ""):
            ultimo[n["fonte"]] = n["pubblicato"]
    fine = max(ultimo.values())
    fermi = [(f, u) for f, u in ultimo.items() if da_iso(fine) - da_iso(u) > timedelta(days=7)]
    if fermi:
        r.append("\n**Fonti che non pubblicano da più di 7 giorni** (restano nell'elenco): " +
                 ", ".join(f"{config.fonti_per_id[f].nome} (ultima notizia il {_giorno(u)})" for f, u in sorted(fermi)))

    r.append("\n## Quotidiani locali: le sezioni\n")
    r.append("Quante notizie per sezione nei 30 giorni, e quali sezioni contano per «Dai territori» "
             "(campo `sezioni` in sources.yaml). Per Il Mattino, Giornale di Sicilia, LaC News24 e le "
             "edizioni locali di Repubblica le sezioni sono **una proposta da confermare**.\n")
    for f in config.fonti:
        if f.categoria not in (config["fuori_dai_radar"].get("categorie_locali") or []):
            continue
        conto: Counter = Counter()
        for n in risultato["notizie"]:
            if n["fonte"] == f.id:
                conto[_chiave_sezione(n["link"])] += 1
        r.append(f"\n**{f.nome}** (editore: {f.editore or 'da indicare'}) — sezioni tenute: "
                 + (", ".join(f"`{s}`" for s in f.sezioni) or "tutte"))
        r.append("")
        r.append("| Sezione | Notizie | Conta? |")
        r.append("|---|---|---|")
        for k, v in conto.most_common(15):
            conta = any(_sezione_combacia(s, k) for s in f.sezioni)
            r.append(f"| `{k}` | {v} | {'sì' if conta else 'no'} |")

    r.append(f"\n## Elenco completo, variante {attiva} (quella attiva)\n")
    r += _elenco(sims[attiva], config)
    percorso = cartella_dati / "rapporto_radar.md"
    percorso.write_text("\n".join(r) + "\n", encoding="utf-8")

    altre = [k for k in sims if k != attiva]
    a = [f"# Rapporto su «Fuori dai radar»: l'altra variante\n"]
    for k in altre:
        a.append(f"\n## Elenco completo, variante {k}\n\n{VARIANTI[k][0]}.\n")
        a += _elenco(sims[k], config)
    (cartella_dati / "rapporto_radar_altra_variante.md").write_text("\n".join(a) + "\n", encoding="utf-8")
    return percorso


def _chiave_sezione(link: str) -> str:
    """La sezione di un indirizzo, per il conteggio: "news/bari",
    "napoli/cronaca" (Repubblica locale), "calabria/cosenza", "2026/…"."""
    parti = urlsplit(link)
    pezzi = [p for p in parti.path.split("/") if p]
    if not pezzi:
        return "/"
    if pezzi[0].isdigit():
        return pezzi[0] + "/…"
    sottodominio = parti.netloc.split(".")[0]
    if sottodominio in ("napoli", "bari", "palermo"):
        return f"{sottodominio}/{pezzi[0]}"
    if len(pezzi) > 1 and not (pezzi[1].endswith(".html") or len(pezzi[1]) > 30 or pezzi[1].isdigit()):
        return f"{pezzi[0]}/{pezzi[1]}"
    return pezzi[0]


def _sezione_combacia(sezione: str, chiave: str) -> bool:
    """La sezione di sources.yaml (es. "/news/bari/" o "napoli.repubblica.it/cronaca/")
    corrisponde alla chiave del conteggio (es. "news/bari" o "napoli/cronaca")?"""
    s = sezione.strip("/")
    if ".it/" in s:
        host, _, percorso = s.partition(".it/")
        primo = host.split(".")[0]
        s = f"{primo}/{percorso}" if primo in ("napoli", "bari", "palermo") else percorso
    s = s.strip("/")
    return chiave == s or chiave.startswith(s + "/")
