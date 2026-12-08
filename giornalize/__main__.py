"""Comandi di Giornalize.

    python -m giornalize aggiorna      raccoglie le notizie e ricostruisce il sito
    python -m giornalize raccogli      solo raccolta (aggiorna data/)
    python -m giornalize costruisci    solo costruzione del sito (cartella site/)
    python -m giornalize loghi         scarica i loghi delle fonti che mancano
    python -m giornalize prova-fonti   prova tutti i feed e stampa un rapporto
    python -m giornalize prova-fonti ansa ilpost   prova solo alcune fonti
    python -m giornalize prova-termometro   prova il termometro su casi noti
    python -m giornalize rapporto-radar [--termometro]   rapporto su Fuori dai radar
    python -m giornalize aggiungi-post   aggiunge un post dal modulo di GitHub
                                         (testo del modulo nella variabile TESTO_MODULO)
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, timedelta
from pathlib import Path

from . import archivio, instagram, loghi
from .config import RADICE, ErroreConfigurazione, carica
from .raccolta import raccogli_fonte, raccogli_tutto
from .sito import Costruttore

CARTELLA_DATI = RADICE / "data"
CARTELLA_STORICO = CARTELLA_DATI / "storico"
CARTELLA_SITO = RADICE / "site"
REGISTRO = CARTELLA_DATI / "registro.log"
RIGHE_REGISTRO = 3000  # il registro tiene solo le righe più recenti

log = logging.getLogger("giornalize")


def prepara_registro(verboso: bool) -> None:
    CARTELLA_DATI.mkdir(exist_ok=True)
    formato = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    schermo = logging.StreamHandler()
    schermo.setFormatter(formato)
    schermo.setLevel(logging.DEBUG if verboso else logging.INFO)
    file = logging.FileHandler(REGISTRO, encoding="utf-8")
    file.setFormatter(formato)
    file.setLevel(logging.WARNING)  # nel file finiscono avvisi ed errori
    radice = logging.getLogger()
    radice.setLevel(logging.DEBUG)
    radice.addHandler(schermo)
    radice.addHandler(file)
    for rumoroso in ("urllib3", "charset_normalizer"):
        logging.getLogger(rumoroso).setLevel(logging.WARNING)


def accorcia_registro() -> None:
    try:
        righe = REGISTRO.read_text(encoding="utf-8").splitlines(keepends=True)
        if len(righe) > RIGHE_REGISTRO:
            REGISTRO.write_text("".join(righe[-RIGHE_REGISTRO:]), encoding="utf-8")
    except OSError:
        pass


def comando_raccogli(config) -> None:
    ora = archivio.ora_utc()
    nuove, stati = raccogli_tutto(config, ora)
    esistenti = archivio.leggi(CARTELLA_DATI / "notizie.json")
    tutte, aggiunte = archivio.unisci(esistenti, nuove, ora, config["raccolta"]["giorni_archivio"])
    archivio.scrivi(CARTELLA_DATI / "notizie.json", tutte, ora)
    archivio.aggiorna_storico(CARTELLA_STORICO, tutte, ora, config["raccolta"].get("giorni_storico", 30))
    archivio.scrivi_stato(CARTELLA_DATI / "stato_fonti.json", stati)

    funzionanti = sum(1 for s in stati.values() if s["canali_ok"])
    in_errore = [i for i, s in stati.items() if s["esito"] == "errore"]
    log.info(
        "Raccolta finita: %d fonti funzionanti su %d, %d notizie nuove, %d in archivio",
        funzionanti, len(stati), aggiunte, len(tutte),
    )
    if in_errore:
        log.warning("Fonti non raggiungibili in questo giro: %s", ", ".join(in_errore))
    if any("codice di accesso di Instagram" in e for s in stati.values() for e in s["errori"]):
        log.error("ATTENZIONE: il codice di Instagram è scaduto. I post Instagram non vengono letti "
                  "finché non lo rinnovi (README, capitolo 5.3).")
    if stati and not funzionanti:
        log.error("Nessuna fonte ha risposto: problema di rete? Il sito userà le notizie già raccolte.")
    aggiorna_radar(config, ora)


def aggiorna_radar(config, ora) -> dict:
    """Fuori dai radar: nuove candidate, controlli del termometro, riprese,
    archivio settimanale (data/radar/)."""
    from datetime import timedelta as _td

    from . import radar
    from .termometro import Termometro

    costruttore = Costruttore(config, CARTELLA_DATI, CARTELLA_SITO)
    inizio = ora - _td(hours=int(config["fuori_dai_radar"].get("finestra_ore", 72)))
    notizie = [n for n in costruttore.notizie_valide() if inizio <= archivio.data(n) <= ora + _td(hours=1)]
    storie = costruttore.storie(notizie)
    regole = radar.Regole(config)
    valutazione = radar.valuta(storie, regole)
    valutazione.candidati += radar.approvati(config, instagram.leggi_post_manuali(config), regole, ora)
    stato = radar.StatoRadar(CARTELLA_DATI / "radar")
    imp = config.impostazioni.get("termometro") or {}
    termometro = Termometro(imp) if imp.get("attivo") else None
    conto = stato.aggiorna(valutazione, storie, config, termometro, ora)
    stato.salva(ora)
    log.info("Fuori dai radar: %d candidate nuove, %d entrate in pagina, %d coperte dai grandi, "
             "%d controlli del termometro (%d non riusciti), %d notizie in pagina",
             conto["nuove"], conto["entrate"], conto["coperte"], conto["controlli"], conto["falliti"],
             len(stato.in_pagina()))
    if stato.termometro_fermo(ora):
        log.error("ATTENZIONE: il termometro di Fuori dai radar non risponde da più di un giorno "
                  "(ultimo errore: %s). Le notizie entrano dopo 24 ore con la riga «Controllo esterno "
                  "non riuscito».", stato.termometro.get("errore", "?"))
    return conto


def comando_loghi(config) -> None:
    """I loghi sono un di più: se qualcosa va storto il sito si aggiorna lo stesso."""
    try:
        nuovi = loghi.aggiorna(config, CARTELLA_DATI / "loghi", archivio.ora_utc())
        log.info("Loghi delle fonti: %d scaricati, %d disponibili su %d fonti",
                 nuovi, len(loghi.disponibili(config, CARTELLA_DATI / "loghi")), len(config.fonti))
    except Exception:
        log.exception("Loghi delle fonti: aggiornamento non riuscito")


def comando_costruisci(config) -> None:
    Costruttore(config, CARTELLA_DATI, CARTELLA_SITO).costruisci(archivio.ora_utc())


def comando_prova_fonti(config, ids: list[str]) -> int:
    fonti = [f for f in config.fonti if not ids or f.id in ids]
    sconosciuti = set(ids) - {f.id for f in config.fonti}
    if sconosciuti:
        print(f"Fonti sconosciute: {', '.join(sorted(sconosciuti))}")
        return 1
    righe = ["| Fonte | Esito | Notizie | Dettagli |", "|---|---|---|---|"]
    simboli = {"ok": "✅ funziona", "parziale": "⚠️ in parte", "errore": "❌ non funziona",
               "nessun_canale": "➖ nessun feed"}
    for fonte in fonti:
        notizie, stato = raccogli_fonte(fonte, config)
        dettagli = []
        if stato["trovato_in_automatico"]:
            dettagli.append(f"trovato in automatico: {stato['trovato_in_automatico']} (copialo in sources.yaml)")
        from .raccolta import CANDIDATI_VISTI
        if CANDIDATI_VISTI.get(fonte.id):
            dettagli.append("indirizzi visti sul sito: " + ", ".join(CANDIDATI_VISTI[fonte.id][:25]))
        dettagli += stato["errori"]
        senza_data = sum(1 for n in notizie if n["pubblicato"] == n["raccolto"])
        if senza_data:
            dettagli.append(f"{senza_data} notizie senza data leggibile: si usa l'ora della raccolta")
        if notizie:
            date = sorted(n["pubblicato"] for n in notizie)
            limite = archivio.ora_utc() - timedelta(days=config["raccolta"]["giorni_archivio"])
            recenti = sum(1 for n in notizie if archivio.data(n) >= limite)
            dettagli.append(f"date da {date[0]} a {date[-1]}; {recenti} entro i {config['raccolta']['giorni_archivio']} giorni dell'archivio")
            for n in notizie[:3]:
                dettagli.append(f"esempio: «{n['titolo'][:70]}» ({n['pubblicato']}) {n['link'][:90]}")
        righe.append(
            f"| {fonte.nome} | {simboli[stato['esito']]} | {len(notizie)} | {'<br>'.join(dettagli).replace('|', '/')} |"
        )
    rapporto = "## Rapporto sulle fonti\n\n" + "\n".join(righe) + "\n"
    print(rapporto)
    (CARTELLA_DATI / "rapporto_fonti.md").write_text(
        f"Prova delle fonti del {archivio.ora_utc():%Y-%m-%d %H:%M} UTC\n\n{rapporto}", encoding="utf-8")
    # Su GitHub il rapporto compare anche nella pagina dell'esecuzione.
    riepilogo = os.environ.get("GITHUB_STEP_SUMMARY")
    if riepilogo:
        with open(riepilogo, "a", encoding="utf-8") as f:
            f.write(rapporto)
    return 0


def comando_aggiungi_post(config) -> int:
    """Usato dal modulo "Aggiungi un post" su GitHub. Scrive l'esito nel file
    indicato da ESITO_MODULO, che GitHub pubblica come commento."""
    esito = Path(os.environ.get("ESITO_MODULO", CARTELLA_DATI / "esito_modulo.md"))
    try:
        notizia = instagram.aggiungi_da_modulo(os.environ.get("TESTO_MODULO", ""), config, archivio.ora_utc())
    except instagram.ErrorePost as e:
        esito.write_text(f"❌ Il post non è stato aggiunto: {e}.\n\nCorreggi il modulo (modifica "
                         "questa issue) e verrà controllato di nuovo.", encoding="utf-8")
        log.error("Post non aggiunto: %s", e)
        return 1
    fonte = config.fonti_per_id[notizia["fonte"]]
    esito.write_text(f"✅ Aggiunto: **{notizia['titolo']}** ({fonte.nome}).\n\nIl sito si aggiorna "
                     "tra un paio di minuti.", encoding="utf-8")
    log.info("Post aggiunto: %s (%s)", notizia["titolo"], fonte.id)
    return 0


def comando_prova_termometro(config) -> int:
    """Prova il termometro su casi noti, con tutti e due i servizi e con
    6 e 4 parole chiave. Non salva niente: stampa un rapporto."""
    import time as _tempo
    from datetime import datetime, timezone

    import yaml

    from .termometro import Termometro

    casi = yaml.safe_load((RADICE / "tests" / "casi_termometro.yaml").read_text(encoding="utf-8"))["casi"]
    adesso = datetime.now(timezone.utc)
    giorni = int(config["termometro"].get("giorni", 7))
    righe = ["| Caso | Atteso | Servizio | Parole | Esito | Grandi trovate | Domanda |", "|---|---|---|---|---|---|---|"]
    sintesi: dict[tuple[str, int], dict[str, int]] = {}
    for servizio in ("google_news", "gdelt"):
        for quante in (6, 4):
            imp = dict(config["termometro"], parole=quante, parole_riserva=0, servizio=servizio, riserva="")
            termometro = Termometro(imp)
            conto = sintesi.setdefault((servizio, quante), {"risposte": 0, "errori": 0, "giusti": 0, "valutabili": 0})
            for caso in casi:
                giorno = datetime.combine(caso["data"], datetime.min.time(), tzinfo=timezone.utc)
                inizio = _tempo.monotonic()
                esito = termometro.controlla(caso["titolo"], giorno - timedelta(days=1),
                                             min(giorno + timedelta(days=giorni), adesso))
                durata = _tempo.monotonic() - inizio
                if esito.riuscito:
                    conto["risposte"] += 1
                    verdetto = "coperta" if termometro.coperta(esito) else "assente"
                    if caso["atteso"] in ("coperta", "assente"):
                        conto["valutabili"] += 1
                        conto["giusti"] += verdetto == caso["atteso"]
                    stato = f"{verdetto} ({esito.risultati} risultati, {durata:.0f}s)"
                else:
                    conto["errori"] += 1
                    stato = f"❌ {esito.errore}"
                grandi = ", ".join(f"{u.testata} {u.data[:10]}" for u in esito.grandi) or "—"
                righe.append(f"| {caso['titolo'][:60]} | {caso['atteso']} | {servizio} | {quante} | {stato} | "
                             f"{grandi} | {esito.domanda} |".replace("\n", " "))
                print(righe[-1], flush=True)
    riepilogo = ["| Servizio | Parole | Risposte | Errori | Giusti sui casi noti |", "|---|---|---|---|---|"]
    for (servizio, quante), c in sintesi.items():
        riepilogo.append(f"| {servizio} | {quante} | {c['risposte']} | {c['errori']} | {c['giusti']} su {c['valutabili']} |")
    rapporto = ("## Prova del termometro\n\n" + "\n".join(riepilogo) + "\n\n### Dettaglio\n\n" + "\n".join(righe) + "\n")
    print(rapporto)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(rapporto)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="giornalize", description="Comandi di Giornalize")
    parser.add_argument("comando", choices=["aggiorna", "raccogli", "costruisci", "prova-fonti", "aggiungi-post", "loghi",
                                            "diagnosi-instagram", "prova-termometro", "rapporto-radar",
                                            "redazione-raccogli", "redazione-prepara"])
    parser.add_argument("fonti", nargs="*", help="id delle fonti (prova-fonti) o percorsi dei file (redazione)")
    parser.add_argument("-v", "--verboso", action="store_true", help="mostra più dettagli")
    parser.add_argument("--termometro", action="store_true",
                        help="(solo per rapporto-radar) usa il termometro: lento, una ricerca per notizia")
    argomenti = parser.parse_args(argv)

    prepara_registro(argomenti.verboso)
    try:
        config = carica()
    except ErroreConfigurazione as e:
        log.error("%s", e)
        return 2

    try:
        if argomenti.comando == "prova-fonti":
            return comando_prova_fonti(config, argomenti.fonti)
        if argomenti.comando == "redazione-raccogli":
            from . import redazione
            if len(argomenti.fonti) != 1:
                parser.error("serve il file in cui scrivere i post")
            return redazione.raccogli(config, Path(argomenti.fonti[0]), archivio.ora_utc())
        if argomenti.comando == "redazione-prepara":
            import json
            from . import redazione
            if len(argomenti.fonti) != 2:
                parser.error("servono due file: i post e le proposte")
            esito = redazione.prepara(config, Path(argomenti.fonti[0]), Path(argomenti.fonti[1]),
                                      CARTELLA_DATI / "notizie.json")
            print(json.dumps(esito, ensure_ascii=False, indent=1))
            return 1 if any(v["errori"] for v in esito) else 0
        if argomenti.comando == "aggiungi-post":
            return comando_aggiungi_post(config)
        if argomenti.comando == "prova-termometro":
            return comando_prova_termometro(config)
        if argomenti.comando == "rapporto-radar":
            from . import rapporto_radar
            fine = max(archivio.data(n) for n in archivio.leggi_storico(CARTELLA_STORICO, date.min))
            risultato = rapporto_radar.esegui(config, CARTELLA_DATI, argomenti.termometro, fine)
            percorso = rapporto_radar.scrivi(risultato, CARTELLA_DATI, argomenti.termometro)
            log.info("Rapporto scritto in %s", percorso)
            return 0
        if argomenti.comando == "diagnosi-instagram":
            from .diagnosi import esegui
            nomi = [f.instagram.lstrip("@") for f in config.fonti if f.instagram]
            esegui(CARTELLA_DATI / "diagnosi_instagram.json",
                   config.impostazioni.get("instagram", {}).get("versione_api", "v24.0"), nomi)
            return 0
        if argomenti.comando in ("aggiorna", "raccogli"):
            comando_raccogli(config)
        if argomenti.comando in ("aggiorna", "raccogli", "loghi"):
            comando_loghi(config)
        if argomenti.comando in ("aggiorna", "costruisci"):
            comando_costruisci(config)
    finally:
        accorcia_registro()
    return 0


if __name__ == "__main__":
    sys.exit(main())
