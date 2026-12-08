"""La redazione: dalle didascalie di Instagram alle notizie approvate a mano.

Riguarda solo le fonti con `redazione: true` in sources.yaml.

1. `raccogli` gira nel repository PRIVATO giornalize-redazione: legge con l'API
   ufficiale le didascalie recenti e le scrive in un file, sovrascritto ogni
   volta. Nel repository pubblico le didascalie non arrivano mai.
2. Claude, una volta al giorno, legge il file e scrive le sue proposte
   (istruzioni: redazione/ISTRUZIONI.md).
3. `prepara` controlla le proposte e crea per ognuna un link al modulo
   "Aggiungi un post" già compilato: per approvare basta aprirlo e confermare.
4. Un post approvato entra in "Fuori dai radar" solo dopo 48 ore e solo se il
   termometro conferma che i grandi ne parlano poco (vedi radar.py).
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests

from . import instagram
from .archivio import leggi as leggi_archivio
from .config import Configurazione
from .raccolta import iso
from .testo import chiave_link, parole, pulisci_link

log = logging.getLogger("giornalize.redazione")

MODULO = "https://github.com/gabridroid/Giornalize/issues/new"
FUSO = ZoneInfo("Europe/Rome")
MAX_TITOLO, MAX_SINTESI, MIN_PROVA = 140, 200, 20
CAMPI = ("link", "titolo", "sintesi", "prova")


# -- 1. raccolta (repository privato) --------------------------------------------


def _scadenza(versione: str) -> str:
    """Quando Meta chiederà di rinnovare l'accesso ai dati ("" se non si sa)."""
    token = os.environ.get("INSTAGRAM_TOKEN", "")
    try:
        dati = requests.get(f"https://graph.facebook.com/{versione}/debug_token",
                            params={"input_token": token, "access_token": token}, timeout=20).json()["data"]
        date = [int(dati.get(k) or 0) for k in ("expires_at", "data_access_expires_at")]
        return iso(datetime.fromtimestamp(min(d for d in date if d), timezone.utc))
    except Exception:  # è solo un avviso: non deve mai fermare la raccolta
        return ""


def raccogli(config: Configurazione, uscita: Path, ora: datetime) -> int:
    """Scrive in `uscita` i post recenti. Restituisce 1 se nessuna pagina ha risposto."""
    if not instagram.api_configurata():
        log.error("Mancano i segreti INSTAGRAM_TOKEN e INSTAGRAM_ACCOUNT_ID")
        return 1
    versione = config.impostazioni.get("instagram", {}).get("versione_api", "v24.0")
    limite = ora - timedelta(days=int((config.impostazioni.get("redazione") or {}).get("giorni_da_leggere", 4)))
    post, errori = [], {}
    fonti = [f for f in config.fonti if f.redazione and f.attiva]
    for f in fonti:
        try:
            trovati = instagram.leggi_didascalie(f, config)
        except (instagram.CodiceScaduto, instagram.ErroreInstagram) as e:
            errori[f.id] = str(e)
            continue
        except Exception as e:  # solo il tipo: il messaggio può contenere il codice di accesso
            errori[f.id] = f"errore di rete ({type(e).__name__})"
            continue
        for p in trovati:
            try:
                quando = datetime.strptime(p["timestamp"], "%Y-%m-%dT%H:%M:%S%z")
            except (KeyError, ValueError):
                continue
            didascalia = p.get("caption") or ""
            if quando < limite or not didascalia.strip() or not p.get("permalink"):
                continue
            scarto = instagram.motivo_scarto(didascalia, f, config)
            post.append({"fonte": f.id, "nome": f.nome, "area": f.area, "orientamento": f.orientamento,
                         "link": pulisci_link(p["permalink"]), "pubblicato": iso(quando),
                         "tipo": p.get("media_type", ""), "scarto": scarto,
                         "didascalia": "" if scarto else didascalia})
    post.sort(key=lambda p: p["pubblicato"])
    uscita.parent.mkdir(parents=True, exist_ok=True)
    uscita.write_text(json.dumps({"raccolto": iso(ora), "codice_da_rinnovare_entro": _scadenza(versione),
                                  "errori": errori, "post": post}, ensure_ascii=False, indent=1), encoding="utf-8")
    log.info("Redazione: %d post da %d pagine, %d pagine in errore", len(post), len(fonti) - len(errori), len(errori))
    return 1 if fonti and len(errori) == len(fonti) else 0


# -- 3. controllo delle proposte -----------------------------------------------------


def _semplice(testo: str) -> str:
    return re.sub(r"\s+", " ", (testo or "").replace("’", "'").replace("‘", "'")
                  .translate(str.maketrans("“”«»", '""""'))).strip().lower()


def _numeri(testo: str) -> set[str]:
    return {re.sub(r"[.,]", "", n) for n in re.findall(r"\d+(?:[.,]\d+)*", testo or "")}


def controlla(proposta: dict, post: dict | None) -> list[str]:
    """Gli errori di una proposta (elenco vuoto = va bene). Serve a fermare
    le invenzioni: prova e numeri devono stare davvero nella didascalia."""
    mancanti = [c for c in CAMPI if not str(proposta.get(c) or "").strip()]
    if mancanti:
        return ["campi mancanti: " + ", ".join(mancanti)]
    if post is None:
        return ["il link non è tra i post da leggere"]
    if post["scarto"]:
        return [f"post da scartare ({post['scarto']})"]
    errori = []
    titolo, sintesi, prova = (str(proposta[c]).strip() for c in CAMPI[1:])
    if len(titolo) > MAX_TITOLO:
        errori.append(f"titolo troppo lungo ({len(titolo)}, massimo {MAX_TITOLO})")
    if len(sintesi) > MAX_SINTESI:
        errori.append(f"sintesi troppo lunga ({len(sintesi)}, massimo {MAX_SINTESI})")
    if not sintesi.startswith(f"Secondo {post['nome']}"):
        errori.append(f"la sintesi deve iniziare con «Secondo {post['nome']}»")
    if len(prova) < MIN_PROVA or _semplice(prova) not in _semplice(post["didascalia"]):
        errori.append("la prova non è una frase copiata dalla didascalia")
    inventati = _numeri(f"{titolo} {sintesi}") - _numeri(post["didascalia"])
    if inventati:
        errori.append("numeri assenti dalla didascalia: " + ", ".join(sorted(inventati)))
    if re.search(r"\bcensur", f"{titolo} {sintesi}", re.I):
        errori.append("la parola «censura» non si usa")
    return errori


def link_approvazione(proposta: dict, post: dict) -> str:
    quando = datetime.fromisoformat(post["pubblicato"].replace("Z", "+00:00")).astimezone(FUSO)
    return MODULO + "?" + urlencode({
        "template": "aggiungi-post.yml", "title": f"[Post] {proposta['titolo'].strip()}",
        "link": post["link"], "fonte": post["fonte"], "titolo": proposta["titolo"].strip(),
        "riassunto": proposta["sintesi"].strip(), "data": f"{quando:%Y-%m-%d %H:%M}", "origine": "Claude"})


def simili(titolo: str, didascalia: str, archivio: list[dict], config: Configurazione, quanti: int = 8) -> list[dict]:
    """Gli articoli dei grandi giornali con più parole in comune: un primo
    filtro, poi è Claude a decidere se parlano della stessa notizia."""
    from .radar import Regole
    regole = Regole(config)
    cercate = {r for r, _ in parole(f"{titolo} {didascalia}")}
    nel_titolo = {r for r, _ in parole(titolo)}
    punteggi = []
    for n in archivio:
        if n["fonte"] not in config.fonti_per_id or not regole.grande(n):
            continue
        sue = {r for r, _ in parole(f"{n['titolo']} {n.get('estratto', '')}")}
        punti = 2 * len(nel_titolo & sue) + len(cercate & sue)
        if punti >= 4:
            punteggi.append((punti, n["pubblicato"], n))
    punteggi.sort(key=lambda x: x[:2], reverse=True)
    return [{"testata": config.fonti_per_id[n["fonte"]].nome, "titolo": n["titolo"], "link": n["link"]}
            for _, _, n in punteggi[:quanti]]


def prepara(config: Configurazione, post: Path, proposte: Path, archivio: Path) -> list[dict]:
    per_link = {chiave_link(p["link"]): p for p in json.loads(post.read_text(encoding="utf-8"))["post"]}
    notizie = leggi_archivio(archivio)
    risultato = []
    for proposta in json.loads(proposte.read_text(encoding="utf-8")):
        p = per_link.get(chiave_link(str(proposta.get("link") or "")))
        errori = controlla(proposta, p)
        voce = {"link": proposta.get("link"), "titolo": proposta.get("titolo"), "errori": errori}
        if not errori:
            voce["approva"] = link_approvazione(proposta, p)
            voce["articoli_simili"] = simili(proposta["titolo"], p["didascalia"], notizie, config)
        risultato.append(voce)
    return risultato
