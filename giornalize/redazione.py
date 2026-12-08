"""La redazione: dalle didascalie di Instagram alle notizie approvate a mano.

Riguarda solo le fonti con `redazione: true` in sources.yaml.

1. `raccogli` gira nel repository PRIVATO giornalize-redazione: legge con l'API
   ufficiale le didascalie recenti e il testo scritto nelle immagini (con
   tesseract, un programma gratuito) e li scrive in un file, sovrascritto ogni
   volta. Nel repository pubblico didascalie e immagini non arrivano mai.
2. Claude, una volta al giorno, legge il file e scrive le sue proposte
   (istruzioni: redazione/ISTRUZIONI.md).
3. `prepara` controlla le proposte e crea per ognuna un link al modulo
   "Aggiungi un post" già compilato: per approvare basta aprirlo e confermare.
4. Un post approvato entra in "Fuori dai radar" solo dopo 48 ore e solo se il
   termometro conferma che i grandi ne parlano poco (vedi radar.py).
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit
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

MAX_IMMAGINI = 20


def indirizzi_immagini(post: dict) -> list[str]:
    """Gli indirizzi delle immagini di un post o di un carosello (non i video)."""
    figli = post.get("children", {}).get("data", [])
    pezzi = figli if figli else [post]
    return [p["media_url"] for p in pezzi if p.get("media_type") == "IMAGE" and p.get("media_url")][:MAX_IMMAGINI]


def _scarica_immagine(url: str) -> bytes:
    sito = urlsplit(url).hostname or ""
    if not url.startswith("https://") or not sito.endswith((".cdninstagram.com", ".fbcdn.net")):
        raise ValueError("indirizzo inatteso")
    risposta = requests.get(url, timeout=40)
    risposta.raise_for_status()
    return risposta.content


def leggi_immagini(codice: str, indirizzi: list[str], cartella: Path) -> list[dict]:
    """Salva le immagini (rimpicciolite) e legge il testo che contengono.
    Un'immagine che non si riesce a leggere non ferma le altre."""
    if not indirizzi or not shutil.which("tesseract"):
        return []
    from PIL import Image

    cartella.mkdir(parents=True, exist_ok=True)
    lette = []
    for i, url in enumerate(indirizzi, start=1):
        nome = f"{codice}_{i}.jpg"
        try:
            immagine = Image.open(io.BytesIO(_scarica_immagine(url))).convert("RGB")
            immagine.thumbnail((1080, 1350))
            memoria = io.BytesIO()
            immagine.save(memoria, "PNG")
            testo = subprocess.run(["tesseract", "-", "-", "-l", "ita"], input=memoria.getvalue(),
                                   capture_output=True, timeout=60, check=True).stdout.decode("utf-8", "replace")
            immagine.save(cartella / nome, "JPEG", quality=72)
            lette.append({"file": f"{cartella.name}/{nome}", "testo": re.sub(r"\s+", " ", testo).strip()})
        except Exception as e:
            log.warning("Immagine %s non letta (%s)", nome, type(e).__name__)
            lette.append({"file": "", "testo": ""})
    return lette


def testo_post(post: dict) -> str:
    """Tutto quello che c'è scritto in un post: didascalia e immagini."""
    return "\n".join([post["didascalia"]] + [i["testo"] for i in post.get("immagini", [])])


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
    imp = config.impostazioni.get("redazione") or {}
    limite = ora - timedelta(days=int(imp.get("giorni_da_leggere", 4)))
    limite_immagini = ora - timedelta(hours=float(imp.get("ore_immagini", 48)))
    post, errori = [], {}
    fonti = [f for f in config.fonti if f.redazione and f.attiva]
    for f in fonti:
        try:
            trovati = instagram.leggi_didascalie(f, config, immagini=True)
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
            indirizzi = indirizzi_immagini(p)
            if quando < limite or not p.get("permalink") or not (didascalia.strip() or indirizzi):
                continue
            # Le rubriche non si scartano dalla didascalia: spesso è una frase
            # fissa, e la notizia è scritta nelle immagini.
            scarto = "sponsor" if instagram.motivo_scarto(didascalia, f, config) == "sponsor" else ""
            codice = re.sub(r"[^\w-]", "", p["permalink"].rstrip("/").rsplit("/", 1)[-1])
            immagini = [] if scarto or quando < limite_immagini else leggi_immagini(
                codice, indirizzi, uscita.parent / "immagini")
            post.append({"fonte": f.id, "nome": f.nome, "area": f.area, "orientamento": f.orientamento,
                         "link": pulisci_link(p["permalink"]), "pubblicato": iso(quando),
                         "tipo": p.get("media_type", ""), "scarto": scarto,
                         "didascalia": "" if scarto else didascalia, "immagini": immagini})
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
    le invenzioni: prova e numeri devono stare davvero nella didascalia o nelle
    immagini. `numeri_visti`: numeri che il lettore automatico ha sbagliato, ma
    che Claude ha visto aprendo l'immagine."""
    mancanti = [c for c in CAMPI if not str(proposta.get(c) or "").strip()]
    if mancanti:
        return ["campi mancanti: " + ", ".join(mancanti)]
    if post is None:
        return ["il link non è tra i post da leggere"]
    if post["scarto"]:
        return [f"post da scartare ({post['scarto']})"]
    errori = []
    scritto = testo_post(post)
    titolo, sintesi, prova = (str(proposta[c]).strip() for c in CAMPI[1:])
    if len(titolo) > MAX_TITOLO:
        errori.append(f"titolo troppo lungo ({len(titolo)}, massimo {MAX_TITOLO})")
    if len(sintesi) > MAX_SINTESI:
        errori.append(f"sintesi troppo lunga ({len(sintesi)}, massimo {MAX_SINTESI})")
    if not sintesi.startswith(f"Secondo {post['nome']}"):
        errori.append(f"la sintesi deve iniziare con «Secondo {post['nome']}»")
    if len(prova) < MIN_PROVA or _semplice(prova) not in _semplice(scritto):
        errori.append("la prova non è una frase copiata dal post (didascalia o testo delle immagini)")
    inventati = _numeri(f"{titolo} {sintesi}") - _numeri(scritto)
    if post.get("immagini"):
        inventati -= _numeri(" ".join(str(n) for n in proposta.get("numeri_visti") or []))
    if inventati:
        errori.append("numeri assenti dal post: " + ", ".join(sorted(inventati)))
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
            voce["articoli_simili"] = simili(proposta["titolo"], testo_post(p)[:1500], notizie, config)
        risultato.append(voce)
    return risultato
