"""Fuori dai radar: quali notizie entrano, la loro memoria e l'archivio.

Come funziona, in breve:

1. si raggruppano per argomento le notizie delle ultime ore (lo stesso
   raggruppamento delle altre pagine);
2. in ogni gruppo si guardano le fonti "radar" (inchiesta, divulgatori,
   testate online, quotidiani locali) e le fonti "grandi";
3. una notizia diventa candidata se ne parla una fonte radar (o due, o due
   quotidiani locali di editori diversi, secondo le regole in config.yaml),
   se nei nostri feed ne parla al massimo un grande e se non è un'opinione,
   una rubrica, un contenuto sponsorizzato o un genere escluso;
4. il termometro (termometro.py) controlla fuori dai nostri feed che i grandi
   non ne abbiano parlato: solo allora la notizia entra in pagina;
5. ogni notizia resta in pagina 7 giorni, con una riga di stato aggiornata
   (per esempio "Ripresa da Corriere della Sera dopo 2 giorni"), e viene
   salvata per sempre nell'archivio settimanale (data/radar/AAAA-Wnn.json).

Le regole sono identiche per tutte le fonti, di qualunque area politica.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import Configurazione
from .instagram import scarto_didascalia
from .raggruppa import Gruppo, coseno, somiglianza_gruppi
from .termometro import Esito, Termometro
from .testo import chiave_link

log = logging.getLogger("giornalize.radar")

FUSO = ZoneInfo("Europe/Rome")
SEZIONI = {
    "inchieste": "Inchieste e approfondimenti",
    "territori": "Dai territori",
    "falsi": "Falsi in circolazione",
}
CAMPI_NOTIZIA = ("id", "fonte", "titolo", "estratto", "link", "pubblicato", "canale")


def iso(momento: datetime) -> str:
    return momento.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def da_iso(testo: str) -> datetime:
    return datetime.fromisoformat(testo.replace("Z", "+00:00"))


def settimana(momento: datetime) -> str:
    """'2026-W50': la settimana (ora italiana) di un momento."""
    anno, numero, _ = momento.astimezone(FUSO).isocalendar()
    return f"{anno}-W{numero:02d}"


# -- le regole ----------------------------------------------------------------

class Regole:
    """Le regole di config.yaml, pronte da usare. `da_soli` permette di
    provare un'altra variante senza toccare il file (serve al rapporto)."""

    def __init__(self, config: Configurazione, da_soli: dict | None = None):
        self.config = config
        fdr = config["fuori_dai_radar"]
        self.fdr = fdr
        self.categorie_grandi = set(fdr.get("categorie_grandi") or [])
        self.fonti_grandi = set(fdr.get("fonti_grandi") or [])
        self.categorie_radar = set(fdr.get("categorie_radar") or [])
        self.categorie_locali = set(fdr.get("categorie_locali") or [])
        soli = da_soli if da_soli is not None else (fdr.get("da_soli") or {})
        self.soli_categorie = set(soli.get("categorie") or [])
        self.soli_canali = set(soli.get("canali") or [])
        self.min_fonti_radar = int(fdr.get("min_fonti_radar", 2))
        self.min_editori_locali = int(fdr.get("min_editori_locali", 2))
        self.max_grandi = int(fdr.get("max_fonti_grandi", 1))
        self.somiglianza = float(fdr.get("somiglianza_con_argomenti_coperti", 0) or 0)
        falsi = fdr.get("falsi") or {}
        self.falsi_fonti = set(falsi.get("fonti") or [])
        self.falsi_titoli = [re.compile(t, re.I) for t in falsi.get("titoli") or []]
        self.generi = [
            (g["nome"], [re.compile(t, re.I) for t in g.get("titoli") or []], list(g.get("indirizzi") or []))
            for g in fdr.get("generi_esclusi") or []
        ]
        sponsor = config.impostazioni.get("sponsor") or {}
        self.sponsor_indirizzi = list(sponsor.get("indirizzi") or [])
        self.sponsor_titoli = [re.compile(t, re.I) for t in sponsor.get("titoli") or []]
        self.sponsor_didascalie = list(sponsor.get("didascalie") or [])

    def fonte(self, n: dict):
        return self.config.fonti_per_id[n["fonte"]]

    def grande(self, n: dict) -> bool:
        f = self.fonte(n)
        return f.id in self.fonti_grandi or f.categoria in self.categorie_grandi

    def radar(self, n: dict) -> bool:
        return not self.grande(n) and self.fonte(n).categoria in self.categorie_radar

    def locale(self, n: dict) -> bool:
        return self.fonte(n).categoria in self.categorie_locali

    def da_solo(self, n: dict) -> bool:
        return self.fonte(n).categoria in self.soli_categorie or n.get("canale") in self.soli_canali

    def editore(self, n: dict) -> str:
        f = self.fonte(n)
        return f.editore or f.id

    def motivo_esclusione(self, n: dict) -> str:
        """Perché una notizia di una fonte radar non può entrare ("" se può).
        Il motivo serve anche al rapporto, per contare cosa scarta ogni filtro."""
        f = self.fonte(n)
        social = n.get("canale") in ("instagram", "manuale")
        testo_social = f"{n['titolo']}\n{n.get('estratto', '')}" if social else ""
        if (any(p in n["link"] for p in self.sponsor_indirizzi) or any(t.search(n["titolo"]) for t in self.sponsor_titoli)
                or n.get("scarto") == "sponsor" or (social and scarto_didascalia(testo_social, self.sponsor_didascalie))):
            return "sponsor"
        if n.get("scarto") == "rubrica" or (social and scarto_didascalia(testo_social, f.escludi_didascalie)):
            return "rubrica"
        if not self.config.fuori_dai_radar_ammessa(dict(n, raccolto=n.get("raccolto", ""))):
            return "opinione, rubrica o diretta"
        if self.locale(n) and f.sezioni and not any(s in n["link"] for s in f.sezioni):
            return "sezione locale"
        for nome, titoli, indirizzi in self.generi:
            if any(t.search(n["titolo"]) for t in titoli) or any(p in n["link"] for p in indirizzi):
                return f"genere: {nome}"
        return ""

    def sezione(self, n: dict) -> str:
        if n["fonte"] in self.falsi_fonti or any(t.search(n["titolo"]) for t in self.falsi_titoli):
            return "falsi"
        return "territori" if self.locale(n) else "inchieste"


# -- i candidati ----------------------------------------------------------------

@dataclass
class Candidato:
    principale: dict
    altre: list[dict]
    sezione: str
    grandi_nei_feed: list[dict]

    @property
    def membri(self) -> list[str]:
        return [self.principale["id"]] + [n["id"] for n in self.altre]


@dataclass
class Valutazione:
    candidati: list[Candidato] = field(default_factory=list)
    # notizie radar scartate, con il motivo (per il rapporto)
    scarti: list[tuple[dict, str]] = field(default_factory=list)


def _ordine_principale(regole: Regole, n: dict):
    # Si preferisce l'inchiesta o il fact-checking, poi la notizia più vecchia.
    return (0 if regole.fonte(n).categoria == "Inchiesta e fact-checking" else 1, n["pubblicato"], n["id"])


def valuta(storie: list[Gruppo], regole: Regole) -> Valutazione:
    """Applica le regole di ingresso a tutte le storie raggruppate."""
    esito = Valutazione()
    coperte = [s for s in storie if len({n["fonte"] for n in s.notizie if regole.grande(n)}) > regole.max_grandi]
    for s in storie:
        radar = [n for n in s.notizie if regole.radar(n)]
        if not radar:
            continue
        grandi = [n for n in s.notizie if regole.grande(n)]
        if len({n["fonte"] for n in grandi}) > regole.max_grandi:
            esito.scarti += [(n, "grandi nei nostri feed") for n in radar]
            continue
        ammesse = []
        for n in radar:
            motivo = regole.motivo_esclusione(n)
            if motivo:
                esito.scarti.append((n, motivo))
            else:
                ammesse.append(n)
        locali = [n for n in ammesse if regole.locale(n)]
        altre = [n for n in ammesse if not regole.locale(n)]

        principale = None
        if altre and (any(regole.da_solo(n) for n in altre)
                      or len({n["fonte"] for n in altre}) >= regole.min_fonti_radar):
            principale = min(altre, key=lambda n: _ordine_principale(regole, n))
        elif locali and len({regole.editore(n) for n in locali}) >= regole.min_editori_locali:
            principale = min(locali, key=lambda n: (n["pubblicato"], n["id"]))
        if principale is None:
            for n in ammesse:
                esito.scarti.append((n, "un solo editore locale" if regole.locale(n) else "serve un'altra fonte radar"))
            continue
        # Controllo di somiglianza (fatto per ultimo perché è il più lento):
        # un dettaglio di una storia molto raccontata dai grandi non conta.
        if regole.somiglianza and any(somiglianza_gruppi(s, c) >= regole.somiglianza for c in coperte):
            esito.scarti += [(n, "grandi nei nostri feed (storia simile)") for n in ammesse]
            continue
        # Un articolo per fonte: per ogni altra fonte si tiene il più vecchio.
        viste = {principale["fonte"]}
        compagne = []
        for n in sorted(ammesse, key=lambda n: n["pubblicato"]):
            if n["fonte"] not in viste:
                viste.add(n["fonte"])
                compagne.append(n)
        esito.candidati.append(Candidato(principale=principale, altre=compagne,
                                         sezione=regole.sezione(principale), grandi_nei_feed=grandi))
    return esito


def soglia_ripresa(config: Configurazione) -> float:
    return float(config["raggruppamento"].get("soglia_somiglianza", 0.30))


def approvati(config: Configurazione, post: list[dict], regole: Regole, ora: datetime) -> list[Candidato]:
    """I post approvati in redazione, pronti per il termometro: ne basta uno,
    ma solo dopo `attesa_ore` dalla pubblicazione (i grandi hanno il tempo di
    parlarne) e se l'approvazione è recente (poi la notizia ha fatto il suo giro)."""
    attesa = timedelta(hours=float((config.impostazioni.get("redazione") or {}).get("attesa_ore", 48)))
    return [
        Candidato(principale=n, altre=[], sezione=regole.sezione(n), grandi_nei_feed=[])
        for n in post
        if n.get("ai") and ora - da_iso(n["pubblicato"]) >= attesa and ora - da_iso(n["approvato"]) < attesa + timedelta(days=2)
    ]


def indice_storie(storie: list[Gruppo]) -> dict[str, Gruppo]:
    return {n["id"]: s for s in storie for n in s.notizie}


def riprese_nei_feed(membri, indice: dict[str, Gruppo], regole: Regole, soglia: float):
    """(storia, articolo di un grande) molto simili a una delle notizie `membri`."""
    per_storia: dict[int, tuple[Gruppo, list[str]]] = {}
    for m in membri:
        s = indice.get(m)
        if s is not None:
            per_storia.setdefault(id(s), (s, []))[1].append(m)
    for s, presenti in per_storia.values():
        for g in s.notizie:
            if regole.grande(g) and any(
                    coseno(s.vettori.get(g["id"], {}), s.vettori.get(m, {})) >= soglia for m in presenti):
                yield s, g


# -- la memoria ------------------------------------------------------------------

def _piccola(n: dict) -> dict:
    return {k: n.get(k, "") for k in CAMPI_NOTIZIA} | ({"ai": True} if n.get("ai") else {})


def _uscita_da_feed(n: dict, config: Configurazione) -> dict:
    return {"testata": config.fonti_per_id[n["fonte"]].nome, "titolo": n["titolo"], "link": n["link"],
            "data": n["pubblicato"], "da": "feed"}


class StatoRadar:
    """La memoria di Fuori dai radar (data/radar/stato.json) e l'archivio
    settimanale (data/radar/AAAA-Wnn.json, che non viene mai cancellato)."""

    def __init__(self, cartella: Path):
        self.cartella = cartella
        self.percorso = cartella / "stato.json"
        dati = {}
        if self.percorso.exists():
            try:
                dati = json.loads(self.percorso.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                log.error("data/radar/stato.json non è leggibile: si riparte da zero")
        self.voci: dict[str, dict] = dati.get("voci", {})
        self.termometro: dict = dati.get("termometro", {})

    # -- lettura -------------------------------------------------------------------

    def in_pagina(self) -> list[dict]:
        return [v for v in self.voci.values() if v["stato"] == "in_pagina"]

    def _trova(self, membri: list[str]) -> dict | None:
        cercati = set(membri)
        for v in self.voci.values():
            if cercati & set(v["membri"]):
                return v
        return None

    # -- aggiornamento ------------------------------------------------------------------

    def aggiorna(self, valutazione: Valutazione, storie: list[Gruppo], config: Configurazione,
                 termometro: Termometro | None, ora: datetime) -> dict:
        """Un giro: nuove candidate, controlli del termometro, riprese dei
        grandi, pulizia. Restituisce qualche numero per il registro."""
        fdr = config["fuori_dai_radar"]
        imp = config.impostazioni.get("termometro") or {}
        conto = {"nuove": 0, "entrate": 0, "coperte": 0, "controlli": 0, "falliti": 0}

        for c in valutazione.candidati:
            voce = self._trova(c.membri)
            if voce is None:
                voce = {
                    "id": c.principale["id"], "sezione": c.sezione, "notizia": _piccola(c.principale),
                    "altre": [], "membri": [], "stato": "in_attesa", "visto_dal": iso(ora),
                    "in_pagina_dal": "", "controllo": {}, "ultimo_controllo": "", "tentativi_falliti": 0,
                    "riprese": [], "grandi_nei_feed": [],
                }
                self.voci[voce["id"]] = voce
                conto["nuove"] += 1
            elif c.principale.get("ai") and not voce["notizia"].get("ai"):
                # Approvato un post già presente: vale il testo approvato, e si ricontrolla.
                voce.update(notizia=_piccola(c.principale), sezione=c.sezione, stato="in_attesa",
                            visto_dal=iso(ora), in_pagina_dal="", tentativi_falliti=0)
            for n in c.altre:
                if n["id"] not in voce["membri"] and n["id"] != voce["id"]:
                    voce["altre"].append(_piccola(n))
            voce["membri"] = list(dict.fromkeys(voce["membri"] + c.membri))
            for g in c.grandi_nei_feed:
                uscita = _uscita_da_feed(g, config)
                if uscita["link"] not in {u["link"] for u in voce["grandi_nei_feed"]}:
                    voce["grandi_nei_feed"].append(uscita)

        # Riprese dai nostri feed: se un grande pubblica un articolo molto
        # simile a una notizia in pagina, lo si scrive nella riga di stato.
        # Non basta stare nella stessa storia (i gruppi cambiano da un giro
        # all'altro): serve la somiglianza diretta tra i due articoli.
        regole = Regole(config)
        indice = indice_storie(storie)
        for voce in self.in_pagina():
            for s, g in riprese_nei_feed(voce["membri"], indice, regole, soglia_ripresa(config)):
                self._aggiungi_ripresa(voce, _uscita_da_feed(g, config))

        # Il termometro.
        attivo = bool(imp.get("attivo")) and termometro is not None
        massimo = int(imp.get("max_controlli_per_giro", 80))
        ricontrollo = timedelta(hours=float(imp.get("ricontrolla_dopo_ore", 24)))
        attesa_massima = timedelta(hours=float(imp.get("mostra_senza_controllo_dopo_ore", 24)))
        giorni = int(imp.get("giorni", 7))
        da_controllare = sorted((v for v in self.voci.values() if v["stato"] == "in_attesa"),
                                key=lambda v: v["visto_dal"])
        da_ricontrollare = sorted(
            (v for v in self.in_pagina()
             if not v.get("senza_controllo") and (not v["ultimo_controllo"] or ora - da_iso(v["ultimo_controllo"]) >= ricontrollo)),
            key=lambda v: v["ultimo_controllo"] or "")
        if not attivo:
            for v in da_controllare:
                self._entra(v, ora, controllo_spento=True)
                conto["entrate"] += 1
        else:
            di_fila = 0
            for v in (da_controllare + da_ricontrollare)[:massimo]:
                if di_fila >= 5:
                    # 5 errori di fila: il servizio non risponde, inutile
                    # insistere in questo giro (si riprova al prossimo).
                    break
                pubblicata = da_iso(v["notizia"]["pubblicato"])
                esito = termometro.controlla(v["notizia"]["titolo"], pubblicata - timedelta(days=1),
                                             min(pubblicata + timedelta(days=giorni), ora))
                conto["controlli"] += 1
                self._registra_termometro(esito, ora)
                di_fila = 0 if esito.riuscito else di_fila + 1
                if not esito.riuscito:
                    conto["falliti"] += 1
                    v["tentativi_falliti"] += 1
                    if v["stato"] == "in_attesa" and ora - da_iso(v["visto_dal"]) >= attesa_massima:
                        self._entra(v, ora, senza_controllo=True)
                        conto["entrate"] += 1
                    continue
                v["controllo"] = esito.come_dati()
                v["ultimo_controllo"] = iso(ora)
                if v["stato"] == "in_attesa":
                    if termometro.coperta(esito):
                        v["stato"] = "coperta"
                        conto["coperte"] += 1
                    else:
                        self._entra(v, ora)
                        conto["entrate"] += 1
                for u in esito.grandi:
                    self._aggiungi_ripresa(v, {"testata": u.testata, "titolo": u.titolo, "link": u.link,
                                               "data": u.data, "da": "termometro"})
            # Le notizie che aspettano da troppo, senza che il termometro sia
            # riuscito a controllarle (es. troppe in coda), entrano comunque.
            for v in self.voci.values():
                if v["stato"] == "in_attesa" and v["tentativi_falliti"] and ora - da_iso(v["visto_dal"]) >= attesa_massima:
                    self._entra(v, ora, senza_controllo=True)
                    conto["entrate"] += 1

        # Archivio settimanale e pulizia.
        durata = timedelta(days=int(fdr.get("giorni_in_pagina", 7)))
        self._archivia(ora)
        for chiave, v in list(self.voci.items()):
            inizio = v["in_pagina_dal"] or v["visto_dal"]
            if ora - da_iso(inizio) >= durata:
                del self.voci[chiave]
        return conto

    def _entra(self, voce: dict, ora: datetime, senza_controllo: bool = False, controllo_spento: bool = False):
        voce["stato"] = "in_pagina"
        voce["in_pagina_dal"] = iso(ora)
        if senza_controllo:
            voce["senza_controllo"] = True
        if controllo_spento:
            voce["controllo_spento"] = True

    def _aggiungi_ripresa(self, voce: dict, uscita: dict) -> None:
        if not uscita.get("data") or uscita["testata"] in {r["testata"] for r in voce["riprese"]}:
            return
        # Conta come "ripresa" solo un articolo uscito dopo la notizia (con
        # un margine di un'ora) e dopo che è entrata in pagina il controllo.
        if da_iso(uscita["data"]) < da_iso(voce["notizia"]["pubblicato"]) - timedelta(hours=1):
            uscita = dict(uscita, prima=True)
        voce["riprese"].append(uscita)

    def _registra_termometro(self, esito: Esito, ora: datetime) -> None:
        t = self.termometro
        if esito.riuscito:
            t["ultimo_successo"] = iso(ora)
            t["servizio"] = esito.servizio
            t["errori_consecutivi"] = 0
        else:
            if not t.get("errori_consecutivi"):
                t["primo_errore"] = iso(ora)  # inizio della serie di errori
            t["ultimo_errore"] = iso(ora)
            t["errore"] = esito.errore
            t["errori_consecutivi"] = t.get("errori_consecutivi", 0) + 1

    def termometro_fermo(self, ora: datetime) -> bool:
        """True se il termometro non risponde da più di un giorno."""
        if not self.termometro.get("errori_consecutivi"):
            return False
        inizio = self.termometro.get("primo_errore") or self.termometro.get("ultimo_errore")
        return bool(inizio) and ora - da_iso(inizio) > timedelta(days=1)

    def _archivia(self, ora: datetime) -> None:
        per_settimana: dict[str, dict] = {}
        for v in self.in_pagina():
            per_settimana.setdefault(settimana(da_iso(v["in_pagina_dal"])), {})[v["id"]] = v
        for nome, voci in per_settimana.items():
            percorso = self.cartella / f"{nome}.json"
            archivio = leggi_settimana(percorso)
            archivio.update({k: dict(v) for k, v in voci.items()})
            _scrivi_json(percorso, {"settimana": nome, "voci": archivio})

    def salva(self, ora: datetime) -> None:
        _scrivi_json(self.percorso, {"aggiornato": iso(ora), "termometro": self.termometro, "voci": self.voci})


def leggi_settimana(percorso: Path) -> dict[str, dict]:
    if not percorso.exists():
        return {}
    try:
        return json.loads(percorso.read_text(encoding="utf-8")).get("voci", {})
    except json.JSONDecodeError:
        log.error("%s non è leggibile", percorso)
        return {}


def settimane(cartella: Path) -> list[str]:
    """I nomi delle settimane archiviate, dalla più recente."""
    return sorted((p.stem for p in cartella.glob("*-W*.json")), reverse=True) if cartella.exists() else []


def _scrivi_json(percorso: Path, dati: dict) -> None:
    percorso.parent.mkdir(parents=True, exist_ok=True)
    temporaneo = percorso.with_suffix(".tmp")
    temporaneo.write_text(json.dumps(dati, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    temporaneo.replace(percorso)


# -- la riga di stato -------------------------------------------------------------

MESI = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio",
        "agosto", "settembre", "ottobre", "novembre", "dicembre"]


def _giorno(testo: str) -> str:
    """'il 9 dicembre', 'l'8 dicembre', 'l'11 dicembre', 'il 1° dicembre'."""
    m = da_iso(testo).astimezone(FUSO)
    if m.day in (8, 11):
        return f"l'{m.day} {MESI[m.month - 1]}"
    return f"il {'1°' if m.day == 1 else m.day} {MESI[m.month - 1]}"


def _dopo(voce: dict, data: str) -> str:
    giorni = (da_iso(data).astimezone(FUSO).date() - da_iso(voce["notizia"]["pubblicato"]).astimezone(FUSO).date()).days
    if giorni <= 0:
        return "lo stesso giorno"
    return "dopo 1 giorno" if giorni == 1 else f"dopo {giorni} giorni"


@dataclass
class RigaStato:
    testo: str
    link: list[tuple[str, str]] = field(default_factory=list)  # (testata, indirizzo)


def riga_stato(voce: dict) -> RigaStato:
    """Frasi fattuali, mai giudizi sul perché una notizia è poco raccontata."""
    dopo = [r for r in voce.get("riprese", []) if not r.get("prima")]
    prima = [r for r in voce.get("riprese", []) if r.get("prima")]
    if dopo:
        pezzi = [f"{r['testata']} {_dopo(voce, r['data'])}" for r in sorted(dopo, key=lambda r: r["data"])[:3]]
        altri = len(dopo) - 3
        testo = "Ripresa da " + ", ".join(pezzi) + (f" e da altre {altri} grandi testate" if altri > 0 else "")
        return RigaStato(testo, [(r["testata"], r["link"]) for r in sorted(dopo, key=lambda r: r["data"])[:3]])
    if voce.get("controllo_spento"):
        return RigaStato("Controllata solo sui nostri feed: nessuna grande testata (controllo esterno spento)")
    if voce.get("senza_controllo") and not voce.get("ultimo_controllo"):
        return RigaStato("Controllo esterno non riuscito: nei nostri feed nessuna grande testata")
    quando = _giorno(voce["ultimo_controllo"]) if voce.get("ultimo_controllo") else ""
    if prima:
        nomi = ", ".join(r["testata"] for r in prima[:2])
        return RigaStato(f"Controllato {quando}: ne aveva parlato prima solo {nomi}",
                         [(r["testata"], r["link"]) for r in prima[:2]])
    return RigaStato(f"Controllato {quando}: nessuna grande testata nei nostri controlli")


# -- selezione.yaml (il controllo manuale) ---------------------------------------------

@dataclass
class Selezione:
    nascoste: set[str] = field(default_factory=set)
    note: dict[str, str] = field(default_factory=dict)  # chiave del link -> nota
    firma: str = ""

    def nascosta(self, voce: dict) -> bool:
        return any(chiave_link(n["link"]) in self.nascoste for n in [voce["notizia"]] + voce.get("altre", []))

    def nota(self, voce: dict) -> str:
        for n in [voce["notizia"]] + voce.get("altre", []):
            if chiave_link(n["link"]) in self.note:
                return self.note[chiave_link(n["link"])]
        return ""


def leggi_selezione(percorso: Path) -> Selezione:
    """contenuti/selezione.yaml: notizie da nascondere e note "perché conta".
    Il file può essere vuoto o mancare: la pagina funziona lo stesso."""
    import yaml

    selezione = Selezione()
    if not percorso.exists():
        return selezione
    try:
        dati = yaml.safe_load(percorso.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        log.error("contenuti/selezione.yaml contiene un errore e viene ignorato: %s", e)
        return selezione
    if not isinstance(dati, dict):
        return selezione
    selezione.firma = str(dati.get("firma") or "").strip()
    for link in dati.get("nascondi") or []:
        if isinstance(link, str) and link.strip():
            selezione.nascoste.add(chiave_link(link.strip()))
    for voce in dati.get("note") or []:
        if isinstance(voce, dict) and voce.get("link") and voce.get("nota"):
            selezione.note[chiave_link(str(voce["link"]).strip())] = str(voce["nota"]).strip()
    return selezione
