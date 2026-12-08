"""Raccolta da Instagram: un modulo separato, che si può sostituire senza
toccare il resto del programma.

Due modi, indipendenti tra loro:

1. **Post aggiunti a mano** nel file contenuti/post_instagram.yaml (anche
   tramite il modulo "Aggiungi un post" su GitHub). Funziona sempre.
2. **API ufficiale di Instagram** (funzione "Business Discovery"): legge gli
   ultimi post pubblici degli account professionali. Si attiva solo se su
   GitHub sono impostati i segreti INSTAGRAM_TOKEN e INSTAGRAM_ACCOUNT_ID,
   e solo per le fonti con `instagram_api: true` in sources.yaml.

Niente scraping: si usano solo il link al post e il testo della didascalia
(accorciato), mai le immagini.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml

from .config import RADICE, Configurazione, Fonte
from .testo import maiuscole_in_minuscole, pulisci_link, taglia

log = logging.getLogger("giornalize.instagram")

FILE_MANUALI = RADICE / "contenuti" / "post_instagram.yaml"
FUSO = ZoneInfo("Europe/Rome")

INTESTAZIONE_MANUALI = """\
# ============================================================================
#  POST AGGIUNTI A MANO
# ============================================================================
#  Qui si aggiungono i post (di Instagram o di qualsiasi altro sito) che il
#  programma non riesce a raccogliere da solo.
#
#  Il modo più comodo, anche dal telefono, è il modulo su GitHub:
#  scheda "Issues" -> "New issue" -> "Aggiungi un post". Il post viene
#  scritto qui in automatico.
#
#  Si può anche scrivere a mano, copiando questo esempio:
#
#  - fonte: factanza                  # id, nome o @account della fonte
#    link: https://www.instagram.com/p/CODICE/
#    titolo: Il titolo che vuoi mostrare
#    riassunto: Due righe scritte da te (al massimo 200 caratteri).
#    data: 2026-10-18 09:30           # giorno e ora (ora italiana)
#
#  Il post compare sul sito per le ore indicate in config.yaml (oggi:
#  finestra_ore), a partire dalla sua data.
# ============================================================================

"""


class ErrorePost(Exception):
    """Un post scritto male: il messaggio spiega cosa correggere."""


class ErroreInstagram(ValueError):
    """Instagram ha risposto con un errore (messaggio senza codici di accesso)."""


class CodiceScaduto(ValueError):
    """Il codice di accesso dell'API di Instagram va rinnovato."""


# --- Post aggiunti a mano ------------------------------------------------------


def trova_fonte(config: Configurazione, testo: str) -> Fonte:
    """Trova una fonte a partire dal suo id, dal nome o dall'account Instagram."""
    cercato = str(testo or "").strip().lower().lstrip("@")
    for f in config.fonti:
        if cercato in (f.id.lower(), f.nome.lower(), f.instagram.lower().lstrip("@")):
            return f
    raise ErrorePost(
        f"non trovo la fonte «{testo}». Scrivi l'id, il nome o l'account Instagram di una fonte "
        "presente in sources.yaml (se è nuova, aggiungila prima lì)"
    )


def leggi_data(testo) -> datetime:
    """'2026-10-18 09:30' o '2026-10-18' (ora italiana) -> data in UTC."""
    if isinstance(testo, datetime):
        momento = testo
    else:
        testo = str(testo or "").strip().replace("T", " ")
        for formato in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
            try:
                momento = datetime.strptime(testo, formato)
                break
            except ValueError:
                continue
        else:
            raise ErrorePost(f"la data «{testo}» non è scritta bene: usa per esempio 2026-10-18 09:30")
    if momento.tzinfo is None:
        momento = momento.replace(tzinfo=FUSO)
    return momento.astimezone(timezone.utc)


def sintesi_ai(voce: dict) -> bool:
    """True se la sintesi è stata scritta dall'AI (e approvata a mano)."""
    return str(voce.get("origine") or "").strip().lower() in ("claude", "ai", "ia")


def post_in_notizia(voce: dict, config: Configurazione) -> dict:
    """Controlla un post scritto a mano e lo trasforma in una notizia."""
    from .raccolta import id_notizia, iso  # import qui per evitare cicli

    if not isinstance(voce, dict):
        raise ErrorePost("ogni post deve iniziare con «- fonte:»")
    fonte = trova_fonte(config, voce.get("fonte"))
    link = pulisci_link(str(voce.get("link") or ""))
    if not link.startswith(("http://", "https://")):
        raise ErrorePost("manca il link al post, o non inizia con https://")
    titolo = str(voce.get("titolo") or "").strip()
    if not titolo:
        raise ErrorePost("manca il titolo")
    if not voce.get("data"):
        raise ErrorePost("manca la data del post")
    pubblicato = leggi_data(voce["data"])
    massimo = config["estratto"]["max_caratteri"]
    return {
        "id": id_notizia(link),
        "fonte": fonte.id,
        "titolo": taglia(titolo, 160),
        "estratto": taglia(str(voce.get("riassunto") or "").strip(), massimo),
        "link": link,
        "pubblicato": iso(pubblicato),
        "raccolto": iso(pubblicato),
        "canale": "manuale",
        **({"ai": True, "approvato": iso(leggi_data(voce["approvato"]) if voce.get("approvato") else pubblicato)}
           if sintesi_ai(voce) else {}),
    }


def leggi_voci_manuali(percorso: Path | None = None) -> list:
    percorso = percorso or FILE_MANUALI
    if not percorso.exists():
        return []
    try:
        dati = yaml.safe_load(percorso.read_text(encoding="utf-8")) or []
    except yaml.YAMLError as e:
        log.error("%s contiene un errore di scrittura, i post a mano sono ignorati: %s", percorso.name, e)
        return []
    if isinstance(dati, dict):  # tollera "post:" come chiave principale
        dati = dati.get("post") or []
    return dati if isinstance(dati, list) else []


def leggi_post_manuali(config: Configurazione, percorso: Path | None = None) -> list[dict]:
    """Legge i post aggiunti a mano. I post scritti male vengono saltati e
    segnalati nel registro, senza fermare l'aggiornamento."""
    percorso = percorso or FILE_MANUALI
    notizie = []
    for i, voce in enumerate(leggi_voci_manuali(percorso), start=1):
        try:
            notizie.append(post_in_notizia(voce, config))
        except ErrorePost as e:
            log.warning("%s, post n. %d: %s", percorso.name, i, e)
    return notizie


def scrivi_voci_manuali(voci: list, percorso: Path | None = None) -> None:
    percorso = percorso or FILE_MANUALI
    corpo = yaml.safe_dump(voci, allow_unicode=True, sort_keys=False, width=1000) if voci else "[]\n"
    percorso.parent.mkdir(parents=True, exist_ok=True)
    percorso.write_text(INTESTAZIONE_MANUALI + corpo, encoding="utf-8")


# --- Modulo "Aggiungi un post" (issue di GitHub) -------------------------------

# Etichette dei campi nel modulo .github/ISSUE_TEMPLATE/aggiungi-post.yml
CAMPI_MODULO = {
    "Link al post": "link",
    "Fonte": "fonte",
    "Titolo": "titolo",
    "Riassunto": "riassunto",
    "Data e ora del post": "data",
    "Sintesi scritta da": "origine",
}


def leggi_modulo(testo: str) -> dict:
    """Legge il testo di una issue creata con il modulo di GitHub, fatto di
    blocchi '### Etichetta' seguiti dal valore."""
    voce: dict[str, str] = {}
    for blocco in re.split(r"^###\s+", testo or "", flags=re.M)[1:]:
        etichetta, _, valore = blocco.partition("\n")
        chiave = CAMPI_MODULO.get(etichetta.strip())
        valore = valore.strip()
        if chiave and valore and valore != "_No response_":
            voce[chiave] = valore
    return voce


def aggiungi_da_modulo(testo: str, config: Configurazione, ora: datetime, percorso: Path | None = None) -> dict:
    """Controlla il modulo e aggiunge il post al file. Restituisce la notizia.
    Solleva ErrorePost con un messaggio in italiano se qualcosa non va."""
    percorso = percorso or FILE_MANUALI
    voce = leggi_modulo(testo)
    if not voce.get("data"):
        voce["data"] = ora.astimezone(FUSO).strftime("%Y-%m-%d %H:%M")
    if voce.get("fonte"):
        voce["fonte"] = trova_fonte(config, voce["fonte"]).id
    if sintesi_ai(voce):
        voce["approvato"] = ora.astimezone(FUSO).strftime("%Y-%m-%d %H:%M")
    notizia = post_in_notizia(voce, config)
    voci = leggi_voci_manuali(percorso)
    from .testo import chiave_link
    if any(chiave_link(str(v.get("link", ""))) == chiave_link(notizia["link"]) for v in voci if isinstance(v, dict)):
        raise ErrorePost("questo link è già stato aggiunto")
    voci.append({k: voce[k] for k in ("fonte", "link", "titolo", "riassunto", "data", "origine", "approvato") if voce.get(k)})
    scrivi_voci_manuali(voci, percorso)
    return notizia


# --- API ufficiale (Business Discovery) ------------------------------------------


def api_configurata() -> bool:
    return bool(os.environ.get("INSTAGRAM_TOKEN") and os.environ.get("INSTAGRAM_ACCOUNT_ID"))


_HASHTAG = re.compile(r"(^|\s)[#@][\w.]+")
# Emoji e simboli decorativi (frecce, pallini, punti esclamativi colorati...).
_EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF☀-➿⬀-⯿←-⇿⌀-⏿"
    "■-◿️‍⃣]+"
)
# Frasi-invito da saltare: quelle che iniziano con un invito ("Leggi...",
# "Segui...", "Swipe...") e quelle che contengono formule come "link in bio".
_INVITO_INIZIO = re.compile(
    r"^(leggi|segui(teci|ci)?|follow|iscriviti|scopri|swipe|scorri|clicca|salva|condividi|commenta|"
    r"tagga|trovi (il|l['’])|vai (al|sul) (link|sito))\b",
    re.IGNORECASE,
)
_INVITO_OVUNQUE = re.compile(
    r"\b(link in bio|nel link in bio|scopri di più|leggi (di più|l['’]articolo)|swipe|"
    r"salva (il|questo) post|condividi (il|questo) post)\b",
    re.IGNORECASE,
)
# Abbreviazioni con il punto che non chiudono la frase (D.Lgs., art., n., ecc.).
_ABBREVIAZIONI = re.compile(
    r"(?<![\w.])(D\.\s?Lgs|D\.\s?L|D\.\s?P\.\s?R|d\.\s?lgs|d\.\s?l|art|artt|nn?|ecc|dott|dott\.ssa|on|sen|"
    r"sig|sig\.ra|prof|avv|ing|arch|p\.\s?es|es|cfr|pag|tel|vol|nr|ca|S\.p\.A|S\.r\.l|S\.r\.l\.s|"
    r"s\.p\.a|s\.r\.l|N\.d\.R|n\.d\.r|U\.S\.A|U\.S|vs)\.",
    re.IGNORECASE,
)
_PUNTO_PROTETTO = "․"  # "punto" che non chiude la frase, rimesso a posto alla fine
_FRASI = re.compile(r"(?<=[.!?…])\s+")
# Prima frase troppo corta? Sotto questa lunghezza si unisce alla seguente.
LUNGHEZZA_MINIMA_TITOLO = 50
LUNGHEZZA_MASSIMA_TITOLO = 160


def _invito(frase: str) -> bool:
    return bool(_INVITO_INIZIO.match(frase) or _INVITO_OVUNQUE.search(frase))


def dividi_frasi(testo: str) -> list[str]:
    """Divide un testo social in frasi: a capo e punteggiatura finale, senza
    spezzare le abbreviazioni (D.Lgs., art., n., S.p.A....). Toglie emoji,
    hashtag, menzioni e frasi-invito."""
    frasi = []
    # Le emoji fanno spesso da separatore tra due frasi: si trattano come un a capo.
    for riga in _EMOJI.sub("\n", testo or "").splitlines():
        riga = _HASHTAG.sub(" ", riga)
        riga = re.sub(r"\s+", " ", riga).strip(" -–—:·|")
        if not riga:
            continue
        riga = _ABBREVIAZIONI.sub(lambda m: m.group(0).replace(".", _PUNTO_PROTETTO), riga)
        for frase in _FRASI.split(riga):
            frase = frase.replace(_PUNTO_PROTETTO, ".").strip(" -–—:·|")
            if re.search(r"[^\W\d_]{2}", frase) and not _invito(frase):
                frasi.append(frase)
    return frasi


def _unisci(frasi: list[str]) -> str:
    """Unisce frasi che venivano da righe diverse, aggiungendo il punto se manca."""
    pezzi = []
    for f in frasi:
        if pezzi and not re.search(r"[.!?…:;]$", pezzi[-1]):
            pezzi[-1] += "."
        pezzi.append(f)
    return " ".join(pezzi)


def pulisci_social(testo: str) -> str:
    """Toglie emoji, hashtag, menzioni e frasi di invito da un testo social."""
    return " ".join(dividi_frasi(testo)).strip(" -–—:·|")


def titolo_da_didascalia(didascalia: str) -> tuple[str, str]:
    """Divide la didascalia in (titolo, resto). Il titolo è la prima frase
    di almeno 50 caratteri circa: se la prima è più corta si unisce alla
    seconda. Niente emoji, hashtag, menzioni e frasi-invito; le
    abbreviazioni (D.Lgs., art., ...) non spezzano la frase."""
    frasi = dividi_frasi(didascalia)
    if not frasi:
        return "", ""
    quante = 2 if len(frasi[0]) < LUNGHEZZA_MINIMA_TITOLO and len(frasi) > 1 else 1
    intero = _unisci([maiuscole_in_minuscole(f) for f in frasi[:quante]])
    titolo = taglia(intero, LUNGHEZZA_MASSIMA_TITOLO)
    avanzo = intero[len(titolo.rstrip("…")):].strip() if titolo.endswith("…") else ""
    resto = " ".join(([avanzo] if avanzo else []) + frasi[quante:])
    return titolo, resto


def titolo_social(testo: str, massimo: int = LUNGHEZZA_MASSIMA_TITOLO) -> str:
    """Titolo leggibile da una didascalia (vedi titolo_da_didascalia)."""
    return taglia(titolo_da_didascalia(testo)[0], massimo)


def ricostruisci(notizia: dict) -> tuple[str, str]:
    """Per i post già salvati: rimette insieme titolo ed estratto (l'inizio
    della didascalia) e ricalcola titolo e resto con le regole attuali."""
    titolo = notizia.get("titolo", "")
    estratto = notizia.get("estratto", "")
    if titolo.endswith("…"):  # titolo accorciato: l'estratto riprende dalla parola dopo
        testo = titolo[:-1].rstrip() + " " + estratto
    else:
        testo = titolo + ("\n" + estratto if estratto else "")
    tronco = testo.endswith("…")  # la didascalia continuava oltre l'estratto salvato
    nuovo_titolo, resto = titolo_da_didascalia(testo.rstrip("…"))
    if tronco:
        if resto:
            resto = resto.rstrip(" ,;:") + "…"
        elif nuovo_titolo and not nuovo_titolo.endswith("…"):
            nuovo_titolo = nuovo_titolo.rstrip(" ,;:") + "…"
    return nuovo_titolo, resto


def scarto_didascalia(testo: str, formule: list) -> str:
    """La prima formula (espressione regolare) che compare nel testo, o "" se
    nessuna. Serve per le didascalie sponsorizzate e le rubriche fisse."""
    for formula in formule or []:
        try:
            if re.search(formula, testo or "", re.IGNORECASE):
                return formula
        except re.error:
            if formula.lower() in (testo or "").lower():
                return formula
    return ""


def leggi_didascalie(fonte: Fonte, config: Configurazione, immagini: bool = False) -> list[dict]:
    """Ultimi post pubblici di un account professionale tramite Business
    Discovery, come li dà Instagram. Solleva un'eccezione con un messaggio
    chiaro in caso di errore."""
    impostazioni = config.impostazioni.get("instagram", {})
    versione = impostazioni.get("versione_api", "v24.0")
    quanti = int(impostazioni.get("post_per_account", 10))
    account = fonte.instagram.strip().lstrip("@")
    campi = (
        f"business_discovery.username({account})"
        f"{{username,media.limit({quanti}){{caption,permalink,timestamp,media_type"
        + (",media_url,children{media_type,media_url}" if immagini else "") + "}}"
    )
    risposta = requests.get(
        f"https://graph.facebook.com/{versione}/{os.environ['INSTAGRAM_ACCOUNT_ID']}",
        params={"fields": campi, "access_token": os.environ["INSTAGRAM_TOKEN"]},
        timeout=config["raccolta"]["timeout_secondi"],
    )
    dati = risposta.json() if risposta.content else {}
    if "error" in dati:
        errore = dati["error"]
        # Codice 190 = codice di accesso scaduto o non più valido (anche dopo i
        # 90 giorni di "accesso ai dati" di Meta).
        if errore.get("code") == 190 or errore.get("type") == "OAuthException" and "token" in errore.get("message", "").lower():
            raise CodiceScaduto(
                "il codice di accesso di Instagram è scaduto o non è più valido: "
                "va rinnovato (README, capitolo 5.3)"
            )
        raise ErroreInstagram(f"Instagram API: {errore.get('message', 'errore sconosciuto')}")
    risposta.raise_for_status()
    return dati.get("business_discovery", {}).get("media", {}).get("data", [])


def leggi_api(fonte: Fonte, config: Configurazione, ora: datetime) -> list[dict]:
    """Gli ultimi post di una pagina Instagram, trasformati in notizie."""
    from .raccolta import id_notizia, iso

    notizie = []
    massimo = config["estratto"]["max_caratteri"]
    for post in leggi_didascalie(fonte, config):
        didascalia = post.get("caption", "")
        titolo, resto = titolo_da_didascalia(didascalia)
        link = pulisci_link(post.get("permalink", ""))
        if not titolo or not link:
            continue
        scarto = motivo_scarto(didascalia, fonte, config)
        try:
            pubblicato = datetime.strptime(post["timestamp"], "%Y-%m-%dT%H:%M:%S%z").astimezone(timezone.utc)
        except (KeyError, ValueError):
            pubblicato = ora
        notizie.append({
            "id": id_notizia(link),
            "fonte": fonte.id,
            "titolo": titolo,
            "estratto": taglia(resto, massimo) if fonte.mostra_estratto else "",
            "link": link,
            "pubblicato": iso(min(pubblicato, ora)),
            "raccolto": iso(ora),
            "canale": "instagram",
            **({"scarto": scarto} if scarto else {}),
        })
    return notizie


def motivo_scarto(didascalia: str, fonte: Fonte, config: Configurazione) -> str:
    """"sponsor" per le didascalie sponsorizzate, "rubrica" per le rubriche
    fisse dell'account (riepiloghi, editoriali...), "" per i post normali.
    Le formule stanno in config.yaml (sponsor.didascalie, per tutti) e in
    sources.yaml (escludi_didascalie, per ogni account)."""
    sponsor = (config.impostazioni.get("sponsor") or {}).get("didascalie") or []
    if scarto_didascalia(didascalia, sponsor):
        return "sponsor"
    if scarto_didascalia(didascalia, fonte.escludi_didascalie):
        return "rubrica"
    return ""
