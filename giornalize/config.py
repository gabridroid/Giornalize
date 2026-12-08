"""Lettura e controllo di config.yaml e sources.yaml.

Gli errori sono scritti in italiano e indicano la fonte sbagliata, perché
questi due file vengono modificati a mano.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

RADICE = Path(__file__).resolve().parent.parent
log = logging.getLogger("giornalize.config")


class ErroreConfigurazione(Exception):
    pass


@dataclass
class Fonte:
    id: str
    nome: str
    categoria: str
    tipo: str = ""
    orientamento: str = ""
    area: str = "non collocabile"
    sito: str = ""
    instagram: str = ""
    instagram_da_verificare: bool = False
    feed: list[str] = field(default_factory=list)
    sitemap: list[str] = field(default_factory=list)
    escludi: list[str] = field(default_factory=list)
    mostra_estratto: bool = True
    instagram_api: bool = False
    redazione: bool = False  # post Instagram solo dopo approvazione (redazione.py)
    attiva: bool = True
    # Fuori dai radar
    editore: str = ""                      # quotidiani locali: chi li pubblica
    sezioni: list[str] = field(default_factory=list)            # quotidiani locali: sezioni da usare
    escludi_didascalie: list[str] = field(default_factory=list)  # Instagram: rubriche fisse da escludere

    def esclusa(self, link: str) -> bool:
        """True se il link contiene uno dei pezzi elencati in "escludi"."""
        return any(pezzo in link for pezzo in self.escludi)

    @property
    def badge(self) -> str:
        return self.area

    @property
    def instagram_url(self) -> str:
        nome = self.instagram.strip().lstrip("@")
        return f"https://www.instagram.com/{nome}/" if nome else ""


@dataclass
class Categoria:
    nome: str
    singolare: str
    plurale: str
    colore: str = "#777777"


@dataclass
class Area:
    nome: str
    colore: str = "#999999"


@dataclass
class Configurazione:
    impostazioni: dict
    fonti: list[Fonte]
    categorie: list[Categoria]
    aree: list[Area] = field(default_factory=list)

    def __post_init__(self):
        self.fonti_per_id = {f.id: f for f in self.fonti}
        self.categorie_per_nome = {c.nome: c for c in self.categorie}
        filtri = self.impostazioni.get("filtri", {})
        self._indirizzi_esclusi = list(filtri.get("escludi_indirizzi") or [])
        self._titoli_esclusi = [re.compile(t, re.I) for t in filtri.get("escludi_titoli") or []]
        self._sezioni_escluse = {str(t).strip().lower() for t in filtri.get("escludi_sezioni_feed") or []}
        fdr = self.impostazioni.get("fuori_dai_radar", {})
        self._fdr_indirizzi = list(fdr.get("escludi_indirizzi") or [])
        self._fdr_titoli = [re.compile(t, re.I) for t in fdr.get("escludi_titoli") or []]

    def __getitem__(self, chiave):
        return self.impostazioni[chiave]

    def scartata(self, fonte: Fonte, link: str, titolo: str, sezioni=()) -> bool:
        """True per le notizie da non mostrare: sezioni escluse della fonte o
        di tutte le fonti (sport, spettacolo, video...), titoli esclusi e
        sezioni del feed escluse."""
        return (
            fonte.esclusa(link)
            or any(pezzo in link for pezzo in self._indirizzi_esclusi)
            or any(t.search(titolo) for t in self._titoli_esclusi)
            or any(str(x).strip().lower() in self._sezioni_escluse for x in sezioni)
        )

    def fuori_dai_radar_ammessa(self, notizia: dict) -> bool:
        """Le notizie che possono contare per "Fuori dai radar": niente
        opinioni, riepiloghi, dirette o notizie senza una data leggibile."""
        if notizia.get("canale") != "manuale" and notizia["pubblicato"] == notizia["raccolto"]:
            return False
        return not (
            any(pezzo in notizia["link"] for pezzo in self._fdr_indirizzi)
            or any(t.search(notizia["titolo"]) for t in self._fdr_titoli)
        )


def _leggi_yaml(percorso: Path) -> dict:
    try:
        with open(percorso, encoding="utf-8") as f:
            dati = yaml.safe_load(f) or {}
    except FileNotFoundError:
        raise ErroreConfigurazione(f"Non trovo il file {percorso}")
    except yaml.YAMLError as e:
        raise ErroreConfigurazione(
            f"Il file {percorso.name} contiene un errore di scrittura "
            f"(spesso un rientro o i due punti mancanti):\n{e}"
        )
    if not isinstance(dati, dict):
        raise ErroreConfigurazione(f"Il file {percorso.name} non ha la struttura attesa")
    return dati


def carica(
    percorso_config: Path | None = None, percorso_fonti: Path | None = None
) -> Configurazione:
    impostazioni = _leggi_yaml(percorso_config or RADICE / "config.yaml")
    dati_fonti = _leggi_yaml(percorso_fonti or RADICE / "sources.yaml")

    categorie = [Categoria(**c) for c in impostazioni.get("categorie", [])]
    nomi_categorie = {c.nome for c in categorie}
    aree = [Area(**a) for a in impostazioni.get("aree", [])]
    nomi_aree = [a.nome for a in aree]

    fonti: list[Fonte] = []
    visti: set[str] = set()
    campi_validi = set(Fonte.__dataclass_fields__)
    for i, voce in enumerate(dati_fonti.get("fonti") or [], start=1):
        if not isinstance(voce, dict):
            raise ErroreConfigurazione(f"sources.yaml: la fonte n. {i} non è scritta bene")
        nome = voce.get("nome") or voce.get("id") or f"n. {i}"
        sconosciuti = set(voce) - campi_validi
        if sconosciuti:
            raise ErroreConfigurazione(
                f"sources.yaml, fonte «{nome}»: campi sconosciuti {sorted(sconosciuti)}. "
                f"Campi ammessi: {sorted(campi_validi)}"
            )
        for obbligatorio in ("id", "nome", "categoria"):
            if not voce.get(obbligatorio):
                raise ErroreConfigurazione(
                    f"sources.yaml, fonte «{nome}»: manca il campo «{obbligatorio}»"
                )
        if not re.fullmatch(r"[a-z0-9_-]+", str(voce["id"])):
            raise ErroreConfigurazione(
                f"sources.yaml, fonte «{nome}»: l'id «{voce['id']}» deve contenere solo "
                "lettere minuscole, numeri, trattini (niente spazi o accenti)"
            )
        if voce["id"] in visti:
            raise ErroreConfigurazione(f"sources.yaml: l'id «{voce['id']}» è usato due volte")
        if voce["categoria"] not in nomi_categorie:
            raise ErroreConfigurazione(
                f"sources.yaml, fonte «{nome}»: la categoria «{voce['categoria']}» non esiste. "
                f"Categorie possibili: {sorted(nomi_categorie)}"
            )
        voce = dict(voce)
        for elenco in ("feed", "sitemap", "escludi", "sezioni", "escludi_didascalie"):
            valore = voce.get(elenco) or []
            if isinstance(valore, str):
                valore = [valore]
            voce[elenco] = [str(u).strip() for u in valore if u]
        for testo in ("sito", "instagram", "tipo", "orientamento", "editore"):
            voce[testo] = str(voce.get(testo) or "").strip()
        voce["area"] = str(voce.get("area") or "non collocabile").strip().lower()
        if nomi_aree and voce["area"] not in nomi_aree:
            raise ErroreConfigurazione(
                f"sources.yaml, fonte «{nome}»: l'area «{voce['area']}» non esiste. "
                f"Aree possibili: {', '.join(nomi_aree)}"
            )
        visti.add(voce["id"])
        fonti.append(Fonte(**voce))

    fdr = impostazioni.get("fuori_dai_radar", {}) or {}
    elenchi_categorie = [
        ("fuori_dai_radar.categorie_grandi", fdr.get("categorie_grandi")),
        ("fuori_dai_radar.categorie_radar", fdr.get("categorie_radar")),
        ("fuori_dai_radar.categorie_locali", fdr.get("categorie_locali")),
        ("fuori_dai_radar.da_soli.categorie", (fdr.get("da_soli") or {}).get("categorie")),
        ("oggi.titolo_preferito_da", impostazioni.get("oggi", {}).get("titolo_preferito_da")),
    ]
    for dove, elenco in elenchi_categorie:
        for nome_cat in elenco or []:
            if nome_cat not in nomi_categorie:
                raise ErroreConfigurazione(f"config.yaml, {dove}: la categoria «{nome_cat}» non esiste")
    espressioni = [("filtri.escludi_titoli", impostazioni.get("filtri", {}).get("escludi_titoli")),
                   ("fuori_dai_radar.escludi_titoli", fdr.get("escludi_titoli")),
                   ("fuori_dai_radar.falsi.titoli", (fdr.get("falsi") or {}).get("titoli")),
                   ("sponsor.titoli", (impostazioni.get("sponsor") or {}).get("titoli")),
                   ("sponsor.didascalie", (impostazioni.get("sponsor") or {}).get("didascalie"))]
    espressioni += [(f"fuori_dai_radar.generi_esclusi ({g.get('nome', '?')})", g.get("titoli"))
                    for g in fdr.get("generi_esclusi") or []]
    espressioni += [(f"sources.yaml, fonte «{f.id}», escludi_didascalie", f.escludi_didascalie) for f in fonti]
    for dove, elenco in espressioni:
        for t in elenco or []:
            try:
                re.compile(t)
            except re.error as e:
                raise ErroreConfigurazione(f"{dove}: «{t}» non è scritto bene ({e})")
    ids = {f.id for f in fonti}
    for dove, elenco in (("fuori_dai_radar.fonti_grandi", fdr.get("fonti_grandi")),
                         ("fuori_dai_radar.falsi.fonti", (fdr.get("falsi") or {}).get("fonti"))):
        sconosciute = [i for i in elenco or [] if i not in ids]
        if sconosciute:
            log.warning("config.yaml, %s: fonti che non esistono in sources.yaml: %s", dove, ", ".join(sconosciute))

    return Configurazione(impostazioni=impostazioni, fonti=fonti, categorie=categorie, aree=aree)
