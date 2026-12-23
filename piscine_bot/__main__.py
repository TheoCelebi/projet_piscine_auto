"""Réserve automatiquement les séances qui correspondent aux règles de config.yaml.

    python -m piscine_bot                  # simulation : affiche ce qui serait réservé
    python -m piscine_bot --reserver       # un passage : réserve ce qui est ouvert
    python -m piscine_bot --surveiller     # tourne en continu et réserve dès l'ouverture
    python -m piscine_bot --fenetre 60     # un passage : réserve ce qui ouvre dans l'heure, puis s'arrête
    python -m piscine_bot --planning 2026-10-21   # affiche le planning d'un jour
"""

import argparse
import os
import sys
import time
import unicodedata
from datetime import date, datetime, timedelta

import requests
import yaml
from dotenv import load_dotenv

from .etat import ANNULEE, COMPLETE, RESERVEE, Etat
from .heitzfit import PARIS, Heitzfit, HeitzfitError
from . import famille as fam
from .notif import admin
from .notif import famille as prevenir
from .textes import nom, quand, salle

JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
FENETRE_JOURS = 3  # les réservations ouvrent 48h avant : aujourd'hui + 2 jours suffisent
AVANCE_CONNEXION_S = 300  # connexion 5 min avant l'ouverture, avant la cohue de l'heure pile
# Serveur HeitzFit saturé ou injoignable (fréquent à l'heure pile des ouvertures).
RESEAU = (requests.Timeout, requests.ConnectionError)


def sature(e):
    """Panne réseau, ou erreur 5xx de HeitzFit (serveur débordé) : à retenter, pas un vrai refus."""
    return isinstance(e, RESEAU) or (isinstance(e, HeitzfitError) and (e.status or 0) >= 500)
RETENTE_MAX_S = 180  # on réessaie pendant 3 min si HeitzFit n'a pas encore ouvert
# Codes HeitzFit renvoyés quand la séance est hors de la période de réservation.
PAS_ENCORE_OUVERT = {"PERIOD_EXCEEDED", "PERIOD_NOT_STARTED"}
# Erreurs que la personne qui va à la piscine peut régler elle-même : on la prévient aussi.
POUR_ELLE = {
    "MAX_LIMIT": "Tu as déjà le nombre maximum de séances réservées autorisé par ton abonnement.",
    "MAX_DAILY_LIMIT": "Tu as déjà le nombre maximum de séances autorisé ce jour-là par ton abonnement.",
}
EXPLICATIONS = {
    "MAX_LIMIT": "Limite de réservations de ton abonnement atteinte (trop de séances déjà réservées).",
    "MAX_DAILY_LIMIT": "Limite de réservations par jour de ton abonnement atteinte.",
    "NO_ACTIVE_ACCESS": "Pas d'abonnement actif pour cette activité.",
}
# Sur GitHub Actions (dépôt public, logs visibles par tous), on ne dévoile pas tes horaires.
DISCRET = os.getenv("PISCINE_BOT_DISCRET") == "1"


def log(msg):
    print(f"[{datetime.now(PARIS):%d/%m %H:%M:%S}] {msg}", flush=True)


def normaliser(texte):
    """Majuscules sans accents, pour comparer 'Balnéo' et 'BALNEOTHÉRAPIE'."""
    sans_accents = unicodedata.normalize("NFKD", str(texte)).encode("ascii", "ignore").decode()
    return sans_accents.upper().strip()


def correspond(seance, regle):
    """Tous les critères présents dans la règle doivent être vrais."""
    if "activite" in regle and normaliser(regle["activite"]) not in normaliser(seance["activity"]):
        return False
    if "salle" in regle and normaliser(regle["salle"]) not in normaliser(seance["room"]):
        return False
    if "jours" in regle and JOURS[seance["debut"].weekday()] not in [j.lower() for j in regle["jours"]]:
        return False
    heure = seance["debut"].strftime("%H:%M")
    if "heure" in regle and heure != regle["heure"]:
        return False
    if "apres" in regle and heure < regle["apres"]:
        return False
    if "avant" in regle and heure > regle["avant"]:
        return False
    return True


def afficher(s):
    if DISCRET:
        return "séance (détails masqués : les logs GitHub Actions sont publics)"
    return (f"{JOURS[s['debut'].weekday()][:3]} {s['debut']:%d/%m %H:%M}  {s['activity']:<12} "
            f"{s['room']:<20} {s['placesTaken']}/{s['placesMax']}  (id {s['id']})")


def decrire(s, prise=True):
    """Détail complet pour la notification (privée, contrairement aux logs GitHub)."""
    return (f"{s['activity']} {JOURS[s['debut'].weekday()]} {s['debut']:%d/%m à %H:%M}\n"
            f"{s['room']} - {s['placesTaken'] + prise}/{s['placesMax']}")


class Bot:
    def __init__(self, config, etat, reel):
        self.config = config
        self.etat = etat
        self.reel = reel
        self.hf = Heitzfit(config["centre"])
        self.delai = timedelta(hours=config.get("ouverture_heures_avant", 48))
        self.exclues = {int(i) for i in config.get("exclure_ids", [])}
        self.connecte_a = None
        self.sur_compte = set()  # séances déjà réservées sur le compte (par le bot ou par toi)
        self.echecs = 0

    def connexion(self):
        load_dotenv()
        email, mdp = os.getenv("HEITZFIT_EMAIL"), os.getenv("HEITZFIT_PASSWORD")
        if not email or not mdp:
            raise SystemExit("HEITZFIT_EMAIL / HEITZFIT_PASSWORD manquants (.env ou secrets GitHub)")
        for essai in range(1, 6):
            try:
                self.hf.connexion(email, mdp)
                self.connecte_a = time.monotonic()
                return
            except RESEAU + (HeitzfitError,) as e:
                if essai == 5 or not sature(e):
                    raise
                log(f"HeitzFit ne répond pas à la connexion (essai {essai}/5), nouvel essai.")
                time.sleep(5 * essai)

    def voulue(self, s, ignorer_pause=False, ignorer_exclusions=False):
        """La séance correspond aux règles, hors pauses (vacances) et cours désactivés."""
        if s["deleted"] or s["id"] in self.exclues or not any(correspond(s, r) for r in self.config["regles"]):
            return False
        if not ignorer_exclusions and fam.activite_exclue(s, self.etat):
            return False
        if not ignorer_pause and fam.en_pause(s["debut"].date(), self.config, self.etat):
            return False
        return True

    def cibles(self):
        maintenant = datetime.now(PARIS)
        seances = self.hf.planning(maintenant.date(), FENETRE_JOURS)
        return [s for s in seances if s["debut"] > maintenant and self.voulue(s)]

    def pour_elle(self):
        """Telegram et rappels : jamais bloquants pour les réservations."""
        for etape in (fam.traiter_messages, lambda bot, log: fam.rappels(bot)):
            try:
                etape(self, log)
            except Exception as e:  # noqa: BLE001
                log(f"Messages / rappels : erreur ignorée ({type(e).__name__})")

    def synchroniser(self):
        """Détecte les séances réservées par le bot que tu as annulées depuis l'appli."""
        self.sur_compte = self.hf.mes_reservations()
        self.reprendre()
        if not self.config.get("detecter_annulations", False):
            return
        aujourdhui = datetime.now(PARIS).date()
        existantes = {s["id"] for s in self.hf.planning(aujourdhui, 8) if not s["deleted"]}
        annulees, supprimees = self.etat.synchroniser(self.sur_compte, existantes, aujourdhui + timedelta(days=8))
        for s in supprimees:
            # La piscine remplace parfois une séance par une nouvelle : le bot réserve la nouvelle,
            # sans faire croire à une annulation.
            detail = "séance" if DISCRET else f"{s['activite']} {s['debut'][:16]}"
            log(f"SUPPRIMÉE PAR LA PISCINE : {detail} (une séance qui la remplace sera réservée)")
            admin("Séance retirée par la piscine",
                  f"{s['activite']} {s['debut'][:16]} n'existe plus au planning : la réservation a disparu "
                  "avec elle. Si la piscine l'a recréée, le bot réserve la nouvelle.", tags=["information_source"])
        for s in annulees:
            detail = "séance" if DISCRET else f"{s['activite']} {s['debut'][:16]}"
            log(f"ANNULÉE PAR TOI (ne sera plus réservée) : {detail}")
            debut = datetime.fromisoformat(s["debut"])
            prevenir("Annulation bien prise en compte",
                     f"{str(s['activite']).capitalize()}, {quand(debut)}.\nJe ne la réserverai plus.",
                     tags=["wastebasket"])

    def reprendre(self):
        """`reprendre_ids` : réservations perdues sans que tu les aies annulées (incident HeitzFit...).
        Le bot les oublie une fois, puis les traite comme neuves : il les reprend s'il reste
        une place, ou guette un désistement. Une seule fois par id, pour ne jamais aller
        contre une vraie annulation faite plus tard."""
        repris = self.etat.extra.setdefault("repris", [])
        for i in self.config.get("reprendre_ids") or []:
            if str(i) in repris:
                continue
            repris.append(str(i))
            if int(i) not in self.sur_compte:
                self.etat.seances.pop(str(i), None)
            log("Séance à reprendre : remise en surveillance.")
        self.etat.sauver()

    def passage(self):
        """Réserve tout ce qui est ouvert. Renvoie les séances qui ouvriront plus tard."""
        a_venir = []
        cibles = self.cibles()
        if not cibles and not self.reel:
            log(f"[simulation] aucune séance correspondant aux règles dans les {FENETRE_JOURS} prochains jours.")
        for s in cibles:
            statut = self.etat.statut(s["id"])
            if s["id"] in self.sur_compte and str(statut).startswith("echec:") and self.reel:
                # HeitzFit a répondu par une erreur mais avait bien enregistré la réservation.
                self.etat.marquer(s, RESERVEE)
                log(f"RÉSERVÉ (confirmé après coup) : {afficher(s)}")
                self.annoncer(s, "Séance réservée ✅")
                continue
            if statut in (RESERVEE, ANNULEE) or s["id"] in self.sur_compte:
                continue
            ouverture = s["debut"] - self.delai
            if ouverture > datetime.now(PARIS):
                a_venir.append((ouverture, s))
                continue
            if s["placesTaken"] >= s["placesMax"]:
                # Complète : on retentera au prochain passage, une place peut se libérer.
                if not self.reel:
                    log(f"[simulation] complète, surveillée : {afficher(s)}")
                elif statut != COMPLETE:
                    self.etat.marquer(s, COMPLETE)
                    log(f"COMPLÈTE : {afficher(s)} (surveillée)")
                    admin("Séance complète", f"{decrire(s, prise=False)}\nLe bot prendra une place si elle se libère.",
                             tags=["hourglass"])
                continue
            if not self.reel:
                log(f"[simulation] réserverait : {afficher(s)}")
                continue
            self.tenter(s, ouverture)
        if not self.reel:
            for ouverture, s in sorted(a_venir, key=lambda x: x[0]):
                log(f"[simulation] réserverait le {ouverture:%d/%m à %H:%M} : {afficher(s)}")
        return a_venir

    def tenter(self, s, ouverture):
        try:
            recuperee = self.etat.statut(s["id"]) == COMPLETE
            if self.reserver_des_ouverture(s, ouverture):
                self.etat.marquer(s, RESERVEE)
                log(f"RÉSERVÉ : {afficher(s)}")
                self.annoncer(s, "Place récupérée 🎉" if recuperee else "Séance réservée ✅", recuperee)
            else:
                self.echec(s, "FERMEE", f"Toujours fermée après {RETENTE_MAX_S}s.")
        except HeitzfitError as e:
            code = e.code or "ERREUR"
            explication = EXPLICATIONS.get(code, f"Erreur HeitzFit : {e.code or e}")
            self.echec(s, code, explication)
        except RESEAU as e:
            self.echec(s, "RESEAU", f"HeitzFit ne répondait plus ({type(e).__name__}).")

    def annoncer(self, s, titre, recuperee=False):
        detail = f"{nom(s)}, {quand(s['debut'])}\n{salle(s).capitalize()}."
        if recuperee:
            detail = "Une place s'est libérée et je l'ai prise :\n" + detail
        prevenir(titre, detail + "\n\nSi tu ne peux pas y aller, annule dans l'appli HeitzFit : "
                 "je ne la reprendrai pas.", tags=["swimmer"], seance=s)

    def echec(self, s, code, explication):
        """Le bot retentera au passage suivant, mais ne prévient qu'une fois par séance et par erreur."""
        log(f"ÉCHEC   : {afficher(s)} -> {code}")
        statut = f"echec:{code}"
        if self.etat.statut(s["id"]) == statut:
            return
        self.echecs += 1
        self.etat.marquer(s, statut)
        if code in POUR_ELLE:
            prevenir("Séance pas réservée", f"{nom(s)}, {quand(s['debut'])}\n{POUR_ELLE[code]}\n"
                     "Si tu en annules une, je réessaierai chaque heure.", tags=["x"], copie_admin=False)
        admin("Réservation ratée", f"{decrire(s, prise=False)}\n{explication}\nLe bot réessaiera chaque heure.",
                 tags=["x"], priorite=4)

    def passage_unique(self, fenetre_min):
        """Réserve ce qui est ouvert, puis attend les ouvertures des `fenetre_min` prochaines minutes."""
        self.connexion()
        self.synchroniser()
        self.pour_elle()
        limite = datetime.now(PARIS) + timedelta(minutes=fenetre_min)
        a_venir = sorted((x for x in self.passage() if x[0] <= limite), key=lambda x: x[0])
        if not a_venir:
            log(f"Aucune ouverture dans les {fenetre_min} prochaines minutes.")
        for ouverture, s in a_venir:
            log(f"Ouverture à {ouverture:%H:%M:%S} : en attente.")
            time.sleep(max(0, (ouverture - datetime.now(PARIS)).total_seconds() - AVANCE_CONNEXION_S))
            try:
                self.connexion()  # session fraîche juste avant l'ouverture
            except RESEAU + (HeitzfitError,):
                log("Reconnexion impossible : on garde la session du début du passage.")
            self.tenter(s, ouverture)
        log(f"Terminé : {self.echecs} échec(s).")
        return 1 if self.echecs else 0

    def reserver_des_ouverture(self, seance, ouverture):
        """Réserve, en réessayant chaque seconde tant que HeitzFit dit que ce n'est pas encore ouvert."""
        while datetime.now(PARIS) < ouverture:
            time.sleep(0.2)
        fin = time.monotonic() + RETENTE_MAX_S
        while True:
            erreur = None
            try:
                self.hf.reserver(seance["id"])
                return True
            except HeitzfitError as e:
                if sature(e):
                    erreur = e
                elif e.code not in PAS_ENCORE_OUVERT:
                    raise
                else:
                    if time.monotonic() > fin:
                        return False
                    time.sleep(1)
                    continue
            except RESEAU as e:
                erreur = e
            if erreur is not None:
                # La requête a pu aboutir côté serveur malgré le délai dépassé : on vérifie
                # avant de réessayer, pour ne jamais réserver deux fois.
                try:
                    if seance["id"] in self.hf.mes_reservations():
                        return True
                except RESEAU + (HeitzfitError,):
                    pass
                if time.monotonic() > fin:
                    raise erreur
                time.sleep(2)  # serveur saturé : on le laisse respirer un peu

    def panne_a_signaler(self):
        """HeitzFit est souvent injoignable un court moment la nuit : on n'alerte qu'au 2e passage
        raté de suite, puis tous les 12 passages si la panne dure."""
        self.etat.extra["pannes"] = self.etat.extra.get("pannes", 0) + 1
        self.etat.sauver()
        return self.etat.extra["pannes"] % 12 == 2

    def fin_de_panne(self):
        if self.etat.extra.pop("pannes", None):
            self.etat.sauver()

    def surveiller(self):
        intervalle = self.config.get("intervalle_minutes", 10) * 60
        log(f"Surveillance démarrée (vérification toutes les {intervalle // 60} min).")
        while True:
            try:
                # Session neuve toutes les 30 min pour ne jamais tomber sur un jeton expiré.
                if self.connecte_a is None or time.monotonic() - self.connecte_a > 1800:
                    self.connexion()
                self.synchroniser()
                self.pour_elle()
                a_venir = self.passage()
                prochaine = min((o for o, _ in a_venir), default=None)
                attente = intervalle
                if prochaine:
                    avant_ouverture = (prochaine - datetime.now(PARIS)).total_seconds()
                    if avant_ouverture <= intervalle:
                        # Une ouverture tombe avant le prochain passage : on se cale dessus.
                        log(f"Prochaine ouverture à {prochaine:%H:%M:%S}, on se tient prêt.")
                        time.sleep(max(0, avant_ouverture - AVANCE_CONNEXION_S))
                        self.connexion()
                        for o, s in a_venir:
                            if o == prochaine:
                                self.tenter(s, o)
                        continue
            except (HeitzfitError, OSError) as e:
                log(f"Erreur (on réessaiera) : {e}")
                self.connecte_a = None
                attente = 60
            time.sleep(attente)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--etat", default="etat.json", help="fichier mémoire du bot")
    parser.add_argument("--reserver", action="store_true", help="un passage, réservations réelles")
    parser.add_argument("--surveiller", action="store_true", help="tourne en continu, réservations réelles")
    parser.add_argument("--fenetre", type=int, metavar="MIN",
                        help="un passage réel qui attend aussi les ouvertures des MIN prochaines minutes, puis s'arrête")
    parser.add_argument("--planning", metavar="AAAA-MM-JJ", help="afficher le planning d'un jour et quitter")
    args = parser.parse_args()

    with open(args.config, encoding="utf-8") as f:
        config = yaml.safe_load(f)

    if args.planning:
        for s in Heitzfit(config["centre"]).planning(date.fromisoformat(args.planning)):
            print(afficher(s))
        return 0

    bot = Bot(config, Etat(args.etat), reel=args.reserver or args.surveiller or args.fenetre is not None)
    if args.fenetre is not None:
        try:
            code = bot.passage_unique(args.fenetre)
            bot.fin_de_panne()
            return code
        except Exception as e:
            if sature(e) and not bot.panne_a_signaler():
                log(f"HeitzFit injoignable ({type(e).__name__}) : pas d'alerte, le prochain passage réessaiera.")
                return 0
            admin("Bot piscine en erreur", f"{type(e).__name__} : {e}", tags=["warning"], priorite=4)
            raise
    if args.surveiller:
        bot.surveiller()
    if args.reserver:
        bot.connexion()
        bot.synchroniser()
    bot.passage()
    return 0


if __name__ == "__main__":
    sys.exit(main())
