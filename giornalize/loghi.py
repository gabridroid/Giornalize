"""I loghi delle fonti (cartella data/loghi/, un file PNG per fonte).

Servono solo a far riconoscere a colpo d'occhio da dove viene una notizia.
Per ogni fonte si prova, in ordine:

1. contenuti/loghi/<id>.png, se chi cura il sito ne ha messo uno a mano;
2. l'icona che il sito della fonte pubblica per browser e telefoni;
3. la foto del profilo Instagram, con l'API ufficiale (mai per gli account
   ancora "da verificare": rischieremmo il logo di qualcun altro).

Se non si trova niente, il sito mostra le iniziali della fonte. Un logo si
riscarica ogni 60 giorni; se manca, si riprova dopo 7.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from PIL import Image

from .config import RADICE, Configurazione, Fonte
from .instagram import api_configurata
from .raccolta import scarica

log = logging.getLogger("giornalize.loghi")

A_MANO = RADICE / "contenuti" / "loghi"
LATO = 112            # pixel del file salvato
LATO_MINIMO = 32      # icone più piccole si vedono sgranate
LATO_MASSIMO = 4096
GIORNI_VALIDO = 60
GIORNI_RIPROVA = 7
TEMPO_MASSIMO = 10
# Su questi siti l'icona è quella della piattaforma, non della fonte.
PIATTAFORME = ("youtube.com", "instagram.com", "facebook.com", "tiktok.com", "substack.com")


class _Icone(HTMLParser):
    """Raccoglie dall'HTML le icone dichiarate dal sito, con la dimensione."""

    def __init__(self):
        super().__init__()
        self.trovate: list[tuple[int, str]] = []

    def handle_starttag(self, tag, attrs):
        if tag != "link":
            return
        a = {k: v or "" for k, v in attrs}
        rel, href = a.get("rel", "").lower().split(), a.get("href", "").strip()
        if not href or href.startswith("data:") or href.split("?")[0].lower().endswith(".svg"):
            return
        if not any(r in ("icon", "apple-touch-icon", "apple-touch-icon-precomposed") for r in rel):
            return
        misura = re.match(r"(\d+)x", a.get("sizes", "").lower())
        lato = int(misura.group(1)) if misura else (180 if "icon" not in rel else 16)
        self.trovate.append((lato, href))


def icone_dichiarate(html: str, base: str) -> list[str]:
    """Indirizzi delle icone di una pagina, dalla più adatta: prima quelle
    vicine a 180 pixel, poi le altre, infine gli indirizzi più comuni."""
    lettore = _Icone()
    lettore.feed(html)
    # Le più grandi per prime, senza premiare oltre i 192 pixel.
    ordinate = sorted(lettore.trovate, key=lambda x: -min(x[0], 192))
    indirizzi = [urljoin(base, h) for _, h in ordinate]
    indirizzi += [urljoin(base, p) for p in ("/apple-touch-icon.png", "/favicon.ico")]
    return list(dict.fromkeys(i for i in indirizzi if i.startswith(("http://", "https://"))))


def prepara(contenuto: bytes) -> bytes:
    """Immagine scaricata -> PNG quadrato su fondo bianco. Solleva ValueError
    se non è un'immagine utilizzabile."""
    try:
        img = Image.open(io.BytesIO(contenuto))
        if max(img.size) > LATO_MASSIMO:
            raise ValueError("immagine troppo grande")
        img = img.convert("RGBA")
    except ValueError:
        raise
    except Exception as e:  # Pillow solleva errori di molti tipi sui file rovinati
        raise ValueError(f"immagine illeggibile ({type(e).__name__})")
    if max(img.size) < LATO_MINIMO:
        raise ValueError(f"immagine troppo piccola ({img.size[0]}x{img.size[1]})")
    lato = max(img.size)
    # Un logo bianco su fondo trasparente sparirebbe sul bianco: fondo scuro.
    punti = img.resize((32, 32)).tobytes()
    visibili = [p for p in zip(*[iter(punti)] * 4) if p[3] > 128]
    if not visibili:
        raise ValueError("immagine vuota")
    chiaro = all(min(p[:3]) > 235 for p in visibili)
    fondo = (16, 38, 61, 255) if chiaro else (255, 255, 255, 255)
    tela = Image.new("RGBA", (lato, lato), fondo)
    tela.alpha_composite(img, ((lato - img.width) // 2, (lato - img.height) // 2))
    tela = tela.convert("RGB").resize((LATO, LATO), Image.Resampling.LANCZOS)
    uscita = io.BytesIO()
    tela.save(uscita, "PNG", optimize=True)
    return uscita.getvalue()


def dal_sito(fonte: Fonte) -> bytes | None:
    host = urlsplit(fonte.sito).hostname or ""
    if not host or any(host == p or host.endswith("." + p) for p in PIATTAFORME):
        return None
    base = f"{urlsplit(fonte.sito).scheme}://{host}/"
    try:
        html = scarica(base, TEMPO_MASSIMO).decode("utf-8", "replace")
    except requests.HTTPError as e:
        log.debug("Logo di %s: la pagina non si apre (%s)", fonte.id, e)
        if e.response is not None and e.response.status_code in (401, 403, 429):
            return None  # il sito non vuole programmi automatici: non insistiamo
        html = ""
    except requests.RequestException as e:
        log.debug("Logo di %s: il sito non risponde (%s)", fonte.id, e)
        return None
    for indirizzo in icone_dichiarate(html, base)[:6]:
        try:
            return prepara(scarica(indirizzo, TEMPO_MASSIMO))
        except (requests.RequestException, ValueError) as e:
            log.debug("Logo di %s: %s non va bene (%s)", fonte.id, indirizzo, e)
    return None


def da_instagram(fonte: Fonte, config: Configurazione) -> bytes | None:
    if not fonte.instagram or fonte.instagram_da_verificare or not api_configurata():
        return None
    versione = config.impostazioni.get("instagram", {}).get("versione_api", "v24.0")
    account = fonte.instagram.strip().lstrip("@")
    try:
        risposta = requests.get(
            f"https://graph.facebook.com/{versione}/{os.environ['INSTAGRAM_ACCOUNT_ID']}",
            params={"fields": f"business_discovery.username({account}){{profile_picture_url}}",
                    "access_token": os.environ["INSTAGRAM_TOKEN"]},
            timeout=TEMPO_MASSIMO,
        )
        indirizzo = risposta.json().get("business_discovery", {}).get("profile_picture_url")
        return prepara(scarica(indirizzo, TEMPO_MASSIMO)) if indirizzo else None
    except (requests.RequestException, ValueError) as e:
        # Mai il testo dell'errore: potrebbe contenere il codice di accesso.
        log.debug("Logo di %s da Instagram non riuscito (%s)", fonte.id, type(e).__name__)
        return None


def aggiorna(config: Configurazione, cartella: Path, ora: datetime) -> int:
    """Scarica i loghi che mancano o sono vecchi. Restituisce quanti."""
    cartella.mkdir(parents=True, exist_ok=True)
    registro = cartella / "controlli.json"
    try:
        controlli = json.loads(registro.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        controlli = {}
    nuovi = 0
    for fonte in config.fonti:
        if not fonte.attiva or (A_MANO / f"{fonte.id}.png").exists():
            continue
        percorso = cartella / f"{fonte.id}.png"
        ultimo = controlli.get(fonte.id)
        giorni = GIORNI_VALIDO if percorso.exists() else GIORNI_RIPROVA
        if ultimo and ora - datetime.fromisoformat(ultimo.replace("Z", "+00:00")) < timedelta(days=giorni):
            continue
        logo = dal_sito(fonte) or da_instagram(fonte, config)
        if logo:
            percorso.write_bytes(logo)
            nuovi += 1
        elif fonte.instagram and not api_configurata():
            continue  # Instagram non provato: al prossimo giro si riprova
        controlli[fonte.id] = ora.strftime("%Y-%m-%dT%H:%M:%SZ")
    registro.write_text(json.dumps(controlli, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return nuovi


def disponibili(config: Configurazione, cartella: Path) -> dict[str, Path]:
    """id della fonte -> file del logo (quello messo a mano ha la precedenza)."""
    trovati = {}
    for fonte in config.fonti:
        for percorso in (A_MANO / f"{fonte.id}.png", cartella / f"{fonte.id}.png"):
            if percorso.exists():
                trovati[fonte.id] = percorso
                break
    return trovati


def iniziali(nome: str) -> str:
    """'Corriere della Sera' -> 'CS', 'ANSA' -> 'AN' (per le fonti senza logo)."""
    parole = [p for p in re.findall(r"[^\W_]+", nome)
              if p.lower() not in ("il", "la", "lo", "l", "i", "le", "di", "del", "della", "dei")]
    if not parole:
        return nome[:2].upper()
    return (parole[0][0] + parole[1][0] if len(parole) > 1 else parole[0][:2]).upper()
