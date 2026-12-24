"""Règles, réservations, annulations et pannes."""

import requests

import pytest

from piscine_bot import __main__ as principal, notif
from piscine_bot.etat import ANNULEE, COMPLETE, RESERVEE, SUPPRIMEE, Etat
from piscine_bot.heitzfit import PARIS, HeitzfitError
from piscine_bot.textes import fichier_agenda, lien_agenda, ligne


@pytest.mark.parametrize("regle, oui", [
    ({"salle": "balneo"}, True), ({"activite": "aqua"}, True), ({"activite": "pilates"}, False),
    ({"jours": ["Vendredi"]}, True), ({"jours": ["lundi"]}, False),
    ({"heure": "09:15"}, True), ({"heure": "09:00"}, False),
    ({"apres": "09:00", "avant": "10:00"}, True), ({"apres": "18:00"}, False), ({"avant": "09:00"}, False),
    ({"salle": "BALNEO", "heure": "18:00"}, False), ({}, True),
])
def test_regles(regle, oui, seance):
    assert principal.correspond(seance(1, 2026, 11, 20, 9, 15), regle) is oui


def passage(bot):
    bot.synchroniser()
    return bot.passage()


def test_reserve_une_seule_fois(bot, seance, messages):
    bot.hf.seances = [seance(1, 2026, 11, 20, 9, 15), seance(2, 2026, 11, 19, 9, 15), seance(3, 2026, 11, 19, 18, 0)]
    assert passage(bot) == []
    assert bot.hf.reservees == {1, 2}  # la 3 ne correspond à aucune règle
    passage(bot)
    assert bot.hf.appels == 2


def test_attend_l_ouverture_48h_avant(bot, horloge, seance):
    horloge(2026, 11, 18, 9, 5)
    bot.hf.seances = [seance(1, 2026, 11, 20, 9, 15)]
    (ouverture, s), = passage(bot)
    assert ouverture.strftime("%d %H:%M") == "18 09:15" and bot.hf.appels == 0


def test_annulee_par_elle_jamais_reprise(bot, horloge, seance, messages):
    bot.hf.seances = [seance(1, 2026, 11, 19, 9, 15)]
    passage(bot)
    horloge(2026, 11, 18, 11, 5)
    bot.hf.reservees.clear()  # annulée dans l'appli HeitzFit
    passage(bot), passage(bot)
    assert bot.etat.statut(1) == ANNULEE and bot.hf.appels == 1
    assert [t for _, t, _ in messages].count("Annulation bien prise en compte") == 1


def test_remplacee_par_la_piscine(bot, horloge, seance, messages):
    bot.hf.seances = [seance(1, 2026, 11, 19, 9, 15)]
    passage(bot)
    horloge(2026, 11, 18, 11, 5)
    bot.hf.reservees.clear()
    bot.hf.seances = [seance(9, 2026, 11, 19, 9, 15)]
    passage(bot)
    assert bot.etat.statut(1) == SUPPRIMEE and bot.hf.reservees == {9}
    assert "Annulation bien prise en compte" not in [t for _, t, _ in messages]


def test_complete_puis_place_liberee(bot, seance, messages):
    s = seance(1, 2026, 11, 19, 9, 15, prises=12)
    bot.hf.seances = [s]
    passage(bot), passage(bot)
    assert bot.etat.statut(1) == COMPLETE and [t for _, t, _ in messages] == ["Séance complète"]
    s["placesTaken"] = 11
    passage(bot)
    assert bot.etat.statut(1) == RESERVEE and messages[-1][1] == "Place récupérée 🎉"


def test_serveur_sature_puis_reserve(bot, seance):
    bot.hf.seances = [seance(1, 2026, 11, 19, 9, 15)]
    bot.hf.refus = [HeitzfitError("x", status=503), requests.Timeout(), HeitzfitError("x", "PERIOD_NOT_STARTED", 400)]
    passage(bot)
    assert bot.etat.statut(1) == RESERVEE and bot.hf.appels == 4


def test_reponse_perdue_mais_reservation_faite(bot, seance):
    """Délai dépassé alors que HeitzFit a bien réservé : surtout pas de deuxième demande."""
    bot.hf.seances = [seance(1, 2026, 11, 19, 9, 15)]

    def reserver(i, **_):
        bot.hf.appels += 1
        bot.hf.reservees.add(i)
        raise requests.Timeout()
    bot.hf.reserver = reserver
    passage(bot)
    assert bot.etat.statut(1) == RESERVEE and bot.hf.appels == 1


def test_limite_d_abonnement_signalee_une_fois(bot, seance, messages):
    bot.hf.seances = [seance(1, 2026, 11, 19, 9, 15)]
    for _ in range(2):
        bot.hf.refus = [HeitzfitError("x", "MAX_LIMIT", 400)]
        passage(bot)
    assert [(p, t) for p, t, _ in messages] == [("elle", "Séance pas réservée"), ("admin", "Réservation ratée")]


def test_alerte_de_panne_au_deuxieme_passage(bot):
    assert [bot.panne_a_signaler() for _ in range(15)] == [n in (2, 14) for n in range(1, 16)]
    bot.fin_de_panne()
    assert bot.panne_a_signaler() is False


def test_reprendre_ids_une_seule_fois(bot, horloge, seance):
    bot.hf.seances = [seance(1, 2026, 11, 19, 9, 15)]
    passage(bot)
    horloge(2026, 11, 18, 11, 5)
    bot.hf.reservees.clear(), passage(bot)
    bot.config["reprendre_ids"] = [1]
    passage(bot)
    assert bot.hf.reservees == {1}
    horloge(2026, 11, 18, 12, 5)
    bot.hf.reservees.clear(), passage(bot), passage(bot)
    assert bot.hf.reservees == set()  # une vraie annulation, plus tard, est respectée


def test_simulation_ne_reserve_rien(bot, seance):
    bot.reel, bot.hf.seances = False, [seance(1, 2026, 11, 19, 9, 15)]
    bot.passage()
    assert bot.hf.appels == 0


def test_memoire_relue(bot, seance, tmp_path):
    bot.etat.extra["pauses"] = [{"du": "2026-12-20", "au": "2027-01-03"}]
    bot.etat.marquer(seance(1, 2026, 11, 19, 9, 15), RESERVEE)
    relu = Etat(bot.etat.chemin)
    assert relu.statut(1) == RESERVEE and relu.extra == bot.etat.extra and list(relu.seances) == ["1"]


def test_nuit_silencieuse(horloge):
    livraison = notif.heure_de_livraison
    horloge(2026, 11, 18, 3, 5)
    assert livraison().strftime("%d %H:%M") == "18 08:15"
    horloge(2026, 11, 18, 7, 0)
    assert livraison() is None


def test_textes_et_agenda(seance):
    s = seance(1, 2026, 7, 2, 9, 15)
    assert ligne(s) == "jeudi 2 juillet à 9h15 : Aquabike (bassin balnéo)"
    assert "20260702T071500Z%2F20260702T080000Z" in lien_agenda(s)  # heure d'été
    assert b"DTSTART:20260702T071500Z\r\n" in fichier_agenda(s)
    assert s["debut"].tzinfo is PARIS
