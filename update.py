#!/usr/bin/env python3
"""Récupère le rang et les parties TFT des joueurs de config.json -> data.json.

Aucune dépendance à installer. La clé Riot est lue dans la variable
d'environnement RIOT_API_KEY (ne la mets JAMAIS dans un fichier du dépôt).
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DOSSIER = Path(__file__).resolve().parent
# Plateforme -> (région pour les comptes, région pour les parties)
ROUTES = {
    **{p: ("europe", "europe") for p in ("euw1", "eun1", "tr1", "ru")},
    **{p: ("americas", "americas") for p in ("na1", "br1", "la1", "la2")},
    **{p: ("asia", "asia") for p in ("kr", "jp1")},
    **{p: ("asia", "sea") for p in ("oc1", "ph2", "sg2", "th2", "tw2", "vn2")},
}
PAUSE = 1.25  # secondes entre deux appels : reste sous 100 requêtes / 2 min


class ErreurApi(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Riot:
    def __init__(self, cle):
        self.cle = cle
        self.dernier = 0.0

    def get(self, hote, chemin):
        url = f"https://{hote}.api.riotgames.com{chemin}"
        for essai in range(5):
            time.sleep(max(0.0, self.dernier + PAUSE - time.monotonic()))
            self.dernier = time.monotonic()
            requete = urllib.request.Request(
                url, headers={"X-Riot-Token": self.cle, "User-Agent": "tft-potes"})
            try:
                with urllib.request.urlopen(requete, timeout=20) as reponse:
                    return json.load(reponse)
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    sys.exit(f"Clé Riot refusée (HTTP {e.code}). Elle est probablement "
                             "expirée ou mal copiée : mets à jour le secret RIOT_API_KEY.")
                if e.code == 429:
                    attente = int(e.headers.get("Retry-After") or 10)
                    print(f"  limite Riot atteinte, pause {attente} s")
                    time.sleep(attente + 1)
                elif e.code >= 500:
                    time.sleep(2 * (essai + 1))
                else:
                    raise ErreurApi(e.code, f"HTTP {e.code}")
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                time.sleep(2 * (essai + 1))
        raise ErreurApi(0, "API Riot injoignable après 5 essais")


def lire_json(fichier, defaut):
    if not fichier.exists():
        return defaut
    return json.loads(fichier.read_text(encoding="utf-8"))


def lire_joueurs(config):
    """Accepte "Pseudo#TAG" ou {"riot_id": "Pseudo#TAG", "plateforme": "eun1"}."""
    joueurs = []
    for entree in config["joueurs"]:
        if isinstance(entree, str):
            entree = {"riot_id": entree}
        riot_id = entree["riot_id"].strip()
        plateforme = entree.get("plateforme", config.get("plateforme", "euw1")).lower()
        if "#" not in riot_id:
            sys.exit(f"'{riot_id}' : il manque le #TAG (exemple : Pseudo#EUW).")
        if riot_id.lower().startswith(("tonpseudo#", "pseudoami")):
            sys.exit("Remplace les pseudos d'exemple dans config.json par les vrais.")
        if plateforme not in ROUTES:
            sys.exit(f"Plateforme inconnue '{plateforme}'. Choix : {', '.join(ROUTES)}")
        joueurs.append({"id": riot_id.lower(), "riot_id": riot_id, "plateforme": plateforme})
    return joueurs


def resumer(participant):
    """Ne garde que ce que le site affiche."""
    return {
        "place": participant.get("placement"),
        "niveau": participant.get("level"),
        "unites": [
            {"nom": u.get("character_id", ""), "etoiles": u.get("tier", 0),
             "cout": u.get("rarity", 0)}
            for u in participant.get("units", [])
        ],
        "traits": [
            {"nom": t.get("name", ""), "n": t.get("num_units", 0), "style": t.get("style", 0)}
            for t in participant.get("traits", []) if t.get("tier_current", 0) > 0
        ],
    }


def mettre_a_jour(config, ancien, api):
    joueurs = lire_joueurs(config)
    parties = ancien.get("parties", {})
    anciens = {j["id"]: j for j in ancien.get("joueurs", [])}
    nombre = int(config.get("parties_par_joueur", 20))
    puuids, a_charger, resultat = {}, {}, []
    reussites = 0

    for j in joueurs:
        print(f"Joueur : {j['riot_id']}")
        precedent = anciens.get(j["id"], {})
        fiche = {**j, "rang": precedent.get("rang"), "erreur": None}
        resultat.append(fiche)
        compte_region, partie_region = ROUTES[j["plateforme"]]
        nom, tag = j["riot_id"].rsplit("#", 1)
        try:
            compte = api.get(compte_region, "/riot/account/v1/accounts/by-riot-id/"
                             f"{urllib.parse.quote(nom, safe='')}/{urllib.parse.quote(tag, safe='')}")
            puuid = compte["puuid"]
            puuids[j["id"]] = puuid
            fiche["riot_id"] = f"{compte.get('gameName', nom)}#{compte.get('tagLine', tag)}"

            entrees = api.get(j["plateforme"], f"/tft/league/v1/by-puuid/{puuid}")
            classe = next((e for e in entrees if e.get("queueType") == "RANKED_TFT"), None)
            fiche["rang"] = classe and {
                "tier": classe.get("tier"), "division": classe.get("rank"),
                "lp": classe.get("leaguePoints", 0),
                # En TFT : wins = tops 1, losses = places 2 à 8
                "top1": classe.get("wins", 0),
                "parties": classe.get("wins", 0) + classe.get("losses", 0),
            }

            ids = api.get(partie_region,
                          f"/tft/match/v1/matches/by-puuid/{puuid}/ids?start=0&count={nombre}")
            for mid in ids:
                if j["id"] not in parties.get(mid, {}).get("joueurs", {}):
                    a_charger[mid] = partie_region
            reussites += 1
        except ErreurApi as e:
            fiche["erreur"] = ("Riot ID introuvable (vérifie pseudo, tag et serveur)"
                               if e.code == 404 else "Mise à jour impossible pour le moment")
            print(f"  ! {fiche['erreur']} ({e})")

    if not reussites:
        sys.exit("Aucun joueur n'a pu être mis à jour : vérifie config.json.")

    print(f"{len(a_charger)} partie(s) à télécharger")
    for mid, region in a_charger.items():
        try:
            info = api.get(region, f"/tft/match/v1/matches/{mid}")["info"]
        except (ErreurApi, KeyError) as e:
            print(f"  ! partie {mid} ignorée ({e})")
            continue
        par_puuid = {p.get("puuid"): p for p in info.get("participants", [])}
        presents = dict(parties.get(mid, {}).get("joueurs", {}))
        for jid, puuid in puuids.items():
            if puuid in par_puuid:
                presents[jid] = resumer(par_puuid[puuid])
        parties[mid] = {
            "date": info.get("game_datetime", 0),
            "file": info.get("queue_id", info.get("queueId")),
            "set": info.get("tft_set_number"),
            "joueurs": presents,
        }

    return {
        "titre": config.get("titre", "Classement TFT"),
        "maj": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "joueurs": resultat,
        "parties": dict(sorted(parties.items(), key=lambda p: p[1]["date"], reverse=True)),
    }


def main():
    cle = os.environ.get("RIOT_API_KEY", "").strip()
    if not cle:
        sys.exit("Secret RIOT_API_KEY manquant (voir le guide, étape 4).")
    config = lire_json(DOSSIER / "config.json", None)
    if config is None:
        sys.exit("config.json introuvable.")
    sortie = DOSSIER / "data.json"
    donnees = mettre_a_jour(config, lire_json(sortie, {}), Riot(cle))
    sortie.write_text(json.dumps(donnees, ensure_ascii=False, separators=(",", ":")),
                      encoding="utf-8")
    print(f"OK : {len(donnees['parties'])} parties enregistrées.")


if __name__ == "__main__":
    main()
